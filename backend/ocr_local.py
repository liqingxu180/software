"""端侧 OCR：调 Windows.Media.Ocr（zh-Hans），纯离线、零云调用、零 API 成本

为什么用 PowerShell 调 WinRT 而不是装 Python 包：
  本机 pip 不通 PyPI，winrt/winsdk 装不上；而 Windows 内置 OCR 引擎
  正是我们实测出「印刷体 90.9% / 代码 62.2% / 手写 5.5%」的那个引擎，
  用它才能让端侧结论与实测数字自洽。

平台限制（诚实标注）：
  · 只在 Windows 上可用；移动端要换成 Android ML Kit / PaddleOCR mobile
  · Windows OCR **不返回置信度**，这里的 confidence 是**名义值**，不代表可信度

⚠️ 实测结论（2026-12-04）：**端侧结果的可信度无法从文本自动判别。**
  试过两种判据，分离度都不足：
    ① 启发式（平均行长 / 有效字符占比 / 长行存在）：印刷体与手写都给 0.95
    ② 常用字占比（420 字表）：印刷体 46.2% vs 手写 42.5%，重叠
  原因：Windows OCR 会把乱码也输出成"看起来像中文"的串
       （手写样本输出 "身 土 全 芏 义 核 心 值 观 入 以 冫 台 冯"）。
  所以**不做 auto 自动路由**，改为显式 `mode`：
    · mode=cloud（默认）→ 云端
    · mode=local        → 端侧（调用方需自己知道这张图是印刷体）
  分工依据来自**模态**而不是运行时猜测：
    印刷体 端侧 90.9% / 云端 95.5%（差 4.6 点，但省 8 倍时间与全部成本）
    代码   端侧 62.2% / 云端 90.4%（差 28 点，必须云端）
    手写   端侧  5.5% / 云端 82.6%（必须云端）
    公式   端侧  4.6% / 云端条目级 93%（必须云端）

性能（2026-12-06 优化）：
  每次新起 PowerShell：稳态 **636 ms**（进程启动 170ms + Add-Type/WinRT 类型加载 + 建引擎）
  改为**常驻 worker**：首次 646 ms，**稳态 123 ms → 提速 5.18×**
  （同样一张印刷体 PPT 图、同样输出 156 字）
  失败时自动回落旧的一次性路径，两者都失败才返回 None。
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

# 一次性脚本（旧路径 / 兜底）
_PS_ONCE = r"""
param([string]$Path)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

function Await($op, $t) {
    $m = $asTaskGeneric.MakeGenericMethod($t)
    $task = $m.Invoke($null, @($op))
    $task.Wait(-1) | Out-Null
    $task.Result
}

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$lang = New-Object Windows.Globalization.Language "zh-Hans"
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if ($null -eq $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if ($null -eq $engine) { Write-Output '{"ok":false,"error":"no-engine"}'; exit 0 }

$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$lines = @()
foreach ($line in $result.Lines) { $lines += $line.Text }
$obj = @{ ok = $true; text = ($lines -join "`n"); lineCount = $lines.Count }
$obj | ConvertTo-Json -Compress
"""

# 常驻 worker：WinRT 类型与引擎只初始化一次，之后逐行读路径、逐行回 JSON
_PS_WORKER = r"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

function Await($op, $t) {
    $m = $asTaskGeneric.MakeGenericMethod($t)
    $task = $m.Invoke($null, @($op))
    $task.Wait(-1) | Out-Null
    $task.Result
}

$lang = New-Object Windows.Globalization.Language "zh-Hans"
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if ($null -eq $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if ($null -eq $engine) {
    [Console]::Out.WriteLine('{"ok":false,"error":"no-engine"}')
    [Console]::Out.Flush()
    exit 0
}

while ($true) {
    $path = [Console]::In.ReadLine()
    if ($null -eq $path) { break }
    if ($path.Trim() -eq 'QUIT') { break }
    try {
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $lines = @()
        foreach ($line in $result.Lines) { $lines += $line.Text }
        $obj = @{ ok = $true; text = ($lines -join "`n"); lineCount = $lines.Count }
        [Console]::Out.WriteLine(($obj | ConvertTo-Json -Compress))
    } catch {
        $obj = @{ ok = $false; error = $_.Exception.Message }
        [Console]::Out.WriteLine(($obj | ConvertTo-Json -Compress))
    }
    [Console]::Out.Flush()
}
"""


def available() -> bool:
    """端侧 OCR 是否可用：Windows + PowerShell 存在"""
    return sys.platform.startswith("win") and shutil.which("powershell") is not None


def _nominal_confidence(text: str) -> float:
    """**名义置信度，不是可信度估计。**

    Windows OCR 不返回置信度；而实测表明文本统计无法判别对错
    （印刷体与手写的常用字占比 46% vs 42%，重叠）。
    所以这里只给一个固定名义值，让契约里的 confidence 字段有值；
    **调用方不要用它判断可信度** —— 该由模态决定走端侧还是云端。
    """
    return 0.9 if text.strip() else 0.0


def _write_script(text: str, name: str) -> str:
    """把 ps1 写到一个稳定位置（只写一次），返回路径。"""
    d = os.path.join(tempfile.gettempdir(), "studyflow_ocr")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, name)
    if not os.path.exists(p):
        with open(p, "w", encoding="utf-8-sig") as f:
            f.write(text)
    return p


class _Worker:
    """常驻 PowerShell OCR worker（线程安全、带超时、可自愈重启）。"""

    def __init__(self, timeout: float = 30.0):
        self._proc: subprocess.Popen | None = None
        self._q: queue.Queue | None = None
        self._lock = threading.Lock()
        self._timeout = timeout
        self._script: str | None = None

    def _log(self, msg: str) -> None:  # pragma: no cover - 调试用
        if os.environ.get("STUDYFLOW_OCR_DEBUG"):
            print(f"[ocr_worker] {msg}", file=sys.stderr, flush=True)

    def _ensure(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if self._script is None:
            self._script = _write_script(_PS_WORKER, "worker.ps1")
        self._log("spawn worker")
        self._proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", self._script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        self._q = queue.Queue()
        threading.Thread(target=self._pump, args=(self._proc, self._q), daemon=True).start()
        return True

    @staticmethod
    def _pump(proc, q: queue.Queue) -> None:
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                q.put(line)
        except Exception:  # noqa: BLE001
            pass
        finally:
            q.put(None)   # EOF 标记

    def _kill(self) -> None:
        p, self._proc = self._proc, None
        if p is not None:
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:  # noqa: BLE001
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass

    def recognize(self, path: str, timeout: float | None = None) -> dict | None:
        """请求 worker 识别一张图；超时/进程死 自动重启并返回 None。"""
        with self._lock:
            try:
                if not self._ensure() or self._proc is None or self._proc.stdin is None:
                    return None
                self._proc.stdin.write(path + "\n")
                self._proc.stdin.flush()
                try:
                    line = self._q.get(timeout=timeout or self._timeout)  # type: ignore[union-attr]
                except queue.Empty:
                    self._log("timeout -> restart")
                    self._kill()
                    return None
                if line is None:      # 进程退出
                    self._kill()
                    return None
                obj = json.loads(line)
                if not obj.get("ok"):
                    self._log(f"worker error: {obj.get('error')}")
                    return None
                return obj
            except Exception as e:  # noqa: BLE001
                self._log(f"recognize failed: {e}")
                self._kill()
                return None

    def close(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.stdin is not None:
                try:
                    self._proc.stdin.write("QUIT\n")
                    self._proc.stdin.flush()
                except Exception:  # noqa: BLE001
                    pass
            self._kill()


_WORKER = _Worker()
atexit.register(_WORKER.close)


def _once(img_path: str) -> dict | None:
    """旧的一次性路径：每次新起 PowerShell。作为 worker 失败时的兜底。"""
    try:
        ps1 = _write_script(_PS_ONCE, "once.ps1")
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1, "-Path", img_path],
            capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace",
        )
        for line in reversed((r.stdout or "").strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
        return None
    except Exception:  # noqa: BLE001
        return None


def ocr_local(img_bytes: bytes, suffix: str = ".png") -> dict | None:
    """端侧 OCR。不可用或失败返回 None（让调用方上云）。

    路径：常驻 worker（~123ms）→ 失败回落一次性脚本（~636ms）→ 都失败返回 None。
    """
    if not available() or not img_bytes:
        return None
    t0 = time.perf_counter()
    tmpdir = None
    try:
        tmpdir = tempfile.mkdtemp(prefix="dsh_ocr_")
        img = os.path.join(tmpdir, "in" + suffix)
        with open(img, "wb") as f:
            f.write(img_bytes)

        obj = _WORKER.recognize(img)
        if obj is None:
            obj = _once(img)          # 兜底：仍然走老路，不让端侧能力整体失效

        if not obj or not obj.get("ok"):
            return None
        text = obj.get("text") or ""
        if not text.strip():
            return None
        return {
            "text": text,
            "confidence": _nominal_confidence(text),
            "engine": "windows-media-ocr:zh-Hans",
            "latencyMs": int((time.perf_counter() - t0) * 1000),
        }
    except Exception:  # noqa: BLE001  —— 端侧失败绝不影响主链路
        return None
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
