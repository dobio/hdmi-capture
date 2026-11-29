/*
 * colorfix —— 进 MPP 硬件编码器之前的颜色修正和缓冲对齐。
 *
 *   rgacsc    BGR -> NV12，用 RGA。给 RGB 信号用。
 *   yuvrange  NV12 全范围 -> NV12 限幅范围，用 CPU。给输出全范围 YUV 的信号用。
 *   nv24align NV24 -> 按 16 对齐的 NV24，保留像素和色彩标签。
 *
 * 为什么需要它们：这个编码器写出的码流没有 VUI，只会照抄输入 caps 里的颜色标记；
 * 播放器则默认按 BT.709 限幅范围解读。所以进编码器的数据必须真的是
 * 「BT.709 矩阵 + 限幅范围」，文件才是对的。
 */
#include <cerrno>
#include <fcntl.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

/* GST_PLUGIN_DEFINE 需要这两个宏，平时来自 config.h。 */
#define PACKAGE "colorfix"
#include <sys/stat.h>

#include <rga/im2d.h>
#include <gst/allocators/gstdmabuf.h>
#include <gst/video/gstvideometa.h>
#include <linux/dma-heap.h>

#include "gstcolorfix.h"
#include "gstnv24align.h"
#include "gstyuvrange.h"
#include "gstcolorfix_rgacsc.h"

GST_DEBUG_CATEGORY (colorfix_debug);

#define DMA_HEAP_PATH "/dev/dma_heap/system"

/* ------------------------------------------------------------------ */
/* 从系统 dma-heap 分配 dma-buf 内存的分配器                            */
/* ------------------------------------------------------------------ */

#define COLORFIX_TYPE_HEAP_ALLOCATOR_IMPL colorfix_heap_allocator_get_type ()
G_DECLARE_FINAL_TYPE (ColorfixHeapAllocator, colorfix_heap_allocator,
    COLORFIX, HEAP_ALLOCATOR, GstDmaBufAllocator)

struct _ColorfixHeapAllocator
{
  GstDmaBufAllocator parent;
  gint heap_fd;            /* -1 = 还没打开；GLib 把实例清零，所以要在 init 里设 */
};

G_DEFINE_TYPE (ColorfixHeapAllocator, colorfix_heap_allocator,
    GST_TYPE_DMABUF_ALLOCATOR);

static GstMemory *
colorfix_heap_allocator_alloc (GstAllocator * allocator, gsize size,
    GstAllocationParams * params)
{
  ColorfixHeapAllocator *self = COLORFIX_HEAP_ALLOCATOR (allocator);
  struct dma_heap_allocation_data data;

  memset (&data, 0, sizeof (data));
  data.len = size;
  data.fd_flags = O_CLOEXEC | O_RDWR;

  if (self->heap_fd < 0)
    self->heap_fd = open (DMA_HEAP_PATH, O_RDWR | O_CLOEXEC);
  if (self->heap_fd < 0) {
    GST_ERROR_OBJECT (self, "cannot open %s: %s", DMA_HEAP_PATH,
        g_strerror (errno));
    return NULL;
  }
  if (ioctl (self->heap_fd, DMA_HEAP_IOCTL_ALLOC, &data) < 0) {
    GST_ERROR_OBJECT (self, "dma_heap alloc of %" G_GSIZE_FORMAT
        " bytes failed: %s", size, g_strerror (errno));
    return NULL;
  }
  /* 这块内存接管 fd，释放时会把它关掉。 */
  return gst_dmabuf_allocator_alloc_with_flags (allocator, (gint) data.fd,
      size, GST_FD_MEMORY_FLAG_NONE);
}

static void
colorfix_heap_allocator_finalize (GObject * obj)
{
  ColorfixHeapAllocator *self = COLORFIX_HEAP_ALLOCATOR (obj);

  if (self->heap_fd >= 0)
    close (self->heap_fd);
  G_OBJECT_CLASS (colorfix_heap_allocator_parent_class)->finalize (obj);
}

static void
colorfix_heap_allocator_init (ColorfixHeapAllocator * self)
{
  self->heap_fd = -1;
}

static void
colorfix_heap_allocator_class_init (ColorfixHeapAllocatorClass * klass)
{
  GST_ALLOCATOR_CLASS (klass)->alloc = colorfix_heap_allocator_alloc;
  G_OBJECT_CLASS (klass)->finalize = colorfix_heap_allocator_finalize;
}

/* ------------------------------------------------------------------ */
/* RGA 缓冲导入的缓存                                                  */
/* ------------------------------------------------------------------ */

/* 找到缓存的句柄并挪到最前面；找不到返回 0。 */
rga_buffer_handle_t
colorfix_import_lookup (ColorfixImportCache * cache, dev_t dev, ino_t ino, void *va)
{
  guint i;

  for (i = 0; i < cache->n_imports; i++) {
    ColorfixImport *e = &cache->imports[i];
    if (e->dev == dev && e->ino == ino && e->va == va) {
      ColorfixImport hit = *e;
      memmove (cache->imports + 1, cache->imports, i * sizeof (hit));
      cache->imports[0] = hit;
      return hit.handle;
    }
  }
  return 0;
}

/* 摘掉第 i 项，返回它的句柄（调用方负责释放）。 */
static rga_buffer_handle_t
import_forget (ColorfixImportCache * cache, guint i)
{
  rga_buffer_handle_t handle = cache->imports[i].handle;

  cache->n_imports--;
  memmove (cache->imports + i, cache->imports + i + 1,
      (cache->n_imports - i) * sizeof (cache->imports[0]));
  return handle;
}

void
colorfix_import_forget_va (ColorfixImportCache * cache, void *va)
{
  guint i;

  for (i = 0; i < cache->n_imports; i++) {
    if (cache->imports[i].va == va) {
      releasebuffer_handle (import_forget (cache, i));
      return;
    }
  }
}

/* 记下一个新导入的句柄。缓存满了就淘汰（并释放）最久没用的那一项。 */
rga_buffer_handle_t
colorfix_import_remember (ColorfixImportCache * cache, dev_t dev, ino_t ino,
    void *va, rga_buffer_handle_t handle)
{
  guint i;

  if (!handle)
    return 0;
  for (i = 0; i < cache->n_imports; i++) {
    if (cache->imports[i].dev == dev && cache->imports[i].ino == ino
        && cache->imports[i].va == va) {
      releasebuffer_handle (handle);   /* 重复导入：留下已经缓存的那个 */
      return cache->imports[i].handle;
    }
  }
  if (cache->n_imports == COLORFIX_MAX_IMPORTS)
    releasebuffer_handle (import_forget (cache, COLORFIX_MAX_IMPORTS - 1));
  memmove (cache->imports + 1, cache->imports,
      cache->n_imports * sizeof (cache->imports[0]));
  cache->imports[0].dev = dev;
  cache->imports[0].ino = ino;
  cache->imports[0].va = va;
  cache->imports[0].handle = handle;
  cache->n_imports++;
  return handle;
}

void
colorfix_import_release_all (ColorfixImportCache * cache)
{
  guint i;

  for (i = 0; i < cache->n_imports; i++)
    releasebuffer_handle (cache->imports[i].handle);
  cache->n_imports = 0;
}

rga_buffer_handle_t
colorfix_import_fd (ColorfixImportCache * cache, gint fd, guint wstride,
    guint hstride, gint format)
{
  struct stat sb;
  im_handle_param_t param;

  if (fd < 0 || fstat (fd, &sb) < 0)
    return 0;
  rga_buffer_handle_t handle = colorfix_import_lookup (cache, sb.st_dev, sb.st_ino, NULL);
  if (handle)
    return handle;
  param.width = wstride;
  param.height = hstride;
  param.format = format;
  return colorfix_import_remember (cache, sb.st_dev, sb.st_ino, NULL,
      importbuffer_fd (fd, &param));
}

/* ------------------------------------------------------------------ */
/* 两个元素共用的小工具                                                */
/* ------------------------------------------------------------------ */

guint
colorfix_vstride (guint height)
{
  return GST_ROUND_UP_16 (height);
}

void
colorfix_add_video_meta (GstBuffer * outbuf, guint width, guint height,
    guint vstride)
{
  /* gst_buffer_add_video_meta_full 不管 n_planes 是几，都会读满 GST_VIDEO_MAX_PLANES 项。 */
  gsize offsets[GST_VIDEO_MAX_PLANES] = { 0, (gsize) width * vstride, 0, 0 };
  gint strides[GST_VIDEO_MAX_PLANES] = { (gint) width, (gint) width, 0, 0 };

  gst_buffer_add_video_meta_full (outbuf, GST_VIDEO_FRAME_FLAG_NONE,
      GST_VIDEO_FORMAT_NV12, width, height, 2, offsets, strides);
}

gboolean
colorfix_configure_pool (GstBufferPool ** pool, gsize * pool_size,
    GstAllocator ** allocator, GstCaps * outcaps)
{
  GstVideoInfo info;
  GstStructure *config;
  GstAllocationParams params;
  gsize size;

  if (!gst_video_info_from_caps (&info, outcaps))
    return FALSE;
  /* 缓冲区大小按 16 对齐后的宽高算，编码器用它来检查缓冲够不够。 */
  size = (gsize) GST_ROUND_UP_16 (info.width) * colorfix_vstride (info.height) * 3 / 2;

  if (*allocator == NULL)
    *allocator = GST_ALLOCATOR (g_object_new (COLORFIX_TYPE_HEAP_ALLOCATOR_IMPL, NULL));
  if (*pool == NULL || *pool_size != size) {
    if (*pool)
      gst_object_unref (*pool);
    *pool = gst_buffer_pool_new ();
    config = gst_buffer_pool_get_config (*pool);
    gst_allocation_params_init (&params);
    gst_buffer_pool_config_set_params (config, outcaps, size, 4, 0);
    gst_buffer_pool_config_set_allocator (config, *allocator, &params);
    if (!gst_buffer_pool_set_config (*pool, config)) {
      GST_ERROR ("failed to configure output pool");
      gst_object_unref (*pool);
      *pool = NULL;
      return FALSE;
    }
    *pool_size = size;
    GST_DEBUG ("new output pool, %" G_GSIZE_FORMAT " bytes/buffer", size);
  }
  return TRUE;
}

/* ------------------------------------------------------------------ */
/* 插件                                                                */
/* ------------------------------------------------------------------ */

static gboolean
plugin_init (GstPlugin * plugin)
{
  GST_DEBUG_CATEGORY_INIT (colorfix_debug, "colorfix", 0,
      "colour fixes before MPP encoding");
  return gst_element_register (plugin, "rgacsc", GST_RANK_NONE, GST_TYPE_RGACSC)
      && gst_element_register (plugin, "yuvrange", GST_RANK_NONE, GST_TYPE_YUVRANGE)
      && gst_element_register (plugin, "nv24align", GST_RANK_NONE, GST_TYPE_NV24_ALIGN);
}

GST_PLUGIN_DEFINE (GST_VERSION_MAJOR, GST_VERSION_MINOR, colorfix,
    "Colour fixes and buffer alignment before Rockchip MPP encoding",
    plugin_init, "0.2", "LGPL", "hdmi-capture", "hdmi-capture")
