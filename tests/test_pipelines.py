"""pipelines.py：编码预设、文件名、caps、录制管线的搭法。

搭管线需要 GStreamer 和板子上的 mpph264enc 插件，但不碰 HDMI 设备，也不开流。
"""
import os
import sys
import tempfile
import unittest

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from hdmi_capture.hdmi import SignalInfo, Timing  # noqa: E402
from hdmi_capture.pipelines import (RecordConfig, build_record_pipeline,  # noqa: E402
                                    caps_text, choose_preset, load_plugins, needs_range_fix,
                                    output_stem)


def signal(width, height, pixelclock, htotal, lines, fourcc="BGR3", **extra):
    """给定「每行像素数」和「每帧行数」，拼一个 Timing 有效的信号描述。"""
    timing = Timing(width=width, height=height, interlaced=False, pixelclock=pixelclock,
                    hfrontporch=0, hsync=htotal - width, hbackporch=0,
                    vfrontporch=0, vsync=lines - height, vbackporch=0)
    extra.setdefault("color_space", 7)
    return SignalInfo(timing=timing, fourcc=fourcc, **extra)


SIGNAL_1080P60 = signal(1920, 1080, 148_500_000, 2200, 1125, audio_present=True, audio_rate=48000)
SIGNAL_720P60 = signal(1280, 720, 74_250_000, 1650, 750)
SIGNAL_4K30 = signal(3840, 2160, 297_000_000, 4400, 2250)
SIGNAL_4K60 = signal(3840, 2160, 594_000_000, 4400, 2250)


class Presets(unittest.TestCase):
    def test_1080p60(self):
        p = choose_preset(SIGNAL_1080P60)
        self.assertEqual((p.encoder, p.parse, p.bps, p.gop, p.level),
                         ("mpph264enc", "h264parse", 16_000_000, 120, 42))

    def test_by_resolution_and_frame_rate(self):
        self.assertEqual(choose_preset(SIGNAL_720P60).bps, 8_000_000)
        self.assertEqual((choose_preset(SIGNAL_4K30).bps, choose_preset(SIGNAL_4K30).level), (40_000_000, 51))
        p = choose_preset(SIGNAL_4K60)
        self.assertEqual((p.bps, p.gop, p.level), (60_000_000, 120, 52))

    def test_overrides(self):
        p = choose_preset(SIGNAL_1080P60, bitrate_mbps=8, level=50, gop_seconds=1)
        self.assertEqual((p.bps, p.level, p.gop), (8_000_000, 50, 60))

    def test_hevc_has_no_level(self):
        p = choose_preset(SIGNAL_1080P60, video="hevc")
        self.assertEqual((p.encoder, p.parse, p.level), ("mpph265enc", "h265parse", None))
        self.assertEqual(p.bps, 16_000_000)

    def test_unknown_codec(self):
        with self.assertRaises(ValueError):
            choose_preset(SIGNAL_1080P60, video="av1")


class NamesAndCaps(unittest.TestCase):
    def test_output_stem(self):
        self.assertEqual(output_stem(SIGNAL_1080P60, "switch2", "20261125-180102"),
                         "switch2_20261125-180102_1920x1080p60")

    def test_caps_text(self):
        self.assertEqual(caps_text(SIGNAL_1080P60),
                         "video/x-raw,format=BGR,width=1920,height=1080,framerate=60/1")

    def test_caps_text_of_59_94_is_not_60(self):
        s = signal(1920, 1080, 148_352_648, 2200, 1125)
        self.assertNotIn("framerate=60/1", caps_text(s))


class RecordPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Gst.init(None)
        cls.plugins = load_plugins()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out_dir = self._tmp.name
        self.pipelines = []

    def tearDown(self):
        for pipeline in self.pipelines:
            pipeline.set_state(Gst.State.NULL)
        self._tmp.cleanup()

    def build(self, info=SIGNAL_1080P60, **overrides):
        cfg = RecordConfig(out_dir=self.out_dir, **overrides)
        built = build_record_pipeline(cfg, info, "stem", self.plugins)
        self.pipelines.append(built.pipeline)
        return built

    def name(self, built, element):
        factory = built.pipeline.get_by_name(element).get_factory()
        return factory.get_name() if factory is not None else None

    def test_defaults(self):
        built = self.build()
        self.assertIsInstance(built.pipeline, Gst.Pipeline)
        self.assertEqual(self.name(built, "enc"), "mpph264enc")
        enc = built.pipeline.get_by_name("enc")
        self.assertEqual((enc.get_property("bps"), enc.get_property("gop"), enc.get_property("level")),
                         (16_000_000, 120, 42))
        self.assertEqual(self.name(built, "mux"), "mp4mux")
        self.assertEqual(built.pipeline.get_by_name("mux").get_property("fragment-duration"), 1000)
        self.assertEqual(built.output, os.path.join(self.out_dir, "stem.mp4"))
        self.assertEqual(built.pipeline.get_by_name("file").get_property("location"), built.output)
        self.assertEqual(self.name(built, "src"), "v4l2src")
        self.assertEqual(self.name(built, "asrc"), "alsasrc")
        self.assertTrue(built.audio)
        caps = built.pipeline.get_by_name("vcaps").get_property("caps").to_string()
        for part in ("format=(string)BGR", "width=(int)1920", "height=(int)1080", "framerate=(fraction)60/1"):
            self.assertIn(part, caps)

    def test_tap_is_loopback_udp(self):
        built = self.build(tap_port=59001)
        tap = built.pipeline.get_by_name("tap")
        self.assertEqual((self.name(built, "tap"), tap.get_property("host"), tap.get_property("port"),
                          tap.get_property("sync")), ("udpsink", "127.0.0.1", 59001, False))
        self.assertEqual(self.name(built, "tsmux"), "mpegtsmux")
        self.assertEqual(built.pipeline.get_by_name("tsmux").get_property("alignment"), 7)

    def test_no_tap(self):
        built = self.build(tap=False)
        self.assertIsNone(built.pipeline.get_by_name("tap"))
        self.assertIsNone(built.pipeline.get_by_name("tsmux"))

    def test_no_audio(self):
        built = self.build(audio=False)
        self.assertFalse(built.audio)
        self.assertIsNone(built.pipeline.get_by_name("asrc"))
        built = self.build(audio=True, info=signal(1920, 1080, 148_500_000, 2200, 1125))
        self.assertFalse(built.audio, "信号里没有音频时不该建音频分支")
        self.assertIsNone(built.pipeline.get_by_name("asrc"))

    def test_segments(self):
        built = self.build(segment_min=2, container="mkv")
        self.assertEqual(self.name(built, "mux"), "splitmuxsink")
        mux = built.pipeline.get_by_name("mux")
        self.assertEqual(mux.get_property("max-size-time"), 120 * Gst.SECOND)
        self.assertEqual(mux.get_property("location"), os.path.join(self.out_dir, "stem_%03d.mkv"))
        self.assertTrue(mux.get_property("async-finalize"))
        self.assertEqual(mux.get_property("muxer-factory"), "matroskamux")

    def test_containers(self):
        self.assertEqual(self.name(self.build(container="mkv"), "mux"), "matroskamux")
        self.assertEqual(self.name(self.build(container="ts"), "mux"), "mpegtsmux")

    def test_io_mode(self):
        self.assertEqual(self.build(io_mode="mmap").pipeline.get_by_name("src").get_property("io-mode"), 2)
        self.assertEqual(self.build(io_mode="dmabuf").pipeline.get_by_name("src").get_property("io-mode"), 4)

    def test_rgb_goes_through_rga_when_available(self):
        built = self.build()
        if "rgacsc" not in self.plugins:
            self.skipTest("rgacsc 元素所在的插件没有编译")
        self.assertTrue(built.csc)
        self.assertEqual(self.name(built, "csc"), "rgacsc")
        self.assertIsNone(built.pipeline.get_by_name("colorfix"), "经 RGA 转换后不该再改标记")

    def test_rga_range_follows_the_signal(self):
        if "rgacsc" not in self.plugins:
            self.skipTest("rgacsc 元素所在的插件没有编译")
        full = self.build(info=signal(1920, 1080, 148_500_000, 2200, 1125, color_range=2))
        self.assertEqual(full.pipeline.get_by_name("csc").get_property("input-range"), 1)
        limited = self.build(info=signal(1920, 1080, 148_500_000, 2200, 1125, color_range=1))
        self.assertEqual(limited.pipeline.get_by_name("csc").get_property("input-range"), 2)
        unknown = self.build()
        self.assertEqual(unknown.pipeline.get_by_name("csc").get_property("input-range"), 0)
        forced = self.build(input_range="limited")
        self.assertEqual(forced.pipeline.get_by_name("csc").get_property("input-range"), 2)

    def test_hw_mode_tags_bt601(self):
        built = self.build(csc="hw")
        self.assertFalse(built.csc)
        self.assertIsNone(built.pipeline.get_by_name("csc"))
        def fix_caps(built):
            structure = built.pipeline.get_by_name("colorfix").get_property("caps").get_structure(0)
            return structure.get_name(), structure.get_value("colorimetry")

        self.assertEqual(fix_caps(built), ("video/x-h264", "bt601"))
        self.assertEqual(fix_caps(self.build(csc="hw", video="hevc")), ("video/x-h265", "bt601"))

    def test_yuv_input_skips_rga_and_tag_fix(self):
        built = self.build(csc="hw", info=signal(1920, 1080, 148_500_000, 2200, 1125, fourcc="NV16", color_space=1))
        self.assertFalse(built.csc)
        self.assertIsNone(built.pipeline.get_by_name("colorfix"))
        self.assertIn("format=(string)NV16", built.pipeline.get_by_name("vcaps").get_property("caps").to_string())

    def test_unaligned_nv24_uses_an_aligned_encoder_input(self):
        info = signal(1920, 1080, 148_500_000, 2200, 1125,
                      fourcc="NV24", bytesperline=1920, color_space=1, color_range=1)
        built = self.build(info=info, csc="hw")
        self.assertIn("format=(string)NV24", built.pipeline.get_by_name("vcaps").get_property("caps").to_string())
        factory = "nv24align" if "nv24align" in self.plugins else "videoconvert"
        self.assertEqual(self.name(built, "align"), factory)
        fallback = build_record_pipeline(RecordConfig(out_dir=None), info, "", frozenset())
        self.pipelines.append(fallback.pipeline)
        self.assertEqual(self.name(fallback, "align"), "videoconvert")

    def test_aligned_nv24_goes_directly_to_the_encoder(self):
        info = signal(3840, 2160, 594_000_000, 4400, 2250,
                      fourcc="NV24", bytesperline=3840, color_space=1, color_range=1)
        self.assertIsNone(self.build(info=info).pipeline.get_by_name("align"))

    def test_nv24align_preserves_visible_pixels_and_sets_both_strides(self):
        if ("nv24align" not in self.plugins or os.environ.get("HDMI_CAPTURE_SKIP_HW")
                or not os.access("/dev/dma_heap/system", os.R_OK | os.W_OK)):
            self.skipTest("需要 nv24align 和 dma-heap")
        width, height = 132, 66
        luma = [bytes([16 + row]) * width for row in range(height)]
        chroma = [bytes([48 + row, 150 + row]) * width for row in range(height)]
        pipeline = Gst.parse_launch(
            f"appsrc name=src caps=video/x-raw,format=NV24,width={width},height={height},framerate=60/1,colorimetry=bt709 "
            "! nv24align ! appsink name=sink sync=false"
        )
        self.pipelines.append(pipeline)
        pipeline.set_state(Gst.State.PLAYING)
        src = pipeline.get_by_name("src")
        self.assertEqual(src.emit("push-buffer", Gst.Buffer.new_wrapped(b"".join(luma + chroma))), Gst.FlowReturn.OK)
        sample = pipeline.get_by_name("sink").emit("try-pull-sample", 3 * Gst.SECOND)
        self.assertIsNotNone(sample)
        caps = sample.get_caps().get_structure(0)
        self.assertEqual(tuple(caps.get_value(key) for key in ("format", "width", "height", "colorimetry")),
                         ("NV24", width, height, "bt709"))
        buffer = sample.get_buffer()
        self.assertTrue(buffer.peek_memory(0).is_type("dmabuf"))
        meta = GstVideo.buffer_get_video_meta(buffer)
        self.assertEqual((meta.offset[1], meta.stride[0], meta.stride[1]), (144 * 80, 144, 288))
        for row in range(height):
            self.assertEqual(buffer.extract_dup(row * meta.stride[0], width), luma[row])
            self.assertEqual(buffer.extract_dup(meta.offset[1] + row * meta.stride[1], width * 2), chroma[row])

    def yuv(self, **extra):
        """Switch 2 实测的信号：3840x2160p60、NV12、BT.709。"""
        return signal(3840, 2160, 594_000_000, 4400, 2250, fourcc="NV12", color_space=1, **extra)

    def test_full_range_nv12_is_compressed_to_limited(self):
        if "yuvrange" not in self.plugins:
            self.skipTest("yuvrange 元素所在的插件没有编译")
        built = self.build(info=self.yuv(color_range=2))
        self.assertEqual(self.name(built, "range"), "yuvrange")
        self.assertEqual(built.pipeline.get_by_name("range").get_property("input-range"), 1,
                         "驱动已经报告是全范围，直接告诉元素，不看 caps 里的标签")
        self.assertTrue(built.range_converted)
        self.assertFalse(built.csc)
        self.assertIsNone(built.pipeline.get_by_name("colorfix"),
                          "数据已经是限幅范围，不需要再改标记")

    def test_limited_or_unknown_range_nv12_is_left_alone(self):
        for info in (self.yuv(color_range=1), self.yuv()):
            built = self.build(info=info)
            self.assertIsNone(built.pipeline.get_by_name("range"))
            self.assertFalse(built.range_converted)

    def test_range_fix_needs_the_element_and_csc_auto(self):
        info = self.yuv(color_range=2)
        for plugins in (frozenset(), frozenset({"rgacsc"})):
            built = build_record_pipeline(RecordConfig(out_dir=self.out_dir), info, "stem", plugins)
            self.pipelines.append(built.pipeline)
            self.assertIsNone(built.pipeline.get_by_name("range"))
            self.assertFalse(built.range_converted)
        if "yuvrange" in self.plugins:
            self.assertIsNone(self.build(info=info, csc="hw").pipeline.get_by_name("range"))

    def test_needs_range_fix(self):
        self.assertTrue(needs_range_fix(self.yuv(color_range=2)))
        self.assertFalse(needs_range_fix(self.yuv(color_range=1)), "已经是限幅范围")
        self.assertFalse(needs_range_fix(self.yuv()), "范围未知时不乱动")
        self.assertFalse(needs_range_fix(SIGNAL_1080P60), "RGB 走的是 rgacsc")

    def test_unsupported_format(self):
        with self.assertRaises(ValueError):
            self.build(info=signal(1920, 1080, 148_500_000, 2200, 1125, fourcc="NV15"))

    def test_test_source(self):
        built = self.build(test_source=True, tap=False)
        self.assertEqual(self.name(built, "src"), "videotestsrc")
        self.assertEqual(self.name(built, "asrc"), "audiotestsrc")

    def test_device_and_audio_device(self):
        built = self.build(device="/dev/video99", audio_device="hw:9,1")
        self.assertEqual(built.pipeline.get_by_name("src").get_property("device"), "/dev/video99")
        self.assertEqual(built.pipeline.get_by_name("asrc").get_property("device"), "hw:9,1")


class Plugins(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Gst.init(None)

    def test_load_plugins(self):
        self.assertIsInstance(load_plugins(), frozenset)
        self.assertIsInstance(Gst.ElementFactory.find("rgacsc") is not None, bool)


if __name__ == "__main__":
    unittest.main()
