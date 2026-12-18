"""最小 RAG 内核：分块 + 向量 + 检索。

设计约束（S4–S5 全开发版）：
- **纯标准库**，零第三方依赖。
- 默认使用 HashingEmbedder（字符 n-gram 哈希，256 维，零外部依赖）。
- 设置环境变量 STUDYFLOW_BAILIAN_KEY 后自动切换 BailianEmbedder
  （阿里云百炼 dashscope text-embedding-v2，1536 维，含网络超时与优雅降级）。
- 阿里云百炼 Token Plan 专属 Key（`sk-sp-` 开头）只能通过
  `STUDYFLOW_TOKENPLAN_KEY` 配置，走 Token Plan 专属兼容端点；
  它**不能**用于百炼按量付费的 embedding/generation 端点（会 401/403）。
  未设置时 /structure 仍然降级本地拼装，绝不伪造。
- 嵌入替换点只有一处：调用 `get_embedder()` 工厂函数即可。
"""

from __future__ import annotations

import hashlib
import json as _json
import math
import os
import re
import time
import unicodedata
import urllib.error
import urllib.request
from typing import Sequence

DIM = 256
BAILIAN_DIM = 1536

BAILIAN_URL = "https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding"
BAILIAN_MODEL = "text-embedding-v2"
BAILIAN_MAX_BATCH = 25
BAILIAN_TIMEOUT = 15  # seconds

# 文本生成（LLM）：用于 /structure 真 AI 整理（溯源仍由本地块拼）。
# 主模型 qwen-flash（ cheapest、实测可用）；某模型 429 限流时按序切换备选模型
# （百炼限流按主账号×模型独立计算，官方最佳实践即「遇限流换备选模型」）。
BAILIAN_LLM_URL = "https://dashscope.aliyuncs.com/api/v1/services/aigc/text-generation/generation"
BAILIAN_LLM_MODEL = "qwen-flash"
BAILIAN_LLM_FALLBACK_MODELS = ["qwen-plus", "qwen-turbo", "qwen-max"]
BAILIAN_LLM_TIMEOUT = 30  # seconds
# 免费额度 QPS 较紧：对 5xx / 网络抖动做有限退避重试（仍失败则降级本地）。
BAILIAN_LLM_MAX_RETRIES = 2
BAILIAN_LLM_RETRY_BACKOFF = 1.5  # seconds，线性递增

# 阿里云百炼 Token Plan（2026-12 接入）：专属 sk-sp- Key + 专属兼容端点，
# 与按量付费 Key/Base URL 严格隔离，错配会 401/403 或走按量计费通道。
# 实测可用模型：qwen3.8-flash（推荐）／qwen3.8-max／deepseek-v4-pro 等；
# 旧 qwen-flash/qwen-plus 在 Token Plan 下返回 model_not_found（404）。
TOKENPLAN_LLM_URL = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions"
TOKENPLAN_LLM_MODEL = "qwen3.8-flash"
TOKENPLAN_LLM_FALLBACK_MODELS = ["qwen3.8-max", "deepseek-v4-pro"]
TOKENPLAN_LLM_TIMEOUT = 30
TOKENPLAN_LLM_MAX_RETRIES = 2
TOKENPLAN_LLM_RETRY_BACKOFF = 1.5
TOKENPLAN_KEY_ENV = "STUDYFLOW_TOKENPLAN_KEY"


def normalize(text: str) -> str:
    """全角转半角 + 小写，避免「ＡＢＣ」和「abc」被当成两个词。"""
    return unicodedata.normalize("NFKC", text or "").lower()


def ngrams(text: str, sizes=(1, 2, 3)) -> list[str]:
    """字符 n-gram。中文按字切、英文按字符切，不依赖分词器。"""
    t = re.sub(r"\s+", "", normalize(text))
    out: list[str] = []
    for n in sizes:
        if len(t) < n:
            continue
        out.extend(t[i : i + n] for i in range(len(t) - n + 1))
    return out


class HashingEmbedder:
    """零依赖 embedder：n-gram 哈希到固定维度，带符号桶，L2 归一化。"""

    name = "hashing-ngram-256"

    def __init__(self, dim: int = DIM) -> None:
        self.dim = dim

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for g in ngrams(text):
            h = int.from_bytes(hashlib.blake2b(g.encode("utf-8"), digest_size=8).digest(), "big")
            idx = h % self.dim
            sign = 1.0 if (h >> 63) & 1 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / norm for x in vec]


class BailianEmbedder:
    """阿里云百炼 text-embedding API adapter。

    - 读取环境变量 STUDYFLOW_BAILIAN_KEY 作为 API Key。
    - 每次 API 调用批量发送（最多 25 条），单条通过 embed_batch 走统一路径。
    - 网络错误或鉴权失败自动降级回 HashingEmbedder，打印告警但不抛死。
    - 返回 1536 维向量并做 L2 归一化，与 HashingEmbedder 的归一化约定一致。
    """

    name = "bailian-text-embedding-v2"

    def __init__(self, api_key: str | None = None, timeout: int = BAILIAN_TIMEOUT) -> None:
        self.api_key = api_key or os.environ.get("STUDYFLOW_BAILIAN_KEY", "")
        self.timeout = timeout
        self._fallback: HashingEmbedder | None = None

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def embed(self, text: str) -> list[float]:
        results = self.embed_batch([text])
        return results[0] if results else self._fallback_embed(text)

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        """批量获取向量；单条失败回落到 HashingEmbedder。"""
        if not self.api_key:
            return [self._fallback_embed(t) for t in texts]
        results: list[list[float]] = []
        for i in range(0, len(texts), BAILIAN_MAX_BATCH):
            batch = list(texts[i : i + BAILIAN_MAX_BATCH])
            try:
                body = _json.dumps({"model": BAILIAN_MODEL, "input": {"texts": batch}}).encode("utf-8")
                req = urllib.request.Request(
                    BAILIAN_URL,
                    data=body,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = _json.loads(resp.read().decode("utf-8"))
                embeddings = data.get("output", {}).get("embeddings", [])
                if not embeddings:
                    raise RuntimeError("empty embeddings in Bailian response")
                # 对每个向量做 L2 归一化
                for emb in embeddings:
                    vec = emb["embedding"]
                    norm = math.sqrt(sum(x * x for x in vec))
                    if norm:
                        vec = [x / norm for x in vec]
                    results.append(vec)
            except Exception as exc:
                print(f"[BailianEmbedder] API 调用失败：{exc}；batch {len(batch)} 条退回哈希。")
                results.extend(self._fallback_embed(t) for t in batch)
        return results

    def _fallback_embed(self, text: str) -> list[float]:
        if self._fallback is None:
            self._fallback = HashingEmbedder(dim=DIM)
        return self._fallback.embed(text)


def get_embedder() -> HashingEmbedder | BailianEmbedder:
    """工厂：根据环境变量选择嵌入器。

    - STUDYFLOW_BAILIAN_KEY 非空且不是 sk-sp- → BailianEmbedder（1536 维，调百炼 API）
    - 否则 → HashingEmbedder（256 维，n-gram 哈希）
    注意：Token Plan 专属 Key（sk-sp-）不支持百炼按量付费 embedding 端点，
    即使误填进 STUDYFLOW_BAILIAN_KEY 也不在此处使用，而是优雅降级哈希。
    """
    # M2（2026-12-18 审核）：早期变量名 DASHSCOPE_API_KEY 与 llm.py 保持一致地兼容
    key = (os.environ.get("STUDYFLOW_BAILIAN_KEY", "")
           or os.environ.get("DASHSCOPE_API_KEY", ""))
    if key and not key.startswith("sk-sp-"):
        return BailianEmbedder(api_key=key)
    return HashingEmbedder(dim=DIM)


class BailianLLM:
    """阿里云百炼 qwen 文本生成 adapter（主 qwen-flash，429 自动切换备选模型）。

    - 读环境变量 STUDYFLOW_BAILIAN_KEY；无 Key/网络/解析失败一律返回 None，
      由调用方降级到本地拼装，绝不抛死、绝不伪造。
    - 溯源（src）不由模型生成：调用方只用模型产出的标题/小节/要点文本，
      src 仍从本地 chunk 拼（A-W2-4 铁律②）。
    """

    def __init__(self, api_key: str | None = None, timeout: int = BAILIAN_LLM_TIMEOUT,
                 model: str = BAILIAN_LLM_MODEL,
                 max_retries: int = BAILIAN_LLM_MAX_RETRIES,
                 retry_backoff: float = BAILIAN_LLM_RETRY_BACKOFF,
                 fallback_models: Sequence[str] = BAILIAN_LLM_FALLBACK_MODELS) -> None:
        self.api_key = api_key or os.environ.get("STUDYFLOW_BAILIAN_KEY", "")
        self.timeout = timeout
        self.model = model
        self.name = f"bailian-{model}"
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.fallback_models = list(fallback_models)
        self.last_model: str | None = None  # 最近一次成功实际使用的模型

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def generate(self, prompt: str, system: str = "") -> str | None:
        """返回模型文本；任何失败返回 None（调用方降级）。

        模型级容错：主模型 429 限流 → 按序切换备选模型（百炼官方最佳实践）；
        单模型 5xx/网络抖动 → 有限退避重试；鉴权/参数/解析错误立即降级，绝不抛死。
        成功时记录 self.last_model 供调用方标注真实 engine。
        """
        if not self.api_key:
            return None
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        models = [self.model] + [m for m in self.fallback_models if m != self.model]
        for model in models:
            body = _json.dumps({
                "model": model,
                "input": {"messages": messages},
                "parameters": {"result_format": "message"},
            }).encode("utf-8")
            for attempt in range(self.max_retries + 1):
                try:
                    req = urllib.request.Request(
                        BAILIAN_LLM_URL, data=body,
                        headers={"Authorization": f"Bearer {self.api_key}",
                                 "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                        data = _json.loads(resp.read().decode("utf-8"))
                    out = data.get("output", {})
                    choices = out.get("choices") or []
                    content = choices[0].get("message", {}).get("content") if choices else out.get("text")
                    if content:
                        self.last_model = model
                        return content
                    break  # 空响应 → 换备选模型
                except urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        print(f"[BailianLLM] {model} 限流(429)，切换备选模型。", flush=True)
                        break  # 换下一个模型
                    if exc.code in (500, 502, 503, 504) and attempt < self.max_retries:
                        time.sleep(self.retry_backoff * (attempt + 1))
                        continue
                    print(f"[BailianLLM] API 调用失败：HTTP {exc.code}；降级本地拼装。", flush=True)
                    return None
                except urllib.error.URLError as exc:
                    if attempt < self.max_retries:
                        time.sleep(self.retry_backoff * (attempt + 1))
                        continue
                    print(f"[BailianLLM] 网络失败：{exc}；降级本地拼装。", flush=True)
                    return None
                except Exception as exc:  # noqa: BLE001
                    print(f"[BailianLLM] API 调用失败：{exc}；降级本地拼装。", flush=True)
                    return None
        print("[BailianLLM] 所有模型均限流/无响应；降级本地拼装。", flush=True)
        return None


class TokenPlanLLM:
    """阿里云百炼 Token Plan 文本生成 adapter（OpenAI 兼容 /chat/completions）。

    - 读环境变量 STUDYFLOW_TOKENPLAN_KEY（sk-sp- 专属 Key）；若 Key 误填进
      STUDYFLOW_BAILIAN_KEY 且以 sk-sp- 开头，也兼容读取。
    - 专属 Key 必须与 Token Plan 专属 Base URL 配套，不能复用按量付费端点；
      错配会 401/403 或走按量计费通道（官方明文警告）。
    - 主模型 qwen3.8-flash，429 限流 → qwen3.8-max → deepseek-v4-pro；
      5xx/网络抖动有限退避；鉴权/参数/解析失败立即降级，绝不抛死、绝不伪造。
    - 与 BailianLLM 同契约：generate(prompt, system)→str|None、ready、last_model。
      溯源（src）仍由调用方从本地 chunk 拼，不用模型生成（A-W2-4 铁律②）。
    """

    name = "tokenplan-qwen3.8-flash"

    def __init__(self, api_key: str | None = None, timeout: int = TOKENPLAN_LLM_TIMEOUT,
                 model: str = TOKENPLAN_LLM_MODEL,
                 max_retries: int = TOKENPLAN_LLM_MAX_RETRIES,
                 retry_backoff: float = TOKENPLAN_LLM_RETRY_BACKOFF,
                 fallback_models: Sequence[str] = TOKENPLAN_LLM_FALLBACK_MODELS) -> None:
        self.api_key = (
            api_key
            or os.environ.get(TOKENPLAN_KEY_ENV, "")
            or os.environ.get("STUDYFLOW_BAILIAN_KEY", "")
            or os.environ.get("DASHSCOPE_API_KEY", "")   # R5：get_llm() 认这个变量，这里也要认
        )
        self.timeout = timeout
        self.model = model
        self.name = f"tokenplan-{model}"
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.fallback_models = list(fallback_models)
        self.last_model: str | None = None

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def generate(self, prompt: str, system: str = "") -> str | None:
        if not self.api_key:
            return None
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        models = [self.model] + [m for m in self.fallback_models if m != self.model]
        for model in models:
            body = _json.dumps({"model": model, "messages": messages}).encode("utf-8")
            for attempt in range(self.max_retries + 1):
                try:
                    req = urllib.request.Request(
                        TOKENPLAN_LLM_URL, data=body,
                        headers={"Authorization": f"Bearer {self.api_key}",
                                 "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                        data = _json.loads(resp.read().decode("utf-8"))
                    choices = data.get("choices") or []
                    content = choices[0].get("message", {}).get("content") if choices else None
                    if content:
                        self.last_model = model
                        return content
                    break  # 空响应 → 换备选模型
                except urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        print(f"[TokenPlanLLM] {model} 限流(429)，切换备选模型。", flush=True)
                        break
                    if exc.code in (500, 502, 503, 504) and attempt < self.max_retries:
                        time.sleep(self.retry_backoff * (attempt + 1))
                        continue
                    print(f"[TokenPlanLLM] API 调用失败：HTTP {exc.code}；降级本地拼装。", flush=True)
                    return None
                except urllib.error.URLError as exc:
                    if attempt < self.max_retries:
                        time.sleep(self.retry_backoff * (attempt + 1))
                        continue
                    print(f"[TokenPlanLLM] 网络失败：{exc}；降级本地拼装。", flush=True)
                    return None
                except Exception as exc:  # noqa: BLE001
                    print(f"[TokenPlanLLM] API 调用失败：{exc}；降级本地拼装。", flush=True)
                    return None
        print("[TokenPlanLLM] 所有模型均限流/无响应；降级本地拼装。", flush=True)
        return None


def get_llm() -> BailianLLM | TokenPlanLLM | None:
    """工厂：按 Key 类型选择 LLM adapter；无 Key → None（调用方走本地）。

    - STUDYFLOW_TOKENPLAN_KEY 非空 → TokenPlanLLM（sk-sp- 专属端点）
    - STUDYFLOW_BAILIAN_KEY 以 sk-sp- 开头 → TokenPlanLLM（兼容误填场景）
    - STUDYFLOW_BAILIAN_KEY 其他非空 → BailianLLM（按量付费 dashscope 端点）
    """
    tp_key = os.environ.get(TOKENPLAN_KEY_ENV, "")
    key = (os.environ.get("STUDYFLOW_BAILIAN_KEY", "")
           or os.environ.get("DASHSCOPE_API_KEY", ""))   # M2：兼容早期变量名
    if tp_key or key.startswith("sk-sp-"):
        return TokenPlanLLM()
    if key:
        return BailianLLM(api_key=key)
    return None


# math.sumprod（Python 3.12+）是 C 级融合点积，比 sum(x*y for ...) 快约 3×，
# 且用扩展精度累加（实测与旧实现误差 ~1e-17）。旧版本回退到等长 zip 求和，语义不变。
try:
    _sumprod = math.sumprod
except AttributeError:  # pragma: no cover - Python < 3.12
    def _sumprod(p, q):
        return sum(x * y for x, y in zip(p, q))


def cosine(a, b) -> float:
    """两个已归一化向量的余弦相似度 = 点积（零除安全）。

    等长时走 C 级 math.sumprod（快约 3×）；不等长时保留旧 zip 截断行为，
    兼容历史混合维度数据（不抛异常）。
    """
    if len(a) == len(b):
        return _sumprod(a, b)
    return sum(x * y for x, y in zip(a, b))


# ---- 分块 -------------------------------------------------------------------
# 规则：按 markdown 标题切成小节，小节超过 MAX_CHARS 再按句子切。
# 每块保留页码与序号，供「点回原始位置」用（对应 A-W1-1 的 sections[].src 约定）。

MAX_CHARS = 320


def chunk_text(text: str, max_chars: int = MAX_CHARS) -> list[dict]:
    """返回 [{ord, heading, page, text}]。page 由 form feed (\\f) 或 [第N页] 标记推算。"""
    text = text.replace("\r\n", "\n")
    blocks: list[dict] = []
    page = 1
    heading = ""
    buf: list[str] = []

    def flush() -> None:
        nonlocal buf
        if not buf:
            return
        body = "\n".join(buf).strip()
        if body:
            for piece in _split_long(body, max_chars):
                blocks.append({"ord": len(blocks), "heading": heading, "page": page, "text": piece})
        buf = []

    for line in text.split("\n"):
        m_page = re.match(r"^\s*\[第(\d+)页\]\s*$", line)
        if m_page:
            flush()
            page = int(m_page.group(1))
            continue
        if line.strip() == "\f":
            flush()
            page += 1
            continue
        if line.startswith("#"):
            flush()
            heading = line.lstrip("#").strip()
            continue
        buf.append(line)
    flush()
    return blocks


def _split_long(body: str, max_chars: int) -> list[str]:
    if len(body) <= max_chars:
        return [body]
    parts = re.split(r"(?<=[。！？；\.\!\?;])", body)
    out: list[str] = []
    cur = ""
    for p in parts:
        if len(cur) + len(p) > max_chars and cur:
            out.append(cur.strip())
            cur = p
        else:
            cur += p
    if cur.strip():
        out.append(cur.strip())
    # 极长单句再硬切
    final: list[str] = []
    for s in out:
        while len(s) > max_chars:
            final.append(s[:max_chars])
            s = s[max_chars:]
        if s.strip():
            final.append(s)
    return final
