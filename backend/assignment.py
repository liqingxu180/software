"""四级作业模式 A–D + D 触发条件 + 强制复盘闭环（产品规格 §3）

规格原文（`docs/产品功能规格_赛题1.md` §3）：

| 模式 | 给什么 | 不给什么 |
|---|---|---|
| **A 独立模式** | 只做题意澄清 | 不给思路 |
| **B 框架模式** | 解题框架、知识点提示 | 不写关键步骤 |
| **C 分步脚手架** | 逐步提示 | 每步让学生先填 |
| **D 答案复盘模式** | 直接给答案 | — |

**D 的触发条件（防抄答案）**：仅在「学生连续尝试失败 / 自评基础薄弱 / 诊断触发」时开放，
且**强制进入复盘闭环**：为什么错 → 关键考点 → 同类题 → 错题本记录。

设计说明：
  · 本模块是**规则引擎**：决定「能不能开 D」「这个模式该给什么」；
    「具体话术」由前端或模型填（不是本模块职责）。
  · 三条 D 触发条件是**或**关系，任一成立即可；无触发 → 只能 A/B/C。
  · 复盘闭环四步**缺一不可**，缺项会返回 missing（调用方据此拦住「直接看答案就走」）。
  · A/B/C 模式下若文案里出现最终答案 → 判为答案泄露（D 系列除外）。
"""
from __future__ import annotations

MODES = {
    "A": {"name": "独立模式", "gives": "只做题意澄清", "withholds": "不给思路"},
    "B": {"name": "框架模式", "gives": "解题框架、知识点提示", "withholds": "不写关键步骤"},
    "C": {"name": "分步脚手架", "gives": "逐步提示", "withholds": "每步让学生先填"},
    "D": {"name": "答案复盘模式", "gives": "直接给答案", "withholds": "—（须先满足触发条件）"},
}

#: 连续尝试失败多少次算「连续失败」
FAIL_THRESHOLD = 2
#: 自评里算「基础薄弱」的取值
WEAK_RATINGS = ("薄弱", "基础薄弱", "weak", "很薄弱", "基本不会")

#: 强制复盘闭环（顺序即流程）
REVIEW_STEPS = (
    ("why_wrong", "为什么错"),
    ("key_point", "关键考点"),
    ("similar", "同类题"),
    ("record", "错题本记录"),
)


def normalize_mode(mode: str) -> str:
    m = str(mode or "A").strip().upper()
    return m if m in MODES else "A"


def d_unlocked(attempts: int = 0, self_rating: str = "",
               diagnosis_triggered: bool = False) -> dict:
    """D 模式的三个触发条件（或关系）。

    返回 {unlocked, reasons[]}；reasons 用规格里的原词，便于前端与日志对上。
    """
    reasons = []
    try:
        n = int(attempts or 0)
    except (TypeError, ValueError):
        n = 0
    if n >= FAIL_THRESHOLD:
        reasons.append("连续尝试失败")
    rating = str(self_rating or "").strip().lower()
    if rating in WEAK_RATINGS or rating in [w.lower() for w in WEAK_RATINGS]:
        reasons.append("自评基础薄弱")
    if diagnosis_triggered:
        reasons.append("诊断触发")
    return {"unlocked": bool(reasons), "reasons": reasons}


def allowed_modes(unlocked: bool = False) -> list[str]:
    """未解锁 D 时只开放 A/B/C。"""
    return ["A", "B", "C", "D"] if unlocked else ["A", "B", "C"]


def request_mode(mode: str, unlocked: bool = False) -> dict:
    """请求某个模式时的裁决：不允许就退回 A，并说明原因（不静默给 D）。"""
    m = normalize_mode(mode)
    if m == "D" and not unlocked:
        return {"mode": "A", "allowed": False,
                "reason": "D 模式未解锁：需 连续尝试失败 / 自评基础薄弱 / 诊断触发 之一"}
    return {"mode": m, "allowed": True, "reason": ""}


def guidance(mode: str, question: str = "") -> dict:
    """该模式「给什么 / 不给什么」的结构化说明（话术由前端/模型填充）。"""
    m = normalize_mode(mode)
    spec = MODES[m]
    return {"mode": m, "name": spec["name"], "gives": spec["gives"],
            "withholds": spec["withholds"], "question": question or ""}


#: 前 3 步由学生填；第 4 步「错题本记录」由后端自动落库
REQUIRED_KEYS = ("why_wrong", "key_point", "similar")


def review_status(payload: dict) -> dict:
    """复盘闭环四步是否填完（缺一不可）。

    注意：第 4 步「错题本记录」不是学生填的，是后端写入 mastery_record 的动作，
    所以 completeness 只查前 3 步；steps 里仍列出完整 4 步（前端展示用）。
    """
    p = payload if isinstance(payload, dict) else {}
    missing = [label for key, label in REVIEW_STEPS
               if key in REQUIRED_KEYS and not str(p.get(key) or "").strip()]
    return {"complete": not missing, "missing": missing,
            "steps": [label for _, label in REVIEW_STEPS],
            "required": [label for key, label in REVIEW_STEPS if key in REQUIRED_KEYS]}


def _norm(s) -> str:
    return "".join(str(s or "").lower().split())


def detect_answer_leak(mode: str, text: str, answer_key: str) -> bool:
    """A/B/C 模式不得直接给出最终答案；D 模式允许（它就是答案复盘）。"""
    if normalize_mode(mode) == "D":
        return False
    a = _norm(answer_key)
    if not a:
        return False
    t = _norm(text)
    if not t:
        return False
    if a in t:
        return True
    if len(a) >= 12 and a[: len(a) // 2] in t:
        return True
    return False
