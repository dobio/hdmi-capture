"""relay.py：推流地址解析、转发管线、时间戳重排。

最后一组会让数据真的流过 RTMP 分支（本机没有 RTMP 服务器，用 fakesink 代替），
需要一个在跑的录制端和 MPP 编码器；设 HDMI_CAPTURE_SKIP_HW=1 可跳过。
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from hdmi_capture import relay  # noqa: E402
from hdmi_capture.relay import (Relay, _Rebaser, build_relay_pipeline,  # noqa: E402
                                client_hint, parse_target)

Gst.init(None)     # 下面的装饰器在导入时就要查编码器工厂

TOOL = os.path.join(ROOT, "hdmi-capture")


class ReceiveBuffer(unittest.TestCase):
    """回环口上的接收缓冲要装得下 4K 的关键帧（0.6~2 MB 一口气发过来），见 relay.UDP_BUFFER。

    内核默认只许 208 KB：2026-11-26 在 4K60 上实测，每个关键帧的后半截都被丢掉，播放器上
    画面上部正常、下面一大片竖条花屏。
    """

    @staticmethod
    def kernel_limit(text):
        return mock.patch("builtins.open", mock.mock_open(read_data=text))

    def test_asks_for_the_whole_buffer_when_the_kernel_allows_it(self):
        warn = mock.Mock()
        with self.kernel_limit("33554432\n"):
            self.assertEqual(relay.udp_buffer(warn), relay.UDP_BUFFER)
        warn.assert_not_called()
        self.assertGreaterEqual(relay.UDP_BUFFER, 4 * 1024 * 1024, "至少装得下两个最大的关键帧")

    def test_falls_back_to_the_kernel_limit_and_warns(self):
        warn = mock.Mock()
        with self.kernel_limit("212992\n"):
            self.assertEqual(relay.udp_buffer(warn), 212992)
        self.assertIn("rmem_max", warn.call_args.args[0])
        self.assertIn("花屏", warn.call_args.args[0])

    def test_an_unreadable_limit_is_not_fatal(self):
        warn = mock.Mock()
        with mock.patch("builtins.open", side_effect=OSError("nope")):
            self.assertEqual(relay.udp_buffer(warn), relay.UDP_BUFFER)

    def test_every_target_gets_the_buffer(self):
        for uri in ("srt://:7001", "udp://1.2.3.4:1234", "rtmp://server/live"):
            with mock.patch.object(relay, "udp_buffer", return_value=12345678):
                pipeline = build_relay_pipeline(59000, parse_target(uri))
            RelayPipeline.pipelines.append(pipeline)
            self.assertEqual(pipeline.get_by_name("src").get_property("buffer-size"), 12345678, uri)

    def test_the_queue_behind_it_holds_whole_key_frames(self):
        """读进来比发得出去快：关键帧的那一下，这个队列里会暂时堆上一两个关键帧。"""
        self.assertGreaterEqual(relay.RELAY_QUEUE, 4 * 1024 * 1024, "至少装得下两个最大的关键帧")
        reference = Gst.parse_launch("queue leaky=downstream")   # 单个元素时 parse_launch 直接返回它
        downstream = reference.get_property("leaky")       # PyGObject 没有导出这个枚举类型
        for uri in ("srt://:7001", "udp://1.2.3.4:1234", "rtmp://server/live"):
            pipeline = build_relay_pipeline(59000, parse_target(uri))
            RelayPipeline.pipelines.append(pipeline)
            queue = pipeline.get_by_name("tapq")
            self.assertEqual(queue.get_property("max-size-bytes"), relay.RELAY_QUEUE, uri)
            self.assertEqual(queue.get_property("max-size-buffers"), 0, uri)
            self.assertEqual(queue.get_property("leaky"), downstream, uri)
        reference.set_state(Gst.State.NULL)


class ParseTarget(unittest.TestCase):
    def test_srt_listener_is_the_default(self):
        for uri, port in (("srt://", 7001), ("9000", 9000), ("srt://:9001", 9001)):
            t = parse_target(uri)
            self.assertEqual((t.kind, t.host, t.port), ("srt-listener", "0.0.0.0", port), uri)
            self.assertEqual((t.params["mode"], t.params["latency"]), ("listener", "120"), uri)

    def test_listener_latency(self):
        self.assertEqual(parse_target("srt://:9000?latency=80").params["latency"], "80")

    def test_caller(self):
        for uri in ("srt://192.168.31.50:9000?mode=caller", "srt://192.168.31.50:9000"):
            t = parse_target(uri)
            self.assertEqual((t.kind, t.host, t.port, t.params["mode"]), ("srt-caller", "192.168.31.50", 9000, "caller"), uri)

    def test_unknown_params_are_dropped(self):
        params = parse_target("srt://:7001?mode=listener&foo=bar&pbkeylen=16").params
        self.assertNotIn("foo", params)
        self.assertEqual(params["pbkeylen"], "16")

    def test_udp(self):
        t = parse_target("udp://192.168.31.50:1234")
        self.assertEqual((t.kind, t.host, t.port), ("udp", "192.168.31.50", 1234))
        self.assertEqual(parse_target("udp://192.168.31.50").port, 1234)

    def test_udp_needs_a_host(self):
        with self.assertRaises(ValueError):
            parse_target("udp://:1234")

    def test_rtmp(self):
        t = parse_target("rtmp://server/live/key?token=1")
        self.assertEqual((t.kind, t.host, t.port, t.url), ("rtmp", "server", 1935, "rtmp://server/live/key?token=1"))
        self.assertEqual(parse_target("rtmp://server:1936/live").port, 1936)

    def test_unsupported_scheme(self):
        with self.assertRaises(ValueError):
            parse_target("http://example.com/live")


class ClientHint(unittest.TestCase):
    def test(self):
        ip = "192.168.31.34"
        self.assertEqual(client_hint(parse_target("srt://"), ip), f"srt://{ip}:7001?mode=caller&latency=120")
        self.assertEqual(client_hint(parse_target("udp://1.2.3.4:1234"), ip), "udp://@:1234")
        self.assertEqual(client_hint(parse_target("rtmp://server/live"), ip), "rtmp://server/live")


class RelayPipeline(unittest.TestCase):
    pipelines = []

    @classmethod
    def setUpClass(cls):
        Gst.init(None)

    @classmethod
    def tearDownClass(cls):
        for pipeline in cls.pipelines:
            pipeline.set_state(Gst.State.NULL)

    @staticmethod
    def uri_params(element):
        return dict(parse_qsl(urlsplit(element.get_property("uri")).query))

    def build(self, uri, bind=None):
        pipeline = build_relay_pipeline(59000, parse_target(uri), bind)
        self.pipelines.append(pipeline)
        return pipeline

    def test_tap_source(self):
        for uri in ("srt://:7001", "udp://1.2.3.4:1234", "rtmp://server/live"):
            src = self.build(uri).get_by_name("src")
            self.assertEqual((src.get_property("address"), src.get_property("port")), ("127.0.0.1", 59000), uri)
            self.assertFalse(src.get_property("reuse"), "回环端口不能被两个转发进程共用")

    def test_srt_listener(self):
        out = self.build("srt://:7001?latency=90").get_by_name("out")
        self.assertEqual(out.get_factory().get_name(), "srtserversink")
        # SRT 元素会按自己的顺序重新拼 uri，所以按解析后的参数比较。
        self.assertEqual(self.uri_params(out), {"mode": "listener", "latency": "90"})
        self.assertFalse(out.get_property("wait-for-connection"))
        self.assertFalse(out.get_property("sync"))
        out = self.build("srt://", bind="192.168.31.34").get_by_name("out")
        self.assertEqual(out.get_property("localaddress"), "192.168.31.34")

    def test_srt_caller(self):
        out = self.build("srt://192.168.31.50:9000?mode=caller").get_by_name("out")
        self.assertEqual(out.get_factory().get_name(), "srtsink")
        self.assertEqual(self.uri_params(out), {"mode": "caller", "latency": "120"})
        self.assertEqual(urlsplit(out.get_property("uri")).netloc, "192.168.31.50:9000")

    def test_udp(self):
        out = self.build("udp://192.168.31.50:1234").get_by_name("out")
        self.assertEqual(out.get_factory().get_name(), "udpsink")
        self.assertEqual((out.get_property("host"), out.get_property("port")), ("192.168.31.50", 1234))
        self.assertFalse(out.get_property("sync"))
        self.assertEqual(self.build("udp://192.168.31.50:1234", bind="192.168.31.34").get_by_name("out")
                         .get_property("bind-address"), "192.168.31.34")

    def test_rtmp(self):
        pipeline = self.build("rtmp://server/live/key")
        for name, factory in (("src", "udpsrc"), ("parse", "tsparse"), ("demux", "tsdemux"),
                              ("mux", "flvmux"), ("out", "rtmpsink")):
            self.assertEqual(pipeline.get_by_name(name).get_factory().get_name(), factory, name)
        self.assertEqual(pipeline.get_by_name("out").get_property("location"), "rtmp://server/live/key")
        self.assertTrue(pipeline.get_by_name("mux").get_property("streamable"))


@unittest.skipIf(os.environ.get("HDMI_CAPTURE_SKIP_HW")
                 or Gst.ElementFactory.find("mpph264enc") is None, "需要 MPP 硬件编码器")
class RtmpBranchWithLiveData(unittest.TestCase):
    """结构对不代表数据能流过去：pad 链接的返回值判断曾经写错过，只有这一组能发现。"""

    TAP = 59077       # 不用默认端口，免得和正在跑的录制 / 推流撞上

    def test_audio_and_video_reach_the_mux(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = subprocess.Popen(
                [TOOL, "record", "--test-source", "--tap-port", str(self.TAP), "--out-dir", tmp],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            pipeline = None
            try:
                time.sleep(3.5)      # 1 秒稳定期，再加起流
                sink = Gst.ElementFactory.make("fakesink", "out")
                sink.set_property("sync", False)
                sink.set_property("async", False)
                pipeline = build_relay_pipeline(self.TAP, parse_target("rtmp://server/live/key"),
                                                sink=sink)
                seen = {"video": 0, "audio": 0}
                stamps = {"last": None, "monotonic": True}

                def count(key):
                    def probe(pad, info):
                        seen[key] += 1
                        return Gst.PadProbeReturn.OK
                    return probe

                def on_flv_pad(_flv, pad):
                    if pad.get_name().startswith("video"):
                        pad.add_probe(Gst.PadProbeType.BUFFER, count("video"))
                    elif pad.get_name().startswith("audio"):
                        pad.add_probe(Gst.PadProbeType.BUFFER, count("audio"))

                def on_out(pad, info):
                    pts = info.get_buffer().pts
                    if pts != Gst.CLOCK_TIME_NONE:
                        stamps["monotonic"] &= stamps["last"] is None or pts >= stamps["last"]
                        stamps["last"] = pts
                    return Gst.PadProbeReturn.OK

                pipeline.get_by_name("mux").connect("pad-added", on_flv_pad)
                sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, on_out)

                pipeline.set_state(Gst.State.PLAYING)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and (seen["video"] < 60 or seen["audio"] < 20):
                    time.sleep(0.1)

                caps = sink.get_static_pad("sink").get_current_caps()
                self.assertEqual(caps.get_structure(0).get_name() if caps else None, "video/x-flv")
                self.assertGreaterEqual(seen["video"], 60, "视频没有流到 flvmux")
                self.assertGreaterEqual(seen["audio"], 20, "音频没有流到 flvmux")
                self.assertTrue(stamps["monotonic"], "送给 rtmpsink 的时间戳出现了倒退")
            finally:
                if pipeline is not None:
                    pipeline.set_state(Gst.State.NULL)
                recorder.send_signal(signal.SIGINT)
                try:
                    recorder.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    recorder.kill()


class Rebaser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Gst.init(None)

    def rebase(self, pts_ms):
        rebaser = _Rebaser()
        out = []
        for pts in pts_ms:
            buf = Gst.Buffer.new()
            buf.pts = Gst.CLOCK_TIME_NONE if pts is None else pts * Gst.MSECOND
            info = type("Info", (), {"get_buffer": lambda self: buf})()
            rebaser(None, info)
            out.append(None if buf.pts == Gst.CLOCK_TIME_NONE else buf.pts // Gst.MSECOND)
        return out

    def test_starts_at_zero_and_stays_monotonic(self):
        self.assertEqual(self.rebase([5000, 5033, 5066]), [0, 33, 66])

    def test_restart_of_the_timeline(self):
        # 录了 5 秒后录制程序重开，时间戳从 0 再来一遍：接在上一帧后面（只多 1 纳秒），
        # 之后继续按原来的间隔往后排。
        self.assertEqual(self.rebase([5000, 5033, 5066, 0, 33, 66]), [0, 33, 66, 66, 99, 132])

    def test_restart_frame_is_strictly_after_the_previous_one(self):
        buffers = []
        rebaser = _Rebaser()
        for pts in (5000, 0):
            buf = Gst.Buffer.new()
            buf.pts = pts * Gst.MSECOND
            buffers.append(buf)
            rebaser(None, type("Info", (), {"get_buffer": lambda self, b=buf: b})())
        self.assertEqual(buffers[1].pts - buffers[0].pts, 1)

    def test_small_backward_jumps_are_not_a_restart(self):
        # B 帧重排带来的几十毫秒回跳是正常的：第二帧本该在第一帧之前，时间戳不能为负，
        # 所以它落在 0，后面的帧保持它和后面各帧之间的相对间隔（133 与 110 相差 23）。
        self.assertEqual(self.rebase([100, 85, 133, 110]), [0, 0, 48, 25])

    def test_dts_moves_with_pts(self):
        buf = Gst.Buffer.new()
        buf.pts, buf.dts = 5000 * Gst.MSECOND, 5000 * Gst.MSECOND
        _Rebaser()(None, type("Info", (), {"get_buffer": lambda self: buf})())
        self.assertEqual((buf.pts, buf.dts), (0, 0))

    def test_no_pts_is_left_alone(self):
        self.assertEqual(self.rebase([None, 10]), [None, 0])


class RelayCounters(unittest.TestCase):
    def test_bytes_are_counted(self):
        relay = Relay(59000, parse_target("srt://"))
        for size in (1316, 1316, 42):
            info = type("Info", (), {"get_buffer": staticmethod(lambda: Gst.Buffer.new_allocate(None, size, None))})()
            relay._count(None, info)
        self.assertEqual(relay.n_bytes, 2674)


if __name__ == "__main__":
    unittest.main()
