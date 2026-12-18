"""全量测试脚手架（严格判定，路径相对仓库，可直接放仓库里用）

用法（仓库根）:  python backend/tests/run_all_tests.py

判定规则（修掉以前的假阴性）：
  · 必须出现 unittest 最终状态行 `OK` / `OK (skipped=…)` 才通过
  · 出现 `FAILED (...)` 一律失败
  · 既无 OK 也无 FAILED（导入期报错）也失败
  · 退出码非 0 也失败

背景：此前用 PowerShell `-match '\bOK\b'` 判定，输出里别处出现 OK 就误判通过，
导致 test_media_api 的 3 个失败被漏掉（第 7 轮 trace 评估才发现）。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))    # backend/tests
BACKEND = os.path.dirname(HERE)                      # backend
SW = os.path.dirname(BACKEND)                        # 仓库根

OK_RE = re.compile(r"^\s*OK(\s*\(.*\))?\s*$", re.M)
FAIL_RE = re.compile(r"^\s*FAILED\s*\(.*\)\s*$", re.M)


def run_one(path: str, cwd: str | None = None, args: list[str] | None = None):
    cmd = [sys.executable] + (args or [path])
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd,
                       encoding="utf-8", errors="replace", timeout=900)
    out = (r.stdout or "") + (r.stderr or "")
    passed = bool(OK_RE.search(out)) and not FAIL_RE.search(out) and r.returncode == 0
    m = re.search(r"Ran (\d+) tests", out)
    n = int(m.group(1)) if m else 0
    return n, passed, out


def main():
    files = sorted(f for f in os.listdir(HERE) if f.startswith("test_") and f.endswith(".py"))
    total = 0
    failed = []
    for f in files:
        p = os.path.join(HERE, f)
        if f == "test_scheduler.py":
            # 该文件用 `from backend import scheduler`，必须从仓库根以 -m 方式跑
            n, ok, out = run_one(f, cwd=SW, args=["-m", "unittest", "backend.tests.test_scheduler"])
        else:
            n, ok, out = run_one(p)
        total += n
        print(f"  {f:<34} {n:>3}  {'OK' if ok else 'FAILED'}")
        if not ok:
            failed.append(f)
            for line in out.splitlines():
                if line.startswith(("FAIL:", "ERROR:", "AssertionError")):
                    print(f"        {line[:130]}")
    print(f"  ── 合计 {total} 个，失败 {len(failed)} 个 {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
