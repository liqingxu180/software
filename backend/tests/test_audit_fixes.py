"""2026-12-18 审核报告回归测试（H1–H8 + M 项）

每一类都对应审核报告里的一个编号，复现路径与原报告一致：
  H1 苏格拉底状态机并发（重复造卡 / 丢答案）
  H2 /assignment/review 的 aid 必填 + 存在性 + 幂等
  H3 review 的 qid 外键（不能 500）
  H4 "false"/"0" 字符串被当 True
  H5 mode=local 失败不得静默上云
  H6 公式围栏 lstrip 吃首字符
  H7 媒体大小守卫覆盖所有字段 + source 不回显 data URI
  H8 HTTP 解析：坏 Content-Length / 非 UTF-8 / 孤立代理对 / body 上限
  M1 两套 Key 同时存在：多模态优先按量付费端点
  M2 rag 也认 DASHSCOPE_API_KEY
  M7 document 表在 ingest 时被登记（sha256）
  M8 诊断阶段 hint 不算作答
  M9 n=0 不吞成 4
  M11 /stats 的 db 只给文件名
  M12 异常路径不丢 snake_case 字段
  M13 text 非字符串不回显
"""
from __future__ import annotations

import atexit
import base64
import json
import os
import socket
import sys
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

_DB = os.path.join(
    BACKEND, "data", f"test-audit-{os.getpid()}-{uuid.uuid4().hex[:8]}.sqlite3")
os.environ["STUDYFLOW_DB"] = _DB


def _cleanup():
    for suf in ("", "-wal", "-shm"):
        try:
            os.remove(_DB + suf)
        except OSError:
            pass


atexit.register(_cleanup)

import assignment  # noqa: E402
import llm  # noqa: E402
import media_api  # noqa: E402
import ocr_local  # noqa: E402
import rag  # noqa: E402
import server  # noqa: E402
import socratic  # noqa: E402
import store  # noqa: E402
import study_api  # noqa: E402


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


class _EnvCleanMixin:
    """清掉 Key 环境变量（带恢复），避免测试间互相影响。"""

    ENVS = ("STUDYFLOW_TOKENPLAN_KEY", "STUDYFLOW_BAILIAN_KEY",
            "DASHSCOPE_API_KEY", "DASHSCOPE_BASE_URL")

    def setUp(self):
        self._saved = {k: os.environ.pop(k, None) for k in self.ENVS}
        self.addCleanup(self._restore)

    def _restore(self):
        for k in self.ENVS:
            os.environ.pop(k, None)
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v


# =========================================================================== #
# H1：苏格拉底状态机并发
# =========================================================================== #
class TestH1SocraticConcurrency(unittest.TestCase):
    def setUp(self):
        store.init_db()

    def _reach_threshold(self, course):
        code, s = study_api.socratic_start(
            {"course": course, "kp_name": "并发点", "n": 3})
        sid = s["sid"]
        for _ in range(3):
            study_api.socratic_answer({"sid": sid, "correct": True})
        for _ in range(2):
            study_api.socratic_answer({"sid": sid, "correct": True})
        return sid

    def test_concurrent_threshold_creates_one_card(self):
        course = f"并发阈值-{uuid.uuid4().hex[:6]}"
        sid = self._reach_threshold(course)
        before = len(store.list_hole_cards(course=course))
        results = []
        ths = [threading.Thread(target=lambda: results.append(
            study_api.socratic_answer({"sid": sid, "explain": True,
                                       "variation": True, "pitfall": True})))
               for _ in range(8)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        after = len(store.list_hole_cards(course=course))
        self.assertEqual(after - before, 1, f"8 并发阈值应只造 1 张卡，实际 +{after - before}")
        self.assertTrue(all(c == 200 and r.get("step") == "card" for c, r in results))
        # 只有 1 个拿到新卡，其余都是幂等短路
        fresh = [r for c, r in results if not r.get("idempotent")]
        self.assertEqual(len(fresh), 1)

    def test_concurrent_diagnose_loses_no_answers(self):
        code, s = study_api.socratic_start({"course": "并发诊断", "kp_name": "点", "n": 3})
        sid = s["sid"]
        results = []
        ths = [threading.Thread(target=lambda: results.append(
            study_api.socratic_answer({"sid": sid, "correct": True})))
               for _ in range(5)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        self.assertTrue(all(c == 200 for c, _ in results))
        ses = store.get_socratic(sid)
        pl = json.loads(ses["payload"])
        # 3 次答在诊断（问完 3 题）→ 剩下 2 次进追问
        self.assertEqual(len(pl["answers"]), 3, "诊断答案丢了")
        self.assertEqual(len(pl["probes"]), 2, "追问答案丢了")
        self.assertEqual(len(pl["history"]), 5)


# =========================================================================== #
# H2：review 必须带 aid、且 aid 必须存在
# =========================================================================== #
class TestH2ReviewAid(unittest.TestCase):
    def setUp(self):
        store.init_db()

    def test_missing_aid_is_400_and_writes_nothing(self):
        before = len(store.list_mastery_records(include_revoked=True))
        code, body = study_api.assignment_review(
            {"why_wrong": "a", "key_point": "b", "similar": "c"})
        after = len(store.list_mastery_records(include_revoked=True))
        self.assertEqual(code, 400)
        self.assertEqual(body.get("error"), "missing_aid")
        self.assertEqual(after, before)

    def test_unknown_aid_is_404_and_writes_nothing(self):
        before = len(store.list_mastery_records(include_revoked=True))
        code, body = study_api.assignment_review(
            {"aid": "asg_nope", "why_wrong": "a", "key_point": "b", "similar": "c"})
        after = len(store.list_mastery_records(include_revoked=True))
        self.assertEqual(code, 404)
        self.assertEqual(body.get("error"), "assignment_not_found")
        self.assertEqual(after, before)

    def test_valid_aid_repeat_is_idempotent(self):
        code, st = study_api.assignment_start({"question": "题", "mode": "A"})
        aid = st["aid"]
        payload = {"aid": aid, "why_wrong": "a", "key_point": "b", "similar": "c"}
        before = len(store.list_mastery_records(include_revoked=True))
        c1, r1 = study_api.assignment_review(payload)
        c2, r2 = study_api.assignment_review(payload)
        after = len(store.list_mastery_records(include_revoked=True))
        self.assertEqual(c1, 200)
        self.assertEqual(c2, 200)
        self.assertEqual(after - before, 1)
        self.assertEqual(r1["masteryId"], r2["masteryId"])
        self.assertTrue(r2.get("idempotent"))


# =========================================================================== #
# H3：review 的 qid 外键不能 500
# =========================================================================== #
class TestH3QidForeignKey(unittest.TestCase):
    def setUp(self):
        store.init_db()

    def test_unknown_qid_does_not_500(self):
        code, st = study_api.assignment_start({"question": "题", "mode": "A"})
        aid = st["aid"]
        try:
            code, body = study_api.assignment_review(
                {"aid": aid, "why_wrong": "a", "key_point": "b", "similar": "c",
                 "qid": "no_such_question"})
        except Exception as e:  # noqa: BLE001
            self.fail(f"未知 qid 抛异常: {type(e).__name__}: {e}")
        self.assertEqual(code, 200)
        self.assertTrue(body.get("complete"))
        self.assertIn("masteryId", body)

    def test_existing_qid_is_recorded(self):
        store.add_knowledge_point("kp_q_probe", "课", "章", "点")
        store.add_question("q_probe", "kp_q_probe", "题干")
        code, st = study_api.assignment_start({"question": "题", "mode": "A"})
        code, body = study_api.assignment_review(
            {"aid": st["aid"], "why_wrong": "a", "key_point": "b", "similar": "c",
             "qid": "q_probe", "kp_id": "kp_q_probe"})
        self.assertEqual(code, 200)
        rec = [r for r in store.list_mastery_records(include_revoked=True)
               if r["id"] == body["masteryId"]][0]
        self.assertEqual(rec["qid"], "q_probe")


# =========================================================================== #
# H4："false"/"0" 字符串不能当 True
# =========================================================================== #
class TestH4BoolStrings(unittest.TestCase):
    def setUp(self):
        store.init_db()

    def test_correct_string_false_is_false(self):
        code, s = study_api.socratic_start({"kp_name": "布尔点", "n": 3})
        sid = s["sid"]
        for _ in range(3):
            code, r = study_api.socratic_answer({"sid": sid, "correct": "false"})
        self.assertEqual(r["step"], "scaffold", "字符串 false 被算成答对了")
        ses = store.get_socratic(sid)
        self.assertEqual(json.loads(ses["payload"])["diagnosis"]["ratio"], 0.0)

    def test_threshold_string_false_not_passed(self):
        code, s = study_api.socratic_start({"kp_name": "布尔点", "n": 3})
        sid = s["sid"]
        study_api.socratic_answer({"sid": sid, "action": "skip"})
        code, r = study_api.socratic_answer(
            {"sid": sid, "explain": "false", "variation": "false", "pitfall": "false"})
        self.assertEqual(r["step"], "threshold")
        self.assertEqual(sorted(r.get("missing") or []), ["explain", "pitfall", "variation"])

    def test_diagnosis_triggered_string_false_not_unlock(self):
        for v in ("false", "0", 0, None):
            code, r = study_api.assignment_start(
                {"question": "题", "mode": "D", "diagnosis_triggered": v})
            self.assertEqual(r["mode"], "A", f"diagnosis_triggered={v!r} 不该解锁 D")
            self.assertFalse(r["dUnlock"]["unlocked"])
        code, r = study_api.assignment_start(
            {"question": "题", "mode": "D", "diagnosis_triggered": True})
        self.assertEqual(r["mode"], "D")

    def test_as_bool_table(self):
        for v in ("false", "0", "否", "", None, [], {}):
            self.assertFalse(socratic.as_bool(v), f"{v!r} 应为 False")
        for v in (True, 1, "true", "1", "对"):
            self.assertTrue(socratic.as_bool(v), f"{v!r} 应为 True")


# =========================================================================== #
# H5：mode=local 失败不得静默上云
# =========================================================================== #
class TestH5LocalPrivacy(unittest.TestCase):
    def test_local_fail_does_not_call_cloud(self):
        with mock.patch.object(media_api.ocr_local, "ocr_local", return_value=None), \
                mock.patch.object(media_api.ocr_local, "available", return_value=True), \
                mock.patch.object(media_api.llm, "default_client") as dc:
            code, body = media_api.handle_ocr(
                {"image": _b64(b"fake"), "mode": "local"})
        self.assertEqual(code, 200)
        self.assertTrue(body["degraded"])
        self.assertEqual(body["reason"], "LOCAL_OCR_FAILED")
        self.assertIs(body["uploaded_to_cloud"], False)
        dc.assert_not_called()

    def test_local_unavailable_reason(self):
        with mock.patch.object(media_api.ocr_local, "ocr_local", return_value=None), \
                mock.patch.object(media_api.ocr_local, "available", return_value=False), \
                mock.patch.object(media_api.llm, "default_client") as dc:
            code, body = media_api.handle_ocr(
                {"image": _b64(b"fake"), "mode": "local"})
        self.assertEqual(body["reason"], "LOCAL_UNAVAILABLE")
        dc.assert_not_called()

    def test_explicit_cloud_fallback_is_marked(self):
        class Fake:
            def ocr_image(self, *a, **k):
                return {"text": "云端结果", "confidence": 0.9, "engine": "qwen:fake"}

        with mock.patch.object(media_api.ocr_local, "ocr_local", return_value=None), \
                mock.patch.object(media_api.llm, "default_client",
                                  lambda *a, **k: Fake()):
            code, body = media_api.handle_ocr(
                {"image": _b64(b"fake"), "mode": "local", "allow_cloud_fallback": True})
        self.assertEqual(code, 200)
        self.assertFalse(body["degraded"])
        self.assertIs(body["uploaded_to_cloud"], True)
        self.assertEqual(body["fallback_from"], "local")


# =========================================================================== #
# H6：公式围栏不得吃首字符
# =========================================================================== #
class TestH6FormulaFence(unittest.TestCase):
    @staticmethod
    def _content(txt):
        return {"choices": [{"message": {"content": txt}}]}

    def _run(self, content):
        q = llm.Qwen(key="sk-payg")
        with mock.patch.object(llm.Qwen, "_vision_call",
                               return_value=(self._content(content), 3.0, "qwen3-vl-plus")):
            return q.formula_latex(b"img")

    def test_latex_fence_keeps_first_char(self):
        r = self._run("```latex\nx = 1\n```")
        self.assertEqual(r["latex"].strip(), "x = 1")

    def test_bare_fence_keeps_first_char(self):
        r = self._run("```\na + b = c\n```")
        self.assertEqual(r["latex"].strip(), "a + b = c")

    def test_tex_fence(self):
        r = self._run("```tex\nt = 2\n```")
        self.assertEqual(r["latex"].strip(), "t = 2")

    def test_no_fence(self):
        r = self._run("x = 1")
        self.assertEqual(r["latex"].strip(), "x = 1")

    def test_items_keep_first_char(self):
        r = self._run("```latex\nx = 1\n```")
        self.assertEqual(r["items"][0].strip(), "x = 1")


# =========================================================================== #
# H7：媒体大小守卫覆盖所有字段 + source 不回声 data URI
# =========================================================================== #
class TestH7MediaGuards(unittest.TestCase):
    def setUp(self):
        self.big_img = "A" * (media_api.MAX_IMAGE_B64 + 10)
        self.big_audio = "A" * (media_api.MAX_AUDIO_B64 + 10)

    def test_image_ref_variants_all_guarded(self):
        for key in ("image", "imageRef", "image_ref"):
            code, body = media_api.handle_ocr({key: self.big_img})
            self.assertEqual(body.get("reason"), "IMAGE_TOO_LARGE", f"{key} 绕过了守卫")
        code, body = media_api.handle_ocr({"ref": "data:image/png;base64," + self.big_img})
        self.assertEqual(body.get("reason"), "IMAGE_TOO_LARGE")

    def test_formula_guarded(self):
        code, body = media_api.handle_formula({"imageRef": self.big_img})
        self.assertEqual(body.get("reason"), "IMAGE_TOO_LARGE")

    def test_audio_variants_all_guarded(self):
        for key in ("audio", "audio_data", "audio_ref", "audioRef"):
            code, body = media_api.handle_asr({key: self.big_audio})
            self.assertEqual(body.get("reason"), "AUDIO_TOO_LARGE", f"{key} 绕过了守卫")

    def test_source_does_not_echo_data_uri(self):
        code, body = media_api.handle_ocr(
            {"imageRef": "data:image/png;base64," + "A" * 200})
        self.assertLessEqual(len(body.get("source") or ""), media_api.MAX_SOURCE_LEN)
        self.assertEqual(body.get("source"), "")

    def test_source_echo_short_ref_still_works(self):
        code, body = media_api.handle_ocr({"image_ref": "content://media/1"})
        self.assertEqual(body.get("source"), "content://media/1")


# =========================================================================== #
# H8：HTTP 解析层（真起 server 发原始字节）
# =========================================================================== #
class _QuietHandler(server.Handler):
    def log_message(self, fmt, *args):
        pass


class TestH8HttpParsing(unittest.TestCase):
    def setUp(self):
        store.init_db()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def _raw(self, payload: bytes):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(payload)
            data = b""
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        status = int(head.split(b" ")[1])
        try:
            obj = json.loads(body)
        except Exception:  # noqa: BLE001
            obj = {}
        return status, obj

    def _req(self, body: bytes, content_length):
        head = (
            "POST /socratic/start HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {content_length}\r\n"
            "Connection: close\r\n\r\n"
        ).encode()
        return head + body

    def test_bad_content_length_400(self):
        code, obj = self._raw(self._req(b"{}", "abc"))
        self.assertEqual(code, 400, f"坏 Content-Length 实际 {code}: {obj}")

    def test_invalid_utf8_400(self):
        body = b"\xff\xff"
        code, obj = self._raw(self._req(body, len(body)))
        self.assertEqual(code, 400, f"非法 UTF-8 实际 {code}: {obj}")

    def test_lone_surrogate_400(self):
        body = b'{"kp_name":"\\ud800"}'
        code, obj = self._raw(self._req(body, len(body)))
        self.assertEqual(code, 400, f"孤立代理对实际 {code}: {obj}")
        self.assertEqual(obj.get("error"), "invalid_unicode")

    def test_negative_content_length_400(self):
        code, obj = self._raw(self._req(b"{}", -1))
        self.assertEqual(code, 400)

    def test_body_over_limit_400(self):
        body = b'{"kp_name":"' + b"A" * 2000 + b'"}'
        with mock.patch.object(server.Handler, "MAX_BODY", 1000):
            code, obj = self._raw(self._req(body, len(body)))
        self.assertEqual(code, 400)
        self.assertEqual(obj.get("error"), "bad_content_length")

    def test_normal_request_still_works(self):
        body = json.dumps({"kp_name": "HTTP 正常"}).encode("utf-8")
        code, obj = self._raw(self._req(body, len(body)))
        self.assertEqual(code, 200)
        self.assertEqual(obj.get("step"), "diagnose")

    def test_deep_nested_json_400(self):
        """R2a：10 万层嵌套数组 → RecursionError，应 400（不是 500）。"""
        body = b"[" * 100000 + b"0" + b"]" * 100000
        code, obj = self._raw(self._req(body, len(body)))
        self.assertEqual(code, 400, f"深嵌套 JSON 实际 {code}: {obj}")
        self.assertEqual(obj.get("error"), "invalid_json")


class TestR2bMaxBodyEnv(unittest.TestCase):
    """R2b：STUDYFLOW_MAX_BODY 非法/非正 → 回退 64MB，不能 import 就炸。"""

    def test_invalid_value_falls_back(self):
        for bad in ("abc", "0", "-5", "1.5", "  "):
            with mock.patch.dict(os.environ, {"STUDYFLOW_MAX_BODY": bad}):
                self.assertEqual(server._env_max_body(), 64 * 1024 * 1024, f"{bad!r}")

    def test_valid_value_used(self):
        with mock.patch.dict(os.environ, {"STUDYFLOW_MAX_BODY": "1024"}):
            self.assertEqual(server._env_max_body(), 1024)

    def test_import_with_bad_env_does_not_crash(self):
        import subprocess
        env = dict(os.environ)
        env["STUDYFLOW_MAX_BODY"] = "abc"
        env["PYTHONPATH"] = BACKEND
        r = subprocess.run([sys.executable, "-c",
                            "import server; print(server.Handler.MAX_BODY)"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        self.assertIn(str(64 * 1024 * 1024), r.stdout)


class TestR3AsBoolTightened(unittest.TestCase):
    """R3：非空容器 / 非零数字不再按 truthiness 判真。"""

    def test_non_bool_containers_and_numbers_are_false(self):
        for v in ([False], ["false"], [1], (False,), {"a": 1}, 5, -1, 2, 0.5, {0}):
            self.assertFalse(socratic.as_bool(v), f"{v!r} 应为 False")

    def test_one_and_zero_are_booleans(self):
        self.assertTrue(socratic.as_bool(1))
        self.assertFalse(socratic.as_bool(0))
        self.assertTrue(socratic.as_bool({"correct": 1}))
        self.assertFalse(socratic.as_bool({"correct": [False]}))

    def test_http_correct_list_false_is_false(self):
        store.init_db()
        code, s = study_api.socratic_start({"kp_name": "R3 点", "n": 3})
        sid = s["sid"]
        for _ in range(3):
            code, r = study_api.socratic_answer({"sid": sid, "correct": [False]})
        self.assertEqual(r["step"], "scaffold")
        ses = store.get_socratic(sid)
        self.assertEqual(json.loads(ses["payload"])["diagnosis"]["ratio"], 0.0)
        code, r = study_api.assignment_start(
            {"question": "题", "mode": "D", "diagnosis_triggered": [False]})
        self.assertEqual(r["mode"], "A")


class TestR5TokenPlanLegacyKey(_EnvCleanMixin, unittest.TestCase):
    """R5：DASHSCOPE_API_KEY 填的是 sk-sp- 时，rag.get_llm() 也要真拿到 key。"""

    def test_get_llm_tokenplan_reads_legacy_var(self):
        os.environ["DASHSCOPE_API_KEY"] = "sk-sp-legacy"
        obj = rag.get_llm()
        self.assertIsNotNone(obj)
        self.assertTrue(getattr(obj, "ready", False))
        self.assertEqual(obj.api_key, "sk-sp-legacy")


class TestR6DocumentMeta(unittest.TestCase):
    """R6：document 登记补齐 filename/path/mime/kind。"""

    def test_metadata_columns_stored(self):
        store.init_db()
        doc_id = "doc_meta_" + uuid.uuid4().hex[:6]
        store.ingest_document(doc_id, "正文。", course="课", chapter="章",
                              filename="课件.pdf", path="/data/课件.pdf",
                              mime="application/pdf", kind="pdf")
        d = store.get_document(doc_id)
        self.assertEqual(d["filename"], "课件.pdf")
        self.assertEqual(d["path"], "/data/课件.pdf")
        self.assertEqual(d["mime"], "application/pdf")
        self.assertEqual(d["kind"], "pdf")


class TestRound26TypeGuards(unittest.TestCase):
    """第 25/26 轮（HTTP 类型矩阵）：非法字段类型 → 400，不能 5xx。"""

    def setUp(self):
        store.init_db()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def _call(self, method, path, body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=json.dumps(body if body is not None else {}).encode(),
                      headers={"Content-Type": "application/json"})
            r = c.getresponse()
            raw = r.read()
            try:
                return r.status, json.loads(raw or b"{}")
            except Exception:  # noqa: BLE001
                return r.status, {}
        finally:
            c.close()

    def test_ingest_bad_types_400(self):
        for body in ({"doc_id": ["d"], "text": "x"}, {"text": 123},
                     {"text": "x", "kp_id": {}}, {"text": "x", "mime": []}):
            code, res = self._call("POST", "/ingest", body)
            self.assertEqual(code, 400, f"{body} → {code} {res}")

    def test_mastery_numeric_and_text_types(self):
        code, _ = self._call("POST", "/mastery_records", {"score": "abc"})
        self.assertEqual(code, 400)
        code, _ = self._call("POST", "/mastery_records", {"note": []})
        self.assertEqual(code, 400)
        code, _ = self._call("POST", "/mastery_records", {"stuck_sec": "abc"})
        self.assertEqual(code, 400)

    def test_question_duplicate_is_409(self):
        self._call("POST", "/knowledge_points",
                   {"id": "kp_t26", "course": "课", "chapter": "章", "name": "点"})
        code1, _ = self._call("POST", "/questions",
                              {"id": "q_t26", "kp_id": "kp_t26", "stem": "题干"})
        code2, res = self._call("POST", "/questions",
                                {"id": "q_t26", "kp_id": "kp_t26", "stem": "题干"})
        self.assertEqual(code1, 201)
        self.assertEqual(code2, 409)
        self.assertEqual(res.get("error"), "already_exists")

    def test_kp_null_text_fields_normalized(self):
        code, _ = self._call("POST", "/knowledge_points",
                             {"id": "kp_t26b", "course": None, "chapter": None,
                              "name": "点"})
        self.assertEqual(code, 201)


class TestRound22ConnSafety(unittest.TestCase):
    """第 22 轮（新角度：资源/异常安全）：异常后连接必须被关掉，写锁不能泄漏。

    以前 store 里 27 个函数没有 try/finally close；异常 traceback 留栈帧 → 连接/事务
    不释放 → 之后所有写请求 `database is locked`（一次非法 /mastery_records 就够）。
    """

    def setUp(self):
        store.init_db()

    def test_exception_releases_write_lock(self):
        import sqlite3
        kept = None
        try:
            store.add_mastery("kp_missing_r22", False, note="x")
        except Exception as e:  # noqa: BLE001
            kept = e                      # 故意保留 traceback，让栈帧活着
        self.assertIsNotNone(kept)
        con = sqlite3.connect(os.environ["STUDYFLOW_DB"], timeout=1.0)
        try:
            con.execute("INSERT OR IGNORE INTO knowledge_point "
                        "(id,course,chapter,name,importance) VALUES "
                        "('kp_after_r22','课','章','点',0.5)")
            con.commit()
        finally:
            con.close()


class TestRound22HttpRefs(unittest.TestCase):
    """第 22 轮：非法外键的写路由应是 400，不能 500，也不能把后续写请求锁死。"""

    def setUp(self):
        store.init_db()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def _call(self, method, path, body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=json.dumps(body or {}).encode(),
                      headers={"Content-Type": "application/json"})
            r = c.getresponse()
            raw = r.read()
            try:
                return r.status, json.loads(raw or b"{}")
            except Exception:  # noqa: BLE001
                return r.status, {}
        finally:
            c.close()

    def test_invalid_refs_are_400_not_500(self):
        cases = [
            ("POST", "/questions", {"id": "q_r22", "stem": "题干", "kp_id": "kp_nope"}),
            ("POST", "/mastery_records", {"kp_id": "kp_nope"}),
            ("POST", "/mastery_records/auto_capture", {"kp_id": "kp_nope", "reason": "r"}),
            ("POST", "/mastery_records", {"qid": "q_nope"}),
        ]
        for method, path, body in cases:
            code, res = self._call(method, path, body)
            self.assertEqual(code, 400, f"{method} {path} → {code} {res}")
            self.assertEqual(res.get("error"), "unknown_ref")

    def test_writes_still_work_after_bad_request(self):
        code, _ = self._call("POST", "/mastery_records", {"kp_id": "kp_nope"})
        self.assertEqual(code, 400)
        code, res = self._call("POST", "/knowledge_points",
                               {"id": "kp_after_r22_http", "course": "课",
                                "chapter": "章", "name": "点"})
        self.assertEqual(code, 201, f"被前一个 400 连带锁死: {res}")

    def test_patch_invalid_ref_is_400(self):
        store.add_knowledge_point("kp_r22_ok", "课", "章", "点")
        rid = store.add_mastery("kp_r22_ok", False, note="x")
        code, res = self._call("PATCH", f"/mastery_records/{rid}", {"kp_id": "kp_nope"})
        self.assertEqual(code, 400)
        self.assertEqual(res.get("error"), "unknown_ref")


class TestR8IgnoredFields(unittest.TestCase):
    """R8：无效 qid/kp_id 被置空时，响应要显式列出 ignored。"""

    def setUp(self):
        store.init_db()

    def test_invalid_qid_reported(self):
        code, st = study_api.assignment_start({"question": "题", "mode": "A"})
        code, body = study_api.assignment_review(
            {"aid": st["aid"], "why_wrong": "a", "key_point": "b", "similar": "c",
             "qid": "no_such_q", "kp_id": "no_such_kp"})
        self.assertEqual(code, 200)
        self.assertIn("qid", body.get("ignored") or [])
        self.assertIn("kp_id", body.get("ignored") or [])

    def test_valid_ids_not_reported(self):
        store.add_knowledge_point("kp_r8", "课", "章", "点")
        store.add_question("q_r8", "kp_r8", "题干")
        code, st = study_api.assignment_start({"question": "题", "mode": "A"})
        code, body = study_api.assignment_review(
            {"aid": st["aid"], "why_wrong": "a", "key_point": "b", "similar": "c",
             "qid": "q_r8", "kp_id": "kp_r8"})
        self.assertEqual(body.get("ignored"), [])


# =========================================================================== #
# M 项
# =========================================================================== #
class TestM1KeyPreference(_EnvCleanMixin, unittest.TestCase):
    def test_multimodal_prefers_payg_when_both_keys(self):
        os.environ["STUDYFLOW_TOKENPLAN_KEY"] = "sk-sp-abc"
        os.environ["STUDYFLOW_BAILIAN_KEY"] = "sk-payg"
        self.assertEqual(llm.default_client("multimodal").key, "sk-payg")
        self.assertEqual(llm.default_client().key, "sk-payg")   # 默认 capability 就是 multimodal
        self.assertEqual(llm.default_client("multimodal").base, llm.DEFAULT_BASE)
        self.assertEqual(llm.default_client("multimodal").asr_model, llm.DEFAULT_ASR_MODEL)
        # 文本仍 Token Plan 优先
        self.assertEqual(llm.default_client("text").key, "sk-sp-abc")

    def test_multimodal_falls_back_to_tokenplan_when_only_it(self):
        os.environ["STUDYFLOW_TOKENPLAN_KEY"] = "sk-sp-abc"
        self.assertEqual(llm.default_client("multimodal").key, "sk-sp-abc")


class TestM2DashscopeLegacy(_EnvCleanMixin, unittest.TestCase):
    def test_rag_llm_reads_legacy_key(self):
        os.environ["DASHSCOPE_API_KEY"] = "sk-legacy"
        self.assertIsNotNone(rag.get_llm())

    def test_rag_embedder_reads_legacy_key(self):
        os.environ["DASHSCOPE_API_KEY"] = "sk-legacy"
        self.assertEqual(type(rag.get_embedder()).__name__, "BailianEmbedder")

    def test_llm_reads_legacy_key(self):
        os.environ["DASHSCOPE_API_KEY"] = "sk-legacy"
        self.assertTrue(llm.default_client().available)


class TestM7DocumentWiring(unittest.TestCase):
    def test_ingest_registers_document_with_sha(self):
        store.init_db()
        doc_id = "doc_wire_" + uuid.uuid4().hex[:6]
        store.ingest_document(doc_id, "第一段。\n\n第二段。", course="接线课", chapter="第1章")
        d = store.get_document(doc_id)
        self.assertIsNotNone(d)
        self.assertEqual(len(d["sha256"]), 64)
        self.assertGreater(d["bytes"], 0)
        self.assertEqual(d["course"], "接线课")


class TestM8HintNotAnswer(unittest.TestCase):
    def setUp(self):
        store.init_db()

    def test_diagnose_hint_does_not_count(self):
        code, s = study_api.socratic_start({"kp_name": "提示点", "n": 3})
        sid = s["sid"]
        for _ in range(2):
            code, r = study_api.socratic_answer({"sid": sid, "action": "hint"})
            self.assertEqual(r["step"], "diagnose")
            self.assertEqual(r["asked"], 0)
        code, r = study_api.socratic_answer({"sid": sid, "correct": True})
        self.assertEqual(r["asked"], 1)

    def test_probe_hint_does_not_count(self):
        code, s = study_api.socratic_start({"kp_name": "提示点", "n": 3})
        sid = s["sid"]
        for _ in range(3):
            study_api.socratic_answer({"sid": sid, "correct": True})
        code, r = study_api.socratic_answer({"sid": sid, "action": "hint"})
        self.assertEqual(r["step"], "probe")
        self.assertEqual(r["probeCount"], 0)


class TestM9NZero(unittest.TestCase):
    def setUp(self):
        store.init_db()

    def test_n_clamp_consistent(self):
        for n, expect in ((0, 3), ("0", 3), (None, 4), (99, 5), ("abc", 4)):
            code, r = study_api.socratic_start({"kp_name": "n 点", "n": n})
            self.assertEqual(len(r["questions"]), expect, f"n={n!r}")


class TestM11StatsPath(unittest.TestCase):
    def test_db_is_basename(self):
        store.init_db()
        self.assertEqual(store.stats()["db"], os.path.basename(os.environ["STUDYFLOW_DB"]))


class TestM12ExceptionFields(unittest.TestCase):
    def test_ocr_exception_keeps_snake_case_fields(self):
        with mock.patch.object(media_api.ocr_local, "ocr_local",
                               side_effect=RuntimeError("boom")):
            code, body = media_api.handle_ocr(
                {"image": _b64(b"x"), "mode": "local", "image_ref": "content://x",
                 "fallback_conf": 0.9})
        self.assertEqual(body.get("source"), "content://x")
        self.assertEqual(body.get("confidence"), 0.9)

    def test_asr_exception_keeps_fields(self):
        with mock.patch.object(media_api.llm, "default_client",
                               side_effect=RuntimeError("boom")):
            code, body = media_api.handle_asr(
                {"audio": _b64(b"x") + "A" * 10, "audio_ref": "content://a",
                 "fallback_conf": 0.8})
        self.assertEqual(body.get("source"), "content://a")
        self.assertEqual(body.get("confidence"), 0.8)

    def test_formula_exception_keeps_source(self):
        with mock.patch.object(media_api.llm, "default_client",
                               side_effect=RuntimeError("boom")):
            code, body = media_api.handle_formula(
                {"image": _b64(b"x"), "image_ref": "content://f"})
        self.assertEqual(body.get("source"), "content://f")


class TestM13TextTypes(unittest.TestCase):
    def test_ocr_non_string_text_not_echoed(self):
        code, body = media_api.handle_ocr({"text": {"a": 1}})
        self.assertEqual(body.get("text"), "")
        self.assertTrue(body.get("degraded"))

    def test_asr_non_string_text_not_echoed(self):
        code, body = media_api.handle_asr({"text": [1, 2]})
        self.assertEqual(body.get("text"), "")


class TestRound29Fixes(unittest.TestCase):
    """第 29 轮（子代理审计发现）：别名漏包装 / 旧库迁移缺列 / 超大 limit / HEAD 501。"""

    def setUp(self):
        store.init_db()

    def test_alias_is_wrapped(self):
        self.assertTrue(hasattr(store.add_mastery, "__wrapped__"))
        self.assertIs(store.add_mastery_record, store.add_mastery,
                      "add_mastery_record 别名应指向已包装的 add_mastery")

    def test_old_mastery_table_migrations(self):
        import sqlite3
        old = os.path.join(BACKEND, "data", f"test-mig-{uuid.uuid4().hex[:8]}.sqlite3")
        con = sqlite3.connect(old)
        con.execute("CREATE TABLE mastery_record (id TEXT PRIMARY KEY, kp_id TEXT, qid TEXT,"
                    " wrong_answer TEXT, error_type TEXT, review_count INTEGER,"
                    " mastery_status TEXT, reason TEXT, revoked INTEGER)")
        con.commit()
        con.close()
        saved = os.environ.get("STUDYFLOW_DB")
        os.environ["STUDYFLOW_DB"] = old
        try:
            store.init_db()
            conn = sqlite3.connect(old)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(mastery_record)")}
            conn.close()
            for c in ("difficulty", "correct", "score", "stuck_sec", "note", "created_at"):
                self.assertIn(c, cols, f"旧库迁移仍缺列 {c}")
            # 迁移后这些操作必须不再报 no such column
            rid = store.add_mastery("", False, note="迁移后写入")
            self.assertIsInstance(store.list_mastery_records(), list)
            self.assertIsInstance(store.mastery_stats(), dict)
            # 迁移库上新建记录也必须有 created_at（列默认值是 ''，INSERT 必须显式写时间）
            self.assertTrue(store.get_mastery_record(rid).get("created_at"),
                            "迁移库上新插入的 mastery_record.created_at 为空")
        finally:
            for suf in ("", "-wal", "-shm"):
                try:
                    os.remove(old + suf)
                except OSError:
                    pass
            if saved is None:
                os.environ.pop("STUDYFLOW_DB", None)
            else:
                os.environ["STUDYFLOW_DB"] = saved

    # ---- HTTP 层 ----
    def _start(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def _get(self, path):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request("GET", path)
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def test_big_limit_returns_400_not_500(self):
        self._start()
        try:
            for path in ("/review/logs?limit=9223372036854775808",
                         "/review/shadow?limit=9223372036854775808",
                         "/review/history?limit=9223372036854775808",
                         "/review/config/history?limit=9223372036854775808",
                         "/scheduler/history?limit=9223372036854775808",
                         "/scheduler/config_history?limit=9223372036854775808",
                         "/review/logs?limit=0", "/review/logs?limit=1001",
                         "/review/logs?limit=abc"):
                code, raw = self._get(path)
                self.assertEqual(code, 400, f"{path} → {code}")
            code, _ = self._get("/review/logs?limit=5")
            self.assertEqual(code, 200)
        finally:
            self._stop()

    def test_head_supported_without_body(self):
        import socket
        self._start()
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                s.sendall(b"HEAD /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                data = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            status = int(head.split(b" ")[1])
            self.assertEqual(status, 200, f"HEAD /health → {status}")
            self.assertEqual(body, b"", "HEAD 不应返回 body")
            self.assertIn(b"Content-Length:", head)
        finally:
            self._stop()


class TestRound30StaticReview(unittest.TestCase):
    """第 30 轮（阻塞式子代理静态审查）7 条回归。"""

    def setUp(self):
        store.init_db()

    def _start(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def _call(self, method, path, body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=json.dumps(body if body is not None else {}).encode(),
                      headers={"Content-Type": "application/json"})
            r = c.getresponse()
            raw = r.read()
            try:
                return r.status, json.loads(raw or b"{}")
            except Exception:  # noqa: BLE001
                return r.status, {}
        finally:
            c.close()

    def test_migrated_insert_has_created_at(self):
        # 迁移库里新插入的 mastery_record 必须带创建时间（否则 ORDER BY/最新快照失效）
        rid = store.add_mastery("", False, note="x")
        rec = store.get_mastery_record(rid)
        self.assertTrue(rec.get("created_at"), f"created_at 为空: {rec}")

    def test_due_at_null_still_accepted(self):
        self._start()
        try:
            code, res = self._call("POST", "/review/register",
                                   {"card_id": "c_r30", "due_at": None})
            self.assertEqual(code, 201, f"{code} {res}")
        finally:
            self._stop()

    def test_correct_accepts_0_1_but_not_other_ints(self):
        self._start()
        try:
            code, _ = self._call("POST", "/mastery_records", {"correct": 1, "note": "a"})
            self.assertEqual(code, 201)
            code, _ = self._call("POST", "/mastery_records", {"correct": 0, "note": "b"})
            self.assertEqual(code, 201)
            code, res = self._call("POST", "/mastery_records", {"correct": 2})
            self.assertEqual(code, 400)
            self.assertEqual(res.get("error"), "bad_field_type")
        finally:
            self._stop()

    def test_patch_empty_or_nonstring_fk(self):
        store.add_knowledge_point("kp_r30", "课", "章", "点")
        rid = store.add_mastery("kp_r30", False, note="x")
        self._start()
        try:
            code, res = self._call("PATCH", f"/mastery_records/{rid}", {"kp_id": ""})
            self.assertEqual(code, 200, f"{code} {res}")
            self.assertIsNone(store.get_mastery_record(rid).get("kp_id"))
            code, res = self._call("PATCH", f"/mastery_records/{rid}", {"kp_id": 5})
            self.assertEqual(code, 400)
            self.assertEqual(res.get("error"), "unknown_ref")
        finally:
            self._stop()

    def test_card_id_error_not_bad_limit(self):
        self._start()
        try:
            code, res = self._call("GET", "/review/shadow?limit=5&card_id=%20")
            self.assertEqual(code, 400)
            self.assertEqual(res.get("error"), "bad_scheduler_query",
                             f"card_id 错误被报成 {res.get('error')}")
        finally:
            self._stop()

    def test_huge_int_and_bool_for_numeric(self):
        self._start()
        try:
            code, res = self._call("POST", "/mastery_records",
                                   {"stuck_sec": 9223372036854775808})
            self.assertEqual(code, 400)
            self.assertEqual(res.get("error"), "bad_field_type")
            code, res = self._call("POST", "/mastery_records", {"score": True})
            self.assertEqual(code, 400)
            code, res = self._call("POST", "/knowledge_point_relations",
                                   {"src_kp_id": "a", "dst_kp_id": "b",
                                    "edge_type": "related", "weight": 10 ** 400})
            self.assertEqual(code, 400)
            self.assertEqual(res.get("error"), "bad_field_type")
        finally:
            self._stop()

    def test_photo_associate_limit_guarded(self):
        self._start()
        try:
            for bad in ("abc", -1, 10 ** 12, None):
                code, res = self._call("POST", "/photo_associate",
                                       {"text": "虚静", "limit": bad})
                self.assertEqual(code, 200, f"limit={bad!r} → {code} {res}")
                self.assertEqual(res.get("source"), "local-knowledge-points-only")
        finally:
            self._stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
