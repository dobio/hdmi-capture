/*
 * yuvrange 元素的数值测试：让 0~255 的每个值都出现在输入帧里，逐个核对输出。
 *
 *   make -C tests yuvrange_test          编译
 *   tests/yuvrange_test [宽 高]           可以多跑几组尺寸
 *
 * 退出码 0 表示全部正确。
 */
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <gst/gst.h>
#include <gst/app/gstappsrc.h>
#include <gst/app/gstappsink.h>
#include <gst/video/gstvideometa.h>

/* 信号源输出全范围 YUV 时，正确的限幅范围值（四舍五入）。 */
static int want_y (int v) { return (int) floor (16 + v * 219.0 / 255 + 0.5); }
static int want_c (int v) { return (int) floor (128 + (v - 128) * 224.0 / 255 + 0.5); }

static int failures = 0;

static void check (const char *what, int v, int got, int want)
{
  if (got != want && failures++ < 12)
    printf ("FAIL %s: 输入 %d -> 输出 %d，期望 %d\n", what, v, got, want);
}

/* 输入帧：每个字节位置的值是 (x + 37 * y) & 255，这样 0~255 都会出现很多次，
 * 而且同一列不同行的值不同，行跨度算错时会被发现。 */
static guint8 input_value (int x, int y) { return (guint8) (x + 37 * y); }

static int run (int w, int h, int range, const char *colorimetry, gboolean expect_passthrough)
{
  GstElement *pipeline, *src, *sink;
  GstCaps *caps;
  GstSample *sample;
  GstMapInfo map;
  GError *error = NULL;
  int vstride = (h + 15) / 16 * 16;
  int plane_w = (w + 1) / 2 * 2;        /* NV12 每行亮度 w 字节、色度 w 字节（奇数宽补齐） */
  char *desc;
  int bad_before = failures;

  desc = g_strdup_printf ("appsrc name=src is-live=true format=time "
      "caps=\"video/x-raw,format=NV12,width=%d,height=%d,colorimetry=%s\" ! "
      "yuvrange name=elem input-range=%d ! appsink name=sink sync=false",
      w, h, colorimetry, range);
  pipeline = gst_parse_launch (desc, &error);
  g_free (desc);
  if (error != NULL) {
    fprintf (stderr, "管线创建失败（colorfix 插件编译了吗？）: %s\n", error->message);
    return 1;
  }
  src = gst_bin_get_by_name (GST_BIN (pipeline), "src");
  sink = gst_bin_get_by_name (GST_BIN (pipeline), "sink");
  caps = gst_caps_new_simple ("video/x-raw", "format", G_TYPE_STRING, "NV12",
      "width", G_TYPE_INT, w, "height", G_TYPE_INT, h,
      "colorimetry", G_TYPE_STRING, colorimetry, NULL);
  g_object_set (src, "caps", caps, NULL);
  gst_caps_unref (caps);
  gst_element_set_state (pipeline, GST_STATE_PLAYING);

  for (int f = 0; f < 4; f++) {
    gsize size = (gsize) plane_w * vstride * 3 / 2;   /* 输入按 16 行对齐布局给 */
    GstBuffer *buf = gst_buffer_new_allocate (NULL, size, NULL);
    guint8 *p;
    GstMapInfo wm;

    gst_buffer_map (buf, &wm, GST_MAP_WRITE);
    p = wm.data;
    for (int y = 0; y < h; y++)
      for (int x = 0; x < plane_w; x++)
        p[(gsize) y * plane_w + x] = input_value (x, y);
    for (int y = 0; y < h / 2; y++)
      for (int x = 0; x < plane_w; x++)
        p[(gsize) vstride * plane_w + (gsize) y * plane_w + x] = input_value (x + 91, y + 53);
    gst_buffer_unmap (buf, &wm);
    /* 行跨度是这个测试自己定的（不是 caps 推算的默认值），要用 video meta 说明。 */
    gsize offsets[GST_VIDEO_MAX_PLANES] = { 0, (gsize) vstride * plane_w, 0, 0 };
    gint strides[GST_VIDEO_MAX_PLANES] = { plane_w, plane_w, 0, 0 };
    gst_buffer_add_video_meta_full (buf, GST_VIDEO_FRAME_FLAG_NONE,
        GST_VIDEO_FORMAT_NV12, w, h, 2, offsets, strides);
    GST_BUFFER_PTS (buf) = f * GST_SECOND / 60;
    gst_app_src_push_buffer (GST_APP_SRC (src), buf);
    sample = gst_app_sink_try_pull_sample (GST_APP_SINK (sink), 2 * GST_SECOND);
    if (f < 3) {
      if (sample)
        gst_sample_unref (sample);
      continue;
    }
    if (sample == NULL) {
      printf ("FAIL %dx%d: 没拿到输出帧\n", w, h);
      failures++;
      break;
    }
    /* 透传时拿到的是输入缓冲本身，行跨度还是输入的 plane_w；
     * 转换过的是新缓冲，行跨度等于宽度。 */
    gsize pitch = expect_passthrough ? plane_w : w;
    gst_buffer_map (gst_sample_get_buffer (sample), &map, GST_MAP_READ);
    for (int y = 0; y < h; y++)
      for (int x = 0; x < w; x++) {
        int v = input_value (x, y);
        int got = map.data[(gsize) y * pitch + x];
        check ("亮度", v, got, expect_passthrough ? v : want_y (v));
      }
    for (int y = 0; y < h / 2; y++)
      for (int x = 0; x < w; x++) {
        int v = input_value (x + 91, y + 53);
        int got = map.data[(gsize) vstride * pitch + (gsize) y * pitch + x];
        check ("色度", v, got, expect_passthrough ? v : want_c (v));
      }
    gst_buffer_unmap (gst_sample_get_buffer (sample), &map);
    gst_sample_unref (sample);
  }
  gst_element_set_state (pipeline, GST_STATE_NULL);
  gst_object_unref (pipeline);
  if (failures == bad_before)
    printf ("OK   %4dx%-4d input-range=%d colorimetry=%-14s %s\n", w, h, range, colorimetry,
        expect_passthrough ? "透传" : "全范围 -> 限幅范围，全部 256 个值正确");
  return failures != bad_before;
}

int main (int argc, char **argv)
{
  int bad = 0;

  gst_init (&argc, &argv);
  gst_registry_scan_path (gst_registry_get (), PLUGINS_DIR);

  if (argc > 2) {
    /* 指定尺寸时只跑这一组（用来测 4K 下的表现） */
    bad += run (atoi (argv[1]), atoi (argv[2]), 1, "bt709:bt709:bt709:full", FALSE);
  } else {
    /* 宽度覆盖 8 的倍数（NEON 批处理）和非倍数（走尾部逐个处理）以及很小的尺寸 */
    const int widths[] = {1024, 1003, 40, 17, 8, 7, 1};
    for (guint i = 0; i < G_N_ELEMENTS (widths); i++)
      bad += run (widths[i], 32, 1, "bt709:bt709:bt709:full", FALSE);
    bad += run (3840, 2160, 1, "1:3:1:2", FALSE);
    /* auto：看 caps 里的标记决定转不转 */
    bad += run (1003, 32, 0, "bt709:bt709:bt709:full", FALSE);
    bad += run (1003, 32, 0, "1:3:1:2", FALSE);
    bad += run (1003, 32, 0, "bt709:bt709:bt709", TRUE);
    /* 显式指定 limited：透传 */
    bad += run (1003, 32, 2, "bt709:bt709:bt709:full", TRUE);
  }
  printf (bad ? "有出错的项目\n" : "全部通过\n");
  return bad ? 1 : 0;
}
