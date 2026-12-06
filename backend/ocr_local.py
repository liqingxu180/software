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
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

_PS_SCRIPT = r"""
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


def ocr_local(img_bytes: bytes, suffix: str = ".png") -> dict | None:
    """端侧 OCR。不可用或失败返回 None（让调用方上云）。"""
    if not available() or not img_bytes:
        return None
    t0 = time.perf_counter()
    tmpdir = None
    try:
        tmpdir = tempfile.mkdtemp(prefix="dsh_ocr_")
        img = os.path.join(tmpdir, "in" + suffix)
        ps1 = os.path.join(tmpdir, "ocr.ps1")
        with open(img, "wb") as f:
            f.write(img_bytes)
        with open(ps1, "w", encoding="utf-8-sig") as f:
            f.write(_PS_SCRIPT)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1, "-Path", img],
            capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace",
        )
        out = (r.stdout or "").strip().splitlines()
        obj = None
        for line in reversed(out):
            line = line.strip()
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                    break
                except Exception:  # noqa: BLE001
                    continue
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
