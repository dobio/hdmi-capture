/*
 * yuvrange —— 把 NV12 从全范围压到限幅范围，色度矩阵不变。
 *
 * 为什么要它：有的信号源（比如 RGB 范围设成 Full 的 Switch 2）输出全范围的
 * YUV，白是 255、黑是 0。而这个编码器写出的码流没有 VUI，播放器默认按
 * BT.709 限幅范围（白 235、黑 16）解读，于是对比度被拉高、暗部和亮部被裁掉。
 * 所以在进编码器之前先把数值压到限幅范围。
 *
 * 为什么用 CPU：这块 RGA 不支持以 BT.709 全范围 YUV 为输入的转换
 * （头文件里这类组合都标着 not support），GPU 的 glcolorconvert 实测不做范围
 * 转换。NEON 做这件事一帧 4K 约 3 ms，够用。
 */
#include <string.h>

#include <gst/allocators/gstdmabuf.h>
#include <gst/video/video.h>
#include <rga/im2d.h>

#include <gst/video/gstvideofilter.h>

#include "gstcolorfix.h"
#include "gstyuvrange.h"

#if defined(__aarch64__)
#include <arm_neon.h>
#define YUVRANGE_HAVE_NEON 1
#else
#define YUVRANGE_HAVE_NEON 0
#endif

#define GST_TYPE_YUVRANGE_IMPL gst_yuvrange_get_type ()
G_DECLARE_FINAL_TYPE (GstYuvRange, gst_yuvrange, GST, YUVRANGE, GstVideoFilter)

enum
{
  PROP_INPUT_RANGE = 1
};

enum
{
  RANGE_AUTO = 0,
  RANGE_FULL = 1,
  RANGE_LIMITED = 2
};

struct _GstYuvRange
{
  GstVideoFilter parent;

  gint input_range;

  GstVideoInfo in_info;
  guint width;
  guint height;
  guint vstride;
  gboolean convert;        /* FALSE 时直接透传 */

  ColorfixImportCache imports;   /* RGA 的缓冲导入句柄缓存 */
  GstAllocator *heap_allocator;
  GstBufferPool *pool;
  gsize pool_size;
};

G_DEFINE_TYPE (GstYuvRange, gst_yuvrange, GST_TYPE_VIDEO_FILTER);

static GstStaticPadTemplate gst_yuvrange_sink_template =
GST_STATIC_PAD_TEMPLATE ("sink",
    GST_PAD_SINK, GST_PAD_ALWAYS,
    GST_STATIC_CAPS ("video/x-raw, format=(string)NV12"));

static GstStaticPadTemplate gst_yuvrange_src_template =
GST_STATIC_PAD_TEMPLATE ("src",
    GST_PAD_SRC, GST_PAD_ALWAYS,
    GST_STATIC_CAPS ("video/x-raw, format=(string)NV12"));

/* ------------------------------------------------------------------ */
/* 数值换算                                                            */
/* ------------------------------------------------------------------ */

/* out = (in * a + b) / 255，四舍五入。
 *   亮度：a = 219, b = 16 * 255 + 127                  -> 16 + round(in * 219 / 255)
 *   色度：a = 224, b = 128 * (255 - 224) + 127         -> 128 + round((in - 128) * 224 / 255)
 * 除以 255 用 (x * 32897) >> 23 代替：32897 / 2^23 比 1/255 大一点点，
 * x 在这里的取值范围内（最大 61215）结果和真正除法一致，乘积也不会超出 32 位。 */
#define Y_A 219u
#define Y_B (16u * 255u + 127u)
#define C_A 224u
#define C_B (128u * (255u - 224u) + 127u)
#define RECIP 32897u

static inline guint8
range_scale (guint8 v, guint a, guint b)
{
  return (guint8) (((guint) v * a + b) * RECIP >> 23);
}

static void
scale_row (const guint8 * s, guint8 * d, gint n, guint a, guint b)
{
  gint i = 0;
#if YUVRANGE_HAVE_NEON
  const uint16x8_t va = vdupq_n_u16 ((guint16) a);
  const uint32x4_t vb = vdupq_n_u32 (b);
  const uint32x4_t vk = vdupq_n_u32 (RECIP);

  for (; i + 8 <= n; i += 8) {
    uint16x8_t v = vmovl_u8 (vld1_u8 (s + i));
    uint32x4_t lo = vmlal_u16 (vb, vget_low_u16 (v), vget_low_u16 (va));
    uint32x4_t hi = vmlal_u16 (vb, vget_high_u16 (v), vget_high_u16 (va));
    uint16x8_t q;

    lo = vmulq_u32 (lo, vk);
    hi = vmulq_u32 (hi, vk);
    /* vshrn 只支持 1~16 位，所以先做 32 位右移再逐级收窄。 */
    q = vcombine_u16 (vmovn_u32 (vshrq_n_u32 (lo, 23)),
        vmovn_u32 (vshrq_n_u32 (hi, 23)));
    vst1_u8 (d + i, vmovn_u16 (q));
  }
#endif
  for (; i < n; i++)
    d[i] = range_scale (s[i], a, b);
}

/* ------------------------------------------------------------------ */
/* 颜色标记                                                            */
/* ------------------------------------------------------------------ */

/* colorimetry 是「基色:传递:矩阵:范围」。返回最后一段是不是全范围。 */
static gboolean
label_is_full (const gchar * cm)
{
  const gchar *last;

  if (cm == NULL)
    return FALSE;
  last = strrchr (cm, ':');
  last = last ? last + 1 : cm;
  /* 名字写法的 "full"，或 GStreamer 枚举值的 2（GST_VIDEO_COLOR_RANGE_0_255）。 */
  return g_ascii_strcasecmp (last, "full") == 0 || g_strcmp0 (last, "2") == 0;
}

/* 把 colorimetry 的范围一段改成限幅范围。改不了就原样返回 NULL。 */
static gboolean
label_to_limited (const gchar * cm, gchar * out, gsize size)
{
  const gchar *last;

  if (cm == NULL)
    return FALSE;
  last = strrchr (cm, ':');
  last = last ? last + 1 : cm;
  if (g_ascii_strcasecmp (last, "full") == 0) {
    gsize keep = (gsize) (last - cm);
    return g_snprintf (out, size, "%.*slimited", (gint) keep, cm) > 0;
  }
  if (g_strcmp0 (last, "2") == 0) {
    gsize keep = (gsize) (last - cm);
    return g_snprintf (out, size, "%.*s1", (gint) keep, cm) > 0;
  }
  return FALSE;
}

/* ------------------------------------------------------------------ */
/* caps                                                                */
/* ------------------------------------------------------------------ */

static GstCaps *
gst_yuvrange_transform_caps (GstBaseTransform * trans, GstPadDirection direction,
    GstCaps * caps, GstCaps * filter)
{
  GstCaps *res = gst_caps_copy (caps);
  guint i, n = gst_caps_get_size (res);

  for (i = 0; i < n; i++) {
    GstStructure *s = gst_caps_get_structure (res, i);
    const gchar *cm = gst_structure_get_string (s, "colorimetry");

    if (direction == GST_PAD_SINK) {
      /* 转换之后的范围才是对外报的范围。被指定为 limited 时是透传，不能改标签。 */
      gchar limited[64];
      if (GST_YUVRANGE (trans)->input_range != RANGE_LIMITED && label_is_full (cm)
          && label_to_limited (cm, limited, sizeof (limited)))
        gst_structure_set (s, "colorimetry", G_TYPE_STRING, limited, NULL);
    } else if (cm != NULL) {
      /* 上游想报什么范围都行（v4l2src 的标签经常不准），不要去约束它。 */
      gst_structure_remove_fields (s, "colorimetry", NULL);
    }
  }
  if (filter) {
    GstCaps *tmp = gst_caps_intersect_full (res, filter, GST_CAPS_INTERSECT_FIRST);
    gst_caps_unref (res);
    res = tmp;
  }
  return res;
}

static gboolean
gst_yuvrange_set_caps (GstBaseTransform * trans, GstCaps * in, GstCaps * out)
{
  GstYuvRange *self = GST_YUVRANGE (trans);

  if (!GST_BASE_TRANSFORM_CLASS (gst_yuvrange_parent_class)->set_caps (trans, in,
          out))
    return FALSE;
  if (!gst_video_info_from_caps (&self->in_info, in))
    return FALSE;
  if (GST_VIDEO_INFO_FORMAT (&self->in_info) != GST_VIDEO_FORMAT_NV12)
    return FALSE;

  self->width = GST_VIDEO_INFO_WIDTH (&self->in_info);
  self->height = GST_VIDEO_INFO_HEIGHT (&self->in_info);
  self->vstride = colorfix_vstride (self->height);

  switch (self->input_range) {
    case RANGE_FULL:
      self->convert = TRUE;
      break;
    case RANGE_LIMITED:
      self->convert = FALSE;
      break;
    default:
      self->convert = label_is_full (gst_structure_get_string (
          gst_caps_get_structure (in, 0), "colorimetry"));
      break;
  }
  /* 不用转换时就原样透传，省掉拷贝。 */
  gst_base_transform_set_passthrough (trans, !self->convert);
  GST_INFO_OBJECT (self, "%" G_GUINT32_FORMAT "x%" G_GUINT32_FORMAT
      ", input range %s -> %s", self->width, self->height,
      self->input_range == RANGE_FULL ? "full" :
      self->input_range == RANGE_LIMITED ? "limited" : "auto",
      self->convert ? "compressed to limited range" : "passthrough");
  return TRUE;
}

static gboolean
gst_yuvrange_decide_allocation (GstBaseTransform * trans, GstQuery * query)
{
  GstYuvRange *self = GST_YUVRANGE (trans);
  GstCaps *outcaps = NULL;
  GstAllocationParams params;

  gst_query_parse_allocation (query, &outcaps, NULL);
  if (outcaps == NULL)
    return FALSE;
  if (!colorfix_configure_pool (&self->pool, &self->pool_size,
          &self->heap_allocator, outcaps))
    return FALSE;
  /* 这个元素的输出来自自己的 dma-buf 池：丢掉查询里带来的上游池。 */
  while (gst_query_get_n_allocation_pools (query) > 0)
    gst_query_remove_nth_allocation_pool (query, 0);
  while (gst_query_get_n_allocation_params (query) > 0)
    gst_query_remove_nth_allocation_param (query, 0);
  /* add_allocation_param() 同时登记分配器本身。 */
  gst_allocation_params_init (&params);
  gst_query_add_allocation_param (query, self->heap_allocator, &params);
  gst_query_add_allocation_pool (query, self->pool, self->pool_size, 4, 0);
  return TRUE;
}

/* ------------------------------------------------------------------ */
/* 转换                                                                */
/* ------------------------------------------------------------------ */

/* 采集卡的 dma-buf 映射给 CPU 之后读起来很慢（实测约 1 GB/s：4K 一帧光读就要
 * 13 ms，跟不上 60 fps）。所以先让 RGA 把帧拷进输出缓冲——那是普通内存，CPU
 * 读起来快——再在输出缓冲上原地转换。 */
static gboolean
rga_copy_into (GstYuvRange * self, GstBuffer * inbuf, GstBuffer * outbuf,
    gint y_stride, guint src_vstride)
{
  GstMemory *imem = gst_buffer_peek_memory (inbuf, 0);
  GstMemory *omem = gst_buffer_peek_memory (outbuf, 0);
  rga_buffer_handle_t sh, dh;
  rga_buffer_t src, dst;
  im_rect rect = {};
  gint fd = gst_is_dmabuf_memory (imem) ? gst_dmabuf_memory_get_fd (imem) : -1;

  if (fd < 0 || !gst_is_dmabuf_memory (omem))
    return FALSE;
  sh = colorfix_import_fd (&self->imports, fd, (guint) y_stride, src_vstride,
      RK_FORMAT_YCbCr_420_SP);
  dh = colorfix_import_fd (&self->imports, gst_dmabuf_memory_get_fd (omem),
      self->width, self->vstride, RK_FORMAT_YCbCr_420_SP);
  if (!sh || !dh)
    return FALSE;
  src = wrapbuffer_handle (sh, (int) self->width, (int) self->height,
      RK_FORMAT_YCbCr_420_SP, y_stride, (int) src_vstride);
  dst = wrapbuffer_handle (dh, (int) self->width, (int) self->height,
      RK_FORMAT_YCbCr_420_SP, (int) self->width, (int) self->vstride);
  return improcess (src, dst, {}, rect, rect, rect, IM_SYNC) == IM_STATUS_SUCCESS;
}

static GstFlowReturn
gst_yuvrange_transform (GstBaseTransform * trans, GstBuffer * inbuf,
    GstBuffer * outbuf)
{
  GstYuvRange *self = GST_YUVRANGE (trans);
  const guint w = self->width, h = self->height;
  GstVideoMeta *meta = gst_buffer_get_video_meta (inbuf);
  gint y_stride, c_stride, yoff, coff;
  guint src_vstride;
  GstMapInfo imap, omap;
  const guint8 *sy, *sc;
  guint8 *dy, *dc;
  guint y;
  gboolean copied;        /* TRUE：输入已经被 RGA 拷进输出缓冲，就地转换 */

  if (meta && meta->n_planes >= 2) {
    y_stride = meta->stride[0];
    c_stride = meta->stride[1];
    yoff = (gint) meta->offset[0];
    coff = (gint) meta->offset[1];
  } else {
    y_stride = GST_VIDEO_INFO_PLANE_STRIDE (&self->in_info, 0);
    c_stride = GST_VIDEO_INFO_PLANE_STRIDE (&self->in_info, 1);
    yoff = (gint) GST_VIDEO_INFO_PLANE_OFFSET (&self->in_info, 0);
    coff = (gint) GST_VIDEO_INFO_PLANE_OFFSET (&self->in_info, 1);
  }
  /* 色度平面离亮度平面开头多少行亮度（驱动可能把高度也补齐过）。 */
  src_vstride = y_stride > 0 && coff > yoff ? (guint) (coff - yoff) / (guint) y_stride : h;

  copied = rga_copy_into (self, inbuf, outbuf, y_stride, src_vstride);
  if (!gst_buffer_map (outbuf, &omap,
          copied ? GST_MAP_READWRITE : (GstMapFlags) GST_MAP_WRITE)) {
    GST_ELEMENT_ERROR (trans, RESOURCE, READ, ("cannot map YUV buffers"), (NULL));
    return GST_FLOW_ERROR;
  }
  if (copied) {
    /* 映射的时候 GStreamer 已经让 CPU 缓存和 RGA 刚写的内容同步过了。 */
    sy = sc = NULL;
    dy = omap.data;
    dc = omap.data + (gsize) w * self->vstride;
  } else {
    /* 没用上 RGA：直接读输入缓冲。测试信号和普通内存走这里。 */
    if (!gst_buffer_map (inbuf, &imap, GST_MAP_READ)) {
      gst_buffer_unmap (outbuf, &omap);
      GST_ELEMENT_ERROR (trans, RESOURCE, READ, ("cannot map YUV buffers"), (NULL));
      return GST_FLOW_ERROR;
    }
    sy = imap.data + yoff;
    sc = imap.data + coff;
    dy = omap.data;
    dc = omap.data + (gsize) w * self->vstride;
  }

  if (copied) {
    for (y = 0; y < h; y++)
      scale_row (dy + (gsize) y * w, dy + (gsize) y * w, (gint) w, Y_A, Y_B);
    for (y = 0; y < h / 2; y++)
      scale_row (dc + (gsize) y * w, dc + (gsize) y * w, (gint) w, C_A, C_B);
  } else {
    for (y = 0; y < h; y++)
      scale_row (sy + (gsize) y * y_stride, dy + (gsize) y * w, (gint) w, Y_A, Y_B);
    for (y = 0; y < h / 2; y++)
      scale_row (sc + (gsize) y * c_stride, dc + (gsize) y * w, (gint) w, C_A, C_B);
  }

  /* unmap 时 GStreamer 会做 dma-buf 的 CPU/设备同步，编码器才读得到刚写的字节。 */
  gst_buffer_unmap (outbuf, &omap);
  if (!copied)
    gst_buffer_unmap (inbuf, &imap);

  if (self->vstride != h)
    colorfix_add_video_meta (outbuf, w, h, self->vstride);
  return GST_FLOW_OK;
}

static gboolean
gst_yuvrange_stop (GstBaseTransform * trans)
{
  colorfix_import_release_all (&GST_YUVRANGE (trans)->imports);
  /* 父类 GstVideoFilter 没有实现 stop()，可能为空，不能直接调。 */
  if (GST_BASE_TRANSFORM_CLASS (gst_yuvrange_parent_class)->stop)
    return GST_BASE_TRANSFORM_CLASS (gst_yuvrange_parent_class)->stop (trans);
  return TRUE;
}

/* ------------------------------------------------------------------ */
/* 样板代码                                                            */
/* ------------------------------------------------------------------ */

static void
gst_yuvrange_set_property (GObject * object, guint prop_id, const GValue * value,
    GParamSpec * pspec)
{
  GstYuvRange *self = GST_YUVRANGE (object);

  switch (prop_id) {
    case PROP_INPUT_RANGE:
      self->input_range = g_value_get_enum (value);
      break;
    default:
      G_OBJECT_WARN_INVALID_PROPERTY_ID (object, prop_id, pspec);
      break;
  }
}

static void
gst_yuvrange_get_property (GObject * object, guint prop_id, GValue * value,
    GParamSpec * pspec)
{
  GstYuvRange *self = GST_YUVRANGE (object);

  switch (prop_id) {
    case PROP_INPUT_RANGE:
      g_value_set_enum (value, self->input_range);
      break;
    default:
      G_OBJECT_WARN_INVALID_PROPERTY_ID (object, prop_id, pspec);
      break;
  }
}

static void
gst_yuvrange_finalize (GObject * obj)
{
  GstYuvRange *self = GST_YUVRANGE (obj);

  colorfix_import_release_all (&self->imports);
  if (self->pool)
    gst_object_unref (self->pool);
  if (self->heap_allocator)
    gst_object_unref (self->heap_allocator);
  G_OBJECT_CLASS (gst_yuvrange_parent_class)->finalize (obj);
}

static void
gst_yuvrange_init (GstYuvRange * self)
{
  self->input_range = RANGE_AUTO;
}

static void
gst_yuvrange_class_init (GstYuvRangeClass * klass)
{
  static const GEnumValue range_values[] = {
    {RANGE_AUTO, "Auto", "auto"},
    {RANGE_FULL, "Full", "full"},
    {RANGE_LIMITED, "Limited", "limited"},
    {0, NULL, NULL}
  };
  GObjectClass *gobject_class = G_OBJECT_CLASS (klass);
  GstBaseTransformClass *gstbasetransform_class = GST_BASE_TRANSFORM_CLASS (klass);
  GstElementClass *element_class = GST_ELEMENT_CLASS (klass);

  gobject_class->set_property = gst_yuvrange_set_property;
  gobject_class->get_property = gst_yuvrange_get_property;
  gobject_class->finalize = gst_yuvrange_finalize;
  g_object_class_install_property (gobject_class, PROP_INPUT_RANGE,
      g_param_spec_enum ("input-range", "Input range",
          "Range of the incoming NV12 signal (auto = read it from the upstream "
          "caps colorimetry)",
          g_enum_register_static ("GstYuvRangeInputRange", range_values),
          RANGE_AUTO,
          (GParamFlags) (G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS |
              GST_PARAM_MUTABLE_READY)));

  gst_element_class_add_static_pad_template (element_class,
      &gst_yuvrange_sink_template);
  gst_element_class_add_static_pad_template (element_class,
      &gst_yuvrange_src_template);
  gst_element_class_set_static_metadata (element_class, "NV12 full to limited range",
      "Filter/Converter/Video",
      "Compresses full-range NV12 to limited range with the CPU, keeping the "
      "colour matrix",
      "hdmi-capture");

  /* 和 rgacsc 一样：GstVideoFilter 继承了 in-place 方法，不清掉的话基类会复用
   * 输入缓冲，transform() 不会被调用。 */
  gstbasetransform_class->transform_ip = NULL;
  gstbasetransform_class->transform_caps = GST_DEBUG_FUNCPTR (gst_yuvrange_transform_caps);
  gstbasetransform_class->set_caps = GST_DEBUG_FUNCPTR (gst_yuvrange_set_caps);
  gstbasetransform_class->decide_allocation = GST_DEBUG_FUNCPTR (gst_yuvrange_decide_allocation);
  gstbasetransform_class->transform = GST_DEBUG_FUNCPTR (gst_yuvrange_transform);
  gstbasetransform_class->stop = GST_DEBUG_FUNCPTR (gst_yuvrange_stop);
}
