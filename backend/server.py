"""最小后端骨架：标准库 http.server，无第三方依赖（S4–S5 合规全开发版）。

接口（形状与 demo/js/adapters.js 的 5 个 Mock 对齐）：

  GET  /health                       → {ok, embedder, stats}
  GET  /stats                        → 各类计数
  GET  /search?q=..&corpus=..&k=5    → [{title, meta, hit, tag, score, match, confidence, ...}]
  POST /search  {query, corpus, k, min_score} → 同上
  POST /ingest  {doc_id, text, ...}  → {doc_id, chunks}
  GET|POST /structure                → {title, sections[{h,points,src}], segmentCount, engine, degraded}
  POST /ocr                          → {text, confidence, source, engine, latencyMs, degraded}  (OCR 云端兜底 stub)
  POST /photo_associate              → {candidates, needs_confirm:true, source, degraded}
  GET  /plan_template                → {goal, weeks[...], source, degraded}
  GET|POST /knowledge_points|/questions|/mastery_records → 三核心对象 CRUD
  POST /mastery_records/auto_capture → {id, reason, revoked:false, ...}  (可解释可撤销可修正)

契约要点：
- `corpus` 可为 null / doc_id 字符串 / 数组；归一在 store.normalize_corpus；
  过滤为空时退化全库并标 `_corpus_fallback`。
- **空 query 不报错**（mock 的行为是返回全量），返回 200 + 前 k 块。
- `min_score` 非法 → 默认 0.15，夹 [0,1]（B03），绝不 500。
- 任何异常都返回结构化 JSON：`{error, message, degraded:true, reason}`，不抛栈给前端。
- 错误响应也带 degraded/reason（C05），供前端降级渲染。
- B05：HOST/PORT 从环境变量读取（默认 0.0.0.0:8000），供 Android 真机局域网访问。
- T02：auth 留队长决策，本服务不引入任何凭据；写操作由 store.WRITE_LOCK 串行化。
- 出题权重采用 S5 冻结基线与三层结构（ADR-003），原数值勿改；FSRS 只管到期调度。
- 无 ASR/视频/跨课程展开；无外部数据。
"""

from __future__ import annotations

import json
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import graph
import llm
import rag
import scoring
import scheduler
import store

HERE = os.path.dirname(os.path.abspath(__file__))
SEED_DIR = os.path.join(HERE, "seed")

# B01：SEED_META 必须带 kp_id；seed 前先建知识点，避免 chunk.kp_id 外键失败。
SEED_META = {
    "cs_红黑树.md": dict(course="数据结构", chapter="平衡树", kp_name="红黑树旋转", kp_id="kp_rbt_rotate",
                         difficulty="难", importance=0.9, source="课件", version="v1"),
    "zh_文心雕龙.md": dict(course="中国古代文学", chapter="文心雕龙", kp_name="神思与虚静", kp_id="kp_shensi_xujing",
                          difficulty="中", importance=0.7, source="教材", version="v1"),
}

# R1 单课种子（S6 第一步，决议 3/5）：数据结构课程内 prerequisite/related 边。
# 跨课程 shared 边仅预留契约、不在此种子（第二步只预留，不排开发）。
SEED_KP_GRAPH = {
    "course": "数据结构",
    "points": [
        ("kp_ds_linear", "线性结构", "线性表", "易", 0.6),
        ("kp_ds_stack_queue", "线性结构", "栈与队列", "易", 0.6),
        ("kp_ds_tree", "树形结构", "树与二叉树", "中", 0.8),
        ("kp_ds_avl", "平衡树", "AVL 平衡树", "难", 0.9),
        ("kp_ds_graph", "图结构", "图与遍历", "难", 0.85),
    ],
    "prerequisite": [                       # src 是 dst 的前置
        ("kp_ds_linear", "kp_ds_stack_queue"),
        ("kp_ds_linear", "kp_ds_tree"),
        ("kp_ds_tree", "kp_ds_avl"),
        ("kp_ds_tree", "kp_rbt_rotate"),    # 红黑树旋转（SEED_META 已建）
        ("kp_ds_linear", "kp_ds_graph"),
    ],
    "related": [
        ("kp_ds_avl", "kp_rbt_rotate"),
        ("kp_ds_graph", "kp_ds_tree"),
    ],
}


def _seed_single_course_graph() -> int:
    """建单课知识点 + prerequisite/related 边（幂等，add_relation 重复忽略）。"""
    g = SEED_KP_GRAPH
    for kp_id, chapter, name, diff, imp in g["points"]:
        store.add_knowledge_point(kp_id, g["course"], chapter, name,
                                  difficulty=diff, importance=imp, source="seed", version="v1")
    n = 0
    for src, dst in g["prerequisite"]:
        n += store.add_relation(src, dst, "prerequisite", source="seed")
    for src, dst in g["related"]:
        n += store.add_relation(src, dst, "related", source="seed")
    return n


def _parse_k(raw, default: int = 5, lo: int = 1, hi: int = 50) -> int:
    """k 只接受 1..50 的整数；非法值夹到合法区间，不抛异常。"""
    try:
        k = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, k))


def _parse_min_score(raw, default: float = 0.15) -> float:
    """B03：min_score 非法 → 默认 0.15；合法值夹到 [0,1]。"""
    if raw is None or raw == "":
        return default
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if v != v or v in (float("inf"), float("-inf")):  # NaN / inf
        return default
    return max(0.0, min(1.0, v))


def _parse_id_list(raw) -> list[str]:
    """GET 查询里的知识点 ID 集合：?must_include=a,b 或重复参数；去空去重保序。"""
    if not raw:
        return []
    vals = raw if isinstance(raw, list) else [raw]
    out: list[str] = []
    for v in vals:
        for part in str(v).split(","):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def ensure_seeded() -> list[str]:
    store.init_db()
    if store.stats()["chunks"] > 0:
        return []
    ingested = []
    if not os.path.isdir(SEED_DIR):
        return ingested
    for fn in sorted(os.listdir(SEED_DIR)):
        if not fn.endswith(".md"):
            continue
        m = SEED_META.get(fn, dict(course="未分类", chapter="", kp_name="", source=fn, version="v1"))
        kp_id = m.get("kp_id")
        if kp_id:
            store.add_knowledge_point(kp_id, m["course"], m["chapter"], m["kp_name"],
                                      difficulty=m.get("difficulty", ""), importance=m.get("importance", 0.5),
                                      source=m.get("source", ""), version=m.get("version", "v1"))
        r = store.ingest_file(os.path.join(SEED_DIR, fn), **m)
        ingested.append(r["doc_id"])
    _seed_single_course_graph()
    return ingested


# ---- /structure：有百炼 Key 调 qwen 真 AI 整理，否则/失败本地拼装 ----------

def _extract_json(raw):
    """从模型输出提取 JSON 对象（容忍 ```json 围栏与前后噪声）；失败返回 None。"""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:  # noqa: BLE001
        pass
    lo, hi = text.find("{"), text.rfind("}")
    if 0 <= lo < hi:
        try:
            obj = json.loads(text[lo:hi + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:  # noqa: BLE001
            return None
    return None


def _try_llm_sections(segs, tpl, chunks, title):
    """有 Key 且有内容时调 qwen 整理结构；返回 {title, sections, engine} 或 None（降级本地）。

    铁律②：模型只产出标题/小节/要点文本，src 一律从本地 chunk 拼，不用模型溯源。
    任何失败（无 Key/网络/解析）都返回 None，由 build_structure 落到本地拼装。
    """
    try:
        llm = rag.get_llm()
        if llm is None or not llm.ready:
            return None
        material = []
        for seg in segs:
            t = seg.get("text", "") if isinstance(seg, dict) else str(seg)
            if t:
                material.append(t)
        for c in chunks[:40]:
            material.append(f"[{c['doc_id']} P.{c['page']} {c.get('kp_name', '')}] {c['text']}")
        if not material:
            return None
        prompt = (
            "请依据下面提供的学习资料，整理一份结构化学习笔记。"
            "只使用提供的资料，不要编造内容或来源。"
            '仅输出 JSON，形如 {"title":"...","sections":[{"h":"小节标题","points":[{"text":"要点"}]}]}，'
            "不要输出 src/来源字段，不要输出 JSON 以外的文字。\n\n资料：\n"
            + "\n".join(material[:60])
        )
        raw = llm.generate(
            prompt,
            system="你是严谨的学习助手，只依据提供的资料整理结构化笔记，输出纯 JSON，不编造来源。",
        )
        parsed = _extract_json(raw)
        if not parsed or not isinstance(parsed.get("sections"), list):
            return None
        sections = []
        for idx, sec in enumerate(parsed["sections"]):
            if not isinstance(sec, dict):
                continue
            h = sec.get("h") or f"第{idx+1}节"
            points = []
            for p in (sec.get("points") or []):
                text = p.get("text", "") if isinstance(p, dict) else str(p)
                pick = chunks[(idx + len(points)) % len(chunks)] if chunks else None
                src = f"{pick['doc_id']} P.{pick['page']}" if pick else "本地资料库（无块）"
                points.append({"text": text, "src": src})
            sections.append({"h": h, "points": points, "src": points[0]["src"] if points else ""})
        if not sections:
            return None
        used = getattr(llm, "last_model", None) or getattr(llm, "model", None)
        engine = f"bailian-{used}" if used else getattr(llm, "name", "bailian-llm")
        return {"title": parsed.get("title") or title, "sections": sections, "engine": engine}
    except Exception:  # noqa: BLE001
        return None


def _extract_audio(data: dict, ref: str):
    """从请求里取音频字节。取不到返回 (None, "wav")，让调用方走「语音后置」降级。

    支持：data["audio"] 为 base64 或 data:URL；或 ref 本身是 data:audio/... 的 URL。
    **不下载 http(s) URL**（避免服务端 SSRF）。
    """
    import base64 as _b64

    raw = data.get("audio") or data.get("audio_data") or ""
    if raw:
        fmt = (data.get("format") or data.get("mime") or "wav")
        fmt = str(fmt).split("/")[-1].replace("x-wav", "wav").replace("mpeg", "mp3")
        body = raw.split(",", 1)[1] if raw.startswith("data:") else raw
        if raw.startswith("data:") and ";" in raw:
            head = raw[5:raw.index(";")]
            fmt = head.split("/")[-1].replace("x-wav", "wav").replace("mpeg", "mp3")
        try:
            return _b64.b64decode(body, validate=False), fmt or "wav"
        except Exception:  # noqa: BLE001
            return None, "wav"
    if isinstance(ref, str) and ref.startswith("data:audio/"):
        try:
            head, body = ref.split(",", 1)
            fmt = head[5:head.index(";")].split("/")[-1].replace("x-wav", "wav").replace("mpeg", "mp3")
            return _b64.b64decode(body, validate=False), fmt or "wav"
        except Exception:  # noqa: BLE001
            return None, "wav"
    return None, "wav"


def _extract_image(data: dict, ref: str):
    """从请求里取出图片字节。取不到就返回 (None, mime)，让调用方走兜底 stub。

    支持三种来源（按优先级）：
      1. data["image"]    —— base64 或 data:URL（显式传图）
      2. ref 是 data:URL  —— 前端直接塞 URL
      3. ref 是 http(s)   —— 暂不下载（避免服务端 SSRF），返回 None
    """
    import base64 as _b64

    raw = data.get("image") or ""
    if raw:
        mime = data.get("mime") or "image/png"
        body = raw.split(",", 1)[1] if raw.startswith("data:") else raw
        if raw.startswith("data:") and ";" in raw:
            mime = raw[5:raw.index(";")]
        try:
            return _b64.b64decode(body, validate=False), mime
        except Exception:  # noqa: BLE001
            return None, mime
    if isinstance(ref, str) and ref.startswith("data:image/"):
        try:
            head, body = ref.split(",", 1)
            mime = head[5:head.index(";")]
            return _b64.b64decode(body, validate=False), mime
        except Exception:  # noqa: BLE001
            return None, "image/png"
    return None, "image/png"


def build_structure(segments, note_template) -> dict:
    """/structure：有百炼 Key 时调 qwen 真 AI 整理，否则/失败用本地块拼装。

    src 由 chunk 的 doc_id + page 拼成（A-W2-4 铁律②：不让模型生成溯源）。
    stored_chunks 抛错 → degraded=True / reason=PARSE（契约不变）。
    """
    tpl = note_template if isinstance(note_template, dict) else {}
    title = tpl.get("title") or "学习笔记"
    tpl_sections = tpl.get("sections") if isinstance(tpl.get("sections"), list) else []
    sections = []
    segs = segments if isinstance(segments, list) else []
    try:
        chunks = store.stored_chunks(limit=200)
        # 真 LLM 增强（有 Key 且有内容）；任何失败回落本地拼装
        llm = _try_llm_sections(segs, tpl, chunks, title)
        if llm is not None:
            return {
                "title": llm["title"], "sections": llm["sections"],
                "segmentCount": len(segs), "engine": llm["engine"], "degraded": False,
            }
        for idx, sec in enumerate(tpl_sections):
            h = sec.get("h", f"第{idx+1}节") if isinstance(sec, dict) else f"第{idx+1}节"
            points = []
            for p in (sec.get("points", []) if isinstance(sec, dict) else []):
                point = dict(p) if isinstance(p, dict) else {"text": str(p)}
                # 溯源：优先取前端段里已有的 src，否则从本地块拼
                src = point.get("src")
                if not src:
                    pick = chunks[(idx + len(points)) % len(chunks)] if chunks else None
                    src = f"{pick['doc_id']} P.{pick['page']}" if pick else "本地资料库（无块）"
                point["src"] = src
                points.append(point)
            sections.append({"h": h, "points": points, "src": sections[-1]["src"] if sections else ""})
        # 若前端给了真实片段但模板为空，用片段标题各建一节
        if not sections and segs:
            for idx, seg in enumerate(segs):
                text = seg.get("text", "") if isinstance(seg, dict) else str(seg)
                src = seg.get("src") if isinstance(seg, dict) else None
                if not src:
                    pick = chunks[idx % len(chunks)] if chunks else None
                    src = f"{pick['doc_id']} P.{pick['page']}" if pick else "本地资料库（无块）"
                sections.append({"h": f"片段 {idx+1}", "points": [{"text": text, "src": src}], "src": src})
        return {
            "title": title, "sections": sections,
            "segmentCount": len(segs), "engine": "backend-structure", "degraded": False,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "title": title,
            "sections": json.loads(json.dumps(tpl_sections, ensure_ascii=False)),
            "segmentCount": len(segs), "engine": "backend-structure-degraded",
            "degraded": True, "reason": "PARSE", "message": str(exc),
        }


# ---- /plan_template：确定性静态学习计划（仅本地数据，无 AI/网络） ----------

def build_plan_template() -> dict:
    """goal → 周任务 → 每日 25 分钟动作。纯本地静态结构，可重复、可离线。

    同时提供两个视图键：days（前端约定形状：dueReview / minAction / stuckRule）
    与 tasks（goal → weekly tasks → daily actions 的直读形状），两者同源、都是本地静态数据。
    """
    weeks = []
    for w in range(1, 5):
        days, tasks = [], []
        for d in range(1, 6):
            due = [{"kp_id": f"kp_week{w}_day{d}", "reason": "本地静态模板：按上次复习日安排"}]
            days.append({
                "day": d,
                "dueReview": due,
                "minAction": {
                    "minutes": 25,
                    "microLesson5": "5 分钟：回看今日错题与对应知识点",
                    "verify3": ["3 分钟：口述错因", "15 分钟：检索核回原文页码（doc_id/page/ord）",
                                "2 分钟：标记是否可撤销/需修正"],
                },
                "stuckRule": "卡住超过 25 分钟则停止并记录 stuck_sec，进入人工核对（不自动出卷）",
            })
            tasks.append({
                "title": f"第{w}周·第{d}天",
                "daily": [
                    {"day": d, "action": "回看今日错题并口述错因", "minutes": 25},
                    {"day": d, "action": "用检索核回原文页码（doc_id/page/ord）", "minutes": 25},
                ],
            })
        weeks.append({"week": w, "title": f"第{w}周：知识点关联复习", "days": days, "tasks": tasks})
    return {
        "goal": "按知识点关联完成错题回流与溯源核对（静态模板，非 AI 生成）",
        "weeks": weeks,
        "source": "local-static-template",
        "degraded": False,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "StudyFlowBackend/0.4"

    def _send(self, code: int, payload) -> None:
        # B06：204/304 不允许 body（Content-Length:2 是踩过的坑）
        if code in (204, 304) or payload is None:
            self.send_response(code)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,PATCH,DELETE,OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,PATCH,DELETE,OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code: int, err: str, msg: str, reason: str = "REQUEST") -> None:
        """C05：错误响应统一带 degraded/reason。"""
        self._send(code, {"error": err, "message": msg, "degraded": True, "reason": reason})

    def _safe(self, fn) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc(file=sys.stderr)
            self._error(500, type(exc).__name__, str(exc), "BACKEND")

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[backend] %s\n" % (fmt % args))

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, None)

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._error(400, "invalid_json", "body is not valid JSON", "PARSE")
            return None
        if not isinstance(data, dict):
            self._error(400, "body_must_be_object", "JSON body must be an object", "PARSE")
            return None
        return data

    def _do_search(self, query, corpus, k, min_score=None) -> None:
        self._send(200, store.search(query, corpus, k, min_score=_parse_min_score(min_score)))

    # ---- GET ---------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        q = parse_qs(u.query)

        def run() -> None:
            p = u.path.rstrip("/") or "/"
            if p == "/health":
                self._send(200, {"ok": True, "embedder": rag.get_embedder().name, "stats": store.stats()})
                return
            if p == "/stats":
                self._send(200, store.stats())
                return
            if p == "/search":
                query = (q.get("q") or q.get("query") or [""])[0]
                corpus = (q.get("corpus") or [None])[0]
                k = _parse_k((q.get("k") or ["5"])[0])
                self._do_search(query, corpus, k, (q.get("min_score") or [None])[0])
                return
            if p == "/structure":
                self._send(200, build_structure([], {}))
                return
            if p == "/plan_template":
                self._send(200, build_plan_template())
                return
            if p == "/knowledge_point_relations":
                course = (q.get("course") or q.get("course_id") or [None])[0]
                rels = store.list_relations(course)
                self._send(200, {"relations": rels, "count": len(rels)})
                return
            if p in ("/knowledge_graph", "/knowledge_graph/export"):
                course = (q.get("course") or q.get("course_id") or [""])[0].strip()
                if not course:
                    self._error(400, "missing_course", "course is required", "REQUEST")
                    return
                view = graph.build_graph(course)
                if p.endswith("/export"):
                    self._send(200, {"filename": f"studyflow-{course}-graph.json",
                                     "format": "json", "content": graph.export_graph(course),
                                     "read_only": True, "degraded": False})
                else:
                    self._send(200, {**view, "degraded": False})
                return
            if p == "/review/ranking":
                course = (q.get("course") or q.get("course_id") or [None])[0]
                must = _parse_id_list(q.get("must_include"))
                excl = _parse_id_list(q.get("exclude"))
                use_saved = (q.get("use_saved") or ["0"])[0] in ("1", "true")
                saved = store.active_intents(
                    course, task_id=(q.get("task_id") or [None])[0],
                    cycle_id=(q.get("cycle_id") or [None])[0]) if use_saved else None
                self._send(200, scoring.rank_knowledge_points(course, must, excl, saved_intents=saved))
                return
            if p == "/review/logs":
                course = (q.get("course") or q.get("course_id") or [None])[0]
                try:
                    limit = int((q.get("limit") or ["50"])[0])
                except (TypeError, ValueError):
                    limit = 50
                logs = store.list_review_logs(course, limit=limit)
                self._send(200, {"logs": logs, "count": len(logs)})
                return
            if p == "/review/intents":
                course = (q.get("course") or q.get("course_id") or [None])[0]
                scope = (q.get("scope") or [None])[0]
                inc = (q.get("include_revoked") or ["0"])[0] in ("1", "true")
                context_id = (q.get("context_id") or [None])[0]
                rows = store.list_intents(course, scope, include_revoked=inc, context_id=context_id)
                self._send(200, {"intents": rows, "count": len(rows)})
                return
            if p == "/scheduler/status":
                self._send(200, {
                    "active_engine": scheduler.get_active_engine(),
                    "config": scheduler.get_config(),
                    "version": scheduler.FSRS_VERSION,
                    "formula_source": scheduler.FSRS_FORMULA_SOURCE,
                    "parameter_source": scheduler.FSRS_PARAMETER_SOURCE,
                    "engines": list(scheduler.ENGINES),
                    "degraded": False,
                })
                return
            if p == "/scheduler/due":
                engine = (q.get("engine") or [None])[0]
                try:
                    limit = int((q.get("limit") or ["100"])[0])
                except (TypeError, ValueError):
                    limit = 100
                try:
                    cards = scheduler.list_due_cards(engine=engine, limit=limit)
                except ValueError as exc:
                    self._error(400, "bad_scheduler_query", str(exc), "REQUEST")
                    return
                self._send(200, {"cards": cards, "count": len(cards),
                                 "active_engine": scheduler.get_active_engine(),
                                 "degraded": False})
                return
            if p == "/scheduler/card":
                card_id = (q.get("card_id") or [""])[0].strip()
                if not card_id:
                    self._error(400, "missing_card_id", "card_id is required", "REQUEST")
                    return
                engine = (q.get("engine") or [None])[0]
                try:
                    state = scheduler.get_card_state(card_id, engine=engine)
                except ValueError as exc:
                    self._error(400, "bad_scheduler_query", str(exc), "REQUEST")
                    return
                self._send(200, {**state, "degraded": False})
                return
            if p in ("/scheduler/shadow", "/scheduler/history", "/scheduler/config_history"):
                card_id = (q.get("card_id") or [None])[0]
                try:
                    limit = int((q.get("limit") or ["100"])[0])
                except (TypeError, ValueError):
                    limit = 100
                if p == "/scheduler/shadow":
                    rows, key = scheduler.list_shadow_logs(card_id, limit=limit), "logs"
                elif p == "/scheduler/history":
                    rows, key = scheduler.list_review_history(card_id, limit=limit), "events"
                else:
                    rows, key = scheduler.list_config_history(limit=limit), "history"
                self._send(200, {key: rows, "count": len(rows), "degraded": False})
                return
            if p in ("/knowledge_points", "/questions", "/mastery_records"):
                if p == "/knowledge_points":
                    course = (q.get("course") or q.get("course_id") or [None])[0]
                    items = store.list_knowledge_points(course)
                else:
                    items = {
                        "/questions": store.list_questions,
                        "/mastery_records": store.list_mastery_records,
                    }[p]()
                self._send(200, items)
                return
            if p == "/review/due":
                engine = (q.get("engine") or [None])[0]
                now = (q.get("now") or [None])[0]
                try:
                    limit = int((q.get("limit") or ["100"])[0])
                except (TypeError, ValueError):
                    limit = 100
                try:
                    cards = scheduler.list_due_cards(now=now, engine=engine, limit=limit)
                except ValueError as e:
                    self._error(400, "bad_request", str(e), "REQUEST")
                    return
                self._send(200, {"cards": cards, "count": len(cards),
                                 "active_engine": scheduler.get_active_engine()})
                return
            if p == "/review/card":
                card_id = (q.get("card_id") or [""])[0]
                engine = (q.get("engine") or [None])[0]
                if not card_id:
                    self._error(400, "missing_card", "card_id is required", "REQUEST")
                    return
                try:
                    state = scheduler.get_card_state(card_id, engine=engine)
                except ValueError as e:
                    self._error(400, "bad_request", str(e), "REQUEST")
                    return
                self._send(200, state)
                return
            if p == "/review/shadow":
                card_id = (q.get("card_id") or [None])[0]
                try:
                    limit = int((q.get("limit") or ["100"])[0])
                except (TypeError, ValueError):
                    limit = 100
                logs = scheduler.list_shadow_logs(card_id, limit=limit)
                self._send(200, {"logs": logs, "count": len(logs)})
                return
            if p == "/review/config":
                self._send(200, scheduler.get_config())
                return
            if p == "/review/history":
                card_id = (q.get("card_id") or [None])[0]
                try:
                    limit = int((q.get("limit") or ["100"])[0])
                except (TypeError, ValueError):
                    limit = 100
                events = scheduler.list_review_history(card_id, limit=limit)
                self._send(200, {"events": events, "count": len(events)})
                return
            if p == "/review/config/history":
                try:
                    limit = int((q.get("limit") or ["100"])[0])
                except (TypeError, ValueError):
                    limit = 100
                hist = scheduler.list_config_history(limit=limit)
                self._send(200, {"history": hist, "count": len(hist)})
                return
            self._error(404, "not_found", f"no route {u.path}", "ROUTE")

        self._safe(run)

    # ---- POST --------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        u = urlparse(self.path)

        def run() -> None:
            data = self._json_body()
            if data is None:
                return
            p = u.path.rstrip("/") or "/"
            if p == "/search":
                self._do_search(
                    data.get("query") or data.get("q") or "",
                    data.get("corpus"), _parse_k(data.get("k", 5)), data.get("min_score"),
                )
                return
            if p == "/ingest":
                if not data.get("text"):
                    self._error(400, "missing_text", "text is required", "REQUEST")
                    return
                doc_id = data.get("doc_id") or "doc"
                kp_id = data.get("kp_id", "")
                if kp_id:
                    store.add_knowledge_point(
                        kp_id, data.get("course", ""), data.get("chapter", ""),
                        data.get("kp_name") or kp_id, difficulty=data.get("difficulty", ""),
                        source=data.get("source", ""), version=data.get("version", "v1"),
                    )
                meta = {k: data.get(k, "") for k in
                        ("course", "chapter", "kp_name", "kp_id", "difficulty", "source", "version")}
                self._send(200, store.ingest_document(doc_id, data["text"], **meta))
                return
            if p == "/structure":
                tpl = data.get("noteTemplate") or data.get("note") or {}
                self._send(200, build_structure(data.get("segments", []), tpl))
                return
            if p == "/asr":
                # 语音 → 文字（非流式，omni 模型）。**没有音频就走「语音后置」降级**，
                # 与前端 adapters.real.js 现在的 asr-postponed 语义一致，不伪造识别结果。
                text = data.get("text") or data.get("fallback_text") or ""
                conf = data.get("confidence", data.get("fallback_confidence", 0.5))
                try:
                    conf = max(0.0, min(1.0, float(conf)))
                except (TypeError, ValueError):
                    conf = 0.5
                src = data.get("audioRef") or data.get("ref") or ""
                au, fmt = _extract_audio(data, src)
                if au:
                    got = llm.default_client().asr_audio(au, fmt)
                    if got and got.get("text"):
                        self._send(200, {
                            "text": got["text"],
                            "confidence": max(0.0, min(1.0, float(got.get("confidence", 0.5)))),
                            "source": src, "engine": got.get("engine", "qwen"),
                            "latencyMs": int(got.get("latencyMs") or 0),
                        })
                        return
                self._send(200, {
                    "text": text, "confidence": conf, "source": src,
                    "engine": "asr-postponed", "latencyMs": 0,
                    "degraded": True, "reason": "ASR_POSTPONED",
                })
                return
            if p == "/formula":
                # 公式 → LaTeX。**prompt 与 /ocr 完全不同**（只提公式不转正文），
                # 实测条目级 ≈93%，而通用 /ocr 走字符级只有 0%。
                # 没有图 → degraded（不伪造）。
                src = data.get("imageRef") or data.get("ref") or ""
                img, mime = _extract_image(data, src)
                if not img:
                    self._send(200, {"latex": "", "items": [], "count": 0,
                                     "source": src, "engine": "formula-no-image",
                                     "latencyMs": 0, "degraded": True,
                                     "reason": "NO_IMAGE"})
                    return
                got = llm.default_client().formula_latex(img, mime)
                if not got:
                    self._send(200, {"latex": "", "items": [], "count": 0,
                                     "source": src, "engine": "formula-degraded",
                                     "latencyMs": 0, "degraded": True,
                                     "reason": "CLOUD_UNAVAILABLE"})
                    return
                self._send(200, {
                    "latex": got["latex"], "items": got["items"], "count": got["count"],
                    "source": src, "engine": got["engine"],
                    "latencyMs": got["latencyMs"], "degraded": False,
                })
                return
            if p == "/ocr":
                # C02：云端 OCR。**有图就真识别，没图走兜底**（兜底不伪造结果）。
                # 入参兼容 adapters.real.js 的 {ref, text, confidence}（不发图）→ 行为不变；
                # 要真识别时额外传 image（base64 或 data:URL），或把 ref 直接给成 data:URL。
                text = data.get("text") or data.get("fallback_text") or ""
                conf = data.get("confidence", data.get("fallback_confidence", 0.5))
                try:
                    conf = max(0.0, min(1.0, float(conf)))
                except (TypeError, ValueError):
                    conf = 0.5
                src = data.get("imageRef") or data.get("ref") or ""
                img, mime = _extract_image(data, src)
                mode = (data.get("mode") or "cloud").lower()
                # mode=local：端侧优先（调用方需自己知道这张图是印刷体）。
                # 不做 auto 自动路由 —— 实测端侧结果的可信度无法从文本判别，见 ocr_local 文档头。
                if img and mode == "local":
                    import ocr_local
                    got_local = ocr_local.ocr_local(img, ".png" if "png" in mime else ".jpg")
                    if got_local and got_local.get("text"):
                        self._send(200, {
                            "text": got_local["text"],
                            "confidence": max(0.0, min(1.0, float(got_local["confidence"]))),
                            "source": src, "engine": got_local["engine"],
                            "latencyMs": int(got_local["latencyMs"] or 0),
                        })
                        return
                    # 端侧不可用/失败 → 落到云端
                if img:
                    got = llm.default_client().ocr_image(img, mime)
                    if got and got.get("text"):
                        self._send(200, {
                            "text": got["text"],
                            "confidence": max(0.0, min(1.0, float(got.get("confidence", 0.5)))),
                            "source": src, "engine": got.get("engine", "qwen"),
                            "latencyMs": int(got.get("latencyMs") or 0),
                        })
                        return
                    # 有图但识别失败/无 key → 落到下面兜底
                self._send(200, {
                    "text": text, "confidence": conf, "source": src,
                    "engine": "cloud-ocr-stub", "latencyMs": 0,
                    "degraded": not bool(text), "reason": "" if text else "NO_OCR_BACKEND",
                })
                return
            if p == "/photo_associate":
                text = data.get("text") or ""
                candidates = store.photo_candidates(text, limit=int(data.get("limit", 5)))
                self._send(200, {
                    "candidates": candidates, "needs_confirm": True,
                    "source": "local-knowledge-points-only", "degraded": False,
                })
                return
            if p == "/knowledge_points":
                kp_id = data.get("id")
                if not kp_id:
                    self._error(400, "missing_id", "id is required", "REQUEST")
                    return
                store.add_knowledge_point(
                    kp_id, data.get("course", ""), data.get("chapter", ""), data.get("name") or kp_id,
                    prereq=data.get("prereq", ""), related_courses=data.get("related_courses", ""),
                    difficulty=data.get("difficulty", ""), source=data.get("source", ""),
                    version=data.get("version", "v1"),
                )
                self._send(201, {"id": kp_id, "ok": True, "degraded": False})
                return
            if p == "/knowledge_point_relations":
                src = data.get("src_kp_id")
                dst = data.get("dst_kp_id")
                edge = data.get("edge_type")
                if not src or not dst or edge not in store._RELATION_EDGES:
                    self._error(400, "bad_relation",
                                "src_kp_id, dst_kp_id and edge_type(prerequisite/related/shared) are required",
                                "REQUEST")
                    return
                try:
                    weight = float(data.get("weight", 1.0))
                except (TypeError, ValueError):
                    weight = 1.0
                created = store.add_relation(
                    src, dst, edge, weight=weight,
                    source=data.get("source", "manual"), course_id=data.get("course_id"),
                )
                self._send(201 if created else 200,
                           {"src_kp_id": src, "dst_kp_id": dst, "edge_type": edge,
                            "created": created, "ok": True, "degraded": False})
                return
            if p == "/review/quiz":
                course = data.get("course") or data.get("course_id")
                must = data.get("must_include") or []
                excl = data.get("exclude") or []
                scope = data.get("scope", "task")
                context_id = str(data.get("context_id") or "").strip()
                task_id = str(data.get("task_id") or (context_id if scope == "task" else "")).strip()
                cycle_id = str(data.get("cycle_id") or (context_id if scope == "cycle" else "")).strip()
                use_saved = bool(data.get("use_saved_intents"))
                if scope not in ("task", "cycle") or not isinstance(must, list) or not isinstance(excl, list):
                    self._error(400, "bad_quiz", "scope must be task/cycle and ID selections must be arrays", "REQUEST")
                    return
                if use_saved and not (task_id or cycle_id):
                    self._error(400, "missing_context", "task_id or cycle_id is required when applying saved intents", "REQUEST")
                    return
                saved = store.active_intents(course, task_id=task_id, cycle_id=cycle_id) if use_saved else None
                ranked = scoring.rank_knowledge_points(course, must, excl, scope=scope, saved_intents=saved)
                result = scoring.select_quiz_items(ranked)
                effective_must = sorted(it["kp_id"] for it in result["items"] if it["must_include"])
                effective_excl = sorted(it["kp_id"] for it in result["excluded"])
                context_id = task_id if result["scope"] == "task" else cycle_id
                # B4：记录实际生效意愿和最终 items（未确认前置仅在 deferred/prompts）。
                log_id = store.add_review_log(
                    course or "", result["scope"], effective_must, effective_excl,
                    result["prompt_details"], result["items"], excluded=result["excluded"],
                    context_id=context_id,
                )
                consumed = store.consume_task_intents(course or "", task_id) if use_saved and task_id else 0
                self._send(200, {**result, "log_id": log_id, "task_id": task_id,
                                 "cycle_id": cycle_id, "consumed_task_intents": consumed,
                                 "degraded": False})
                return
            if p == "/review/intents":
                kp_id = data.get("kp_id")
                kind = data.get("kind")
                if kind == "must":
                    kind = "must_include"
                scope = data.get("scope", "task")
                context_id = str(data.get("context_id") or data.get(f"{scope}_id") or "").strip()
                if (not kp_id or kind not in ("must_include", "exclude")
                        or scope not in ("task", "cycle") or not context_id):
                    self._error(400, "bad_intent",
                                "kp_id, kind, scope and context_id (or task_id/cycle_id) are required",
                                "REQUEST")
                    return
                kp = store.get_knowledge_point(kp_id)
                if not kp:
                    self._error(404, "knowledge_point_not_found", "unknown kp_id", "REQUEST")
                    return
                course = data.get("course") or kp["course"]
                if course != kp["course"]:
                    self._error(400, "course_mismatch", "kp_id does not belong to course", "REQUEST")
                    return
                iid = store.add_intent(kp_id, kind, scope=scope, context_id=context_id,
                                       course=course, reason=data.get("reason", ""))
                self._send(201, {"id": iid, "kp_id": kp_id, "kind": kind, "scope": scope,
                                 "context_id": context_id, "ok": True, "degraded": False})
                return
            if p == "/review/intents/revoke":
                iid = data.get("id")
                if not iid or not store.revoke_intent(iid):
                    self._error(404, "intent_not_found", "no active intent with that id", "REQUEST")
                    return
                self._send(200, {"id": iid, "revoked": True, "ok": True, "degraded": False})
                return
            if p == "/scheduler/register":
                card_id = data.get("card_id")
                if not card_id:
                    self._error(400, "missing_card_id", "card_id is required", "REQUEST")
                    return
                try:
                    state = scheduler.register_card(card_id, due_at=data.get("due_at"))
                except ValueError as exc:
                    self._error(400, "bad_scheduler_request", str(exc), "REQUEST")
                    return
                self._send(201, {**state, "ok": True, "degraded": False})
                return
            if p == "/scheduler/review":
                card_id = data.get("card_id")
                rating = data.get("rating")
                if not card_id or rating is None:
                    self._error(400, "bad_review", "card_id and rating are required", "REQUEST")
                    return
                try:
                    result = scheduler.record_review(
                        card_id, rating, reviewed_at=data.get("reviewed_at"),
                        event_id=data.get("event_id"))
                except ValueError as exc:
                    self._error(400, "bad_review", str(exc), "REQUEST")
                    return
                self._send(200, {**result, "ok": True, "degraded": False})
                return
            if p == "/scheduler/preview":
                rating = data.get("rating")
                if rating is None:
                    self._error(400, "bad_preview", "rating is required", "REQUEST")
                    return
                try:
                    result = scheduler.compare_schedules(
                        data.get("card"), rating, reviewed_at=data.get("reviewed_at"))
                except ValueError as exc:
                    self._error(400, "bad_preview", str(exc), "REQUEST")
                    return
                self._send(200, {**result, "read_only": True, "degraded": False})
                return
            if p == "/scheduler/engine":
                engine = data.get("engine")
                if engine not in scheduler.ENGINES:
                    self._error(400, "bad_engine", "engine must be legacy or fsrs", "REQUEST")
                    return
                try:
                    result = scheduler.set_active_engine(
                        engine, reason=str(data.get("reason") or ""))
                except ValueError as exc:
                    self._error(400, "bad_engine", str(exc), "REQUEST")
                    return
                self._send(200, {**result, "ok": True, "degraded": False})
                return
            if p == "/questions":
                qid = data.get("id")
                if not qid or not data.get("stem"):
                    self._error(400, "missing_fields", "id and stem are required", "REQUEST")
                    return
                store.add_question(qid, data.get("kp_id", ""), data["stem"],
                                   qtype=data.get("qtype", ""), difficulty=data.get("difficulty", ""),
                                   source=data.get("source", ""), version=data.get("version", "v1"))
                self._send(201, {"id": qid, "ok": True, "degraded": False})
                return
            if p == "/mastery_records":
                rid = store.add_mastery(
                    data.get("kp_id", ""), bool(data.get("correct", False)),
                    score=float(data.get("score", 0.0) or 0.0), stuck_sec=int(data.get("stuck_sec", 0) or 0),
                    note=data.get("note", ""), qid=data.get("qid", ""),
                    wrong_answer=data.get("wrong_answer", ""), error_type=data.get("error_type", ""),
                    difficulty=data.get("difficulty", ""), first_cause=data.get("first_cause", ""),
                    review_count=int(data.get("review_count", 0) or 0),
                    mastery_status=data.get("mastery_status", "未掌握"),
                    reason=data.get("reason", ""), revoked=int(data.get("revoked", 0) or 0),
                )
                self._send(201, {"id": rid, "ok": True, "degraded": False})
                return
            if p == "/mastery_records/auto_capture":
                if not data.get("reason") or not data.get("kp_id"):
                    self._error(400, "missing_fields", "reason and kp_id are required for an explainable capture", "REQUEST")
                    return
                rid = store.auto_capture_wrong(
                    data["kp_id"], reason=data["reason"], qid=data.get("qid", ""),
                    wrong_answer=data.get("wrong_answer", ""), error_type=data.get("error_type", ""),
                    first_cause=data.get("first_cause", ""), difficulty=data.get("difficulty", ""),
                    score=float(data.get("score", 0.0) or 0.0), note=data.get("note", ""),
                )
                rec = store.get_mastery_record(rid)
                self._send(201, {**rec, "revoked": bool(rec.get("revoked")), "degraded": False})
                return
            if p == "/review/register":
                card_id = data.get("card_id")
                if not card_id:
                    self._error(400, "missing_card", "card_id is required", "REQUEST")
                    return
                try:
                    state = scheduler.register_card(card_id, due_at=data.get("due_at"))
                except ValueError as e:
                    self._error(400, "bad_request", str(e), "REQUEST")
                    return
                self._send(201, {**state, "degraded": False})
                return
            if p == "/review/rate":
                card_id = data.get("card_id")
                rating = data.get("rating")
                if not card_id or rating is None:
                    self._error(400, "missing_fields", "card_id and rating are required", "REQUEST")
                    return
                try:
                    shadow = scheduler.record_review(
                        card_id, rating, reviewed_at=data.get("reviewed_at"),
                        event_id=data.get("event_id"))
                except ValueError as e:
                    self._error(400, "bad_review", str(e), "REQUEST")
                    return
                self._send(200, {**shadow, "degraded": False})
                return
            if p == "/review/mode":
                engine = data.get("engine")
                if not engine:
                    self._error(400, "missing_engine", "engine is required", "REQUEST")
                    return
                try:
                    res = scheduler.set_active_engine(engine, reason=data.get("reason", ""))
                except ValueError as e:
                    self._error(400, "bad_engine", str(e), "REQUEST")
                    return
                self._send(200, {**res, "degraded": False})
                return
            self._error(404, "not_found", f"no route {u.path}", "ROUTE")

        self._safe(run)

    # ---- PUT / PATCH / DELETE（三对象 CRUD） --------------------------------
    def _mutation(self, method: str) -> None:  # noqa: N802
        u = urlparse(self.path)
        p = u.path.rstrip("/") or ""
        parts = p.strip("/").split("/")
        if len(parts) != 2 or parts[0] not in ("knowledge_points", "questions", "mastery_records"):
            self._error(404, "not_found", f"no route {u.path}", "ROUTE")
            return
        resource, rid = parts
        data = self._json_body()
        if data is None:
            return
        updates = {k: v for k, v in data.items() if k != "id"}
        if method == "PATCH" and "revoked" in updates:
            updates["revoked"] = 1 if updates["revoked"] else 0
        table = {"knowledge_points": "knowledge_point", "questions": "question",
                 "mastery_records": "mastery_record"}[resource]
        if method == "DELETE":
            ok = store._delete(table, "id", rid)
        else:
            ok = store._update(table, "id", rid, updates, {
                "knowledge_points": store._KP_FIELDS,
                "questions": store._Q_FIELDS,
                "mastery_records": store._M_FIELDS,
            }[resource])
        if not ok:
            self._error(404, "not_found", f"{resource}/{rid} not found or no fields to update", "REQUEST")
            return
        self._send(200, {"id": rid, "ok": True, "degraded": False})

    def do_PUT(self) -> None:  # noqa: N802
        self._safe(lambda: self._mutation("PUT"))

    def do_PATCH(self) -> None:  # noqa: N802
        self._safe(lambda: self._mutation("PATCH"))

    def do_DELETE(self) -> None:  # noqa: N802
        self._safe(lambda: self._mutation("DELETE"))


def main() -> None:
    # B05：HOST/PORT 从环境变量读取，默认 0.0.0.0 让 Android 真机可连。
    host = os.environ.get("HOST") or "0.0.0.0"
    try:
        port = int(os.environ.get("PORT", "8000"))
    except ValueError:
        port = 8000
    seeded = ensure_seeded()
    s = store.stats()
    print("=" * 62)
    print("StudyFlow 最小后端已启动")
    print(f"  地址     http://{host}:{port}  (真机把 host 换成局域网 IP)")
    print(f"  数据库   {s['db']}")
    print(f"  资料块   {s['chunks']} 块 / {s['docs']} 份")
    print(f"  embedder {rag.get_embedder().name}")
    print("  鉴权     未实现（决策项：队长定；本服务不内置任何凭据）")
    if seeded:
        print(f"  本次导入 {seeded}")
    print("=" * 62)
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
