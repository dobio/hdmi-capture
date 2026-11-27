"""把录制程序放在本机回环口上的 MPEG-TS 节目流转发出去。

录制和推流是两个进程：推流随时可以接入或断开，网络或 RTMP 服务器出问题也
不会影响正在进行的录制。
"""
from __future__ import annotations

import signal
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from .recorder import log  # noqa: E402

# 回环口上要装得下一整个关键帧。录制程序把一帧编完就一口气发过来：4K60 的关键帧 0.6~2 MB
# （10 分钟实录里中位 940 KB、最大 1.96 MB）。这里一次只读一个 1300 字节的小包，读不了
# 那么快，全靠内核的接收缓冲兜着。缓冲不够时每个关键帧的后半截都被内核悄悄丢掉，播放器
# 上就是画面上部正常、下面一大片竖条花屏（2026-11-26 在 4K60 上实测）。内核默认只许 208 KB
# （net.core.rmem_max），要调大，做法见 README「推流到电脑」。
UDP_BUFFER = 16 * 1024 * 1024
# 读进来之后、交给发送端之前的那一截队列。读比发快得多：关键帧一来的那一下，这里会暂时
# 堆到 1~2 MB。原先按个数限 400 个包（半 MB），4K 的关键帧在这里又被截一次。
RELAY_QUEUE = 16 * 1024 * 1024
RMEM_MAX = "/proc/sys/net/core/rmem_max"
RTMP_RETRY_SECONDS = 5.0
SRT_PARAMS = ("latency", "passphrase", "pbkeylen", "streamid")
RESTART_GAP_NS = 100 * Gst.MSECOND


def udp_buffer(warn=log) -> int:
    """接收缓冲实际能要多大。内核的上限比想要的小时按上限来，并说一声后果。"""
    try:
        with open(RMEM_MAX) as f:
            limit = int(f.read())
    except (OSError, ValueError):
        return UDP_BUFFER
    if limit < UDP_BUFFER:
        warn(f"警告：内核的 net.core.rmem_max 只许 {limit // 1024} KB 的 UDP 接收缓冲，装不下 4K 的关键帧"
             "（0.6~2 MB 一口气发过来），推流会花屏。改法见 README「推流到电脑」。")
        return limit
    return UDP_BUFFER


def _head(buffer_size: int) -> str:
    # reuse=false：回环端口同时只能有一个转发进程。两个进程共用一个 UDP 端口时，
    # 数据包的去向不确定（表现为推流莫名停住），不如让第二个直接报错。
    return (f"udpsrc name=src address=127.0.0.1 caps=video/mpegts reuse=false "
            f"buffer-size={buffer_size} ! queue name=tapq leaky=downstream max-size-buffers=0 "
            f"max-size-bytes={RELAY_QUEUE} max-size-time=0 ! ")


@dataclass(frozen=True)
class StreamTarget:
    kind: str            # srt-listener | srt-caller | udp | rtmp
    host: str
    port: int
    params: dict = field(default_factory=dict)
    url: str = ""        # rtmp 用


def parse_target(uri: str) -> StreamTarget:
    """解析推流地址。srt:// 省略主机表示本机监听，等电脑来连。"""
    uri = uri.strip()
    if uri.isdigit():
        uri = "srt://:" + uri
    u = urlsplit(uri if "://" in uri else "srt://" + uri)
    scheme = u.scheme.lower()
    if scheme == "srt":
        host = u.hostname or ""
        params = {k: v for k, v in parse_qsl(u.query, keep_blank_values=True)
                  if k in SRT_PARAMS or k == "mode"}
        if not params.get("latency"):
            params["latency"] = "120"
        listening = host in ("", "0.0.0.0", "::")
        mode = params.get("mode", "listener" if listening else "caller")
        # 输出地址里 mode 在前、latency 其次，其余保持用户写的顺序。
        params = {"mode": mode, "latency": params["latency"],
                  **{k: v for k, v in params.items() if k not in ("mode", "latency")}}
        if mode == "listener":
            kind, host = "srt-listener", host or "0.0.0.0"
        else:
            kind = "srt-caller"
            if not host:
                raise ValueError("srt:// 的 caller 模式要写明对端地址，例如 srt://192.168.31.50:9000?mode=caller")
        return StreamTarget(kind, host, u.port or 7001, params)
    if scheme == "udp":
        if not u.hostname:
            raise ValueError("udp 地址要写明目标电脑的 IP，例如 udp://192.168.31.50:1234")
        return StreamTarget("udp", u.hostname, u.port or 1234)
    if scheme == "rtmp":
        return StreamTarget("rtmp", u.hostname or "", u.port or 1935, url=uri)
    raise ValueError(f"不认识的推流地址：{uri}（支持 srt:// udp:// rtmp://）")


def client_hint(target: StreamTarget, board_ip: str) -> str:
    """给用户看的电脑端拉流地址。"""
    if target.kind == "srt-listener":
        return (f"srt://{board_ip}:{target.port}?mode=caller"
                f"&latency={target.params.get('latency', 120)}")
    if target.kind == "udp":
        return f"udp://@:{target.port}"
    return target.url


def _launch(desc: str) -> Gst.Pipeline:
    try:
        pipeline = Gst.parse_launch(desc)
    except GLib.Error as e:
        raise RuntimeError(f"转发管线无法创建：{e}\n{desc}") from None
    if pipeline is None:
        raise RuntimeError(f"转发管线无法创建：\n{desc}")
    return pipeline


def _request_pad(element: Gst.Element, name: str) -> Gst.Pad:
    if hasattr(element, "request_pad_simple"):
        return element.request_pad_simple(name)
    return element.get_request_pad(name)      # GStreamer < 1.20


class _Rebaser:
    """把一路 Elementary 流的时间戳重排成从 0 开始。

    录制程序每次重开，TS 里的时间戳都从 0 重新开始，而 flvmux 需要连续的时间线。
    往回跳超过 RESTART_GAP_NS 才算重开：几毫秒的回跳是正常的（B 帧重排），不动它。
    每路流（音频、视频）各用一个实例。SRT / UDP 的 sink 不看时间戳，用不到。
    """

    def __init__(self) -> None:
        self.offset = None
        self.last_in = None
        self.last_out = None

    def __call__(self, pad, probe_info):
        buf = probe_info.get_buffer()
        if buf is None or buf.pts == Gst.CLOCK_TIME_NONE:
            return Gst.PadProbeReturn.OK
        pts = buf.pts
        restarted = False
        if self.offset is None:                      # 第一帧落在 0
            self.offset = -pts
        elif self.last_in - pts > RESTART_GAP_NS:    # 时间线重新开始了，或者 33 位时间戳回绕
            self.offset = self.last_out - pts
            restarted = True
        out = pts + self.offset
        if restarted and out <= self.last_out:
            out = self.last_out + 1                  # 严格递增
        elif out < 0:
            # 这一帧本该排在第一帧之前（B 帧重排）。时间戳不能为负，把后面的时间线整体挪到它后面。
            self.offset -= out
            out = 0
        buf.pts = out
        if buf.dts != Gst.CLOCK_TIME_NONE:
            buf.dts += self.offset
        self.last_in = pts
        self.last_out = out if self.last_out is None else max(self.last_out, out)
        return Gst.PadProbeReturn.OK


def _build_rtmp(tap_port: int, target: StreamTarget, buffer_size: int,
                sink: Gst.Element | None = None) -> Gst.Pipeline:
    """回环 TS → 解复用 → flvmux → rtmpsink。

    sink 可以换成别的 sink：本机没有 RTMP 服务器，测试靠这个让数据真的流一遍。
    """
    pipeline = Gst.Pipeline.new("relay")
    make = Gst.ElementFactory.make
    # 名字要和 parse_launch 搭出来的分支一致：Relay 靠 "out" 挂统计探针。
    src, queue = make("udpsrc", "src"), make("queue", "tapq")
    parse, demux = make("tsparse", "parse"), make("tsdemux", "demux")
    flv = make("flvmux", "mux")
    if sink is None:
        sink = make("rtmpsink", "out")
        sink.set_property("location", target.url)
    for element in (src, queue, parse, demux, flv, sink):
        pipeline.add(element)
    src.set_property("address", "127.0.0.1")
    src.set_property("port", tap_port)
    src.set_property("caps", Gst.Caps.from_string("video/mpegts"))
    src.set_property("buffer-size", buffer_size)
    src.set_property("reuse", False)
    queue.set_property("leaky", "downstream")
    queue.set_property("max-size-buffers", 0)
    queue.set_property("max-size-bytes", RELAY_QUEUE)
    queue.set_property("max-size-time", 0)
    parse.set_property("set-timestamps", True)
    flv.set_property("streamable", True)
    for upstream, downstream in ((src, queue), (queue, parse), (parse, demux), (flv, sink)):
        if not upstream.link(downstream):
            raise RuntimeError(f"RTMP 转发管线连接失败：{upstream.get_name()} → {downstream.get_name()}")

    def on_pad_added(_demux, pad):
        # 回调里抛出的异常会被 GObject 吞掉，只在终端留一行栈，所以这里自己兜住并记日志。
        try:
            link_stream(pad)
        except Exception as e:      # noqa: BLE001  就是要把编程错误也变成可见的日志
            log(f"转发管线接续 {pad.get_name()} 失败：{e!r}")

    def link_stream(pad):
        # tsdemux 的 src pad 名字形如 video_0_0041 / audio_0_0042，所以按前缀判断。
        name = pad.get_name()
        if name.startswith("video"):
            factory, base = "h264parse", "video"
        elif name.startswith("audio"):
            factory, base = "aacparse", "audio"
        else:
            return
        # flvmux 的请求 pad 在不同 GStreamer 版本里叫 "audio" 或 "audio_%d"。
        names = [n for n in (base, base + "_%d") if flv.get_pad_template(n) is not None]
        if not names:
            raise RuntimeError(f"flvmux 没有叫 {base}* 的请求 pad")
        parser, bufq = make(factory), make("queue")
        pipeline.add(parser)
        pipeline.add(bufq)
        bufq.set_property("max-size-buffers", 400)
        bufq.set_property("max-size-bytes", 0)
        bufq.set_property("max-size-time", 0)
        # 一律用 pad 级链接：Gst.Pad.link() 返回 GstPadLinkReturn，
        # Gst.Element.link() 返回布尔值，两者不能混着比较。
        links = (
            (f"demux → {factory}", pad, parser.get_static_pad("sink")),
            (f"{factory} → queue", parser.get_static_pad("src"), bufq.get_static_pad("sink")),
            ("queue → flvmux", bufq.get_static_pad("src"), _request_pad(flv, names[0])),
        )
        for what, src_pad, sink_pad in links:
            if src_pad is None or sink_pad is None:
                raise RuntimeError(f"{what}：找不到 pad")
            result = src_pad.link(sink_pad)
            if result != Gst.PadLinkReturn.OK:
                raise RuntimeError(f"{what}：{result.value_nick}")
        # 管线已经在跑，后加进来的元素要跟上它的状态，否则不会有数据流过。
        parser.sync_state_with_parent()
        bufq.sync_state_with_parent()
        # 音频和视频的时间戳各重排各的。
        pad.add_probe(Gst.PadProbeType.BUFFER, _Rebaser())

    demux.connect("pad-added", on_pad_added)
    return pipeline


def build_relay_pipeline(tap_port: int, target: StreamTarget, bind: str | None = None,
                         sink: Gst.Element | None = None) -> Gst.Pipeline:
    buffer_size = udp_buffer()
    if target.kind == "rtmp":
        return _build_rtmp(tap_port, target, buffer_size, sink)
    head = _head(buffer_size)
    if target.kind == "udp":
        pipeline = _launch(head + "udpsink name=out sync=false async=false")
        out = pipeline.get_by_name("out")
        out.set_property("host", target.host)
        out.set_property("port", target.port)
        if bind:
            out.set_property("bind-address", bind)
    else:
        uri = f"srt://{target.host}:{target.port}?{urlencode(target.params)}"
        if target.kind == "srt-listener":
            pipeline = _launch(head + "srtserversink name=out sync=false async=false")
        else:
            pipeline = _launch(head + "srtsink name=out sync=false async=false")
        out = pipeline.get_by_name("out")
        # 先设 uri：它会重置 localaddress 之类的连接参数。
        out.set_property("uri", uri)
        if target.kind == "srt-listener":
            # 没有客户端连上来时直接丢数据，而不是堵住；客户端断开后自动继续监听。
            out.set_property("wait-for-connection", False)
            if bind:
                out.set_property("localaddress", bind)
    pipeline.get_by_name("src").set_property("port", tap_port)
    return pipeline


class Relay:
    def __init__(self, tap_port: int, target: StreamTarget, bind: str | None = None):
        self.tap_port = tap_port
        self.target = target
        self.bind = bind
        self.loop = GLib.MainLoop()
        self.pipeline: Gst.Pipeline | None = None
        self.retry_at = 0.0
        self.stopping = False
        self.exit_code = 0
        self.n_bytes = 0
        self.last_stats = time.monotonic()

    def run(self) -> int:
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._on_signal)
        GLib.timeout_add(500, self._tick)
        if not self._start():
            return 1
        self.loop.run()
        self._teardown()
        return self.exit_code

    def _on_signal(self) -> bool:
        self.stopping = True
        self.loop.quit()
        return False

    def _start(self) -> bool:
        try:
            self.pipeline = build_relay_pipeline(self.tap_port, self.target, self.bind)
        except Exception as e:
            log(f"转发管线无法创建：{e}")
            return False
        out = self.pipeline.get_by_name("out")
        out.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._count)
        self.pipeline.get_bus().add_watch(GLib.PRIORITY_DEFAULT, self._on_bus)
        self.pipeline.set_state(Gst.State.PLAYING)
        where = self.target.url if self.target.kind == "rtmp" else f"{self.target.host}:{self.target.port}"
        log(f"转发 → {self.target.kind} {where}")
        return True

    def _count(self, pad, probe_info):
        buf = probe_info.get_buffer()
        if buf is not None:
            self.n_bytes += buf.get_size()
        return Gst.PadProbeReturn.OK

    def _on_bus(self, bus, msg) -> bool:
        if msg.type == Gst.MessageType.ERROR:
            err, _dbg = msg.parse_error()
            src = msg.src.get_name() if msg.src else "?"
            log(f"转发错误（{src}）：{err.message}")
            if src == "src":
                log("  拿不到录制端的回环流：确认 hdmi-capture record 正在运行，"
                    "而且没有另一个 hdmi-capture stream 已经占着这个端口。")
            elif src == "out":
                log("  发不出去：目标地址或端口可能被占用 / 不可达。")
            self._teardown()
            if self.target.kind != "rtmp":
                self.exit_code = 1
                self.loop.quit()      # RTMP 断线可以重连；其它目标出错就退出
            else:
                self.retry_at = time.monotonic() + RTMP_RETRY_SECONDS
        return True

    def _tick(self) -> bool:
        if self.pipeline is None and not self.stopping and time.monotonic() >= self.retry_at:
            log("重新连接 RTMP 服务器…")
            self._start()
        if self.pipeline is not None and time.monotonic() - self.last_stats >= 5:
            self.last_stats = time.monotonic()
            log(f"  已转发 {self.n_bytes / 2**20:.0f} MB")
        return True

    def _teardown(self) -> None:
        pipeline, self.pipeline = self.pipeline, None
        if pipeline is not None:
            pipeline.set_state(Gst.State.NULL)


def run_relay(tap_port: int, target: StreamTarget, bind: str | None = None) -> int:
    return Relay(tap_port, target, bind).run()
