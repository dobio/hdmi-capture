"""信号恢复和丢失瞬间，音频的几个时序问题。

- 画面稳定了但音频还没起来：先等一等，别抢跑出一段没有声音的文件。
- 驱动在信号恢复时会先报 44100 Hz 这个过渡值：采样率变了要重新计时。
- 开录时没有音频、后来有了：重开一段带音频的。
- 拔线瞬间音频采集的时间轴会错乱：拦在文件之外，这一段就此结束。
"""
import dataclasses
import glob
import os
import random
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))     # 同目录下的 filecheck

import gi  # noqa: E402

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

Gst.init(None)

import filecheck  # noqa: E402
from hdmi_capture import pipelines, recorder as rec  # noqa: E402
from hdmi_capture.hdmi import NoSignal  # noqa: E402
from hdmi_capture.pipelines import Built, Preset, RecordConfig, TEST_SIGNAL  # noqa: E402

PRESET = Preset("mpph264enc", "h264parse", 1, 1, 42)
FRAME_NS = 1024 * Gst.SECOND // 48000     # 一块 AAC：1024 个采样，48kHz 下 21.33 毫秒
CODEC_CAPTURE = "hw:rockchipes8388,0"      # 板载编解码器的采集口：由真实时钟节拍


class FakeRx:
    """按需报告信号和音频状态的假驱动句柄。"""

    def __init__(self, audio=True, rate=48000, error=None):
        self.audio = audio
        self.rate = rate
        self.error = error

    def query_timing(self):
        if self.error:
            raise self.error
        return TEST_SIGNAL.timing

    def power_present(self):
        return True

    def audio_rate(self):
        return self.rate

    def audio_present(self):
        return self.audio

    def probe(self):
        return dataclasses.replace(TEST_SIGNAL, audio_present=self.audio, audio_rate=self.rate)


def waiting_recorder(**rx):
    """一个在等信号、开录动作被替身接管的 Recorder。"""
    recorder = rec.Recorder(RecordConfig(), rx=FakeRx(**rx))
    recorder._loop = GLib.MainLoop()
    recorder._start_session = mock.Mock()
    return recorder


def stable_for(seconds):
    return time.monotonic() - seconds


class WaitingForAudio(unittest.TestCase):
    def test_does_not_start_before_audio_when_audio_is_expected(self):
        """画面稳定了但音频没起来：先等，最多 AUDIO_WAIT_SECONDS，然后才录成没有音频的。"""
        recorder = waiting_recorder(audio=False)
        recorder._tick()                                   # 检测到信号，开始计时
        recorder.stable_since = stable_for(rec.STABLE_SECONDS + 0.2)
        recorder._tick()
        recorder._start_session.assert_not_called()
        recorder.stable_since = stable_for(rec.AUDIO_WAIT_SECONDS + 0.2)
        recorder._tick()
        recorder._start_session.assert_called_once()
        self.assertFalse(recorder._start_session.call_args.args[0].audio_present)

    def test_waits_at_most_once_per_signal(self):
        recorder = waiting_recorder(audio=False)
        recorder._tick()
        logs = []
        recorder.log = logs.append
        recorder.stable_since = stable_for(2)
        for _ in range(4):
            recorder._tick()
        self.assertEqual(sum("等音频" in line for line in logs), 1)

    def test_starts_normally_when_audio_is_there(self):
        recorder = waiting_recorder(audio=True)
        recorder._tick()
        recorder._tick()
        recorder._start_session.assert_not_called()             # 还没稳定够 1 秒
        recorder.stable_since = stable_for(rec.STABLE_SECONDS + 0.2)
        recorder._tick()
        recorder._start_session.assert_called_once()

    def test_rate_change_restarts_the_stability_timer(self):
        """驱动会先报 44100 Hz 再改成实际采样率。采样率变了要重新计时，否则会按错的采样率录。"""
        recorder = waiting_recorder(rate=44100)
        recorder._tick()
        recorder.rx.rate = 48000
        recorder.stable_since = stable_for(5)
        recorder._tick()                                   # 采样率变了：重新计时
        recorder._start_session.assert_not_called()
        recorder.stable_since = stable_for(rec.STABLE_SECONDS + 0.2)
        recorder._tick()
        recorder._start_session.assert_called_once()
        self.assertEqual(recorder._start_session.call_args.args[0].audio_rate, 48000)

    def test_audio_disappearing_also_restarts_the_timer(self):
        recorder = waiting_recorder(audio=True)
        recorder._tick()
        recorder.rx.audio = False
        recorder.stable_since = stable_for(5)
        recorder._tick()
        recorder._start_session.assert_not_called()


class AudioArrivesDuringRecording(unittest.TestCase):
    def session(self, with_audio):
        recorder = rec.Recorder(RecordConfig(), rx=FakeRx(audio=False))
        recorder._loop = GLib.MainLoop()
        recorder.state = rec.RECORDING
        recorder.pipeline = mock.Mock()
        recorder.s_built = Built(None, "x.mp4", PRESET, False, with_audio)
        recorder.s_info = TEST_SIGNAL
        return recorder

    def test_audio_appearing_restarts_with_audio(self):
        recorder = self.session(with_audio=False)
        recorder.rx.audio = True
        self.assertIsNone(recorder._signal_problem())      # 第一次看到，先记下来
        recorder.audio_seen_at = time.monotonic() - rec.AUDIO_CONFIRM_SECONDS - 0.1
        self.assertIn("带音频", recorder._signal_problem())

    def test_a_flicker_does_not_restart(self):
        recorder = self.session(with_audio=False)
        recorder.rx.audio = True
        self.assertIsNone(recorder._signal_problem())
        recorder.rx.audio = False                         # 只是抖了一下
        self.assertIsNone(recorder._signal_problem())
        recorder.rx.audio = True
        self.assertIsNone(recorder._signal_problem())      # 重新开始数

    def test_nothing_happens_while_audio_is_in_use(self):
        recorder = self.session(with_audio=True)
        recorder.rx.audio = False
        self.assertIsNone(recorder._signal_problem())


def replay(pts_list, gaps=None):
    """把一串音频时间戳按顺序交给检查函数。

    gaps 是相邻两块之间真实时间过了多少纳秒；不给就按每块 21.33 毫秒算，
    也就是数据连续不断地来。单调时钟随便取一个读数起步。
    返回（每块是否算正常, 报告出来的跳变）。
    """
    recorder = rec.Recorder(RecordConfig())
    now = [5 * 10 ** 12]
    accepted, jumps = [], []
    with mock.patch.object(rec.time, "monotonic_ns", lambda: now[0]):
        for i, pts in enumerate(pts_list):
            if i:
                now[0] += gaps[i - 1] if gaps is not None else FRAME_NS
            accepted.append(recorder._audio_off_track(pts, jumps.append))
    return accepted, jumps


class AudioTimelineGuard(unittest.TestCase):
    """音频时间轴一错乱，那一块和它后面的都不算正常数据。"""

    def test_the_failure_from_the_real_unplug(self):
        """2026-11-25 实测：拔线后音频时间戳从 14.06 秒跳到 14.5、35.2、58.3 秒，
        一个 14 秒的文件音频轨长 58 秒。数据本身只多出约 0.7 秒（真实时间照常）。"""
        s = Gst.SECOND
        pts = [i * FRAME_NS for i in range(660)]
        pts += [round(14.535 * s), round(35.176 * s)]
        pts += [round((35.176 + (i + 1) * 1024 / 48000) * s) for i in range(26)]
        pts += [round(58.336 * s)]
        pts += [round((58.336 + (i + 1) * 1024 / 48000) * s) for i in range(4)]
        accepted, jumps = replay(pts)
        self.assertEqual(accepted, [True] * 660 + [False] * 33, "跳变之后的一律拦下")
        self.assertEqual(len(jumps), 1, "只报告一次")
        self.assertAlmostEqual(jumps[0] / s, 14.535 - 660 * 1024 / 48000, places=3,
                               msg="跳变的幅度：时间戳比真实时间多走了多少")

    def test_slow_clock_drift_is_normal(self):
        """信号源的音频时钟和板子的时钟差几十 ppm，录得越久差得越多。这是正常的。"""
        hour = 3600 * 48000 // 1024
        pts = [round(i * FRAME_NS * 1.0001) for i in range(hour)]     # 快 100 ppm：一小时差 0.36 秒
        accepted, jumps = replay(pts)
        self.assertEqual(jumps, [])
        self.assertTrue(all(accepted))

    def test_scheduling_delays_are_not_jumps(self):
        """音频线程晚醒几十毫秒很常见：延迟会留在差值里，但相邻两块之间不会突变。"""
        rnd = random.Random(7)
        pts = [i * FRAME_NS for i in range(2000)]
        gaps = [FRAME_NS + rnd.randint(0, 100 * Gst.MSECOND) for _ in pts[1:]]
        accepted, jumps = replay(pts, gaps)
        self.assertEqual(jumps, [])
        self.assertTrue(all(accepted))

    def test_biggest_normal_wobble_is_recorded(self):
        """留个记录（-v 时打印），好拿真实信号上的数据来校准判断依据。"""
        recorder = rec.Recorder(RecordConfig())
        now = [5 * 10 ** 12]
        with mock.patch.object(rec.time, "monotonic_ns", lambda: now[0]):
            for i, late_ms in enumerate((0, 60, 20, 90)):      # 这一块比正常晚到多少毫秒
                now[0] += FRAME_NS + late_ms * Gst.MSECOND
                self.assertTrue(recorder._audio_off_track((i + 1) * FRAME_NS))
        self.assertEqual(recorder.audio_off_change_ns, 90 * Gst.MSECOND)

    def test_threshold(self):
        """比上一块晚 100 毫秒不算事，晚 200 毫秒就算错乱。"""
        self.assertEqual(replay([0, FRAME_NS], [FRAME_NS + 100 * Gst.MSECOND]), ([True, True], []))
        self.assertEqual(replay([0, FRAME_NS], [FRAME_NS + 200 * Gst.MSECOND]),
                         ([True, False], [-200 * Gst.MSECOND]))

    def test_timestamps_going_back_to_zero_is_also_a_jump(self):
        """时间轴从头再来同样是错乱，报告出来的跳变是负的。"""
        pts = [i * FRAME_NS for i in range(100)] + [0, FRAME_NS]
        accepted, jumps = replay(pts)
        self.assertEqual(accepted, [True] * 100 + [False, False])
        self.assertLess(jumps[0], 0)

    def test_buffer_without_a_timestamp_is_left_alone(self):
        recorder = rec.Recorder(RecordConfig())
        buf = Gst.Buffer()
        buf.pts = Gst.CLOCK_TIME_NONE
        info = mock.Mock(get_buffer=mock.Mock(return_value=buf))
        self.assertEqual(recorder._probe_audio(None, info), Gst.PadProbeReturn.OK)
        self.assertEqual((recorder.audio_dropped, recorder.audio_off_ref), (0, None))

    def test_probe_drops_everything_after_a_jump(self):
        recorder = rec.Recorder(RecordConfig())
        seen = []

        def feed(pts):
            buf = Gst.Buffer()
            buf.pts = pts
            seen.append(recorder._probe_audio(None, mock.Mock(get_buffer=mock.Mock(return_value=buf))))

        with mock.patch.object(rec.GLib, "idle_add") as idle_add:     # 别往测试进程的主循环里留回调
            feed(10 * Gst.SECOND)
            feed(30 * Gst.SECOND)
            feed(30 * Gst.SECOND + FRAME_NS)
        self.assertEqual(seen, [Gst.PadProbeReturn.OK, Gst.PadProbeReturn.DROP, Gst.PadProbeReturn.DROP])
        self.assertEqual(recorder.audio_dropped, 2)
        # 请求的优先级要和总线监听拉平：拔线那一刻总线正被 alsasrc 的警告刷屏，
        # idle_add 默认的低优先级会一直轮不上。
        idle_add.assert_called_once_with(recorder._audio_timeline_jump, None, priority=GLib.PRIORITY_DEFAULT)

    def test_the_wobble_of_normal_data_does_not_include_the_jump(self):
        """「最大波动」只统计正常的数据：它要用来说明判断依据够不够宽，不能把跳变本身算进去。"""
        recorder = rec.Recorder(RecordConfig())
        now = [5 * 10 ** 12]
        with mock.patch.object(rec.time, "monotonic_ns", lambda: now[0]):
            for pts in (0, FRAME_NS, 2 * FRAME_NS):      # 正常：真实时间和时间戳一起往前走
                self.assertTrue(recorder._audio_off_track(pts))
                now[0] += FRAME_NS
            now[0] += FRAME_NS                           # 下一块照常隔了 21 毫秒就来
            self.assertFalse(recorder._audio_off_track(32 * Gst.SECOND))    # 时间戳却到了 32 秒
        self.assertEqual(recorder.audio_off_change_ns, 0)


class JumpEndsTheSegment(unittest.TestCase):
    def recording(self, **rx):
        recorder = rec.Recorder(RecordConfig(), rx=FakeRx(**rx))
        recorder._loop = GLib.MainLoop()
        recorder.state = rec.RECORDING
        recorder.pipeline = object()
        recorder.s_info = TEST_SIGNAL
        recorder.s_built = Built(None, "x.mp4", PRESET, False, True)
        recorder.n_out = 100
        now = time.monotonic()
        recorder.s_last_out = recorder.s_last_disk = recorder.s_last_stats = now   # 没卡帧，不查盘，不打统计
        recorder._finalize = mock.Mock()
        return recorder, recorder.pipeline

    def test_a_jump_finalizes_the_segment(self):
        recorder, pipeline = self.recording()
        self.assertFalse(recorder._audio_timeline_jump(pipeline))
        recorder._finalize.assert_called_once_with("音频时间轴错乱")

    def test_the_routine_check_is_the_backstop(self):
        """立刻处理的那个请求可能被拖住（拔线那一刻总线正被警告刷屏）：
        例行的半秒检查看到这一段里出过跳变，也要能结束它。"""
        recorder, _pipeline = self.recording()
        recorder.audio_jump_ns = 20 * Gst.SECOND
        recorder._tick()
        recorder._finalize.assert_called_once_with("音频时间轴错乱")

    def test_the_routine_check_names_the_signal_when_that_is_the_cause(self):
        recorder, _pipeline = self.recording(error=NoSignal(67, "HDMI 口没有 5V"))
        recorder.audio_jump_ns = 20 * Gst.SECOND
        recorder._tick()
        recorder._finalize.assert_called_once_with("信号丢失（HDMI 口没有 5V）")

    def test_without_a_jump_the_routine_check_leaves_the_segment_alone(self):
        recorder, _pipeline = self.recording()
        recorder._tick()
        recorder._finalize.assert_not_called()

    def test_signal_loss_is_reported_when_that_is_what_happened(self):
        """多半是信号刚断。能问出信号的问题，就用那个更直白的原因。"""
        recorder, pipeline = self.recording(error=NoSignal(67, "HDMI 口没有 5V"))
        recorder._audio_timeline_jump(pipeline)
        recorder._finalize.assert_called_once_with("信号丢失（HDMI 口没有 5V）")

    def test_a_stale_report_cannot_stop_anything(self):
        """报告排队期间这一段可能已经收尾，甚至已经开了新的一段。"""
        recorder, pipeline = self.recording()
        recorder.state = rec.FINALIZING
        recorder._audio_timeline_jump(pipeline)
        recorder._finalize.assert_not_called()
        recorder, old_pipeline = self.recording()
        recorder.pipeline = object()
        recorder._audio_timeline_jump(old_pipeline)
        recorder._finalize.assert_not_called()


class TimelineFaultFallback(unittest.TestCase):
    """信号没断，音频却一段接一段地出错：宁可录成没有声音的，也不能录不了。"""

    def recorder(self):
        recorder = rec.Recorder(RecordConfig(), rx=FakeRx())
        recorder._loop = GLib.MainLoop()
        recorder.s_info, recorder.s_built = TEST_SIGNAL, Built(None, "x.mp4", PRESET, False, True)
        recorder.n_out, recorder.s_started = 600, time.monotonic() - 10     # 录了够久，不算失败
        recorder.log = mock.Mock()
        return recorder

    def close(self, recorder, timeline_fault):
        """这一段结束了。timeline_fault：是不是音频时间轴错乱造成的。"""
        recorder.audio_jump_ns = 20 * Gst.SECOND if timeline_fault else None
        recorder.state = rec.FINALIZING
        recorder._session_closed(0.0)
        self.assertEqual(recorder.state, rec.WAIT_SIGNAL)

    def test_three_faults_in_a_row_switch_to_video_only(self):
        recorder = self.recorder()
        for _ in range(rec.AUDIO_TIMELINE_FAULTS - 1):
            self.close(recorder, True)
            self.assertFalse(recorder.audio_broken, "还没到次数：下一段照样带音频")
        self.close(recorder, True)
        self.assertTrue(recorder.audio_broken)
        self.assertIn("接下来只录视频", recorder.log.call_args.args[0])

    def test_a_good_segment_starts_the_count_over(self):
        recorder = self.recorder()
        for _ in range(rec.AUDIO_TIMELINE_FAULTS - 1):
            self.close(recorder, True)
        self.close(recorder, False)
        self.close(recorder, True)
        self.assertFalse(recorder.audio_broken, "中间正常录完过一段，不算连续")

    def test_losing_the_signal_starts_the_count_over(self):
        """拔线造成的错乱不算数：那时这一段本来就要结束。"""
        recorder = self.recorder()
        for _ in range(rec.AUDIO_TIMELINE_FAULTS - 1):
            self.close(recorder, True)
        recorder._waiting("HDMI 口没有 5V")
        self.close(recorder, True)
        self.assertFalse(recorder.audio_broken)


def null_pcm_races() -> bool:
    """这台机器上的 ALSA null 采集设备会不会「有多快读多快」。"""
    if not rec.audio_device_opens("null"):
        return False
    seen = []
    pipeline = Gst.parse_launch("alsasrc name=asrc device=null ! fakesink")

    def probe(pad, info):
        buf = info.get_buffer()
        if buf is not None and buf.pts != Gst.CLOCK_TIME_NONE:
            seen.append((time.monotonic_ns(), buf.pts))
        return Gst.PadProbeReturn.OK

    pipeline.get_by_name("asrc").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, probe)
    pipeline.set_state(Gst.State.PLAYING)
    pipeline.get_state(3 * Gst.SECOND)
    time.sleep(0.3)
    pipeline.set_state(Gst.State.NULL)
    if len(seen) < 2:
        return False
    (t0, p0), (t1, p1) = seen[0], seen[-1]
    return p1 - p0 > Gst.SECOND and p1 - p0 > 10 * (t1 - t0)


def record(out_dir, verbose=False, **overrides):
    """用测试图案往 out_dir 里真实录一次，返回（退出码, 日志行）。"""
    logs = []
    cfg = RecordConfig(out_dir=out_dir, test_source=True, tap=False, stats_interval=100, **overrides)
    recorder = rec.Recorder(cfg, plugins=pipelines.load_plugins(), verbose=verbose)
    recorder.log = logs.append
    return recorder.run(), logs


def flagged(logs) -> list:
    return [line for line in logs if "拦下了" in line or "音频时间轴错乱" in line]


@unittest.skipIf(os.environ.get("HDMI_CAPTURE_SKIP_HW") or not Gst.ElementFactory.find("mpph264enc"),
                 "需要 MPP 硬件编码器")
class RealAudioSource(unittest.TestCase):
    """换上真实的 ALSA 采集设备跑一遍录制。

    测试源用的 audiotestsrc 不是 alsasrc 那一类元素：它不给管线提供时钟，时间戳的算法也不同，
    所以音频时间轴的问题在它身上复现不出来。下面两个设备都会给管线提供自己的时钟。
    """

    def test_a_racing_audio_timeline_ends_the_segment_at_once(self):
        """null 设备不等时钟、有多快读多快，和 HDMI 信号丢失后的音频采集是同一种现象。"""
        if not null_pcm_races():
            self.skipTest("这台机器上的 ALSA null 采集设备不会不等时钟，复现不了")
        with tempfile.TemporaryDirectory() as tmp:
            code, logs = record(tmp, test_audio_device="null", max_failures=2)
        self.assertEqual(code, 3, "两次都立刻作废，按连续失败放弃")
        self.assertEqual(sum("停止录制：音频时间轴错乱" in line for line in logs), 2)
        dropped = [int(m.group(1)) for line in logs
                   if (m := re.search(r"拦下了 (\d+) 块", line))]
        self.assertEqual(len(dropped), 2, "每一段都报告了拦下了多少块")
        self.assertTrue(all(dropped), "坏数据一块都没放进文件")

    def test_a_well_behaved_capture_device_is_never_flagged(self):
        """由真实时钟节拍的采集走同一条路径：不能误判，音视频的时长要一致。"""
        if not rec.audio_device_opens(CODEC_CAPTURE):
            self.skipTest("没有可用的板载采集口")
        with tempfile.TemporaryDirectory() as tmp:
            code, logs = record(tmp, test_audio_device=CODEC_CAPTURE, duration=6)
            self.assertEqual(code, 0)
            self.assertEqual(flagged(logs), [])
            tracks = filecheck.harvest(glob.glob(os.path.join(tmp, "*.mp4"))[0])["tracks"]
        video, audio = (filecheck.length(tracks[name]) for name in ("视频", "音频"))
        self.assertIsNotNone(video)
        self.assertIsNotNone(audio)
        self.assertLess(abs(video - audio), 0.2)

    def test_repeated_faults_fall_back_to_video_instead_of_giving_up(self):
        """信号一直在、音频却一次又一次出错：降级成只录视频，把设定时长录完。"""
        if not null_pcm_races():
            self.skipTest("这台机器上的 ALSA null 采集设备不会不等时钟，复现不了")
        with tempfile.TemporaryDirectory() as tmp:
            code, logs = record(tmp, test_audio_device="null", duration=3)
            files = glob.glob(os.path.join(tmp, "*.mp4"))
        self.assertEqual(code, 0)
        self.assertEqual(len(files), rec.AUDIO_TIMELINE_FAULTS + 1)
        self.assertEqual(sum("停止录制：音频时间轴错乱" in line for line in logs),
                         rec.AUDIO_TIMELINE_FAULTS)
        self.assertEqual(sum("接下来只录视频" in line for line in logs), 1)
        self.assertEqual(sum("，无音频" in line for line in logs), 1, "降级之后只有最后那一段不带音频")

    def test_a_flood_of_identical_warnings_does_not_fill_the_log(self):
        """-v 模式下，采集走飞时 alsasrc 每出一块数据就报一次同样的警告（真实拔线时两百多条）。
        逐条打印会把主循环占住，所以同一条只打一次。"""
        if not null_pcm_races():
            self.skipTest("这台机器上的 ALSA null 采集设备不会不等时钟，复现不了")
        with tempfile.TemporaryDirectory() as tmp:
            code, logs = record(tmp, test_audio_device="null", max_failures=1, verbose=True)
        self.assertEqual(code, 3)
        printed = [line for line in logs if line.startswith("警告（")]
        self.assertTrue(printed, "采集走飞时 alsasrc 会报警告")
        self.assertLessEqual(len(printed), 3, "同一条警告不逐条打印")


if __name__ == "__main__":
    unittest.main()
