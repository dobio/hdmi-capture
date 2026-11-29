"""采集状态机：等信号 → 编码输出 → 断信号 / 换格式时收尾并重开。

驱动在信号丢失时只是停止送帧，不发错误，v4l2src 会跟着静默卡住。所以这里
不依赖总线上出错，而是主动盯着三件事：编码器有没有新帧出来、信号还在不在、
输入格式有没有变。
"""
from __future__ import annotations

import ctypes
import glob
import json
import os
import re
import shutil
import signal
import sys
import threading
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from .hdmi import HdmiRx, NoSignal, fps_text  # noqa: E402
from .pipelines import RecordConfig, build_record_pipeline, needs_range_fix, output_stem  # noqa: E402

WAIT_SIGNAL = "等待信号"
RECORDING = "录制中"
FINALIZING = "收尾中"
DONE = "结束"

TICK_MS = 500
STABLE_SECONDS = 1.0      # 时序要连续稳定这么久才开录
FIRST_FRAME_SECONDS = 5.0  # 开流后这么久还没画面就放弃
STALL_SECONDS = 1.5       # 录制中这么久没有新帧算卡帧
EOS_SECONDS = 3.0         # 发出 EOS 后等它跑完的上限；信号正常时不到 0.1 秒
TEARDOWN_QUIET_SECONDS = 1.0   # 拆管线超过这么久就说一声
TEARDOWN_SIGNAL_GRACE = 5.0    # 信号恢复后，上一段的管线这么久还没关掉就报错退出
AUDIO_WAIT_SECONDS = 3.0       # 画面稳定了但音频还没起来时最多再等这么久
AUDIO_CONFIRM_SECONDS = 0.4    # 录制中音频出现，连续探测到这么久才算数
# 相邻两块音频之间，「真实时间 − 音频时间戳」变了这么多就算时间轴错乱。
# 正常时这个差只在一个固定的延迟附近抖动（几毫秒以内）；出错时一下跳零点几秒到几十秒。
AUDIO_JUMP_NS = 150 * Gst.MSECOND
AUDIO_TIMELINE_FAULTS = 3    # 连续这么多段都因为音频时间轴错乱而结束，就改成只录视频
DISK_CHECK_SECONDS = 10.0
# 录制中定时把文件 fdatasync 到硬盘（见 _sync_loop）。
#
# 不这么做的话，数据全攒在内存里，内核隔 30 秒左右才往硬盘倒一次：4K60 下每次 200 MB
# 上下，要倒 5~8 秒。机械移动硬盘（exFAT 用户态驱动）每写一块都要先读硬盘上一小段，
# 平时几毫秒，赶上内核在倒数据就得排在后面等半秒，每秒只能写进去 0.25 MB，管线几秒
# 后就卡住。2026-11-26 实测：录到移动硬盘，第 30~36 秒必报「卡帧」。隔一小会儿落一次盘，
# 内核攒不出这么一大坨；实测写入最多停 0.25 秒左右。顺带的好处：断电或拔硬盘最多丢
# 最后一秒。
SYNC_BYTES = 4 << 20       # 没落盘的数据攒到这么多就落一次（4K60 下大约半秒一次）
SYNC_SECONDS = 1.0         # 码率低、攒不了这么多时，最多这么久也落一次
SYNC_TICK = 0.1            # 后台线程多久看一次要不要落盘
SYNC_EXIT_WAIT = 5.0       # 退出前等最后一次落盘最多这么久：硬盘卡住也不能拖住退出
# 连续失败后的重试间隔。第 0 项是 0：上一次录得好好的、只是信号没了，不用等。
BACKOFF = (0.0, 1.0, 2.0, 5.0)

STATE_NAMES = {WAIT_SIGNAL: "waiting", RECORDING: "recording", FINALIZING: "finalizing", DONE: "done"}
STATUS_PREFIX = "@@status "      # --json-status 的状态行：以此开头，后面是一个 JSON 对象
STATUS_SECONDS = 1.0             # 状态没变时，最多每秒报一次
_stdout_muted = False


def _mute_stdout() -> None:
    """stdout 写不出去了（读端关了、磁盘满）：以后不打印了，录制照常进行。

    必须这么做。log() 是在 GLib 的回调里调用的，而 GLib 的回调抛一次异常就会被移除：
    stdout 一断，_tick 就此消失，信号丢失检测、卡帧检测、磁盘保护全都没了。
    """
    global _stdout_muted
    if _stdout_muted:
        return
    _stdout_muted = True
    try:
        replacement = open(os.devnull, "w", encoding="utf-8")
    except OSError:
        return
    try:
        os.dup2(replacement.fileno(), 1)       # 直接往 fd 1 写的输出（比如 C 库里的）也一并静音
    except OSError:
        pass
    # 换掉 sys.stdout 而不是只换 fd：旧的缓冲对象里可能还留着没写出去的字节。
    sys.stdout = replacement
    try:
        print("stdout 写不出去了，之后的日志不再打印（录制不受影响）", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def log(message: str) -> None:
    try:
        print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)
    except (OSError, ValueError):
        _mute_stdout()


def emit_status(status: dict) -> None:
    """--json-status 用：把状态打成一行 JSON。人读的日志不受影响。"""
    try:
        text = STATUS_PREFIX + json.dumps(status, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return
    try:
        print(text, flush=True)
    except (OSError, ValueError):
        _mute_stdout()


def soc_temperature() -> float | None:
    for path in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        try:
            with open(os.path.join(path, "type")) as f:
                if f.read().strip() != "soc-thermal":
                    continue
            with open(os.path.join(path, "temp")) as f:
                return int(f.read().strip()) / 1000
        except (OSError, ValueError):
            continue
    return None


def output_files(path: str) -> list[str]:
    """path 是分段模板时，展开成已经录出来的各段（按名字排好）；否则就是它自己。"""
    if "%" not in path:
        return [path]
    return sorted(glob.glob(re.sub(r"%0?\d*d", "*", path)))


def file_mib(path: str) -> float:
    """文件大小。path 是分段模板时把所有段加起来。"""
    total = 0
    for p in output_files(path):
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total / 2**20


def sync_output(path: str) -> None:
    """把输出文件里的数据 fdatasync 到硬盘（分段模板就是已经录出来的各段）。

    自己另开一个只读的文件描述符，不碰管线手里那个。出错原样抛出。
    """
    for p in output_files(path):
        fd = os.open(p, os.O_RDONLY)
        try:
            os.fdatasync(fd)
        finally:
            os.close(fd)


def audio_device_opens(device: str) -> bool:
    """看这个 ALSA 采集设备现在能不能打开。

    HDMI 音频设备在没有信号时打不开（驱动返回 No such device），所以开录前先试一下，
    比在管线里靠出错消息的来源判断可靠。只试打开，不读数据；采集参数由管线自己设。
    加载不了 libasound 时按能打开算，真打不开的话管线会报错，那边还有一层处理。
    """
    try:
        alsa = ctypes.CDLL("libasound.so.2")
    except OSError:
        return True
    alsa.snd_pcm_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p,
                                  ctypes.c_int, ctypes.c_int]
    alsa.snd_pcm_open.restype = ctypes.c_int
    alsa.snd_pcm_close.argtypes = [ctypes.c_void_p]
    alsa.snd_pcm_close.restype = ctypes.c_int
    handle = ctypes.c_void_p()
    # SND_PCM_STREAM_CAPTURE = 1；最后一个参数 0 是阻塞模式。
    if alsa.snd_pcm_open(ctypes.byref(handle), device.encode(), 1, 0) != 0:
        return False
    alsa.snd_pcm_close(handle)
    return True


class Recorder:
    def __init__(self, cfg: RecordConfig, plugins=frozenset(),
                 rx: HdmiRx | None = None, verbose: bool = False, status_output=None):
        self.cfg = cfg
        self.activity = "采集" if cfg.out_dir is None else "录制"
        self.video_only_message = "只采集视频" if cfg.out_dir is None else "只录视频"
        self.plugins = plugins      # 可用的插件元素名，见 pipelines.load_plugins()
        self.rx = rx
        self.verbose = verbose
        self.state = WAIT_SIGNAL
        self.status_output = status_output   # 收状态字典的回调（网页服务用），见 _publish_status()
        self._status_key = None
        self._status_at = 0.0

        self.pipeline: Gst.Pipeline | None = None
        self._loop: GLib.MainLoop | None = None
        self._bus_id: int | None = None
        self.exit_code: int | None = None
        self.retry_at = 0.0
        self.stable_key = None
        self.stable_since = 0.0
        self.failures = 0
        self.waiting_text: str | None = None
        self.audio_broken = False       # 这个信号的音频设备打不开，后面只录视频

        # 当前这一段录制的信息
        self.s_info = None
        self.s_built = None
        self.s_started = 0.0
        self.s_first_deadline = 0.0
        self.s_last_out = 0.0
        self.s_last_disk = 0.0
        self.s_last_stats = 0.0
        self._stop_exit: int | None = None
        self.eos_deadline = 0.0
        self.n_in = 0
        self.n_out = 0
        self.bytes_out = 0
        self._signals = 0
        self.s_ended = 0.0           # 这一段实际录到的时刻（不等收尾）
        self.awaiting_eos = False
        self.teardown_started = 0.0  # 开始拆管线的时刻
        self.teardown_quiet_logged = False
        self.signal_back_at = None   # 拆管线期间信号恢复的时刻
        self.audio_wait_logged = False
        self.audio_seen_at = None    # 没有音频的那一段里，音频出现的时刻
        self.audio_dropped = 0       # 这一段里拦下的坏音频块数
        self.audio_off_ref = None    # 上一块正常音频的「真实时间 − 时间戳」
        self.audio_off_change_ns = 0 # 正常音频里，这个差在相邻两块之间最大变了多少
        self.audio_jump_ns = None    # 音频时间戳相对真实时间跳了多少；没跳过是 None
        self.timeline_faults = 0     # 信号没断的情况下，连续几段因为音频时间轴错乱而结束
        self.last_warning = None     # -v 用：上一条打印过的警告，同一条连着来不再重复打印
        self.warning_repeats = 0

        # 落盘的账，见 SYNC_BYTES
        self.s_synced = 0            # bytes_out 在上一次落盘时的值：到那儿为止的数据都在硬盘上
        self.s_synced_at = 0.0       # 上一次落盘的时刻
        self._sync_final_due = False # 这一段关掉了，最后一点数据还要落一次盘
        self._sync_error = False     # 落盘失败的提醒只发一次
        self._sync_stop = threading.Event()

    # ------------------------------------------------------------ 公开入口

    def run(self) -> int:
        cfg = self.cfg
        if cfg.out_dir is not None:
            cfg.out_dir = os.path.abspath(os.path.expanduser(cfg.out_dir))
            os.makedirs(cfg.out_dir, exist_ok=True)
        if self.rx is None and not cfg.test_source:
            self.rx = HdmiRx(cfg.device)

        self._loop = GLib.MainLoop()
        GLib.timeout_add(TICK_MS, self._tick)
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._on_signal, sig)
        if cfg.out_dir is not None:
            threading.Thread(target=self._sync_loop, daemon=True).start()
            self.log(f"输出目录：{cfg.out_dir}")
        self._tick()          # 不等第一个定时器，马上探测一次信号
        try:
            self._loop.run()
        finally:
            # 先落盘、再关驱动、最后报「结束」：看状态的人（网页服务）据此认为录像已经安全。
            if cfg.out_dir is not None:
                self._sync_stop.set()
                self._sync_final()
            # 走到这里时，管线要么已经关掉，要么 _quit() 已经交给别的线程去关。
            if self.rx is not None:
                self.rx.close()
            # 以 _quit() 收尾的那条路之后不会再有 _tick，最后这个状态要在这里补上。
            self._publish_status(force=True)
        return self.exit_code if self.exit_code is not None else 0

    def log(self, message: str) -> None:
        log(message)

    def _status(self) -> dict:
        """当前状态的快照，给 --json-status 用。只读，不改任何东西。"""
        live = self.state in (RECORDING, FINALIZING)
        info, built = self.s_info, self.s_built
        out = {
            "v": 1,
            "pid": os.getpid(),
            "time": time.time(),
            "state": STATE_NAMES[self.state],
            "signals": self._signals,           # 收到过几次 SIGINT / SIGTERM
            "waiting": self.waiting_text if self.state == WAIT_SIGNAL else None,
            "candidate": None,                  # 检测到了信号、还在等它稳定
            "audio_broken": self.audio_broken,
            "failures": self.failures,
            "timeline_faults": self.timeline_faults,
            "segment": None,
            "duration": self.cfg.duration,
            "segment_min": self.cfg.segment_min,
            "temp_c": soc_temperature(),
            "free_gb": None,
            "exit_code": self.exit_code,
        }
        key = self.stable_key                 # (info.key, 有没有音频, 采样率)
        if key is not None and self.state == WAIT_SIGNAL:
            width, height, fps, fourcc = key[0]
            out["candidate"] = {"width": width, "height": height, "fps": float(fps), "fourcc": fourcc,
                                "audio": bool(key[1]), "audio_rate": key[2]}
        # s_info / s_built / s_ended 从不清空：不是在录制的话，这些是上一段留下的。
        if built is not None and info is not None:
            t = info.timing
            if self.state == RECORDING:
                elapsed = time.monotonic() - self.s_started      # 和「已录」用的是同一个算法
            elif self.s_ended >= self.s_started:
                elapsed = self.s_ended - self.s_started
            else:
                elapsed = None
            segment = {
                "output": built.output,
                "template": built.output is not None and "%" in built.output,
                "closed": not live,
                "audio": built.audio,
                "width": t.width, "height": t.height, "fps": float(t.fps),
                "encoder": built.preset.encoder,
                "elapsed_s": None if elapsed is None else round(elapsed, 3),
                "frames_in": self.n_in, "frames_out": self.n_out,
                "bytes": self.bytes_out,
                "file_bytes": None,
                "audio_dropped": self.audio_dropped,
            }
            if built.output is not None:
                try:
                    segment["file_bytes"] = round(file_mib(built.output) * 2**20)
                except OSError:
                    pass
            out["segment"] = segment
        if self.cfg.out_dir is not None:
            try:
                out["free_gb"] = round(shutil.disk_usage(self.cfg.out_dir).free / 2**30, 2)
            except OSError:
                pass
        return out

    def _publish_status(self, force: bool = False) -> None:
        """把状态交给 status_output。只是旁路：出任何错都不能影响录制。"""
        if self.status_output is None:
            return
        try:
            status = self._status()
            segment = status["segment"] or {}
            key = (status["state"], status["waiting"], status["candidate"], status["audio_broken"],
                   segment.get("output"), segment.get("closed"), status["exit_code"])
            now = time.monotonic()
            if not force and key == self._status_key and now - self._status_at < STATUS_SECONDS:
                return
            self._status_key, self._status_at = key, now
            self.status_output(status)
        except Exception:           # noqa: BLE001
            pass

    # ------------------------------------------------------------ 信号

    def _stalled(self) -> bool:
        """编码器是不是有一阵子没出新帧了。"""
        return self.n_out > 0 and time.monotonic() - self.s_last_out > STALL_SECONDS

    def _on_signal(self, signum: int) -> bool:
        self._signals += 1
        if self.state in (WAIT_SIGNAL, DONE):
            self._quit(0)
            return False
        if self._signals >= 2:
            self.log("强制退出")
            self._quit(130)
            return False
        if self.state == FINALIZING:
            # 已经在收尾了（比如刚断信号）：记下「收完就退出」，不能把这次按键吞掉。
            if self._stop_exit is None:
                self._stop_exit = 0
            self.log("正在收尾，收完就退出…")
            return True
        self.log("正在收尾（再按一次 Ctrl+C 立即退出）…")
        self._finalize("用户停止", exit_code=0)
        return True

    def _quit(self, code: int) -> None:
        self.exit_code = code
        self.state = DONE
        pipeline, self.pipeline = self.pipeline, None
        if pipeline is not None:
            self._remove_bus_watch(pipeline)
            # 拆管线可能卡住，而这里马上就要退出主循环了：放到别的线程里做，
            # 进程退出时它自然结束。
            threading.Thread(target=pipeline.set_state, args=(Gst.State.NULL,),
                             daemon=True).start()
        self._loop.quit()

    # ------------------------------------------------------------ 每半秒一次

    def _tick(self) -> bool:
        if self.state == WAIT_SIGNAL:
            self._wait_for_signal()
        elif self.state == RECORDING:
            self._check_recording()
        elif self.state == FINALIZING:
            self._check_finalize()
        # 状态变化都在主上下文里串行执行：不经过 _tick 的那些，最晚在这里被报出去。
        self._publish_status()
        return True

    def _check_finalize(self) -> None:
        """收尾期间的看门狗。拆管线在别的线程里做，这里只用计时器盯着。"""
        now = time.monotonic()
        if self.awaiting_eos:
            if now > self.eos_deadline:
                self.log("等待收尾超时，直接关闭")
                self._begin_teardown()
            return
        quiet = now - self.teardown_started
        if quiet > TEARDOWN_QUIET_SECONDS and not self.teardown_quiet_logged:
            self.teardown_quiet_logged = True
            self.log("  正在关闭这一段的管线。信号源停住的时候，要等信号回来才关得掉…")
        if quiet <= TEARDOWN_QUIET_SECONDS or self.cfg.test_source:
            return
        try:
            info = self.rx.probe()
        except NoSignal:
            return
        if info.problems:
            return
        if self.signal_back_at is None:
            self.signal_back_at = now
            self.log("  信号已恢复，等上一段的管线关闭…")
        elif now - self.signal_back_at > TEARDOWN_SIGNAL_GRACE:
            self.log(f"上一段的管线在信号恢复后还是关不掉，请重新开始{self.activity}。")
            self._quit(4)

    def _wait_for_signal(self) -> None:
        now = time.monotonic()
        if now < self.retry_at:
            return
        if self.cfg.test_source:
            info = self.cfg.test_signal
        else:
            try:
                info = self.rx.probe()
            except NoSignal as e:
                self._waiting(str(e))
                return
        if info.problems:
            self._waiting("；".join(info.problems))
            return
        self.waiting_text = None
        # 音频的状态也算进「信号有没有变」：信号恢复时驱动会先报 44100 Hz 再改成
        # 实际采样率，那是个过渡值，按它配采集会把声音录错。
        key = (info.key, info.audio_present, info.audio_rate)
        if key != self.stable_key:
            self.stable_key = key
            self.stable_since = now
            self.audio_wait_logged = False
            self.log(f"检测到信号：{self._describe(info)}")
            return
        if now - self.stable_since < STABLE_SECONDS:
            return
        # 画面稳定了但音频还没起来，最多再等一会儿。实测信号恢复时音频比画面晚
        # 半秒左右；抢在它前面开录的话，整段都没有声音。
        if (self.cfg.audio and not info.audio_present and not self.audio_broken
                and now - self.stable_since < AUDIO_WAIT_SECONDS):
            if not self.audio_wait_logged:
                self.audio_wait_logged = True
                self.log(f"  画面稳定了，等音频起来（最多 {AUDIO_WAIT_SECONDS:g} 秒）…")
            return
        self._start_session(info, now)

    def _waiting(self, text: str) -> None:
        # 同一句只说一次，免得每半秒刷屏。
        if text != self.waiting_text:
            self.waiting_text = text
            self.log(f"等待信号：{text}")
        self.stable_key = None
        self.audio_broken = False     # 下一个信号重新尝试录音频
        self.timeline_faults = 0

    def _describe(self, info) -> str:
        t = info.timing
        text = f"{t.width}x{t.height}p{fps_text(t.fps)}"
        if info.is_rgb:
            text += "，RGB"
        else:
            text += f"，{info.fourcc}"
        if info.range_name is not None:
            text += "（Full 范围）" if info.range_name == "full" else "（Limited 范围）"
        if info.audio_present:
            text += f"，有音频 {info.audio_rate} Hz"
        else:
            text += "，无音频"
        return text

    def _check_recording(self) -> None:
        now = time.monotonic()
        if self.n_out == 0 and now > self.s_first_deadline:
            self._finalize(f"开流 {FIRST_FRAME_SECONDS:g} 秒仍没有画面")
            return
        reason = self._signal_problem()
        if reason is None and self.audio_jump_ns is not None:
            # 音频时间轴错乱了。_probe_audio() 发现的那一刻已经请主循环立刻处理，
            # 这里是兜底：那个请求万一被别的事拖住，最晚半秒后由这里结束这一段。
            reason = "音频时间轴错乱"
        if reason:
            self._finalize(reason)
            return
        if self._stalled():
            self._finalize(f"{STALL_SECONDS:g} 秒没有新的编码输出（卡帧）")
            return
        if self.cfg.duration is not None and now - self.s_started >= self.cfg.duration:
            self._finalize("达到设定时长", exit_code=0)
            return
        if self.cfg.out_dir is not None and now - self.s_last_disk >= DISK_CHECK_SECONDS:
            self.s_last_disk = now
            free = shutil.disk_usage(self.cfg.out_dir).free / 2**30
            if free < self.cfg.min_free_gb:
                self._finalize(f"磁盘剩余 {free:.1f} GB，低于 {self.cfg.min_free_gb:g} GB", exit_code=2)
                return
        if now - self.s_last_stats >= self.cfg.stats_interval:
            self.s_last_stats = now
            self._print_stats()

    def _signal_problem(self) -> str | None:
        """信号还在不在、格式有没有变。没问题返回 None。"""
        if self.cfg.test_source:
            return None
        info = self.s_info
        try:
            t = self.rx.query_timing()
        except NoSignal as e:
            return f"信号丢失（{e}）"
        old = info.timing
        if (t.width, t.height, t.fps) != (old.width, old.height, old.fps):
            return f"输入格式变成 {t.width}x{t.height}p{fps_text(t.fps)}"
        if not self.rx.power_present():
            return "HDMI 5V 消失"
        if self.s_built.audio and self.rx.audio_rate() != info.audio_rate:
            return "音频采样率变了"
        if self.cfg.audio and not self.s_built.audio and not self.audio_broken:
            # 开录时还没有音频，现在有了：重开一段带音频的。
            # 要连续探测到才算，避开音频刚起来时的抖动。
            if not self.rx.audio_present():
                self.audio_seen_at = None
            elif self.audio_seen_at is None:
                self.audio_seen_at = time.monotonic()
            elif time.monotonic() - self.audio_seen_at >= AUDIO_CONFIRM_SECONDS:
                return "音频起来了，重开一段带音频的"
        return None

    # ------------------------------------------------------------ 开录 / 收尾

    def _start_session(self, info, now: float) -> None:
        stem = ""
        if self.cfg.out_dir is not None:
            free = shutil.disk_usage(self.cfg.out_dir).free / 2**30
            if free < self.cfg.min_free_gb:
                self.log(f"磁盘剩余 {free:.1f} GB，低于 {self.cfg.min_free_gb:g} GB，停止")
                self._quit(2)
                return
            stem = output_stem(info, self.cfg.name_prefix, time.strftime("%Y%m%d-%H%M%S"))
        audio = self.cfg.audio and info.audio_present and not self.audio_broken
        if audio and not self.cfg.test_source and not audio_device_opens(self.cfg.audio_device):
            self.log(f"音频设备 {self.cfg.audio_device} 打不开，这一段{self.video_only_message}")
            self.audio_broken = True
            audio = False
        try:
            built = build_record_pipeline(self.cfg, info, stem, self.plugins, audio=audio)
        except Exception as e:  # 管线描述、属性名写错等
            self.log(f"管线搭建失败：{e}")
            self._count_failure()
            return
        # 先把落盘的账清了再公布这一段：落盘线程靠 s_built 认「现在录的是哪一段」。
        self.s_synced, self.s_synced_at, self._sync_final_due = 0, now, False
        self.s_built = built
        self.s_info = info
        self.pipeline = built.pipeline
        self.n_in = self.n_out = 0
        self.bytes_out = 0
        self._stop_exit = None
        self.s_started = now
        self.s_last_out = now
        self.s_first_deadline = now + FIRST_FRAME_SECONDS
        self.s_last_disk = now
        self.s_last_stats = now
        self.teardown_started = 0.0
        self.teardown_quiet_logged = False
        self.signal_back_at = None
        self.audio_seen_at = None
        self.audio_dropped = 0
        self.audio_off_ref = None
        self.audio_off_change_ns = 0
        self.audio_jump_ns = None
        pipeline = built.pipeline
        enc = pipeline.get_by_name("enc")
        enc.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._probe_in)
        enc.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._probe_out)
        # 音频的时间轴在信号不稳时会错乱，进文件前先拦下来（见 _audio_off_track）。
        audio_src = pipeline.get_by_name("asrc")
        if audio_src is not None:
            audio_src.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._probe_audio)
        self._bus_id = built.pipeline.get_bus().add_watch(GLib.PRIORITY_DEFAULT, self._on_bus)

        p = built.preset
        what = f"{p.encoder} {p.bps / 1_000_000:g} Mbps，GOP {p.gop} 帧"
        if p.level is not None:
            what += f"，level {p.level / 10:g}"
        what += "，RGA 色彩转换" if built.csc else ""
        what += "，全范围→限幅范围" if built.range_converted else ""
        what += f"，AAC {self.cfg.audio_bitrate // 1000}k" if built.audio else "，无音频"
        if needs_range_fix(info) and not built.range_converted:
            self.log("警告：信号是全范围的 YUV，但没能做范围转换（colorfix 插件没编译，"
                     "或用了 --csc hw）。画面对比度会偏高。"
                     "先运行 make -C gst-plugins/colorfix。")
        self.state = RECORDING
        if built.output is None:
            self.log("开始采集 → 本机回环流")
        else:
            self.log(f"开始录制 → {built.output}")
        self.log(f"  {what}")
        self.pipeline.set_state(Gst.State.PLAYING)

    def _probe_in(self, pad, probe_info):
        self.n_in += 1
        return Gst.PadProbeReturn.OK

    def _probe_out(self, pad, probe_info):
        self.n_out += 1
        self.s_last_out = time.monotonic()
        buf = probe_info.get_buffer()
        if buf is not None:
            self.bytes_out += buf.get_size()
        return Gst.PadProbeReturn.OK

    def _probe_audio(self, pad, probe_info):
        """时间轴一错乱，后面的音频就都不进文件，并请主循环结束这一段。"""
        buf = probe_info.get_buffer()
        if buf is None or buf.pts == Gst.CLOCK_TIME_NONE:
            return Gst.PadProbeReturn.OK
        # 优先级要和总线监听拉平（idle_add 默认的优先级比它低）：出这种错的时候 alsasrc 正
        # 每出一块数据就报一次警告，总线一直是「有事」的状态，低优先级的请求会一直轮不上。
        # 实测拔线那一下有两百多条这样的警告。_check_recording() 还会兜一次底，最晚半秒。
        if self._audio_off_track(buf.pts, lambda _jump: GLib.idle_add(
                self._audio_timeline_jump, self.pipeline, priority=GLib.PRIORITY_DEFAULT)):
            return Gst.PadProbeReturn.OK
        self.audio_dropped += 1
        return Gst.PadProbeReturn.DROP

    def _audio_off_track(self, pts: int, on_jump=None) -> bool:
        """音频的时间戳还跟得上真实时间吗？跟不上的那一块和它后面的都算坏数据。

        拿系统时钟做参照，只看相邻两块之间的变化：正常时「真实时间 − 时间戳」
        就是采集延迟，只会抖动几毫秒；信号不稳时采集会不等时钟、有多快读多快，
        时间戳（按已读的采样数算）一下跳到几十秒以后。实测一个 14 秒的文件
        因此多出 44 秒的音频。

        不能拿管线时钟当参照：带音频录制时，管线用的就是音频源自己的时钟，
        它和音频时间戳同出一个采样计数，一起跳，相减查不出问题。

        第一次发现跳变时调用 on_jump(跳变了多少纳秒)，之后只返回 False。
        """
        off = time.monotonic_ns() - pts
        ref = self.audio_off_ref
        change = abs(off - ref) if ref is not None else 0
        if change > AUDIO_JUMP_NS:
            if self.audio_jump_ns is None:
                self.audio_jump_ns = ref - off       # 正数：时间戳跳到了真实时间前面
                if on_jump is not None:
                    on_jump(self.audio_jump_ns)
            return False
        self.audio_off_ref = off
        if change > self.audio_off_change_ns:        # 只记正常的那些：判断依据在真实信号上够不够宽
            self.audio_off_change_ns = change
        return True

    def _audio_timeline_jump(self, pipeline) -> bool:
        """主循环线程：音频时间轴错乱了，这一段到此为止。

        多半是信号刚断，音频采集先乱了；能问出信号的问题就用那个原因，更直白。
        """
        if self.state == RECORDING and pipeline is self.pipeline:
            self._finalize(self._signal_problem() or "音频时间轴错乱")
        return False

    def _on_bus(self, bus, msg) -> bool:
        if self.pipeline is None:       # 这一段已经开始拆了，撤掉这个 watch
            return False
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            src = msg.src.get_name() if msg.src is not None else "?"
            self.log(f"管线错误（{src}）：{err.message}")
            if self.verbose and dbg:
                self.log("  " + dbg.strip().replace("\n", "\n  "))
            if self.state in (RECORDING, FINALIZING):
                if src == "asrc" and self.s_built is not None and self.s_built.audio:
                    if time.monotonic() - self.s_started < 3:
                        self.log(f"音频设备打不开，接下来{self.video_only_message}")
                        self.audio_broken = True
                    else:
                        self.log("音频中途出错，重开一段（仍然带音频）")
                self._begin_teardown()
        elif msg.type == Gst.MessageType.EOS and self.state in (RECORDING, FINALIZING):
            self._begin_teardown()
        elif self.verbose and msg.type == Gst.MessageType.WARNING:
            warn, _ = msg.parse_warning()
            self._warn(f"警告（{msg.src.get_name() if msg.src else '?'}）：{warn.message}")
        return True

    def _warn(self, text: str) -> None:
        """同一条警告连着来只打一次，换了别的警告、或者这一段结束时再补报次数。

        音频采集走飞的时候，alsasrc 每出一块数据就报一次同样的警告，实测拔线那一下有
        两百多条。逐条打印会把主循环占住：「停止录制」到「已保存」从同一秒变成跨了一秒，
        排在后面的回调也跟着等。
        """
        if text == self.last_warning:
            self.warning_repeats += 1
            return
        self._close_warning()
        self.last_warning, self.warning_repeats = text, 0
        self.log(text)

    def _close_warning(self) -> None:
        if self.warning_repeats:
            self.log(f"  （上一条警告又出现了 {self.warning_repeats} 次）")
            self.warning_repeats = 0
        self.last_warning = None

    def _finalize(self, reason: str, exit_code: int | None = None) -> None:
        """停止这一段：先把手里剩下的数据写进文件，再拆管线。

        EOS 从采集源后面的队列发出去（见 Built.eos_points），而不是发给整条管线。
        发给管线时 EOS 先到采集源，源元素要等自己的数据线程退出才能往下传，
        而信号停住的时候这个线程退不出来：音频源卡在 read() 里，要等信号回来。
        实测拔线后「已保存」因此会拖到重新插上才出现，期间主循环也冻着。
        直接拆管线也不行：复用器里还没落盘的最后一个分片会丢（实测丢 0.9 秒）。
        """
        if self.state != RECORDING:
            return
        self.state = FINALIZING
        self._stop_exit = exit_code
        self.s_ended = time.monotonic()
        self.log(f"停止{self.activity}：{reason}")
        pipeline = self.pipeline
        points = self.s_built.eos_points
        threading.Thread(target=self._send_eos, args=(pipeline, points),
                         daemon=True).start()
        self.awaiting_eos = True
        self.eos_deadline = time.monotonic() + EOS_SECONDS

    @staticmethod
    def _send_eos(pipeline, names) -> None:
        if pipeline is None:
            return
        for name in names:
            element = pipeline.get_by_name(name)
            if element is not None:
                element.send_event(Gst.Event.new_eos())

    def _begin_teardown(self) -> None:
        """开始拆管线。set_state 在别的线程里做，主循环保持响应。"""
        if self.state == DONE or (self.pipeline is None and not self.awaiting_eos):
            return
        if self.state == RECORDING:      # 管线自己出错了，还没走过 _finalize
            self.state = FINALIZING
            self.s_ended = time.monotonic()
        self.awaiting_eos = False
        pipeline, self.pipeline = self.pipeline, None
        if pipeline is None:
            self._session_closed(0.0)
            return
        self._remove_bus_watch(pipeline)
        self.teardown_started = time.monotonic()

        def worker():
            started = time.monotonic()
            pipeline.set_state(Gst.State.NULL)
            # 回到主循环线程里做收尾之后的决定（GLib.idle_add 是线程安全的）。
            # 优先级和总线监听拉平：总线正忙的时候这个决定也不能一直往后排。
            GLib.idle_add(self._session_closed, time.monotonic() - started,
                          priority=GLib.PRIORITY_DEFAULT)

        threading.Thread(target=worker, daemon=True).start()

    def _session_closed(self, elapsed: float) -> bool:
        """管线关掉了（或者早就没了）。由主循环调用，做收尾之后的决定。"""
        # 录像的最后一个分片是在上一次落盘之后写进去的。
        self._sync_final_due = self.cfg.out_dir is not None and self.n_out > 0
        if self.state == DONE:          # 用户已经要求退出，_quit() 定好了退出码
            return False
        # 时长按实际编码的帧数算：开流、等待、卡帧检测的时间不在文件里。
        lasted = self.s_ended - self.s_started
        fps = self.s_info.timing.fps
        if self.n_out:
            lasted = min(lasted, self.n_out / fps)
        output = self.s_built.output
        if output is not None:
            self.log(f"已保存 → {output}")
            self.log(f"  时长 {self._clock(lasted)}，编码 {self.n_out} 帧，{file_mib(output):.0f} MB")
        if elapsed >= TEARDOWN_QUIET_SECONDS:
            self.log(f"  （关闭管线用了 {elapsed:.1f} 秒）")
        self._close_warning()
        if self.verbose and self.s_built.audio and self.audio_off_change_ns:
            # 正常数据里这个差最大变了多少。判断依据在真实信号上够不够宽，看的就是这个数。
            self.log(f"  （音频时间戳相对真实时间的最大波动 "
                     f"{self.audio_off_change_ns / Gst.MSECOND:.0f} 毫秒，"
                     f"超过 {AUDIO_JUMP_NS / Gst.MSECOND:.0f} 毫秒才算错乱）")
        if self.audio_dropped:
            text = f"  （拦下了 {self.audio_dropped} 块时间轴错乱的音频数据"
            if self.audio_jump_ns is not None:
                text += f"，音频时间戳一下跳了 {abs(self.audio_jump_ns) / Gst.SECOND:.1f} 秒"
            self.log(text + "）")
        if self._stop_exit is not None:
            self._quit(self._stop_exit)
            return False
        if lasted >= 5 and self.n_out > 0:
            self.failures = 0
        else:
            self._count_failure()
            if self.state == DONE:
                return False
        if self.audio_jump_ns is not None:
            # 这一段是音频时间轴错乱结束的。信号没断却一次又一次，说明这个信号源上的
            # 音频没法正常录（判断依据在真实信号上还没校准过），不能一直重试到放弃：
            # 录成没有声音的，总比录不了强。信号断开再接入时会重新尝试。
            self.timeline_faults += 1
            if self.timeline_faults >= AUDIO_TIMELINE_FAULTS:
                self.log(f"音频的时间轴连续 {self.timeline_faults} 段录着录着就错乱，"
                     f"这个信号源暂时无法采集音频。接下来{self.video_only_message}。")
                self.audio_broken = True
        else:
            self.timeline_faults = 0
        delay = 0.0 if self.audio_broken else BACKOFF[min(self.failures, len(BACKOFF) - 1)]
        if delay:
            self.log(f"{delay:g} 秒后重试")
        self.retry_at = time.monotonic() + delay
        self.stable_key = None
        self.state = WAIT_SIGNAL
        return False

    def _count_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.cfg.max_failures:
            self.log(f"连续失败 {self.failures} 次，放弃")
            self._quit(3)

    def _remove_bus_watch(self, pipeline) -> None:
        if self._bus_id is not None and pipeline is not None:
            try:
                pipeline.get_bus().remove_watch()
            except (GLib.Error, AttributeError):
                pass
        self._bus_id = None

    # ------------------------------------------------------------ 落盘

    def _sync_wanted(self) -> bool:
        """落盘线程用：现在要不要 fdatasync。"""
        if self.s_built is None or self.bytes_out <= self.s_synced:
            return False
        if self.state != RECORDING:
            return self._sync_final_due       # 这一段刚关掉：把最后一点数据也落下去
        return (self.bytes_out - self.s_synced >= SYNC_BYTES
                or time.monotonic() - self.s_synced_at >= SYNC_SECONDS)

    def _sync_loop(self) -> None:
        """后台线程。fdatasync 可能要等硬盘，所以不能放在主循环里。"""
        while not self._sync_stop.wait(SYNC_TICK):
            if self._sync_wanted():
                self._sync_once()

    def _sync_once(self) -> None:
        """fdatasync 当前这一段的文件，再记下「到这里为止的数据都在硬盘上了」。

        定时的和退出前的最后一次可能撞在一起，无所谓：fdatasync 多做一次没有害处。
        出错只提醒一次，落盘慢或者失败都不该打断录制。
        """
        built, synced = self.s_built, self.bytes_out    # 先记下来：fdatasync 期间可能换了一段
        error = None
        try:
            sync_output(built.output)
        except FileNotFoundError:
            pass                       # 文件还没建出来（刚开录的头一刻）
        except OSError as e:
            error = e
        if error is None:
            self._sync_error = False
        elif not self._sync_error:
            self._sync_error = True
            self.log(f"警告：没能把录像及时写到硬盘上（{error}）。录制不受影响，"
                     "拔硬盘之前先执行一次 sync。")
        if self.s_built is built:
            self.s_synced, self.s_synced_at = synced, time.monotonic()
            if self.state != RECORDING and self.bytes_out == synced:
                self._sync_final_due = False

    def _sync_final(self) -> None:
        """退出前把没落盘的数据落下去，免得最后一秒还留在内存里。

        硬盘卡住时最多等 SYNC_EXIT_WAIT 秒：退出不能被拖住。
        """
        if self.s_built is None or self.bytes_out <= self.s_synced:
            self._sync_final_due = False
            return
        done = threading.Event()

        def worker():
            try:
                self._sync_once()
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        done.wait(SYNC_EXIT_WAIT)

    @staticmethod
    def _clock(seconds: float) -> str:
        seconds = int(seconds)
        return f"{seconds // 60}:{seconds % 60:02d}"

    def _print_stats(self) -> None:
        now = time.monotonic()
        elapsed = now - self.s_started
        # 用已编码的字节数而不是文件大小：mp4 每秒才落盘一个分片，文件大小会滞后。
        verb = "已采集" if self.cfg.out_dir is None else "已录"
        text = (f"  {verb} {self._clock(elapsed)}  采集 {self.n_in} 帧 / 编码 {self.n_out} 帧"
                f"（{self.n_out / elapsed:.1f} fps）  {self.bytes_out / 2**20:.0f} MB")
        temp = soc_temperature()
        if temp is not None:
            text += f"  SoC {temp:.0f}°C"
        self.log(text)
