"""GStreamer 管线的拼装和编码预设。"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from .hdmi import AUDIO_DEVICE, DEVICE, SignalInfo, Timing, fps_text  # noqa: E402

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.join(BASE_DIR, "gst-plugins")
DEFAULT_OUT_DIR = os.path.expanduser("~/Videos/hdmi-capture")
# HDMI 音频的周期必须短：这个 I2S 节点配了 rockchip,i2s-rx-wait-time-ms=50，而驱动把它
# 多换算了一次，读数据时实际只等 16 ms；一个周期超过这个时间还没凑齐就报 I/O error。
# 实测周期 10 ms 以上约一半失败，8 ms 及以下全部成功，所以用 5 ms 留足余量。
AUDIO_LATENCY_US = 5000
AUDIO_BUFFER_US = 100000
TAP_PORT = 59000
SNAPSHOT_SKIP = 8          # 刚锁定的头几帧可能不完整，抓图时丢掉
SNAPSHOT_FRAMES = 12

MUXER = {"mp4": "mp4mux", "mkv": "matroskamux", "ts": "mpegtsmux"}
EXT = {"mp4": "mp4", "mkv": "mkv", "ts": "ts"}
RGA_RANGE = {"auto": 0, "full": 1, "limited": 2}

# --test-source 用的「假信号」：1080p60、Full 范围 RGB、48kHz 音频。
TEST_SIGNAL = SignalInfo(
    timing=Timing(width=1920, height=1080, interlaced=False, pixelclock=148_500_000,
                  hfrontporch=88, hsync=44, hbackporch=148,
                  vfrontporch=4, vsync=5, vbackporch=36),
    fourcc="BGR3", bytesperline=5760, color_space=7, color_range=2,
    stable=True, audio_present=True, audio_rate=48000, edid_version=1,
)


@dataclass
class RecordConfig:
    out_dir: str | None = DEFAULT_OUT_DIR  # None：只输出回环流
    name_prefix: str = "capture"
    container: str = "mp4"          # mp4 | mkv | ts
    segment_min: float = 0          # >0：每 N 分钟换一个文件
    duration: float | None = None   # 秒
    video: str = "h264"             # h264 | hevc
    bitrate_mbps: float | None = None
    level: int | None = None
    gop_seconds: float = 2.0
    audio: bool = True
    audio_bitrate: int = 192_000
    csc: str = "auto"               # auto：RGB 先经 RGA 转换；hw：直接交给编码器
    input_range: str = "auto"       # auto | full | limited
    io_mode: str = "dmabuf"         # dmabuf | mmap | auto
    tap: bool = True
    tap_port: int = TAP_PORT
    test_source: bool = False
    test_signal: SignalInfo = TEST_SIGNAL
    min_free_gb: float = 2.0
    stats_interval: float = 10.0
    max_failures: int = 10
    device: str = DEVICE
    audio_device: str = AUDIO_DEVICE
    # 只和 test_source 搭配：用这个 ALSA 采集设备代替 audiotestsrc。测试用的音频源不是
    # alsasrc 那一类元素，不会给管线提供时钟，音频时间轴的问题在它身上复现不出来。
    test_audio_device: str | None = None


@dataclass(frozen=True)
class Preset:
    encoder: str
    parse: str
    bps: int
    gop: int
    level: int | None      # 只有 mpph264enc 有 level 属性


@dataclass(frozen=True)
class Built:
    pipeline: Gst.Pipeline
    output: str | None     # 文件路径或分段模板，只输出回环流时为 None
    preset: Preset
    csc: bool              # 是否经过了 rgacsc（RGB → NV12）
    audio: bool
    range_converted: bool = False   # 是否把全范围 YUV 压成了限幅范围
    # 收尾时从这里发 EOS：采集源后面的队列。发给采集源本身会等到它们的数据线程
    # 退出，而信号停住时那个线程退不出来。
    eos_points: tuple[str, ...] = ("vq",)


def choose_preset(info: SignalInfo, video: str = "h264",
                  bitrate_mbps: float | None = None, level: int | None = None,
                  gop_seconds: float = 2.0) -> Preset:
    """按输入分辨率 / 帧率选编码参数。1080p60 → H.264 High 4.2、16 Mbps、GOP 2 秒。"""
    pixels = info.timing.width * info.timing.height
    fast = info.timing.fps >= 50
    if pixels >= 3840 * 2160:
        mbps, lv = (60, 52) if fast else (40, 51)
    elif pixels >= 1920 * 1080:
        mbps, lv = (16, 42) if fast else (10, 40)
    else:
        mbps, lv = (8, 40) if fast else (5, 40)
    if bitrate_mbps is not None:
        mbps = bitrate_mbps
    if level is not None:
        lv = level
    gop = max(1, round(gop_seconds * info.timing.fps))
    if video == "hevc":
        return Preset("mpph265enc", "h265parse", int(mbps * 1_000_000), gop, None)
    if video != "h264":
        raise ValueError(f"不认识的视频编码：{video}")
    return Preset("mpph264enc", "h264parse", int(mbps * 1_000_000), gop, lv)


def output_stem(info: SignalInfo, prefix: str, stamp: str) -> str:
    t = info.timing
    return f"{prefix}_{stamp}_{t.width}x{t.height}p{fps_text(t.fps)}"


def caps_text(info: SignalInfo) -> str:
    t = info.timing
    fps = t.fps
    return (f"video/x-raw,format={info.gst_format},width={t.width},"
            f"height={t.height},framerate={fps.numerator}/{fps.denominator}")


COLORFIX_ELEMENTS = ("rgacsc", "yuvrange", "nv24align")


def load_plugins() -> frozenset[str]:
    """加载自带的 colorfix 插件，返回里面可用的元素名。"""
    registry = Gst.Registry.get()
    registry.scan_path(os.path.join(PLUGIN_DIR, "colorfix"))
    return frozenset(name for name in COLORFIX_ELEMENTS
                     if Gst.ElementFactory.find(name) is not None)


def _available(plugins) -> frozenset[str]:
    """把参数统一成「可用的插件元素名」集合。旧调用方传的是布尔值。"""
    if isinstance(plugins, bool):
        return frozenset(COLORFIX_ELEMENTS) if plugins else frozenset()
    return frozenset(plugins or ())


def needs_range_fix(info: SignalInfo) -> bool:
    """信号是全范围的 NV12，进编码器之前要先压到限幅范围。"""
    return info.gst_format == "NV12" and info.range_name == "full"


def _launch(desc: str) -> Gst.Pipeline:
    try:
        pipeline = Gst.parse_launch(desc)
    except GLib.Error as e:
        raise RuntimeError(f"管线描述无法解析：{e}\n{desc}") from None
    if pipeline is None:
        raise RuntimeError(f"管线无法创建：\n{desc}")
    return pipeline


def _wait_for_tap_tracks(mux: Gst.Element) -> None:
    """等两路的首个缓冲都到达。先播只有音频的 PMT 会让接收端拆掉原来的轨道。"""
    pads = mux.sinkpads
    waiting = {pad.get_name() for pad in pads}
    probes = {}
    lock = threading.Lock()

    def first_buffer(pad, _info):
        name = pad.get_name()
        with lock:
            waiting.discard(name)
            if waiting:
                return Gst.PadProbeReturn.OK
        parent = pad.get_parent_element()
        for other, probe in probes.items():
            if other != name:
                parent.get_static_pad(other).remove_probe(probe)
        return Gst.PadProbeReturn.REMOVE

    flags = Gst.PadProbeType.BLOCK | Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST
    for pad in pads:
        probes[pad.get_name()] = pad.add_probe(flags, first_buffer)


def build_record_pipeline(cfg: RecordConfig, info: SignalInfo, stem: str,
                          plugins, audio: bool | None = None) -> Built:
    """搭录制管线。plugins 是可用的插件元素名（load_plugins() 的返回值）；
    audio=None 表示按 cfg.audio 和信号里有没有音频决定。

    音视频都钉死在 info 描述的格式上：信号源一换格式，v4l2src 重新协商就会失败，
    总线上出现 not-negotiated，录制程序借此换新文件重开。
    """
    if audio is None:
        audio = cfg.audio and info.audio_present
    save = cfg.out_dir is not None
    if not save and not cfg.tap:
        raise ValueError("采集需要启用文件输出或本机回环流")
    two_outputs = save and cfg.tap
    preset = choose_preset(info, cfg.video, cfg.bitrate_mbps, cfg.level, cfg.gop_seconds)
    fmt = info.gst_format
    if fmt is None:
        raise ValueError(f"像素格式 {info.fourcc} 不支持")
    plugins = _available(plugins)
    fixes_on = cfg.csc == "auto"
    use_csc = fmt == "BGR" and fixes_on and "rgacsc" in plugins
    use_range = (not cfg.test_source and fixes_on and needs_range_fix(info)
                 and "yuvrange" in plugins)
    width, height = info.timing.width, info.timing.height
    stride = info.bytesperline or width
    align_nv24 = fmt == "NV24" and (height % 16 != 0 or stride != ((width + 15) // 16) * 16)

    if cfg.test_source:
        head = "videotestsrc name=src is-live=true pattern=smpte"
    elif cfg.io_mode == "auto":
        head = "v4l2src name=src"
    else:
        head = f"v4l2src name=src io-mode={cfg.io_mode}"
    head += " ! capsfilter name=vcaps"
    if use_csc:
        head += " ! rgacsc name=csc"
    if use_range:
        # 驱动已经告诉我们信号是全范围的，直接告诉元素，不看 caps 里的标签。
        head += " ! yuvrange name=range input-range=full"
    if align_nv24:
        # MPP 可以编码 NV24。需要重新对齐时，应跳过编码器里不支持 NV24 的 RGA 拷贝。
        if "nv24align" in plugins:
            head += " ! nv24align name=align"
        else:
            head += (" ! videoconvert name=align n-threads=4 chroma-resampler=nearest"
                     " ! video/x-raw,format=NV12")

    enc = (f"name=enc rc-mode=cbr bps={preset.bps} gop={preset.gop} "
           f"header-mode=each-idr max-pending=4")
    if preset.level is not None:
        enc += f" level={preset.level}"
    head += f" ! queue name=vq max-size-buffers=6 max-size-bytes=0 max-size-time=0 ! {preset.encoder} {enc}"
    # 编码器会把输入 caps 里的 colorimetry 原样抄进输出。RGB 直接进编码器时标的是
    # sRGB，实际内容却是 BT.601，所以改掉标记，播放器才会按正确的矩阵还原。
    # 经过 rgacsc 的 RGB 不用改，它的输出标记是对的。
    fix_colorimetry = fmt == "BGR" and not use_csc
    if fix_colorimetry:
        head += " ! capssetter name=colorfix"
    if two_outputs:
        head += " ! tee name=v"

    parts = [head]
    output = None
    if save:
        muxer = MUXER[cfg.container]
        if cfg.segment_min > 0:
            props = "muxer-properties=\"properties,fragment-duration=1000\" " if cfg.container == "mp4" else ""
            sink = (f"splitmuxsink name=mux async-finalize=true muxer-factory={muxer} {props}"
                    "sink-factory=filesink sink-properties=\"properties,sync=false\" "
                    f"max-size-time={int(cfg.segment_min * 60 * Gst.SECOND)}")
            vpad, apad = "mux.video", "mux.audio_0"
            output = os.path.join(cfg.out_dir, stem + "_%03d." + EXT[cfg.container])
        else:
            extra = "fragment-duration=1000" if cfg.container == "mp4" else ""
            # 分片 MP4：被 kill -9 或断电后文件仍可播放。
            sink = f"{muxer} name=mux {extra} ! filesink name=file sync=false"
            vpad, apad = "mux.", "mux."
            output = os.path.join(cfg.out_dir, stem + "." + EXT[cfg.container])
        if two_outputs:
            # 硬盘偶尔停一下时，由录像分支的队列吸收，免得堵住回环流。
            parts.append("v. ! queue name=vfileq max-size-buffers=120 max-size-bytes=0 "
                         f"max-size-time=5000000000 ! {preset.parse} ! {vpad}")
        else:
            parts.append(f"! queue ! {preset.parse} ! {vpad}")
    if cfg.tap:
        # 抽头分支用漏桶队列：推流卡住也不能拖累录制。
        branch = "v. " if two_outputs else ""
        parts.append(branch + "! queue name=vtsq leaky=downstream max-size-buffers=200 max-size-bytes=0 "
                     f"max-size-time=0 ! {preset.parse} config-interval=-1 ! "
                     "mpegtsmux name=tsmux alignment=7 ! udpsink name=tap host=127.0.0.1 "
                     "sync=false async=false")
    if save:
        parts.append(sink)

    if audio:
        alsa = not cfg.test_source or cfg.test_audio_device is not None
        src = (f"alsasrc name=asrc buffer-time={AUDIO_BUFFER_US} latency-time={AUDIO_LATENCY_US}"
               if alsa else "audiotestsrc name=asrc is-live=true")
        tail = (f"{src} ! queue name=aq ! capsfilter name=acaps ! audioconvert ! capsfilter name=acaps2 ! "
                f"voaacenc name=aenc bitrate={cfg.audio_bitrate} ! aacparse")
        if two_outputs:
            tail += (" ! tee name=a  a. ! queue name=afileq max-size-buffers=60 max-size-bytes=0 "
                     f"max-size-time=5000000000 ! {apad}  a.")
        elif save:
            tail += f" ! queue ! {apad}"
        if cfg.tap:
            tail += (" ! queue name=atsq leaky=downstream "
                     "max-size-buffers=400 max-size-bytes=0 max-size-time=0 ! tsmux.")
        parts.append(tail)

    pipeline = _launch(" ".join(parts))

    caps = Gst.Caps.from_string(caps_text(info))
    pipeline.get_by_name("vcaps").set_property("caps", caps)
    if not cfg.test_source:
        pipeline.get_by_name("src").set_property("device", cfg.device)
    if use_csc:
        rng = cfg.input_range
        if rng == "auto" and info.rgb_limited is not None:
            rng = "limited" if info.rgb_limited else "full"
        pipeline.get_by_name("csc").set_property("input-range", RGA_RANGE[rng])
    if fix_colorimetry:
        tag = "video/x-h265" if cfg.video == "hevc" else "video/x-h264"
        pipeline.get_by_name("colorfix").set_property(
            "caps", Gst.Caps.from_string(f"{tag},colorimetry=bt601"))
    if cfg.tap:
        pipeline.get_by_name("tap").set_property("port", cfg.tap_port)
        if audio:
            _wait_for_tap_tracks(pipeline.get_by_name("tsmux"))
    if save:
        sink_name = "mux" if cfg.segment_min > 0 else "file"
        pipeline.get_by_name(sink_name).set_property("location", output)
    if audio:
        if not cfg.test_source:
            pipeline.get_by_name("asrc").set_property("device", cfg.audio_device)
        elif cfg.test_audio_device is not None:
            pipeline.get_by_name("asrc").set_property("device", cfg.test_audio_device)
        rate = info.audio_rate or 48000
        pipeline.get_by_name("acaps").set_property(
            "caps", Gst.Caps.from_string(f"audio/x-raw,rate={rate}"))
        pipeline.get_by_name("acaps2").set_property(
            "caps", Gst.Caps.from_string("audio/x-raw,format=S16LE,layout=interleaved,channels=2"))
    return Built(pipeline=pipeline, output=output, preset=preset, csc=use_csc, audio=audio,
                 range_converted=use_range, eos_points=("vq", "aq") if audio else ("vq",))


def build_snapshot_pipeline(cfg: RecordConfig, info: SignalInfo, pattern: str) -> Gst.Pipeline:
    """抓十几帧存成 JPEG（pattern 里带 %02d），调用方取最后一帧。"""
    pipeline = _launch(
        f"v4l2src name=src num-buffers={SNAPSHOT_FRAMES} ! capsfilter name=vcaps ! "
        "videoconvert ! jpegenc quality=92 ! multifilesink name=sink")
    pipeline.get_by_name("src").set_property("device", cfg.device)
    pipeline.get_by_name("vcaps").set_property("caps", Gst.Caps.from_string(caps_text(info)))
    pipeline.get_by_name("sink").set_property("location", pattern)
    return pipeline
