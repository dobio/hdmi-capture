#!/usr/bin/python3
"""体检录制文件：视频的时间戳是否规整、音频轨有多长、两者对不对得上。

用法：tests/filecheck.py 文件1.mp4 [文件2.mp4 …]

数的是解复用出来的视频包，不解码——mppvideodec 自己会丢帧，解出来的数不可信。
拔线、休眠这类测试录完，用它把文件过一遍。「跳变」不是 0，或者音频和视频的时长
差得多，就说明有坏数据进了文件。「丢帧」有几处是正常的：采集偶尔跟不上而已。
"""
import collections
import sys

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

Gst.init(None)

STALL_SECONDS = 5      # 这么多秒没有读到任何新数据就不再等


def harvest(path: str) -> dict:
    """把文件读一遍，返回每条轨的缓冲时间戳、音频的格式和出错信息。

    轨道是出现了才接上去的：没有音频轨的文件里根本没有 audio 这个 pad，
    在管线描述里写死的话整条管线等不到结束。
    """
    pipeline = Gst.Pipeline()
    src = Gst.ElementFactory.make("filesrc")
    demux = Gst.ElementFactory.make("qtdemux")
    src.set_property("location", path)
    pipeline.add(src)
    pipeline.add(demux)
    src.link(demux)
    result = {"tracks": {}, "caps": "", "stalled": False, "error": None}
    branches = {}

    def on_pad(_demux, pad):
        if pad.name.startswith("video"):
            label, tag, decoder = "视频", "v", ""
        elif pad.name.startswith("audio"):
            label, tag, decoder = "音频", "a", "faad ! "
        else:
            return
        branch = Gst.parse_bin_from_description(
            f"queue ! {decoder}identity name=probe_{tag} ! fakesink", True)
        pipeline.add(branch)
        items = result["tracks"].setdefault(label, [])

        def probe(_pad, info):
            buf = info.get_buffer()
            if buf is not None:
                items.append((buf.pts, buf.duration))
            return Gst.PadProbeReturn.OK

        branch.get_by_name(f"probe_{tag}").get_static_pad("src").add_probe(
            Gst.PadProbeType.BUFFER, probe)
        # 一定用 Gst.Pad.link()：它的返回值是枚举，元素之间 link() 的返回值是布尔值。
        if pad.link(branch.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            result["error"] = f"{label}轨没接上"
            return
        branch.sync_state_with_parent()
        branches[label] = branch

    demux.connect("pad-added", on_pad)
    pipeline.set_state(Gst.State.PLAYING)
    # 时间轴坏掉的文件会读着读着不动（gst-discoverer 也一样）。只要还有新数据就接着读，
    # 连续几秒没有新数据就到此为止。
    bus = pipeline.get_bus()
    message, known, idle = None, -1, 0
    while idle < STALL_SECONDS and message is None:
        message = bus.timed_pop_filtered(Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        count = sum(len(items) for items in result["tracks"].values())
        idle = idle + 1 if count == known else 0
        known = count
    result["stalled"] = message is None
    if message is not None and message.type == Gst.MessageType.ERROR:
        result["error"] = message.parse_error()[0].message
    if "音频" in branches:
        caps = branches["音频"].get_by_name("probe_a").get_static_pad("sink").get_current_caps()
        if caps is not None and caps.get_size() > 0:
            struct = caps.get_structure(0)
            result["caps"] = f"，{struct.get_value('rate')} Hz {struct.get_value('channels')} 声道"
    pipeline.set_state(Gst.State.NULL)
    return result


def length(items) -> float | None:
    """一条轨的时长（秒），从第一个缓冲的开始到最后一个缓冲的结束。"""
    if not items:
        return None
    pts = [first for first, _ in items]
    last = items[-1][1]
    return (pts[-1] - pts[0] + (0 if last in (Gst.CLOCK_TIME_NONE, 0) else last)) / Gst.SECOND


def irregularities(items, unit: float) -> tuple[list, list, list]:
    """时间戳哪里不规整。unit 是正常的间隔。返回（丢了帧的、跳变的、倒退的），都是间隔的列表。

    比正常间隔长、但不到 10 倍的算「丢帧」：采集偶尔跟不上，少了几帧，文件照常能播。
    10 倍以上才是「跳变」，那是时间轴断了。
    """
    pts = [first for first, _ in items]
    steps = [b - a for a, b in zip(pts, pts[1:])]
    backwards = [step for step in steps if step <= 0]
    dropped = [step for step in steps if 1.5 * unit < step <= 10 * unit]
    jumps = [step for step in steps if step > 10 * unit]
    return dropped, jumps, backwards


def counted(label: str, steps: list) -> str:
    return f"{label} {len(steps)} 处" + (f"（最大 {max(steps) / Gst.SECOND:.2f} 秒）" if steps else "")


def describe(label: str, items, caps: str = "") -> float | None:
    """打印一条轨的情况，返回它的时长（秒）。"""
    if not items:
        print(f"  {label}：没有数据")
        return None
    seconds = length(items)
    pts = [first for first, _ in items]
    steps = [b - a for a, b in zip(pts, pts[1:])]
    typical = sorted(steps)[len(steps) // 2] if steps else 0
    print(f"  {label}：{len(items)} 个{'包' if label == '视频' else '块'}，{seconds:.2f} 秒{caps}")
    if typical <= 0:
        print("    时间戳不动，或者倒着走")
        return seconds
    histogram = dict(sorted(collections.Counter(round(step / typical) for step in steps).items()))
    dropped, jumps, backwards = irregularities(items, typical)
    print(f"    间隔中位数 {typical / Gst.MSECOND:.2f} 毫秒，分布（单位为中位数）→ {histogram}")
    print("    " + "，".join((counted("丢帧", dropped), counted("跳变", jumps), counted("倒退", backwards))))
    return seconds


def check(path: str) -> None:
    print(path.rsplit("/", 1)[-1])
    result = harvest(path)
    if result["stalled"]:
        print("  读到一半读不动了：文件的时间轴多半是坏的。下面只是读到的那一部分")
    if result["error"]:
        print(f"  读取出错：{result['error']}")
    video = describe("视频", result["tracks"].get("视频"))
    if "音频" not in result["tracks"]:
        print("  音频：没有音频轨")
        return
    audio = describe("音频", result["tracks"]["音频"], result["caps"])
    if video is not None and audio is not None:
        print(f"  → 音频比视频{'长' if audio >= video else '短'} {abs(audio - video):.2f} 秒")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    for file in sys.argv[1:]:
        check(file)
