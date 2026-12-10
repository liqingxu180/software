"""通义千问客户端（纯标准库，零第三方依赖）

职责边界（很重要）：
  · 本模块只负责「调模型、拿结果、做校验」
  · **溯源 src 不交给模型生成** —— 模型只输出片段索引 segs，由 _build_src() 拼装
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

# Token Plan 下可用的模型（见 backend/README.md「接入层」）；视觉/音频/omni 未见列出，
# 所以专属 Key 下这些能力**可能不可用**——拿不到就照常降级，不伪造。
TOKENPLAN_MODEL = "qwen3.8-flash"

# 分类固定，避免同一句话今天归"结论"明天归"待办"
SECTIONS = ["核心结论", "代码与复杂度", "我的疑问", "待办"]

OCR_TIMEOUT = 45
ASR_TIMEOUT = 90
FORMULA_TIMEOUT = 120
LLM_TIMEOUT = 60


def _env_key() -> str:
    """按优先级取 Key，与 rag.py 的 get_llm() 口径一致。

    顺序：STUDYFLOW_TOKENPLAN_KEY（sk-sp- 专属）→ STUDYFLOW_BAILIAN_KEY（按量付费）
          → DASHSCOPE_API_KEY（本项目早期变量名，保留兼容）
    """
    for name in ("STUDYFLOW_TOKENPLAN_KEY", "STUDYFLOW_BAILIAN_KEY", "DASHSCOPE_API_KEY"):
        v = (os.environ.get(name) or "").strip()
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
        if not self.available or not img_bytes:
            return None
        b64 = base64.b64encode(img_bytes).decode()
        body = {
            "model": self.ocr_model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                {"type": "text", "text": (
                    "把这张图片里的所有文字原样提取出来，保持原有换行与标点。"
                    '只输出 JSON：{"text":"提取到的全部文字","confidence":0到1之间的小数}'
                    "confidence 表示你对自己这次转写的把握。不要输出解释。"
                )},
            ]}],
            "max_tokens": 3000,
            "enable_thinking": False,   # OCR 也关：读图不需要长推理，实测可省一半延迟
        }
        code, data, ms = self._post("/chat/completions", body, OCR_TIMEOUT)
        if code != 200:
            return None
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
                "engine": f"qwen:{self.ocr_model}", "latencyMs": int(ms)}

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
        if not self.available or not img_bytes:
            return None
        b64 = base64.b64encode(img_bytes).decode()
        body = {
            "model": self.formula_model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                {"type": "text", "text": (
                    "这张图里有数学公式（可能是行列式、递推式、乘积等）。"
                    "请**只提取数学公式**，用 LaTeX 表示，按从上到下、从左到右的顺序逐条输出。"
                    "不要转写汉字正文和手写中文说明，只要公式本身。"
                    "每条公式占一行，前面标序号。不要加代码围栏。"
                )},
            ]}],
            "max_tokens": 2500,
            "enable_thinking": False,
        }
        code, data, ms = self._post("/chat/completions", body, FORMULA_TIMEOUT)
        if code != 200:
            return None
        try:
            raw = data["choices"][0]["message"]["content"].strip()
        except Exception:  # noqa: BLE001
            return None
        if "```" in raw:
            raw = max(raw.split("```"), key=len).lstrip("latex\n ")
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
                "engine": f"qwen:{self.formula_model}", "latencyMs": int(ms)}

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
        code, data, ms = self._post("/chat/completions", body, ASR_TIMEOUT)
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
                "engine": f"qwen:{self.asr_model}", "latencyMs": int(ms)}

    # ---------------- 融合（多模态核心） ----------------
    @staticmethod
    def _build_src(segments: list, idxs) -> str:
        """由**编排层**把片段索引翻译成出处字符串。模型不参与，杜绝编造出处。"""
        parts, seen = [], set()
        for i in idxs if isinstance(idxs, (list, tuple)) else [idxs]:
            try:
                n = int(i)
                if n < 0:            # ⚠️ 负索引在 Python 里合法，会静默取到最后一段
                    continue
                seg = segments[n]
            except (ValueError, TypeError, IndexError):
                continue
            if n in seen:
                continue
            seen.add(n)
            src = str(seg.get("source") or seg.get("type") or f"片段{n}")
            conf = seg.get("confidence")
            parts.append(f"{src}（置信度 {conf}）" if isinstance(conf, (int, float)) else src)
        return " + ".join(parts) if parts else "来源未标注"

    @staticmethod
    def _humanize(text: str, segments: list) -> str:
        """把模型爱写的「片段[0]」「片段 1」换成真实来源名。
        模型只知道编号，不知道来源名——所以这一步必须由我们做，且是确定性的。"""
        if not text:
            return text

        def repl(m):
            try:
                i = int(m.group(1))
                if i < 0:          # 负索引是合法的 Python 写法，但不是有效片段号
                    return m.group(0)
                seg = segments[i]
            except (ValueError, IndexError):
                return m.group(0)
            name = str(seg.get("source") or seg.get("type") or f"片段{i}")
            return f"「{name}」"

        return re.sub(r"片段\s*\[?\s*(\d+)\s*\]?", repl, text)

    def structure(self, segments: list, note_template: dict | None = None) -> dict | None:
        """多模态融合：多来源片段 → 结构化笔记。

        做四件事：去重 / 互补 / 按用途归类 / **冲突标记（不自己选）**
        返回 {title, sections:[{h,points[],src}], segmentCount, engine, conflicts[]}
        或 None（不可用/失败）——由调用方决定是否降级。
        """
        if not self.available or not segments:
            return None

        lines = []
        for i, s in enumerate(segments):
            src = s.get("source") or s.get("type") or f"片段{i}"
            conf = s.get("confidence")
            tag = f"{src}" + (f"（置信度 {conf}）" if isinstance(conf, (int, float)) else "")
            lines.append(f"[{i}] 来源={tag}\n    内容={s.get('text', '')}")
        seg_block = "\n".join(lines)
        want = "、".join(f"「{x}」" for x in SECTIONS)

        prompt = (
            "你是学习笔记整理器。下面是一节课里来自不同来源的片段，每段前面方括号是它的编号。\n\n"
            f"{seg_block}\n\n"
            "请完成四件事：\n"
            "1) 去重：同一事实在多个片段重复出现时，只保留一条，但要把重复的片段编号都记下来；\n"
            "2) 互补：一个片段只说了一半、另一个片段补全时，合并成一条完整表述；\n"
            f"3) 归类：按**用途**分节（不是按来源分），section 标题只能从这四类里选：{want}；\n"
            "4) 冲突：若两个片段对同一事实给出不一致（例如数值不同：一处 O(n)、另一处 O(log n)），"
            "**不要自己选哪个对**，把它们列进 conflicts。\n\n"
            "**铁律：同一条内容只能出现在一个 section 里**——不要既放进「我的疑问」又放进「待办」；"
            "若某片段既是疑问又需跟进，只保留在「待办」里。宁可少一节，不要重复。\n\n"
            "**另一条铁律：即使某片段在某一处与其他片段冲突，它里面不冲突的其他内容仍要保留。**"
            "（实测教训：曾因录音里一处 O(n)/O(log n) 存疑，把整段录音的内容全丢了。）"
            "冲突只影响那一处事实，不影响同段里的其他事实。\n\n"
            "严格输出 JSON，不要任何解释：\n"
            '{"title":"整篇标题",'
            '"sections":[{"h":"核心结论","points":["一条完整表述"],"segs":[0,2]}],'
            '"conflicts":[{"segs":[0,1],"reason":"简述哪里不一致"}]}\n'
            "要求：segs 里只能出现上面出现过的编号；没有冲突时 conflicts 给空数组。"
        )

        body = {
            "model": self.llm_model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 900,
            "temperature": 0.0,        # 0 温度：笔记要稳定可复现
            # ⚠️ 必须关思考：实测同一 prompt
            #    开思考 = 69,910 ms / 6,996 token（4 节）
            #    关思考 =  3,178 ms /   269 token（3 节，同样检出冲突）
            #    差 22 倍延迟、26 倍成本，交互式场景不可接受
            "enable_thinking": False,
        }
        code, data, ms = self._post("/chat/completions", body, LLM_TIMEOUT)
        if code != 200:
            return None
        try:
            raw = data["choices"][0]["message"]["content"]
        except Exception:  # noqa: BLE001
            return None
        obj = self._json_of(raw)
        if not obj:
            return None

        # ---- 校验与清洗：模型输出不可信，一律过一遍 ----
        title = obj.get("title")
        if not isinstance(title, str) or not title.strip():
            title = (note_template or {}).get("title") or "本节课笔记"

        sections = []
        for sec in obj.get("sections") or []:
            if not isinstance(sec, dict):
                continue
            h = sec.get("h")
            if not isinstance(h, str) or not h.strip():
                continue
            points = [str(p).strip() for p in (sec.get("points") or []) if str(p).strip()]
            if not points:
                continue
            src = self._build_src(segments, sec.get("segs") or [])
            sections.append({"h": h.strip()[:20], "points": points, "src": src})

        if not sections:
            return None   # 空结构等于失败，让调用方降级

        conflicts = []
        for c in obj.get("conflicts") or []:
            if not isinstance(c, dict):
                continue
            reason = str(c.get("reason") or "").strip()
            if not reason:
                continue
            conflicts.append({"src": self._build_src(segments, c.get("segs") or []),
                              "reason": self._humanize(reason, segments)[:200]})

        return {
            "title": title.strip()[:40],
            "sections": sections,
            "segmentCount": len(segments),
            "engine": f"qwen:{self.llm_model}",
            "conflicts": conflicts,
            "latencyMs": int(ms),
        }


def default_client() -> Qwen:
    return Qwen()
