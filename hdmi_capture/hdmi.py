"""与 RK3588 HDMI-RX 驱动（rk_hdmirx）打交道。

ioctl 号和结构体偏移取自本机内核头文件，不是凭记忆写的上游布局：
Rockchip 改过 /usr/include/linux/videodev2.h，``VIDIOC_QUERY_DV_TIMINGS``
的结构体是 132 字节而不是上游的 192（见 tests/test_hdmi.py 里的核对）。
"""
from __future__ import annotations

import errno
import fcntl
import os
import struct
import subprocess
from dataclasses import dataclass
from fractions import Fraction

DEVICE = "/dev/v4l/by-path/platform-fdee0000.hdmirx-controller-video-index0"
SYSFS_DIR = "/sys/class/hdmirx/hdmirx"
AUDIO_DEVICE = "hw:0,0"

VIDIOC_QUERY_DV_TIMINGS = 0x80845663
VIDIOC_G_FMT = 0xC0D05604
VIDIOC_G_CTRL = 0xC008561B
V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE = 9

CTRL_AUDIO_SAMPLING_RATE = 0x00981A80
CTRL_AUDIO_PRESENT = 0x00981A81
CTRL_POWER_PRESENT = 0x00A00964


def _private(write: bool, nr: int, size: int = 4) -> int:
    """驱动私有命令号：_IOR/_IOW('V', BASE_VIDIOC_PRIVATE + nr, size)。"""
    return ((1 if write else 2) << 30) | (size << 16) | (0x56 << 8) | (192 + nr)


CMD_GET_FPS = _private(False, 0)
CMD_GET_SIGNAL_STABLE = _private(False, 1)
CMD_GET_HDCP_STATUS = _private(False, 2)
CMD_GET_INPUT_MODE = _private(False, 8)
CMD_GET_COLOR_RANGE = _private(False, 9)
CMD_GET_COLOR_SPACE = _private(False, 10)
CMD_GET_SCAN_MODE = _private(False, 11, 1)
CMD_GET_HDCP_ENC = _private(False, 14, 1)
CMD_GET_EDID_VERSION = _private(False, 16)
CMD_GET_OUT_COLOR_RANGE = _private(False, 19)
CMD_GET_OUT_COLOR_SPACE = _private(False, 20)

# 驱动里的 enum hdmirx_color_space
COLOR_SPACE_RGB = 7
# 驱动里的 enum hdmirx_color_range
COLOR_RANGE_LIMITED = 1
COLOR_RANGE_FULL = 2

EDID_VERSIONS = {
    0: "自定义（用户写入）",
    1: "340M：首选 1080p60，最高 4K30，SDR",
    2: "600M：HDMI 2.0，最高 4K60，SDR",
    3: "HDR：4K60 + HDR（会让信号源输出 HDR，录制不建议）",
}

# V4L2 fourcc → GStreamer 格式名。只列 8-bit SDR 的；NV15/NV20 是 10-bit。
FOURCC_TO_GST = {"BGR3": "BGR", "NV12": "NV12", "NV16": "NV16", "NV24": "NV24"}

# 驱动里的 hdmirx_color_space[8]，由 HDMI AVI 信息帧的 C1_C0 决定。
COLOR_SPACES = {
    0: "xvYCC601", 1: "xvYCC709", 2: "sYCC601", 3: "Adobe YCC601",
    4: "Adobe RGB", 5: "BT.2020 YCC（恒亮度）", 6: "BT.2020 RGB / YCC", 7: "RGB",
}
# 其中 YUV 的几种对应到 GStreamer 的矩阵。
YUV_MATRIX = {0: "bt601", 1: "bt709", 2: "bt601", 3: "bt601", 5: "bt2020", 6: "bt2020"}


class NoSignal(Exception):
    """HDMI 口上没有可用信号。errno 区分「没插线」和「没锁定」。"""

    def __init__(self, err: int | None, what: str):
        super().__init__(what)
        self.errno = err


def describe_errno(err: int | None) -> str:
    if err == errno.ENOLINK:
        return "HDMI 口没有 5V：线没插，或信号源没开"
    if err == errno.ENOLCK:
        return "有信号源，但还没有锁定"
    return f"驱动返回 {os.strerror(err) if err else '未知错误'}"


def fps_text(fps: Fraction) -> str:
    """60 → "60"，60000/1001 → "59.94"。"""
    return f"{float(fps):.2f}".rstrip("0").rstrip(".")


@dataclass(frozen=True)
class Timing:
    width: int
    height: int
    interlaced: bool
    pixelclock: int
    hfrontporch: int
    hsync: int
    hbackporch: int
    vfrontporch: int
    vsync: int
    vbackporch: int
    il_vfrontporch: int = 0
    il_vsync: int = 0
    il_vbackporch: int = 0

    @property
    def htotal(self) -> int:
        return self.width + self.hfrontporch + self.hsync + self.hbackporch

    @property
    def frame_lines(self) -> int:
        """一整帧占用多少行。

        隔行时 height 已经是整帧的高度（1080i 就是 1080），两个场的消隐期
        分别由 v*/il_* 两组参数给出，不要把 height 再加一遍。
        """
        return (self.height + self.vfrontporch + self.vsync + self.vbackporch
                + self.il_vfrontporch + self.il_vsync + self.il_vbackporch)

    @property
    def fps(self) -> Fraction:
        """帧率 = 像素时钟 / (每行像素数 × 每帧行数)。

        这个驱动不支持 G_PARM 和枚举帧率，所以只能自己算。分母限制在 1001 以内，
        59.94 这类 1001 分数的帧率才不会被算成 60。
        """
        total = self.htotal * self.frame_lines
        if total == 0 or self.pixelclock == 0:
            raise ValueError("时序里 pixelclock 或总行数为 0")
        return Fraction(self.pixelclock, total).limit_denominator(1001)


@dataclass(frozen=True)
class FormatInfo:
    fourcc: str
    width: int
    height: int
    bytesperline: int
    sizeimage: int


@dataclass(frozen=True)
class SignalInfo:
    timing: Timing
    fourcc: str
    bytesperline: int = 0
    color_space: int | None = None
    color_range: int | None = None
    input_mode: int | None = None
    stable: bool | None = None
    audio_present: bool = False
    audio_rate: int = 0
    edid_version: int = 0
    hdcp_encrypted: bool | None = None

    @property
    def gst_format(self) -> str | None:
        return FOURCC_TO_GST.get(self.fourcc)

    @property
    def is_rgb(self) -> bool:
        return self.color_space == COLOR_SPACE_RGB or self.fourcc == "BGR3"

    @property
    def range_name(self) -> str | None:
        """信号的范围："full" 或 "limited"。驱动没报出（DEFAULT）时为 None。"""
        if self.color_range == COLOR_RANGE_FULL:
            return "full"
        if self.color_range == COLOR_RANGE_LIMITED:
            return "limited"
        return None

    @property
    def rgb_limited(self) -> bool | None:
        """RGB 信号是不是 limited 范围。不是 RGB 或驱动没报时为 None。"""
        if not self.is_rgb or self.range_name is None:
            return None
        return self.range_name == "limited"

    @property
    def colorimetry(self) -> str | None:
        """这路信号的 GStreamer colorimetry，判断不了时为 None。

        以驱动从 HDMI AVI 信息帧读到的为准。v4l2src 给出的那个标签信不得：
        实测 Switch 2 输出 BT.709 全范围的 YUV，v4l2src 标成了 BT.601 limited，
        编码器和容器都会照抄这个标签，录出来的文件就被标错了。
        """
        if self.color_space is None or self.gst_format is None:
            return None
        if self.is_rgb:
            if self.range_name == "full":
                return "sRGB"
            if self.range_name == "limited":
                return "bt709:ie61966-2-1:rgb:limited"
            return None
        matrix = YUV_MATRIX.get(self.color_space)
        if matrix is None:
            return None
        primaries = "bt2020" if matrix == "bt2020" else "bt709"
        text = f"{primaries}:{primaries}:{matrix}"
        if self.range_name == "full":
            text += ":full"         # limited 是 YUV 的默认值，不用写
        return text

    @property
    def key(self):
        """决定「信号有没有变」的最小信息。"""
        t = self.timing
        return (t.width, t.height, t.fps, self.fourcc)

    @property
    def problems(self) -> list[str]:
        out = []
        if self.timing.interlaced:
            out.append("隔行信号（如 1080i）不支持")
        if self.gst_format is None:
            out.append(f"像素格式 {self.fourcc} 不支持（10-bit / HDR）")
        return out

    @property
    def supported(self) -> bool:
        return not self.problems


# 驱动这个 ioctl 的结构体布局（Rockchip 版，见模块说明）：type，然后紧跟 bt_timings。
_DV_TIMINGS = struct.Struct("<5IQ9I")
# v4l2_format（208 字节）：type 在偏移 0，fmt.pix_mp 在偏移 8。
_FMT_SIZE = 208


def parse_dv_timings(buf: bytes) -> Timing:
    """解析 VIDIOC_QUERY_DV_TIMINGS 填好的缓冲区。"""
    if len(buf) < _DV_TIMINGS.size:
        raise ValueError(f"时序缓冲区太短：{len(buf)} < {_DV_TIMINGS.size}")
    (_type, width, height, interlaced, _pol, pclk, hfp, hsync, hbp, vfp, vsync,
     vbp, il_vfp, il_vsync, il_vbp) = _DV_TIMINGS.unpack_from(buf, 0)
    if width == 0 or height == 0 or pclk == 0:
        raise NoSignal(errno.ENOLCK, "驱动还没有有效的时序")
    return Timing(width=width, height=height, interlaced=bool(interlaced),
                  pixelclock=pclk, hfrontporch=hfp, hsync=hsync, hbackporch=hbp,
                  vfrontporch=vfp, vsync=vsync, vbackporch=vbp, il_vfrontporch=il_vfp,
                  il_vsync=il_vsync, il_vbackporch=il_vbp)


def parse_format_mplane(buf: bytes) -> FormatInfo:
    """解析 VIDIOC_G_FMT（multiplanar）填好的缓冲区。"""
    if len(buf) < _FMT_SIZE:
        raise ValueError(f"格式缓冲区太短：{len(buf)}")
    # pix_mp 的字段偏移（相对 pix_mp 起始）：width 0，height 4，pixelformat 8，
    # plane_fmt[0] 20（其中 bytesperline 在 +4），num_planes 180。
    width, height, fourcc, _field, _cs = struct.unpack_from("<5I", buf, 8)
    sizeimage, = struct.unpack_from("<I", buf, 8 + 20)
    bytesperline, = struct.unpack_from("<H", buf, 8 + 20 + 4)
    return FormatInfo(fourcc=struct.pack("<I", fourcc).decode("ascii", "replace"),
                      width=width, height=height, bytesperline=bytesperline,
                      sizeimage=sizeimage)


def read_sysfs(name: str, default: str | None = None) -> str | None:
    try:
        with open(os.path.join(SYSFS_DIR, name)) as f:
            return f.read().strip()
    except OSError:
        return default


def set_edid(version: int) -> None:
    """让板子对外呈现另一份 EDID（1=340M，2=600M，3=HDR）。

    sysfs 文件属于 root；驱动收到新值后会模拟一次拔插，让信号源重读 EDID。
    """
    if version not in (1, 2, 3):
        raise ValueError(f"EDID 版本只能是 1、2、3，收到 {version}")
    path = os.path.join(SYSFS_DIR, "edid")
    data = f"{version}\n".encode()
    if os.geteuid() == 0:
        with open(path, "wb") as f:
            f.write(data)
    else:
        subprocess.run(["sudo", "-n", "tee", path], input=data, check=True,
                       stdout=subprocess.DEVNULL)


class HdmiRx:
    """HDMI-RX 设备的一个文件描述符。

    录制时另开一个句柄来查询信号，是安全的：查询只读寄存器和驱动里的时序副本，
    不碰正在流式的那个句柄的队列。
    """

    def __init__(self, device: str = DEVICE):
        self.device = device
        self._fd = -1

    def _io(self) -> int:
        if self._fd < 0:
            self._fd = os.open(self.device, os.O_RDWR | os.O_NONBLOCK)
        return self._fd

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self) -> "HdmiRx":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def query_timing(self) -> Timing:
        buf = bytearray(192)
        try:
            fcntl.ioctl(self._io(), VIDIOC_QUERY_DV_TIMINGS, buf, True)
        except OSError as e:
            raise NoSignal(e.errno, describe_errno(e.errno)) from None
        return parse_dv_timings(bytes(buf))

    def get_format(self) -> FormatInfo:
        buf = bytearray(_FMT_SIZE)
        struct.pack_into("<I", buf, 0, V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
        fcntl.ioctl(self._io(), VIDIOC_G_FMT, buf, True)
        return parse_format_mplane(bytes(buf))

    def get_ctrl(self, cid: int) -> int:
        buf = bytearray(struct.pack("<II", cid, 0))
        fcntl.ioctl(self._io(), VIDIOC_G_CTRL, buf, True)
        return struct.unpack_from("<II", buf, 0)[1]

    def private(self, cmd: int, size: int = 4) -> int | None:
        """驱动私有查询。内核不认识这个命令时返回 None，不抛异常。"""
        buf = bytearray(size)
        try:
            fcntl.ioctl(self._io(), cmd, buf, True)
        except OSError:
            return None
        return int.from_bytes(buf, "little")

    def power_present(self) -> bool:
        try:
            return bool(self.get_ctrl(CTRL_POWER_PRESENT) & 1)
        except OSError:
            return False

    def audio_present(self) -> bool:
        try:
            return bool(self.get_ctrl(CTRL_AUDIO_PRESENT))
        except OSError:
            return False

    def audio_rate(self) -> int:
        v = read_sysfs("audio_rate")
        if v is not None and v.isdigit():
            return int(v)
        try:
            return self.get_ctrl(CTRL_AUDIO_SAMPLING_RATE)
        except OSError:
            return 0

    def edid_version(self) -> int | None:
        v = read_sysfs("edid")
        return int(v) if v is not None and v.isdigit() else None

    def probe(self) -> SignalInfo:
        """读一遍完整的信号信息。没有信号时抛 NoSignal。"""
        t = self.query_timing()
        try:
            fmt = self.get_format()
        except OSError:
            fmt = FormatInfo(fourcc="BGR3", width=t.width, height=t.height,
                             bytesperline=t.width * 3, sizeimage=0)
        hdcp = self.private(CMD_GET_HDCP_ENC, 1)
        edid = self.edid_version()
        return SignalInfo(
            timing=t,
            fourcc=fmt.fourcc,
            bytesperline=fmt.bytesperline,
            color_space=self.private(CMD_GET_COLOR_SPACE),
            color_range=self.private(CMD_GET_COLOR_RANGE),
            input_mode=self.private(CMD_GET_INPUT_MODE),
            stable=(None if (s := self.private(CMD_GET_SIGNAL_STABLE)) is None
                    else bool(s)),
            audio_present=self.audio_present(),
            audio_rate=self.audio_rate(),
            edid_version=edid if edid is not None else 0,
            hdcp_encrypted=None if hdcp is None else bool(hdcp),
        )
