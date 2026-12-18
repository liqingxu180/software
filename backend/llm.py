"""通义千问客户端（纯标准库，零第三方依赖）

职责边界（很重要）：
  · 本模块只负责「调模型、拿结果、做校验」
  · 本模块只做**单模态识别**（图/音/公式）；多源融合在 `server.build_structure`（rag.py）
  —— 那里的 src 同样由本地 chunk 拼，不由模型生成（A-W2-4 铁律②）
    原因：模型生成的出处可能是编的，而溯源是本产品最核心的承诺
  · **永不抛异常** —— 失败一律返回降级结果（degraded/reason），契约要求「永不 reject」

环境变量：
  DASHSCOPE_API_KEY   必填；不设则 available=False，调用方回退 Mock
  DASHSCOPE_BASE_URL  选填，默认国内站
  QWEN_OCR_MODEL      选填，默认 qwen3.8-flash（实测手写 82.6% / 印刷体 95.5%）
  QWEN_LLM_MODEL      选填，默认 qwen3.8-flash
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request

# ---- 两套端点（与 rag.py 对齐）------------------------------------------
# 按量付费（sk- 开头）：公共兼容端点，模型最全（视觉/音频/omni 都在）
DEFAULT_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
# Token Plan 专属（sk-sp- 开头）：专属兼容端点，**只有文本类模型**
TOKENPLAN_BASE = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"

DEFAULT_OCR_MODEL = "qwen3.8-flash"
DEFAULT_ASR_MODEL = "qwen3.8-omni-flash"   # 非流式音频输入（实测 90.7%）
DEFAULT_FORMULA_MODEL = "qwen3-vl-plus"    # 公式→LaTeX（实测条目级 ≈93%）
DEFAULT_LLM_MODEL = "qwen3.8-flash"

# 备用模型（仅在 429 限流 / 5xx 时切换；与 rag.py 的策略一致）
TOKENPLAN_FALLBACKS = ["qwen3.8-max", "deepseek-v4-pro"]
DEFAULT_OCR_FALLBACKS = ["qwen3-vl-plus"]
DEFAULT_ASR_FALLBACKS = ["qwen3.5-omni-flash"]
DEFAULT_FORMULA_FALLBACKS = ["qwen3.5-ocr", "qwen3.8-flash"]
RETRY_BACKOFF = 1.2

# Token Plan 下可用的模型（见 backend/README.md「接入层」）；视觉/音频/omni 未见列出，
# 所以专属 Key 下这些能力**可能不可用**——拿不到就照常降级，不伪造。
TOKENPLAN_MODEL = "qwen3.8-flash"

# 分类固定，避免同一句话今天归"结论"明天归"待办"

OCR_TIMEOUT = 45
ASR_TIMEOUT = 90
FORMULA_TIMEOUT = 120
LLM_TIMEOUT = 60


def _env_key(capability: str = "text") -> str:
    """按能力取 Key。

    文本（/structure）：与 rag.py 的 get_llm() 口径一致，Token Plan 优先
      （顺序：STUDYFLOW_TOKENPLAN_KEY → STUDYFLOW_BAILIAN_KEY → DASHSCOPE_API_KEY）
    多模态（/ocr /asr /formula）：**视觉/音频模型只保证在按量付费公共端点上**，
      所以两套 Key 都在时优先 STUDYFLOW_BAILIAN_KEY（非 sk-sp-）；
      否则退回 Token Plan（专属端点可能没有这些模型，拿不到就降级，不伪造）。
    """
    tp = (os.environ.get("STUDYFLOW_TOKENPLAN_KEY") or "").strip()
    bl = (os.environ.get("STUDYFLOW_BAILIAN_KEY") or "").strip()
    legacy = (os.environ.get("DASHSCOPE_API_KEY") or "").strip()
    if capability == "multimodal":
        if bl and not bl.startswith("sk-sp-"):
            return bl
        for v in (tp, bl, legacy):
            if v:
                return v
        return ""
    for v in (tp, bl, legacy):
        if v:
            return v
    return ""


def _env_base(key: str) -> str:
    """Key 前缀决定端点：sk-sp- 必须配 Token Plan 专属地址，否则 401/403。"""
    forced = (os.environ.get("DASHSCOPE_BASE_URL") or "").strip()
    if forced:
        return forced.rstrip("/")
    return TOKENPLAN_BASE if key.startswith("sk-sp-") else DEFAULT_BASE


class Qwen:
    """一层薄封装。没有 key 时 available=False，所有方法返回 None。"""

    def __init__(self, key: str | None = None, base: str | None = None,
                 ocr_model: str | None = None, llm_model: str | None = None):
        self.key = (key if key is not None else _env_key()).strip()
        self.base = (base or _env_base(self.key)).rstrip("/")
        self.tokenplan = self.key.startswith("sk-sp-") or "token-plan" in self.base
        # 专属端点只有文本类模型：视觉/音频模型名在那边可能不存在。
        # 这里不硬编码猜测，而是把模型名留给环境变量覆盖，取不到就降级。
        if self.tokenplan:
            self.ocr_model = ocr_model or os.environ.get("QWEN_OCR_MODEL") or TOKENPLAN_MODEL
            self.asr_model = os.environ.get("QWEN_ASR_MODEL") or TOKENPLAN_MODEL
            self.formula_model = os.environ.get("QWEN_FORMULA_MODEL") or TOKENPLAN_MODEL
            self.llm_model = llm_model or os.environ.get("QWEN_LLM_MODEL") or TOKENPLAN_MODEL
        else:
            self.ocr_model = ocr_model or os.environ.get("QWEN_OCR_MODEL") or DEFAULT_OCR_MODEL
            self.asr_model = os.environ.get("QWEN_ASR_MODEL") or DEFAULT_ASR_MODEL
            self.formula_model = os.environ.get("QWEN_FORMULA_MODEL") or DEFAULT_FORMULA_MODEL
            self.llm_model = llm_model or os.environ.get("QWEN_LLM_MODEL") or DEFAULT_LLM_MODEL
        lb = TOKENPLAN_FALLBACKS if self.tokenplan else []
        self.ocr_models = [self.ocr_model] + (lb or DEFAULT_OCR_FALLBACKS)
        self.asr_models = [self.asr_model] + (lb or DEFAULT_ASR_FALLBACKS)
        self.formula_models = [self.formula_model] + (lb or DEFAULT_FORMULA_FALLBACKS)

    @property
    def available(self) -> bool:
        return bool(self.key)

    # ---------------- 底层 ----------------
    def _post(self, path: str, body: dict, timeout: int) -> tuple[int, dict, float]:
        if not self.available:
            return 0, {"err": "no-api-key"}, 0.0
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={"Authorization": f"Bearer {self.key}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        t = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read()), (time.perf_counter() - t) * 1000
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode()[:300]
            except Exception:  # noqa: BLE001
                detail = ""
            return e.code, {"err": f"http-{e.code}: {detail}"}, (time.perf_counter() - t) * 1000
        except Exception as e:  # noqa: BLE001  —— 网络/超时/解析全兜住，绝不抛
            return -1, {"err": f"{type(e).__name__}: {str(e)[:200]}"}, (time.perf_counter() - t) * 1000

    @staticmethod
    def _json_of(text: str) -> dict | None:
        """从模型输出里抽 JSON —— 容忍前后有解释文字或代码围栏"""
        if not text:
            return None
        t = text.strip()
        if "```" in t:
            blocks = t.split("```")
            t = max(blocks, key=len)
            t = re.sub(r"^\s*(json|JSON)\s*", "", t)
        i, j = t.find("{"), t.rfind("}")
        if i < 0 or j <= i:
            return None
        try:
            return json.loads(t[i:j + 1])
        except Exception:  # noqa: BLE001
            return None

    # ---------------- OCR ----------------
    def ocr_image(self, img_bytes: bytes, mime: str = "image/png") -> dict | None:
        """图片 → 文字。返回 {text, confidence, engine, latencyMs} 或 None（不可用/失败）。"""
        res = self._vision_call(self.ocr_model, img_bytes, mime,
            "把这张图片里的所有文字原样提取出来，保持原有换行与标点。"
            '只输出 JSON：{"text":"提取到的全部文字","confidence":0到1之间的小数}'
            "confidence 表示你对自己这次转写的把握。不要输出解释。",
            3000, self.ocr_models, OCR_TIMEOUT)
        if res is None:
            return None
        data, ms, _used = res
        try:
            raw = data["choices"][0]["message"]["content"]
        except Exception:  # noqa: BLE001
            return None
        obj = self._json_of(raw)
        if obj and isinstance(obj.get("text"), str):
            text = obj["text"]
            conf = obj.get("confidence", 0.85)
        else:
            # 模型没给 JSON：退回「整段当文字」，置信度取保守默认值
            text, conf = raw.strip(), 0.85
        try:
            conf = float(conf)
        except Exception:  # noqa: BLE001
            conf = 0.85
        if conf != conf or conf < 0 or conf > 1:  # NaN / 越界
            conf = 0.85
        return {"text": text, "confidence": round(conf, 4),
                "engine": f"qwen:{_used}", "latencyMs": int(ms)}

    def _b64_or_none(self, img_bytes: bytes) -> str | None:
        """OCR/公式共用的守卫 + base64 编码（原先两处逐字重复）。"""
        if not self.available or not img_bytes:
            return None
        return base64.b64encode(img_bytes).decode()

    def _vision_call(self, model: str, img_bytes: bytes, mime: str, prompt: str,
                     max_tokens: int, models: list[str], timeout: int):
        """守卫 + base64 + 构造视觉请求 + 发请求（OCR/公式共用的整套样板）。

        返回 (code, data, ms, used_model)，图片不可用时返回 None。
        """
        b64 = self._b64_or_none(img_bytes)
        if b64 is None:
            return None
        body = self._vision_body(model, f"data:{mime};base64,{b64}", prompt, max_tokens)
        code, data, ms, used = self._chat(body, models, timeout)
        if code != 200:
            return None
        return data, ms, used

    def _chat(self, body: dict, models: list[str], timeout: int):
        """带备用模型的对话请求（三个能力共用，去掉重复的 lambda 样板）。"""
        return self._post_models("/chat/completions", lambda m: {**body, "model": m},
                                 models, timeout)

    @staticmethod
    def _vision_body(model: str, data_uri: str, prompt: str, max_tokens: int) -> dict:
        """视觉请求体（OCR 与公式共用；两者只有 prompt 与 max_tokens 不同）。"""
        return {
            "model": model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": data_uri}},
                {"type": "text", "text": prompt},
            ]}],
            "max_tokens": max_tokens,
            "enable_thinking": False,   # 读图/公式都不需要长推理，实测省一半延迟
        }

    def _post_models(self, path: str, make_body, models: list[str],
                     timeout: int) -> tuple[int, dict, float, str]:
        """按 models 顺序尝试；只在 429/5xx 时换下一个（4xx 参数错不重试）。

        返回 (code, data, ms, 实际用到的模型名)。
        """
        last = (0, {"err": "no-model"}, 0.0)
        for i, m in enumerate(models):
            code, data, ms = self._post(path, make_body(m), timeout)
            last = (code, data, ms)
            if code == 200:
                return code, data, ms, m
            retryable = code in (429, 500, 502, 503, 504) or code == -1
            if retryable and i + 1 < len(models):
                time.sleep(min(RETRY_BACKOFF * (i + 1), 4.0))
                continue
            return code, data, ms, m
        return last[0], last[1], last[2], models[-1]

    # ---------------- 公式 → LaTeX ----------------
    def formula_latex(self, img_bytes: bytes, mime: str = "image/jpeg") -> dict | None:
        """图片里的数学公式 → LaTeX（只提公式，不转写正文汉字）。

        为什么单独一个方法而不是复用 ocr_image：
          **prompt 完全不同**。实测同一张公式页：
            · 通用「提取所有文字」→ 字符级 0%（模型被迫转写课本正文，公式结构丢失）
            · 「只提取公式 + LaTeX」→ **条目级 ≈93%**（15 条核 14 条结构正确）
          所以公式必须走专用 prompt + 强视觉模型（qwen3-vl-plus）。

        这一路天然需要人工核对，但**它是四类里唯一能自动数值验错的**：
        抽出的行列式/递推式可代入数值算一遍，算不得就是错的（见 A-W2-3 §二·十）。
        """
        res = self._vision_call(self.formula_model, img_bytes, mime,
            "这张图里有数学公式（可能是行列式、递推式、乘积等）。"
            "请**只提取数学公式**，用 LaTeX 表示，按从上到下、从左到右的顺序逐条输出。"
            "不要转写汉字正文和手写中文说明，只要公式本身。"
            "每条公式占一行，前面标序号。不要加代码围栏。",
            2500, self.formula_models, FORMULA_TIMEOUT)
        if res is None:
            return None
        data, ms, _used = res
        try:
            raw = data["choices"][0]["message"]["content"].strip()
        except Exception:  # noqa: BLE001
            return None
        if "```" in raw:
            # H6（2026-12-18 审核）：lstrip("latex\n ") 是**字符集合**，不是前缀。
            # 模型回 "```latex\nx = 1\n```" 会被剥成 "= 1"（x 被当成标签字符吃掉）。
            # 正确做法：只去掉围栏后的**语言标签行**（latex/tex/math），
            # 绝不能碰公式本身的首字符。
            block = max(raw.split("```"), key=len)
            lines = block.splitlines()
            if lines and lines[0].strip().lower() in ("latex", "tex", "math"):
                lines = lines[1:]
            raw = "\n".join(lines).strip("\n")
        # 拆成条目：**不能按行拆** —— 一个 vmatrix 会跨很多行。
        # 规则：累积行，直到「花括号配平 且 \begin/\end 配对 且 不以 \ 续行」才收一条。
        items = []
        buf = []
        depth = 0
        env_depth = 0
        for ln in raw.splitlines():
            t = re.sub(r"^\s*\d+\s*[\.、)]\s*", "", ln).strip()
            if not t or t.startswith("```"):
                continue
            buf.append(t)
            depth += t.count("{") - t.count("}")
            env_depth += len(re.findall(r"\\begin\{", t)) - len(re.findall(r"\\end\{", t))
            continues = t.endswith("\\\\")
            if depth <= 0 and env_depth <= 0 and not continues:
                items.append(" ".join(buf))
                buf, depth, env_depth = [], 0, 0
        if buf:
            items.append(" ".join(buf))
        items = [it for it in items if it.strip()]
        if not items:
            return None
        return {"latex": raw, "items": items, "count": len(items),
                "engine": f"qwen:{_used}", "latencyMs": int(ms)}

    # ---------------- ASR ----------------
    def asr_audio(self, audio_bytes: bytes, fmt: str = "wav") -> dict | None:
        """音频 → 文字。**非流式**：走 omni 模型的多模态能力，一次请求一次返回。

        为什么不用 `qwen3-asr-flash-realtime`：那个是流式（WebSocket 分片推流），
        要另建通道；而接口模型是「一次请求一次返回」，omni 的 input_audio 正好匹配。

        实测（2026-12-04，25.6 秒中文 wav，107 字标准答案）：
          qwen3.8-omni-flash  **90.7%**  2505 ms
          qwen3.5-omni-flash   90.7%     2141 ms  ← 同准确率、快 15%
          qwen3-omni-flash     88.8%     1726 ms
          qwen3.5-omni-plus    89.7%     2211 ms
          端侧 Windows zh-CN   44.9%（对照）
        阈值 字准确率≥85% → 云端过。
        """
        if not self.available or not audio_bytes:
            return None
        b64 = base64.b64encode(audio_bytes).decode()
        mime = "audio/wav" if fmt.lower() in ("wav", "wave") else f"audio/{fmt.lower()}"
        uri = f"data:{mime};base64,{b64}"
        body = {
            "model": self.asr_model,
            "messages": [{"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": uri}},
                {"type": "text", "text": (
                    "把这段音频里的内容原样转写成文字，保持标点与换行。"
                    "只输出转写结果，不要解释、不要加引号。"
                )},
            ]}],
            "max_tokens": 4000,
            "enable_thinking": False,
        }
        code, data, ms, _used = self._chat(body, self.asr_models, ASR_TIMEOUT)
        if code != 200:
            return None
        try:
            text = data["choices"][0]["message"]["content"].strip()
        except Exception:  # noqa: BLE001
            return None
        if not text:
            return None
        # omni 不返回字级置信度，取保守默认值 0.85（落进标黄区下沿，
        # 让 UI 倾向提示核对 —— 实测 90.7% 意味着约每 10 字错 1 字）
        return {"text": text, "confidence": 0.85,
                "engine": f"qwen:{_used}", "latencyMs": int(ms)}


# ---------------- 工厂 ----------------
# 必须是**模块级**函数：media_api.py 的 /ocr、/asr、/formula 都调 `llm.default_client("multimodal")`。
# （曾经误放进类里当 staticmethod，三处调用会 AttributeError —— test_llm_endpoints 有回归断言）
def default_client(capability: str = "multimodal") -> Qwen:
    """默认客户端：Key 与端点由环境变量决定（见 _env_key / _env_base）。

    默认 capability="multimodal"（/ocr /asr /formula 用）：
      两套 Key 都在时优先按量付费端点（视觉/音频模型只在公共端点）；
      只有 Token Plan 时退到它（可能拿不到视觉/音频 → 降级，不伪造）。
    文本（/structure 走 rag.get_llm，不经这里）若要显式请求：default_client("text")
      → Token Plan 优先。
    """
    key = _env_key(capability)
    return Qwen(key=key) if key else Qwen()

