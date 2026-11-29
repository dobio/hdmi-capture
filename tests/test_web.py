"""web.py：进程识别、参数校验、安全检查、录像文件管理，外加用桩进程跑通的整套流程。

最后一组经管家起真实的 hdmi-capture record --test-source，需要 MPP 编码器；
设 HDMI_CAPTURE_SKIP_HW=1 可跳过。网页服务起在临时端口上，回环抽头用 59009
（服务用 59000，test_relay 用 59077），所以和正在跑的网页服务互不影响。
"""
import ast
import glob
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import gi  # noqa: E402

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

Gst.init(None)     # 下面的装饰器在导入时就要查编码器工厂；单独跑这个文件时没有别人初始化过

from hdmi_capture import cli, web  # noqa: E402
from hdmi_capture.recorder import STATUS_PREFIX, file_mib  # noqa: E402

TOOL = os.path.join(ROOT, "hdmi-capture")
REAL_TAP = 59009       # 不用默认端口，免得和正在跑的录制 / 推流撞上
STUB_OUTPUT_ENV = "STUB_OUTPUT"

# 录制 / 推流进程的替身：定时打一行机器可读的状态；第一次 SIGINT 后收尾、退出 0，
# 第二次退出 130（和真的录制进程一样）。STUB_MODE=stall 时第一次信号后卡在收尾上，
# STUB_MODE=ignore 时根本不理 SIGINT。
STUB = r'''
import json, os, signal, sys, time

mode = os.environ.get("STUB_MODE", "normal")
tap_only = "--tap-only" in sys.argv[1:]
seen = [0]
state = ["recording"]


def report(current):
    # 和真的录制进程一样：这一段开了之后，录制中和收尾中报的都是它，收尾中标成已结束。
    segment = {"output": None if tap_only else os.environ["STUB_OUTPUT"],
               "template": False, "closed": current != "recording",
               "audio": True, "width": 1920, "height": 1080, "fps": 60.0,
               "encoder": "mpph264enc", "elapsed_s": 1.0, "frames_in": 60,
               "frames_out": 59, "bytes": 1000000, "file_bytes": 1000, "audio_dropped": 0}
    print("@@status " + json.dumps({"v": 1, "pid": os.getpid(), "time": time.time(), "state": current,
                                    "signals": seen[0], "waiting": None, "candidate": None,
                                    "segment": segment, "audio_broken": False}), flush=True)


def on_signal(signum, frame):
    seen[0] += 1
    print("stub: signal %d" % seen[0], flush=True)
    if seen[0] >= 2:
        sys.exit(130)
    if mode == "stall":
        state[0] = "finalizing"      # 收尾卡住，要等第二次信号
        return
    report("finalizing")
    time.sleep(0.3)
    sys.exit(0)


signal.signal(signal.SIGINT, signal.SIG_IGN if mode == "ignore" else on_signal)
print("stub: hello", flush=True)
while True:
    report(state[0])
    time.sleep(0.2)
'''

# 「终端里手动起的」进程：收到 SIGINT / SIGTERM 就退出 0；打一行 ready 表示信号处理器装好了。
STRANGER = r'''
import signal, sys, time
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
print("ready", flush=True)
while True:
    time.sleep(0.1)
'''

STUB_PREFIX = [sys.executable, "-u", "-c", STUB]


def wait_until(condition, timeout=10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def human_lines(text: str) -> list[str]:
    """人读的日志行：去掉时间戳和具体数字，两次录制之间才比得了。"""
    out = []
    for line in text.splitlines():
        if line.startswith("["):
            out.append(re.sub(r"\d+", "N", re.sub(r"^\[\d\d:\d\d:\d\d\] ", "", line)))
    return out


# ---------------------------------------------------------------- 纯函数

class Classify(unittest.TestCase):
    def test_entry_script_and_module_forms(self):
        for argv, kind in ((["/usr/bin/python3", "./hdmi-capture", "record", "--json-status"], "record"),
                           (["python3", TOOL, "record", "--tap-only"], "capture"),
                           (["python3", "-m", "hdmi_capture", "stream", "--to", "srt://"], "stream"),
                           (["python3.13", TOOL, "record"], "record")):
            self.assertEqual(web.classify(argv), kind, argv)

    def test_other_commands_and_processes_are_not_matched(self):
        for argv in (["/usr/bin/python3", TOOL, "web"], ["python3", "-m", "hdmi_capture", "status"],
                     ["vim", "hdmi-capture/hdmi_capture/recorder.py"], ["tail", "-f", TOOL + ".log"],
                     ["python3", "-m", "unittest", "discover", "-s", "tests"],
                     ["hdmi-capture", "record"], []):
            self.assertIsNone(web.classify(argv), argv)

    def test_renamed_link_to_the_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = os.path.join(tmp, "cap")
            os.symlink(TOOL, link)
            self.assertEqual(web.classify(["python3", link, "record"]), "record")

    def test_start_time_identifies_a_process(self):
        self.assertEqual(web.start_time(os.getpid()), web.start_time(os.getpid()))
        self.assertIsNone(web.start_time(2**22 + 1))

    def test_this_test_run_is_not_a_capture_process(self):
        self.assertFalse([p for p in web.find_capture_processes() if p["pid"] == os.getpid()])


class HostAllowed(unittest.TestCase):
    def test_local_names_pass(self):
        for host in ("192.168.31.34:8080", "localhost:8080", "ATK-DLRK3588:8080", "board.local",
                     "nas.lan:9000", "[::1]:8080", "127.0.0.1"):
            self.assertTrue(web.host_allowed(host), host)

    def test_public_and_malformed_names_fail(self):
        for host in ("evil.com", "evil.com:8080", "a.b", "x.evil.local.evil.com", "host:abc",
                     "", "a b", "evil.com@192.168.31.34"):
            self.assertFalse(web.host_allowed(host), host)


class ServiceUrls(unittest.TestCase):
    def test_explicit_bind(self):
        self.assertEqual(web.service_urls("192.168.31.34", 9000), ["http://192.168.31.34:9000"])

    def test_all_interfaces(self):
        urls = web.service_urls("0.0.0.0", 8080)
        self.assertIn("http://localhost:8080", urls)
        self.assertEqual(len(urls), len(set(urls)))
        for url in urls:
            self.assertTrue(url.startswith("http://") and url.endswith(":8080"), url)
            self.assertNotIn("127.0.0.1", url)
        for ip in web.interface_ips():
            socket.inet_aton(ip)           # 都是这个板子上真实的 IPv4 地址


class ValidateRecord(unittest.TestCase):
    def test_defaults(self):
        args = web.validate_record({}, ["/videos"])
        self.assertEqual(args, {"out_dir": "/videos", "prefix": "capture", "container": "mp4",
                                "video": "h264", "audio": True, "bitrate": None, "duration": None,
                                "segment_min": None})

    def test_numbers(self):
        args = web.validate_record({"prefix": "switch2", "duration": 600, "segment_min": "30",
                                    "container": "mkv", "video": "hevc", "audio": False, "bitrate": 40},
                                   ["/videos"])
        self.assertEqual((args["duration"], args["segment_min"], args["bitrate"]), (600, 30.0, 40.0))
        self.assertEqual((args["container"], args["video"], args["audio"]), ("mkv", "hevc", False))

    def test_rejects(self):
        bad = ({"out_dir": "/etc"}, {"out_dir": "/videos/../etc"}, {"prefix": "a/b"}, {"prefix": ".."},
               {"prefix": ""}, {"prefix": ["x"]}, {"prefix": "x" * 65}, {"duration": 0}, {"duration": "abc"},
               {"duration": float("nan")}, {"segment_min": -1}, {"bitrate": 1000}, {"container": "avi"},
               {"video": "vp9"}, [1, 2])
        for body in bad:
            with self.subTest(body=body), self.assertRaises(web.ApiError) as caught:
                web.validate_record(body, ["/videos"])
            self.assertEqual(caught.exception.code, 400)

    def test_argv_matches_the_real_cli(self):
        """拼出来的参数真的能被 record 的解析器接受，值也对得上。"""
        args = web.validate_record({"prefix": "switch2", "duration": 600, "segment_min": 30,
                                    "container": "mkv", "video": "hevc", "audio": False, "bitrate": 40},
                                   ["/videos"])
        parsed = cli.build_parser().parse_args(web.record_argv(args, REAL_TAP, test_source=True))
        self.assertEqual(parsed.command, "record")
        self.assertTrue(parsed.json_status)
        self.assertEqual((parsed.out_dir, parsed.prefix, parsed.container, parsed.video),
                         ("/videos", "switch2", "mkv", "hevc"))
        self.assertEqual((parsed.duration, parsed.segment_min, parsed.bitrate), (600, 30, 40))
        self.assertEqual((parsed.no_audio, parsed.tap_port, parsed.test_source), (True, REAL_TAP, True))
        plain = cli.build_parser().parse_args(web.record_argv(args, REAL_TAP))
        self.assertFalse(plain.test_source)
        self.assertEqual((plain.no_audio, plain.duration, plain.segment_min, plain.bitrate), (True, 600, 30, 40))
        minimal = cli.build_parser().parse_args(web.record_argv(web.validate_record({}, ["/videos"]), REAL_TAP))
        self.assertEqual((minimal.no_audio, minimal.duration, minimal.segment_min, minimal.bitrate),
                         (False, None, 0.0, None))        # segment_min 的默认值就是命令行自己的默认值


class NoShadowing(unittest.TestCase):
    def test_no_instance_attribute_hides_a_method(self):
        """self.x = … 把同名的方法 x() 盖掉，只有调用到时才炸（网页服务初稿里连犯两次）。"""
        problems = []
        for path in sorted(glob.glob(os.path.join(ROOT, "hdmi_capture", "*.py"))):
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
                methods = {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
                assigned = {}
                for node in ast.walk(cls):
                    targets = node.targets if isinstance(node, ast.Assign) else (
                        [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign)) else [])
                    for target in targets:
                        for part in ast.walk(target):
                            if isinstance(part, ast.Attribute) and isinstance(part.value, ast.Name) \
                                    and part.value.id == "self":
                                assigned.setdefault(part.attr, node.lineno)
                for name in sorted(methods & set(assigned)):
                    problems.append(f"{os.path.basename(path)}:{cls.name}.self.{name}（第 {assigned[name]} 行）")
        self.assertEqual(problems, [])


class Announce(unittest.TestCase):
    """开机自启时服务比 DHCP 先起来：第一次报的地址只有 localhost，拿到网卡地址后要再报一次。"""

    def setUp(self):
        WebCase.quiet(self)
        self.manager = web.Manager(["/tmp"])

    def lines(self):
        return [entry[2] for entry in self.manager.logs_since(0)]

    def test_reports_again_when_the_network_comes_up(self):
        only_local = ["http://localhost:8080"]
        online = ["http://192.168.31.34:8080", "http://192.168.31.33:8080", "http://localhost:8080"]
        with mock.patch.object(web, "service_urls", side_effect=[only_local, only_local, online]), \
                mock.patch.object(web, "ANNOUNCE_INTERVAL", 0.01):
            web.announce(self.manager, "0.0.0.0", 8080)
            self.assertEqual(self.lines(), ["网页控制：http://localhost:8080（网卡还没有地址，拿到后会再报一次）"])
            self.assertTrue(wait_until(lambda: len(self.lines()) == 2, 5))
        self.assertEqual(self.lines()[1], "网卡拿到地址了，网页控制：" + "  ".join(online))

    def test_one_report_is_enough_when_the_address_is_already_known(self):
        online = ["http://192.168.31.34:8080", "http://localhost:8080"]
        with mock.patch.object(web, "service_urls", return_value=online) as urls:
            web.announce(self.manager, "0.0.0.0", 8080)
            time.sleep(0.05)
        self.assertEqual(urls.call_count, 1)
        self.assertEqual(self.lines(), ["网页控制：" + "  ".join(online)])

    def test_bound_to_one_address_there_is_nothing_to_wait_for(self):
        with mock.patch.object(web, "service_urls", return_value=["http://127.0.0.1:9000"]) as urls:
            web.announce(self.manager, "127.0.0.1", 9000)
            time.sleep(0.05)
        self.assertEqual((urls.call_count, self.lines()), (1, ["网页控制：http://127.0.0.1:9000"]))

    def test_gives_up_after_a_while(self):
        only_local = ["http://localhost:8080"]
        with mock.patch.object(web, "service_urls", return_value=only_local), \
                mock.patch.object(web, "ANNOUNCE_SECONDS", 0.05), mock.patch.object(web, "ANNOUNCE_INTERVAL", 0.01):
            web.announce(self.manager, "0.0.0.0", 8080)
            self.assertTrue(wait_until(lambda: not [t for t in threading.enumerate() if t.name == "announce"], 5))
        self.assertEqual(len(self.lines()), 1, "一直拿不到地址就不再重复报")


class Helpers(unittest.TestCase):
    def test_exit_text(self):
        self.assertEqual(web.exit_text(0), "已停止")
        for code, word in ((2, "磁盘"), (3, "放弃"), (4, "关不掉"), (130, "强制"), (-9, "KILL"), (7, "退出码 7")):
            self.assertIn(word, web.exit_text(code))

    def test_active_paths_matches_file_mib(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, size in (("seg_000.mp4", 1), ("seg_001.mp4", 2), ("seg_002.mp4", 4)):
                with open(os.path.join(tmp, name), "wb") as f:
                    f.write(b"\0" * size)
            template = os.path.join(tmp, "seg_%03d.mp4")
            self.assertEqual(len(web.active_paths(template)), 3)
            self.assertEqual(sum(os.path.getsize(p) for p in web.active_paths(template)),
                             file_mib(template) * 2**20, "和录制程序算大小用的是同一个模板")
            self.assertEqual(web.active_paths(os.path.join(tmp, "one.mp4")), {os.path.join(tmp, "one.mp4")})

    def test_board_ip_from_the_host_header(self):
        self.assertEqual(web.Manager._board_ip("192.168.31.34:8080"), "192.168.31.34")
        self.assertEqual(web.Manager._board_ip("[::1]:8080"), "::1")
        self.assertIn(web.Manager._board_ip("board.local:8080"), (web.primary_ip(), "<板子IP>"))

    def test_normalize_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, real = os.path.join(tmp, "link"), os.path.join(tmp, "real")
            os.mkdir(real)
            os.symlink(real, link)
            self.assertEqual(web.normalize_dirs([link, real + "/", real]), [real])
        # 现在不存在的目录也留下：移动硬盘可能还没插上，不能因此让服务起不来。
        self.assertEqual(web.normalize_dirs(["/nonexistent/hdd2", real]), ["/nonexistent/hdd2", real])

    def test_check_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(web.check_dir(tmp), "普通目录")
            self.assertIsNone(web.check_dir("/tmp"), "挂载点（tmpfs）")
            self.assertIn("不存在", web.check_dir(os.path.join(tmp, "gone")))
        self.assertFalse(web.is_removable_path("/home/rockchip/Videos"))
        self.assertTrue(web.is_removable_path("/media/rockchip/hdd2"))

    def test_removable_path_has_to_be_a_mount(self):
        """移动硬盘的挂载点只剩系统盘上的一个空目录时（盘拔了），不能当成可用：
        照常往里录就会把系统盘写满。"""
        with tempfile.TemporaryDirectory() as tmp:
            stale = os.path.join(tmp, "media", "hdd2")
            os.makedirs(stale)
            with mock.patch.object(web, "REMOVABLE_ROOTS", (os.path.join(tmp, "media") + "/",)):
                self.assertIn("没有挂载", web.check_dir(stale))
                self.assertIn("不存在", web.check_dir(os.path.join(stale, "x")))
                self.assertIsNone(web.check_dir("/tmp"), "真的挂载点不受影响")


# ---------------------------------------------------------------- 录像文件

class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hdmi-web-files-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        WebCase.quiet(self)
        self.manager = web.Manager(web.normalize_dirs([self.tmp]))
        for name, mtime in (("a.mp4", 1_000_000_000), ("c.TS", 1_500_000_000), ("b.mkv", 2_000_000_000)):
            with open(os.path.join(self.tmp, name), "wb") as f:
                f.write(b"\0" * 16)
            os.utime(os.path.join(self.tmp, name), (mtime, mtime))
        with open(os.path.join(self.tmp, "note.txt"), "wb") as f:
            f.write(b"\0" * 16)
        os.symlink("/etc/hostname", os.path.join(self.tmp, "link.mp4"))
        os.mkdir(os.path.join(self.tmp, "dir.mp4"))
        self.a = os.path.join(self.tmp, "a.mp4")

    def listed(self):
        return {f["name"]: f for f in self.manager.list_files(self.tmp)["files"]}

    def test_lists_only_regular_video_files_newest_first(self):
        files = self.manager.list_files(self.tmp)["files"]
        self.assertEqual([f["name"] for f in files], ["b.mkv", "c.TS", "a.mp4"])
        self.assertEqual([f["mtime"] for f in files], [2_000_000_000, 1_500_000_000, 1_000_000_000])
        self.assertTrue(all(f["size"] == 16 and f["recording"] is False for f in files))

    def test_download(self):
        fd, st, name = self.manager.open_file(self.tmp, "a.mp4")
        try:
            self.assertEqual((name, os.read(fd, 100)), ("a.mp4", b"\0" * 16))
        finally:
            os.close(fd)
        for bad in ("missing.mp4", "link.mp4", "dir.mp4"):
            with self.subTest(name=bad), self.assertRaises(web.ApiError) as caught:
                self.manager.open_file(self.tmp, bad)
            self.assertIn(caught.exception.code, (400, 404))

    def test_delete(self):
        self.assertEqual(self.manager.delete_file(self.tmp, "a.mp4"), {"ok": True})
        self.assertFalse(os.path.exists(self.a))
        for bad, code in (("missing.mp4", 404), ("../a.mp4", 400), ("link.mp4", 400), ("dir.mp4", 400),
                          ("note.txt", 400), (None, 400)):
            with self.subTest(name=bad), self.assertRaises(web.ApiError) as caught:
                self.manager.delete_file(self.tmp, bad)
            self.assertEqual(caught.exception.code, code)
        self.assertTrue(os.path.exists("/etc/hostname"), "符号链接指向的文件不能被删掉")

    def test_dir_must_be_allowed(self):
        for call in (lambda: self.manager.list_files(self.tmp + "/.."),
                     lambda: self.manager.open_file("/etc", "hostname"),
                     lambda: self.manager.delete_file("/etc", "hostname")):
            with self.assertRaises(web.ApiError) as caught:
                call()
            self.assertEqual(caught.exception.code, 400)

    def test_the_file_being_recorded_is_protected(self):
        self.manager.record = SimpleNamespace(alive=True, status={"segment": {"output": self.a}})
        self.assertTrue(self.listed()["a.mp4"]["recording"])
        with self.assertRaises(web.ApiError) as caught:
            self.manager.delete_file(self.tmp, "a.mp4")
        self.assertEqual((caught.exception.code, caught.exception.message), (409, "这个文件正在录制，不能删"))
        self.assertEqual(self.manager.delete_file(self.tmp, "b.mkv"), {"ok": True})

    def test_every_file_of_a_split_recording_is_protected(self):
        takes = []
        for name in ("take_000.mp4", "take_001.mp4"):
            takes.append(os.path.join(self.tmp, name))
            with open(takes[-1], "wb") as f:
                f.write(b"\0")
        template = os.path.join(self.tmp, "take_%03d.mp4")
        self.manager.record = SimpleNamespace(alive=True, status={"segment": {"output": template}})
        self.assertEqual(sorted(n for n, f in self.listed().items() if f["recording"]), ["take_000.mp4", "take_001.mp4"])
        for name in ("take_000.mp4", "take_001.mp4"):
            with self.assertRaises(web.ApiError):
                self.manager.delete_file(self.tmp, name)
        self.manager.record = SimpleNamespace(alive=False, status={"segment": {"output": template}})
        self.assertEqual(self.manager.delete_file(self.tmp, "take_001.mp4"), {"ok": True}, "录完了就能删")


# ---------------------------------------------------------------- 起一个真实的网页服务

class WebCase(unittest.TestCase):
    """跑在临时端口上的真实网页服务，子进程换成桩（不碰硬件）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hdmi-web-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.quiet()          # 管家会把子进程的日志转打到 stdout（平时是进 journal），别刷测试输出
        env = mock.patch.dict(os.environ, {STUB_OUTPUT_ENV: os.path.join(self.tmp, "stub_1080p60.mp4")})
        env.start()
        self.addCleanup(env.stop)
        self.manager = web.Manager(web.normalize_dirs([self.tmp]), tap_port=REAL_TAP, test_source=True,
                                   prefix=STUB_PREFIX)
        self.server = web.Server(("127.0.0.1", 0), self.manager)
        self.addCleanup(self.close)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def quiet(self):
        printer = mock.patch("builtins.print")
        printer.start()
        self.addCleanup(printer.stop)

    def close(self):
        self.manager.kill_all_now()
        for child in (self.manager.relay, self.manager.capture, self.manager.record):
            if child is not None:
                child.wait(5)
        self.server.shutdown()
        self.server.server_close()

    def call(self, method, path, body=None, headers=None, raw=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        head, data = {}, None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            head["Content-Type"] = "application/json"
        head.update(headers or {})
        try:
            conn.request(method, path, body=data, headers=head)
            response = conn.getresponse()
            payload = response.read()
            parsed = payload if raw else (json.loads(payload) if payload else {})
            return response.status, parsed, dict(response.getheaders())
        finally:
            conn.close()

    def status(self):
        code, payload, _headers = self.call("GET", "/api/status")
        self.assertEqual(code, 200)
        return payload

    def settled(self):
        """等后台把目录的状态问出来之后的状态。"""
        self.assertTrue(wait_until(lambda: isinstance(self.status()["free_gb"][self.tmp], float), 5))
        return self.status()

    def start(self, mode="normal") -> int:
        """经接口开始录制，等到桩报出「录制中」，返回它的进程号。"""
        with mock.patch.dict(os.environ, {"STUB_MODE": mode}):
            code, payload, _headers = self.call("POST", "/api/record/start", {})
        self.assertEqual(code, 200, payload)
        self.assertTrue(wait_until(lambda: (self.manager.record and self.manager.record.status or {}).get("state")
                                   == "recording"), self.manager.logs_since(0))
        return payload["pid"]

    def start_stream(self, body, **headers):
        """经接口开始推流。等桩报出状态（说明它的信号处理器装好了）再返回，免得
        停止信号抢在它启动完成之前到。"""
        with mock.patch.dict(os.environ, {"STUB_MODE": "normal"}):
            code, payload, _headers = self.call("POST", "/api/stream/start", body, headers=headers)
        self.assertEqual(code, 200, payload)
        relay = self.manager.relay
        self.assertTrue(wait_until(lambda: relay is not None and (relay.status or {}).get("state") == "recording"),
                        self.log_text())
        return payload

    def log_text(self) -> str:
        return "\n".join(entry[2] for entry in self.manager.logs_since(0))


class Pages(WebCase):
    def test_static_pages(self):
        for path, ctype in (("/", "text/html"), ("/app.js", "text/javascript"), ("/style.css", "text/css")):
            code, body, headers = self.call("GET", path, raw=True)
            self.assertEqual(code, 200, path)
            self.assertTrue(headers["Content-Type"].startswith(ctype), path)
            self.assertEqual((int(headers["Content-Length"]), headers["Cache-Control"]), (len(body), "no-cache"))
            self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn(b"<title>HDMI ", self.call("GET", "/", raw=True)[1])
        for path in ("/hdmi_capture/web.py", "/.gitignore", "/../hdmi_capture/recorder.py", "/api/nothing"):
            self.assertEqual(self.call("GET", path)[0], 404, path)

    def test_status_shape_when_idle(self):
        status = self.status()
        self.assertEqual(set(status), {"record", "last", "stream", "signal", "temp_c", "free_gb", "dir_problems",
                                       "alerts", "version", "logs"})
        self.assertEqual(status["record"]["phase"], "idle")
        self.assertEqual((status["record"]["pid"], status["record"]["segment"], status["last"]), (None, None, None))
        self.assertEqual((status["record"]["stop_requested"], status["record"]["can_force"]), (False, False))
        self.assertEqual(status["stream"], {"running": False})
        self.assertEqual(list(status["free_gb"]), [self.tmp])
        self.assertIsNone(status["free_gb"][self.tmp], "剩余空间由后台线程去问，第一次拿到的是空")
        status = self.settled()
        self.assertIsInstance(status["free_gb"][self.tmp], float)
        self.assertEqual(status["dir_problems"], {})
        self.assertTrue(status["signal"]["present"] and status["signal"]["test"])
        config = self.call("GET", "/api/config")[1]
        self.assertEqual(config["dirs"], [{"path": self.tmp, "free_gb": status["free_gb"][self.tmp], "problem": None}])
        self.assertEqual(config["defaults"]["out_dir"], self.tmp)
        headers = self.call("GET", "/api/status")[2]
        self.assertEqual((headers["Cache-Control"], headers["Content-Type"]), ("no-store", "application/json; charset=utf-8"))

    def test_signal_probe_reports_why_there_is_no_signal(self):
        self.manager.test_source = False
        with mock.patch.object(web, "HdmiRx") as rx, mock.patch.object(web, "DEVICE", "/dev/null"):
            rx.return_value.probe.side_effect = web.NoSignal(67, "HDMI 口没有 5V：线没插，或信号源没开")
            signal = self.status()["signal"]
            self.assertEqual((signal["present"], signal["errno"]), (False, 67))
            self.assertIn("5V", signal["reason"])
            self.assertEqual(self.status()["signal"], signal, "一秒之内不重复探测")
            rx.return_value.probe.assert_called_once()
            self.manager._probe_cache, self.manager._rx = (None, 0.0), None
            rx.side_effect = OSError("没有这个设备")
            signal = self.status()["signal"]
        self.assertEqual(signal["present"], False)
        self.assertIn("读不到", signal["reason"])

    def test_logs_are_delivered_once(self):
        self.manager.log("web", "第一行")
        self.manager.log("record", "[12:00:00] 第二行")
        first = self.status()["logs"]
        self.assertEqual(first, [[first[0][0], "web", "第一行"], [first[0][0] + 1, "record", "[12:00:00] 第二行"]])
        self.assertEqual(self.call("GET", f"/api/status?since={first[-1][0]}")[1]["logs"], [])
        self.assertEqual(self.call("GET", "/api/status?since={}".format(first[0][0]))[1]["logs"], first[1:])
        self.assertEqual(self.call("GET", "/api/status?since=notanumber")[1]["logs"], first)


class RemovableDirs(unittest.TestCase):
    """移动硬盘做录像目录：它可能没插、没挂载，或者写着写着掉线。"""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="hdmi-web-dirs-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        WebCase.quiet(self)
        self.tmp = tmp
        self.missing = os.path.join(tmp, "media", "hdd2")       # 路径根本不存在
        self.manager = web.Manager(web.normalize_dirs([tmp, self.missing]), prefix=STUB_PREFIX)
        self.assertTrue(wait_until(lambda: self.manager.status()["free_gb"][tmp] is not None, 5))

    def test_missing_dir_is_reported_and_the_service_keeps_working(self):
        status = self.manager.status()
        self.assertIsInstance(status["free_gb"][self.tmp], float)
        self.assertIsNone(status["free_gb"][self.missing])
        self.assertIn("不存在", status["dir_problems"][self.missing])
        self.assertNotIn(self.tmp, status["dir_problems"])
        self.assertEqual([d["path"] for d in self.manager.config()["dirs"]], [self.tmp, self.missing])

    def test_recording_into_a_missing_dir_is_refused(self):
        """录制程序见到不存在的目录会自己建一个——建在系统盘上。所以开录之前就得拒绝。"""
        with mock.patch.object(web.Child, "start", side_effect=AssertionError("不应该起子进程")):
            with self.assertRaises(web.ApiError) as caught:
                self.manager.start_record({"out_dir": self.missing})
        self.assertEqual(caught.exception.code, 409)
        self.assertIn(f"现在不能录到 {self.missing}", caught.exception.message)
        self.assertIn("不存在", caught.exception.message)
        self.assertFalse(os.path.exists(os.path.dirname(self.missing)), "没有替用户建目录")

    def stale(self):
        stale = os.path.join(self.tmp, "media", "hdd2")
        os.makedirs(stale)
        self.addCleanup(shutil.rmtree, stale, ignore_errors=True)
        return stale, os.path.join(self.tmp, "media") + "/"

    def test_unmounted_removable_dir_is_refused(self):
        stale, roots = self.stale()
        manager = web.Manager([stale], prefix=STUB_PREFIX)
        with mock.patch.object(web, "REMOVABLE_ROOTS", (roots,)), \
                mock.patch.object(web.Child, "start", side_effect=AssertionError("不应该起子进程")):
            with self.assertRaises(web.ApiError) as caught:
                manager.start_record({"out_dir": stale})
            self.assertEqual((caught.exception.code, "没有挂载" in caught.exception.message), (409, True))
            for call in (lambda: manager.list_files(stale), lambda: manager.open_file(stale, "a.mp4"),
                         lambda: manager.delete_file(stale, "a.mp4")):
                with self.assertRaises(web.ApiError) as caught:
                    call()
                self.assertEqual((caught.exception.code, "不可用" in caught.exception.message), (409, True))
        self.assertIsNone(manager.record)

    def test_status_never_waits_for_a_hung_disk(self):
        """盘掉线时 statfs 会卡住：状态接口要立刻返回，同一个目录也不能越积越多线程；
        开录之前等一小会儿，等不到就拒绝。"""
        released = threading.Event()
        asked = []
        real = web.dir_free_gb

        def hung(path):
            asked.append(path)                 # 模拟掉线的移动硬盘：statfs 卡住不放
            released.wait(20)
            return real(path)

        with mock.patch.object(web, "dir_free_gb", hung):
            self.manager.dirs = web.DirProbe(self.manager.allow_dirs, ttl=0)      # 每次都想过期重问
            started = time.monotonic()
            for _ in range(8):
                self.manager.status()
            self.assertLess(time.monotonic() - started, 1.0, "状态接口跟着磁盘卡住了")
            self.assertEqual(asked.count(self.tmp), 1, "上一个还没回来，不再为同一个目录起线程")
            with mock.patch.object(web, "DIR_TIMEOUT", 0.3), \
                    mock.patch.object(web.Child, "start", side_effect=AssertionError("不应该起子进程")):
                with self.assertRaises(web.ApiError) as caught:
                    self.manager.start_record({})
            self.assertEqual((caught.exception.code, "没有响应" in caught.exception.message), (409, True))
            released.set()
        self.assertTrue(wait_until(lambda: self.manager.status()["free_gb"][self.tmp] is not None, 5), "盘回来了就恢复")

    def recording_dir(self):
        """一个「挂在移动硬盘上」的目录：在（测试专用的）挂载根目录下面。"""
        rec = os.path.join(self.tmp, "media", "rec")
        os.makedirs(rec, exist_ok=True)
        return rec, (os.path.join(self.tmp, "media") + "/",)

    def test_data_is_synced_after_recording_to_a_removable_disk(self):
        rec, roots = self.recording_dir()
        with mock.patch.object(web.os, "sync") as sync, mock.patch.object(web, "REMOVABLE_ROOTS", roots):
            self.manager._flush_recording(rec)
            self.assertTrue(wait_until(lambda: sync.called, 5))
            self.assertTrue(wait_until(lambda: "sync 到硬盘上" in self.manager.logs_since(0)[-1][2], 5))
            self.assertEqual(web.os.sync.call_count, 1)
            self.manager._flush_recording("/home/rockchip/Videos/hdmi-capture")
            time.sleep(0.3)
            self.assertEqual(web.os.sync.call_count, 1, "内置存储不用专门 sync")

    def test_exit_hook_syncs_for_the_recording_directory(self):
        rec, roots = self.recording_dir()
        child = web.Child("record", ["record"], STUB_PREFIX, owner=self.manager.owner, on_line=self.manager.log,
                          on_exit=self.manager._child_exit)
        with mock.patch.dict(os.environ, {STUB_OUTPUT_ENV: os.path.join(self.tmp, "x.mp4"), "STUB_MODE": "normal"}):
            self.manager.record, self.manager.record_args = child, {"out_dir": rec}
            child.start()
            self.assertTrue(wait_until(lambda: (child.status or {}).get("state") == "recording", 10))
            with mock.patch.object(web.os, "sync"), mock.patch.object(web, "REMOVABLE_ROOTS", roots):
                child.request_stop()
                self.assertTrue(child.wait(10))
                self.assertTrue(wait_until(lambda: web.os.sync.called, 5))
                self.assertTrue(wait_until(lambda: "sync 到硬盘上" in "".join(e[2] for e in self.manager.logs_since(0)), 5))


class RecordApi(WebCase):
    def test_start_then_stop(self):
        pid = self.start()
        status = self.status()
        self.assertEqual(status["record"]["phase"], "recording")
        self.assertEqual((status["record"]["pid"], status["record"]["args"]["out_dir"]), (pid, self.tmp))
        self.assertEqual(status["record"]["segment"]["output"], os.path.join(self.tmp, "stub_1080p60.mp4"))
        self.assertIsNone(status["signal"], "有录制进程时报它的状态，不再自己探测")
        self.assertTrue(any("stub: hello" in entry[2] for entry in status["logs"]))
        self.assertNotIn(STATUS_PREFIX, json.dumps(status["logs"], ensure_ascii=False),
                         "机器可读的状态行不进人读的日志")
        child = self.manager.record
        self.assertEqual(self.call("POST", "/api/record/stop", {})[0], 202)
        self.assertTrue(child.wait(10))
        self.assertEqual((child.exit_code, child.forced), (0, False))
        self.assertTrue(wait_until(lambda: self.manager.record is None, 5))
        status = self.status()
        self.assertEqual(status["record"]["phase"], "idle")
        self.assertEqual((status["last"]["exit_code"], status["last"]["text"], status["last"]["output"]),
                         (0, "已停止", os.path.join(self.tmp, "stub_1080p60.mp4")))
        self.assertEqual(self.log_text().count("stub: signal 1"), 1)
        self.assertIn("开始录制", self.log_text())
        self.assertEqual(self.call("POST", "/api/record/stop", {})[0], 202, "没在录制时停止是空操作")

    def test_stop_right_after_start_is_clean(self):
        """点了开始马上点停止：子进程可能还没装好信号处理器，直接发 SIGINT 会把它打死
        （日志里留一段 KeyboardInterrupt）。要等它一下，再发。"""
        with mock.patch.dict(os.environ, {"STUB_MODE": "normal"}):
            self.assertEqual(self.call("POST", "/api/record/start", {})[0], 200)
            started = time.monotonic()
            self.assertEqual(self.call("POST", "/api/record/stop", {})[0], 202)
        self.assertLess(time.monotonic() - started, web.START_GRACE + 2)
        self.assertTrue(wait_until(lambda: self.manager.last is not None, 10))
        self.assertEqual((self.manager.last["exit_code"], self.manager.last["text"]), (0, "已停止"))
        self.assertNotIn("Traceback", self.log_text())

    def test_stop_is_sent_exactly_once_and_force_is_gated(self):
        self.start("stall")
        child = self.manager.record
        for _ in range(3):
            self.assertEqual(self.call("POST", "/api/record/stop", {})[0], 202)
        time.sleep(0.8)
        self.assertEqual(self.status()["record"]["signals"], 1, "连点三次停止，录制进程只收到一次信号")
        self.assertTrue(child.alive, "桩卡在收尾上")
        status = self.status()["record"]
        self.assertEqual((status["phase"], status["stop_requested"], status["can_force"]), ("finalizing", True, False))
        code, payload, _headers = self.call("POST", "/api/record/force", {})
        self.assertEqual((code, payload), (409, {"error": "先点「停止」；收尾超过 10 秒还没结束才能强制"}))
        self.assertTrue(child.alive, "还没到时候就强制：不发第二个信号")
        with mock.patch.object(web, "STOP_GRACE", 0.5):
            self.assertTrue(wait_until(lambda: self.status()["record"]["can_force"], 5))
            self.assertEqual(self.call("POST", "/api/record/force", {})[0], 202)
        self.assertTrue(child.wait(5))
        self.assertEqual(child.exit_code, 130)
        self.assertEqual((self.manager.last["exit_code"], self.manager.last["forced"]), (130, True))
        self.assertIn("强制", self.manager.last["text"])
        self.assertEqual(self.log_text().count("stub: signal 2"), 1)

    def test_force_needs_a_stop_first(self):
        self.start("stall")
        code, payload, _headers = self.call("POST", "/api/record/force", {})
        self.assertEqual((code, payload["error"]), (409, "先点「停止」；收尾超过 10 秒还没结束才能强制"))
        self.assertEqual((self.manager.record.alive, self.manager.record.stop_sent), (True, False))

    def test_sigkill_when_the_child_ignores_sigint(self):
        with mock.patch.object(web, "STOP_GRACE", 0.4), mock.patch.object(web, "FORCE_KILL", 0.4):
            self.start("ignore")
            child = self.manager.record
            self.assertEqual(self.call("POST", "/api/record/stop", {})[0], 202)
            self.assertTrue(wait_until(lambda: self.status()["record"]["can_force"], 5))
            self.assertEqual(self.call("POST", "/api/record/force", {})[0], 202)
            self.assertTrue(child.wait(10))
        self.assertEqual((child.exit_code, child.alive), (-signal.SIGKILL, False))
        self.assertIn("KILL", self.manager.last["text"])

    def test_a_signal_from_someone_else_is_not_repeated(self):
        """终端里有人已经 kill 过录制进程（它开始收尾了）：管家不能再给一次。"""
        self.start("stall")
        child = self.manager.record
        os.kill(child.pid, signal.SIGINT)                       # 别人给的
        self.assertTrue(wait_until(lambda: (child.status or {}).get("signals") == 1, 5))
        self.assertEqual(self.call("POST", "/api/record/stop", {})[0], 202)
        time.sleep(0.8)
        self.assertEqual((self.status()["record"]["signals"], self.manager.record.stop_sent), (1, True))
        self.assertEqual(self.log_text().count("请求停止录制"), 1)
        self.assertTrue(child.alive, "只有一次信号：桩还卡在收尾上")

    def test_double_start_is_refused(self):
        self.start()
        code, payload, _headers = self.call("POST", "/api/record/start", {})
        self.assertEqual((code, payload), (409, {"error": "已经在录制了"}))
        self.assertEqual(web.find_capture_processes(), [], "桩进程不该被当成录制进程")

    def test_a_missing_output_directory_is_refused_over_http(self):
        missing = os.path.join(self.tmp, "gone")
        self.manager.allow_dirs.append(missing)
        self.manager.dirs = web.DirProbe(self.manager.allow_dirs)
        code, payload, _headers = self.call("POST", "/api/record/start", {"out_dir": missing})
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"], f"现在不能录到 {missing}：目录不存在（盘没插，或者还没挂载上）。"
                                            f"换一个输出目录，或者把盘插好再试")
        self.assertIsNone(self.manager.record)
        self.assertIn("不存在", self.settled()["dir_problems"][missing])
        code, payload, _headers = self.call("GET", "/api/files?dir=" + missing)
        self.assertEqual(code, 409)
        self.assertIn("不可用", payload["error"])

    def test_bad_params(self):
        for body in ({"out_dir": "/etc"}, {"prefix": "a/b"}, {"duration": 0}, {"container": "avi"}):
            with self.subTest(body=body):
                code, payload, _headers = self.call("POST", "/api/record/start", body)
                self.assertEqual((code, bool(payload["error"])), (400, True))
        self.assertIsNone(self.manager.record)

    def test_reader_dying_stops_the_child(self):
        """读不了子进程的输出时必须把它停掉：否则管道写满后子进程的 print 会卡住它的主循环。"""
        with mock.patch.object(web.Child, "_pump", lambda self: False):
            code, payload, _headers = self.call("POST", "/api/record/start", {})
            self.assertEqual(code, 200, payload)
            pid = payload["pid"]
            self.assertTrue(wait_until(lambda: self.manager.record is None, 10), self.log_text())
        self.assertIn("读不了录制进程的输出了", self.log_text())
        self.assertFalse(web._alive(pid, None), "子进程已经不在了")

    def test_recording_file_cannot_be_deleted_and_is_flagged(self):
        with open(os.path.join(self.tmp, "stub_1080p60.mp4"), "wb") as f:
            f.write(b"\0" * 32)
        self.start()
        listing = self.call("GET", "/api/files?dir=" + self.tmp)[1]
        self.assertEqual([(f["name"], f["recording"]) for f in listing["files"]], [("stub_1080p60.mp4", True)])
        code, payload, _headers = self.call("POST", "/api/files/delete", {"dir": self.tmp, "name": "stub_1080p60.mp4"})
        self.assertEqual((code, payload), (409, {"error": "这个文件正在录制，不能删"}))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "stub_1080p60.mp4")))


class StreamApi(WebCase):
    def test_start_and_stop(self):
        with mock.patch.object(self.manager.dirs, "check", return_value="找不到录像目录") as check:
            payload = self.start_stream({"to": "srt://:7001"}, Host=f"192.168.31.34:{self.port}")
            check.assert_not_called()
        self.assertEqual(payload["hint"], "srt://192.168.31.34:7001?mode=caller&latency=120")
        self.assertTrue(wait_until(lambda: self.status()["stream"].get("phase") == "streaming"))
        stream = self.status()["stream"]
        self.assertEqual((stream["running"], stream["kind"], stream["to"]), (True, "srt-listener", "srt://:7001"))
        self.assertEqual(stream["hint"], "srt://127.0.0.1:7001?mode=caller&latency=120", "拉流地址跟着访问用的地址走")
        relay = self.manager.relay
        capture = self.manager.capture
        self.assertEqual(self.status()["record"]["phase"], "idle")
        self.assertIn("--tap-only", capture.argv)
        self.assertEqual(relay.argv, ["stream", "--to", "srt://:7001", "--tap-port", str(REAL_TAP)])
        self.assertEqual(self.call("POST", "/api/stream/start", {"to": "srt://"})[0], 409)
        self.assertEqual(self.call("POST", "/api/stream/stop", {})[0], 202)
        self.assertTrue(relay.wait(10))
        self.assertTrue(capture.wait(10))
        self.assertEqual((relay.exit_code, self.status()["stream"]), (0, {"running": False}))
        self.assertEqual(self.call("POST", "/api/stream/stop", {})[0], 202)

    def test_bad_target(self):
        for body in ({"to": "http://example.com/live"}, {"to": "udp://:1234"}, {"to": ""}, {}, {"to": 5}):
            with self.subTest(body=body):
                code, payload, _headers = self.call("POST", "/api/stream/start", body)
                self.assertEqual(code, 400)
                self.assertIn("推流地址" if body.get("to") else "要填推流地址", payload["error"])
        code, payload, _headers = self.call("POST", "/api/stream/start", {"to": "srt://", "bind": "nope"})
        self.assertEqual((code, payload["error"]), (400, "发出用的网卡地址要是一个 IPv4 地址"))
        self.assertIsNone(self.manager.relay)

    def test_keeps_stream_format_while_recording(self):
        self.start_stream({"to": "srt://:7001", "video": "hevc", "audio": False, "bitrate": 12})
        capture, relay = self.manager.capture, self.manager.relay
        args = cli.build_parser().parse_args(capture.argv)
        self.assertEqual((args.tap_only, args.video, args.no_audio, args.bitrate, args.test_source),
                         (True, "hevc", True, 12, True))
        for incompatible in ({}, {"video": "hevc"}, {"audio": False}):
            code, payload, _ = self.call("POST", "/api/record/start", incompatible)
            self.assertEqual(code, 409)
            self.assertIn("H.265（仅视频）", payload["error"])
            self.assertIs(self.manager.capture, capture)
            self.assertTrue(capture.alive)

        code, _, _ = self.call("POST", "/api/record/start", {"video": "hevc", "audio": False})
        self.assertEqual(code, 200)
        self.assertFalse(capture.alive)
        self.assertIsNone(self.manager.capture)
        record = self.manager.record
        self.assertIs(self.manager.relay, relay)
        self.assertEqual(self.call("POST", "/api/stream/stop", {})[0], 202)
        self.assertTrue(relay.wait(10))
        self.assertTrue(record.alive)

    def test_record_start_failure_and_early_exit_restore_stream(self):
        self.start_stream({"to": "srt://:7001"})
        capture, relay = self.manager.capture, self.manager.relay
        spawn = self.manager._spawn

        def fail_record(kind, argv):
            if kind == "record":
                raise web.ApiError(500, "启动不了录制进程")
            return spawn(kind, argv)

        with mock.patch.object(self.manager, "_spawn", side_effect=fail_record):
            self.assertEqual(self.call("POST", "/api/record/start", {})[0], 500)
        self.assertFalse(capture.alive)
        self.assertTrue(self.manager.capture.alive)
        self.assertIs(self.manager.relay, relay)
        self.start()
        record = self.manager.record
        record.proc.kill()
        self.assertTrue(wait_until(lambda: self.manager.capture is not None
                                   and self.status()["stream"].get("phase") == "streaming"))
        self.assertIs(self.manager.relay, relay)
        self.assertEqual(self.status()["last"]["exit_code"], -signal.SIGKILL)

    def test_relay_exit_releases_standalone_capture(self):
        self.start_stream({"to": "srt://:7001"})
        capture, relay = self.manager.capture, self.manager.relay
        relay.proc.kill()
        self.assertTrue(capture.wait(10))
        self.assertEqual(self.status()["stream"], {"running": False})

    def test_rtmp_rejects_hevc(self):
        target = {"to": "rtmp://localhost/live/test"}
        self.assertEqual(self.call("POST", "/api/stream/start", {**target, "video": "hevc"})[0], 409)
        self.assertEqual(self.call("POST", "/api/record/start", {"video": "hevc"})[0], 200)
        self.assertEqual(self.call("POST", "/api/stream/start", target)[0], 409)
        self.assertIsNone(self.manager.relay)

    def test_bind_is_passed_through(self):
        self.start_stream({"to": "udp://192.168.31.50:1234", "bind": "192.168.31.34"})
        self.assertEqual(self.manager.relay.argv, ["stream", "--to", "udp://192.168.31.50:1234",
                                                   "--tap-port", str(REAL_TAP), "--bind", "192.168.31.34"])


class RequestChecks(WebCase):
    def test_host_allowlist(self):
        for host in ("evil.com", "evil.com:8080", f"rebind.example.net:{self.port}"):
            code, payload, _headers = self.call("GET", "/api/status", headers={"Host": host})
            self.assertEqual(code, 403, host)
            self.assertIn("Host", payload["error"])
        for host in (f"localhost:{self.port}", f"board.local:{self.port}", "192.168.31.34"):
            self.assertEqual(self.call("GET", "/api/status", headers={"Host": host})[0], 200, host)
        code, _payload, _headers = self.call("POST", "/api/record/start", {}, headers={"Host": "evil.com"})
        self.assertEqual(code, 403)
        self.assertIsNone(self.manager.record)

    def test_cross_site_posts_are_refused(self):
        for headers in ({"Origin": "https://evil.com"}, {"Origin": "null"}, {"Origin": "http://127.0.0.1:1"}):
            code, payload, _headers = self.call("POST", "/api/record/start", {}, headers=headers)
            self.assertEqual((code, payload), (403, {"error": "不接受来自其它网站的请求"}), headers)
        self.assertIsNone(self.manager.record)
        same_origin = f"http://127.0.0.1:{self.port}"
        for headers in ({"Origin": same_origin}, {}, {"Referer": "https://evil.com/"}):   # 同源；curl 这类没有 Origin
            self.assertEqual(self.call("POST", "/api/record/stop", {}, headers=headers)[0], 202, headers)
        self.assertNotIn("Access-Control-Allow-Origin",
                         self.call("GET", "/api/status", headers={"Origin": "https://evil.com"})[2])

    def test_post_needs_a_json_body(self):
        def raw_post(body, ctype):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                conn.request("POST", "/api/record/start", body=body, headers={"Content-Type": ctype} if ctype else {})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        self.assertEqual(raw_post(b'{"prefix":"x"}', "text/plain"), (415, {"error": "请求的 Content-Type 必须是 application/json"}))
        self.assertEqual(raw_post(b'{"prefix":"x"}', None)[0], 415)
        self.assertEqual(raw_post(b"{not json", "application/json")[0], 400)
        self.assertEqual(raw_post(b"[1]", "application/json")[0], 400)
        self.assertEqual(raw_post(b"", "application/json")[0], 400)
        self.assertEqual(self.call("POST", "/api/record/start", {"prefix": "ok", "duration": [1]})[0], 400)
        self.assertEqual(self.call("POST", "/api/nope", {})[0], 404)
        self.assertIsNone(self.manager.record)

    def test_token(self):
        self.manager.token = "sekret"
        self.assertEqual(self.call("GET", "/api/status")[0], 401)
        self.assertEqual(self.call("GET", "/api/status?token=wrong")[0], 401)
        self.assertEqual(self.call("GET", "/api/status", headers={"Authorization": "Bearer sekret"})[0], 200)
        self.assertEqual(self.call("GET", "/api/status?token=sekret")[0], 200)
        self.assertEqual(self.call("POST", "/api/record/stop", {})[0], 401)
        self.assertEqual(self.call("POST", "/api/record/stop", {}, headers={"Authorization": "Bearer sekret"})[0], 202)
        missing = "/api/files/download?dir=" + self.tmp + "&name=missing.mp4"
        self.assertEqual(self.call("GET", missing)[0], 401)
        self.assertEqual(self.call("GET", missing + "&token=sekret")[0], 404, "口令对了才会走到「文件不存在」")
        self.assertEqual(self.call("GET", "/", raw=True)[0], 200, "页面本身不要口令")
        self.manager.token = None
        self.assertEqual(self.call("GET", "/api/status")[0], 200)


class FilesOverHttp(WebCase):
    def test_download_and_delete(self):
        content = bytes(range(256)) * 300
        for name in ("a.mp4", "b.mkv"):
            with open(os.path.join(self.tmp, name), "wb") as f:
                f.write(content)
        base = f"/api/files/download?dir={self.tmp}&name="
        code, body, headers = self.call("GET", base + "a.mp4", raw=True)
        self.assertEqual((code, body), (200, content))
        self.assertEqual((headers["Content-Type"], headers["Content-Disposition"], headers["Cache-Control"]),
                         ("video/mp4", "attachment; filename*=UTF-8''a.mp4", "no-store"))
        self.assertEqual(int(headers["Content-Length"]), len(content))
        self.assertEqual(self.call("GET", base + "b.mkv", raw=True)[2]["Content-Type"], "video/x-matroska")
        self.assertEqual(self.call("GET", base + "missing.mp4", raw=True)[0], 404)
        self.assertEqual(self.call("GET", base + "..%2Frecorder.py", raw=True)[0], 400)
        self.assertEqual(self.call("GET", base + "note.txt", raw=True)[0], 400)
        self.assertEqual(self.call("POST", "/api/files/delete", {"dir": self.tmp, "name": "b.mkv"})[0], 200)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "b.mkv")))
        self.assertEqual(self.call("POST", "/api/files/delete", {"dir": self.tmp, "name": "b.mk4"})[0], 400)
        self.assertEqual(self.call("POST", "/api/files/delete", {"dir": "/etc", "name": "a.mp4"})[0], 400)
        self.assertEqual([f["name"] for f in self.call("GET", "/api/files?dir=" + self.tmp)[1]["files"]], ["a.mp4"])
        self.assertIn("删除录像", self.log_text())


class Strangers(WebCase):
    """系统里有不是这个管家起的录制 / 推流进程。"""

    def stranger(self):
        proc = subprocess.Popen([sys.executable, "-c", STRANGER], stdout=subprocess.PIPE, text=True,
                                start_new_session=True)

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()

        self.addCleanup(cleanup)
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        return proc

    def seen_as(self, proc, kind="record", manager=None):
        return mock.patch.object(web, "find_capture_processes", return_value=[
            {"pid": proc.pid, "kind": kind, "start": web.start_time(proc.pid), "manager": manager}])

    def test_manual_recording_blocks_start_and_is_left_alone(self):
        proc = self.stranger()
        argv = [sys.executable, TOOL, "record", "--tap-port", str(REAL_TAP), "--no-audio"]
        with self.seen_as(proc), mock.patch.object(web, "read_cmdline", return_value=argv):
            code, payload, _headers = self.call("POST", "/api/record/start", {})
            self.assertEqual(code, 409)
            self.assertIn("终端里", payload["error"])
            self.assertTrue(any("终端里" in text for text in self.status()["alerts"]))
            self.start_stream({"to": "srt://"})
            self.assertIsNone(self.manager.capture)
            self.assertFalse(self.manager.relay_profile["audio"])
            self.assertEqual(self.call("POST", "/api/stream/start", {"to": "srt://"})[0], 409)
            self.manager.stop_stream()
            self.assertTrue(wait_until(lambda: self.manager.relay is None, 5))
            self.assertIsNone(proc.poll(), "不是网页起的进程，不能动它")
            self.assertIsNone(self.manager.record)
        self.assertEqual(self.call("POST", "/api/record/start", {})[0], 200, "那个进程走了之后就能开录")

    def test_manual_stream_blocks_stream_start(self):
        proc = self.stranger()
        with self.seen_as(proc, kind="stream"):
            code, payload, _headers = self.call("POST", "/api/stream/start", {"to": "srt://"})
        self.assertEqual((code, payload["error"]), (409, f"终端里已经有一个推流进程在跑（进程 {proc.pid}），这里不会启动第二个"))
        self.assertIsNone(proc.poll())

    def test_recording_of_another_live_manager_is_left_alone(self):
        proc = self.stranger()
        self.manager.owner = (os.getpid(), -1)          # 另一个管家：进程号是这个测试进程的，但身份不同
        with self.seen_as(proc, manager=web.process_identity()):
            code, payload, _headers = self.call("POST", "/api/record/start", {})
            self.assertTrue(any("另一个网页服务" in text for text in self.status()["alerts"]))
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"], f"另一个网页服务（进程 {os.getpid()}）正在录制，这里不会再起一个")
        self.assertIsNone(proc.poll())

    def test_orphan_of_a_dead_manager_is_stopped_then_start_works(self):
        proc = self.stranger()
        dead = (2**22 + 7, None)                       # 不存在的管家
        with self.seen_as(proc, manager=dead):
            code, payload, _headers = self.call("POST", "/api/record/start", {})
            self.assertEqual(code, 409)
            self.assertEqual(payload["error"], "正在让上一个网页服务留下的录制进程收尾，等几秒再点开始")
            self.assertEqual(self.call("POST", "/api/record/start", {})[0], 409, "收尾期间不能开始")
            self.assertTrue(proc.wait(10) == 0, "只发一次 SIGINT，它就退出了")
            self.assertTrue(wait_until(lambda: not self.manager.adopting, 5))
        self.assertEqual(self.call("POST", "/api/record/start", {})[0], 200, "收尾之后就能开始")
        self.assertTrue(any("留下的录制进程" in line and "收尾" in line for line in self.log_text().splitlines()))

    def test_cleanup_at_start(self):
        proc = self.stranger()
        with self.seen_as(proc, manager=(2**22 + 7, None)):
            self.manager.cleanup_at_start()
            self.assertEqual(self.manager.status()["record"]["phase"], "adopting")
            self.assertTrue(proc.wait(10) == 0)
            self.assertTrue(wait_until(lambda: not self.manager.adopting, 5))
        self.manager._scan = ([], 0.0)
        with self.seen_as(proc, manager=None):
            self.manager.cleanup_at_start()             # 终端里起的：启动时也不碰
            self.assertFalse(self.manager.adopting)

    def test_own_children_are_never_strangers(self):
        self.start()
        self.assertEqual(self.status()["alerts"], [])
        self.assertEqual(self.manager._strangers("record"), [])

    def test_pid_reuse_is_checked_before_signalling(self):
        proc = self.stranger()
        reused = {"pid": proc.pid, "kind": "record", "start": web.start_time(proc.pid) + 1,
                  "manager": (2**22 + 7, None)}
        with mock.patch.object(web, "find_capture_processes", return_value=[reused]):
            self.manager.cleanup_at_start()
            self.assertTrue(wait_until(lambda: not self.manager.adopting, 5))
        self.assertIsNone(proc.poll(), "进程号对上了但启动时刻不同：是别的进程，不能发信号")


class Shutdown(unittest.TestCase):
    """退出阶梯：先各发一次 SIGINT，等收尾；等不到才强制。网页服务必须最后走。"""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="hdmi-web-shutdown-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        WebCase.quiet(self)
        env = mock.patch.dict(os.environ, {STUB_OUTPUT_ENV: os.path.join(tmp, "x.mp4")})
        env.start()
        self.addCleanup(env.stop)
        self.manager = web.Manager([tmp], prefix=STUB_PREFIX)
        self.children = []

    def spawn(self, kind, mode):
        with mock.patch.dict(os.environ, {"STUB_MODE": mode}):
            child = web.Child(kind, [kind], STUB_PREFIX, on_line=self.manager.log, on_exit=self.manager._child_exit).start()
        self.children.append(child)
        self.assertTrue(wait_until(lambda: (child.status or {}).get("state") == "recording", 10))
        return child

    def tearDown(self):
        for child in self.children:
            if child.alive:
                child.proc.kill()
            child.wait(5)

    def test_normal_children_exit_cleanly(self):
        record, relay = self.spawn("record", "normal"), self.spawn("stream", "normal")
        self.manager.record, self.manager.relay = record, relay
        started = time.monotonic()
        self.manager.shutdown(threading.Event())
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual((record.exit_code, relay.exit_code, record.forced, relay.forced), (0, 0, False, False))
        self.assertEqual((record.stop_sent, relay.stop_sent), (True, True))

    def test_stuck_finalizing_is_forced_after_the_grace_period(self):
        record, relay = self.spawn("record", "stall"), self.spawn("stream", "normal")
        self.manager.record, self.manager.relay = record, relay
        with mock.patch.object(web, "STOP_GRACE", 1.0):
            self.manager.shutdown(threading.Event())
        self.assertEqual((record.exit_code, record.forced, relay.exit_code), (130, True, 0))
        self.assertEqual(self.manager.last["exit_code"], 130)

    def test_a_second_signal_forces_but_not_too_eagerly(self):
        record = self.spawn("record", "stall")
        self.manager.record = record
        force = threading.Event()
        force.set()
        with mock.patch.object(web, "MIN_FORCE_DELAY", 1.5), mock.patch.object(web, "STOP_GRACE", 10.0):
            started = time.monotonic()
            self.manager.shutdown(force)
        self.assertEqual(record.exit_code, 130)
        self.assertGreaterEqual(time.monotonic() - started, 1.4, "第二次信号至少隔 MIN_FORCE_DELAY 才升级")

    def test_stop_hard_kills_what_will_not_die(self):
        child = self.spawn("record", "ignore")
        with mock.patch.object(web, "FORCE_KILL", 0.5):
            child.stop_hard(0.5)
        self.assertEqual((child.exit_code, child.alive, child.forced), (-signal.SIGKILL, False, True))


# ---------------------------------------------------------------- 真实的入口脚本

@unittest.skipIf(os.environ.get("HDMI_CAPTURE_SKIP_HW") or Gst.ElementFactory.find("mpph264enc") is None,
                 "需要 MPP 硬件编码器")
class RealEntry(unittest.TestCase):
    """真实子进程用测试图案采集，走硬件编码和本机 SRT。"""

    def setUp(self):
        running = web.find_capture_processes()
        if running:
            self.skipTest(f"已经有 hdmi-capture 的录制 / 推流进程在跑，不去抢设备：{running}")

    def test_record_and_stream_through_the_manager(self):
        with tempfile.TemporaryDirectory(prefix="hdmi-web-real-") as tmp:
            manager = web.Manager([tmp], tap_port=REAL_TAP, test_source=True)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            client = None
            try:
                info = manager.start_stream({"to": f"srt://:{port}", "bind": "127.0.0.1"}, host="127.0.0.1")
                relay, capture = manager.relay, manager.capture
                ready = lambda: manager.status()["stream"].get("phase") == "streaming"
                self.assertTrue(wait_until(ready, 15), manager.logs_since(0))
                self.assertEqual(os.listdir(tmp), [])
                self.assertIsNone(capture.status["segment"]["output"])
                self.assertIsNone(capture.status["free_gb"])
                self.assertEqual(manager.status()["record"]["phase"], "idle")

                client = Gst.parse_launch(
                    f"srtsrc uri=\"{info['hint']}\" auto-reconnect=false ! tsdemux name=demux "
                    "demux. ! queue ! h264parse ! mppvideodec ! fakesink name=video sync=false async=false "
                    "demux. ! queue ! aacparse ! fakesink name=audio sync=false async=false"
                )
                received = {"video": 0, "audio": 0}

                def count(pad, _info, track):
                    received[track] += 1
                    return Gst.PadProbeReturn.OK

                def check_media():
                    initial = received.copy()

                    def advanced():
                        error = client.get_bus().pop_filtered(Gst.MessageType.ERROR)
                        if error is not None:
                            self.fail(str(error.parse_error()))
                        return all(received[key] - initial[key] >= 20 for key in received)

                    self.assertTrue(wait_until(advanced, 15), (initial, received, manager.logs_since(0)))
                    self.assertIs(manager.relay, relay)

                for track in received:
                    sink = client.get_by_name(track)
                    sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, count, track)
                client.set_state(Gst.State.PLAYING)
                check_media()

                child = manager.start_record({"out_dir": tmp, "prefix": "webtest"})
                self.assertFalse(capture.alive)
                self.assertIsNone(manager.capture)
                self.assertTrue(wait_until(ready, 15), manager.logs_since(0))
                check_media()
                segment = child.status["segment"]
                self.assertEqual((segment["width"], segment["height"], segment["fps"]), (1920, 1080, 60.0))
                self.assertEqual((segment["closed"], segment["template"]), (False, False))
                self.assertTrue(segment["output"].startswith(os.path.join(tmp, "webtest_")))
                self.assertEqual(segment["encoder"], "mpph264enc")
                self.assertTrue(any("开始录制" in entry[2] for entry in manager.logs_since(0)))
                manager.stop_record()
                self.assertTrue(child.wait(20), manager.logs_since(0))
                self.assertEqual((child.exit_code, child.forced), (0, False))
                self.assertTrue(wait_until(lambda: manager.capture is not None and ready(), 15),
                                manager.logs_since(0))
                self.assertEqual((manager.last["exit_code"], manager.last["output"]), (0, segment["output"]))
                self.assertGreater(os.path.getsize(segment["output"]), 100_000)
                self.assertTrue(any("已保存" in entry[2] for entry in manager.logs_since(0)))
                check_media()
                self.assertEqual(os.listdir(tmp), [os.path.basename(segment["output"])])
                self.assertEqual(manager.status("127.0.0.1")["stream"]["hint"], info["hint"])

                capture = manager.capture
                manager.stop_stream()
                self.assertTrue(relay.wait(10) and capture.wait(10))
                self.assertEqual(manager.status()["stream"], {"running": False})
            finally:
                if client is not None:
                    client.set_state(Gst.State.NULL)
                manager.shutdown(threading.Event())

    def test_the_flag_is_off_by_default(self):
        base = [TOOL, "record", "--test-source", "--tap-port", str(REAL_TAP), "--out-dir"]
        with tempfile.TemporaryDirectory(prefix="hdmi-web-flag-") as tmp:
            plain = subprocess.run(base + [tmp, "--duration", "2"], capture_output=True, text=True, timeout=60)
            flagged = subprocess.run(base + [tmp, "--duration", "2", "--json-status"],
                                     capture_output=True, text=True, timeout=60)
        self.assertEqual((plain.returncode, flagged.returncode), (0, 0),
                         plain.stderr[-500:] + flagged.stderr[-500:])
        self.assertNotIn("@@status", plain.stdout)
        reports = [json.loads(line[len(STATUS_PREFIX):])
                   for line in flagged.stdout.splitlines() if line.startswith(STATUS_PREFIX)]
        self.assertGreaterEqual(len(reports), 3)
        states = [r["state"] for r in reports]
        self.assertEqual((states[0], states[-1], reports[-1]["exit_code"]), ("waiting", "done", 0))
        self.assertIn("recording", states)
        self.assertEqual(human_lines(plain.stdout), human_lines(flagged.stdout),
                         "人读的日志不能因为多了这个参数而变样")
        self.assertTrue(human_lines(plain.stdout), "测试运行之间至少有几行人读的日志")


if __name__ == "__main__":
    unittest.main()
