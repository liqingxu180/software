"""答案泄露检测（苏格拉底追问 + 四级作业模式共用）

第 19 轮评估发现：`socratic.py` 和 `assignment.py` 里各有一份**逐字相同**的
`_norm` / `detect_answer_leak`。抽到这里，避免改一处漏一处。

判定保守：去空白、转小写后**包含**答案串即算泄露；长答案（≥12 字）
**前半段被原样贴出**也算 —— 宁可误报多问一次，不可漏报直接给答案。
"""
from __future__ import annotations

#: ≥ 这么长的答案，套用「前半段」规则
LONG_ANSWER = 12


def normalize(s) -> str:
    """去空白 + 转小写（中文与英文混排都适用）。"""
    return "".join(str(s or "").lower().split())


def detect_answer_leak(text: str, answer_key: str) -> bool:
    """text 里是否直接给出了答案串（answer_key 为空 → 永远不算泄露）。"""
    a = normalize(answer_key)
    if not a:
        return False
    t = normalize(text)
    if not t:
        return False
    if a in t:
        return True
    if len(a) >= LONG_ANSWER and a[: len(a) // 2] in t:
        return True
    return False
