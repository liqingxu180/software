"""苏格拉底四步（产品规格 §2）—— 确定性规则引擎，不依赖模型即可跑

规格四步原文（`docs/产品功能规格_赛题1.md` §2）：
  1. **先诊断**：用 3–5 个问题定位薄弱点
  2. **再追问**：断点触发后只做 **1–2 次**追问；学生可 跳过 / 要提示 / 修正；不直接讲答案
  3. **设掌握阈值**：能用自己的话解释 + 能做变式题 + 能指出易错点，才算讲清楚
  4. **记录漏洞**：每次对话自动生成「知识漏洞卡」

为什么是规则引擎而不是直接调模型：
  规格原文要求「**端侧决定何时追问、追问多深、是否该停止**；云端决定追问什么」。
  这一层正是端侧决策，必须是确定性的、可测试的；模型只负责「说什么」。
  所以这里把策略写成纯函数，无网络依赖 —— S6 任务「苏格拉底四步 Mock 转真实」的落点。

三条硬约束（都能被单测钉住）：
  · **最多追问 2 次**（防「无限追问」）；学生说「跳过」立即停
  · **答案泄露检测**：追问文案里不得直接出现最终答案
  · **基础薄弱自动降级脚手架模式**（先例子 → 半成品步骤 → 补关键一步）
"""
from __future__ import annotations

from text_guard import detect_answer_leak  # noqa: F401  (re-export：测试按 socratic.detect_answer_leak 调)

STEPS = ("diagnose", "probe", "threshold", "card")

MIN_DIAGNOSE_QUESTIONS = 3
MAX_DIAGNOSE_QUESTIONS = 5
MAX_PROBES = 2
#: 诊断正确率低于此值 → 判为基础薄弱 → 降级脚手架
WEAK_RATIO = 0.6

_DIAGNOSE_TEMPLATES = (
    "请用自己的话说明「{kp}」是什么。",
    "「{kp}」最常见的易错点是什么？",
    "如果题目换个问法（变式），你会从哪里入手？",
    "「{kp}」成立的前提是什么？少了它结论还成立吗？",
    "「{kp}」和它前后相邻的知识点怎么联系？",
)

_PROBE_TEMPLATES = (
    "别急着看答案。如果「{kp}」的某个前提不成立，结论还成立吗？请举一个反例。",
    "用一个生活里的类比说说「{kp}」在做什么，再指出类比和原定义差在哪一步。",
)

SCAFFOLD_STEPS = ("先看一个例子", "再看半成品步骤", "最后自己补关键一步")

__all__ = [
    "STEPS", "MIN_DIAGNOSE_QUESTIONS", "MAX_DIAGNOSE_QUESTIONS", "MAX_PROBES",
    "WEAK_RATIO", "SCAFFOLD_STEPS", "THRESHOLD_KEYS", "THRESHOLD_LABELS",
    "diagnose_questions", "evaluate_diagnosis", "probe_prompt",
    "should_stop_probing", "check_threshold", "scaffold_for",
    "build_hole_card", "as_bool", "detect_answer_leak",   # 最后一个是 text_guard 的 re-export
]


def _kp(kp_name) -> str:
    """空名兜底（诊断题与追问模板共用，避免两处常量漂移）。"""
    return (kp_name or "这个知识点").strip() or "这个知识点"


def as_bool(v) -> bool:
    """严格布尔解析 —— **不能直接用 bool()**。

    HTTP JSON 里 "false" / "0" 是**非空字符串**，bool("false") 为 True：
    诊断会被算成全对、三条掌握阈值会被当成全满足、diagnosis_triggered 会解锁 D。

    白名单（R3，2026-12-18 复核收口）：
      · bool 本身
      · dict → 取其 "correct" 字段递归
      · str → 仅 1/true/yes/y/对/正确/会 为真（"false"/"0"/"否"/空串 为假）
      · 数字 → **仅 1 为真**（0 及其它数字、NaN 都算假）
      · 其它任何类型（list / tuple / set / 非空 dict 无 correct / None…）→ **一律 False**
        不能 `return bool(v)`：那样 [false]、["false"]、5 都会被当 True。
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, dict):
        return as_bool(v.get("correct"))
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "y", "对", "正确", "会")
    if isinstance(v, (int, float)):
        return v == 1
    return False


# 兼容旧内部调用名
_as_bool = as_bool


# --------------------------------------------------------------------------- #
# 第 1 步：诊断
# --------------------------------------------------------------------------- #
def diagnose_questions(kp_name: str, n: int = 4) -> list[str]:
    """生成 3–5 个诊断问题（越界会被夹住，不报错）。"""
    kp = _kp(kp_name)
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 4
    n = max(MIN_DIAGNOSE_QUESTIONS, min(MAX_DIAGNOSE_QUESTIONS, n))
    return [t.format(kp=kp) for t in _DIAGNOSE_TEMPLATES[:n]]


def evaluate_diagnosis(answers) -> dict:
    """判定诊断结果。返回 ratio 与是否「基础薄弱」（ratio < WEAK_RATIO）。"""
    flags = [_as_bool(a) for a in (answers or [])]
    total = len(flags)
    correct = sum(1 for f in flags if f)
    ratio = (correct / total) if total else 0.0
    return {
        "total": total,
        "correct": correct,
        "ratio": round(ratio, 4),
        "weak": bool(total) and ratio < WEAK_RATIO,
    }


# --------------------------------------------------------------------------- #
# 第 2 步：追问（最多 2 次，可跳过）
# --------------------------------------------------------------------------- #
def probe_prompt(kp_name: str, attempt: int = 1) -> str:
    kp = _kp(kp_name)
    i = max(1, min(len(_PROBE_TEMPLATES), int(attempt or 1))) - 1
    return _PROBE_TEMPLATES[i].format(kp=kp)


def should_stop_probing(probe_count: int, skipped: bool = False) -> bool:
    """是否该停止追问：学生跳过，或已达到 2 次上限。"""
    return bool(skipped) or int(probe_count or 0) >= MAX_PROBES


# --------------------------------------------------------------------------- #
# 第 3 步：掌握阈值（三条都要满足）
# --------------------------------------------------------------------------- #
THRESHOLD_KEYS = ("explain", "variation", "pitfall")
THRESHOLD_LABELS = {
    "explain": "能用自己的话解释",
    "variation": "能做变式题",
    "pitfall": "能指出易错点",
}


def check_threshold(explain=False, variation=False, pitfall=False) -> dict:
    # 注意用 as_bool：JSON 里的 "false" 是非空字符串，bool("false") 会误判成满足
    items = {"explain": as_bool(explain), "variation": as_bool(variation),
             "pitfall": as_bool(pitfall)}
    missing = [k for k in THRESHOLD_KEYS if not items[k]]
    return {
        "criteria": items,
        "passed": not missing,
        "missing": missing,
        "missing_labels": [THRESHOLD_LABELS[k] for k in missing],
    }


# --------------------------------------------------------------------------- #
# 降级：基础薄弱 → 脚手架模式
# --------------------------------------------------------------------------- #
def scaffold_for(weak: bool, ratio: float | None = None) -> dict:
    """基础薄弱自动从苏格拉底降级为脚手架模式。"""
    if not weak:
        return {"mode": "socratic", "steps": [], "reason": "诊断达标，维持苏格拉底式追问"}
    return {
        "mode": "scaffold",
        "steps": list(SCAFFOLD_STEPS),
        "reason": f"诊断正确率低于 {WEAK_RATIO:.0%}（实测 {ratio:.0%}）→ 降级脚手架"
                  if ratio is not None else f"诊断正确率低于 {WEAK_RATIO:.0%} → 降级脚手架",
    }


# --------------------------------------------------------------------------- #
# 第 4 步：知识漏洞卡
# --------------------------------------------------------------------------- #
def build_hole_card(*, kp_name: str, chapter: str = "", course: str = "",
                    weak_points=None, evidence=None, threshold=None) -> dict:
    """每次对话自动生成「知识漏洞卡」，归入对应章节。

    卡片内容全部来自**本次对话的真实证据**（诊断错在哪、追问几轮、阈值缺哪条），
    不写任何推测性判断。
    """
    wp = [str(x) for x in (weak_points or []) if str(x).strip()]
    th = threshold if isinstance(threshold, dict) else {}
    missing = [THRESHOLD_LABELS.get(k, k) for k in (th.get("missing") or [])]
    summary_bits = []
    if wp:
        summary_bits.append("薄弱点：" + "；".join(wp[:3]))
    if missing:
        summary_bits.append("未达阈值：" + "、".join(missing))
    summary = " / ".join(summary_bits) or "本次对话尚未定位到明确薄弱点"
    return {
        "kp_name": kp_name or "",
        "chapter": chapter or "",
        "course": course or "",
        "summary": summary,
        "weak_points": wp,
        "missing_threshold": missing,
        "evidence": evidence if isinstance(evidence, dict) else {},
        "status": "open",
    }
