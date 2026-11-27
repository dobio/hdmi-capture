"""rgacsc 元素和整条颜色链路的硬件测试。

- dma-buf 输入路径（v4l2src 给 rgacsc 的就是 dma-buf）：编译并运行 tests/rgacsc_dmabuf。
- 编码 → 解码的颜色数值比对：调用 colorcheck。

需要 RGA 和 MPP 编码器；设 HDMI_CAPTURE_SKIP_HW=1 可跳过。
"""
import os
import shutil
import subprocess
import sys
import unittest

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)
Gst.init(None)


def hardware_ok():
    return Gst.ElementFactory.find("mpph264enc") is not None and shutil.which("gcc")


def make(directory, target):
    subprocess.run(["make", "-s", "-C", directory, target], check=True, capture_output=True)


@unittest.skipIf(os.environ.get("HDMI_CAPTURE_SKIP_HW") or not hardware_ok(),
                 "需要 RGA 和 MPP 硬件编码器")
class RgaCscDmaBufInput(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        make(os.path.join(ROOT, "gst-plugins", "colorfix"), "all")
        make(TESTS, "rgacsc_dmabuf")

    def test_range_values(self):
        """yuvrange：0~255 每个值都要压成精确的限幅范围值，含 NEON 批处理和尾部的宽度。"""
        make(TESTS, "yuvrange_test")
        result = subprocess.run([os.path.join(TESTS, "yuvrange_test")],
                                capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_colours(self):
        # 第二个尺寸的跨度 2176 不是 3 的倍数：HDMI-RX 驱动给 720p 的就是这样。
        for size in (("1920", "1080"), ("1280", "720", "2176"), ("3840", "2160")):
            with self.subTest(size="x".join(size)):
                result = subprocess.run([os.path.join(TESTS, "rgacsc_dmabuf"), *size],
                                        capture_output=True, text=True, timeout=180)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


@unittest.skipIf(os.environ.get("HDMI_CAPTURE_SKIP_HW") or not hardware_ok(),
                 "需要 RGA 和 MPP 硬件编码器")
class ColourChain(unittest.TestCase):
    """完整比对见 tests/colorcheck.py；这里只跑一组有代表性的颜色。"""

    def test_through_rga(self):
        import colorcheck

        cases = [(name, colorcheck.FULL[name][0], "full") for name in ("白", "黑", "红", "绿")]
        cases += [(name, colorcheck.LIMITED[name][0], "limited")
                  for name in ("白(235)", "黑(16)", "红(235,16,16)")]
        for name, _rgb, yuv, want, note, ok in colorcheck.run(cases, use_csc=True):
            with self.subTest(colour=name):
                self.assertTrue(ok, f"{name}: 实测 {yuv}，期望 {want}（{note}）")


if __name__ == "__main__":
    unittest.main()
