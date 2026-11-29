"""命令行入口：status / edid / snapshot / record / stream。"""
from __future__ import annotations

import argparse
import glob
import os
import shutil
import socket
import sys
import tempfile
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from .hdmi import (AUDIO_DEVICE, COLOR_SPACES, DEVICE, EDID_VERSIONS, HdmiRx,  # noqa: E402
                   NoSignal, fps_text, read_sysfs, set_edid)
from .pipelines import (DEFAULT_OUT_DIR, PLUGIN_DIR, SNAPSHOT_SKIP, TAP_PORT, RecordConfig,  # noqa: E402
                        build_snapshot_pipeline, load_plugins)
from .recorder import Recorder, emit_status  # noqa: E402
from .relay import client_hint, parse_target, run_relay  # noqa: E402
from .web import DEFAULT_BIND, DEFAULT_PORT, run_web  # noqa: E402

EDID_NAMES = {"1080p": 1, "4k60": 2, "hdr": 3}


def _wait_for_signal(wait: float, device: str = DEVICE):
    """等到能录制的信号出现并返回 SignalInfo；超时返回 None。"""
    deadline = time.monotonic() + wait
    last = None
    with HdmiRx(device) as rx:
        while True:
            try:
                info = rx.probe()
                if info.supported:
                    return info
                text = "；".join(info.problems)
            except NoSignal as e:
                text = str(e)
            if text != last:
                print(f"等待信号：{text}", flush=True)
                last = text
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.5)


def cmd_status(args) -> int:
    with HdmiRx(args.device) as rx:
        edid = rx.edid_version()
        if edid is not None:
            print(f"EDID：{edid}（{EDID_VERSIONS.get(edid, '未知')}）")
        try:
            info = rx.probe()
        except NoSignal as e:
            print(f"信号：{e}")
            return 1
        t = info.timing
        print(f"信号：已锁定  {t.width}x{t.height}{'i' if t.interlaced else 'p'} @ "
              f"{fps_text(t.fps)} fps（像素时钟 {t.pixelclock / 1e6:.2f} MHz）")
        fmt = info.gst_format or "不支持"
        print(f"  像素格式：{info.fourcc}" + (f"（GStreamer {fmt}）" if info.gst_format else f"（{fmt}）"))
        if info.color_space is not None:
            print(f"  色彩空间：{COLOR_SPACES.get(info.color_space, info.color_space)}")
        if info.range_name is not None:
            print("  色彩范围：" + ("full（0-255）" if info.range_name == "full" else "limited（16-235）"))
        else:
            print("  色彩范围：信号源没有说明")
        if info.colorimetry is not None and info.colorimetry.endswith(":full") and not info.is_rgb:
            print("  提示：全范围的 YUV 会在编码前自动压成标准的限幅范围，不依赖播放器"
                  "认不认颜色标记。")
        print("  音频：" + (f"有，{info.audio_rate} Hz" if info.audio_present else "无"))
        if info.hdcp_encrypted is not None:
            print("  HDCP：" + ("已加密（只有视频类 App 才会这样）" if info.hdcp_encrypted else "未加密"))
        if info.problems:
            print("  采集：不支持 —— " + "；".join(info.problems))
            return 1
        print("  采集：可以录制")
        return 0


def cmd_edid(args) -> int:
    if args.version == "show":
        edid = read_sysfs("edid")
        if edid is None or not edid.isdigit():
            print("读不到 EDID 设置（/sys/class/hdmirx/hdmirx/edid）")
            return 1
        print(f"当前 EDID：{edid}（{EDID_VERSIONS.get(int(edid), '未知')}）")
        return 0
    version = EDID_NAMES[args.version]
    set_edid(version)
    time.sleep(2)
    now = read_sysfs("edid")
    print(f"EDID 已设为 {now}：{EDID_VERSIONS.get(version)}")
    print("  提示：分配器可能向信号源呈现自己的 EDID，那时这里改了也不生效；"
          "信号源那边可能要重新插拔才会重读。")
    return 0


def cmd_snapshot(args) -> int:
    info = _wait_for_signal(args.wait, args.device)
    if info is None:
        print("没有等到可用的信号")
        return 1
    out = os.path.abspath(args.out or time.strftime("hdmi-snapshot-%Y%m%d-%H%M%S.jpg"))
    tmp = tempfile.mkdtemp(prefix="hdmi-snapshot-")
    try:
        pattern = os.path.join(tmp, "frame-%02d.jpg")
        pipeline = build_snapshot_pipeline(RecordConfig(device=args.device), info, pattern)
        pipeline.set_state(Gst.State.PLAYING)
        bus = pipeline.get_bus()
        deadline = time.monotonic() + 20
        error = None
        while error is None:
            msg = bus.timed_pop_filtered(Gst.SECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is not None:
                if msg.type == Gst.MessageType.ERROR:
                    error = msg.parse_error()[0].message
                break
            if time.monotonic() > deadline:
                error = "20 秒内没有抓到画面"
        pipeline.set_state(Gst.State.NULL)
        if error is None:
            frames = sorted(glob.glob(os.path.join(tmp, "frame-*.jpg")))
            if len(frames) <= SNAPSHOT_SKIP:
                error = f"只拿到 {len(frames)} 帧，信号不稳定"
            else:
                shutil.copyfile(frames[-1], out)
                dropped = len(frames) - 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if error:
        print(f"抓图失败：{error}")
        return 1
    t = info.timing
    print(f"已保存 {out}（{t.width}x{t.height}，{fps_text(t.fps)} fps；丢掉了前面的 {dropped} 帧）")
    return 0


def cmd_record(args) -> int:
    cfg = RecordConfig(
        out_dir=None if args.tap_only else args.out_dir,
        name_prefix=args.prefix,
        container=args.container,
        segment_min=args.segment_min,
        duration=args.duration,
        video=args.video,
        bitrate_mbps=args.bitrate,
        level=args.level,
        audio=not args.no_audio,
        audio_bitrate=args.audio_bitrate * 1000,
        csc=args.csc,
        input_range=args.input_range,
        io_mode=args.io_mode,
        tap=not args.no_tap,
        tap_port=args.tap_port,
        test_source=args.test_source,
        min_free_gb=args.min_free_gb,
        stats_interval=args.stats_interval,
        max_failures=args.max_failures,
        device=args.device,
        audio_device=args.audio_device,
    )
    plugins = load_plugins()
    if cfg.csc == "auto" and not plugins:
        print("警告：找不到 colorfix 插件，这次改用 --csc hw（不做颜色修正："
              "Limited 范围的 RGB 源会发灰，全范围的 YUV 源对比度会偏高）。"
              "先运行 make -C gst-plugins/colorfix 编译。", flush=True)
        cfg.csc = "hw"
    status_output = emit_status if args.json_status else None
    return Recorder(cfg, plugins=plugins, verbose=args.verbose, status_output=status_output).run()


def cmd_web(args) -> int:
    return run_web(bind=args.bind, port=args.port, allow_dirs=args.allow_dir, token=args.token,
                   tap_port=args.tap_port, test_source=args.test_source)


def cmd_stream(args) -> int:
    try:
        target = parse_target(args.to)
    except ValueError as e:
        print(f"推流地址有误：{e}")
        return 2
    print(f"电脑上用这个地址拉流：{client_hint(target, board_ip())}")
    print("  OBS：来源 → 媒体源，取消勾选「本地文件」，填入上面的地址。VLC：媒体 → 打开网络串流。")
    if target.kind == "rtmp":
        print("  提示：RTMP 只支持 H.264 + AAC，录制端不要用 --video hevc。")
    return run_relay(args.tap_port, target, args.bind)


def board_ip() -> str:
    """板子对外的主 IP（不发包，只是让内核选一下出口）。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return "<板子IP>"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hdmi-capture",
        description="用 RK3588 的 HDMI 输入口采集画面：硬件编码录制到文件，并可转发到电脑。")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("status", help="查看 HDMI 输入信号的状态")
    p.add_argument("--device", default=DEVICE, help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("edid", help="查看或切换板子对外的 EDID")
    p.add_argument("version", nargs="?", default="show", choices=["show", *EDID_NAMES],
                   help="1080p=最高 4K30（默认，首选 1080p60）；4k60=HDMI 2.0 最高 4K60；"
                        "hdr=会要求信号源输出 HDR，录制不建议")
    p.add_argument("--device", default=DEVICE, help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_edid)

    p = sub.add_parser("snapshot", help="抓一帧存成 JPEG")
    p.add_argument("out", nargs="?", help="输出文件（默认 hdmi-snapshot-<时间>.jpg）")
    p.add_argument("--wait", type=float, default=30.0, help="最多等多少秒信号（默认 30）")
    p.add_argument("--device", default=DEVICE, help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_snapshot)

    p = sub.add_parser("record", help="录制到文件（断信号或换格式时自动换新文件）")
    p.add_argument("--out-dir", default=DEFAULT_OUT_DIR, help=f"输出目录（默认 {DEFAULT_OUT_DIR}）")
    p.add_argument("--prefix", default="capture", help="文件名前缀（默认 capture）")
    p.add_argument("--container", default="mp4", choices=("mp4", "mkv", "ts"),
                   help="容器（默认 mp4，分片模式，被强杀后仍可播放）")
    p.add_argument("--segment-min", type=float, default=0.0, metavar="MIN",
                   help="每 MIN 分钟换一个文件（默认 0，录成一个文件）")
    p.add_argument("--duration", type=float, metavar="SEC", help="录 SEC 秒后自动停止")
    p.add_argument("--video", default="h264", choices=("h264", "hevc"), help="视频编码（默认 h264）")
    p.add_argument("--bitrate", type=float, metavar="MBPS", help="视频码率（默认按分辨率自动选）")
    p.add_argument("--level", type=int, metavar="N", help="H.264 level，如 42（默认按分辨率自动选）")
    p.add_argument("--no-audio", action="store_true", help="不录音频")
    p.add_argument("--audio-bitrate", type=int, default=192, metavar="K", help="AAC 码率 kbps（默认 192）")
    p.add_argument("--csc", default="auto", choices=("auto", "hw"),
                   help="auto：RGB 先经 RGA 转换（默认）；hw：直接交给编码器")
    p.add_argument("--input-range", default="auto", choices=("auto", "full", "limited"),
                   help="信号源的 RGB 范围（默认向驱动查询）")
    p.add_argument("--io-mode", default="dmabuf", choices=("dmabuf", "mmap", "auto"),
                   help="v4l2 缓冲的传递方式（默认 dmabuf 零拷贝；出问题试 mmap）")
    tap_mode = p.add_mutually_exclusive_group()
    tap_mode.add_argument("--no-tap", action="store_true", help="不提供本机回环流（推流要用它）")
    tap_mode.add_argument("--tap-only", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--tap-port", type=int, default=TAP_PORT, help=f"回环端口（默认 {TAP_PORT}）")
    p.add_argument("--min-free-gb", type=float, default=2.0, help="磁盘剩余低于多少 GB 就停（默认 2）")
    p.add_argument("--stats-interval", type=float, default=10.0, help=argparse.SUPPRESS)
    p.add_argument("--max-failures", type=int, default=10,
                   help="连续失败多少次就放弃（默认 10）")
    p.add_argument("--test-source", action="store_true",
                   help="开发用：用测试图案代替 HDMI 输入，不需要接信号")
    p.add_argument("--device", default=DEVICE, help=argparse.SUPPRESS)
    p.add_argument("--audio-device", default=AUDIO_DEVICE, help=argparse.SUPPRESS)
    p.add_argument("-v", "--verbose", action="store_true", help="打印更多调试信息")
    p.add_argument("--json-status", action="store_true", help=argparse.SUPPRESS)   # 网页服务用
    p.set_defaults(fn=cmd_record)

    p = sub.add_parser("stream", help="把正在录制的流转发出去（随时可开关，不影响录制）")
    p.add_argument("--to", required=True, metavar="URI",
                   help="srt://[:端口]（默认，本机监听）｜udp://电脑IP:端口｜rtmp://服务器/推流码")
    p.add_argument("--tap-port", type=int, default=TAP_PORT, help=f"录制端的回环端口（默认 {TAP_PORT}）")
    p.add_argument("--bind", metavar="IP", help="从哪个网卡地址发出去（默认由系统选择）")
    p.set_defaults(fn=cmd_stream)

    p = sub.add_parser("web", help="网页控制：在手机 / 电脑的浏览器里开始、停止录制，管理录像和推流")
    p.add_argument("--bind", default=DEFAULT_BIND, metavar="IP",
                   help="在哪个地址上监听（默认 0.0.0.0：局域网里的设备都能打开）")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"端口（默认 {DEFAULT_PORT}）")
    p.add_argument("--allow-dir", action="append", metavar="目录",
                   help=f"网页上能用的录像目录，可以写多个（默认只有 {DEFAULT_OUT_DIR}）")
    p.add_argument("--token", metavar="口令", help="访问时要带口令（默认不要；地址后面加 ?token=口令）")
    p.add_argument("--tap-port", type=int, default=TAP_PORT, help=f"回环端口（默认 {TAP_PORT}）")
    p.add_argument("--test-source", action="store_true", help=argparse.SUPPRESS)   # 开发用
    p.set_defaults(fn=cmd_web)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    Gst.init(None)
    try:
        if args.fn in (cmd_record, cmd_snapshot) and Gst.version()[:2] == (1, 26):
            # 第一次创建 v4l2src 前加载，录制期间换输入格式也走同一个插件。
            plugin = os.path.join(PLUGIN_DIR, "v4l2", "libgstvideo4linux2.so")
            if os.path.isfile(plugin):
                Gst.Plugin.load_file(plugin)
        return args.fn(args)
    except KeyboardInterrupt:
        return 130
    except (GLib.Error, NoSignal, OSError, RuntimeError, ValueError) as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1
