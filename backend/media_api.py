"""多模态接口的处理器：/ocr、/asr、/formula

**为什么单独成模块**：这三个能力要改 `backend/server.py`，而队友几乎每个提交
都在动 server.py。把 145 行塞进共享文件会持续制造合并冲突，所以：
  · 本模块（独占文件）承载全部逻辑
  · server.py 只加 3 行 dispatch + 1 行 import（约 10 行）
冲突面从「145 行插入」降到「10 行插入」，且位置集中在同一个 if 链里。

契约（三个都遵守）：
  · 入参取不到媒体数据 → 200 + degraded=True + reason，**绝不 500、绝不伪造**
  · 出参字段固定：text/latex + confidence/count + source + engine + latencyMs
  · 不下载 http(s) URL（避免服务端 SSRF）
"""
from __future__ import annotations

import base64

import llm
import ocr_local

# 输入大小上限（base64 字符数）。超过直接降级，不解码、不外发。
# 参考：一张 4K JPEG 约 1–2 MB → base64 约 1.4–2.7 MB；30 秒 wav 约 1.5 MB → base64 2 MB。
MAX_IMAGE_B64 = 12 * 1024 * 1024      # 约 9 MB 原图
MAX_AUDIO_B64 = 48 * 1024 * 1024      # 约 36 MB 原音频


def _data_uri(raw: str) -> tuple[str, str]:
    """把 data: URL 拆成 (mime, base64 体)；不是 data: URL 则原样返回 ("", raw)。

    这里就是上一轮那个 bug 的唯一修复点：**缺逗号不能越界**。
    """
    if not raw.startswith("data:"):
        return "", raw
    head, sep, body = raw.partition(",")
    if not sep:
        body = ""
    mime = ""
    if ";" in head:
        mime = head[5:head.index(";")]
    elif len(head) > 5:
        mime = head[5:]
    return mime, body


def _short_type(mime: str) -> str:
    """image/jpeg → jpeg，audio/x-wav → wav，audoi/mpeg → mp3"""
    t = (mime or "").split("/")[-1].strip().lower()
    return t.replace("x-wav", "wav").replace("mpeg", "mp3") or ""


def _extract_image(data: dict, ref: str):
    """从请求里取出图片字节。取不到返回 (None, mime)，让调用方走兜底 stub。

    支持：data["image"] 为 base64 或 data:URL；ref 本身是 data:image/... 的 URL。
    **不下载 http(s) URL**（避免服务端 SSRF）。
    """
    raw = data.get("image") or ""
    if not isinstance(raw, str):      # dict/list/int 直接 .startswith() 会 AttributeError
        raw = ""
    if raw:
        mime = data.get("mime") or "image/png"
        if not isinstance(mime, str):
            mime = "image/png"
        m, body = _data_uri(raw)
        if m:
            mime = m
        try:
            return base64.b64decode(body, validate=False), mime
        except Exception:  # noqa: BLE001
            return None, mime
    if isinstance(ref, str) and ref.startswith("data:image/"):
        m, body = _data_uri(ref)
        try:
            return base64.b64decode(body, validate=False), m or "image/png"
        except Exception:  # noqa: BLE001
            return None, "image/png"
    return None, "image/png"


def _extract_audio(data: dict, ref: str):
    """从请求里取音频字节。取不到返回 (None, "wav")，让调用方走「语音后置」降级。"""
    raw = data.get("audio") or data.get("audio_data") or ""
    if not isinstance(raw, str):
        raw = ""
    if raw:
        fmt = _short_type(str(data.get("format") or data.get("mime") or "wav")) or "wav"
        m, body = _data_uri(raw)
        if m:
            fmt = _short_type(m) or ("wav" if "audio" in m else fmt)
        try:
            return base64.b64decode(body, validate=False), fmt
        except Exception:  # noqa: BLE001
            return None, "wav"
    if isinstance(ref, str) and ref.startswith("data:audio/"):
        m, body = _data_uri(ref)
        try:
            return base64.b64decode(body, validate=False), _short_type(m) or "wav"
        except Exception:  # noqa: BLE001
            return None, "wav"
    return None, "wav"


def _text_result(got: dict, src: str, default_engine: str = "qwen") -> dict:
    """OCR/ASR 成功路径的统一返回体（原来两处逐字重复）。"""
    return {"text": str(got.get("text") or ""),
            "confidence": _conf(got.get("confidence")),
            "source": src,
            "engine": got.get("engine") or default_engine,
            "latencyMs": int(got.get("latencyMs") or 0),
            "degraded": False}


def _conf(v, default: float = 0.5) -> float:
    """归一置信度到 [0,1]。

    ⚠️ NaN 必须当无效：`min(1.0, nan)` 在 Python 里返回 1.0，
    不做这步的话 confidence=NaN 会被当成「满分置信」。inf 同理归到 1.0 可接受。
    """
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f:          # NaN
        return default
    return max(0.0, min(1.0, f))


def _handle_ocr_body(data: dict):
    """POST /ocr。有图真识别；`mode=local` 走端侧；否则兜底 stub（不伪造）。"""
    text = data.get("text") or data.get("fallback_text") or ""
    conf = _conf(data.get("confidence", data.get("fallback_confidence",
                   data.get("fallback_conf", 0.5))))
    src = (data.get("imageRef") or data.get("ref")
           or data.get("image_ref") or "")
    if not isinstance(src, str):
        src = ""          # 非字符串（dict/list/int）不当作来源，也避免 JSON 里出现对象

    if isinstance(data.get("image"), str) and len(data["image"]) > MAX_IMAGE_B64:
        return 200, {"text": text, "confidence": conf, "source": src,
                     "engine": "ocr-too-large", "latencyMs": 0,
                     "degraded": True, "reason": "IMAGE_TOO_LARGE"}
    img, mime = _extract_image(data, src)
    mode = str(data.get("mode") or "cloud").lower()

    if img and mode == "local":
        got = ocr_local.ocr_local(img, ".png" if "png" in mime else ".jpg")
        if got and got.get("text"):
            return 200, _text_result(got, src, "on-device")
        # 端侧不可用/失败 → 落到云端

    if img:
        got = llm.default_client().ocr_image(img, mime)
        if got and got.get("text"):
            return 200, _text_result(got, src)

    return 200, {"text": text, "confidence": conf, "source": src,
                 "engine": "cloud-ocr-stub", "latencyMs": 0,
                 "degraded": not bool(text), "reason": "" if text else "NO_OCR_BACKEND"}


def _handle_asr_body(data: dict):
    """POST /asr。有音频真转写；否则回「语音后置」。"""
    text = data.get("text") or data.get("fallback_text") or ""
    conf = _conf(data.get("confidence", data.get("fallback_confidence",
                   data.get("fallback_conf", 0.5))))
    src = (data.get("audioRef") or data.get("ref")
           or data.get("audio_ref") or data.get("image_ref") or "")
    if not isinstance(src, str):
        src = ""
    if isinstance(data.get("audio"), str) and len(data["audio"]) > MAX_AUDIO_B64:
        return 200, {"text": text, "confidence": conf, "source": src,
                     "engine": "asr-too-large", "latencyMs": 0,
                     "degraded": True, "reason": "AUDIO_TOO_LARGE"}
    au, fmt = _extract_audio(data, src)
    if au:
        got = llm.default_client().asr_audio(au, fmt)
        if got and got.get("text"):
            return 200, _text_result(got, src)
    return 200, {"text": text, "confidence": conf, "source": src,
                 "engine": "asr-postponed", "latencyMs": 0,
                 "degraded": True, "reason": "ASR_POSTPONED"}


def _handle_formula_body(data: dict):
    """POST /formula。公式 → LaTeX（专用 prompt，与 /ocr 不同）。"""
    src = (data.get("imageRef") or data.get("ref")
           or data.get("image_ref") or "")
    if not isinstance(src, str):
        src = ""          # 非字符串（dict/list/int）不当作来源，也避免 JSON 里出现对象

    if isinstance(data.get("image"), str) and len(data["image"]) > MAX_IMAGE_B64:
        return 200, {"latex": "", "items": [], "count": 0, "source": src,
                     "engine": "formula-too-large", "latencyMs": 0,
                     "degraded": True, "reason": "IMAGE_TOO_LARGE"}
    img, mime = _extract_image(data, src)
    if not img:
        return 200, {"latex": "", "items": [], "count": 0, "source": src,
                     "engine": "formula-no-image", "latencyMs": 0,
                     "degraded": True, "reason": "NO_IMAGE"}
    got = llm.default_client().formula_latex(img, mime)
    if not got:
        return 200, {"latex": "", "items": [], "count": 0, "source": src,
                     "engine": "formula-degraded", "latencyMs": 0,
                     "degraded": True, "reason": "CLOUD_UNAVAILABLE"}
    items = got.get("items")
    if not isinstance(items, list):
        items = []
    return 200, {"latex": got.get("latex") or "", "items": items,
                 "count": int(got.get("count") or len(items)) if str(got.get("count", "")).isdigit()
                 else len(items),
                 "source": src, "engine": got.get("engine") or "qwen",
                 "latencyMs": int(got.get("latencyMs") or 0), "degraded": False}

# ---------------- 安全包装：依赖异常绝不变成 500 ----------------
# 故障注入（R5）发现：default_client() 抛、客户端方法抛、ocr_local 抛，
# 都会把异常直接抛给 HTTP 层。契约是「永不拒绝」，所以统一兜一层。


def handle_ocr(data: dict):
    """安全入口：_handle_ocr_body 抛任何异常都退回降级响应。"""
    try:
        return _handle_ocr_body(data)
    except Exception as e:  # noqa: BLE001
        return 200, {"text": str(data.get("text") or data.get("fallback_text") or ""),
                     "confidence": _conf(data.get("confidence", 0.5)),
                     "source": str(data.get("ref") or data.get("imageRef") or ""),
                     "engine": "ocr-error", "latencyMs": 0,
                     "degraded": True, "reason": f"INTERNAL_ERROR:{type(e).__name__}"}


def handle_asr(data: dict):
    try:
        return _handle_asr_body(data)
    except Exception as e:  # noqa: BLE001
        return 200, {"text": str(data.get("text") or data.get("fallback_text") or ""),
                     "confidence": _conf(data.get("confidence", 0.5)),
                     "source": str(data.get("ref") or ""),
                     "engine": "asr-error", "latencyMs": 0,
                     "degraded": True, "reason": f"INTERNAL_ERROR:{type(e).__name__}"}


def handle_formula(data: dict):
    try:
        return _handle_formula_body(data)
    except Exception as e:  # noqa: BLE001
        return 200, {"latex": "", "items": [], "count": 0,
                     "source": str(data.get("ref") or ""),
                     "engine": "formula-error", "latencyMs": 0,
                     "degraded": True, "reason": f"INTERNAL_ERROR:{type(e).__name__}"}
