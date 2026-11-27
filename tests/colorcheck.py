#!/usr/bin/python3
"""颜色数值比对：纯色 → rgacsc → mpph264enc → MP4 → mppvideodec → 取中间像素。

验证的是整条链路，包括编码器怎么读 rgacsc 的 NV12 缓冲（16 行对齐的布局）。
固定用 1080p：高度不是 16 的倍数，最容易暴露布局问题。

    tests/colorcheck.py                 # 默认：经 rgacsc，Full 和 Limited 两种输入
    tests/colorcheck.py --csc hw        # 不经 rgacsc，直接进编码器
    tests/colorcheck.py --range full    # 只测 Full 输入

退出码 0 表示全部在容差之内。
"""
import argparse
import os
import sys
import tempfile

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from hdmi_capture.pipelines import load_plugins  # noqa: E402

# 颜色 → (RGB, 期望值)。Full 范围输入期望 BT.709 limited（由 RGA 转换）；
# Limited 输入期望层次被展开（16..235）、矩阵是 BT.601。
FULL = {
    "白": ((255, 255, 255), (235, 128, 128)),
    "黑": ((0, 0, 0), (16, 128, 128)),
    "红": ((255, 0, 0), (63, 102, 240)),
    "绿": ((0, 255, 0), (173, 42, 26)),
    "蓝": ((0, 0, 255), (32, 240, 118)),
    "灰50%": ((128, 128, 128), (126, 128, 128)),
}
LIMITED = {
    "白(235)": ((235, 235, 235), (235, 128, 128)),
    "黑(16)": ((16, 16, 16), (16, 128, 128)),
    "红(235,16,16)": ((235, 16, 16), (81, 91, 237)),
    "绿(16,235,16)": ((16, 235, 16), (145, 55, 36)),
    "蓝(16,16,235)": ((16, 16, 235), (41, 237, 110)),
}
# --csc hw：编码器自带固定的 BT.601 full→limited 转换。Full 输入层次正确，只是矩阵是 601；
# Limited 输入不做展开：黑变成 30、白变成 217，这就是「发灰」的量化表现。
HW_FULL = {
    "白": (235, 128, 128), "黑": (16, 128, 128), "红": (81, 90, 240),
    "绿": (145, 54, 34), "蓝": (41, 240, 110), "灰50%": (126, 128, 128),
}
HW_LIMITED = {
    "白(235)": (217, 128, 128), "黑(16)": (30, 128, 128),
    "红(235,16,16)": (86, 96, 224), "绿(16,235,16)": (140, 64, 47),
    "蓝(16,16,235)": (51, 224, 112),
}
LIMITED_CAPS = "bt709:ie61966-2-1:rgb:limited"
FRAMES = 40
SKIP_DECODED = 10
TIMEOUT = 30


def _run(pipeline):
    pipeline.set_state(Gst.State.PLAYING)
    msg = pipeline.get_bus().timed_pop_filtered(TIMEOUT * Gst.SECOND,
                                                 Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipeline.set_state(Gst.State.NULL)
    if msg is None:
        raise RuntimeError("管线超时")
    if msg.type == Gst.MessageType.ERROR:
        raise RuntimeError(f"管线错误（{msg.src.get_name() if msg.src else '?'}）：{msg.parse_error()[0].message}")


def encode(path, rgb, colorimetry, use_csc):
    """录 40 帧纯色到 path。colorimetry 为 None 表示普通的 Full 范围 caps。"""
    r, g, b = rgb
    csc = " ! rgacsc" if use_csc else ""
    caps = "video/x-raw,format=BGR,width=1920,height=1080"
    if colorimetry:
        caps += ",colorimetry=" + colorimetry
    # 高码率，让编码损失不影响比对。
    desc = (f"videotestsrc num-buffers={FRAMES} pattern=solid-color "
            f"foreground-color=0x{r:02x}{g:02x}{b:02x} ! capsfilter caps=\"{caps}\"{csc} ! "
            "mpph264enc rc-mode=cbr bps=50000000 gop=250 level=42 header-mode=each-idr ! "
            f"h264parse ! mp4mux fragment-duration=1000 ! filesink location=\"{path}\"")
    _run(Gst.parse_launch(desc))


def decode_yuv(path):
    """解码文件，返回第 SKIP_DECODED 帧正中间像素的 (Y, U, V)。

    解码后用 videoconvert 转成平面 I420：去掉解码器缓冲里的行填充，也避开 PyGObject
    在这台板子上读不了 GstVideoFrame 字段的问题。
    """
    pipeline = Gst.parse_launch(
        f'filesrc location="{path}" ! qtdemux name=d  d.video_0 ! queue ! h264parse ! '
        "mppvideodec ! videoconvert ! video/x-raw,format=I420 ! appsink name=sink sync=false")
    sink = pipeline.get_by_name("sink")
    sink.set_property("max-buffers", 2)
    sink.set_property("drop", True)
    state = {"n": 0, "yuv": None}

    def on_sample(sink_):
        sample = sink_.emit("pull-sample")
        state["n"] += 1
        if state["n"] <= SKIP_DECODED:
            return Gst.FlowReturn.OK
        structure = sample.get_caps().get_structure(0)
        w, h = structure.get_value("width"), structure.get_value("height")
        ok, mapinfo = sample.get_buffer().map(Gst.MapFlags.READ)
        if not ok or len(mapinfo.data) < w * h * 3 // 2:
            return Gst.FlowReturn.OK
        try:
            data = mapinfo.data
            x, y, c = w // 2, h // 2, (w // 2) * (h // 2)
            state["yuv"] = (data[y * w + x],
                            data[w * h + (y // 2) * (w // 2) + x // 2],
                            data[w * h + c + (y // 2) * (w // 2) + x // 2])
        finally:
            sample.get_buffer().unmap(mapinfo)
        return Gst.FlowReturn.OK

    sink.set_property("emit-signals", True)
    sink.connect("new-sample", on_sample)
    _run(pipeline)
    return state["yuv"]


def expected(name, rng, use_csc):
    """返回 (期望的 YUV, 说明)。"""
    if use_csc:
        if rng == "full":
            return FULL[name][1], "BT.709 limited"
        return LIMITED[name][1], "层次展开，BT.601"
    if rng == "full":
        return HW_FULL[name], "BT.601 limited（编码器固定矩阵）"
    return HW_LIMITED[name], "未展开，发灰"


def run(cases, use_csc, tolerance=4):
    """逐项比对。cases 是 (名称, RGB, "full" | "limited") 的列表。

    返回 (名称, RGB, 实测 YUV, 期望 YUV, 说明, 是否通过) 的列表。
    """
    if not Gst.is_initialized():
        Gst.init(None)
    if use_csc and "rgacsc" not in load_plugins():
        raise RuntimeError("找不到 rgacsc 元素，先运行 make -C gst-plugins/colorfix")
    results = []
    with tempfile.TemporaryDirectory(prefix="colorcheck-") as tmp:
        for name, rgb, rng in cases:
            path = os.path.join(tmp, "c.mp4")
            encode(path, rgb, LIMITED_CAPS if rng == "limited" else None, use_csc)
            yuv = decode_yuv(path)
            want, note = expected(name, rng, use_csc)
            ok = yuv is not None and max(abs(yuv[i] - want[i]) for i in range(3)) <= tolerance
            results.append((name, rgb, yuv, want, note, ok))
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description="颜色数值比对（编码 → 解码）")
    ap.add_argument("--csc", choices=("auto", "hw"), default="auto",
                    help="auto：经 rgacsc（默认）；hw：直接进编码器")
    ap.add_argument("--range", choices=("full", "limited", "both"), default="both",
                    help="只测 Full 输入、只测 Limited 输入，或都测（默认）")
    ap.add_argument("--tolerance", type=int, default=4, help="每个分量允许的偏差（默认 4）")
    args = ap.parse_args(argv)

    cases = []
    if args.range in ("full", "both"):
        cases += [(name, rgb, "full") for name, (rgb, _) in FULL.items()]
    if args.range in ("limited", "both"):
        cases += [(name, rgb, "limited") for name, (rgb, _) in LIMITED.items()]

    try:
        results = run(cases, args.csc == "auto", args.tolerance)
    except RuntimeError as e:
        print(f"错误：{e}")
        return 2

    for name, rgb, yuv, want, note, ok in results:
        print(f"{name:14s} RGB{rgb!s:16s} → YUV {yuv!s:16s} 期望 {want!s:16s} "
              f"{'OK' if ok else '超出容差'}  [{note}]")
    bad = sum(not r[-1] for r in results)
    print("全部通过" if not bad else f"{bad} 项超出容差 {args.tolerance}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
