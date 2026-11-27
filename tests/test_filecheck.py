"""filecheck.py：把一串时间戳里不规整的地方分清楚——丢了几帧是常事，跳变才是坏数据。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import filecheck  # noqa: E402
from gi.repository import Gst  # noqa: E402

STEP = 10 * Gst.MSECOND


def track(*steps):
    """按给定的间隔生成一条轨：开头一块，之后每个间隔一块。"""
    items, pts = [(0, STEP)], 0
    for step in steps:
        pts += step
        items.append((pts, STEP))
    return items


class Irregularities(unittest.TestCase):
    def test_a_regular_track(self):
        dropped, jumps, backwards = filecheck.irregularities(track(*([STEP] * 50)), STEP)
        self.assertEqual((dropped, jumps, backwards), ([], [], []))

    def test_a_few_dropped_frames_are_not_a_jump(self):
        """采集偶尔跟不上，少了两三帧。文件照常能播，不能报成时间轴断了。"""
        dropped, jumps, backwards = filecheck.irregularities(track(STEP, 3 * STEP, STEP, 2 * STEP), STEP)
        self.assertEqual(dropped, [3 * STEP, 2 * STEP])
        self.assertEqual((jumps, backwards), ([], []))

    def test_a_big_gap_is_a_jump(self):
        """2026-11-25 那个文件：音频时间戳从 14.06 秒跳到 14.5 秒、再到 35.2 秒。"""
        dropped, jumps, backwards = filecheck.irregularities(track(STEP, 480 * STEP, STEP, 2064 * STEP), STEP)
        self.assertEqual(jumps, [480 * STEP, 2064 * STEP])
        self.assertEqual((dropped, backwards), ([], []))

    def test_timestamps_going_backwards(self):
        dropped, jumps, backwards = filecheck.irregularities(track(STEP, -5 * STEP, 0, STEP), STEP)
        self.assertEqual(backwards, [-5 * STEP, 0])
        self.assertEqual((dropped, jumps), ([], []))

    def test_counts_say_how_big(self):
        self.assertEqual(filecheck.counted("跳变", []), "跳变 0 处")
        self.assertEqual(filecheck.counted("丢帧", [STEP, 3 * STEP]), "丢帧 2 处（最大 0.03 秒）")


if __name__ == "__main__":
    unittest.main()
