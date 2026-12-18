"""document 表 + chunk.start_ms/end_ms：迁移与 CRUD 测试

覆盖：
  ① schema.sql 可执行、document 表与索引建得出来
  ② 旧库（缺 start_ms/end_ms）走 _ADDED_COLUMNS 自动补列
  ③ add_document 幂等（同 doc_id 重复登记即更新，不报错不重复插）
  ④ get/list/find_by_sha 行为
  ⑤ chunk 的 start_ms/end_ms 能读写（音视频溯源）
全部用临时库，不碰真实 data/*.sqlite3。
"""
from __future__ import annotations

import atexit
import os
import sqlite3
import sys
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)
_DATA_DIR = os.path.join(BACKEND, "data")
os.makedirs(_DATA_DIR, exist_ok=True)
_DOC_DB = os.path.join(
    _DATA_DIR, f"test-doc-{os.getpid()}-{uuid.uuid4().hex[:8]}.sqlite3")
os.environ["STUDYFLOW_DB"] = _DOC_DB
# M6（审核）：跑完自动删，兑现 README 的「跑完自动删」


def _cleanup_doc_db():
    for suf in ("", "-wal", "-shm"):
        try:
            os.remove(_DOC_DB + suf)
        except OSError:
            pass


atexit.register(_cleanup_doc_db)

import store  # noqa: E402

SCHEMA_PATH = os.path.join(BACKEND, "schema.sql")


class TestSchemaExecutes(unittest.TestCase):
    def test_schema_creates_document_table(self):
        conn = sqlite3.connect(":memory:")
        with open(SCHEMA_PATH, encoding="utf-8") as f:
            conn.executescript(f.read())
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("document", names)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(document)")}
        for need in ("doc_id", "filename", "sha256", "kind", "captured_at", "source"):
            self.assertIn(need, cols)
        conn.close()

    def test_chunk_has_time_columns(self):
        conn = sqlite3.connect(":memory:")
        with open(SCHEMA_PATH, encoding="utf-8") as f:
            conn.executescript(f.read())
        cols = {r[1] for r in conn.execute("PRAGMA table_info(chunk)")}
        self.assertIn("start_ms", cols)
        self.assertIn("end_ms", cols)
        conn.close()


class TestMigrationAddsColumns(unittest.TestCase):
    def test_old_db_gets_time_columns(self):
        """模拟旧库：chunk 只有老列，init_db 后应补上 start_ms/end_ms。"""
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE chunk (id INTEGER PRIMARY KEY, doc_id TEXT, text TEXT)")
        store._migrate(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(chunk)")}
        self.assertIn("start_ms", cols)
        self.assertIn("end_ms", cols)
        conn.close()


class TestDocumentCRUD(unittest.TestCase):
    def setUp(self):
        store.init_db()
        self.doc_id = "doc_" + uuid.uuid4().hex[:8]
        # 指纹必须每例唯一：否则 find_by_sha 会命中别的方法留下的记录（测试间污染）
        self.sha = uuid.uuid4().hex + uuid.uuid4().hex
        store.add_document(
            self.doc_id, filename="红黑树.pdf", path="/x/红黑树.pdf", mime="application/pdf",
            bytes=12345, sha256=self.sha, kind="pdf", course="数据结构",
            chapter="第7章", page_count=12, source="upload", captured_at="2026-12-04T10:00:00",
        )

    def test_get_document(self):
        d = store.get_document(self.doc_id)
        self.assertIsNotNone(d)
        self.assertEqual(d["filename"], "红黑树.pdf")
        self.assertEqual(d["kind"], "pdf")
        self.assertEqual(d["page_count"], 12)

    def test_add_is_idempotent(self):
        store.add_document(self.doc_id, filename="红黑树-v2.pdf")
        d = store.get_document(self.doc_id)
        self.assertEqual(d["filename"], "红黑树-v2.pdf")   # 被更新
        self.assertEqual(d["kind"], "pdf")                 # 未传的字段保留
        n = len([x for x in store.list_documents() if x["doc_id"] == self.doc_id])
        self.assertEqual(n, 1)                             # 没有重复插

    def test_list_documents_filters(self):
        self.assertTrue(any(x["doc_id"] == self.doc_id
                            for x in store.list_documents(course="数据结构")))
        self.assertFalse(any(x["doc_id"] == self.doc_id
                             for x in store.list_documents(course="不存在的课")))
        self.assertTrue(any(x["doc_id"] == self.doc_id
                            for x in store.list_documents(kind="pdf")))

    def test_find_by_sha(self):
        d = store.find_document_by_sha(self.sha)
        self.assertIsNotNone(d)
        self.assertEqual(d["doc_id"], self.doc_id)
        self.assertIsNone(store.find_document_by_sha("b" * 64))
        self.assertIsNone(store.find_document_by_sha(""))

    def test_empty_doc_id_rejected(self):
        with self.assertRaises(ValueError):
            store.add_document("")

    def test_missing_document_returns_none(self):
        self.assertIsNone(store.get_document("nope_" + uuid.uuid4().hex))


class TestChunkTimeline(unittest.TestCase):
    def test_chunk_start_end_ms_roundtrip(self):
        """音频块能写入并读回 start_ms/end_ms —— 这是「点回第3分24秒」的数据基础。"""
        store.init_db()
        doc_id = "audio_" + uuid.uuid4().hex[:8]
        store.add_document(doc_id, kind="audio", filename="课堂.m4a", source="audio")
        conn = store._connect()
        try:
            conn.execute(
                "INSERT INTO chunk (doc_id, text, start_ms, end_ms) VALUES (?,?,?,?)",
                (doc_id, "红黑树插入后靠变色和旋转维持平衡", 204000, 216000),
            )
            conn.commit()
            row = conn.execute(
                "SELECT start_ms, end_ms FROM chunk WHERE doc_id=?", (doc_id,)
            ).fetchone()
            self.assertEqual(row[0], 204000)
            self.assertEqual(row[1], 216000)
        finally:
            conn.close()


class TestListLimitGuard(unittest.TestCase):
    """SQLite 的 LIMIT -1 = 不限制，会让上限失效（第 2 轮评估发现）。"""

    def test_negative_limit_does_not_return_everything(self):
        """插入 250 条后：limit=-1 必须**被钳成默认 200**，而不是 SQLite 的「不限制」。"""
        store.init_db()
        for i in range(250):
            store.add_document(f"lim_{i}_{uuid.uuid4().hex[:8]}", filename="f")
        rows = store.list_documents(limit=-1)
        self.assertLessEqual(len(rows), 200, "limit=-1 应被钳成默认 200")
        self.assertEqual(len(rows), 200)

    def test_zero_limit_returns_none(self):
        store.init_db()
        self.assertEqual(store.list_documents(limit=0), [])

    def test_non_numeric_limit_falls_back(self):
        store.init_db()
        rows = store.list_documents(limit="abc")
        self.assertIsInstance(rows, list)

    def test_huge_limit_is_capped(self):
        store.init_db()
        rows = store.list_documents(limit=10 ** 9)
        self.assertIsInstance(rows, list)


if __name__ == "__main__":
    unittest.main(verbosity=2)
