"""苏格拉底四步 / 四级作业模式 A–D —— HTTP 层（产品规格 §2 · §3）

与 `media_api.py` 同样的集成方式：server.py 只加 2 行派发，
全部逻辑在这里（独占文件，零冲突）。

接口：
  POST /socratic/start    {course, chapter, kp_id, kp_name, n?}
                          → {sid, step:"diagnose", questions[], maxProbes}
  POST /socratic/answer   {sid, action:"answer"|"skip"|"hint", correct?:bool,
                            explain?, variation?, pitfall?}
                          → 按当前步推进（diagnose → probe → threshold → card）
  GET  /socratic/session?id=      → 会话当前状态
  GET  /hole_cards?course=&status= → 知识漏洞卡列表
  POST /assignment/start  {question, answer_key?, attempts?, self_rating?,
                            diagnosis_triggered?, mode?}
                          → {aid, mode, allowedModes, dUnlock, guidance}
  POST /assignment/review {aid, why_wrong, key_point, similar, kp_id?, qid?,
                            wrong_answer?}
                          → 复盘闭环；四步填完才会写入错题本

契约（与 media_api 一致）：
  · 参数缺失 / 类型不对 → 400 + {error, message, degraded:true, reason}
  · 未知会话/作业 → 404 + 同一信封
  · 成功路径也显式带 degraded:false
  · **未捕获的异常会由 server._safe 变成 500**（不是 200）—— 所以
    「参数校验」必须在这里做完（aid / qid / kp_id 都验）。
"""
from __future__ import annotations

import json
import threading
import time
import uuid

import assignment
import socratic
import store

# H1（2026-12-18 审核）：苏格拉底是「读当前 step → 校验 → 写下一 step」的读-改-写，
# store.save_socratic 里那把 WRITE_LOCK 只保证「单条 UPDATE」不撞库，**不保护读-改-写**。
# 8 并发阈值曾经造出 8 张重复漏洞卡、5 并发诊断丢 4 个答案。
# 这里是单进程 HTTP 服务，用一把模块级锁把整段状态迁移串行化；
# 跨进程部署若做多实例，需要换数据库 CAS（UPDATE ... WHERE step=? 检查 rowcount）。
_SOCRATIC_LOCK = threading.Lock()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _err(code: int, error: str, message: str = "") -> tuple[int, dict]:
    return code, {"error": error, "message": message or error,
                  "degraded": True, "reason": "REQUEST"}


def _payload(ses: dict) -> dict:
    raw = ses.get("payload") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return {}


def _threshold_payload(ses: dict, sid: str) -> tuple[int, dict]:
    return 200, {
        "sid": sid, "step": "threshold",
        "criteria": list(socratic.THRESHOLD_KEYS),
        "labels": dict(socratic.THRESHOLD_LABELS),
        "hint": "三条都满足才算讲清楚：能用自己话解释 / 能做变式题 / 能指出易错点",
        "degraded": False,
    }


# --------------------------------------------------------------------------- #
# 苏格拉底四步
# --------------------------------------------------------------------------- #
def socratic_start(data: dict):
    kp_name = str(data.get("kp_name") or data.get("kp") or "").strip()
    if not kp_name:
        return _err(400, "missing_kp_name", "kp_name is required")
    course = str(data.get("course") or "")
    chapter = str(data.get("chapter") or "")
    kp_id = str(data.get("kp_id") or "")
    # M9（审核）：不能用 `data.get("n") or 4` —— 数值 0 会被吞成 4，
    # 而字符串 "0" 又会被 diagnose_questions 夹到 3，行为不一致。
    n = data.get("n")
    n = 4 if n is None else n
    questions = socratic.diagnose_questions(kp_name, n)
    sid = "soc_" + uuid.uuid4().hex[:12]
    payload = {"questions": questions, "answers": [], "probes": [], "history": []}
    store.add_socratic(sid, course, chapter, kp_id, kp_name, "diagnose", 0, payload)
    return 200, {
        "sid": sid, "step": "diagnose", "kp_name": kp_name,
        "questions": questions, "questionCount": len(questions),
        "maxProbes": socratic.MAX_PROBES, "mode": "socratic",
        "degraded": False,
    }


def _goto_threshold(sid: str, ses: dict, pl: dict, probe_count: int | None = None):
    """统一「存库 → 进入 threshold 步」。"""
    patch = {"step": "threshold", "payload": pl}
    if probe_count is not None:
        patch["probe_count"] = probe_count
    store.save_socratic(sid, **patch)  # type: ignore[arg-type]
    return _threshold_payload(ses, sid)


def _probe_response(sid: str, ses: dict, pc: int, diagnosis: dict | None = None):
    """追问阶段的统一响应（第 1 条 / 第 2 条 / 要提示 都用它）。"""
    out = {"sid": sid, "step": "probe",
           "probe": socratic.probe_prompt(ses.get("kp_name"), pc + 1),
           "probeCount": pc, "maxProbes": socratic.MAX_PROBES, "degraded": False}
    if diagnosis is not None:
        out["diagnosis"] = diagnosis
    return 200, out


def _step_diagnose(sid: str, ses: dict, pl: dict, action: str, data: dict):
    """第 1 步：诊断。答完 3–5 题 → 薄弱则脚手架，否则进入追问。"""
    if action == "skip":
        return _goto_threshold(sid, ses, pl)
    qs = pl.get("questions") or []
    if action == "hint":
        # M8（审核）：诊断阶段的 hint 之前被当成一次作答（asked 递增）。
        # 提示不算作答：回当前题 + 提示，不动 answers/history。
        idx = len(pl.get("answers") or [])
        q = qs[idx] if idx < len(qs) else (qs[-1] if qs else "")
        return 200, {"sid": sid, "step": "diagnose", "asked": idx, "question": q,
                     "questionCount": len(qs),
                     "hint": "先用自己的话复述一下这个知识点，再对照问题作答（提示不算一次作答）",
                     "degraded": False}
    correct = socratic.as_bool(data.get("correct"))
    ans = pl.setdefault("answers", [])
    ans.append(correct)
    pl.setdefault("history", []).append({"step": "diagnose", "correct": correct})
    if len(ans) < len(qs):
        store.save_socratic(sid, payload=pl)
        return 200, {"sid": sid, "step": "diagnose",
                     "asked": len(ans), "question": qs[len(ans)],
                     "questionCount": len(qs), "degraded": False}
    ev = socratic.evaluate_diagnosis(ans)
    pl["diagnosis"] = ev
    sc = socratic.scaffold_for(ev["weak"], ev["ratio"])
    pl["scaffold"] = sc
    if ev["weak"]:
        store.save_socratic(sid, step="scaffold", payload=pl)
        return 200, {"sid": sid, "step": "scaffold", "diagnosis": ev,
                     "scaffold": sc, "degraded": False}
    store.save_socratic(sid, step="probe", probe_count=0, payload=pl)
    return _probe_response(sid, ses, 0, ev)


def _step_probe(sid: str, ses: dict, pl: dict, action: str, data: dict):
    """第 2 步：追问（≤2 次，可跳过 / 要提示）。"""
    if action == "skip":
        return _goto_threshold(sid, ses, pl)
    pc = int(ses.get("probe_count") or 0)
    if action == "hint":
        return _probe_response(sid, ses, pc)
    correct = socratic.as_bool(data.get("correct"))
    pc += 1
    pl.setdefault("probes", []).append(correct)
    pl.setdefault("history", []).append({"step": "probe", "correct": correct})
    if socratic.should_stop_probing(pc):
        return _goto_threshold(sid, ses, pl, probe_count=pc)
    store.save_socratic(sid, probe_count=pc, payload=pl)
    return _probe_response(sid, ses, pc)


def _step_threshold(sid: str, ses: dict, pl: dict, data: dict):
    """第 3/4 步：掌握阈值（三条全要）→ 自动生成漏洞卡。"""
    th = socratic.check_threshold(data.get("explain"), data.get("variation"), data.get("pitfall"))
    pl["threshold"] = th
    if not th["passed"]:
        store.save_socratic(sid, payload=pl)
        return 200, {"sid": sid, "step": "threshold", "threshold": th,
                     "missing": th["missing"], "missing_labels": th["missing_labels"],
                     "degraded": False}
    # 幂等兜底：当前 step 不是 card 但 payload 里已经有卡（理论上一把锁下不会发生）
    if pl.get("card_id"):
        return _step_card(sid, pl)
    diag = pl.get("diagnosis") or {}
    weak_points = []
    if diag.get("weak"):
        weak_points.append(f"诊断正确率 {diag.get('ratio', 0):.0%}（低于阈值）")
    card = socratic.build_hole_card(
        kp_name=ses.get("kp_name") or "", chapter=ses.get("chapter") or "",
        course=ses.get("course") or "", weak_points=weak_points,
        evidence={"diagnosis": diag, "probes": pl.get("probes") or [],
                  "threshold": th, "history": pl.get("history") or []},
        threshold=th)
    hid = "hc_" + uuid.uuid4().hex[:12]
    card["id"] = hid
    card["kp_id"] = ses.get("kp_id") or ""
    card["created_at"] = _now()
    store.add_hole_card(hid, course=card["course"], chapter=card["chapter"],
                        kp_id=card["kp_id"], kp_name=card["kp_name"],
                        summary=card["summary"],
                        evidence={"weak_points": card["weak_points"],
                                  "missing_threshold": card["missing_threshold"],
                                  "evidence": card["evidence"]},
                        status="open", created_at=card["created_at"])
    pl["card"] = card
    pl["card_id"] = hid
    store.save_socratic(sid, step="card", payload=pl)
    return 200, {"sid": sid, "step": "card", "passed": True, "card": card,
                 "holeCardId": hid, "degraded": False}


def _step_card(sid: str, pl: dict):
    """幂等短路：已到 card 后重放不再造卡（第 12 轮实测重放 3 次会多出 3 张）。"""
    return 200, {"sid": sid, "step": "card", "passed": True,
                 "card": pl.get("card") or {}, "holeCardId": pl.get("card_id") or "",
                 "idempotent": True, "degraded": False}


def socratic_answer(data: dict):
    sid = str(data.get("sid") or "").strip()
    if not sid:
        return _err(400, "missing_sid", "sid is required")
    # 整段读-改-写必须在锁内（H1）：否则并发诊断丢答案、并发阈值造重复卡
    with _SOCRATIC_LOCK:
        ses = store.get_socratic(sid)
        if not ses:
            return _err(404, "session_not_found", f"no session {sid}")
        pl = _payload(ses)
        step = ses.get("step") or "diagnose"
        action = str(data.get("action") or "answer").lower()

        if step == "diagnose":
            return _step_diagnose(sid, ses, pl, action, data)
        if step == "scaffold":
            return _goto_threshold(sid, ses, pl)
        if step == "probe":
            return _step_probe(sid, ses, pl, action, data)
        if step == "card":
            return _step_card(sid, pl)
        return _step_threshold(sid, ses, pl, data)


# --------------------------------------------------------------------------- #
# 四级作业模式 A–D
# --------------------------------------------------------------------------- #
def assignment_start(data: dict):
    question = str(data.get("question") or "").strip()
    if not question:
        return _err(400, "missing_question", "question is required")
    try:
        attempts = int(data.get("attempts") or 0)
    except (TypeError, ValueError):
        attempts = 0          # 非数字（"abc"）不能抛 ValueError 变成 500
    unlocked = assignment.d_unlocked(
        attempts=attempts,
        self_rating=data.get("self_rating") or "",
        # H4：不能 bool("false") —— 字符串 "false" 会解锁 D
        diagnosis_triggered=socratic.as_bool(data.get("diagnosis_triggered")))
    decision = assignment.request_mode(data.get("mode") or "A", unlocked["unlocked"])
    aid = "asg_" + uuid.uuid4().hex[:12]
    store.add_assignment_session(aid, question, str(data.get("answer_key") or ""),
                                 decision["mode"], attempts,
                                 {"self_rating": data.get("self_rating") or ""}, _now())
    return 200, {
        "aid": aid, "mode": decision["mode"], "allowed": decision["allowed"],
        "reason": decision["reason"], "allowedModes": assignment.allowed_modes(unlocked["unlocked"]),
        "dUnlock": unlocked, "guidance": assignment.guidance(decision["mode"], question),
        "degraded": False,
    }


def assignment_review(data: dict):
    # H2：aid 必填且必须存在 —— 否则每次调用都写一条新错题本（幂等失效）
    aid = str(data.get("aid") or "").strip()
    if not aid:
        return _err(400, "missing_aid", "aid is required")
    if not store.get_assignment_session(aid):
        return _err(404, "assignment_not_found", f"no assignment {aid}")
    review = {
        "why_wrong": str(data.get("why_wrong") or "").strip(),
        "key_point": str(data.get("key_point") or "").strip(),
        "similar": str(data.get("similar") or "").strip(),
    }
    st = assignment.review_status(review)
    if not st["complete"]:
        return 200, {"aid": aid, "complete": False, "missing": st["missing"],
                     "steps": st["steps"], "review": review,
                     "hint": "必须走完复盘闭环（缺一不可）才会写入错题本", "degraded": False}
    ses = store.get_assignment_session(aid)
    pl = _payload(ses or {})
    # kp_id / qid 必须真实存在（否则 mastery_record 的外键会让 INSERT 抛
    # IntegrityError → HTTP 500）。无效就置空，不把 FK 异常留给 HTTP 层。
    ignored = []        # R8：被丢弃的无效外键要显式告诉调用方，不能静默置空
    kp_id = str(data.get("kp_id") or "")
    if kp_id and not store.get_knowledge_point(kp_id):
        kp_id = ""
        ignored.append("kp_id")
    qid = str(data.get("qid") or "")
    if qid and not store.get_question(qid):
        qid = ""
        ignored.append("qid")
    pl["review"] = review
    pl["reviewed_at"] = _now()
    review["record"] = "错题本记录"
    # 原子「占位 + 写错题本」：串行的先查后写在并发下会被击穿（第 16 轮实测 8 并发→8 条）。
    res = store.record_assignment_review(
        aid, kp_id=kp_id, qid=qid,
        note=(review["key_point"] + " | " + review["similar"]).strip(" |"),
        wrong_answer=str(data.get("wrong_answer") or ""),
        error_type=str(data.get("error_type") or "复盘未掌握"),
        first_cause=review["why_wrong"], payload=pl)
    out = {"aid": aid, "complete": True, "masteryId": res["mastery_id"],
           "review": review, "steps": st["steps"], "ignored": ignored,
           "degraded": False}
    if res.get("duplicate"):
        out["idempotent"] = True
    return 200, out


# --------------------------------------------------------------------------- #
# GET
# --------------------------------------------------------------------------- #
def handle_get(p: str, q: dict):
    if p == "/hole_cards":
        course = (q.get("course") or [None])[0]
        status = (q.get("status") or [None])[0]
        try:
            limit = int((q.get("limit") or ["200"])[0])
        except (TypeError, ValueError):
            limit = 200
        cards = store.list_hole_cards(course, status, limit)
        return 200, {"cards": cards, "count": len(cards), "degraded": False}
    if p == "/socratic/session":
        sid = (q.get("id") or [""])[0]
        ses = store.get_socratic(sid) if sid else None
        if not ses:
            return _err(404, "session_not_found", f"no session {sid}")
        return 200, {"session": {**ses, "payload": _payload(ses)}, "degraded": False}
    return None


def handle_post(p: str, data: dict):
    if p == "/socratic/start":
        return socratic_start(data)
    if p == "/socratic/answer":
        return socratic_answer(data)
    if p == "/assignment/start":
        return assignment_start(data)
    if p == "/assignment/review":
        return assignment_review(data)
    return None
