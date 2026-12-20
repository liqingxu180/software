"""sqlite 存取 + 检索 + 轻量迁移（S4–S5 合规全开发版）。

本文件包含：
- B02: add_knowledge_point 改 UPSERT（ON CONFLICT DO UPDATE），重复写不清空 chunk.kp_id。
- B04: question / mastery_record 外键（建表在 schema.sql；旧库迁移为补列，FK 需新库生效）。
- B07: chunk.confidence 列 + 返回。
- P02: 向量以 struct 打包的 float32 二进制 blob 存储，读取兼容旧 JSON 文本。
- T01: 三核心对象 CRUD；错题本可解释可撤销可修正。
- T02: 写操作统一 threading.RLock（最小并发保护，鉴权留给队长决策）。
- C01/C02/合规新功能: structure / ocr / photo_associate / plan_template 的数据侧支撑。
"""

from __future__ import annotations

import functools
import hashlib
import heapq
import json
import os
import sqlite3
import struct
import sys
import time
import threading
import uuid
from array import array

import rag

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_PATH = os.path.join(HERE, "schema.sql")

# T02：所有写操作共用的最小并发锁（线程安全；不跨进程，不引入鉴权）。
WRITE_LOCK = threading.RLock()

# 第 22 轮（资源/异常安全）：很多读写函数是 `conn = _connect() … conn.close()`，
# 没有 try/finally —— 中间抛异常（典型是外键 IntegrityError）时，异常 traceback 会让
# 栈帧保持存活，连接与未回滚的事务一直占着 sqlite 写锁，后续写请求 `database is locked`
# （一次非法 /mastery_records 就能让后面所有写请求 500）。
# 修法：_connect() 把连接记进线程局部栈，文件末尾用 _autoclose_conn 包装层在
# 「本次调用结束（含异常）」统一 close；函数体不动（减少与队友的冲突）。
_CONN_STACK = threading.local()

# 当前 schema 里「后加的列」清单：旧库缺哪个就 ALTER 补哪个。
# CREATE TABLE IF NOT EXISTS 不会给已存在的表加列，所以必须显式补齐。
_ADDED_COLUMNS = {
    "chunk": {
        "course": "TEXT DEFAULT ''", "chapter": "TEXT DEFAULT ''",
        "kp_id": "TEXT", "kp_name": "TEXT DEFAULT ''", "difficulty": "TEXT DEFAULT ''",
        "source": "TEXT DEFAULT ''", "version": "TEXT DEFAULT 'v1'",
        "page": "INTEGER DEFAULT 0", "ord": "INTEGER DEFAULT 0",
        "confidence": "REAL DEFAULT 1.0",
        "start_ms": "INTEGER DEFAULT 0", "end_ms": "INTEGER DEFAULT 0",
    },
    "knowledge_point": {
        "prereq": "TEXT DEFAULT ''", "related_courses": "TEXT DEFAULT ''",
        "difficulty": "TEXT DEFAULT ''", "importance": "REAL DEFAULT 0.5",
        "source": "TEXT DEFAULT ''", "version": "TEXT DEFAULT 'v1'",
    },
    "assignment_session": {
        "reviewed": "INTEGER DEFAULT 0",
        "mastery_id": "TEXT DEFAULT ''",
    },
    "question": {
        "kp_id": "TEXT", "qtype": "TEXT DEFAULT ''", "difficulty": "TEXT DEFAULT ''",
        "source": "TEXT DEFAULT ''", "version": "TEXT DEFAULT 'v1'",
    },
    "mastery_record": {
        "kp_id": "TEXT",
        "qid": "TEXT",
        "wrong_answer": "TEXT DEFAULT ''",
        "error_type": "TEXT DEFAULT ''",
        # 第 29 轮：旧库（B04 之前的 mastery_record）缺下面这几列，迁移后
        # list_mastery_records / add_mastery / mastery_stats 都会报 no such column。
        "difficulty": "TEXT DEFAULT ''",
        "correct": "INTEGER DEFAULT 0",
        "score": "REAL DEFAULT 0",
        "stuck_sec": "INTEGER DEFAULT 0",
        "note": "TEXT DEFAULT ''",
        "first_cause": "TEXT DEFAULT ''",
        "review_count": "INTEGER DEFAULT 0",
        "mastery_status": "TEXT DEFAULT '未掌握'",
        "reason": "TEXT DEFAULT ''",
        "revoked": "INTEGER DEFAULT 0",
        "created_at": "TEXT DEFAULT ''",   # 旧库没有；ALTER 不能用非常量默认值
    },
    "review_log": {
        "context_id": "TEXT DEFAULT ''",
    },
    "review_intent": {
        "context_id": "TEXT DEFAULT ''",
        "consumed_at": "TEXT",
    },
}


def db_path() -> str:
    """惰性解析数据库路径（换库/测试不必重开进程）。"""
    return os.environ.get("STUDYFLOW_DB") or os.path.join(HERE, "data", "kb.sqlite3")


def _connect() -> sqlite3.Connection:
    path = db_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    stack = getattr(_CONN_STACK, "stack", None)
    if stack is not None:
        stack.append(conn)         # 由 _autoclose_conn 在调用结束时统一 close
    return conn


def _migrate(conn: sqlite3.Connection) -> list[str]:
    """把旧库补齐到当前 schema（补列；FK 约束在新建库由 schema.sql 声明）。"""
    applied: list[str] = []
    for table, cols in _ADDED_COLUMNS.items():
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type=? AND name=?", ("table", table)
        ).fetchone()
        if not exists:
            continue
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, ddl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                applied.append(f"{table}.{col}")
    conn.commit()
    return applied


def init_db(conn: sqlite3.Connection | None = None) -> list[str]:
    """建库/升级：先补列再建表/索引（旧库缺 kp_id 时直接建索引会报错）。"""
    own = conn is None
    conn = conn or _connect()
    applied = _migrate(conn)
    with WRITE_LOCK:
        with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
            conn.executescript(f.read())
        conn.commit()
        applied += _backfill_relations(conn)
    if own:
        conn.close()
    return applied


# ---- P02：向量二进制编解码（float32 小端，紧凑、跨版本可读） ----------------

def encode_vec(vec) -> bytes:
    """list[float] → bytes（float32）。256 维 = 1024 B，比 JSON ~2555 B 小 ~2.5×。"""
    return struct.pack("<%df" % len(vec), *vec)


def decode_vec(raw) -> list[float]:
    """兼容读：bytes/float32 blob 与旧 JSON 文本数组都支持。"""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        b = bytes(raw)
        n = len(b) // 4
        return list(struct.unpack("<%df" % n, b[: n * 4]))
    if isinstance(raw, str):
        return json.loads(raw)
    raise TypeError("unsupported vec storage type: %s" % type(raw).__name__)


def _pack_vec(vec) -> bytes:
    return encode_vec(vec)


# ---- P03：常驻向量索引（一次读盘 + C 级解码，按库签名缓存复用） --------------
# 瓶颈口径（README 性能纪律）：旧 search 每次全表读盘 + struct 解码 + Python 生成器
# 打分，5 万块端到端 ~2.6s。此处把向量常驻内存（array('f')），打分走 math.sumprod，
# 元数据只取 top-k，避免每次搬运全表 text/blob。写库后签名变化自动重建缓存。

_CACHE_LOCK = threading.RLock()
_VEC_CACHE: dict = {}  # db_path -> {"sig", "ids", "docs", "vecs", "lsh", "lsh_sig"}


def _vec_signature(conn: sqlite3.Connection | None = None) -> tuple:
    """廉价库签名（O(1) stat，避免每次 COUNT(*) 全表扫描）。

    主库 + WAL/SHM 的 mtime_ns 与 size：任何已提交增删改都会改变它。
    非 WAL 模式（本后端默认）每次 commit 都更新主库文件；WAL 模式一并 stat -wal/-shm。
    """
    path = db_path()
    sig: list = []
    for p in (path, path + "-wal", path + "-shm"):
        try:
            st = os.stat(p)
            sig.extend((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.extend((0, 0))
    return tuple(sig)


def decode_vec_fast(raw):
    """float32 小端 blob → array('f')（C 级 frombytes，比 struct.unpack+list 快约 3×）。

    兼容旧 JSON 文本数组；大端机器自动 byteswap 以匹配 encode_vec 的小端约定。
    """
    if isinstance(raw, (bytes, bytearray, memoryview)):
        a = array("f")
        a.frombytes(bytes(raw))
        if sys.byteorder != "little":
            a.byteswap()
        return a
    if isinstance(raw, str):
        return array("f", json.loads(raw))
    raise TypeError("unsupported vec storage type: %s" % type(raw).__name__)


def _load_vec_index(conn: sqlite3.Connection) -> dict:
    """常驻向量索引：{sig, ids, docs, vecs}。签名命中直接复用，否则一次读盘重建。"""
    path = db_path()
    sig = _vec_signature(conn)
    with _CACHE_LOCK:
        ent = _VEC_CACHE.get(path)
        if ent is not None and ent["sig"] == sig:
            return ent
        rows = conn.execute(
            "SELECT c.id, c.doc_id, v.vec FROM chunk c JOIN chunk_vec v ON v.chunk_id=c.id"
        ).fetchall()
        ids, docs, vecs = [], [], []
        for r in rows:
            ids.append(r[0])
            docs.append(r[1])
            vecs.append(decode_vec_fast(r[2]))
        dims = {len(v) for v in vecs}
        uniform_dim = next(iter(dims)) if len(dims) == 1 else None
        ent = {"sig": sig, "ids": ids, "docs": docs, "vecs": vecs,
               "uniform_dim": uniform_dim}
        _VEC_CACHE[path] = ent
        return ent


def invalidate_vec_cache() -> None:
    """显式清空常驻索引（换库/测试隔离用）；正常写库由签名变化自动失效。"""
    with _CACHE_LOCK:
        _VEC_CACHE.clear()


# ---- corpus / ingest / search ----------------------------------------------

def normalize_corpus(corpus) -> list[str] | None:
    """把前端传来的 corpus 归一成 doc_id 列表。

    None / "" / [] → None（全库）；字符串 → [字符串]；
    [{doc_id|id|title}] 数组 → 提取 doc_id（C06：解析数组）。
    """
    if corpus in (None, "", [], {}):
        return None
    if isinstance(corpus, str):
        return [corpus]
    if isinstance(corpus, (list, tuple)):
        out: list[str] = []
        for it in corpus:
            if isinstance(it, str):
                out.append(it)
            elif isinstance(it, dict):
                for k in ("doc_id", "id", "title"):
                    v = it.get(k)
                    if isinstance(v, str) and v:
                        out.append(v)
                        break
        return out or None
    return None


def ingest_document(
    doc_id: str,
    text: str,
    *,
    course: str = "",
    chapter: str = "",
    kp_name: str = "",
    kp_id: str = "",
    difficulty: str = "",
    source: str = "",
    version: str = "v1",
    confidence: float = 1.0,
    conn: sqlite3.Connection | None = None,
    filename: str = "",
    path: str = "",
    mime: str = "",
    kind: str = "text",
) -> dict:
    own = conn is None
    conn = conn or _connect()
    emb = rag.get_embedder()
    with WRITE_LOCK:
        conn.execute("DELETE FROM chunk_vec WHERE chunk_id IN (SELECT id FROM chunk WHERE doc_id=?)", (doc_id,))
        conn.execute("DELETE FROM chunk WHERE doc_id=?", (doc_id,))

        pieces = rag.chunk_text(text)
        texts = [f"{kp_name} {chapter} {p['text']}" for p in pieces]
        vecs = emb.embed_batch(texts) if hasattr(emb, "embed_batch") else [emb.embed(t) for t in texts]
        n = 0
        for p, vec in zip(pieces, vecs):
            cur = conn.execute(
                """INSERT INTO chunk (doc_id,course,chapter,kp_id,kp_name,difficulty,source,version,page,ord,confidence,text)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (doc_id, course, chapter, kp_id or None, kp_name, difficulty, source, version,
                 p["page"], p["ord"], confidence, p["text"]),
            )
            cid = cur.lastrowid
            conn.execute(
                "INSERT INTO chunk_vec (chunk_id,dim,vec) VALUES (?,?,?)",
                (cid, len(vec), sqlite3.Binary(_pack_vec(vec))),
            )
            n += 1
        # M7（审核）：document 表之前只有 schema/CRUD/测试，没有任何生产写入。
        # 在同一个事务里登记源文件（bytes + sha256 指纹，可供 find_document_by_sha 查重）。
        # R6（2026-12-18 复核）：补 filename/path/mime/kind —— /ingest 可透传。
        try:
            raw = text.encode("utf-8") if isinstance(text, str) else b""
            conn.execute(
                """INSERT INTO document
                   (doc_id, filename, path, mime, bytes, sha256, kind, course, chapter,
                    source, version, captured_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(doc_id) DO UPDATE SET
                     filename=excluded.filename, path=excluded.path, mime=excluded.mime,
                     bytes=excluded.bytes, sha256=excluded.sha256, kind=excluded.kind,
                     course=excluded.course, chapter=excluded.chapter,
                     source=excluded.source, version=excluded.version""",
                (doc_id, filename or "", path or "", mime or "", len(raw),
                 hashlib.sha256(raw).hexdigest(), kind or "text",
                 course, chapter, source, version, time.strftime("%Y-%m-%dT%H:%M:%S")))
        except Exception:  # noqa: BLE001
            pass          # 登记失败不影响导入本身
        conn.commit()
    result = {"doc_id": doc_id, "chunks": n, "embedder": emb.name}
    if own:
        conn.close()
    return result


def ingest_file(path: str, **meta) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    doc_id = meta.pop("doc_id", None) or os.path.splitext(os.path.basename(path))[0]
    # ⚠️ importance 是 knowledge_point 表的字段，ingest_document 没有这个参数。
    # server.SEED_META 把它一起传进来（B3 提交 918e81d 加入），空库首次启动会
    # TypeError 直接起不来（已有数据的库因为 chunks>0 跳过种子，才没暴露）。
    meta.pop("importance", None)
    meta.setdefault("filename", os.path.basename(path))
    meta.setdefault("path", path)
    return ingest_document(doc_id, text, **meta)


def _row_to_item(r: sqlite3.Row, score: float | None = None) -> dict:
    meta_bits = [r["source"] or r["doc_id"]]
    if r["page"]:
        meta_bits.append(f"第 {r['page']} 页")
    if score is not None:
        meta_bits.append(f"相似度 {score:.3f}")
    s = None if score is None else round(score, 4)
    hit = r["text"][:180]
    return {
        "title": r["kp_name"] or r["chapter"] or r["doc_id"],
        "meta": " · ".join(meta_bits),
        "hit": hit,
        "tag": r["kp_name"] or r["chapter"] or "",
        # C04: score / match 正式字段（下划线版本保留兼容）
        "score": s,
        "match": hit,
        "_score": s,
        "_doc_id": r["doc_id"],
        "_page": r["page"],
        "_ord": r["ord"],
        # B07: 块级置信度（<0.8 由前端标黄）
        "confidence": r["confidence"] if "confidence" in r.keys() else 1.0,
    }


DEFAULT_MIN_SCORE = 0.15


def search(
    query: str,
    corpus=None,
    k: int = 5,
    conn: sqlite3.Connection | None = None,
    min_score: float | None = None,
) -> list[dict]:
    """返回 [{title, meta, hit, tag, score, match, ...}]，与 MockRAG.search 兼容（新增字段不破坏渲染）。

    - 无命中返回 []（让前端「没找到就回退」能触发）；
    - 空 query 按 ord 返回前 k 块（浏览语义，不受阈值限制）；
    - corpus 过滤后为空时退化全库并标记 _corpus_fallback，不静默返回空。
    """
    own = conn is None
    conn = conn or _connect()
    doc_ids = normalize_corpus(corpus)
    threshold = DEFAULT_MIN_SCORE if min_score is None else float(min_score)

    where, params = "", ()
    if doc_ids:
        where = " WHERE c.doc_id IN (%s)" % ",".join("?" * len(doc_ids))
        params = tuple(doc_ids)

    q = (query or "").strip()
    if not q:
        rows = conn.execute(
            f"SELECT c.* FROM chunk c{where} ORDER BY c.doc_id, c.ord LIMIT ?", params + (k,)
        ).fetchall()
        out = [_row_to_item(r) for r in rows]
        if own:
            conn.close()
        return out

    emb = rag.get_embedder()
    qv = emb.embed(q)  # list[float]；实测 sumprod(list_q, array_v) 最快
    qdim = len(qv)
    idx = _load_vec_index(conn)
    ids, docs, vecs = idx["ids"], idx["docs"], idx["vecs"]
    n = len(ids)
    sumprod = rag._sumprod

    # corpus 过滤（内存）；过滤后为空 → 退化全库并标记 _corpus_fallback（不静默返回空）
    fallback = False
    if doc_ids:
        dset = set(doc_ids)
        cand = [i for i in range(n) if docs[i] in dset]
        if not cand:
            fallback = True
            cand = None  # 全库
    else:
        cand = None  # 全库

    # 精确打分（C 级 math.sumprod）+ top-k。维度一致走无守卫快路径；
    # 混合维度（历史数据）逐块守卫，不等长记 -1 不参与命中。
    if cand is None and idx.get("uniform_dim") == qdim:
        scores = [sumprod(qv, v) for v in vecs]
        top = heapq.nlargest(k, zip(scores, ids))
    else:
        rng = cand if cand is not None else range(n)
        scores = [sumprod(qv, vecs[i]) if len(vecs[i]) == qdim else -1.0 for i in rng]
        top = heapq.nlargest(k, zip(scores, (ids[i] for i in rng)))

    top = [(s, cid) for s, cid in top if s >= threshold]
    if not top:
        if own:
            conn.close()
        return []

    # 只取 top-k 元数据（避免每次搬运全表 text/blob）
    top_ids = [cid for _, cid in top]
    placeholders = ",".join("?" * len(top_ids))
    rows = conn.execute(
        f"SELECT * FROM chunk WHERE id IN ({placeholders})", tuple(top_ids)
    ).fetchall()
    by_id = {r["id"]: r for r in rows}
    out = []
    for s, cid in top:
        r = by_id.get(cid)
        if r is None:
            continue
        it = _row_to_item(r, s)
        if fallback:
            it["_corpus_fallback"] = True
        out.append(it)
    if own:
        conn.close()
    return out



# ---- document：源文件元数据（溯源链锚点） ------------------------------------

_DOC_FIELDS = (
    "filename", "path", "mime", "bytes", "sha256", "kind",
    "course", "chapter", "page_count", "source", "captured_at", "version",
)


def add_document(doc_id: str, **kw) -> str:
    """登记一份源文件。同 doc_id 重复调用即更新（幂等）。"""
    if not doc_id:
        raise ValueError("doc_id is required")
    cols = [k for k in _DOC_FIELDS if k in kw]
    conn = _connect()
    try:
        with WRITE_LOCK:
            exists = conn.execute("SELECT 1 FROM document WHERE doc_id=?", (doc_id,)).fetchone()
            if exists:
                if cols:
                    sets = ", ".join(f"{k}=?" for k in cols)
                    conn.execute(f"UPDATE document SET {sets} WHERE doc_id=?",
                                 [kw[k] for k in cols] + [doc_id])
            else:
                allc = ["doc_id"] + cols
                ph = ", ".join("?" for _ in allc)
                conn.execute(f"INSERT INTO document ({', '.join(allc)}) VALUES ({ph})",
                             [doc_id] + [kw[k] for k in cols])
            conn.commit()
        return doc_id
    finally:
        conn.close()


def get_document(doc_id: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM document WHERE doc_id=?", (doc_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_documents(course: str | None = None, kind: str | None = None,
                   limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM document"
    where, args = [], []
    if course:
        where.append("course=?")
        args.append(course)
    if kind:
        where.append("kind=?")
        args.append(kind)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY doc_id LIMIT ?"
    # ⚠️ SQLite 的 LIMIT -1 等于**不限制**（会返回全表）。
    # 所以这里必须钳住：负数/非数字 → 走默认 200；上限 10000 防一次全量拉爆内存。
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = 200
    if lim < 0:
        lim = 200
    lim = min(lim, 10000)
    args.append(lim)
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def find_document_by_sha(sha256: str) -> dict | None:
    """按内容指纹查重（重复导入同一文件时用）。"""
    if not sha256:
        return None
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM document WHERE sha256=? LIMIT 1", (sha256,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def stats(conn: sqlite3.Connection | None = None) -> dict:
    own = conn is None
    conn = conn or _connect()
    q = lambda s: conn.execute(s).fetchone()[0]
    out = {
        "chunks": q("SELECT COUNT(*) FROM chunk"),
        "docs": q("SELECT COUNT(DISTINCT doc_id) FROM chunk"),
        "knowledge_point": q("SELECT COUNT(*) FROM knowledge_point"),
        "question": q("SELECT COUNT(*) FROM question"),
        "mastery_record": q("SELECT COUNT(*) FROM mastery_record"),
        # M11（审核）：/health 与 /stats 对外，不暴露本机绝对路径（只给文件名）
        "db": os.path.basename(db_path()),
    }
    if own:
        conn.close()
    return out


# ---- T01：三核心对象 CRUD ---------------------------------------------------

_KP_FIELDS = ("course", "chapter", "name", "prereq", "related_courses", "difficulty", "importance", "source", "version")


def list_knowledge_points(course: str | None = None) -> list[dict]:
    conn = _connect()
    if course:
        rows = conn.execute(
            "SELECT * FROM knowledge_point WHERE course=? ORDER BY id", (course,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM knowledge_point ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_knowledge_point(kp_id: str) -> dict | None:
    conn = _connect()
    r = conn.execute("SELECT * FROM knowledge_point WHERE id=?", (kp_id,)).fetchone()
    conn.close()
    return dict(r) if r else None


def add_knowledge_point(kp_id: str, course: str, chapter: str, name: str, **kw) -> str:
    """B02：UPSERT 而非 INSERT OR REPLACE —— 不删除旧行，chunk.kp_id 关联得以保留。"""
    conn = _connect()
    with WRITE_LOCK:
        conn.execute(
            """INSERT INTO knowledge_point (id,course,chapter,name,prereq,related_courses,difficulty,importance,source,version)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 course=excluded.course, chapter=excluded.chapter, name=excluded.name,
                 prereq=excluded.prereq, related_courses=excluded.related_courses,
                 difficulty=excluded.difficulty, importance=excluded.importance,
                 source=excluded.source, version=excluded.version""",
            (kp_id, course, chapter, name, kw.get("prereq", ""), kw.get("related_courses", ""),
             kw.get("difficulty", ""), float(kw.get("importance", 0.5)), kw.get("source", ""), kw.get("version", "v1")),
        )
        conn.commit()
    conn.close()
    return kp_id


def update_knowledge_point(kp_id: str, patch: dict) -> bool:
    return _update("knowledge_point", "id", kp_id, patch,
                   ("course", "chapter", "name", "prereq", "related_courses", "difficulty", "importance", "source", "version"))


def delete_knowledge_point(kp_id: str) -> bool:
    return _delete("knowledge_point", "id", kp_id)


# ---- R1：知识点关联关系表（S5 决议 3 / ADR-001，轻量关系表为事实源、图谱为视图） ----

_RELATION_EDGES = ("prerequisite", "related", "shared")


def _backfill_relations(conn: sqlite3.Connection) -> list[str]:
    """把旧 knowledge_point.prereq（逗号分隔 kp id）幂等迁为 prerequisite 边。

    语义：prereq 存的是「当前知识点的前置 id」，关系表 prerequisite 边 src=前置、dst=当前，
    故插 (前置 id, 当前 id)。仅回填单课内前置（src/dst 同 course、dst 存在）；
    related_courses 是跨课程名，留作 deprecated 派生缓存，shared 边仅预留契约不在 v1 回填。
    """
    rows = conn.execute(
        "SELECT id, course, prereq FROM knowledge_point WHERE prereq IS NOT NULL AND prereq != ''"
    ).fetchall()
    if not rows:
        return []
    course_of = {r["id"]: r["course"] for r in conn.execute("SELECT id, course FROM knowledge_point")}
    n = 0
    for r in rows:
        cur_kp = r["id"]
        for pre in (x.strip() for x in r["prereq"].split(",")):
            if not pre or pre == cur_kp or pre not in course_of:
                continue
            if course_of[pre] != r["course"]:      # 跨课程前置不在 v1 单课回填范围
                continue
            cur = conn.execute(
                """INSERT OR IGNORE INTO knowledge_point_relation
                   (src_kp_id, dst_kp_id, edge_type, source)
                   VALUES (?, ?, 'prerequisite', 'backfill')""",
                (pre, cur_kp),
            )
            n += cur.rowcount
    conn.commit()
    return [f"knowledge_point_relation.backfill({n})"] if n else []


def add_relation(src_kp_id: str, dst_kp_id: str, edge_type: str, weight: float = 1.0,
                 source: str = "manual", course_id: str | None = None) -> bool:
    """新增一条关联边（UNIQUE(src,dst,edge_type) 幂等，重复返回 False）。

    edge_type 限 prerequisite/related/shared；非法/自环/空 id 返回 False，不抛异常。
    """
    if (edge_type not in _RELATION_EDGES or not src_kp_id or not dst_kp_id
            or src_kp_id == dst_kp_id):
        return False
    conn = _connect()
    with WRITE_LOCK:
        cur = conn.execute(
            """INSERT OR IGNORE INTO knowledge_point_relation
               (src_kp_id, dst_kp_id, edge_type, course_id, weight, source)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (src_kp_id, dst_kp_id, edge_type, course_id, weight, source),
        )
        conn.commit()
        inserted = cur.rowcount > 0
    conn.close()
    return inserted


def list_relations(course: str | None = None) -> list[dict]:
    """列出关联边；course 给定时只返回 src 知识点属于该课程的边（单课视图，图谱投影用）。"""
    conn = _connect()
    if course:
        rows = conn.execute(
            """SELECT r.* FROM knowledge_point_relation r
               JOIN knowledge_point k ON r.src_kp_id = k.id
               WHERE k.course = ? ORDER BY r.edge_type, r.src_kp_id, r.dst_kp_id""",
            (course,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM knowledge_point_relation ORDER BY edge_type, src_kp_id, dst_kp_id"
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def relations_for_course(course: str) -> list[dict]:
    """单课关联边（prerequisite/related），跨课程 shared 边仅预留契约不在本视图展开。"""
    return list_relations(course)


_Q_FIELDS = ("kp_id", "stem", "qtype", "difficulty", "source", "version")


def list_questions() -> list[dict]:
    conn = _connect()
    rows = conn.execute("SELECT * FROM question ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_question(qid: str) -> dict | None:
    conn = _connect()
    r = conn.execute("SELECT * FROM question WHERE id=?", (qid,)).fetchone()
    conn.close()
    return dict(r) if r else None


def add_question(qid: str, kp_id: str, stem: str, **kw) -> str:
    conn = _connect()
    with WRITE_LOCK:
        conn.execute(
            """INSERT INTO question (id,kp_id,stem,qtype,difficulty,source,version)
               VALUES (?,?,?,?,?,?,?)""",
            (qid, kp_id or None, stem, kw.get("qtype", ""), kw.get("difficulty", ""),
             kw.get("source", ""), kw.get("version", "v1")),
        )
        conn.commit()
    conn.close()
    return qid


def update_question(qid: str, patch: dict) -> bool:
    return _update("question", "id", qid, patch, _Q_FIELDS)


def delete_question(qid: str) -> bool:
    return _delete("question", "id", qid)


_M_FIELDS = (
    "qid", "kp_id", "wrong_answer", "error_type", "difficulty", "first_cause",
    "review_count", "mastery_status", "correct", "score", "stuck_sec", "note", "reason", "revoked",
)


def list_mastery_records(include_revoked: bool = False) -> list[dict]:
    conn = _connect()
    sql = "SELECT * FROM mastery_record"
    if not include_revoked:
        sql += " WHERE COALESCE(revoked,0)=0"
    sql += " ORDER BY created_at DESC"
    rows = conn.execute(sql).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_mastery_record(rid: str) -> dict | None:
    conn = _connect()
    r = conn.execute("SELECT * FROM mastery_record WHERE id=?", (rid,)).fetchone()
    conn.close()
    return dict(r) if r else None


def mastery_stats() -> dict[str, dict]:
    """按 kp_id 聚合作答记录（仅未撤销），供 S6 B3 三层权重引擎用。

    返回 {kp_id: {total, wrong, latest_status, latest_score, last_created, review_count}}。
    群体匿名难点热度复用同一聚合：v1 单实例下 total 即「群体有效作答数」（匿名、不含个体身份），
    按知识点维度 ≥30 条才启用热度因子（规格 §4.1 冷启动）。
    """
    conn = _connect()
    rows = conn.execute(
        "SELECT kp_id, correct, score, mastery_status, review_count, created_at "
        "FROM mastery_record WHERE COALESCE(revoked,0)=0 AND kp_id IS NOT NULL "
        "ORDER BY created_at ASC"
    ).fetchall()
    conn.close()
    stats: dict[str, dict] = {}
    for r in rows:
        kp = r["kp_id"]
        s = stats.setdefault(kp, {
            "total": 0, "wrong": 0, "latest_status": "未掌握",
            "latest_score": 0.0, "last_created": None, "review_count": 0,
        })
        s["total"] += 1
        if not r["correct"]:
            s["wrong"] += 1
        # created_at 升序 → 末条即最新快照
        s["latest_status"] = r["mastery_status"] or "未掌握"
        s["latest_score"] = float(r["score"] or 0.0)
        s["last_created"] = r["created_at"]
        s["review_count"] = int(r["review_count"] or 0)
    return stats


def add_mastery(kp_id: str, correct: bool, score: float = 0.0, stuck_sec: int = 0,
                note: str = "", qid: str = "", **kw) -> str:
    rid = kw.pop("id", None) or uuid.uuid4().hex[:12]
    conn = _connect()
    with WRITE_LOCK:
        conn.execute(
            """INSERT INTO mastery_record
               (id,kp_id,qid,correct,score,stuck_sec,note,wrong_answer,error_type,difficulty,
                first_cause,review_count,mastery_status,reason,revoked,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now','localtime'))""",
            (rid, kp_id or None, qid or None, 1 if correct else 0, score, stuck_sec, note,
             kw.get("wrong_answer", ""), kw.get("error_type", ""), kw.get("difficulty", ""),
             kw.get("first_cause", ""), int(kw.get("review_count", 0)), kw.get("mastery_status", "未掌握"),
             kw.get("reason", ""), int(kw.get("revoked", 0))),
        )
        conn.commit()
    conn.close()
    return rid


def update_mastery_record(rid: str, patch: dict) -> bool:
    return _update("mastery_record", "id", rid, patch, _M_FIELDS)


def delete_mastery_record(rid: str) -> bool:
    return _delete("mastery_record", "id", rid)


def _update(table: str, key: str, value: str, patch: dict, allowed) -> bool:
    fields = [f for f in allowed if f in patch]
    if not fields:
        return False
    sets = ",".join(f"{f}=?" for f in fields)
    conn = _connect()
    with WRITE_LOCK:
        cur = conn.execute(f"UPDATE {table} SET {sets} WHERE {key}=?", tuple(patch[f] for f in fields) + (value,))
        conn.commit()
        ok = cur.rowcount > 0
    conn.close()
    return ok


def _delete(table: str, key: str, value: str) -> bool:
    conn = _connect()
    with WRITE_LOCK:
        cur = conn.execute(f"DELETE FROM {table} WHERE {key}=?", (value,))
        conn.commit()
        ok = cur.rowcount > 0
    conn.close()
    return ok


# ---- C01/C02/合规新功能的数据支撑 ------------------------------------------

def stored_chunks(limit: int = 200) -> list[dict]:
    """给 /structure 用：从库里取块，带溯源三元组与置信度。"""
    conn = _connect()
    rows = conn.execute(
        "SELECT doc_id,course,chapter,kp_id,kp_name,page,ord,confidence,text FROM chunk "
        "ORDER BY doc_id,ord LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def photo_candidates(text: str, limit: int = 5) -> list[dict]:
    """拍照联想前半段：仅用本地已有的知识点做字符串匹配，零网络、零外部数据。

    返回候选知识点 + 命中依据（哪些本地块含该词），needs_confirm 由 server 层置 true。
    """
    text = (text or "").strip()
    if not text:
        return []
    conn = _connect()
    rows = conn.execute(
        """SELECT kp.id, kp.name, kp.course, kp.chapter,
                  COUNT(c.id) AS chunk_hits, MIN(c.page) AS sample_page
           FROM knowledge_point kp LEFT JOIN chunk c ON c.kp_id=kp.id
          WHERE kp.name LIKE ? OR c.text LIKE ?
          GROUP BY kp.id ORDER BY chunk_hits DESC LIMIT ?""",
        (f"%{text}%", f"%{text}%", limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def auto_capture_wrong(kp_id: str, *, reason: str, qid: str = "", wrong_answer: str = "",
                       error_type: str = "", first_cause: str = "", difficulty: str = "",
                       score: float = 0.0, note: str = "") -> str:
    """可解释（reason）+ 可撤销（revoked=0，可 PATCH 置 1）+ 可修正（PUT/PATCH）。"""
    return add_mastery(
        kp_id, False, score=score, qid=qid, note=note,
        wrong_answer=wrong_answer, error_type=error_type, difficulty=difficulty,
        first_cause=first_cause, reason=reason,
    )


# 兼容旧调用名
add_mastery_record = add_mastery


# ---- B4 出题可解释日志 + 意愿持久化（UC8 scope/撤销）------------------------

def add_review_log(course: str, scope: str, must_include, exclude,
                   prompt_details, items, excluded=None, **kw) -> str:
    """每次出题决策留痕：提示文案结构化（prompt_details）+ 完整 reason 快照（payload）。"""
    lid = kw.pop("id", None) or uuid.uuid4().hex[:12]
    context_id = str(kw.pop("context_id", "") or "").strip()
    payload = json.dumps({"items": items or [], "excluded": excluded or []}, ensure_ascii=False)
    conn = _connect()
    with WRITE_LOCK:
        conn.execute(
            """INSERT INTO review_log
               (id,course,scope,context_id,must_include,exclude,prompt_details,item_count,payload)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (lid, course or "", scope or "task", context_id,
             ",".join(must_include or []), ",".join(exclude or []),
             json.dumps(prompt_details or [], ensure_ascii=False),
             len(items or []), payload),
        )
        conn.commit()
    conn.close()
    return lid


def list_review_logs(course: str | None = None, limit: int = 50) -> list[dict]:
    conn = _connect()
    sql = "SELECT * FROM review_log"
    args: list = []
    if course:
        sql += " WHERE course=?"
        args.append(course)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(int(limit))
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["prompt_details"] = json.loads(d.get("prompt_details") or "[]")
        d["payload"] = json.loads(d.get("payload") or "{}")
        d["must_include"] = [x for x in (d.get("must_include") or "").split(",") if x]
        d["exclude"] = [x for x in (d.get("exclude") or "").split(",") if x]
        out.append(d)
    return out


def add_intent(kp_id: str, kind: str, scope: str = "task",
               course: str = "", reason: str = "", context_id: str = "") -> str:
    """新增/重新激活意愿；context_id 是任务/周期边界，缺失时拒绝持久化。

    同 kp+kind+scope 只保留当前一条配置；撤销或 task 消费后再加会清空
    revoked_at/consumed_at。历史组卷快照仍在 review_log，不靠旧意愿行还原。
    """
    context_id = str(context_id or "").strip()
    if (kind not in ("must_include", "exclude") or scope not in ("task", "cycle")
            or not kp_id or not context_id):
        return ""
    iid = uuid.uuid4().hex[:12]
    conn = _connect()
    with WRITE_LOCK:
        conn.execute(
            """INSERT INTO review_intent (id,kp_id,kind,course,scope,context_id,reason)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(kp_id,kind,scope) DO UPDATE SET
                 revoked_at=NULL, consumed_at=NULL, context_id=excluded.context_id,
                 reason=excluded.reason, course=excluded.course""",
            (iid, kp_id, kind, course or "", scope, context_id, reason or ""),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id FROM review_intent WHERE kp_id=? AND kind=? AND scope=?",
            (kp_id, kind, scope)).fetchone()
    conn.close()
    return row["id"] if row else iid


def get_intent(iid: str) -> dict | None:
    conn = _connect()
    row = conn.execute("SELECT * FROM review_intent WHERE id=?", (iid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def list_intents(course: str | None = None, scope: str | None = None,
                 include_revoked: bool = False, context_id: str | None = None) -> list[dict]:
    conn = _connect()
    sql = "SELECT * FROM review_intent"
    args: list = []
    wh: list[str] = []
    if not include_revoked:
        wh.append("revoked_at IS NULL")
    if course:
        wh.append("course=?")
        args.append(course)
    if scope:
        wh.append("scope=?")
        args.append(scope)
    if context_id is not None:
        wh.append("context_id=?")
        args.append(context_id)
    if wh:
        sql += " WHERE " + " AND ".join(wh)
    sql += " ORDER BY created_at DESC"
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def revoke_intent(iid: str) -> bool:
    """撤销意愿（软删除：置 revoked_at，仍可追溯）。"""
    conn = _connect()
    with WRITE_LOCK:
        cur = conn.execute(
            "UPDATE review_intent SET revoked_at=datetime('now','localtime') "
            "WHERE id=? AND revoked_at IS NULL", (iid,))
        conn.commit()
        ok = cur.rowcount > 0
    conn.close()
    return ok


def active_intents(course: str | None = None, task_id: str | None = None,
                   cycle_id: str | None = None) -> dict:
    """只取显式上下文中的意愿；缺上下文、空 context_id、跨任务/周期均不生效。"""
    task_id = str(task_id or "").strip()
    cycle_id = str(cycle_id or "").strip()
    rows = list_intents(course=course, include_revoked=False)
    rows = [r for r in rows if r.get("context_id") and (
        (r["scope"] == "task" and task_id and r["context_id"] == task_id)
        or (r["scope"] == "cycle" and cycle_id and r["context_id"] == cycle_id)
    )]
    return {
        "must_include": sorted({r["kp_id"] for r in rows if r["kind"] == "must_include"}),
        "exclude": sorted({r["kp_id"] for r in rows if r["kind"] == "exclude"}),
    }


def consume_task_intents(course: str, task_id: str) -> int:
    """组卷成功后消费该任务的一次性意愿；cycle 与历史日志不受影响。"""
    if not str(task_id or "").strip():
        return 0
    conn = _connect()
    with WRITE_LOCK:
        cur = conn.execute(
            """UPDATE review_intent
               SET consumed_at=datetime('now','localtime'), revoked_at=datetime('now','localtime')
               WHERE course=? AND scope='task' AND context_id=? AND revoked_at IS NULL""",
            (course or "", str(task_id).strip()),
        )
        conn.commit()
        count = cur.rowcount
    conn.close()
    return count


# ===== 苏格拉底四步 / 作业模式（产品规格 §2 §3）==============================

def _jload(raw, default=None):
    try:
        return json.loads(raw) if raw else (default if default is not None else {})
    except Exception:  # noqa: BLE001
        return default if default is not None else {}


def add_socratic(sid: str, course: str = "", chapter: str = "", kp_id: str = "",
                 kp_name: str = "", step: str = "diagnose", probe_count: int = 0,
                 payload=None) -> str:
    conn = _connect()
    try:
        with WRITE_LOCK:
            conn.execute(
                "INSERT INTO socratic_session (id,course,chapter,kp_id,kp_name,step,probe_count,payload)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (sid, course or "", chapter or "", kp_id or "", kp_name or "", step or "diagnose",
                 int(probe_count or 0), json.dumps(payload or {}, ensure_ascii=False)))
            conn.commit()
        return sid
    finally:
        conn.close()


def get_socratic(sid: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM socratic_session WHERE id=?", (sid,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def save_socratic(sid: str, **patch) -> bool:
    cols = {k: v for k, v in patch.items()
            if k in ("step", "probe_count", "payload", "course", "chapter", "kp_id", "kp_name")}
    if not cols:
        return False
    if "payload" in cols and not isinstance(cols["payload"], str):
        cols["payload"] = json.dumps(cols["payload"], ensure_ascii=False)
    conn = _connect()
    try:
        with WRITE_LOCK:
            sets = ", ".join(f"{k}=?" for k in cols)
            cur = conn.execute(f"UPDATE socratic_session SET {sets} WHERE id=?",
                               list(cols.values()) + [sid])
            conn.commit()
            return cur.rowcount > 0
    finally:
        conn.close()


def add_hole_card(hid: str, course: str = "", chapter: str = "", kp_id: str = "",
                  kp_name: str = "", summary: str = "", evidence=None,
                  status: str = "open", created_at: str = "") -> str:
    conn = _connect()
    try:
        with WRITE_LOCK:
            conn.execute(
                "INSERT INTO hole_card (id,course,chapter,kp_id,kp_name,summary,evidence,status,created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (hid, course or "", chapter or "", kp_id or "", kp_name or "", summary or "",
                 json.dumps(evidence or {}, ensure_ascii=False), status or "open", created_at or ""))
            conn.commit()
        return hid
    finally:
        conn.close()


def list_hole_cards(course: str | None = None, status: str | None = None,
                    limit: int = 200) -> list[dict]:
    sql, args = "SELECT * FROM hole_card", []
    where = []
    if course:
        where.append("course=?")
        args.append(course)
    if status:
        where.append("status=?")
        args.append(status)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = 200
    if lim < 0:
        lim = 200
    args.append(min(lim, 5000))
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def add_assignment_session(aid: str, question: str = "", answer_key: str = "",
                           mode: str = "A", attempts: int = 0, payload=None,
                           created_at: str = "") -> str:
    conn = _connect()
    try:
        with WRITE_LOCK:
            conn.execute(
                "INSERT INTO assignment_session (id,question,answer_key,mode,attempts,payload,created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (aid, question or "", answer_key or "", mode or "A", int(attempts or 0),
                 json.dumps(payload or {}, ensure_ascii=False), created_at or ""))
            conn.commit()
        return aid
    finally:
        conn.close()


def get_assignment_session(aid: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM assignment_session WHERE id=?", (aid,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def save_assignment_session(aid: str, **patch) -> bool:
    cols = {k: v for k, v in patch.items()
            if k in ("mode", "attempts", "payload", "question", "answer_key")}
    if not cols:
        return False
    if "payload" in cols and not isinstance(cols["payload"], str):
        cols["payload"] = json.dumps(cols["payload"], ensure_ascii=False)
    conn = _connect()
    try:
        with WRITE_LOCK:
            sets = ", ".join(f"{k}=?" for k in cols)
            cur = conn.execute(f"UPDATE assignment_session SET {sets} WHERE id=?",
                               list(cols.values()) + [aid])
            conn.commit()
            return cur.rowcount > 0
    finally:
        conn.close()

def record_assignment_review(aid: str, *, kp_id: str = "", qid: str = "", note: str = "",
                             wrong_answer: str = "", error_type: str = "复盘未掌握",
                             first_cause: str = "", payload=None) -> dict:
    """原子占位 + 写错题本：同一 aid 并发/重放都只写一条。

    第 16 轮实测：串行版的「查一下有没有 → 再写」在 8 个并发请求下被击穿
    （写了 8 条错题本）。所以把「查 + 占位 + 写错题本」放进同一个 WRITE_LOCK
    和同一个连接里，靠 `reviewed` 列做原子占位。

    返回 {"duplicate": bool, "mastery_id": str}
    """
    rid = uuid.uuid4().hex[:12]
    conn = _connect()
    try:
        with WRITE_LOCK:
            row = None
            if aid:
                row = conn.execute(
                    "SELECT reviewed, mastery_id, payload FROM assignment_session WHERE id=?",
                    (aid,)).fetchone()
            # 老数据兼容：列还是 0 但 payload 里已经记过 mastery_id → 视作已复盘
            if row is not None and not int(row["reviewed"] or 0):
                try:
                    old = json.loads(row["payload"] or "{}")
                except Exception:  # noqa: BLE001
                    old = {}
                if old.get("mastery_id"):
                    conn.execute(
                        "UPDATE assignment_session SET reviewed=1, mastery_id=? WHERE id=?",
                        (old["mastery_id"], aid))
                    conn.commit()
                    return {"duplicate": True, "mastery_id": old["mastery_id"]}
            if row is not None and int(row["reviewed"] or 0):
                return {"duplicate": True, "mastery_id": row["mastery_id"] or ""}
            conn.execute(
                """INSERT INTO mastery_record
                   (id,kp_id,qid,correct,score,stuck_sec,note,wrong_answer,error_type,difficulty,
                    first_cause,review_count,mastery_status,reason,revoked,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now','localtime'))""",
                (rid, kp_id or None, qid or None, 0, 0.0, 0, note or "", wrong_answer or "",
                 error_type or "", "", first_cause or "", 0, "未掌握",
                 "D 模式强制复盘闭环", 0))
            if row is not None:
                conn.execute(
                    "UPDATE assignment_session SET reviewed=1, mastery_id=?, payload=? WHERE id=?",
                    (rid, json.dumps(payload or {}, ensure_ascii=False), aid))
            conn.commit()
            return {"duplicate": False, "mastery_id": rid}
    finally:
        conn.close()

# --------------------------------------------------------------------------- #
# 第 22 轮（资源/异常安全）：给「没有 try/finally close」的连接使用者统一兜底
# --------------------------------------------------------------------------- #
def _autoclose_conn(fn):
    """包装层：本次调用（含异常）结束前，关掉期间打开的所有 sqlite 连接。

    连接由 _connect() 记到线程局部栈；嵌套调用（外层也走包装层）时用栈恢复。
    显式 conn.close() 仍保留（重复 close 是 no-op）。
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        outer = getattr(_CONN_STACK, "stack", None)
        _CONN_STACK.stack = []
        try:
            return fn(*args, **kwargs)
        finally:
            opened = _CONN_STACK.stack
            _CONN_STACK.stack = outer
            for c in opened:
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
    return wrapper


# 这些函数原来在异常时会留下连接（AST 扫出 27 个）。只包这些，不动其它。
_AUTOCLOSE_FUNCS = (
    "init_db", "ingest_document", "search", "stats",
    "list_knowledge_points", "get_knowledge_point", "add_knowledge_point",
    "add_relation", "list_relations",
    "list_questions", "get_question", "add_question",
    "list_mastery_records", "get_mastery_record", "mastery_stats", "add_mastery",
    "_update", "_delete",
    "stored_chunks", "photo_candidates",
    "add_review_log", "list_review_logs",
    "add_intent", "get_intent", "list_intents", "revoke_intent", "consume_task_intents",
)
for _name in _AUTOCLOSE_FUNCS:
    _fn = globals().get(_name)
    if callable(_fn):
        globals()[_name] = _autoclose_conn(_fn)
del _name, _fn

# 第 29 轮：add_mastery_record = add_mastery 是在包装循环之前定义的别名，
# 它指向的是**未包装**的原函数（异常时连接不会被关）。包装完成后重新绑定。
add_mastery_record = add_mastery
