"""hdmi.py 的单元测试：结构体解析、帧率计算、信号信息判断。"""
import errno
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from hdmi_capture import hdmi  # noqa: E402
from hdmi_capture.hdmi import (NoSignal, SignalInfo, Timing, parse_dv_timings,  # noqa: E402
                               parse_format_mplane)

HDMI_1080P60 = dict(hfrontporch=88, hsync=44, hbackporch=148,
                    vfrontporch=4, vsync=5, vbackporch=36)


def dv_bytes(width=1920, height=1080, interlaced=0, pclk=148_500_000,
             hfp=88, hs=44, hbp=148, vfp=4, vs=5, vbp=36, il=(0, 0, 0)):
    """按驱动的结构体布局拼一个 VIDIOC_QUERY_DV_TIMINGS 的结果缓冲区。"""
    head = struct.pack("<5IQ9I", 0, width, height, interlaced, 0, pclk,
                       hfp, hs, hbp, vfp, vs, vbp, *il)
    return head + bytes(192 - len(head))


def fmt_bytes(width=1920, height=1080, fourcc=b"BGR3", bpl=5760, size=6_220_800):
    buf = bytearray(208)
    struct.pack_into("<I", buf, 0, 9)                          # type = MPLANE
    struct.pack_into("<5I", buf, 8, width, height,
                     int.from_bytes(fourcc, "little"), 1, 8)   # pix_mp 的前几个字段
    struct.pack_into("<I", buf, 8 + 20, size)                  # plane_fmt[0].sizeimage
    struct.pack_into("<H", buf, 8 + 20 + 4, bpl)               # plane_fmt[0].bytesperline
    struct.pack_into("<B", buf, 8 + 180, 1)                    # num_planes
    return bytes(buf)


def signal(fourcc="BGR3", interlaced=False, **kw):
    fields = dict(width=1920, height=1080, interlaced=interlaced, pixelclock=148_500_000,
                  **HDMI_1080P60)
    fields.update(kw.pop("timing", {}))
    return SignalInfo(timing=Timing(**fields), fourcc=fourcc, **kw)


class IoctlNumbers(unittest.TestCase):
    """我们硬编码的 ioctl 号和字段偏移必须和本机内核头文件一致。"""

    def test_match_kernel_header(self):
        if not shutil.which("gcc"):
            self.skipTest("需要 gcc")
        source = r"""
#include <stdio.h>
#include <stddef.h>
#include <linux/videodev2.h>
int main(void) {
  printf("%lx %lx %lx %zu %zu %zu %zu %zu %zu %zu %zu\n",
    (unsigned long)VIDIOC_QUERY_DV_TIMINGS, (unsigned long)VIDIOC_G_FMT,
    (unsigned long)VIDIOC_G_CTRL, offsetof(struct v4l2_dv_timings, bt),
    offsetof(struct v4l2_bt_timings, pixelclock), offsetof(struct v4l2_bt_timings, il_vbackporch),
    sizeof(struct v4l2_bt_timings), offsetof(struct v4l2_format, fmt.pix_mp),
    offsetof(struct v4l2_pix_format_mplane, plane_fmt),
    offsetof(struct v4l2_plane_pix_format, bytesperline),
    offsetof(struct v4l2_pix_format_mplane, num_planes));
  return 0; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            c_file, exe = os.path.join(tmp, "ioc.c"), os.path.join(tmp, "ioc")
            with open(c_file, "w") as f:
                f.write(source)
            subprocess.run(["gcc", "-o", exe, c_file], check=True, capture_output=True)
            out = subprocess.run([exe], check=True, capture_output=True, text=True).stdout.split()
        query, g_fmt, g_ctrl = (int(x, 16) for x in out[:3])
        bt_off, pclk_off, il_vbp_off, bt_size, pix_mp, plane_fmt, bpl, planes = map(int, out[3:])

        self.assertEqual(hdmi.VIDIOC_QUERY_DV_TIMINGS, query)
        self.assertEqual(hdmi.VIDIOC_G_FMT, g_fmt)
        self.assertEqual(hdmi.VIDIOC_G_CTRL, g_ctrl)

        # parse_dv_timings 从偏移 0 开始按「type + bt_timings 的前 13 个字段」解：
        # bt 必须紧跟在 type 后面，我们解的最后一个字段之后不能再有已解的字段。
        self.assertEqual(bt_off, 4)
        self.assertEqual(pclk_off, 16)
        self.assertEqual(hdmi._DV_TIMINGS.size, bt_off + il_vbp_off + 4)
        self.assertLessEqual(hdmi._DV_TIMINGS.size, bt_off + bt_size)
        # 传给驱动的缓冲区不比驱动自己的结构体小。
        self.assertGreaterEqual(192, bt_off + bt_size)

        self.assertEqual(hdmi._FMT_SIZE, 208)
        # parse_format_mplane 用到的字段偏移。
        self.assertEqual((pix_mp, plane_fmt, bpl, planes), (8, 20, 4, 180))

    def test_private_command_encoding(self):
        # _IOR('V', 192 + n, int) 和 _IOW('V', 192 + n, u8)
        self.assertEqual(hdmi._private(False, 0), 0x800456C0)
        self.assertEqual(hdmi._private(False, 11, 1), 0x800156CB)
        self.assertEqual(hdmi._private(True, 3), 0x400456C3)


class ParseTimings(unittest.TestCase):
    def test_1080p60(self):
        t = parse_dv_timings(dv_bytes())
        self.assertEqual((t.width, t.height, t.interlaced, t.pixelclock), (1920, 1080, False, 148_500_000))
        self.assertEqual((t.htotal, t.frame_lines), (2200, 1125))
        self.assertEqual(t.fps, 60)

    def test_59_94_is_not_rounded_to_60(self):
        t = parse_dv_timings(dv_bytes(pclk=148_500_000 // 1001 * 1000))
        self.assertAlmostEqual(float(t.fps), 60000 / 1001, delta=0.002)
        self.assertLess(abs(t.fps - 60), Fraction(1, 10))
        self.assertNotEqual(t.fps, 60)

    def test_other_modes(self):
        t4k = parse_dv_timings(dv_bytes(3840, 2160, pclk=297_000_000, hfp=176, hs=88, hbp=296,
                                        vfp=8, vs=10, vbp=72))
        self.assertEqual((t4k.htotal, t4k.frame_lines, t4k.fps), (4400, 2250, 30))
        t720 = parse_dv_timings(dv_bytes(1280, 720, pclk=74_250_000, hfp=110, hs=40, hbp=220,
                                         vfp=5, vs=5, vbp=20))
        self.assertEqual((t720.htotal, t720.frame_lines, t720.fps), (1650, 750, 60))

    def test_interlaced_counts_height_once(self):
        t = parse_dv_timings(dv_bytes(interlaced=1, pclk=74_250_000, vfp=2, vs=5, vbp=15, il=(2, 5, 15)))
        self.assertTrue(t.interlaced)
        self.assertEqual(t.frame_lines, 1124)
        # 两个场各有半行，V4L2 的消隐参数凑不出这 1 行，所以是 1124 行而不是 1125。
        self.assertAlmostEqual(float(t.fps), 30, delta=0.1)

    def test_zero_timing_is_no_signal(self):
        with self.assertRaises(NoSignal) as caught:
            parse_dv_timings(bytes(192))
        self.assertEqual(caught.exception.errno, errno.ENOLCK)

    def test_short_buffer_is_a_bug_not_no_signal(self):
        with self.assertRaises(ValueError):
            parse_dv_timings(bytes(10))

    def test_zero_totals_raise(self):
        t = Timing(0, 0, False, 148_500_000, 0, 0, 0, 0, 0, 0)
        with self.assertRaises(ValueError):
            _ = t.fps


class ParseFormat(unittest.TestCase):
    def test_bgr3(self):
        fmt = parse_format_mplane(fmt_bytes())
        self.assertEqual((fmt.fourcc, fmt.width, fmt.height, fmt.bytesperline, fmt.sizeimage),
                         ("BGR3", 1920, 1080, 5760, 6_220_800))

    def test_nv16(self):
        self.assertEqual(parse_format_mplane(fmt_bytes(fourcc=b"NV16", bpl=3840)).fourcc, "NV16")

    def test_short_buffer(self):
        with self.assertRaises(ValueError):
            parse_format_mplane(bytes(100))


class SignalInfoTests(unittest.TestCase):
    def test_supported_rgb(self):
        info = signal(color_space=7, color_range=2)
        self.assertEqual(info.gst_format, "BGR")
        self.assertTrue(info.is_rgb)
        self.assertFalse(info.rgb_limited)
        self.assertTrue(info.supported)
        self.assertEqual(info.problems, [])

    def test_limited_range(self):
        self.assertTrue(signal(color_space=7, color_range=1).rgb_limited)
        self.assertIsNone(signal(color_space=7).rgb_limited)      # 驱动没报范围

    def test_non_rgb_has_no_rgb_range(self):
        info = signal(fourcc="NV16", color_space=1, color_range=1)
        self.assertFalse(info.is_rgb)
        self.assertIsNone(info.rgb_limited)
        self.assertEqual(info.gst_format, "NV16")

    def test_interlaced_and_10bit_are_rejected(self):
        self.assertIn("隔行", signal(interlaced=True).problems[0])
        ten_bit = signal(fourcc="NV15")
        self.assertIsNone(ten_bit.gst_format)
        self.assertFalse(ten_bit.supported)

    def test_key_ignores_unrelated_fields(self):
        a = signal(audio_rate=48000)
        b = signal(audio_rate=44100, hdcp_encrypted=False, color_range=2)
        self.assertEqual(a.key, b.key)
        self.assertNotEqual(a.key, signal(timing=dict(height=2160)).key)
        self.assertNotEqual(a.key, signal(fourcc="NV16").key)


class MessagesAndEdid(unittest.TestCase):
    def test_describe_errno(self):
        self.assertIn("5V", hdmi.describe_errno(errno.ENOLINK))
        self.assertIn("锁定", hdmi.describe_errno(errno.ENOLCK))
        self.assertIn("No such", hdmi.describe_errno(errno.ENOENT))

    def test_fps_text(self):
        self.assertEqual(hdmi.fps_text(Fraction(60)), "60")
        self.assertEqual(hdmi.fps_text(Fraction(60000, 1001)), "59.94")
        self.assertEqual(hdmi.fps_text(Fraction(30000, 1001)), "29.97")

    def test_edid_validation_needs_sudo(self):
        for bad in (0, 4, -1):
            with self.assertRaises(ValueError):
                hdmi.set_edid(bad)

    @mock.patch("hdmi_capture.hdmi.os.geteuid", return_value=1000)
    @mock.patch("hdmi_capture.hdmi.subprocess.run")
    def test_edid_write_goes_through_sudo(self, run, _euid):
        hdmi.set_edid(2)
        run.assert_called_once_with(["sudo", "-n", "tee", hdmi.SYSFS_DIR + "/edid"],
                                    input=b"2\n", check=True, stdout=subprocess.DEVNULL)

    @mock.patch("hdmi_capture.hdmi.os.geteuid", return_value=0)
    @mock.patch("builtins.open", new_callable=mock.mock_open)
    def test_edid_write_as_root(self, _open, _euid):
        hdmi.set_edid(1)
        _open().write.assert_called_once_with(b"1\n")


class LiveDevice(unittest.TestCase):
    """对着真实设备走一遍无信号 / 有信号的查询路径。不要求接了信号源。"""

    def setUp(self):
        if not os.path.exists(hdmi.DEVICE):
            self.skipTest(f"没有 {hdmi.DEVICE}")

    def test_query_is_either_timing_or_no_signal(self):
        with hdmi.HdmiRx() as rx:
            self.assertIsInstance(rx.power_present(), bool)
            try:
                timing = rx.query_timing()
            except NoSignal as e:
                self.assertIsNotNone(e.errno)
            else:
                self.assertGreater(timing.width, 0)
                self.assertGreater(timing.fps, 0)

    def test_helpers_do_not_raise(self):
        with hdmi.HdmiRx() as rx:
            self.assertIsInstance(rx.audio_present(), bool)
            self.assertIsInstance(rx.audio_rate(), int)
            self.assertIn(rx.edid_version(), (None, 0, 1, 2, 3))
            value = rx.private(hdmi.CMD_GET_COLOR_SPACE)
            self.assertTrue(value is None or isinstance(value, int))


if __name__ == "__main__":
    unittest.main()
