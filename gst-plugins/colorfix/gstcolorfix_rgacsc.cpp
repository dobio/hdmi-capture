/*
 * rgacsc — RGB (BGR888) → NV12 colour-space conversion on Rockchip RGA (im2d API).
 *
 * rgacsc 是 colorfix 插件里的一个元素（插件入口在 gstcolorfix.cpp）。
 *
 * rgacsc 是 colorfix 插件里的一个元素，插件入口在 gstcolorfix.cpp。
 *
 * Why this element exists: the MPP hardware encoder converts RGB with a fixed
 * BT.601 matrix and assumes full-range input.  Doing the conversion in RGA
 * instead gives:
 *   - full-range RGB  → NV12 with the BT.709 matrix (correct for HD content)
 *   - limited  RGB    → NV12 with correct black/white levels (BT.601 matrix)
 *
 * Buffers travel as dma-buf file descriptors on both sides, so the frame is
 * never copied through the CPU unless the input stride is not a multiple of 3.
 */
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

#include <gst/gst.h>
#include <gst/allocators/gstdmabuf.h>
#include <gst/video/video.h>
#include <gst/video/gstvideofilter.h>
#include <rga/im2d.h>

#define PACKAGE "rgacsc"

#include "gstcolorfix.h"
#include "gstcolorfix_rgacsc.h"

G_DECLARE_FINAL_TYPE (GstRgaCsc, gst_rgacsc, GST, RGACSC, GstVideoFilter)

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

struct _GstRgaCsc
{
  GstVideoFilter parent;

  gint input_range;

  GstVideoInfo in_info;
  GstVideoInfo out_info;
  guint width;
  guint height;
  guint vstride;             /* 16-aligned height the encoder expects */
  gboolean in_limited;
  gint mode;                /* IM_RGB_TO_YUV_* */

  ColorfixImportCache imports;   /* RGA 的缓冲导入句柄缓存，见 gstcolorfix.h */
  void *pack_buf;                   /* input repack fallback */
  gsize pack_size;

  GstAllocator *heap_allocator;
  GstBufferPool *pool;
  gsize pool_size;
};

G_DEFINE_TYPE (GstRgaCsc, gst_rgacsc, GST_TYPE_VIDEO_FILTER);

/* ------------------------------------------------------------------ */
/* Import cache                                                        */
/* ------------------------------------------------------------------ */

/* ------------------------------------------------------------------ */
/* Caps negotiation                                                    */
/* ------------------------------------------------------------------ */

static GstStaticPadTemplate gst_rgacsc_sink_template =
GST_STATIC_PAD_TEMPLATE ("sink",
    GST_PAD_SINK, GST_PAD_ALWAYS,
    GST_STATIC_CAPS (GST_VIDEO_CAPS_MAKE ("BGR")));

static GstStaticPadTemplate gst_rgacsc_src_template =
GST_STATIC_PAD_TEMPLATE ("src",
    GST_PAD_SRC, GST_PAD_ALWAYS,
    GST_STATIC_CAPS (GST_VIDEO_CAPS_MAKE ("NV12")));

/* Is one "colorimetry" value limited range?
 * GStreamer normalises RGB colorimetry to full range when it parses it, so
 * look at the raw string as well ("...:limited"). */
static gboolean
value_is_limited (const GValue * v)
{
  GstVideoColorimetry cim;
  const gchar *str = g_value_get_string (v);
  gboolean limited = FALSE;
  gchar **tok;
  gint i;

  if (!str)
    return FALSE;
  if (gst_video_colorimetry_from_string (&cim, str)
      && cim.range == GST_VIDEO_COLOR_RANGE_16_235)
    limited = TRUE;
  tok = g_strsplit (str, ":", -1);
  for (i = 0; tok && tok[i]; i++) {
    if (!g_ascii_strcasecmp (tok[i], "limited"))
      limited = TRUE;
  }
  g_strfreev (tok);
  return limited;
}

static void
range_of_structure (const GstStructure * s, gboolean * all_limited,
    gboolean * any_limited)
{
  const GValue *v = gst_structure_get_value (s, "colorimetry");

  *all_limited = TRUE;
  *any_limited = FALSE;
  if (v == NULL) {
    *all_limited = FALSE;
  } else if (GST_VALUE_HOLDS_LIST (v)) {
    guint i, n = gst_value_list_get_size (v);
    if (n == 0)
      *all_limited = FALSE;
    for (i = 0; i < n; i++)
      if (value_is_limited (gst_value_list_get_value (v, i)))
      *any_limited = TRUE;
    else
      *all_limited = FALSE;
  } else if (value_is_limited (v)) {
    *any_limited = TRUE;
  } else {
    *all_limited = FALSE;
  }
}

static GstCaps *
gst_rgacsc_transform_caps (GstBaseTransform * trans, GstPadDirection direction,
    GstCaps * caps, GstCaps * filter)
{
  GstRgaCsc *self = GST_RGACSC (trans);
  GstCaps *res = gst_caps_copy (caps);
  GstStructure *s = gst_caps_get_structure (res, 0);

  if (direction == GST_PAD_SINK) {
    gboolean all_limited, any_limited;
    gint range = self->input_range;

    if (range == RANGE_AUTO) {
      /* The sink caps are upstream's proposal: read the range out of them
       * before we replace the colour fields with our own. */
      range_of_structure (s, &all_limited, &any_limited);
      if (any_limited && all_limited)
        range = RANGE_LIMITED;
      else if (!any_limited)
        range = RANGE_FULL;
    }
    switch (range) {
      case RANGE_FULL:
        gst_structure_set (s, "colorimetry", G_TYPE_STRING, "bt709", NULL);
        break;
      case RANGE_LIMITED:
        gst_structure_set (s, "colorimetry", G_TYPE_STRING, "bt601", NULL);
        break;
      default:            /* mixed or unknown: let downstream pick */
        gst_structure_set (s, "colorimetry", G_TYPE_STRING, "bt709", "bt601",
            NULL);
        break;
    }
    gst_structure_set (s, "format", G_TYPE_STRING, "NV12", NULL);
    gst_structure_remove_fields (s, "chroma-site", NULL);
  } else {
    gst_structure_set (s, "format", G_TYPE_STRING, "BGR", NULL);
    gst_structure_remove_fields (s, "colorimetry", "chroma-site", NULL);
  }

  if (filter) {
    GstCaps *tmp =
        gst_caps_intersect_full (res, filter, GST_CAPS_INTERSECT_FIRST);
    gst_caps_unref (res);
    res = tmp;
  }
  return res;
}

static gboolean
gst_rgacsc_set_caps (GstBaseTransform * trans, GstCaps * in, GstCaps * out)
{
  GstRgaCsc *self = GST_RGACSC (trans);
  const GValue *v;

  if (!GST_BASE_TRANSFORM_CLASS (gst_rgacsc_parent_class)->set_caps (trans, in,
          out))
    return FALSE;
  if (!gst_video_info_from_caps (&self->in_info, in)
      || !gst_video_info_from_caps (&self->out_info, out))
    return FALSE;

  self->width = GST_VIDEO_INFO_WIDTH (&self->in_info);
  self->height = GST_VIDEO_INFO_HEIGHT (&self->in_info);
  /* MPP pads the frame height to a multiple of 16 (1080 -> 1088) and puts the
   * UV plane after that many luma rows.  Lay our buffers out the same way and
   * describe it with a video meta, and the encoder can use them as they are. */
  self->vstride = GST_ROUND_UP_16 (self->height);

  switch (self->input_range) {
    case RANGE_FULL:
      self->in_limited = FALSE;
      break;
    case RANGE_LIMITED:
      self->in_limited = TRUE;
      break;
    default:
      v = gst_structure_get_value (gst_caps_get_structure (in, 0),
          "colorimetry");
      self->in_limited = v ? value_is_limited (v) : FALSE;
      break;
  }

  if (self->in_limited) {
    /* The BT.601 full-range formula applied to limited-range values equals
     * the BT.601 limited-range encoding of the expanded signal, so the levels
     * come out right.  librga has no limited-RGB input mode, so the matrix
     * stays 601. */
    self->mode = IM_RGB_TO_YUV_BT601_FULL;
  } else {
    self->mode = IM_RGB_TO_YUV_BT709_LIMIT;
  }

  GST_INFO_OBJECT (self, "%" G_GUINT32_FORMAT "x%" G_GUINT32_FORMAT
      ", input range %s, matrix %s", self->width, self->height,
      self->in_limited ? "limited" : "full",
      self->in_limited ? "bt601" : "bt709");
  return TRUE;
}

static gboolean
gst_rgacsc_decide_allocation (GstBaseTransform * trans, GstQuery * query)
{
  GstRgaCsc *self = GST_RGACSC (trans);
  GstCaps *outcaps = NULL;
  GstAllocationParams params;

  gst_query_parse_allocation (query, &outcaps, NULL);
  if (outcaps == NULL ||
      !colorfix_configure_pool (&self->pool, &self->pool_size,
          &self->heap_allocator, outcaps))
    return FALSE;

  /* 这个元素的输出来自自己的 dma-buf 池：丢掉查询里带来的上游池
   *（那是为 BGR 帧准备的，不是我们的）。 */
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
/* The transform                                                       */
/* ------------------------------------------------------------------ */

static gboolean
ensure_pack_buf (GstRgaCsc * self, gsize need)
{
  if (self->pack_buf && self->pack_size >= need)
    return TRUE;
  if (self->pack_buf) {
    colorfix_import_forget_va (&self->imports, self->pack_buf);
    free (self->pack_buf);
    self->pack_buf = NULL;
  }
  self->pack_buf = malloc (need);
  self->pack_size = self->pack_buf ? need : 0;
  return self->pack_buf != NULL;
}

static GstFlowReturn
gst_rgacsc_transform (GstBaseTransform * trans, GstBuffer * inbuf,
    GstBuffer * outbuf)
{
  GstRgaCsc *self = GST_RGACSC (trans);
  const guint w = self->width, h = self->height;
  GstVideoMeta *meta = gst_buffer_get_video_meta (inbuf);
  gint stride = (meta && meta->n_planes > 0)
      ? meta->stride[0] : GST_VIDEO_INFO_PLANE_STRIDE (&self->in_info, 0);
  GstMemory *imem = gst_buffer_peek_memory (inbuf, 0);
  GstMemory *omem = gst_buffer_peek_memory (outbuf, 0);
  GstMapInfo imap, omap;
  rga_buffer_handle_t sh = 0, dh = 0, s_tmp = 0, d_tmp = 0;
  gboolean in_mapped = FALSE, out_mapped = FALSE;
  guint wstride = w;
  GstFlowReturn ret = GST_FLOW_ERROR;
  im_handle_param_t param;
  struct stat sb;
  rga_buffer_t src, dst;
  IM_STATUS st;
  gint fd;

  /* ---------- input ---------- */
  if (gst_is_dmabuf_memory (imem) && stride % 3 == 0) {
    fd = gst_dmabuf_memory_get_fd (imem);
    if (fd >= 0 && fstat (fd, &sb) == 0) {
      wstride = stride / 3;
      sh = colorfix_import_lookup (&self->imports, sb.st_dev, sb.st_ino, NULL);
      if (!sh) {
        param.width = wstride;
        param.height = h;
        param.format = RK_FORMAT_BGR_888;
        sh = colorfix_import_remember (&self->imports, sb.st_dev, sb.st_ino, NULL,
            importbuffer_fd (fd, &param));
      }
    }
    if (!sh)
      GST_ERROR_OBJECT (self, "cannot import input dma-buf (stride %d)",
          stride);
  } else {
    /* Needs a CPU-visible address. */
    if (!gst_memory_map (imem, &imap, GST_MAP_READ)) {
      GST_ERROR_OBJECT (self, "cannot map input memory");
      goto done;
    }
    if (stride % 3 == 0) {
      wstride = stride / 3;
      param.width = wstride;
      param.height = h;
      param.format = RK_FORMAT_BGR_888;
      /* The address may be recycled after unmapping, so never cache this one.
       * Keep it mapped until the blit has run. */
      in_mapped = TRUE;
      s_tmp = sh = importbuffer_virtualaddr (imap.data, &param);
    } else if (ensure_pack_buf (self, (gsize) w * h * 3)) {
      /* Stride not a multiple of 3 pixels (e.g. 1280x720 with 64-byte aligned
       * lines): repack line by line into our own buffer. */
      guint y;
      for (y = 0; y < h; y++)
        memcpy ((guint8 *) self->pack_buf + (gsize) y * w * 3,
            (guint8 *) imap.data + (gsize) y * stride, (gsize) w * 3);
      gst_memory_unmap (imem, &imap);
      wstride = w;
      sh = colorfix_import_lookup (&self->imports, 0, 0, self->pack_buf);
      if (!sh) {
        param.width = w;
        param.height = h;
        param.format = RK_FORMAT_BGR_888;
        sh = colorfix_import_remember (&self->imports, 0, 0, self->pack_buf,
            importbuffer_virtualaddr (self->pack_buf, &param));
      }
    }
    if (!sh)
      GST_ERROR_OBJECT (self, "cannot import input memory (stride %d)", stride);
  }

  /* ---------- output ---------- */
  param.width = w;
  param.height = self->vstride;
  param.format = RK_FORMAT_YCbCr_420_SP;
  if (gst_is_dmabuf_memory (omem)) {
    fd = gst_dmabuf_memory_get_fd (omem);
    if (fd >= 0 && fstat (fd, &sb) == 0) {
      dh = colorfix_import_lookup (&self->imports, sb.st_dev, sb.st_ino, NULL);
      if (!dh)
        dh = colorfix_import_remember (&self->imports, sb.st_dev, sb.st_ino, NULL,
            importbuffer_fd (fd, &param));
    }
  } else if (gst_memory_map (omem, &omap, GST_MAP_WRITE)) {
    /* Only reachable if something downstream insisted on its own allocator. */
    out_mapped = TRUE;
    d_tmp = dh = importbuffer_virtualaddr (omap.data, &param);
  }
  if (!dh)
    GST_ERROR_OBJECT (self, "cannot import output memory");

  /* ---------- blit ---------- */
  if (sh && dh) {
    src = wrapbuffer_handle (sh, (int) w, (int) h, RK_FORMAT_BGR_888,
        (int) wstride, (int) h);
    dst = wrapbuffer_handle (dh, (int) w, (int) h, RK_FORMAT_YCbCr_420_SP,
        (int) w, (int) self->vstride);
    st = imcvtcolor (src, dst, RK_FORMAT_BGR_888, RK_FORMAT_YCbCr_420_SP,
        self->mode, 1);
    if (st == IM_STATUS_SUCCESS) {
      if (self->vstride != h) {
        /* Not the default tight layout any more: say where the planes are. */
        colorfix_add_video_meta (outbuf, w, h, self->vstride);
      }
      ret = GST_FLOW_OK;
    } else {
      GST_ELEMENT_ERROR (trans, RESOURCE, FAILED,
          ("RGA colour conversion failed: %s (%d)", querystring (st), (int) st),
          (NULL));
    }
  }

done:
  if (s_tmp)
    releasebuffer_handle (s_tmp);
  if (d_tmp)
    releasebuffer_handle (d_tmp);
  if (in_mapped)
    gst_memory_unmap (imem, &imap);
  if (out_mapped)
    gst_memory_unmap (omem, &omap);
  return ret;
}

static gboolean
gst_rgacsc_stop (GstBaseTransform * trans)
{
  GstRgaCsc *self = GST_RGACSC (trans);

  colorfix_import_release_all (&self->imports);
  free (self->pack_buf);
  self->pack_buf = NULL;
  self->pack_size = 0;
  /* GstVideoFilter does not implement stop(), so this may legitimately be NULL. */
  if (GST_BASE_TRANSFORM_CLASS (gst_rgacsc_parent_class)->stop)
    return GST_BASE_TRANSFORM_CLASS (gst_rgacsc_parent_class)->stop (trans);
  return TRUE;
}

/* ------------------------------------------------------------------ */
/* Boilerplate                                                         */
/* ------------------------------------------------------------------ */

static void
gst_rgacsc_set_property (GObject * object, guint prop_id, const GValue * value,
    GParamSpec * pspec)
{
  GstRgaCsc *self = GST_RGACSC (object);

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
gst_rgacsc_get_property (GObject * object, guint prop_id, GValue * value,
    GParamSpec * pspec)
{
  GstRgaCsc *self = GST_RGACSC (object);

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
gst_rgacsc_finalize (GObject * obj)
{
  GstRgaCsc *self = GST_RGACSC (obj);

  colorfix_import_release_all (&self->imports);
  free (self->pack_buf);
  if (self->pool) {
    gst_object_unref (self->pool);
    self->pool = NULL;
  }
  if (self->heap_allocator) {
    gst_object_unref (self->heap_allocator);
    self->heap_allocator = NULL;
  }
  G_OBJECT_CLASS (gst_rgacsc_parent_class)->finalize (obj);
}

static void
gst_rgacsc_init (GstRgaCsc * self)
{
  self->input_range = RANGE_AUTO;
}

static void
gst_rgacsc_class_init (GstRgaCscClass * klass)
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
  GType range_type;

  range_type = g_enum_register_static ("GstRgaCscInputRange", range_values);
  gobject_class->set_property = gst_rgacsc_set_property;
  gobject_class->get_property = gst_rgacsc_get_property;
  gobject_class->finalize = gst_rgacsc_finalize;
  g_object_class_install_property (gobject_class, PROP_INPUT_RANGE,
      g_param_spec_enum ("input-range", "Input RGB range",
          "Range of the incoming RGB signal (auto = read it from the upstream "
          "caps colorimetry)",
          range_type, RANGE_AUTO,
          (GParamFlags) (G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS |
              GST_PARAM_MUTABLE_READY)));

  gst_element_class_add_static_pad_template (element_class,
      &gst_rgacsc_sink_template);
  gst_element_class_add_static_pad_template (element_class,
      &gst_rgacsc_src_template);
  gst_element_class_set_static_metadata (element_class, "RGA colour conversion",
      "Filter/Converter/Video",
      "Converts BGR to NV12 with Rockchip RGA (BT.709 for full-range input, "
      "level-correct BT.601 for limited-range input)",
      "hdmi-capture");

  gstbasetransform_class->transform_caps = GST_DEBUG_FUNCPTR (gst_rgacsc_transform_caps);
  gstbasetransform_class->set_caps = GST_DEBUG_FUNCPTR (gst_rgacsc_set_caps);
  gstbasetransform_class->decide_allocation = GST_DEBUG_FUNCPTR (gst_rgacsc_decide_allocation);
  gstbasetransform_class->transform = GST_DEBUG_FUNCPTR (gst_rgacsc_transform);
  /* GstVideoFilter inherits an in-place method.  Leaving it set makes the base
   * class reuse the writable input buffer as the output and never call our
   * transform(), so raw BGR would flow out tagged as NV12. */
  gstbasetransform_class->transform_ip = NULL;
  gstbasetransform_class->stop = GST_DEBUG_FUNCPTR (gst_rgacsc_stop);
}
