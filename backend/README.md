# backend —— 最小知识库 + S4–S5 合规开发接口

A 的后端交付：**后端骨架 + 最小 RAG 知识库 + S4–S5 新增接口**，整条链路可跑、可测、零第三方依赖。

## 一句话

导入资料 → 切块 → 算向量 → 存 sqlite → 按语义检索；新增结构化笔记、OCR 兜底、拍照联想、静态学习计划、三核心对象 CRUD 与错题可解释可撤销可修正。**鉴权/凭据由队长决策，本服务不内置任何账号密码。**

> **部署（含 Docker / systemd / 冒烟测试）见 `deploy/README.md`。**

## 怎么跑

```bash
python backend/server.py
# 默认 HOST=0.0.0.0 PORT=8000 → http://0.0.0.0:8000
# 可用环境变量覆盖：
#   HOST=127.0.0.1  仅本机（调试）
#   PORT=8123       改端口
#   STUDYFLOW_TOKENPLAN_KEY=sk-sp-xxx  百炼 Token Plan 专属 Key（qwen3.8-flash）
#   STUDYFLOW_BAILIAN_KEY=sk-xxx       百炼按量付费 Key（qwen-flash + text-embedding-v2）
```

> **密钥只走环境变量，绝对不要写进代码或仓库文件。** Token Plan 专属 Key（`sk-sp-` 开头）必须配专属 Base URL；填进旧变量 `STUDYFLOW_BAILIAN_KEY` 也能自动识别，但embedding 不会用它（专属端点无 embedding 模型，详见下方"接入层"）。

首次启动会把 `seed/` 下两份样例（CS 红黑树 / 中文文心雕龙）自动导入，并先建好对应知识点。

### Android 真机 / 局域网访问

后端默认绑定 `0.0.0.0`，局域网内其他设备可访问：

1. 在电脑上运行 `python backend/server.py`，记下控制台输出的端口（默认 8000）。
2. 查电脑局域网 IP：Windows `ipconfig` 看「无线局域网适配器 WLAN」的 IPv4 地址，如 `192.168.1.23`。
3. Android 与电脑连**同一 Wi-Fi**，浏览器或 App 内请求 `http://192.168.1.23:8000/health`。
4. 若连不上，检查 Windows 防火墙是否放行 Python/8000 端口；不要用 `localhost`（那指向手机自身）。
5. 前端 H5 新版：`?mock=0` 走真实后端（自动注入 `adapters.real.js`），默认 `?mock=1` 仍走 mock。
   `adapters.real.js` 可用 `?api=http://192.168.1.23:8000` 覆盖后端基址（默认同源）。

只依赖 Python 3.9+ 标准库（`sqlite3` / `http.server` / `hashlib` / `json` / `struct` / `threading`），**不需要 pip install**（这台机器 pip 连不上 PyPI，实测约束）。

## 怎么测

```bash
python -m unittest discover -s backend/tests
# 用严格脚手架跑全量（推荐）：python backend/tests/run_all_tests.py
#   契约形状 / corpus 容错 / 空查询 / 检索质量 / 溯源 / 幂等 / 数据对象 / 分块 / embedder / 阈值
#   B02 UPSERT 不丢 chunk.kp_id / B03 min_score 非法→0.15 / B04 FK 迁移与 ON DELETE SET NULL
#   B07 confidence 返回 / P02 二进制向量兼容读 / E01–E05 HTTP 层契约（临时端口）
```

当前状态：**400 passed**（2026-12-18 复核，含多模态/文档/调度/评分/审核回归等）。测试库写在 `backend/data/test-*.sqlite3` / `s4s5-*.sqlite3`，跑完自动删除。

## 接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 + embedder + 各类统计 |
| GET | `/stats` | 各类计数 |
| GET | `/search?q=虚静&k=3&corpus=…&min_score=0.15` | **检索**（min_score 非法→0.15，夹 [0,1]） |
| POST | `/search` | body: `{"query","corpus","k","min_score"}` |
| POST | `/ingest` | body: `{"doc_id","text","course","chapter","kp_name","kp_id","difficulty","source","version"}`；可选源文件元数据 `filename` / `path` / `mime` / `kind`（R6 起）会写进 `document` 表；元数据白名单以 `server.py` 当前 meta 白名单为准 |
| GET / POST | `/structure` | MockLLM.structure 对端；body `{segments, note}` 或 `{segments, noteTemplate}`；src 由后端从本地块拼；失败 `degraded:true, reason:"PARSE"` |
| POST | `/ocr` | **真识别**（`qwen3.8-flash`）：传 `image`（base64 或 data:URL）→ `{text, confidence, source, engine, latencyMs}`；`mode=local` 走端侧（Windows.Media.Ocr，稳态约 0.12 s；端侧失败/不可用返回 `degraded:true` + `LOCAL_OCR_FAILED` / `LOCAL_UNAVAILABLE`，**不静默上云**；要回落须显式 `allow_cloud_fallback:true`）；**没有图**时：有 `text`/`fallback_text` 就原样返回且 `degraded:false`，两者都没有才 `degraded:true` + `NO_OCR_BACKEND`（**不伪造识别**）。也接受 `image_ref`/`fallback_conf` 等 snake_case（Android 形态） |
| POST | `/asr` | **语音 → 文字**（非流式 `qwen3.8-omni-flash`；模型实测 **90.7%**，`/asr` 端到端 88.8%）：传 `audio`（base64/data:URL）→ `{text, confidence, engine}`；不传音频 → `engine=asr-postponed, degraded:true`（与前端的「语音后置」语义一致） |
| POST | `/formula` | **公式 → LaTeX**（专用 prompt + `qwen3-vl-plus`，条目级 ≈93%）：传 `image` → `{latex, items[], count, engine}`；**慢（约 23 s）只能异步**；无图 → `formula-no-image` |
| POST | `/socratic/start` | 苏格拉底四步：`{course, chapter, kp_id, kp_name, n?}` → `{sid, step:"diagnose", questions[3–5], maxProbes:2}` |
| POST | `/socratic/answer` | `{sid, action:"answer"\|"skip"\|"hint", correct?, explain?, variation?, pitfall?}` → 按步推进（diagnose → probe ≤2 次 → threshold 三条 → card） |
| GET | `/socratic/session?id=` | 会话当前状态（含 payload） |
| GET | `/hole_cards?course=&status=` | 知识漏洞卡列表（`socratic` 走完自动生成） |
| POST | `/assignment/start` | 四级作业模式：`{question, attempts?, self_rating?, diagnosis_triggered?, mode?}` → `{aid, mode, allowedModes, dUnlock, guidance}`；D 未解锁时退回 A |
| POST | `/assignment/review` | 强制复盘闭环：`{aid, why_wrong, key_point, similar, kp_id?, qid?, wrong_answer?}`；缺项不写库，填完写 `mastery_record`（同一 aid 幂等） |
| POST | `/photo_associate` | body `{"text"}` → `{candidates, needs_confirm:true, source, degraded}`；仅本地知识点字符串匹配，**零网络、零外部数据** |
| GET | `/plan_template` | 确定性静态计划 `{goal, weeks[].days[], source:"local-static-template"}`；纯本地、无 AI/网络 |
| GET / POST | `/knowledge_points` | 知识点列表 / 新建（POST 即 B02 UPSERT，重复写不清空已有 `chunk.kp_id`） |
| PUT / PATCH / DELETE | `/knowledge_points/<id>` | 更新 / 删除 |
| GET / POST | `/questions` | 题目列表 / 新建（可带 `kp_id`） |
| PUT / PATCH / DELETE | `/questions/<id>` | 更新 / 删除 |
| GET / POST | `/mastery_records` | 错题/掌握度列表（默认隐藏 `revoked=1`）/ 新建 |
| PUT / PATCH / DELETE | `/mastery_records/<id>` | 更新（PATCH `{"revoked":true}` 即撤销）/ 删除 |
| POST | `/mastery_records/auto_capture` | body 必须含 `kp_id` + `reason` → `{id, reason, revoked:false, ...}`；**可解释、可撤销、可修正** |

### 其它已实现路由（S4–S7 队友交付｜路径索引）

> 2026-12-18 复核发现接口表缺这批（代码有、README 无）。这里只做**路径索引**，不重复字段说明。

| 组 | 路径 |
|---|---|
| 知识图谱 | `/knowledge_graph`、`/knowledge_graph/export`、`/knowledge_point_relations` |
| 出题与复习 | `/review/ranking`、`/review/logs`、`/review/intents`、`/review/intents/revoke`、`/review/quiz`、`/review/card`、`/review/register`、`/review/rate`、`/review/due`、`/review/history`、`/review/shadow`、`/review/config`、`/review/config/history`、`/review/mode` |
| FSRS 调度 | `/scheduler/status`、`/scheduler/register`、`/scheduler/card`、`/scheduler/review`、`/scheduler/due`、`/scheduler/shadow`、`/scheduler/history`、`/scheduler/engine`、`/scheduler/preview`、`/scheduler/config_history` |

（字段/请求示例见 `docs/A-W2-4_*`、`docs/S6开工包_*` 与对应模块；本表只保证「路由能被找到」。）

错误响应统一 `{error, message, degraded:true, reason}`，不把栈丢给前端。`204/304` 响应不带 body（Content-Length: 0）。

`/search?q=虚静` 返回（数值为本机样例，非性能承诺）：

```json
[{"title":"神思与虚静","meta":"教材 · 第 3 页 · 相似度 0.501",
  "hit":"「陶钧文思，贵在虚静」……","tag":"神思与虚静",
  "score":0.5013,"match":"「陶钧文思，贵在虚静」……",
  "_score":0.5013,"_doc_id":"zh_文心雕龙","_page":3,"_ord":2,"confidence":1.0}]
```

前四个字段与 `demo/js/adapters.js` 的 `MockRAG.search` 返回形状一致（`_` 开头是调试字段），渲染代码不用改；`score/match/confidence` 为 v2 新增。

### 契约容错（踩过的坑，别再踩）

| 情况 | 行为 |
|---|---|
| `corpus` 传 `null` / 省略 | 全库检索 |
| `corpus` 传 doc_id 字符串 | 按该 doc 过滤 |
| `corpus` 传前端 kb 对象数组 `[{doc_id/…}]` | 提取 `doc_id`/`id`/`title` 过滤；提取不到时退化全库并加 `_corpus_fallback: true`（不静默返回空） |
| 空 query（`q=`） | 返回 200 + 前 k 块（对应 mock「空查询返回全量」），不是 400 |
| `k` 非数字或越界 | 夹到 1..50，不报 500 |
| `min_score` 非法（`abc`/`nan`/`inf`） | 用默认 0.15，夹 [0,1]，HTTP 200 不 500 |
| 内部异常 / 未知路由 | `{error, message, degraded:true, reason}`，HTTP 4xx/5xx |

## 文件

| 文件 | 作用 |
|---|---|
| `server.py` | HTTP 服务（stdlib）：参数校验、新接口、统一异常出口、HOST/PORT 环境化 |
| `rag.py` | 切块 + 嵌入（百炼 `text-embedding-v2` 主 / 哈希降级）+ 余弦（`math.sumprod` C 级，<3.12 回退）+ 真 qwen LLM（`qwen-flash` 主、429 模型级容错）；零 pip 依赖 |
| `store.py` | sqlite 存取 + 检索 + 轻量迁移 + 三对象 CRUD；写操作 `threading.RLock`；向量 float32 二进制存取（兼容旧 JSON 读）；**常驻向量索引**（`array('f')` + `os.stat` 签名失效）+ top-k 元数据 |
| `schema.sql` | 三核心对象 + 六标签 + 块与向量；`question.kp_id` / `mastery_record.kp_id,qid` 均 `ON DELETE SET NULL`；`chunk.confidence` |
| `tests/test_contract.py` | 33 个原有契约与检索用例 |
| `tests/test_s4s5_regression.py` | 13 个 S4–S5 回归 + HTTP 契约用例 |
| `tests/test_vec_index.py` | 9 个向量索引用例（sumprod 精度、与暴力参考 100% 一致、缓存失效、corpus/阈值/混合维度/浏览） |
| `tests/bench_50k.py` | 50k 块压测：写入 / 纯打分 / 冷启动首查 / 端到端 warm / recall@5，务实目标 ~700ms（实测 461ms 达成） |
| `media_api.py` | `/ocr` `/asr` `/formula` 的处理器（安全包装：依赖异常不 500；媒体大小守卫覆盖所有字段；`mode=local` 隐私模式不静默上云） |
| `study_api.py` | 苏格拉底四步 + 四级作业模式 A–D 的 HTTP 层（`_SOCRATIC_LOCK` 串行化读-改-写；review 强制 aid/qid 校验） |
| `socratic.py` / `assignment.py` / `text_guard.py` | 规则引擎（诊断/追问/阈值/漏洞卡；A–D 模式与 D 触发；`as_bool` 严格布尔；答案泄露检测共用实现） |
| `llm.py` | 多模态客户端（两套 Key 按能力选择；429/5xx 重试；公式围栏清洗） |
| `ocr_local.py` | 端侧 OCR（Windows.Media.Ocr 常驻 worker，稳态 121 ms） |
| `document` 表 / `chunk.start_ms,end_ms` | 源文件登记（`/ingest` 自动写 filename/path/mime/kind/bytes+sha256）+ 音视频可溯源（`chunk.start_ms/end_ms` 目前仅 schema 预留） |
| `tests/test_media_api.py` / `test_study_api.py` / `test_audit_fixes.py` | 26 / 47 / 68 个多模态、状态机与 2026-12-18 审核/复核回归用例 |
| `tests/test_structure_llm.py` | **13** 个 `/structure` 真 LLM 用例（全 mock，无网络/DB；src 本地铁律、降级、JSON 围栏） |
| `seed/` | 两份样例资料（理工 + 人文，跨专业场景） |

## 数据模型要点

- `chunk` 同时存 `kp_id`（外键 → `knowledge_point.id`，`ON DELETE SET NULL`）和 `kp_name`（显示用）。**只有 name 没有 id 会断掉「按知识点聚合掌握度」这条路**，所以两个都留。
- `mastery_record.stuck_sec` 是过程侧预留：卡住时长比答对/答错更能反映掌握情况。
- `reason`/`revoked` 支撑错题「可解释可撤销可修正」：`auto_capture` 必须写 reason；`PATCH {"revoked":true}` 软撤销（仍可追溯），`PUT/PATCH` 改字段即修正。
- `init_db()` 会自动迁移旧库（补齐新增列），**先补列再建索引**——否则 `CREATE INDEX ON chunk(kp_id)` 会在旧库上报 `no such column`。

## 检索实测样例（本机跑过，非性能数据）

```
导入：2 份资料 → 10 个块（每份 5 块）
  「红黑树 不能有连续两个红结点」→ cs_红黑树   第 2 页  0.393 ✅
  「叔叔结点是红色怎么办」        → cs_红黑树   第 4 页  0.337 ✅
  「旋转」                      → cs_红黑树   第 3 页  0.259 ✅
  「虚静」                      → zh_文心雕龙 第 3 页  0.501 ✅
  「虚静 是什么意思」             → zh_文心雕龙 第 4 页  0.302 ✅
  「左旋 右旋 指针」              → cs_红黑树   第 3 页  0.197 ✅ 不串到文学
空查询 q= → 200 + 前 k 块 ✅
k=xx     → 200，夹到合法值 ✅
旧库无 kp_id / 新列 → 自动 ALTER 补列，导入检索正常 ✅
```

## 性能口径纪律（S4–S5 验收第 6 条）

- **不宣称 200ms 达标。** 务实目标是二进制向量 + 常驻缓存后端到端 **~700ms**——**已达成**（实测 e2e warm 中位 461ms = 0.66×）。
- `python backend/tests/bench_50k.py` 输出写入耗时、纯打分中位数/P95、冷启动首查、端到端 warm 中位数/P95、精确召回率 recall@5，以及与 700ms 目标的倍数。
- 跑出真实数据前**不得对外宣称任何达标数字**；报告照抄实测值。

**本机实测（2026-12-03，Windows / Python 3.14.3，5 万块 / 256 维）——务实目标达成：**

```
写入 50000 块耗时 24.0 s，库大小 76 MB（vec 为 float32 二进制 blob）
单次检索（常驻缓存命中）：红黑树 464 ms ｜ 虚静 459 ms ｜ 左旋右旋 456 ms ｜ 任务接续 462 ms
纯打分(core)：中位数 390 ms ｜ P95 393 ms
冷启动首查(含建索引)：996 ms
端到端(e2e warm)：中位数 461 ms ｜ P95 462 ms ｜ 最大 464 ms
务实目标 700 ms → e2e warm 中位数为目标 0.66×（达成）
精确召回率 recall@5 = 1.000（与暴力参考逐块身份比对，无召回损失）
```

**做法（零第三方依赖）**：① 向量按 `db_path` 常驻内存（`array('f')` float32；签名 = db+-wal+-shm 的 `os.stat(mtime_ns,size)`，O(1) 失效检测，写后自动重建）；② 打分用 Python 3.12+ 标准库 `math.sumprod`（C 级循环，50k×256 约 390ms，旧 Python 生成器余弦 1501ms）；③ 只取 top-k 元数据（旧路径每查全表搬运含 text 的 5 万行 ≈ 2.6s）。`rag.cosine` 同步走 sumprod，旧 zip-sum 保留为 <3.12 回退。

**ANN 决策（实测否决）**：纯标准库随机超平面 LSH 在本机实测 recall@5 ≈ 0（tables 4→10 / bits 10→14，构建 24–95s 仍近零召回），真实语料同质化下亦不可靠——**本窗口否决 LSH**，以「常驻索引 + sumprod 精确打分」达标 ~700ms 且 100% 召回。sqlite-vec / HNSW 预编译 ANN 仍为 W3 可选项（需突破零依赖约束，不承诺）。

**历史基线（2026-11-29，全表扫描旧路径，未达标）**：e2e 中位 2656ms = 3.79× 目标、纯打分 1501ms。本次优化降至 461ms（**5.76× 提速**），瓶颈（全表读盘 + Python 解码/打分）已消除。

## 接入层：Token Plan 主 + 百炼按量付费备选 + 哈希降级（零 pip 依赖）

本机 **pip 连不上 PyPI**，装不了本地 embedding 模型。两条腿分别处理：

**文本生成 LLM（`/structure` 用）**——三种来源按优先级自动选择：
- **Token Plan 主**：`TokenPlanLLM` 用标准库 `urllib` 调百炼 Token Plan 专属 OpenAI 兼容端点 `https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`，主模型 `qwen3.8-flash`，429 限流自动切 `qwen3.8-max` → `deepseek-v4-pro`，5xx/网络抖动有限退避；读 `STUDYFLOW_TOKENPLAN_KEY`（`sk-sp-` 专属 Key），误填进 `STUDYFLOW_BAILIAN_KEY` 也能识别。任何失败返回 `None` 降级本地拼装，绝不抛死、绝不伪造。
- **按量付费备选**：`BailianLLM` 用 `sk-` Key 调 dashscope `qwen-flash`（429 切备选），读 `STUDYFLOW_BAILIAN_KEY`（非 `sk-sp-` 时）。
- **无 Key**：本地拼装（零外部调用，测试/离线基线）。
- `rag.get_llm()` 工厂按 Key 类型自动切换，`src` 溯源恒从本地 chunk 拼，不用模型生成（`A-W2-4` 铁律②）。

**向量 embedding（检索/出题用）**：
- **主**：`BailianEmbedder` 调按量付费 `text-embedding-v2`（1536 维、批量 25、15s 超时），读 `STUDYFLOW_BAILIAN_KEY`（仅 `sk-` 生效；`sk-sp-` Token Plan Key 专属端点无 embedding 模型，会被守卫跳过）。
- **降级 / 零依赖基线**：`HashingEmbedder`「字符 n-gram 哈希」256 维可复现（测试保证），中文不需分词器、不依赖模型文件，术语/人名/公式召回足够验证链路。
- `rag.get_embedder()` 工厂按 Key 类型自动切换，`store.py` / `server.py` 接口不动——这正是 `A-W1-1` 的"边界"思路。压测固定走 256 维哈希基线（清除 Key）。

## 合规边界（不可放宽）

- 出题权重原式 `错题权重×0.4 + 章节重要度×0.2 + 群体匿名难点热度×0.2 + 遗忘曲线×0.15 + 学生自评薄弱×0.05` = **待商量草案·数值勿改**，本后端**不实现**该引擎。
- 视频 / 关联课程后置；`/ocr` `/asr` `/formula` 已接真（见上表），无 Key 时降级。
- 课程模块分两步；知识结构用**知识点关联**非文件夹；内核落移动端壳，不退化成 PC 网页 LMS。
- 外部资料标「外部公开资料·待核实」；不编造实测结果。

## 还没做（后续窗口 / 队长决策）

- ~~真 embedding / 真 LLM 推理~~ **已接入**：百炼 `text-embedding-v2`（`BailianEmbedder`，无 Key 降级哈希）+ `/structure` 真 qwen（**Token Plan 专属端点 `qwen3.8-flash` 主、429 自动切 `qwen3.8-max`/`deepseek-v4-pro`**；按量付费 Key 走 `qwen-flash` 主、429 切 `qwen-plus/turbo/max`；无 Key/全限流降级本地拼装，`src` 恒本地）。
- 鉴权、限流（凭据/账号体系由队长定，本服务不发明）。
- 真 OCR 通道（当前只接受前端 OCR 文本 fallback）、真跨设备接力（前端 adapter 标 `NO_CROSS_DEVICE`）。
- 检索性能：常驻索引 + `math.sumprod` 精确打分**已达标 ~700ms**（实测 461ms、recall@5=1.000）；纯标准库 LSH ANN 实测召回≈0 **已否决**；sqlite-vec / HNSW 预编译 ANN 为 W3 可选（需突破零依赖约束）。
