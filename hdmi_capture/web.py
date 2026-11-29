"""网页控制：起停录制和推流、看状态、管理录像文件。

网页服务只管理子进程：``hdmi-capture record`` 负责采集，可选保存录像，
``hdmi-capture stream`` 负责把采集进程的回环流发出去。

给子进程发信号只有 ``Child`` 这一个地方，而且要记住录制进程的规矩：

- 第一次 SIGINT / SIGTERM 是「收尾并退出」，**第二次就是强制退出**（丢最后不到一秒）。
  所以 ``request_stop()`` 是幂等的，第二个信号只由 ``force()`` 发。
- 录制进程上报的状态里有它自己收到过几次信号（``signals``）。别人（终端里的 kill、
  pkill）已经给过一次的话，这里就不再给。
"""
from __future__ import annotations

import array
import fcntl
import glob
import hmac
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

from . import __version__
from .hdmi import COLOR_SPACES, DEVICE, HdmiRx, NoSignal, fps_text
from .pipelines import BASE_DIR, DEFAULT_OUT_DIR, EXT, TAP_PORT, TEST_SIGNAL
from .recorder import STATUS_PREFIX, soc_temperature
from .relay import client_hint, parse_target

ENTRY = os.path.join(BASE_DIR, "hdmi-capture")
_REAL_ENTRY = os.path.realpath(ENTRY)
DEFAULT_PORT = 8080
DEFAULT_BIND = "0.0.0.0"
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webstatic")

# 管家起的子进程都带着这两个环境变量：管家的进程号和启动时刻。后面跟着启动时刻，
# 进程号被别的进程复用时也认得出来。
MANAGER_ENV = "HDMI_CAPTURE_WEB_MANAGER"
MANAGER_START_ENV = "HDMI_CAPTURE_WEB_MANAGER_START"
KIND_LABEL = {"record": "录制", "capture": "采集", "stream": "推流", "web": "网页"}
# 录制进程报的状态 → 网页上的阶段。done 是它退出前的最后一报，按收尾中显示，免得闪一下「正在启动」。
PHASES = {"waiting": "waiting", "recording": "recording", "finalizing": "finalizing", "done": "finalizing"}

STOP_GRACE = 10.0        # 发了停止信号之后这么久还没退，才允许强制
START_GRACE = 1.0        # 子进程起来这么久之内不发信号：它可能还没装好自己的信号处理器
FORCE_KILL = 3.0         # 第二次信号之后这么久还没退，SIGKILL
RELAY_KILL = 3.0         # 推流进程不理 SIGINT 时等这么久再 SIGKILL
MIN_FORCE_DELAY = 3.0    # 管家自己收到第一次退出信号后，至少隔这么久才响应第二次（防连按）
ADOPT_GRACE = 15.0       # 收尾上一个管家留下的录制时，先等这么久
SCAN_SECONDS = 2.0       # /proc 扫描结果的缓存时间
PROBE_SECONDS = 1.0      # 信号探测结果的缓存时间：几个网页同时开着也只探一次
DIR_TTL = 3.0            # 录像目录的状态（能不能用、剩多少）多久重新问一次
DIR_TIMEOUT = 3.0        # 开录之前最多等目录回应这么久：移动硬盘掉线时 statfs 可能卡很久
ANNOUNCE_SECONDS = 120.0 # 开机时服务可能比 DHCP 先起来：最多等这么久，拿到网卡地址再把网页地址报一次
ANNOUNCE_INTERVAL = 2.0
LOG_LINES = 1000
LOG_CHUNK = 300          # 一次最多回给网页多少行日志
BODY_LIMIT = 64 * 1024
PREFIX_LIMIT = 64

MEDIA_TYPES = {".mp4": "video/mp4", ".mkv": "video/x-matroska", ".ts": "video/mp2t"}
# 和 recorder.file_mib 里展开分段模板的写法一致。
_SEGMENT_GLOB = re.compile(r"%0?\d*d")
# Host 头里认得的本地域名后缀。
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".localdomain", ".internal")
# 这些前缀下面的目录应该是个挂载点。盘拔了之后如果只剩系统盘上的一个空目录，
# 往里录会悄悄把系统盘写满，所以按「不可用」处理。
REMOVABLE_ROOTS = ("/media/", "/mnt/", "/run/media/")
EXIT_TEXT = {
    0: "已停止",
    1: "出错退出，原因见日志",
    2: "磁盘剩余空间不足，录制已停",
    3: "连续失败太多次，已放弃",
    4: "上一段的管线关不掉，需要重新开始录制",
    130: "强制退出：最后不到 1 秒的内容可能没存上",
}
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
SAFETY_HEADERS = (("X-Content-Type-Options", "nosniff"),
                  ("X-Frame-Options", "DENY"),
                  ("Content-Security-Policy", "frame-ancestors 'none'"))


class ApiError(Exception):
    """接口拒绝了一个请求：code 是 HTTP 状态码，message 是给用户看的说明。"""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_dirs(dirs) -> list[str]:
    """录像目录的 whitelist：展开 ~、跟上链接。不替用户建目录。

    现在不存在的目录也留下：移动硬盘可能还没插上，不能因此让服务起不来。
    不可用的目录在网页上会标出来，也不能往里录（见 check_dir）。
    """
    out = []
    for d in dirs:
        path = os.path.realpath(os.path.expanduser(str(d)))
        if path not in out:
            out.append(path)
    return out


def is_removable_path(path: str) -> bool:
    """这个路径是不是通常用来挂移动硬盘、U 盘的地方。"""
    return path.startswith(REMOVABLE_ROOTS)


def check_dir(path: str) -> str | None:
    """这个目录现在能不能往里录。能就返回 None，否则返回原因。

    会 stat 目录，可能被卡住的移动硬盘拖慢，所以每秒一次的状态接口不走这里（见 DirProbe）。
    移动硬盘的挂载点必须真的是挂载点：盘拔了之后那里可能只剩系统盘上的一个空目录，
    照常往里录就会悄悄把系统盘写满。
    """
    try:
        if os.path.ismount(path):
            return None
        if not os.path.isdir(path):
            return "目录不存在（盘没插，或者还没挂载上）"
        if is_removable_path(path):
            return "盘没有挂载，这个路径现在只是系统盘上的一个空目录"
    except OSError as e:
        return f"读不了这个目录（{e.strerror or e}）"
    return None


def dir_free_gb(path: str) -> float | None:
    try:
        return round(shutil.disk_usage(path).free / 2**30, 2)
    except OSError:
        return None


class DirProbe:
    """看着每个允许的录像目录：现在能不能用、还剩多少空间。

    问磁盘的事都放在后台线程里做，每个目录同时最多一个线程；状态接口只取最近一次的结果，
    从不等磁盘。移动硬盘掉线时一次 statfs 可能卡上几十秒，每秒一次的轮询要是跟着等，
    线程会越积越多，页面也就「连不上」了。
    """

    def __init__(self, dirs, ttl: float = DIR_TTL):
        self._ttl = ttl
        self._lock = threading.Lock()
        self._info = {d: {"problem": None, "free": None, "at": 0.0, "busy": False,
                          "done": threading.Event()} for d in dirs}

    def get(self, path: str) -> tuple[str | None, float | None]:
        """立刻返回上次的结果；结果过期了就在后台重新问一次。"""
        with self._lock:
            info = self._info[path]
            if not info["busy"] and time.monotonic() - info["at"] >= self._ttl:
                self._start_locked(path)
            return info["problem"], info["free"]

    def check(self, path: str, timeout: float = DIR_TIMEOUT) -> str | None:
        """往这个目录里录之前用：等一次新的结果，最多等这么久。能用返回 None，否则返回原因。"""
        with self._lock:
            info = self._info[path]
            if not info["busy"]:
                self._start_locked(path)
        if not info["done"].wait(timeout):
            return "目录没有响应（盘可能掉线了）"
        return info["problem"]

    def _start_locked(self, path: str) -> None:
        info = self._info[path]
        info["busy"] = True
        info["done"].clear()
        threading.Thread(target=self._run, args=(path,), daemon=True, name="dir-probe").start()

    def _run(self, path: str) -> None:
        info = self._info[path]
        problem = check_dir(path)
        free = None if problem else dir_free_gb(path)
        if problem is None and free is None:
            problem = "问不到这个目录还剩多少空间"
        with self._lock:
            info.update(problem=problem, free=free, at=time.monotonic(), busy=False)
            info["done"].set()


# ---------------------------------------------------------------- 板子地址

def interface_ips() -> list[str]:
    """各网卡上的 IPv4 地址。不依赖 ip / ifconfig 这些命令。"""
    ips = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            buffer = array.array("B", bytes(4096))
            # SIOCGIFCONF = 0x8912。每个 ifreq 40 字节，地址在最后 4 字节。
            length = struct.unpack("iL", fcntl.ioctl(
                s.fileno(), 0x8912, struct.pack("iL", buffer.itemsize * len(buffer),
                                                buffer.buffer_info()[0])))[0]
            data = buffer.tobytes()
            for i in range(0, length, 40):
                ip = socket.inet_ntoa(data[i + 20:i + 24])
                if not ip.startswith("127.") and ip != "0.0.0.0" and ip not in ips:
                    ips.append(ip)
    except (OSError, ValueError, struct.error):
        pass
    return ips


def primary_ip() -> str | None:
    """板子对外的主 IP（不发包，只是让内核选一下出口）。和 cli.board_ip() 同一个办法。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return None


def service_urls(bind: str, port: int) -> list[str]:
    """告诉用户去哪里打开网页。"""
    if bind and bind not in ("0.0.0.0", "::", "*"):
        return [f"http://{bind}:{port}"]
    ips = interface_ips()
    primary = primary_ip()
    if primary and primary not in ips:
        ips.insert(0, primary)
    return [f"http://{ip}:{port}" for ip in (*ips, "localhost")]


def has_lan_url(urls) -> bool:
    return any("//localhost" not in url for url in urls)


def announce(manager: "Manager", bind: str, port: int) -> None:
    """把「去哪里打开网页」写进日志。

    开机自启时服务往往比 DHCP 先起来（实测开机第 7 秒启动，网卡第 9 秒才有地址），
    这时报的地址只有 localhost。那就在后台等一会儿，拿到网卡的地址再报一次。
    """
    urls = service_urls(bind, port)
    waiting = bind in ("", "0.0.0.0", "::", "*") and not has_lan_url(urls)
    manager.log("web", "网页控制：" + "  ".join(urls)
                + ("（网卡还没有地址，拿到后会再报一次）" if waiting else ""))
    if waiting:
        threading.Thread(target=_announce_when_online, args=(manager, port), daemon=True,
                         name="announce").start()


def _announce_when_online(manager: "Manager", port: int) -> None:
    deadline = time.monotonic() + ANNOUNCE_SECONDS
    while time.monotonic() < deadline:
        time.sleep(ANNOUNCE_INTERVAL)
        urls = service_urls(DEFAULT_BIND, port)
        if has_lan_url(urls):
            manager.log("web", "网卡拿到地址了，网页控制：" + "  ".join(urls))
            return


# ---------------------------------------------------------------- 进程发现

def read_cmdline(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def read_environ(pid: int) -> dict[str, str]:
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            raw = f.read()
    except OSError:
        return {}
    out = {}
    for part in raw.split(b"\0"):
        key, sep, value = part.partition(b"=")
        if sep:
            out[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return out


def start_time(pid: int) -> int | None:
    """/proc/<pid>/stat 的第 22 个字段：进程启动的时刻。进程号被别的进程复用时会变，
    所以发信号之前拿它核对一下。"""
    try:
        with open(f"/proc/{pid}/stat") as f:
            text = f.read()
    except OSError:
        return None
    # comm 可能带空格和括号，从最后一个右括号往后数：那里是第 3 个字段。
    fields = text[text.rfind(")") + 1:].split()
    try:
        return int(fields[19])
    except (IndexError, ValueError):
        return None


def process_identity(pid: int | None = None) -> tuple[int, int | None]:
    pid = os.getpid() if pid is None else pid
    return (pid, start_time(pid))


def _is_entry(path: str) -> bool:
    if not path or "\0" in path or len(path) > 4096:
        return False
    if os.path.basename(path) == "hdmi-capture":
        return True
    try:
        return os.path.realpath(path) == _REAL_ENTRY     # 改了名字的链接也认
    except (OSError, ValueError):
        return False


def _command_args(argv: list[str]) -> list[str]:
    """提取 hdmi-capture 自己的参数。

    入口脚本经 shebang 执行时 argv 是 [python, 入口脚本, 子命令, …]；
    ``python -m hdmi_capture`` 启动时是 [python, -m, hdmi_capture, 子命令, …]。
    编辑器、tail、grep 之类带着这个路径的进程，argv[0] 不是 python，不会被误认。
    """
    if not argv or not os.path.basename(argv[0]).startswith("python"):
        return []
    rest = argv[1:]
    if len(rest) >= 2 and rest[0] == "-m" and rest[1] == "hdmi_capture":
        return rest[2:]
    if rest and _is_entry(rest[0]):
        return rest[1:]
    return []


def classify(argv: list[str]) -> str | None:
    args = _command_args(argv)
    if args and args[0] == "record":
        return "capture" if "--tap-only" in args[1:] else "record"
    return "stream" if args and args[0] == "stream" else None


def _signal(pid: int, start: int | None, sig: int) -> bool:
    """核对进程号没被复用之后再发信号。进程已经不在了返回 False。"""
    if start is not None and start_time(pid) != start:
        return False
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _alive(pid: int, start: int | None) -> bool:
    if not os.path.exists(f"/proc/{pid}"):
        return False
    return start is None or start_time(pid) == start


def find_capture_processes() -> list[dict]:
    """系统里的录制、采集和推流进程：管家自己起的、终端里手动起的、
    上一个管家留下的。manager 是起它的管家的 (进程号, 启动时刻)，不是管家起的是 None。"""
    out = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        kind = classify(read_cmdline(pid))
        if kind is None:
            continue
        env = read_environ(pid)
        manager = None
        if env.get(MANAGER_ENV, "").isdigit():
            stamp = env.get(MANAGER_START_ENV, "")
            manager = (int(env[MANAGER_ENV]), int(stamp) if stamp.isdigit() else None)
        out.append({"pid": pid, "kind": kind, "start": start_time(pid), "manager": manager})
    return out


def stop_process(pid: int, start: int | None, grace: float) -> None:
    """停一个不是自己起的进程（上一个管家留下的）：一次 SIGINT，不行再强制，再不行 SIGKILL。"""
    if _signal(pid, start, signal.SIGINT):
        end = time.monotonic() + grace
        while _alive(pid, start) and time.monotonic() < end:
            time.sleep(0.2)
    if _alive(pid, start) and _signal(pid, start, signal.SIGINT):
        end = time.monotonic() + FORCE_KILL
        while _alive(pid, start) and time.monotonic() < end:
            time.sleep(0.2)
    if _alive(pid, start):
        _signal(pid, start, signal.SIGKILL)


# ---------------------------------------------------------------- 录制参数

def _number(body: dict, key: str, low: float, high: float, label: str) -> float | None:
    value = body.get(key)
    if value is None or value == "" or value is False:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ApiError(400, f"{label}要填数字") from None
    if not low <= number <= high:            # NaN 也过不了这一行
        raise ApiError(400, f"{label}要在 {low:g} 到 {high:g} 之间")
    return number


def _encoding_options(body: dict) -> dict:
    video = body.get("video", "h264")
    if video not in ("h264", "hevc"):
        raise ApiError(400, "视频编码只能是 h264 或 hevc")
    audio = body.get("audio", True)
    if isinstance(audio, str):
        audio = audio.strip().lower() in ("1", "true", "on", "yes")
    return {"video": video, "audio": bool(audio),
            "bitrate": _number(body, "bitrate", 1, 200, "码率（Mbps）")}


def validate_record(body: dict, allow_dirs: list[str]) -> dict:
    """网页提交的录制参数。每一项都验，不把网页上的字符串原样交给命令行。"""
    if not isinstance(body, dict):
        raise ApiError(400, "请求体要是一个 JSON 对象")
    out_dir = body.get("out_dir", allow_dirs[0])
    if not isinstance(out_dir, str) or out_dir not in allow_dirs:
        raise ApiError(400, "输出目录只能是网页服务允许的那几个")
    prefix = body.get("prefix", "capture")
    if (not isinstance(prefix, str) or not 1 <= len(prefix) <= PREFIX_LIMIT
            or not re.fullmatch(r"[\w\-]+", prefix)):
        raise ApiError(400, f"文件名前缀只能是文字、数字、下划线和短横线（最多 {PREFIX_LIMIT} 个）")
    container = body.get("container", "mp4")
    if container not in EXT:
        raise ApiError(400, "容器只能是 mp4、mkv、ts")
    return {
        "out_dir": out_dir,
        "prefix": prefix,
        "container": container,
        **_encoding_options(body),
        "duration": _number(body, "duration", 1, 7 * 86400, "时长（秒）"),
        "segment_min": _number(body, "segment_min", 0.1, 24 * 60, "分段（分钟）"),
    }


def _capture_argv(args: dict, tap_port: int, test_source: bool) -> list[str]:
    argv = ["--video", args["video"],
            "--tap-port", str(tap_port), "--json-status"]
    if not args["audio"]:
        argv.append("--no-audio")
    if args["bitrate"] is not None:
        argv += ["--bitrate", f"{args['bitrate']:g}"]
    if test_source:
        argv.append("--test-source")
    return argv


def record_argv(args: dict, tap_port: int, test_source: bool = False) -> list[str]:
    """录制进程的参数（不含入口脚本）。和 cli.py 里 record 的参数一一对应。"""
    argv = ["record", "--out-dir", args["out_dir"], "--prefix", args["prefix"],
            "--container", args["container"], *_capture_argv(args, tap_port, test_source)]
    if args["duration"] is not None:
        argv += ["--duration", f"{args['duration']:g}"]
    if args["segment_min"] is not None:
        argv += ["--segment-min", f"{args['segment_min']:g}"]
    return argv


def describe_args(args: dict) -> str:
    parts = [args["out_dir"], f"前缀 {args['prefix']}", args["container"], args["video"]]
    if not args["audio"]:
        parts.append("不录音频")
    if args["bitrate"] is not None:
        parts.append(f"{args['bitrate']:g} Mbps")
    if args["duration"] is not None:
        parts.append(f"录 {args['duration']:g} 秒")
    if args["segment_min"] is not None:
        parts.append(f"每 {args['segment_min']:g} 分钟换一个文件")
    return "，".join(parts)


def exit_text(code) -> str:
    if code in EXIT_TEXT:
        return EXIT_TEXT[code]
    if code is not None and code < 0:
        try:
            return f"被信号 {signal.Signals(-code).name} 结束"
        except ValueError:
            return f"被信号 {-code} 结束"
    return f"退出码 {code}，原因见日志"


def active_paths(output: str) -> set[str]:
    """当前这一段正在写的文件。分段录制时 output 是带 %03d 的模板。"""
    if "%" in output:
        return set(glob.glob(_SEGMENT_GLOB.sub("*", output)))
    return {output}


def describe_signal(info) -> dict:
    """HdmiRx.probe() 的结果变成网页能直接显示的字段（和 status 命令打印的一致）。"""
    t = info.timing
    return {
        "present": True, "supported": info.supported,
        "width": t.width, "height": t.height, "interlaced": t.interlaced,
        "fps": float(t.fps), "fps_text": fps_text(t.fps),
        "fourcc": info.fourcc, "gst_format": info.gst_format, "rgb": info.is_rgb,
        "color_space": None if info.color_space is None else COLOR_SPACES.get(info.color_space, str(info.color_space)),
        "range": info.range_name, "colorimetry": info.colorimetry,
        "audio": info.audio_present, "audio_rate": info.audio_rate,
        "hdcp": info.hdcp_encrypted, "problems": list(info.problems),
    }


def host_allowed(value: str) -> bool:
    """Host 头只认 IP、localhost、单段主机名和本地域名的后缀。

    网页是从别的网站被 DNS 重绑定进来的时，Host 是那个网站的域名，这里就挡住了。
    那种情况下 Origin 和 Host 是同一个域名，光比对他俩不够。
    """
    if "@" in value or not value.strip():
        return False                # Host 里不该有用户名，也不该是空的
    try:
        parts = urlsplit("//" + value.strip())
        host = parts.hostname
        parts.port                   # 端口不是数字时这里抛 ValueError
    except ValueError:
        return False
    if not host or not re.fullmatch(r"[A-Za-z0-9.\-:]+", host):
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return host == "localhost" or host.endswith(".localhost") or "." not in host \
        or host.endswith(LOCAL_SUFFIXES)


# ---------------------------------------------------------------- 子进程

class Child:
    """管家起的一个子进程（record 或 stream），以及给它发信号的全部逻辑。"""

    def __init__(self, kind: str, argv, prefix=None, owner=None,
                 on_line=None, on_exit=None, on_lost=None):
        self.kind = kind
        self.argv = [str(a) for a in argv]
        self.prefix = [str(p) for p in prefix] if prefix is not None else [sys.executable, ENTRY]
        self.owner = tuple(owner) if owner is not None else process_identity()   # 起它的管家
        self.on_line = on_line        # 每一行人读的输出
        self.on_exit = on_exit        # 进程退出之后（在读线程里调用，要快、不能抛）
        self.on_lost = on_lost        # 读线程意外结束而进程还活着（不能阻塞）
        self.proc = None
        self.pid = None
        self.start_stamp = None
        self.started_at = 0.0
        self.started_mono = 0.0
        self.status = None            # 子进程最近一次上报的 JSON 状态
        self.exit_code = None
        self.stop_sent = False        # 已经给过（或确认别人给过）停止信号
        self.stop_at = None
        self.forced = False
        self._lock = threading.Lock()
        self._done = threading.Event()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def can_force(self) -> bool:
        return (self.stop_sent and self.alive and self.stop_at is not None
                and time.monotonic() - self.stop_at >= STOP_GRACE)

    def start(self) -> "Child":
        env = dict(os.environ)
        env[MANAGER_ENV] = str(self.owner[0])
        if self.owner[1] is not None:
            env[MANAGER_START_ENV] = str(self.owner[1])
        env.setdefault("PYTHONIOENCODING", "utf-8")
        # start_new_session：终端里的 Ctrl+C 只打到管家，由管家决定给子进程发几个信号。
        self.proc = subprocess.Popen(
            self.prefix + self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True, env=env, text=True,
            encoding="utf-8", errors="replace")
        self.pid = self.proc.pid
        self.start_stamp = start_time(self.pid)
        self.started_at = time.time()
        self.started_mono = time.monotonic()
        threading.Thread(target=self._read, daemon=True, name=f"read-{self.kind}").start()
        return self

    def _read(self) -> None:
        try:
            lost = not self._pump()
        finally:
            # 读不下去了就不能留着这根管道：没人读的话，子进程写满 64 KB 之后
            # print 会卡住它的主循环（就是 README 里说的「主循环冻着、Ctrl+C 没反应」）。
            try:
                self.proc.stdout.close()
            except Exception:             # noqa: BLE001
                pass
            if lost and self.proc.poll() is None and self.on_lost is not None:
                try:
                    self.on_lost(self)
                except Exception:         # noqa: BLE001
                    pass
            try:
                self.exit_code = self.proc.wait()
            except Exception:             # noqa: BLE001
                pass
            self._done.set()
            if self.on_exit is not None:
                try:
                    self.on_exit(self)
                except Exception:         # noqa: BLE001
                    pass

    def _pump(self) -> bool:
        """逐行处理子进程的输出，直到它关掉 stdout。正常读完返回 True；
        中途出错返回 False——那之后没人再读管道，必须把子进程停掉。"""
        try:
            for line in self.proc.stdout:
                try:
                    self._handle(line.rstrip("\r\n"))
                except Exception:         # noqa: BLE001  一行解析出错不能让读线程死掉
                    pass
            return True
        except Exception:                 # noqa: BLE001
            return False

    def _handle(self, line: str) -> None:
        if line.startswith(STATUS_PREFIX):
            try:
                status = json.loads(line[len(STATUS_PREFIX):])
            except ValueError:
                return
            if isinstance(status, dict):
                self.status = status
            return
        if line and self.on_line is not None:
            self.on_line(self.kind, line)

    def request_stop(self) -> bool:
        """停掉它：发一次 SIGINT（等于在终端里按一次 Ctrl+C）。幂等，绝不发第二次。
        这一次调用是头一回发出（或确认别人已经发过）时返回 True。"""
        with self._lock:
            if self.stop_sent or not self.alive:
                return False
            # 刚起来的子进程可能还在 import GStreamer，信号处理器没装好：这时候发 SIGINT
            # 等于直接把它打死（日志里留一段 KeyboardInterrupt 的回溯）。等它一下再发。
            while self.alive and time.monotonic() < self.started_mono + START_GRACE:
                time.sleep(0.02)
            if not self.alive:
                return False
            # 别人已经给过一次信号的话不能再给：对录制进程来说第二次就是强制退出。
            seen = (self.status or {}).get("signals")
            if (isinstance(seen, int) and seen >= 1) or _signal(self.pid, self.start_stamp, signal.SIGINT):
                self.stop_at = time.monotonic()
            self.stop_sent = True
            return True

    def force(self, kill_after: float | None = None) -> bool:
        """第二次信号。录制进程把它当成「再按一次 Ctrl+C」，立刻强制退出；
        这么久之后还没退就 SIGKILL。"""
        with self._lock:
            if not self.stop_sent or self.forced or not self.alive:
                return False
            self.forced = True
            _signal(self.pid, self.start_stamp, signal.SIGINT)
        timer = threading.Timer(FORCE_KILL if kill_after is None else kill_after, self._kill)
        timer.daemon = True
        timer.start()
        return True

    def _kill(self) -> None:
        if self.alive:
            _signal(self.pid, self.start_stamp, signal.SIGKILL)

    def wait(self, timeout: float) -> bool:
        """等它退出。已经退了（或等到了）返回 True。"""
        return self._done.wait(timeout)

    def stop_hard(self, grace: float) -> None:
        """阻塞到进程退出：先好好停，不行就强制，再不行 SIGKILL。"""
        self.request_stop()
        if self.wait(grace):
            return
        self.force()
        if self.wait(FORCE_KILL):
            return
        self._kill()
        self.wait(FORCE_KILL)


# ---------------------------------------------------------------- 管家

class Manager:
    """全部状态和操作。HTTP 层只调用它，不直接碰子进程。"""

    def __init__(self, allow_dirs, token=None, tap_port=TAP_PORT, test_source=False,
                 prefix=None, owner=None):
        self.lock = threading.RLock()
        self._controls = threading.Lock()  # 串行处理起停请求，交接时仍可读取状态
        self._closing = False
        self._starting_record = False
        self.allow_dirs = list(allow_dirs)
        self.dirs = DirProbe(self.allow_dirs)   # 各目录能不能用、剩多少（后台问，状态接口不等）
        self.token = token or None
        self.tap_port = tap_port
        self.test_source = test_source
        self.prefix = prefix            # 测试时换成桩进程
        self.owner = tuple(owner) if owner is not None else process_identity()
        self.record: Child | None = None
        self.record_args = None         # 这次录制的参数，回显给网页
        self.capture: Child | None = None
        self.relay: Child | None = None
        self.relay_target = None
        self.relay_to = ""
        self.relay_profile = None       # None 表示推流未开启或已请求停止
        self.relay_external = False     # 正在接终端或另一网页服务的录像回环流
        self.last = None                # 上一次录制的结果
        self.adopting = False           # 正在收尾上一个管家留下的录制
        self._logs = deque(maxlen=LOG_LINES)
        self._log_seq = 0
        self._scan = ([], 0.0)
        self._probe_cache = (None, 0.0)
        self._probe_lock = threading.Lock()
        self._rx = None

    # ------------------------------------------------------------ 日志

    def log(self, kind: str, text: str) -> None:
        with self.lock:
            self._log_seq += 1
            self._logs.append((self._log_seq, kind, text))
        try:
            print(f"[{KIND_LABEL.get(kind, kind)}] {text}", flush=True)     # 进 journal
        except (OSError, ValueError):
            pass

    def logs_since(self, since: int) -> list[tuple]:
        with self.lock:
            return [entry for entry in self._logs if entry[0] > since][-LOG_CHUNK:]

    def _spawn(self, kind, argv) -> Child:
        child = Child(kind, argv, self.prefix, owner=self.owner, on_line=self.log,
                      on_exit=self._child_exit, on_lost=self._child_lost)
        try:
            child.start()
        except OSError as e:
            raise ApiError(500, f"启动不了{KIND_LABEL[kind]}进程：{e}") from None
        return child

    def _child_lost(self, child: Child) -> None:
        # 读它的输出读不下去了：没法再知道它在干什么，也不能留着管道，停掉它。
        self.log("web", f"读不了{KIND_LABEL[child.kind]}进程的输出了，正在停掉它")
        with self.lock:
            if child is self.capture and not self._starting_record and self._stop_stream_children():
                return
        self._stop_in_background(child)

    @staticmethod
    def _stop_in_background(child: Child | None) -> None:
        if child is not None and child.alive:
            threading.Thread(target=child.stop_hard, args=(RELAY_KILL,), daemon=True).start()

    def _child_exit(self, child: Child) -> None:
        code = child.exit_code
        out_dir = None
        with self.lock:
            if child is self.record:
                segment = (child.status or {}).get("segment") or {}
                self.last = {"exit_code": code, "text": exit_text(code), "forced": child.forced,
                             "ended_at": time.time(), "output": segment.get("output")}
                out_dir = (self.record_args or {}).get("out_dir")
                self.record = None
                self.record_args = None
                self._restore_capture()
            elif child is self.capture:
                self.capture = None
                if not self._starting_record and self.record is None:
                    if child.stop_sent:
                        self._restore_capture()
                    else:
                        self._stop_stream_children()
            elif child is self.relay:
                self.relay = None
                self.relay_target = None
                self._stop_stream_children()
            else:
                return
        self.log("web", f"{KIND_LABEL[child.kind]}进程已结束（{code}）"
                + (f"：{exit_text(code)}" if child.kind == "record" else ""))
        if child.kind == "record":
            self._flush_recording(out_dir)

    def _flush_recording(self, out_dir) -> None:
        """录到移动硬盘上的，录制进程退出后在后台再 sync 一次兜底。录制程序自己已经定时落盘、
        退出前也把最后一段落了盘（见 recorder.py 的 SYNC_BYTES）；但被第二个信号强制退出时它
        来不及做最后那一步，在网页上点了「强制停止」就拔盘的话，最后这一段会缺一截。"""
        if not out_dir or not is_removable_path(out_dir):
            return

        def run():
            self.log("web", "正在把录像数据 sync 到硬盘…")
            try:
                os.sync()
            except OSError as e:
                self.log("web", f"sync 没有完成（{e.strerror or e}）：拔盘之前先在板子上执行一次 sync")
                return
            self.log("web", "录像数据已经 sync 到硬盘上了")

        threading.Thread(target=run, daemon=True, name="sync").start()

    # ------------------------------------------------------------ 进程发现

    def scan(self, fresh: bool = False) -> list[dict]:
        with self.lock:
            procs, at = self._scan
        if fresh or time.monotonic() - at >= SCAN_SECONDS:
            procs = find_capture_processes()
            with self.lock:
                self._scan = (procs, time.monotonic())
        return procs

    def _strangers(self, *kinds: str) -> list[dict]:
        """系统里指定种类、但不是这个管家起的进程。"""
        return [p for p in self.scan(fresh=True) if p["kind"] in kinds and p["manager"] != self.owner]

    def _adopt(self, orphans: list[dict]) -> None:
        """让上一个管家留下的进程收尾。同时只跑一个收尾线程；不阻塞调用方。"""
        with self.lock:
            if self.adopting:
                return
            self.adopting = True

        def run():
            try:
                for info in orphans:
                    what = KIND_LABEL[info["kind"]]
                    self.log("web", f"上一个网页服务留下的{what}进程（{info['pid']}）还在，正在让它收尾…")
                    grace = ADOPT_GRACE if info["kind"] == "record" else RELAY_KILL
                    stop_process(info["pid"], info["start"], grace)
                    self.log("web", f"{what}进程已经结束")
            finally:
                with self.lock:
                    self.adopting = False

        threading.Thread(target=run, daemon=True, name="adopt").start()

    def _refuse_foreign(self, *kinds: str) -> None:
        """系统里已经有同一类的进程在跑：同一时间只能有一个，拒绝再起。
        上一个管家留下的顺手让它收尾，下一次点开始就能过。"""
        for info in self._strangers(*kinds):
            raise self._foreign_conflict(info)

    def _foreign_conflict(self, info: dict) -> ApiError:
        what = KIND_LABEL[info["kind"]]
        if info["manager"] is not None and _alive(*info["manager"]):
            return ApiError(409, f"另一个网页服务（进程 {info['manager'][0]}）正在{what}，这里不会再起一个")
        if info["manager"] is not None:
            self._adopt([info])
            return ApiError(409, f"正在让上一个网页服务留下的{what}进程收尾，等几秒再点开始")
        return ApiError(409, f"终端里已经有一个{what}进程在跑（进程 {info['pid']}），这里不会启动第二个")

    def cleanup_at_start(self) -> None:
        """启动时的清理：上一个管家被强杀时留下的进程，好好停掉。
        终端里手动起的不碰，只在网页上提示。"""
        orphans = [p for p in self.scan(fresh=True)
                   if p["manager"] is not None and p["manager"] != self.owner
                   and not _alive(*p["manager"])]
        if orphans:
            self._adopt(orphans)

    # ------------------------------------------------------------ 录制

    def start_record(self, body: dict) -> Child:
        args = validate_record(body, self.allow_dirs)
        # 开录之前先确认目录现在真的能用。录制程序见到不存在的目录会自己建一个，
        # 移动硬盘没挂载时那就建在系统盘上，4K60 很快把它写满。
        problem = self.dirs.check(args["out_dir"])
        if problem is not None:
            raise ApiError(409, f"现在不能录到 {args['out_dir']}：{problem}。"
                                f"换一个输出目录，或者把盘插好再试")
        with self._controls:
            with self.lock:
                if self._closing:
                    raise ApiError(409, "网页服务正在退出")
                if self.adopting:
                    raise ApiError(409, "正在收尾上一个网页服务留下的录制，等它结束再开始")
                if self.record is not None:
                    raise ApiError(409, "已经在录制了")
                self._refuse_foreign("record", "capture")
                profile = self.relay_profile
                if profile and any(args[key] != profile[key] for key in ("video", "audio")):
                    video = "H.265" if profile["video"] == "hevc" else "H.264"
                    audio = "包含音频" if profile["audio"] else "仅视频"
                    raise ApiError(409, f"当前推流使用 {video}（{audio}），请将录制设置调成一致后再开始")
                capture = self.capture
                self._starting_record = capture is not None
            try:
                if capture is not None:
                    # 等采集进程退出并释放 HDMI。等待时保留回环转发和网页状态查询。
                    capture.stop_hard(RELAY_KILL)
                with self.lock:
                    if self._closing:
                        raise ApiError(409, "网页服务正在退出")
                    if capture is not None and capture.alive:
                        raise ApiError(409, "采集进程还在释放 HDMI 输入，请稍后再试")
                    if self.capture is capture:
                        self.capture = None
                    child = self._spawn("record", record_argv(args, self.tap_port, self.test_source))
                    self.record = child
                    self.record_args = args
                    self.relay_external = False
            finally:
                with self.lock:
                    self._starting_record = False
                    self._restore_capture()
        self.log("web", f"开始录制：{describe_args(args)}")
        return child

    def stop_record(self, force: bool = False) -> None:
        with self._controls:
            with self.lock:
                child = self.record
            if child is None or not child.alive:
                return
            if force:
                if not child.can_force:
                    raise ApiError(409, f"先点「停止」；收尾超过 {STOP_GRACE:g} 秒还没结束才能强制")
                if child.force():
                    self.log("web", "强制停止录制（最后不到 1 秒的内容可能没存上）")
            elif child.request_stop():
                self.log("web", "请求停止录制")

    def _active_paths(self) -> set[str]:
        """正在写的录像文件，删除时要保护。"""
        with self.lock:
            child = self.record
            output = ((child.status or {}).get("segment") or {}).get("output") if child is not None else None
            if child is None or not child.alive:
                return set()
        return active_paths(output) if output else set()

    # ------------------------------------------------------------ 推流

    def _start_capture(self, profile: dict) -> None:
        argv = ["record", "--tap-only", *_capture_argv(profile, self.tap_port, self.test_source)]
        self.capture = self._spawn("capture", argv)

    def _restore_capture(self) -> None:
        """录制退出或启动失败后，给仍在运行的转发进程接回 HDMI。调用方持有 self.lock。"""
        if (self._closing or self._starting_record or self.record is not None or self.capture is not None
                or self.relay_external or self.relay_profile is None or self.relay is None or not self.relay.alive):
            return
        try:
            self._start_capture(self.relay_profile)
        except ApiError as e:
            self.log("web", f"恢复推流失败：{e.message}")
            self._stop_stream_children()

    def _stop_stream_children(self) -> bool:
        """取消推流，异步回收它的子进程。调用方持有 self.lock。"""
        if self.relay_profile is None:
            return False
        self.relay_profile = None
        self.relay_external = False
        self._stop_in_background(self.relay)
        self._stop_in_background(self.capture)
        return True

    def _external_record_profile(self) -> dict | None:
        """终端录制也能转发。只有它确实向这个回环口提供数据时，才接用它的采集。"""
        records = self._strangers("record")
        if not records:
            return None
        info = records[0]
        if len(records) > 1 or (info["manager"] is not None and not _alive(*info["manager"])):
            raise self._foreign_conflict(info)
        argv = _command_args(read_cmdline(info["pid"]))
        if not argv or argv[0] != "record":
            raise self._foreign_conflict(info)
        from .cli import build_parser  # cli 本身也导入 web，运行到这里时两个模块都已加载

        try:
            args = build_parser().parse_args(argv)
        except SystemExit:
            raise self._foreign_conflict(info) from None
        if args.no_tap or args.tap_port != self.tap_port:
            raise ApiError(409, f"另一录制进程正在使用 HDMI，推流需要它在回环端口 {self.tap_port} 提供视频")
        return {"video": args.video, "audio": not args.no_audio, "bitrate": args.bitrate}

    def start_stream(self, body: dict, host: str = "") -> dict:
        to = body.get("to")
        if not isinstance(to, str) or not to.strip():
            raise ApiError(400, "要填推流地址，例如 srt://:7001")
        to = to.strip()
        try:
            target = parse_target(to)
        except ValueError as e:
            raise ApiError(400, f"推流地址有误：{e}") from None
        bind = body.get("bind")
        if bind not in (None, ""):
            try:
                bind = str(ipaddress.IPv4Address(bind))
            except ValueError:
                raise ApiError(400, "发出用的网卡地址要是一个 IPv4 地址") from None
        argv = ["stream", "--to", to, "--tap-port", str(self.tap_port)]
        if bind:
            argv += ["--bind", bind]
        with self._controls, self.lock:
            if self._closing:
                raise ApiError(409, "网页服务正在退出")
            if self.relay_profile is not None:
                raise ApiError(409, "已经在推流了")
            if self.relay is not None or self.capture is not None:
                raise ApiError(409, "正在停止上一次推流，请稍后再试")
            self._refuse_foreign("stream", "capture")
            profile = self.record_args
            external = False
            if self.record is None:
                profile = self._external_record_profile()
                external = profile is not None
            if profile is None:
                profile = _encoding_options(body)
            if target.kind == "rtmp" and profile["video"] != "h264":
                raise ApiError(409, "RTMP 推流需要 H.264，请将视频编码设为 H.264")
            child = self._spawn("stream", argv)
            self.relay = child
            self.relay_target = target
            self.relay_to = to
            self.relay_profile = {key: profile[key] for key in ("video", "audio", "bitrate")}
            self.relay_external = external
            if self.record is None and not external:
                try:
                    self._start_capture(profile)
                except ApiError:
                    self._stop_stream_children()
                    raise
        self.log("web", f"开始推流 → {to}")
        return {"pid": child.pid, "hint": client_hint(target, self._board_ip(host))}

    def stop_stream(self) -> None:
        with self._controls, self.lock:
            stopped = self._stop_stream_children()
        if stopped:
            self.log("web", "停止推流")

    def _stream_phase(self) -> str:
        if self.relay_profile is None:
            return "stopping"
        if self._starting_record:
            return "switching"
        source = self.record or self.capture
        if source is None:
            return "streaming" if self.relay_external else "starting"
        status = source.status or {}
        phase = status.get("state")
        if source.stop_sent or phase in ("finalizing", "done"):
            return "switching"
        if phase == "waiting":
            return "waiting"
        if phase == "recording" and ((status.get("segment") or {}).get("frames_out") or 0) > 0:
            return "streaming"
        return "starting"

    @staticmethod
    def _board_ip(host: str) -> str:
        """拉流地址里写哪个 IP：浏览器访问板子时用的那个；不是 IP 就用板子的主 IP。"""
        try:
            name = urlsplit("//" + host).hostname or ""
        except ValueError:
            name = ""
        try:
            return str(ipaddress.ip_address(name))
        except ValueError:
            return primary_ip() or "<板子IP>"

    # ------------------------------------------------------------ 状态

    def _probe(self) -> dict:
        with self._probe_lock:
            cached, at = self._probe_cache
            if cached is not None and time.monotonic() - at < PROBE_SECONDS:
                return cached
            if self.test_source:
                out = dict(describe_signal(TEST_SIGNAL), test=True)
            else:
                try:
                    out = describe_signal(self._rx_probe())
                except NoSignal as e:
                    out = {"present": False, "reason": str(e), "errno": e.errno}
                except OSError as e:
                    out = {"present": False, "reason": f"读不到 HDMI 输入的状态：{e}"}
            self._probe_cache = (out, time.monotonic())
            return out

    def _rx_probe(self):
        if self._rx is None:
            self._rx = HdmiRx(DEVICE)
        return self._rx.probe()

    def _dir_state(self) -> tuple[dict, dict]:
        """各目录的剩余空间，和现在不可用的目录的原因。不等磁盘：结果由后台线程更新。"""
        free, problems = {}, {}
        for d in self.allow_dirs:
            problem, value = self.dirs.get(d)
            free[d] = value
            if problem:
                problems[d] = problem
        return free, problems

    def authorized(self, headers, query: dict) -> bool:
        """没设口令就都放行；设了就认 Authorization: Bearer 或地址里的 ?token=
        （下载链接是 <a> 标签，带不了自定义头）。"""
        if not self.token:
            return True
        auth = headers.get("Authorization", "")
        given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if not given:
            given = (query.get("token") or [""])[0]
        try:
            return hmac.compare_digest(given.encode("utf-8"), self.token.encode("utf-8"))
        except UnicodeEncodeError:
            return False

    def config(self) -> dict:
        free, problems = self._dir_state()
        return {
            "dirs": [{"path": d, "free_gb": free[d], "problem": problems.get(d)} for d in self.allow_dirs],
            "containers": list(EXT),
            "videos": ["h264", "hevc"],
            "defaults": {"out_dir": self.allow_dirs[0], "prefix": "capture", "container": "mp4",
                         "video": "h264", "audio": True, "bitrate": None, "duration": None,
                         "segment_min": None},
            "force_after": STOP_GRACE,
        }

    def status(self, host: str = "", since: int = 0) -> dict:
        with self.lock:
            child = self.record
            rec = {"phase": "adopting" if self.adopting else "idle", "pid": None, "since": None,
                   "stop_requested": False, "can_force": False, "args": self.record_args,
                   "waiting": None, "candidate": None, "segment": None,
                   "audio_broken": False, "signals": 0}
            temp = None
            if child is not None:
                st = child.status or {}
                for key in ("waiting", "candidate", "segment", "audio_broken", "signals"):
                    rec[key] = st.get(key)
                rec.update(pid=child.pid, since=child.started_at, stop_requested=child.stop_sent,
                           can_force=child.can_force)
                rec["phase"] = PHASES.get(st.get("state"), "starting")
                temp = st.get("temp_c")
            recording = child is not None and child.alive
            relay, target, relay_to = self.relay, self.relay_target, self.relay_to
            stream_phase = self._stream_phase() if relay is not None else None
            last = self.last
            logs = self.logs_since(since)
        # 慢一点的事情都在锁外面做。
        free, problems = self._dir_state()
        out = {
            "record": rec,
            "last": last,
            "stream": {"running": False},
            "signal": None if recording else self._probe(),
            "temp_c": temp if temp is not None else soc_temperature(),
            "free_gb": free,
            "dir_problems": problems,      # 现在不可用的输出目录 → 原因（比如移动硬盘没挂载）
            "alerts": self._alerts(),
            "version": __version__,
            "logs": logs,
        }
        if relay is not None and relay.alive and target is not None:
            out["stream"] = {"running": True, "pid": relay.pid, "since": relay.started_at,
                             "to": relay_to, "kind": target.kind, "phase": stream_phase,
                             "hint": client_hint(target, self._board_ip(host))}
        return out

    def _alerts(self) -> list[str]:
        """横幅：系统里不是这个管家起的录制 / 推流进程。上一个管家留下的顺手让它收尾，
        这里的说法才和实际发生的事一致。"""
        alerts, orphans = [], []
        for info in self.scan():
            if info["manager"] == self.owner:
                continue
            what = KIND_LABEL[info["kind"]]
            if info["manager"] is None:
                alerts.append(f"终端里有一个{what}进程在跑（进程 {info['pid']}），不是网页起的。"
                              f"同一时间只能有一个，这里不会启动第二个。")
            elif _alive(*info["manager"]):
                alerts.append(f"另一个网页服务（进程 {info['manager'][0]}）正在{what}，这里不会再起一个。")
            else:
                orphans.append(info)
                alerts.append(f"上一个网页服务留下的{what}进程（{info['pid']}）正在收尾，结束前不能开始。")
        if orphans:
            self._adopt(orphans)
        return alerts

    # ------------------------------------------------------------ 录像文件

    def _dir(self, dir_) -> str:
        if dir_ not in self.allow_dirs:
            raise ApiError(400, "目录不在允许的范围里")
        problem = check_dir(dir_)        # 这里可以等：不是每秒都调的接口
        if problem is not None:
            raise ApiError(409, f"这个目录现在不可用：{problem}")
        return dir_

    @staticmethod
    def _name(name) -> str:
        if (not isinstance(name, str) or not name or len(name) > 255 or name in (".", "..")
                or "/" in name or "\\" in name or "\0" in name
                or os.path.splitext(name)[1].lower() not in MEDIA_TYPES):
            raise ApiError(400, "文件名不对")
        return name

    def list_files(self, dir_) -> dict:
        d = self._dir(dir_)
        active = self._active_paths()
        files = []
        try:
            with os.scandir(d) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file(follow_symlinks=False):      # 普通文件，不含链接
                            continue
                        if os.path.splitext(entry.name)[1].lower() not in MEDIA_TYPES:
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    files.append({"name": entry.name, "size": st.st_size, "mtime": st.st_mtime,
                                  "recording": os.path.join(d, entry.name) in active})
        except FileNotFoundError:
            raise ApiError(404, "目录不存在了") from None
        except OSError as e:
            raise ApiError(500, f"读不了目录：{e}") from None
        files.sort(key=lambda f: (f["mtime"], f["name"]), reverse=True)
        return {"dir": d, "files": files}

    def open_file(self, dir_, name):
        d = self._dir(dir_)
        name = self._name(name)
        try:
            fd = os.open(os.path.join(d, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise ApiError(404, "打不开这个文件") from None       # 不存在，或者是个链接
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise ApiError(400, "只能下载普通文件")
        return fd, st, name

    def delete_file(self, dir_, name) -> dict:
        d = self._dir(dir_)
        name = self._name(name)
        path = os.path.join(d, name)
        if path in self._active_paths():
            raise ApiError(409, "这个文件正在录制，不能删")
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            raise ApiError(404, "文件不存在") from None
        if not stat.S_ISREG(st.st_mode):
            raise ApiError(400, "只能删普通文件")
        try:
            os.unlink(path)
        except FileNotFoundError:
            raise ApiError(404, "文件不存在") from None
        except OSError as e:
            raise ApiError(500, f"删不掉：{e}") from None
        self.log("web", f"删除录像 {path}")
        return {"ok": True}

    # ------------------------------------------------------------ 退出

    def shutdown(self, force: threading.Event) -> None:
        """退出阶梯：给子进程各发一次 SIGINT，等它们收尾；等不到、或者又收到了一次
        退出信号，才升级到强制。全部结束之后才返回——网页服务必须最后走。"""
        started = time.monotonic()
        with self.lock:
            self._closing = True
            self.relay_profile = None
            children = [c for c in (self.relay, self.capture, self.record) if c is not None and c.alive]
        for child in children:
            child.request_stop()
        for child in children:
            end = time.monotonic() + (STOP_GRACE if child.kind == "record" else RELAY_KILL)
            while not child.wait(0.2):
                now = time.monotonic()
                if now >= end or (force.is_set() and now - started >= MIN_FORCE_DELAY):
                    child.force()
                    break
        for child in children:
            child.wait(FORCE_KILL + 1)
        for child in children:                 # SIGKILL 之后还活着是不可能的；真有就再补一刀
            if child.alive:
                child._kill()

    def kill_all_now(self) -> None:
        """兜底：退出阶梯自己出了岔子时调用，别把子进程留给别人。"""
        with self.lock:
            self._closing = True
            self.relay_profile = None
            children = (self.relay, self.capture, self.record)
        for child in children:
            if child is not None and child.alive:
                child._kill()


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "hdmi-capture/" + __version__
    timeout = 30               # 连接上半天不发请求的客户端，别一直占着线程

    def log_message(self, fmt, *args):        # 每秒一次的轮询不进日志
        pass

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def _route(self, method: str) -> None:
        manager = self.server.manager
        self._head_sent = False
        self._body_read = False
        try:
            url = urlsplit(self.path)
            path, query = url.path, parse_qs(url.query)
            if not host_allowed(self.headers.get("Host", "")):
                raise ApiError(403, "不接受这个 Host：请用板子的 IP、localhost 或局域网里的主机名打开")
            if path.startswith("/api/") and not manager.authorized(self.headers, query):
                raise ApiError(401, "口令不对")
            if method == "GET":
                self._get(path, query)
            else:
                self._check_origin()
                self._post(path, self._body())
        except ApiError as e:
            self._drain()
            if not self._head_sent:
                self._json(e.code, {"error": e.message})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True          # 客户端走了
        except Exception as e:                    # noqa: BLE001
            try:
                manager.log("web", f"处理 {method} {self.path} 出错：{e!r}")
                if not self._head_sent:
                    self._json(500, {"error": "服务器内部错误，详情见日志"})
            except OSError:
                self.close_connection = True      # 客户端已经走了

    def _get(self, path: str, query: dict) -> None:
        manager = self.server.manager

        def arg(key):
            return (query.get(key) or [""])[0]

        if path in STATIC:
            return self._static(path)
        if path == "/api/status":
            try:
                since = int(arg("since"))
            except ValueError:
                since = 0
            return self._json(200, manager.status(self.headers.get("Host", ""), since))
        if path == "/api/config":
            return self._json(200, manager.config())
        if path == "/api/files":
            return self._json(200, manager.list_files(arg("dir")))
        if path == "/api/files/download":
            return self._download(*manager.open_file(arg("dir"), arg("name")))
        raise ApiError(404, "没有这个地址")

    def _post(self, path: str, body: dict) -> None:
        manager = self.server.manager
        if path == "/api/record/start":
            return self._json(200, {"pid": manager.start_record(body).pid})
        if path == "/api/record/stop":
            manager.stop_record()
            return self._json(202, {"ok": True})
        if path == "/api/record/force":
            manager.stop_record(force=True)
            return self._json(202, {"ok": True})
        if path == "/api/stream/start":
            return self._json(200, manager.start_stream(body, self.headers.get("Host", "")))
        if path == "/api/stream/stop":
            manager.stop_stream()
            return self._json(202, {"ok": True})
        if path == "/api/files/delete":
            return self._json(200, manager.delete_file(body.get("dir"), body.get("name")))
        raise ApiError(404, "没有这个地址")

    # ------------------------------------------------------------ 请求检查

    def _check_origin(self) -> None:
        """挡住别的网站发起的写操作：带 Origin 的请求，Origin 必须和 Host 同源。
        （服务器不回 CORS 头，跨站的 JSON 请求在预检那一步就已经过不去了。）
        Origin 带协议（http://host:port），Host 不带，所以比的是 Origin 的主机和端口。"""
        origin = self.headers.get("Origin")
        if origin is None:
            return                   # 同源的导航请求、curl 这类客户端不带 Origin
        try:
            url = urlsplit(origin.strip())
            same = url.scheme in ("http", "https") and url.netloc.lower() == self.headers.get("Host", "").strip().lower()
        except ValueError:
            same = False
        if not same:
            raise ApiError(403, "不接受来自其它网站的请求")

    def _body(self) -> dict:
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise ApiError(415, "请求的 Content-Type 必须是 application/json")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ApiError(400, "请求没有说明长度") from None
        if length <= 0 or length > BODY_LIMIT:
            raise ApiError(400, "请求体的大小不对")
        self._body_read = True
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            raise ApiError(400, "请求体不是合法的 JSON") from None
        if not isinstance(body, dict):
            raise ApiError(400, "请求体要是一个 JSON 对象")
        return body

    def _drain(self) -> None:
        """拒绝一个带请求体的请求之前，先把请求体读掉：不然客户端可能还没收到应答，连接就断了。"""
        if self.command != "POST" or self._body_read:
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
            if 0 < length <= BODY_LIMIT:
                self.rfile.read(length)
        except (OSError, ValueError):
            self.close_connection = True

    # ------------------------------------------------------------ 响应

    def _head(self, code: int, ctype: str, length: int, cache: str, extra=()) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache)
        for name, value in (*SAFETY_HEADERS, *extra):
            self.send_header(name, value)
        self.end_headers()

    def _json(self, code: int, payload) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._head(code, "application/json; charset=utf-8", len(data), "no-store")
        self.wfile.write(data)

    def _static(self, path: str) -> None:
        name, ctype = STATIC[path]
        try:
            with open(os.path.join(WEB_DIR, name), "rb") as f:
                data = f.read()
        except OSError:
            raise ApiError(500, "网页文件读不到") from None
        self._head(200, ctype, len(data), "no-cache")
        self.wfile.write(data)

    def _download(self, fd: int, st, name: str) -> None:
        try:
            self._head(200, MEDIA_TYPES[os.path.splitext(name)[1].lower()], st.st_size, "no-store",
                       extra=(("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name)),))
            self._head_sent = True
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except OSError:
            self.close_connection = True          # 客户端走了
        finally:
            os.close(fd)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, manager: Manager):
        self.manager = manager
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return                 # 客户端走了，不算错
        super().handle_error(request, client_address)


# ---------------------------------------------------------------- 入口

def _ladder(server: Server, manager: Manager, shutdown: threading.Event, force: threading.Event) -> None:
    shutdown.wait()
    manager.log("web", "正在退出：先停掉推流和录制…")
    try:
        server.shutdown()         # 不再接收新请求。必须在 serve_forever 之外的线程里调。
        manager.shutdown(force)
    except Exception:              # noqa: BLE001  阶梯自己出错了也不能把子进程留下
        manager.kill_all_now()
        raise
    manager.log("web", "已退出")


def install_signals(shutdown: threading.Event, force: threading.Event) -> None:
    """处理器只计数和置事件，不做任何等待：Python 的信号处理器不可重入，
    在里面等的话「再按一次强制」就收不到了。"""
    seen = [0]

    def on_signal(_signum, _frame):
        seen[0] += 1
        shutdown.set()
        if seen[0] >= 2:            # 再按一次：可以升级到强制（阶梯线程自己掌握最短间隔）
            force.set()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):     # SIGHUP：SSH 断线
        signal.signal(sig, on_signal)


def run_web(bind: str = DEFAULT_BIND, port: int = DEFAULT_PORT, allow_dirs=None, token=None,
            tap_port: int = TAP_PORT, test_source: bool = False) -> int:
    dirs = normalize_dirs(allow_dirs or [DEFAULT_OUT_DIR])
    manager = Manager(dirs, token=token, tap_port=tap_port, test_source=test_source)
    try:
        # 先绑端口，再去清理遗留进程：第二个实例在这里就退出了，碰不到第一个实例的录制。
        server = Server((bind, port), manager)
    except OSError as e:
        print(f"错误：没法在 {bind}:{port} 上监听（{e.strerror}）。是不是已经有一个网页服务在跑？"
              "换端口用 --port。", file=sys.stderr)
        return 1
    announce(manager, bind, server.server_address[1])
    for d in dirs:
        problem = manager.dirs.check(d)
        manager.log("web", f"录像目录：{d}" + (f"（现在不可用：{problem}）" if problem else ""))
    manager.log("web", "Ctrl+C 退出：正在录制的话先收尾保存；连按两次强制退出")
    shutdown, force = threading.Event(), threading.Event()
    install_signals(shutdown, force)
    ladder = threading.Thread(target=_ladder, args=(server, manager, shutdown, force),
                              daemon=True, name="shutdown")
    ladder.start()
    manager.cleanup_at_start()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        shutdown.set()             # serve_forever 因为别的原因先结束了，也让阶梯线程动起来
        # 录制收尾在阶梯线程里。它结束之前这个进程不能退：
        # systemd 下（KillMode=mixed）主进程一退，剩下的进程立刻被 SIGKILL。
        ladder.join()
        server.server_close()
    return 0
