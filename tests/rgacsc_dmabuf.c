/*
 * rgacsc 的 dma-buf 输入测试：v4l2src 给 rgacsc 的就是 dma-buf，这里用同样的
 * 方式喂帧，核对输出颜色。顺带覆盖「行跨度不是 3 的倍数」时的重排分支。
 *
 *   make -C tests rgacsc_dmabuf            编译
 *   tests/rgacsc_dmabuf [宽 高 [跨度]]      跨度省略时为 宽*3
 *
 * 退出码 0 表示全部颜色都在容差之内。
 */
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#include <gst/gst.h>
#include <gst/app/gstappsrc.h>
#include <gst/app/gstappsink.h>
#include <gst/allocators/gstdmabuf.h>
#include <gst/allocators/gstfdmemory.h>
#include <gst/video/video.h>
#include <gst/video/gstvideometa.h>
#include <linux/dma-heap.h>

#define TOLERANCE 3
#define FRAMES 4              /* 每种颜色推几帧再取样，让元素先跑起来 */
#define RANGE_FULL 1
#define RANGE_LIMITED 2

/* 注意：struct 里的字节顺序是 B,G,R，打印时写成 RGB。 */
typedef struct
{
  const char *name;
  unsigned char b, g, r;
} Colour;

static const Colour full[] = {
  {"白", 255, 255, 255}, {"黑", 0, 0, 0}, {"红", 0, 0, 255},
  {"绿", 0, 255, 0}, {"蓝", 255, 0, 0}, {"灰", 128, 128, 128},
};
static const Colour limited[] = {
  {"白(235)", 235, 235, 235}, {"黑(16)", 16, 16, 16},
  {"红(235,16,16)", 16, 16, 235}, {"绿(16,235,16)", 16, 235, 16},
  {"蓝(16,16,235)", 235, 16, 16},
};

static int heap_fd = -1;

static int heap_alloc (size_t size)
{
  struct dma_heap_allocation_data data;

  memset (&data, 0, sizeof (data));
  data.len = size;
  data.fd_flags = O_CLOEXEC | O_RDWR;
  if (heap_fd < 0)
    heap_fd = open ("/dev/dma_heap/system", O_RDWR | O_CLOEXEC);
  if (heap_fd < 0 || ioctl (heap_fd, DMA_HEAP_IOCTL_ALLOC, &data) < 0) {
    perror ("dma_heap alloc");
    return -1;
  }
  return data.fd;
}

/* 用一块 dma-buf 装一帧纯色，交给 appsrc。stride 可以比 宽*3 大（带填充）。 */
static gboolean push_frame (GstElement * appsrc, int w, int h, int stride,
    const Colour * c)
{
  size_t size = (size_t) stride * h;
  int fd = heap_alloc (size);
  unsigned char *va;
  GstMemory *mem;
  GstBuffer *buf;

  if (fd < 0)
    return FALSE;
  va = mmap (NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
  if (va == MAP_FAILED) {
    perror ("mmap");
    close (fd);
    return FALSE;
  }
  memset (va, 0xEE, size);      /* 填充区写个显眼的值，读错地方就会被发现 */
  for (int y = 0; y < h; y++) {
    unsigned char *line = va + (size_t) y * stride;
    for (int x = 0; x < w; x++) {
      line[x * 3 + 0] = c->b;
      line[x * 3 + 1] = c->g;
      line[x * 3 + 2] = c->r;
    }
  }
  munmap (va, size);

  /* 这块内存接管 fd，释放时会把它关掉。 */
  mem = gst_dmabuf_allocator_alloc_with_flags (gst_dmabuf_allocator_new (), fd,
      size, GST_FD_MEMORY_FLAG_NONE);
  buf = gst_buffer_new ();
  gst_buffer_append_memory (buf, mem);
  if (stride != w * 3) {
    /* gst_buffer_add_video_meta_full 会读满 GST_VIDEO_MAX_PLANES 项。 */
    gsize offset[GST_VIDEO_MAX_PLANES] = { 0, 0, 0, 0 };
    gint strides[GST_VIDEO_MAX_PLANES] = { stride, 0, 0, 0 };
    gst_buffer_add_video_meta_full (buf, GST_VIDEO_FRAME_FLAG_NONE,
        GST_VIDEO_FORMAT_BGR, w, h, 1, offset, strides);
  }
  gst_app_src_push_buffer (GST_APP_SRC (appsrc), buf);
  return TRUE;
}

/* 期望值：Full 范围输入 → BT.709 limited；Limited 输入 → BT.601 的 full 公式
 * 直接作用在原值上（等效于做了范围展开）。 */
static void expected (const Colour * c, int range, int *yuv)
{
  double Y, Cb, Cr;

  if (range == RANGE_FULL) {
    double ye = 0.2126 * c->r + 0.7152 * c->g + 0.0722 * c->b;
    Y = 16 + 219.0 / 255 * ye;
    Cb = 128 + 224.0 / 255 * (c->b - ye) / 1.8556;
    Cr = 128 + 224.0 / 255 * (c->r - ye) / 1.5748;
  } else {
    Y = 0.299 * c->r + 0.587 * c->g + 0.114 * c->b;
    Cb = 128 + 0.564 * (c->b - Y);
    Cr = 128 + 0.713 * (c->r - Y);
  }
  yuv[0] = (int) (Y + 0.5);
  yuv[1] = (int) (Cb + 0.5);
  yuv[2] = (int) (Cr + 0.5);
}

/* 取一帧正中间像素的 Y/U/V。失败时返回 FALSE。 */
static gboolean pull_yuv (GstElement * sink, int w, int h, int *yuv)
{
  GstSample *sample;
  GstVideoInfo info;
  GstMapInfo map;
  int x = w / 2, y = h / 2, cw = w / 2, ch = h / 2;
  const guint8 *d;
  gboolean ok = FALSE;

  sample = gst_app_sink_try_pull_sample (GST_APP_SINK (sink), 2 * GST_SECOND);
  if (sample == NULL)
    return FALSE;
  if (gst_video_info_from_caps (&info, gst_sample_get_caps (sample)) &&
      gst_buffer_map (gst_sample_get_buffer (sample), &map, GST_MAP_READ)) {
    d = map.data;
    yuv[0] = d[y * w + x];
    yuv[1] = d[w * h + (y / 2) * cw + x / 2];
    yuv[2] = d[w * h + cw * ch + (y / 2) * cw + x / 2];
    gst_buffer_unmap (gst_sample_get_buffer (sample), &map);
    ok = TRUE;
  }
  gst_sample_unref (sample);
  return ok;
}

/* 跑一轮：按 range 建一条管线，推几种纯色，返回超出容差的项数。 */
static int run_pass (int w, int h, int stride, const Colour * list, size_t n,
    int range)
{
  gchar *desc;
  GstElement *pipeline, *src, *sink, *csc;
  GstCaps *caps;
  GError *error = NULL;
  int bad = 0;

  /* 输入范围要在开流前设好，所以每一轮各建一条管线。 */
  desc = g_strdup_printf ("appsrc name=src is-live=true format=time "
      "caps=\"video/x-raw,format=BGR,width=%d,height=%d\" ! rgacsc name=csc ! "
      "videoconvert ! video/x-raw,format=I420 ! appsink name=sink sync=false",
      w, h);
  pipeline = gst_parse_launch (desc, &error);
  g_free (desc);
  if (error != NULL) {
    fprintf (stderr, "管线创建失败（rgacsc 插件编译了吗？）: %s\n", error->message);
    g_error_free (error);
    return (int) n;
  }
  src = gst_bin_get_by_name (GST_BIN (pipeline), "src");
  sink = gst_bin_get_by_name (GST_BIN (pipeline), "sink");
  csc = gst_bin_get_by_name (GST_BIN (pipeline), "csc");
  caps = gst_caps_new_simple ("video/x-raw", "format", G_TYPE_STRING, "BGR",
      "width", G_TYPE_INT, w, "height", G_TYPE_INT, h, NULL);
  g_object_set (src, "caps", caps, NULL);
  gst_caps_unref (caps);
  g_object_set (csc, "input-range", range, NULL);
  gst_element_set_state (pipeline, GST_STATE_PLAYING);

  for (size_t i = 0; i < n; i++) {
    int want[3], got[3] = { -1, -1, -1 };
    gboolean ok = FALSE;

    for (int f = 0; f < FRAMES; f++) {
      if (!push_frame (src, w, h, stride, &list[i]))
        break;
      if (f == FRAMES - 1)
        ok = pull_yuv (sink, w, h, got);
      else if (gst_app_sink_try_pull_sample (GST_APP_SINK (sink),
              2 * GST_SECOND) == NULL)
        break;
    }
    expected (&list[i], range, want);
    ok = ok && abs (got[0] - want[0]) <= TOLERANCE
        && abs (got[1] - want[1]) <= TOLERANCE
        && abs (got[2] - want[2]) <= TOLERANCE;
    bad += !ok;
    printf ("%s\t%-14s RGB(%3d,%3d,%3d) -> YUV(%3d,%3d,%3d)  期望(%3d,%3d,%3d)  %s\n",
        ok ? "OK  " : "FAIL", list[i].name, list[i].r, list[i].g, list[i].b,
        got[0], got[1], got[2], want[0], want[1], want[2],
        range == RANGE_FULL ? "BT.709 limited" : "层次展开，BT.601");
  }

  gst_element_set_state (pipeline, GST_STATE_NULL);
  gst_object_unref (pipeline);
  return bad;
}

int main (int argc, char **argv)
{
  int w = argc > 2 ? atoi (argv[1]) : 1920;
  int h = argc > 2 ? atoi (argv[2]) : 1080;
  int stride = argc > 3 ? atoi (argv[3]) : w * 3;
  int bad;

  gst_init (&argc, &argv);
  gst_registry_scan_path (gst_registry_get (), PLUGINS_DIR);

  bad = run_pass (w, h, stride, full, G_N_ELEMENTS (full), RANGE_FULL);
  bad += run_pass (w, h, stride, limited, G_N_ELEMENTS (limited), RANGE_LIMITED);

  if (heap_fd >= 0)
    close (heap_fd);
  printf ("%dx%d 跨度 %d%s：%s\n", w, h, stride,
      stride != w * 3 ? "（带填充，走重排分支）" : "",
      bad ? "有超出容差的项" : "全部通过");
  return bad ? 1 : 0;
}
