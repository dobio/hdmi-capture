/* 将 NV24 复制到 MPP 可直接导入的 dma-buf，按 16 对齐行距和高度。 */
#include <gst/video/gstvideofilter.h>

#include "gstcolorfix.h"
#include "gstnv24align.h"

G_DECLARE_FINAL_TYPE (GstNv24Align, gst_nv24_align, GST, NV24_ALIGN, GstVideoFilter)

struct _GstNv24Align
{
  GstVideoFilter parent;
};

G_DEFINE_TYPE (GstNv24Align, gst_nv24_align, GST_TYPE_VIDEO_FILTER)

static GstStaticPadTemplate sink_template =
GST_STATIC_PAD_TEMPLATE ("sink", GST_PAD_SINK, GST_PAD_ALWAYS,
    GST_STATIC_CAPS (GST_VIDEO_CAPS_MAKE ("NV24")));

static GstStaticPadTemplate src_template =
GST_STATIC_PAD_TEMPLATE ("src", GST_PAD_SRC, GST_PAD_ALWAYS,
    GST_STATIC_CAPS (GST_VIDEO_CAPS_MAKE ("NV24")));

static gboolean
gst_nv24_align_decide_allocation (GstBaseTransform * trans, GstQuery * query)
{
  GstCaps *caps = NULL;
  GstVideoInfo info;
  GstVideoAlignment align;
  GstAllocationParams params;

  gst_query_parse_allocation (query, &caps, NULL);
  if (caps == NULL || !gst_video_info_from_caps (&info, caps))
    return FALSE;
  gst_video_alignment_reset (&align);
  align.padding_right = GST_ROUND_UP_16 (info.width) - info.width;
  align.padding_bottom = colorfix_vstride (info.height) - info.height;
  if (!gst_video_info_align (&info, &align))
    return FALSE;

  GstAllocator *allocator = GST_ALLOCATOR (g_object_new (COLORFIX_TYPE_HEAP_ALLOCATOR, NULL));
  GstBufferPool *pool = gst_video_buffer_pool_new ();
  GstStructure *config = gst_buffer_pool_get_config (pool);
  gst_allocation_params_init (&params);
  gst_buffer_pool_config_set_params (config, caps, info.size, 4, 0);
  gst_buffer_pool_config_set_allocator (config, allocator, &params);
  gst_buffer_pool_config_add_option (config, GST_BUFFER_POOL_OPTION_VIDEO_META);
  gst_buffer_pool_config_add_option (config, GST_BUFFER_POOL_OPTION_VIDEO_ALIGNMENT);
  gst_buffer_pool_config_set_video_alignment (config, &align);
  gboolean success = gst_buffer_pool_set_config (pool, config);
  if (success) {
    while (gst_query_get_n_allocation_pools (query) > 0)
      gst_query_remove_nth_allocation_pool (query, 0);
    while (gst_query_get_n_allocation_params (query) > 0)
      gst_query_remove_nth_allocation_param (query, 0);
    gst_query_add_allocation_param (query, allocator, &params);
    gst_query_add_allocation_pool (query, pool, info.size, 4, 0);
  } else {
    GST_ERROR_OBJECT (trans, "cannot configure aligned NV24 pool");
  }
  gst_object_unref (pool);
  gst_object_unref (allocator);
  return success;
}

static GstFlowReturn
gst_nv24_align_copy (GstVideoFilter * filter, GstVideoFrame * in, GstVideoFrame * out)
{
  if (!gst_video_frame_copy (out, in)) {
    GST_ELEMENT_ERROR (filter, STREAM, FORMAT, ("cannot align NV24 frame"), (NULL));
    return GST_FLOW_ERROR;
  }
  return GST_FLOW_OK;
}

static void
gst_nv24_align_class_init (GstNv24AlignClass * klass)
{
  GstElementClass *element = GST_ELEMENT_CLASS (klass);
  GstBaseTransformClass *transform = GST_BASE_TRANSFORM_CLASS (klass);

  gst_element_class_set_static_metadata (element, "NV24 alignment",
      "Filter/Video", "Repack NV24 into MPP-aligned dma-bufs", "hdmi-capture");
  gst_element_class_add_static_pad_template (element, &sink_template);
  gst_element_class_add_static_pad_template (element, &src_template);
  transform->passthrough_on_same_caps = FALSE;
  transform->transform_ip = NULL;
  transform->decide_allocation = GST_DEBUG_FUNCPTR (gst_nv24_align_decide_allocation);
  GST_VIDEO_FILTER_CLASS (klass)->transform_frame = GST_DEBUG_FUNCPTR (gst_nv24_align_copy);
}

static void
gst_nv24_align_init (GstNv24Align * self)
{
  gst_base_transform_set_in_place (GST_BASE_TRANSFORM (self), FALSE);
}
