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
  · `mode=local` 是**隐私模式**：端侧不可用/失败时**不静默上云**，
    返回 degraded=true + LOCAL_UNAVAILABLE / LOCAL_OCR_FAILED（H5，2026-12-18 审核）。
    要回落云端必须显式 `allow_cloud_fallback: true`，且成功响应带
    `uploaded_to_cloud: true` / `fallback_from: "local"`。
"""
from __future__ import annotations

import base64

import llm
import ocr_local

# 输入大小上限（base64 字符数）。超过直接降级，不解码、不外发。
# 参考：一张 4K JPEG 约 1–2 MB → base64 约 1.4–2.7 MB；30 秒 wav 约 1.5 MB → base64 2 MB。
MAX_IMAGE_B64 = 12 * 1024 * 1024      # 约 9 MB 原图
MAX_AUDIO_B64 = 48 * 1024 * 1024      # 约 36 MB 原音频
#: source 回显上限：data URI / 超长串不当 source（H7：曾把 12MB base64 原样回显）
MAX_SOURCE_LEN = 512


def _src_of(data: dict, *keys: str) -> str:
    """按顺序取第一个非空字符串作为溯源名；非字符串一律跳过（不产生对象）。

    data: URI 与超长串**不回显**（H7：曾被当 source 原样吐出 12MB）。
    """
    for k in keys:
        v = data.get(k)
        if isinstance(v, str) and v:
            if v.startswith("data:") or len(v) > MAX_SOURCE_LEN:
                return ""
            return v
    return ""


def _text_fallback(data: dict) -> str:
    """兜底文本只认**字符串**（M13：传 dict/list 时曾原样回显）。"""
    for k in ("text", "fallback_text"):
        v = data.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def _fallback_conf(data: dict) -> float:
    return _conf(data.get("confidence", data.get("fallback_confidence",
                   data.get("fallback_conf", 0.5))))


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


def _b64_len(v) -> int:
    """媒体字段里 base64 体的长度（data URI 只算逗号后的部分，否则算整串）。"""
    if not isinstance(v, str):
        return 0
    if v.startswith("data:"):
        _, _, body = v.partition(",")
        return len(body)
    return len(v)


def _too_large(data: dict, keys, limit: int) -> bool:
    """H7：大小守卫必须覆盖**所有**能承载媒体的字段。

    之前只查 data["image"] / data["audio"]，于是 imageRef / image_ref / image_data /
    ref / audio_data 都能绕过。
    """
    return any(_b64_len(data.get(k)) > limit for k in keys)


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
    """POST /ocr。有图真识别；`mode=local` 走端侧（隐私模式，失败不静默上云）。"""
    text = _text_fallback(data)
    conf = _fallback_conf(data)
    src = _src_of(data, "imageRef", "ref", "image_ref")

    if _too_large(data, ("image", "imageRef", "image_ref", "ref", "image_data"),
                  MAX_IMAGE_B64):
        return 200, {"text": text, "confidence": conf, "source": src,
                     "engine": "ocr-too-large", "latencyMs": 0,
                     "degraded": True, "reason": "IMAGE_TOO_LARGE"}
    img, mime = _extract_image(data, src)
    mode = str(data.get("mode") or "cloud").lower()

    if img and mode == "local":
        got = ocr_local.ocr_local(img, ".png" if "png" in mime else ".jpg")
        if got and got.get("text"):
            return 200, _text_result(got, src, "on-device")
        # H5：隐私模式 —— 端侧不可用/失败时**绝不静默上云**。
        # 只有显式 allow_cloud_fallback: true 才回落，且回落结果要带标记。
        if data.get("allow_cloud_fallback") is not True:
            avail = ocr_local.available()
            return 200, {"text": text, "confidence": conf, "source": src,
                         "engine": "local-unavailable" if not avail else "local-failed",
                         "latencyMs": 0, "degraded": True,
                         "reason": "LOCAL_UNAVAILABLE" if not avail else "LOCAL_OCR_FAILED",
                         "uploaded_to_cloud": False}

    if img:
        got = llm.default_client("multimodal").ocr_image(img, mime)
        if got and got.get("text"):
            out = _text_result(got, src)
            if mode == "local":
                out["fallback_from"] = "local"
                out["uploaded_to_cloud"] = True
            return 200, out

    return 200, {"text": text, "confidence": conf, "source": src,
                 "engine": "cloud-ocr-stub", "latencyMs": 0,
                 "degraded": not bool(text), "reason": "" if text else "NO_OCR_BACKEND"}


def _handle_asr_body(data: dict):
    """POST /asr。有音频真转写；否则回「语音后置」。"""
    text = _text_fallback(data)
    conf = _fallback_conf(data)
    src = _src_of(data, "audioRef", "ref", "audio_ref", "image_ref")
    if _too_large(data, ("audio", "audio_data", "audioRef", "audio_ref", "ref"),
                  MAX_AUDIO_B64):
        return 200, {"text": text, "confidence": conf, "source": src,
                     "engine": "asr-too-large", "latencyMs": 0,
                     "degraded": True, "reason": "AUDIO_TOO_LARGE"}
    au, fmt = _extract_audio(data, src)
    if au:
        got = llm.default_client("multimodal").asr_audio(au, fmt)
        if got and got.get("text"):
            return 200, _text_result(got, src)
    return 200, {"text": text, "confidence": conf, "source": src,
                 "engine": "asr-postponed", "latencyMs": 0,
                 "degraded": True, "reason": "ASR_POSTPONED"}


def _handle_formula_body(data: dict):
    """POST /formula。公式 → LaTeX（专用 prompt，与 /ocr 不同）。"""
    src = _src_of(data, "imageRef", "ref", "image_ref")

    if _too_large(data, ("image", "imageRef", "image_ref", "ref", "image_data"),
                  MAX_IMAGE_B64):
        return 200, {"latex": "", "items": [], "count": 0, "source": src,
                     "engine": "formula-too-large", "latencyMs": 0,
                     "degraded": True, "reason": "IMAGE_TOO_LARGE"}
    img, mime = _extract_image(data, src)
    if not img:
        return 200, {"latex": "", "items": [], "count": 0, "source": src,
                     "engine": "formula-no-image", "latencyMs": 0,
                     "degraded": True, "reason": "NO_IMAGE"}
    got = llm.default_client("multimodal").formula_latex(img, mime)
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
# M12（审核）：异常路径也要用同一套 _src_of/_fallback_conf，否则 Android 的
# snake_case 字段（image_ref/audio_ref/fallback_conf）在这条路上会丢。


def handle_ocr(data: dict):
    """安全入口：_handle_ocr_body 抛任何异常都退回降级响应。"""
    try:
        return _handle_ocr_body(data)
    except Exception as e:  # noqa: BLE001
        return 200, {"text": _text_fallback(data),
                     "confidence": _fallback_conf(data),
                     "source": _src_of(data, "imageRef", "ref", "image_ref"),
                     "engine": "ocr-error", "latencyMs": 0,
                     "degraded": True, "reason": f"INTERNAL_ERROR:{type(e).__name__}"}


def handle_asr(data: dict):
    try:
        return _handle_asr_body(data)
    except Exception as e:  # noqa: BLE001
        return 200, {"text": _text_fallback(data),
                     "confidence": _fallback_conf(data),
                     "source": _src_of(data, "audioRef", "ref", "audio_ref", "image_ref"),
                     "engine": "asr-error", "latencyMs": 0,
                     "degraded": True, "reason": f"INTERNAL_ERROR:{type(e).__name__}"}


def handle_formula(data: dict):
    try:
        return _handle_formula_body(data)
    except Exception as e:  # noqa: BLE001
        return 200, {"latex": "", "items": [], "count": 0,
                     "source": _src_of(data, "imageRef", "ref", "image_ref"),
                     "engine": "formula-error", "latencyMs": 0,
                     "degraded": True, "reason": f"INTERNAL_ERROR:{type(e).__name__}"}
