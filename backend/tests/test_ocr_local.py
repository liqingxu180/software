"""ocr_local 单测 —— 不真的起 PowerShell，用假进程驱动 worker 状态机

第 7 轮覆盖率评估：ocr_local.py 只有 24% 覆盖。未覆盖的多数是 Windows 子进程分支，
但其中有**最该被测的部分**——常驻 worker 的超时、进程死亡、重启与关停：
那段是我写得最复杂的并发代码，之前一行都没被测试执行过。

本文件用假进程（不启动真实 powershell）覆盖：
  · 正常：worker 回一行 JSON → 解析成功
  · worker 报错（ok=false）→ 返回 None
  · 进程 EOF（死亡）→ 返回 None，下次自动重启
  · 超时（stdout 卡住）→ 返回 None 并 kill
  · close() → 写 QUIT 并终止
  · ocr_local() 整体：worker 失败回落到一次性脚本
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

import ocr_local  # noqa: E402


class FakeProc:
    """假子进程：stdout 是可迭代的行；stdin 收集写入的内容"""

    def __init__(self, lines, hang=False):
        self._lines = lines
        self._hang = hang
        self.stdin = io.StringIO()
        self.stdout = self._gen()
        self._rc = None
        self.terminated = False

    def _gen(self):
        for ln in self._lines:
            yield ln
        if self._hang:
            time.sleep(30)
        # 生成器结束 = 进程 stdout EOF

    def poll(self):
        return self._rc

    def terminate(self):
        self.terminated = True
        self._rc = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self._rc = -9


def line(obj):
    return json.dumps(obj, ensure_ascii=False) + "\n"


class TestWorkerStateMachine(unittest.TestCase):
    def setUp(self):
        self._ws_patch = mock.patch.object(ocr_local, "_write_script", lambda *a, **k: "fake.ps1")
        self._ws_patch.start()

    def tearDown(self):
        self._ws_patch.stop()

    def _worker(self, procs, timeout=2.0):
        """procs: 每次 Popen 返回的 FakeProc 列表（用尽后复用最后一个）"""
        it = iter(procs)
        last = [procs[-1]]

        def popen(*a, **k):
            try:
                p = next(it)
                last[0] = p
                return p
            except StopIteration:
                return last[0]

        p = mock.patch.object(ocr_local.subprocess, "Popen", popen)
        p.start()
        self.addCleanup(p.stop)
        w = ocr_local._Worker(timeout=timeout)
        self.addCleanup(w.close)
        return w

    def test_normal_roundtrip(self):
        proc = FakeProc([line({"ok": True, "text": "识别成功", "lineCount": 1})])
        w = self._worker([proc])
        out = w.recognize("x.png")
        self.assertEqual(out["text"], "识别成功")
        self.assertIn("x.png", proc.stdin.getvalue())

    def test_worker_reports_error(self):
        proc = FakeProc([line({"ok": False, "error": "boom"})])
        w = self._worker([proc])
        self.assertIsNone(w.recognize("x.png"))

    def test_process_eof_returns_none_and_restarts(self):
        """worker 死了（stdout EOF）→ 本次返回 None，下次调用要能重新拉起。"""
        dead = FakeProc([])                       # 立刻 EOF
        fresh = FakeProc([line({"ok": True, "text": "复活了"})])
        w = self._worker([dead, fresh])
        self.assertIsNone(w.recognize("x.png"))   # 第一次：EOF
        out = w.recognize("y.png")                # 第二次：重启后的进程
        self.assertIsNotNone(out)
        self.assertEqual(out["text"], "复活了")

    def test_timeout_returns_none_and_kills(self):
        proc = FakeProc([], hang=True)            # stdout 卡住
        w = self._worker([proc], timeout=0.4)
        t0 = time.perf_counter()
        self.assertIsNone(w.recognize("x.png"))
        self.assertLess(time.perf_counter() - t0, 5)
        self.assertTrue(proc.terminated or proc.poll() is not None)

    def test_close_sends_quit(self):
        proc = FakeProc([line({"ok": True, "text": "t"})])
        w = self._worker([proc])
        w.recognize("x.png")
        w.close()
        self.assertIn("QUIT", proc.stdin.getvalue())

    def test_bad_json_line(self):
        proc = FakeProc(["not-json\n"])
        w = self._worker([proc])
        self.assertIsNone(w.recognize("x.png"))


class TestOcrLocalWrapper(unittest.TestCase):
    def setUp(self):
        # M5（审核）：这些测的是 wrapper 逻辑，不是宿主平台。
        # ocr_local.available() 在 Linux 上是 False，不打桩的话下面 6 个用例全红。
        p = mock.patch.object(ocr_local, "available", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def test_worker_result_is_wrapped(self):
        with mock.patch.object(ocr_local._WORKER, "recognize",
                               return_value={"ok": True, "text": "你好", "lineCount": 1}):
            r = ocr_local.ocr_local(b"fake-image", ".png")
        self.assertEqual(r["text"], "你好")
        self.assertEqual(r["engine"], "windows-media-ocr:zh-Hans")
        self.assertAlmostEqual(r["confidence"], 0.9)
        self.assertIn("latencyMs", r)

    def test_worker_none_falls_back_to_once(self):
        """worker 失败要回落一次性脚本（不能直接判端侧不可用）。"""
        with mock.patch.object(ocr_local._WORKER, "recognize", return_value=None), \
                mock.patch.object(ocr_local, "_once",
                                  return_value={"ok": True, "text": "兜底", "lineCount": 1}) as m:
            r = ocr_local.ocr_local(b"fake", ".png")
            self.assertTrue(m.called)
        self.assertEqual(r["text"], "兜底")

    def test_both_fail_returns_none(self):
        with mock.patch.object(ocr_local._WORKER, "recognize", return_value=None), \
                mock.patch.object(ocr_local, "_once", return_value=None):
            self.assertIsNone(ocr_local.ocr_local(b"fake", ".png"))

    def test_empty_input_returns_none(self):
        self.assertIsNone(ocr_local.ocr_local(b""))

    def test_unavailable_platform_returns_none(self):
        with mock.patch.object(ocr_local, "available", return_value=False):
            self.assertIsNone(ocr_local.ocr_local(b"x", ".png"))

    def test_empty_text_result_returns_none(self):
        with mock.patch.object(ocr_local._WORKER, "recognize",
                               return_value={"ok": True, "text": "   ", "lineCount": 1}):
            self.assertIsNone(ocr_local.ocr_local(b"x", ".png"))

    def test_exception_never_escapes(self):
        with mock.patch.object(ocr_local._WORKER, "recognize",
                               side_effect=RuntimeError("boom")):
            self.assertIsNone(ocr_local.ocr_local(b"x", ".png"))


class TestHelpers(unittest.TestCase):
    def test_nominal_confidence(self):
        self.assertEqual(ocr_local._nominal_confidence("有字"), 0.9)
        self.assertEqual(ocr_local._nominal_confidence(""), 0.0)
        self.assertEqual(ocr_local._nominal_confidence("   "), 0.0)

    def test_available_returns_bool(self):
        self.assertIsInstance(ocr_local.available(), bool)

    def test_worker_script_mentions_quit(self):
        """worker 脚本必须处理 QUIT，否则 close() 无效。"""
        self.assertIn("QUIT", ocr_local._PS_WORKER)

    def test_once_script_has_path_param(self):
        self.assertIn("param([string]$Path)", ocr_local._PS_ONCE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
