"""苏格拉底四步 + 四级作业模式 A–D：规则引擎与 HTTP 层的测试

覆盖（产品规格 §2 §3 的硬约束）：
  · 诊断题 3–5 个（越界夹住）
  · 追问最多 2 次；学生「跳过」立即停（防无限追问）
  · 掌握阈值三条都要（自己解释 / 变式 / 易错点），缺哪条说哪条
  · 基础薄弱（正确率 < 60%）自动降级脚手架模式
  · 答案泄露检测：A/B/C 与苏格拉底里不得出现答案（D 除外）
  · D 模式三个触发条件（连续失败 / 自评薄弱 / 诊断触发），未解锁时请求 D 退回 A
  · 复盘闭环四步缺一不可，填完才写入错题本
"""
from __future__ import annotations

import atexit
import os
import sys
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)
# M6（审核）：无条件用本次运行独有的库（不再 setdefault——环境里设了 STUDYFLOW_DB
# 时会写进真实库），并在进程结束时删掉，兑现 README 的「跑完自动删」。
_STUDY_DB = os.path.join(
    BACKEND, "data", f"test-study-{os.getpid()}-{uuid.uuid4().hex[:8]}.sqlite3")
os.environ["STUDYFLOW_DB"] = _STUDY_DB


def _cleanup_study_db():
    for suf in ("", "-wal", "-shm"):
        try:
            os.remove(_STUDY_DB + suf)
        except OSError:
            pass


atexit.register(_cleanup_study_db)

import assignment  # noqa: E402
import socratic  # noqa: E402
import store  # noqa: E402
import study_api  # noqa: E402


class TestSocraticRules(unittest.TestCase):
    def test_diagnose_questions_count_clamped(self):
        self.assertEqual(len(socratic.diagnose_questions("红黑树", 4)), 4)
        self.assertEqual(len(socratic.diagnose_questions("红黑树", 1)), 3)   # 下限 3
        self.assertEqual(len(socratic.diagnose_questions("红黑树", 99)), 5)  # 上限 5
        self.assertIn("红黑树", socratic.diagnose_questions("红黑树")[0])

    def test_diagnose_questions_default_name(self):
        qs = socratic.diagnose_questions("")
        self.assertTrue(any("这个知识点" in q for q in qs))   # 只有带 {kp} 的模板才替换

    def test_evaluate_diagnosis_weak_threshold(self):
        ev = socratic.evaluate_diagnosis([True, False, False])   # 1/3 = 33%
        self.assertTrue(ev["weak"])
        self.assertEqual(ev["correct"], 1)
        ev2 = socratic.evaluate_diagnosis([True, True, True])    # 100%
        self.assertFalse(ev2["weak"])

    def test_evaluate_diagnosis_accepts_dicts_and_strings(self):
        ev = socratic.evaluate_diagnosis([{"correct": True}, "对", "错"])
        self.assertEqual(ev["correct"], 2)
        self.assertEqual(ev["total"], 3)

    def test_probing_stops_at_two(self):
        self.assertFalse(socratic.should_stop_probing(0))
        self.assertFalse(socratic.should_stop_probing(1))
        self.assertTrue(socratic.should_stop_probing(2))
        self.assertTrue(socratic.should_stop_probing(0, skipped=True))

    def test_probe_prompt_alternates(self):
        a = socratic.probe_prompt("红黑树", 1)
        b = socratic.probe_prompt("红黑树", 2)
        self.assertNotEqual(a, b)
        self.assertIn("红黑树", a)

    def test_threshold_all_three_required(self):
        r = socratic.check_threshold(True, False, True)
        self.assertFalse(r["passed"])
        self.assertEqual(r["missing"], ["variation"])
        self.assertIn("变式", r["missing_labels"][0])
        self.assertTrue(socratic.check_threshold(True, True, True)["passed"])

    def test_scaffold_downgrade(self):
        sc = socratic.scaffold_for(True, 0.33)
        self.assertEqual(sc["mode"], "scaffold")
        self.assertEqual(len(sc["steps"]), 3)
        self.assertIn("33%", sc["reason"])
        self.assertEqual(socratic.scaffold_for(False)["mode"], "socratic")

    def test_answer_leak_detection(self):
        self.assertTrue(socratic.detect_answer_leak("所以答案是 O(log n)", "O(log n)"))
        self.assertFalse(socratic.detect_answer_leak("先想想旋转的条件", "O(log n)"))
        self.assertFalse(socratic.detect_answer_leak("任何话", ""))   # 没答案串不算泄露

    def test_answer_leak_long_answer_half(self):
        ans = "红黑树插入后通过变色和旋转维持黑高相等"
        self.assertTrue(socratic.detect_answer_leak("提示：红黑树插入后通过变色", ans))

    def test_hole_card_from_evidence_only(self):
        card = socratic.build_hole_card(
            kp_name="红黑树", chapter="第7章", course="数据结构",
            weak_points=["旋转条件记不清"],
            evidence={"diagnosis": {"ratio": 0.33}},
            threshold={"missing": ["variation", "pitfall"]})
        self.assertIn("旋转条件记不清", card["summary"])
        self.assertIn("变式", card["summary"])
        self.assertEqual(card["status"], "open")


class TestAssignmentRules(unittest.TestCase):
    def test_d_unlocked_triggers(self):
        self.assertFalse(assignment.d_unlocked()["unlocked"])
        self.assertTrue(assignment.d_unlocked(attempts=2)["unlocked"])
        self.assertTrue(assignment.d_unlocked(self_rating="基础薄弱")["unlocked"])
        self.assertTrue(assignment.d_unlocked(diagnosis_triggered=True)["unlocked"])

    def test_d_unlock_reasons_named(self):
        r = assignment.d_unlocked(attempts=3, self_rating="薄弱", diagnosis_triggered=True)
        self.assertEqual(set(r["reasons"]), {"连续尝试失败", "自评基础薄弱", "诊断触发"})

    def test_allowed_modes_gated(self):
        self.assertEqual(assignment.allowed_modes(False), ["A", "B", "C"])
        self.assertEqual(assignment.allowed_modes(True), ["A", "B", "C", "D"])

    def test_request_d_without_unlock_falls_back_to_a(self):
        d = assignment.request_mode("D", unlocked=False)
        self.assertEqual(d["mode"], "A")
        self.assertFalse(d["allowed"])
        self.assertIn("未解锁", d["reason"])

    def test_request_d_with_unlock_ok(self):
        d = assignment.request_mode("D", unlocked=True)
        self.assertEqual(d["mode"], "D")
        self.assertTrue(d["allowed"])

    def test_guidance_matches_spec(self):
        g = assignment.guidance("A", "求最长公共子序列")
        self.assertEqual(g["gives"], "只做题意澄清")
        self.assertEqual(g["withholds"], "不给思路")
        self.assertEqual(g["mode"], "A")
        self.assertEqual(assignment.guidance("D")["name"], "答案复盘模式")

    def test_invalid_mode_normalizes_to_a(self):
        self.assertEqual(assignment.normalize_mode("zzz"), "A")
        self.assertEqual(assignment.normalize_mode("b"), "B")

    def test_review_requires_all_steps(self):
        st = assignment.review_status({"why_wrong": "忘了旋转"})
        self.assertFalse(st["complete"])
        self.assertIn("关键考点", st["missing"])
        ok = assignment.review_status({"why_wrong": "a", "key_point": "b", "similar": "c"})
        self.assertTrue(ok["complete"])

    def test_answer_leak_only_for_abc(self):
        self.assertTrue(assignment.detect_answer_leak("A", "答案就是 42", "42"))
        self.assertFalse(assignment.detect_answer_leak("D", "答案就是 42", "42"))


class TestSocraticFlow(unittest.TestCase):
    """四步状态机（走 study_api，真落库）"""

    def setUp(self):
        store.init_db()
        code, res = study_api.socratic_start(
            {"course": "数据结构", "chapter": "第7章", "kp_id": "kp_rb",
             "kp_name": "红黑树", "n": 3})
        self.assertEqual(code, 200)
        self.sid = res["sid"]
        self.qs = res["questions"]

    def test_start_has_questions(self):
        self.assertEqual(len(self.qs), 3)
        self.assertEqual(len(store.get_socratic(self.sid)["payload"]) > 0, True)

    def test_diagnose_all_wrong_goes_scaffold(self):
        for _ in self.qs:
            code, r = study_api.socratic_answer({"sid": self.sid, "correct": False})
        self.assertEqual(r["step"], "scaffold")
        self.assertEqual(r["scaffold"]["mode"], "scaffold")

    def test_diagnose_all_right_goes_probe(self):
        for i in range(len(self.qs) - 1):
            code, r = study_api.socratic_answer({"sid": self.sid, "correct": True})
        code, r = study_api.socratic_answer({"sid": self.sid, "correct": True})
        self.assertEqual(r["step"], "probe")
        self.assertIn("probe", r)

    def test_probe_stops_after_two(self):
        for _ in self.qs:
            code, r = study_api.socratic_answer({"sid": self.sid, "correct": True})
        code, r1 = study_api.socratic_answer({"sid": self.sid, "correct": False})
        self.assertEqual(r1["step"], "probe")
        code, r2 = study_api.socratic_answer({"sid": self.sid, "correct": False})
        self.assertEqual(r2["step"], "threshold")

    def test_skip_from_probe_reaches_threshold(self):
        for _ in self.qs:
            study_api.socratic_answer({"sid": self.sid, "correct": True})
        code, r = study_api.socratic_answer({"sid": self.sid, "action": "skip"})
        self.assertEqual(r["step"], "threshold")

    def test_threshold_partial_then_complete(self):
        for _ in self.qs:
            study_api.socratic_answer({"sid": self.sid, "correct": True})
        study_api.socratic_answer({"sid": self.sid, "action": "skip"})
        code, r = study_api.socratic_answer({"sid": self.sid, "explain": True})
        self.assertEqual(r["step"], "threshold")
        self.assertIn("variation", r["missing"])
        code, r2 = study_api.socratic_answer(
            {"sid": self.sid, "explain": True, "variation": True, "pitfall": True})
        self.assertEqual(r2["step"], "card")
        self.assertTrue(r2["passed"])
        self.assertIn("holeCardId", r2)

    def test_hole_card_persisted(self):
        for _ in self.qs:
            study_api.socratic_answer({"sid": self.sid, "correct": True})
        study_api.socratic_answer({"sid": self.sid, "action": "skip"})
        code, r = study_api.socratic_answer(
            {"sid": self.sid, "explain": True, "variation": True, "pitfall": True})
        cards = store.list_hole_cards(course="数据结构")
        self.assertTrue(any(c["id"] == r["holeCardId"] for c in cards))

    def test_missing_sid_400(self):
        code, r = study_api.socratic_answer({})
        self.assertEqual(code, 400)
        self.assertEqual(r["error"], "missing_sid")

    def test_unknown_sid_404(self):
        code, r = study_api.socratic_answer({"sid": "nope"})
        self.assertEqual(code, 404)


class TestAssignmentFlow(unittest.TestCase):
    def setUp(self):
        store.init_db()

    def test_start_default_a(self):
        code, r = study_api.assignment_start({"question": "求最长公共子序列"})
        self.assertEqual(code, 200)
        self.assertEqual(r["mode"], "A")
        self.assertEqual(r["allowedModes"], ["A", "B", "C"])

    def test_start_d_without_unlock_downgraded(self):
        code, r = study_api.assignment_start({"question": "x", "mode": "D"})
        self.assertEqual(r["mode"], "A")
        self.assertFalse(r["allowed"])

    def test_start_d_with_attempts_unlocked(self):
        code, r = study_api.assignment_start(
            {"question": "x", "mode": "D", "attempts": 3})
        self.assertEqual(r["mode"], "D")
        self.assertTrue(r["allowed"])
        self.assertIn("D", r["allowedModes"])

    def test_start_missing_question_400(self):
        code, r = study_api.assignment_start({})
        self.assertEqual(code, 400)

    def test_review_incomplete_not_recorded(self):
        code, r = study_api.assignment_start({"question": "x", "mode": "A"})
        aid = r["aid"]
        code, rr = study_api.assignment_review({"aid": aid, "why_wrong": "算错"})
        self.assertFalse(rr["complete"])
        self.assertIn("关键考点", rr["missing"])

    def test_review_complete_records_mastery(self):
        # kp_id 有外键 → 必须先存在（上面那个失败的根因）
        store.add_knowledge_point("kp_master", "算法", "第1章", "主定理")
        code, r = study_api.assignment_start({"question": "x", "mode": "A"})
        aid = r["aid"]
        code, rr = study_api.assignment_review({
            "aid": aid, "why_wrong": "算错", "key_point": "主定理",
            "similar": "同类题 T(n)=2T(n/2)+n", "kp_id": "kp_master"})
        self.assertTrue(rr["complete"])
        self.assertIn("masteryId", rr)
        self.assertEqual(rr["review"]["record"], "错题本记录")

    def test_score_leak_guard_wired(self):
        """A/B/C 不得含答案串。"""
        self.assertTrue(assignment.detect_answer_leak("B", "框架：答案是 42", "42"))
        self.assertFalse(assignment.detect_answer_leak("D", "答案 42", "42"))


class TestGetEndpoints(unittest.TestCase):
    def setUp(self):
        store.init_db()

    def test_hole_cards_list(self):
        code, r = study_api.handle_get("/hole_cards", {})
        self.assertEqual(code, 200)
        self.assertIn("cards", r)

    def test_socratic_session_get(self):
        code, s = study_api.socratic_start({"kp_name": "红黑树"})
        code2, r = study_api.handle_get("/socratic/session", {"id": [s["sid"]]})
        self.assertEqual(code2, 200)
        self.assertEqual(r["session"]["id"], s["sid"])

    def test_unknown_get_returns_none(self):
        self.assertIsNone(study_api.handle_get("/nope", {}))


class TestSeedImportRegression(unittest.TestCase):
    """回归：server.SEED_META 里的 importance 不能再把空库首次启动搞崩。

    来由：B3 提交 918e81d 往 SEED_META 加了 importance（知识点表字段），
    而 store.ingest_document 没有这个参数 → 全新空库启动时 ensure_seeded
    TypeError 直接起不来；已有数据的库因为 chunks>0 跳过了种子，一直没暴露。
    """

    def test_ingest_file_tolerates_importance(self):
        store.init_db()
        kp_id = "kp_seedreg_" + uuid.uuid4().hex[:6]
        store.add_knowledge_point(kp_id, "测试课", "第1章", "测试点")
        import os as _os
        seed = _os.path.join(BACKEND, "seed", "cs_红黑树.md")
        if not _os.path.exists(seed):
            self.skipTest("seed 文件不在")
        r = store.ingest_file(seed, course="测试课", chapter="第1章", kp_name="测试点",
                              kp_id=kp_id, difficulty="难", importance=0.9,
                              source="课件", version="v1")
        self.assertIn("doc_id", r)
        # 没把 importance 塞进 chunk
        self.assertTrue(store.stats().get("chunks", 0) >= 1)


class TestIdempotency(unittest.TestCase):
    """第 12 轮：重复调用不得造出重复数据（漏洞卡 / 错题本）。"""

    def setUp(self):
        store.init_db()

    def _reach_card(self, course):
        code, s = study_api.socratic_start(
            {"course": course, "kp_name": "幂等点", "chapter": "第1章", "n": 3})
        sid = s["sid"]
        for _ in range(3):
            study_api.socratic_answer({"sid": sid, "correct": True})
        study_api.socratic_answer({"sid": sid, "action": "skip"})
        code, r = study_api.socratic_answer(
            {"sid": sid, "explain": True, "variation": True, "pitfall": True})
        return sid, r

    def test_card_replay_does_not_create_duplicate(self):
        course = "幂等课A"
        sid, r1 = self._reach_card(course)
        self.assertEqual(r1["step"], "card")
        n1 = len(store.list_hole_cards(course=course))
        for _ in range(3):
            code, r2 = study_api.socratic_answer(
                {"sid": sid, "explain": True, "variation": True, "pitfall": True})
            self.assertEqual(r2["holeCardId"], r1["holeCardId"])
            self.assertTrue(r2.get("idempotent"))
        self.assertEqual(len(store.list_hole_cards(course=course)), n1)

    def test_review_replay_does_not_duplicate_mastery(self):
        store.add_knowledge_point("kp_idem2", "幂等课B", "第1章", "幂等点")
        code, st = study_api.assignment_start(
            {"question": "幂等题", "mode": "D", "attempts": 3})
        aid = st["aid"]
        payload = {"aid": aid, "why_wrong": "错", "key_point": "考点",
                   "similar": "同类题", "kp_id": "kp_idem2"}
        before = len(store.list_mastery_records(include_revoked=True))
        code, r1 = study_api.assignment_review(payload)
        mid = len(store.list_mastery_records(include_revoked=True))
        code, r2 = study_api.assignment_review(payload)
        after = len(store.list_mastery_records(include_revoked=True))
        self.assertEqual(mid - before, 1)
        self.assertEqual(after, mid, "重放不应再写一条错题本")
        self.assertEqual(r2["masteryId"], r1["masteryId"])
        self.assertTrue(r2.get("idempotent"))

    def test_non_numeric_attempts_no_500(self):
        code, r = study_api.assignment_start(
            {"question": "x", "mode": "D", "attempts": "abc"})
        self.assertEqual(code, 200)
        self.assertEqual(r["mode"], "A")        # attempts 解析失败 → 0 → 未解锁
        self.assertIn("A", r["allowedModes"])


class TestResponseEnvelope(unittest.TestCase):
    """第 15 轮：成功响应也要显式带 degraded（与 media_api 那套契约一致）。"""

    def setUp(self):
        store.init_db()

    def test_threshold_payload_has_degraded(self):
        code, s = study_api.socratic_start({"kp_name": "契约点", "n": 3})
        sid = s["sid"]
        for _ in range(3):
            study_api.socratic_answer({"sid": sid, "correct": True})
        code, r = study_api.socratic_answer({"sid": sid, "action": "skip"})
        self.assertEqual(r["step"], "threshold")
        self.assertIn("degraded", r)
        self.assertIs(r["degraded"], False)

    def test_hole_cards_has_degraded(self):
        code, r = study_api.handle_get("/hole_cards", {})
        self.assertIn("degraded", r)
        self.assertIs(r["degraded"], False)

    def test_session_get_has_degraded(self):
        code, s = study_api.socratic_start({"kp_name": "契约点"})
        code, r = study_api.handle_get("/socratic/session", {"id": [s["sid"]]})
        self.assertIn("degraded", r)
        self.assertIs(r["degraded"], False)


class TestConcurrency(unittest.TestCase):
    """第 16 轮：并发下幂等守卫不能被击穿（串行的「先查后写」会被击穿）。"""

    def setUp(self):
        store.init_db()

    def test_concurrent_review_writes_once(self):
        import threading
        store.add_knowledge_point("kp_conc", "并发课", "第1章", "并发点")
        code, st = study_api.assignment_start(
            {"question": "并发题", "mode": "D", "attempts": 3})
        aid = st["aid"]
        before = len(store.list_mastery_records(include_revoked=True))
        errs = []

        def worker():
            try:
                study_api.assignment_review(
                    {"aid": aid, "why_wrong": "错", "key_point": "考点",
                     "similar": "同类题", "kp_id": "kp_conc"})
            except Exception as e:  # noqa: BLE001
                errs.append(e)

        ths = [threading.Thread(target=worker) for _ in range(8)]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        after = len(store.list_mastery_records(include_revoked=True))
        self.assertEqual(errs, [])
        self.assertEqual(after - before, 1, "8 个并发复盘只应写 1 条错题本")


if __name__ == "__main__":
    unittest.main(verbosity=2)
