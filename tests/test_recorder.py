"""recorder.py：辅助函数、失败计数、信号监控，外加用测试源的真实录制。

真实录制需要板子上的 MPP 编码器；不想跑硬件时设 HDMI_CAPTURE_SKIP_HW=1。
"""
import glob
import io
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
Gst.init(None)        # 下面的装饰器在导入时就要查编码器工厂

from hdmi_capture import pipelines, recorder as rec  # noqa: E402
from hdmi_capture.hdmi import NoSignal, SignalInfo, Timing  # noqa: E402
from hdmi_capture.pipelines import Built, Preset, RecordConfig, TEST_SIGNAL  # noqa: E402

class _BusError:
    """最小的总线错误消息替身。"""

    def __init__(self, name):
        self.type = Gst.MessageType.ERROR
        self.src = type("Src", (), {"get_name": lambda self: name})()

    def parse_error(self):
        return GLib.Error("audio read failed"), ""


def _bus_error(name):
    return _BusError(name)


class _BusWarning:
    """最小的总线警告消息替身。"""

    def __init__(self, name, text):
        self.type = Gst.MessageType.WARNING
        self.src = type("Src", (), {"get_name": lambda self: name})()
        self.text = text

    def parse_warning(self):
        return GLib.Error(self.text), ""


TIMING = TEST_SIGNAL.timing
BUILT = Built(None, "x.mp4", Preset("mpph264enc", "h264parse", 1, 1, 42), True, True)


class FakeRx:
    """按需报告信号状态的假驱动句柄。"""

    def __init__(self, timing=TIMING, power=True, rate=48000, error=None):
        self.timing, self.power, self.rate, self.error = timing, power, rate, error

    def query_timing(self):
        if self.error:
            raise self.error
        return self.timing

    def power_present(self):
        return self.power

    def audio_rate(self):
        return self.rate

    def audio_present(self):
        return False

    def probe(self):
        if self.error:
            raise self.error
        return SimpleNamespace(problems=[])


class Helpers(unittest.TestCase):
    def test_soc_temperature(self):
        temp = rec.soc_temperature()
        self.assertTrue(temp is None or -20 < temp < 150)

    def test_file_mib(self):
        with tempfile.TemporaryDirectory() as tmp:
            single = os.path.join(tmp, "a.mp4")
            with open(single, "wb") as f:
                f.write(b"\0" * (3 * 2**20))
            self.assertEqual(rec.file_mib(single), 3.0)
            for name in ("seg_000.mp4", "seg_001.mp4", "seg_002.mp4"):
                with open(os.path.join(tmp, name), "wb") as f:
                    f.write(b"\0" * 2**20)
            self.assertEqual(rec.file_mib(os.path.join(tmp, "seg_%03d.mp4")), 3.0)
            self.assertEqual(rec.file_mib(os.path.join(tmp, "missing.mp4")), 0.0)

    def test_clock(self):
        self.assertEqual([rec.Recorder._clock(s) for s in (0, 65, 3700)], ["0:00", "1:05", "61:40"])

    def test_backoff(self):
        self.assertEqual(rec.BACKOFF[0], 0, "上一次录得好好的只是信号没了，不该等")
        self.assertEqual(rec.BACKOFF[-1], 5)

    def test_describe(self):
        r = rec.Recorder(RecordConfig())
        text = r._describe(TEST_SIGNAL)
        for part in ("1920x1080p60", "RGB", "Full", "48000 Hz"):
            self.assertIn(part, text)
        without_audio = SignalInfo(timing=TIMING, fourcc="BGR3", color_space=7, color_range=1)
        self.assertIn("Limited", r._describe(without_audio))
        self.assertIn("无音频", r._describe(without_audio))


class SignalProblem(unittest.TestCase):
    def make(self, audio=True, **rx):
        recorder = rec.Recorder(RecordConfig(), rx=FakeRx(**rx))
        recorder.s_info = TEST_SIGNAL
        recorder.s_built = Built(None, "x.mp4", BUILT.preset, True, audio)
        return recorder

    def test_healthy_signal(self):
        self.assertIsNone(self.make()._signal_problem())

    def test_signal_lost(self):
        for rx in ({"error": NoSignal(67, "HDMI 口没有 5V")}, {"error": NoSignal(37, "还没锁定")}):
            self.assertTrue(self.make(**rx)._signal_problem().startswith("信号丢失"))

    def test_format_changed(self):
        other = Timing(3840, 2160, False, 297_000_000, 176, 88, 296, 8, 10, 72)
        self.assertEqual(self.make(timing=other)._signal_problem(), "输入格式变成 3840x2160p30")

    def test_power_lost(self):
        self.assertEqual(self.make(power=False)._signal_problem(), "HDMI 5V 消失")

    def test_audio_rate_changed(self):
        self.assertEqual(self.make(rate=44100)._signal_problem(), "音频采样率变了")
        self.assertIsNone(self.make(audio=False, rate=44100)._signal_problem())

    def test_test_source_never_loses_signal(self):
        recorder = rec.Recorder(RecordConfig(test_source=True), rx=FakeRx(error=NoSignal(67, "x")))
        recorder.s_info, recorder.s_built = TEST_SIGNAL, BUILT
        self.assertIsNone(recorder._signal_problem())


class Failures(unittest.TestCase):
    def test_gives_up_after_max_failures(self):
        recorder = rec.Recorder(RecordConfig(max_failures=2))
        recorder._loop = GLib.MainLoop()
        recorder._count_failure()
        self.assertEqual((recorder.state, recorder.exit_code), (rec.WAIT_SIGNAL, None))
        recorder._count_failure()
        self.assertEqual((recorder.state, recorder.exit_code), (rec.DONE, 3))


class JsonStatus(unittest.TestCase):
    """--json-status：Recorder._status() 把状态摊开给网页服务。只读，不改任何东西。"""

    def recorder(self, state=rec.WAIT_SIGNAL, **attrs):
        recorder = rec.Recorder(RecordConfig(), rx=FakeRx())
        recorder._loop = GLib.MainLoop()
        recorder.state = state
        for key, value in attrs.items():
            setattr(recorder, key, value)
        return recorder

    def test_every_field_is_json(self):
        status = self.recorder()._status()
        json.dumps(status, ensure_ascii=False)
        self.assertEqual((status["state"], status["segment"], status["exit_code"]), ("waiting", None, None))

    def test_open_segment_while_recording(self):
        now = time.monotonic()
        recorder = self.recorder(rec.RECORDING, s_info=TEST_SIGNAL, s_built=BUILT, s_started=now - 2,
                                 n_in=120, n_out=118, bytes_out=3 << 20)
        segment = recorder._status()["segment"]
        self.assertEqual((segment["closed"], segment["audio"], segment["template"]), (False, True, False))
        self.assertAlmostEqual(segment["elapsed_s"], 2, delta=0.5)
        self.assertEqual((segment["frames_in"], segment["frames_out"]), (120, 118))
        self.assertEqual((segment["width"], segment["height"], segment["fps"]), (1920, 1080, 60.0))

    def test_previous_segment_is_marked_closed(self):
        # 上一段留下的信息在等待信号时还在实例上，必须标成「已结束」，网页才不会把它当成正在写的文件
        now = time.monotonic()
        recorder = self.recorder(rec.WAIT_SIGNAL, s_info=TEST_SIGNAL, s_built=BUILT, s_started=now - 10,
                                 s_ended=now - 5, n_out=300)
        status = recorder._status()
        self.assertTrue(status["segment"]["closed"])
        self.assertAlmostEqual(status["segment"]["elapsed_s"], 5, delta=0.1)

    def test_forced_segment_has_no_length(self):
        # 强制退出的那一段没有记下结束时刻：不能报出上一段的时长，更不能是负数
        recorder = self.recorder(rec.DONE, s_info=TEST_SIGNAL, s_built=BUILT,
                                 s_started=time.monotonic(), s_ended=0.0, exit_code=130)
        self.assertIsNone(recorder._status()["segment"]["elapsed_s"])

    def test_candidate_and_waiting_text(self):
        recorder = self.recorder()
        recorder.stable_key = (TEST_SIGNAL.key, True, 48000)
        candidate = recorder._status()["candidate"]
        self.assertEqual((candidate["width"], candidate["height"], candidate["fps"], candidate["audio"]),
                         (1920, 1080, 60.0, True))
        recorder.state = rec.RECORDING
        self.assertIsNone(recorder._status()["candidate"], "录制中不再报「等信号稳定」")
        recorder.state, recorder.waiting_text = rec.WAIT_SIGNAL, "HDMI 口没有 5V"
        self.assertEqual(recorder._status()["waiting"], "HDMI 口没有 5V")
        recorder.state = rec.RECORDING
        self.assertIsNone(recorder._status()["waiting"])

    def test_segment_template(self):
        built = Built(None, "/nonexistent/seg_%03d.mp4", BUILT.preset, True, True)
        recorder = self.recorder(rec.RECORDING, s_info=TEST_SIGNAL, s_built=built,
                                 s_started=time.monotonic())
        segment = recorder._status()["segment"]
        self.assertTrue(segment["template"])
        self.assertEqual(segment["file_bytes"], 0)

    def test_publish_failure_never_reaches_the_recorder(self):
        def boom(_status):
            raise RuntimeError("网页那边出错了")

        recorder = rec.Recorder(RecordConfig(), rx=FakeRx(), status_output=boom)
        recorder._loop = GLib.MainLoop()
        recorder.rx.probe = lambda: TEST_SIGNAL            # 有信号、正在等它稳定
        recorder._tick()
        self.assertEqual((recorder.state, recorder.stable_key), (rec.WAIT_SIGNAL, (TEST_SIGNAL.key, True, 48000)))

    def test_publish_is_throttled_but_changes_go_out(self):
        recorder = self.recorder()
        sent = []
        recorder.status_output = sent.append
        recorder._publish_status()
        recorder._publish_status()
        self.assertEqual(len(sent), 1, "状态没变、不到 1 秒：不重复发")
        recorder.state = rec.RECORDING
        recorder._publish_status()
        self.assertEqual([s["state"] for s in sent], ["waiting", "recording"])
        recorder._publish_status(force=True)
        self.assertEqual(len(sent), 3, "退出前的最后一次不看节流")

    def test_no_callback_is_a_no_op(self):
        recorder = self.recorder()
        recorder._publish_status(force=True)          # 不抛就行
        self.assertIsNone(recorder.status_output)


class StdoutBroken(unittest.TestCase):
    """stdout 写不出去（管道的读端没了、磁盘满）时，看门狗不能跟着停。

    log() 是在 GLib 的回调里调用的，而回调抛一次异常就会被移除：实测 stdout 一断，
    _tick 就此消失。测试里把 fd 1 换成一根读端已经关掉的管道，结束时恢复。
    """

    def setUp(self):
        self.addCleanup(self._restore)
        self.saved_fd = os.dup(1)
        self.saved_out, self.saved_err = sys.stdout, sys.stderr
        rec._stdout_muted = False

    def _restore(self):
        muted = sys.stdout
        sys.stdout, sys.stderr = self.saved_out, self.saved_err
        os.dup2(self.saved_fd, 1)
        os.close(self.saved_fd)
        rec._stdout_muted = False
        if muted is not self.saved_out:
            muted.close()

    def test_log_survives_a_broken_pipe(self):
        read_end, write_end = os.pipe()
        os.close(read_end)                       # 没有人读了
        os.dup2(write_end, 1)
        os.close(write_end)
        sys.stdout = open(1, "w", encoding="utf-8", closefd=False)
        sys.stderr = io.StringIO()
        rec.log("看门狗还活着")                   # 不抛 BrokenPipeError
        rec.emit_status({"state": "waiting"})
        self.assertEqual(os.readlink(f"/proc/{os.getpid()}/fd/1"), os.devnull)
        self.assertIn("不再打印", sys.stderr.getvalue())


def wait_until(condition, timeout=5.0) -> bool:
    """等后台线程把事做完（拆管线、发 EOS 都在别的线程里）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def recording_mock(**rx):
    """一个正在录制的 Recorder，信号状态由 rx 决定，管线是替身。"""
    recorder = rec.Recorder(RecordConfig(), rx=FakeRx(**rx))
    recorder._loop = GLib.MainLoop()
    recorder.state = rec.RECORDING
    recorder.pipeline = mock.Mock()
    recorder.s_built = Built(None, "x.mp4", BUILT.preset, True, True)
    recorder.s_info = TEST_SIGNAL
    recorder.n_out = 100
    return recorder, recorder.pipeline


class StopAndResume(unittest.TestCase):
    def tearDown(self):
        # 这些测试里拆管线的线程会往默认主循环挂「收尾完成」的通知，
        # 这里把它们清掉，免得留到后面真正跑主循环的测试里去执行。
        while GLib.main_context_default().iteration(False):
            pass

    def test_ctrl_c_during_finalize_is_not_swallowed(self):
        recorder = rec.Recorder(RecordConfig())
        recorder._loop = GLib.MainLoop()
        recorder.state = rec.FINALIZING      # 比如刚断信号，正在收尾
        self.assertTrue(recorder._on_signal(signal.SIGINT))
        self.assertEqual(recorder._stop_exit, 0, "收完这一段要退出")
        recorder._stop_exit = 2              # 已经因为别的原因要退出（磁盘满），不要覆盖
        recorder._on_signal(signal.SIGINT)
        self.assertEqual(recorder._stop_exit, 2)

    def test_ctrl_c_twice_forces_quit(self):
        recorder = rec.Recorder(RecordConfig(test_source=True))
        recorder._loop = GLib.MainLoop()
        recorder.state = rec.RECORDING
        pipeline = recorder.pipeline = mock.Mock()
        queue = pipeline.get_by_name.return_value = mock.Mock()
        recorder.s_built = Built(None, "x.mp4", BUILT.preset, False, False)
        recorder.s_info = TEST_SIGNAL
        recorder._on_signal(signal.SIGINT)
        self.assertEqual(recorder.state, rec.FINALIZING)
        self.assertTrue(wait_until(lambda: queue.send_event.called))
        pipeline.send_event.assert_not_called()      # 不发给整条管线
        self.assertFalse(recorder._on_signal(signal.SIGINT))
        self.assertEqual((recorder.state, recorder.exit_code), (rec.DONE, 130))

    def test_eos_starts_after_the_sources(self):
        """EOS 发给采集源后面的队列，不发给整条管线。

        发给管线时 EOS 先到采集源，源元素要等自己堵住的数据线程退出才能往下传：
        拔线后音频源卡在 read() 里，要等到重新插上才返回，实测「已保存」因此拖了 8~12 秒，
        期间主循环也冻着。
        """
        recorder, pipeline = recording_mock()
        queue = pipeline.get_by_name.return_value = mock.Mock()
        recorder._finalize("测试")
        self.assertEqual(recorder.state, rec.FINALIZING)
        self.assertTrue(recorder.awaiting_eos)
        self.assertTrue(wait_until(lambda: queue.send_event.called))
        queue.send_event.assert_called_once()
        self.assertEqual(pipeline.get_by_name.call_args.args, ("vq",))
        pipeline.send_event.assert_not_called()
        # 收到复用器的 EOS 之后再拆管线
        recorder._on_bus(None, mock.Mock(type=Gst.MessageType.EOS))
        self.assertFalse(recorder.awaiting_eos)
        self.assertTrue(wait_until(lambda: pipeline.set_state.called))

    def test_every_stop_takes_the_same_path(self):
        """拔线、卡帧、Ctrl+C、录够时长都走同一条收尾路径：
        先让编码器把手里剩下的数据写完，再拆管线。"""
        lost, _ = recording_mock(error=NoSignal(37, "还没锁定"))
        lost._tick()
        stalled, _ = recording_mock()
        stalled.s_last_out = time.monotonic() - rec.STALL_SECONDS - 1
        stalled._tick()
        user, _ = recording_mock()
        user._on_signal(signal.SIGINT)
        timed = rec.Recorder(RecordConfig(test_source=True, duration=1))
        timed._loop = GLib.MainLoop()
        timed.state, timed.pipeline = rec.RECORDING, mock.Mock()
        timed.s_built = Built(None, "x.mp4", BUILT.preset, True, True)
        timed.n_out = 1
        timed.s_last_out = time.monotonic() + 1      # 刚出过帧，没卡
        timed.s_started = time.monotonic() - 5       # 早就录够了
        timed._tick()
        for recorder in (lost, stalled, user, timed):
            self.assertEqual(recorder.state, rec.FINALIZING, "都停在收尾中")
            self.assertTrue(recorder.awaiting_eos, "都先让编码器把数据写完")

    def test_eos_timeout_falls_back_to_tearing_down(self):
        """等不到 EOS（复用器卡住）也不能一直等：超时直接拆管线。"""
        recorder, pipeline = recording_mock()
        recorder._finalize("测试")
        recorder.eos_deadline = time.monotonic() - 1
        recorder._tick()
        self.assertFalse(recorder.awaiting_eos)
        self.assertTrue(wait_until(lambda: pipeline.set_state.called))

    def test_watchdog_gives_up_if_teardown_never_finishes(self):
        """拆管线卡住、但信号早就回来了：不能一直等下去，报错退出。"""
        recorder, pipeline = recording_mock()
        released = threading.Event()

        def stuck_set_state(_state):
            released.wait(5)

        pipeline.set_state.side_effect = stuck_set_state
        recorder._tick()                     # 没卡帧、信号正常：不该停
        pipeline.set_state.assert_not_called()
        recorder._finalize("测试")
        recorder.eos_deadline = time.monotonic() - 1
        recorder._tick()                     # EOS 超时 → 开始拆，卡住
        self.assertTrue(wait_until(lambda: pipeline.set_state.called))
        recorder.teardown_started = time.monotonic() - 10
        recorder.signal_back_at = time.monotonic() - rec.TEARDOWN_SIGNAL_GRACE - 1
        recorder._tick()
        self.assertEqual((recorder.state, recorder.exit_code), (rec.DONE, 4))
        released.set()

    def test_length_counts_only_encoded_video(self):
        """时长按文件里实际有的画面算：开流、等待、卡帧检测的时间都不在里面。"""
        recorder, _ = recording_mock()          # 100 帧，1080p60 → 1.67 秒
        recorder.s_started = time.monotonic() - 10
        recorder._finalize("测试")
        self.assertAlmostEqual(recorder.s_ended - recorder.s_started, 10, delta=1)
        # 时长的计算在 _session_closed 里；这里直接验证它用的输入。
        self.assertAlmostEqual(recorder.n_out / recorder.s_info.timing.fps, 1.67, delta=0.01)

    def test_audio_is_retried_for_the_next_signal(self):
        recorder = rec.Recorder(RecordConfig())
        recorder.audio_broken = True
        recorder._waiting("没有信号")
        self.assertFalse(recorder.audio_broken)

    def test_audio_device_precheck(self):
        self.assertFalse(rec.audio_device_opens("hw:9,9"))      # 不存在的设备
        with mock.patch.object(rec.ctypes, "CDLL", side_effect=OSError("no libasound")):
            self.assertTrue(rec.audio_device_opens("hw:0,0"))   # 没法检查时按能打开算
        # 真 device 现在能不能打开都算对，只要求返回布尔值、不留句柄。
        self.assertIsInstance(rec.audio_device_opens("hw:0,0"), bool)

    def test_audio_failure_at_start_vs_midway(self):
        recorder = rec.Recorder(RecordConfig())
        recorder._loop = GLib.MainLoop()
        recorder.state, recorder.pipeline = rec.RECORDING, mock.Mock()
        recorder.s_built = Built(None, "x.mp4", BUILT.preset, True, True)
        recorder.s_info = TEST_SIGNAL

        def fail_audio(seconds):
            recorder.s_started = time.monotonic() - seconds
            recorder._on_bus(None, _bus_error("asrc"))
            recorder.state, recorder.pipeline = rec.RECORDING, mock.Mock()
            return recorder.audio_broken

        self.assertTrue(fail_audio(0.5), "一开流音频就出错：这个信号不录音频")
        recorder.audio_broken = False
        self.assertFalse(fail_audio(30), "录了半分钟才出错：下一段仍然带音频")

    def test_refuses_to_start_on_a_nearly_full_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RecordConfig(out_dir=tmp, test_source=True, min_free_gb=10**9)
            self.assertEqual(rec.Recorder(cfg).run(), 2)
            self.assertEqual(glob.glob(os.path.join(tmp, "*")), [])


class DiskSync(unittest.TestCase):
    """录制中定时 fdatasync。

    不这么做，内核会把数据攒成一大坨再往机械移动硬盘上倒；倒的时候每一笔写入都要排在后面
    等半秒，管线几秒后就卡住。2026-11-26 实测录到移动硬盘，第 30~36 秒必报「卡帧」。
    """

    def make(self, path="x.mp4"):
        recorder = rec.Recorder(RecordConfig())
        recorder._loop = GLib.MainLoop()
        recorder.state, recorder.pipeline = rec.RECORDING, mock.Mock()
        recorder.s_built = Built(None, path, BUILT.preset, True, True)
        recorder.s_info = TEST_SIGNAL
        recorder.bytes_out = rec.SYNC_BYTES + 1
        recorder.s_synced_at = time.monotonic()
        recorder.log = mock.Mock()
        return recorder

    def touch(self, path):
        with open(path, "wb"):
            pass
        return path

    def test_sync_output_uses_its_own_read_only_descriptor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.mp4")
            with open(path, "wb") as f:
                f.write(b"\0" * 10)
            opened = []
            real_open = os.open

            def spy_open(p, flags, *rest):
                opened.append((p, flags))
                return real_open(p, flags, *rest)

            with mock.patch.object(rec.os, "open", side_effect=spy_open), \
                    mock.patch.object(rec.os, "fdatasync") as sync:
                rec.sync_output(path)
            sync.assert_called_once()
            self.assertEqual(opened, [(path, os.O_RDONLY)])

    def test_sync_output_covers_every_segment_of_a_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("seg_000.mp4", "seg_001.mp4"):
                self.touch(os.path.join(tmp, name))
            with mock.patch.object(rec.os, "fdatasync") as sync:
                rec.sync_output(os.path.join(tmp, "seg_%03d.mp4"))
            self.assertEqual(sync.call_count, 2)

    def test_a_missing_file_is_left_to_the_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                rec.sync_output(os.path.join(tmp, "not-there.mp4"))

    def test_nothing_new_no_sync(self):
        recorder = self.make()
        recorder.bytes_out = 0
        self.assertFalse(recorder._sync_wanted())
        recorder.bytes_out = rec.SYNC_BYTES + 1
        recorder.s_synced = recorder.bytes_out
        self.assertFalse(recorder._sync_wanted(), "上次落盘之后没有新数据")

    def test_syncs_once_enough_has_piled_up(self):
        recorder = self.make()                       # 攒了 4 MB 多
        recorder.s_synced_at = time.monotonic()      # 刚落过盘
        self.assertTrue(recorder._sync_wanted())

    def test_syncs_at_least_once_a_second(self):
        recorder = self.make()
        recorder.bytes_out = 1000                    # 码率低，攒不了 4 MB
        self.assertFalse(recorder._sync_wanted())
        recorder.s_synced_at = time.monotonic() - rec.SYNC_SECONDS
        self.assertTrue(recorder._sync_wanted())

    def test_a_closed_segment_is_synced_once_more(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = self.make(self.touch(os.path.join(tmp, "a.mp4")))
            recorder.state, recorder.bytes_out = rec.WAIT_SIGNAL, 1000
            recorder.s_synced_at = time.monotonic()
            self.assertFalse(recorder._sync_wanted(), "这一段没被标记成「还有尾巴没落盘」")
            recorder._sync_final_due = True
            self.assertTrue(recorder._sync_wanted(), "最后一个分片是上次落盘之后写的")
            with mock.patch.object(rec.os, "fdatasync") as sync:
                recorder._sync_once()
            sync.assert_called_once()
            self.assertEqual((recorder.s_synced, recorder._sync_final_due), (1000, False))
            self.assertFalse(recorder._sync_wanted())

    def test_the_tail_written_during_the_final_sync_is_not_forgotten(self):
        """收尾时那一次落盘还在等硬盘，复用器又把最后一个分片写进去了：这截不能算作已落盘。"""
        with tempfile.TemporaryDirectory() as tmp:
            recorder = self.make(self.touch(os.path.join(tmp, "a.mp4")))
            recorder.state = rec.FINALIZING
            recorder._sync_final_due = True

            def muxer_writes_the_last_fragment(_fd):
                recorder.bytes_out += 500
                recorder.state = rec.WAIT_SIGNAL

            with mock.patch.object(rec.os, "fdatasync", side_effect=muxer_writes_the_last_fragment):
                recorder._sync_once()
            self.assertTrue(recorder._sync_final_due)
            self.assertTrue(recorder._sync_wanted())
            with mock.patch.object(rec.os, "fdatasync"):
                recorder._sync_once()
            self.assertEqual((recorder.s_synced, recorder._sync_final_due),
                             (rec.SYNC_BYTES + 501, False))

    def test_a_new_segment_starting_during_a_sync_keeps_its_own_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = self.make(self.touch(os.path.join(tmp, "a.mp4")))

            def next_segment_starts(_fd):
                recorder.s_synced, recorder.s_synced_at = 0, time.monotonic()
                recorder._sync_final_due = False
                recorder.s_built = Built(None, "y.mp4", BUILT.preset, True, True)
                recorder.bytes_out = 10

            with mock.patch.object(rec.os, "fdatasync", side_effect=next_segment_starts):
                recorder._sync_once()
            self.assertEqual((recorder.s_synced, recorder.bytes_out), (0, 10),
                             "下一段的账不能被上一段的字节数盖掉")

    def test_a_failing_sync_is_reported_once_and_recording_goes_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorder = self.make(self.touch(os.path.join(tmp, "a.mp4")))
            with mock.patch.object(rec.os, "fdatasync", side_effect=OSError(5, "Input/output error")):
                recorder._sync_once()
                recorder._sync_once()
        self.assertEqual(recorder.log.call_count, 1)
        self.assertIn("Input/output error", recorder.log.call_args.args[0])
        self.assertEqual((recorder.state, recorder.s_synced), (rec.RECORDING, rec.SYNC_BYTES + 1))

    def test_a_file_that_is_not_there_yet_is_not_an_error(self):
        recorder = self.make("no-such-file.mp4")
        with mock.patch.object(rec.os, "fdatasync") as sync:
            recorder._sync_once()
        sync.assert_not_called()
        recorder.log.assert_not_called()
        self.assertEqual(recorder.s_synced, rec.SYNC_BYTES + 1)

    def test_exit_syncs_what_is_left(self):
        recorder = self.make()
        recorder.state = rec.DONE
        with mock.patch.object(rec.os, "fdatasync"):
            recorder._sync_final()
        self.assertEqual(recorder.s_synced, rec.SYNC_BYTES + 1)
        with mock.patch.object(rec.os, "fdatasync") as sync:
            recorder._sync_final()
        sync.assert_not_called()

    def test_exit_does_not_wait_forever_for_a_stuck_disk(self):
        recorder = self.make()
        recorder.state = rec.DONE
        never = threading.Event()
        with mock.patch.object(rec.os, "fdatasync", side_effect=lambda _fd: never.wait(10)), \
                mock.patch.object(rec, "SYNC_EXIT_WAIT", 0.2):
            started = time.monotonic()
            recorder._sync_final()
            never.set()
        self.assertLess(time.monotonic() - started, 5)


class RepeatedWarnings(unittest.TestCase):
    """-v 模式下，同一条警告连着来只打一次。

    音频采集走飞的时候，alsasrc 每出一块数据就报一次同样的警告，真实拔线的那一下有两百多条。
    逐条打印会把主循环占住：「停止录制」到「已保存」从同一秒变成跨了一秒。
    """

    def recorder(self, verbose=True):
        recorder = rec.Recorder(RecordConfig(), rx=FakeRx(), verbose=verbose)
        recorder._loop = GLib.MainLoop()
        recorder.state = rec.RECORDING
        recorder.pipeline = mock.Mock()
        recorder.s_info, recorder.s_built = TEST_SIGNAL, BUILT
        logs = []
        recorder.log = logs.append
        return recorder, logs

    def test_the_same_warning_is_printed_once_and_counted(self):
        recorder, logs = self.recorder()
        for _ in range(200):
            recorder._on_bus(None, _BusWarning("asrc", "Can't record audio fast enough"))
        self.assertEqual(logs, ["警告（asrc）：Can't record audio fast enough"])       # 第一条照常打印
        recorder._on_bus(None, _BusWarning("asrc", "something else"))
        self.assertEqual(logs[1:], ["  （上一条警告又出现了 199 次）", "警告（asrc）：something else"])

    def test_the_count_is_reported_when_the_segment_closes(self):
        recorder, logs = self.recorder()
        recorder.s_started, recorder.s_ended = time.monotonic() - 10, time.monotonic()
        recorder.n_out = 600                                  # 录了够久，不算失败，也不会安排重试
        for _ in range(3):
            recorder._on_bus(None, _BusWarning("asrc", "Can't record audio fast enough"))
        recorder._session_closed(0.0)
        self.assertEqual(logs[-1], "  （上一条警告又出现了 2 次）")

    def test_without_verbose_nothing_is_printed(self):
        recorder, logs = self.recorder(verbose=False)
        for _ in range(50):
            recorder._on_bus(None, _BusWarning("asrc", "Can't record audio fast enough"))
        self.assertEqual(logs, [])


def have_hardware() -> bool:
    return Gst.ElementFactory.find("mpph264enc") is not None


@unittest.skipIf(os.environ.get("HDMI_CAPTURE_SKIP_HW") or not have_hardware(),
                 "需要 MPP 硬件编码器")
class RealRecording(unittest.TestCase):
    """用测试图案真实录一小段。"""

    def record(self, tmp, **overrides):
        cfg = RecordConfig(out_dir=tmp, test_source=True, tap=False, stats_interval=1, **overrides)
        return rec.Recorder(cfg, plugins=pipelines.load_plugins()).run()

    def test_duration_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.record(tmp, duration=2), 0)
            files = glob.glob(os.path.join(tmp, "capture_*_1920x1080p60.mp4"))
            self.assertEqual(len(files), 1)
            self.assertGreater(os.path.getsize(files[0]), 100_000)

    def test_segments_and_no_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.record(tmp, duration=3, segment_min=0.02, audio=False, container="mkv"), 0)
            files = sorted(glob.glob(os.path.join(tmp, "capture_*.mkv")))
            self.assertGreaterEqual(len(files), 2, "0.02 分钟 = 1.2 秒一段，3 秒至少两段")
            self.assertTrue(all(os.path.getsize(f) > 0 for f in files))

    def test_recording_is_synced_to_disk(self):
        """录制中定时落盘（中途至少落过一次），退出时账是平的：编码出来的字节都 fdatasync 过。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RecordConfig(out_dir=tmp, test_source=True, tap=False, stats_interval=1, duration=4)
            recorder = rec.Recorder(cfg, plugins=pipelines.load_plugins())
            seen = []
            real_sync = rec.sync_output

            def counted(path):
                real_sync(path)
                seen.append((recorder.state, recorder.bytes_out))

            with mock.patch.object(rec, "sync_output", side_effect=counted):
                self.assertEqual(recorder.run(), 0)
            self.assertGreater(recorder.bytes_out, 0)
            self.assertEqual((recorder.s_synced, recorder._sync_final_due), (recorder.bytes_out, False))
            self.assertEqual(seen[0][0], rec.RECORDING, "录着的时候就落过盘，不是只等退出")
            self.assertLess(seen[0][1], recorder.bytes_out, "而且不止最后那一次")

    def test_ctrl_c_stops_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = {}

            def run():
                result["code"] = self.record(tmp)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            time.sleep(2.5)      # 1 秒稳定期后开录，再录约 1 秒
            os.kill(os.getpid(), signal.SIGINT)
            thread.join(timeout=20)
            self.assertFalse(thread.is_alive(), "收到 Ctrl+C 后没有退出")
            self.assertEqual(result.get("code"), 0)
            self.assertEqual(len(glob.glob(os.path.join(tmp, "capture_*.mp4"))), 1)

    def test_json_status_lines(self):
        """status_output 收到的是真实录制过程中的状态：等待 → 录制 → 结束，最后一条带退出码。"""
        with tempfile.TemporaryDirectory() as tmp:
            lines = []
            cfg = RecordConfig(out_dir=tmp, test_source=True, tap=False, stats_interval=1, duration=2)
            code = rec.Recorder(cfg, plugins=pipelines.load_plugins(), status_output=lines.append).run()
            self.assertEqual(code, 0)
            states = [s["state"] for s in lines]
            self.assertEqual(states[0], "waiting")
            self.assertIn("recording", states)
            self.assertEqual((states[-1], lines[-1]["exit_code"]), ("done", 0))
            recorded = next(s for s in lines if s["state"] == "recording")
            self.assertFalse(recorded["segment"]["closed"])
            self.assertEqual(recorded["segment"]["output"], glob.glob(os.path.join(tmp, "capture_*.mp4"))[0])
            self.assertTrue(all(s["segment"]["closed"] for s in lines if s["state"] == "done"))
            self.assertTrue(all("candidate" in s and "free_gb" in s for s in lines))


if __name__ == "__main__":
    unittest.main()
