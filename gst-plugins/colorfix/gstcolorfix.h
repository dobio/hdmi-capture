/* colorfix 插件里两个元素共用的东西。 */
#ifndef GST_COLORFIX_H
#define GST_COLORFIX_H

#include <sys/types.h>

#include <gst/gst.h>
#include <rga/im2d.h>

G_BEGIN_DECLS

/* RGA 缓冲导入的缓存。同一块 dma-buf 每帧都会再来，导入一次要一次 ioctl，
 * 所以把句柄留住复用；满了就淘汰（并释放）最久没用的那个。
 * 纯数组：GLib 把实例清零，不会调用成员的构造函数。 */
#define COLORFIX_MAX_IMPORTS 64

typedef struct
{
  dev_t dev;
  ino_t ino;                /* dma-buf 的身份；导入普通内存时都是 0 */
  void *va;                 /* 只在导入自己的普通内存时非 NULL */
  rga_buffer_handle_t handle;
} ColorfixImport;

typedef struct
{
  ColorfixImport imports[COLORFIX_MAX_IMPORTS];   /* 最近用过的排在前面 */
  guint n_imports;
} ColorfixImportCache;

/* 找到缓存的句柄；找不到返回 0。 */
rga_buffer_handle_t colorfix_import_lookup (ColorfixImportCache * cache,
    dev_t dev, ino_t ino, void *va);
/* 记下一个新导入的句柄；handle 为 0 时什么也不做。 */
rga_buffer_handle_t colorfix_import_remember (ColorfixImportCache * cache,
    dev_t dev, ino_t ino, void *va, rga_buffer_handle_t handle);
/* 释放（并忘掉）按地址导入的某个句柄。 */
void colorfix_import_forget_va (ColorfixImportCache * cache, void *va);
void colorfix_import_release_all (ColorfixImportCache * cache);
/* 按 fd 导入 dma-buf，带缓存。失败返回 0。 */
rga_buffer_handle_t colorfix_import_fd (ColorfixImportCache * cache, gint fd,
    guint wstride, guint hstride, gint format);

/* 调试类别只建一次，放在 gstcolorfix.cpp 里定义和初始化。 */
GST_DEBUG_CATEGORY_EXTERN (colorfix_debug);
#define GST_CAT_DEFAULT colorfix_debug

/* 从系统 dma-heap 分配 dma-buf 的分配器。
 *
 * 两个元素的输出都要零拷贝交给 MPP 编码器，而编码器只认 dma-buf 内存，
 * 所以输出缓冲一律从这里分配。 */
#define COLORFIX_TYPE_HEAP_ALLOCATOR (colorfix_heap_allocator_get_type ())
GType colorfix_heap_allocator_get_type (void);

/* 给输出缓冲的布局：MPP 要求帧高度按 16 对齐（1080 -> 1088），色度平面排在
 * 那么多行亮度之后。vstride 不是默认的紧凑布局时，要附一个 video meta 说明。 */
guint colorfix_vstride (guint height);
void colorfix_add_video_meta (GstBuffer * outbuf, guint width, guint height,
    guint vstride);
/* 配置一个带 dma-heap 分配器的输出池。outcaps 是输出 caps，返回池和每块大小。 */
gboolean colorfix_configure_pool (GstBufferPool ** pool, gsize * pool_size,
    GstAllocator ** allocator, GstCaps * outcaps);

G_END_DECLS

#endif
