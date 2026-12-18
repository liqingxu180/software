-- W2 最小知识库 schema（S4–S5 合规全开发版）
-- 三核心数据对象（规格 §1.3）+ 知识图谱六标签（规格 §1.2）+ 资料块与向量
-- 硬约束：知识结构用知识点关联（非文件夹）；溯源三元组 doc_id/page/ord；
--         出题权重公式 v1 冻结基线（数值勿改，S5 决议 10），本 schema 不实现任何权重引擎。
PRAGMA journal_mode=WAL;

-- ① 知识点
CREATE TABLE IF NOT EXISTS knowledge_point (
  id          TEXT PRIMARY KEY,
  course      TEXT NOT NULL,          -- 课程
  chapter     TEXT NOT NULL,          -- 章节
  name        TEXT NOT NULL,          -- 知识点名
  prereq      TEXT DEFAULT '',        -- 前置知识点 id，逗号分隔（deprecated 派生缓存，事实源见 knowledge_point_relation）
  related_courses TEXT DEFAULT '',    -- ⚠️ deprecated（S5 决议 3）：关联课程派生缓存，事实源迁至 knowledge_point_relation.shared 边
  difficulty  TEXT DEFAULT '',        -- 难度 易/中/难
  importance  REAL DEFAULT 0.5,       -- 章节重要度 0..1（喂冻结公式「章节重要度×0.2」因子；缺省 0.5 中性，S6 B3 加性字段）
  source      TEXT DEFAULT '',        -- 来源（课件/教材/手写笔记…）
  version     TEXT DEFAULT 'v1',      -- 版本
  created_at  TEXT DEFAULT (datetime('now','localtime'))
);

-- ② 题目（B04：kp_id 外键 → knowledge_point.id，ON DELETE SET NULL）
CREATE TABLE IF NOT EXISTS question (
  id          TEXT PRIMARY KEY,
  kp_id       TEXT,                   -- 对应知识点（可空：删除知识点后 SET NULL）
  stem        TEXT NOT NULL,
  qtype       TEXT DEFAULT '',        -- 题型 选择/填空/简答/证明
  difficulty  TEXT DEFAULT '',
  source      TEXT DEFAULT '',
  version     TEXT DEFAULT 'v1',
  created_at  TEXT DEFAULT (datetime('now','localtime')),
  FOREIGN KEY (kp_id) REFERENCES knowledge_point(id) ON DELETE SET NULL
);

-- ③ 错题/掌握度记录（可解释可撤销可修正：新增 reason/revoked）
-- 字段严格对齐《产品功能规格》§3.3 的八字段：
--   题目 / 错误答案 / 错误类型 / 对应知识点 / 难度 / 首次错因 / 复习次数 / 掌握状态
CREATE TABLE IF NOT EXISTS mastery_record (
  id            TEXT PRIMARY KEY,
  qid           TEXT,                 -- ① 题目（指向 question.id；手工录入时可为空）
  wrong_answer  TEXT DEFAULT '',      -- ② 错误答案
  error_type    TEXT DEFAULT '',      -- ③ 错误类型（概念错/计算错/审题错/漏步/表达不清）
  kp_id         TEXT,                 -- ④ 对应知识点（可空：删除知识点后 SET NULL）
  difficulty    TEXT DEFAULT '',      -- ⑤ 难度（易/中/难）
  first_cause   TEXT DEFAULT '',      -- ⑥ 首次错因（人可读的一句话）
  review_count  INTEGER DEFAULT 0,    -- ⑦ 复习次数
  mastery_status TEXT DEFAULT '未掌握', -- ⑧ 掌握状态（未掌握/模糊/已掌握）
  -- 以下为过程侧与派生数据，不属八字段，但诊断要用
  correct       INTEGER DEFAULT 0,    -- 本次判定 1 对 / 0 错
  score         REAL DEFAULT 0,       -- 掌握度数值快照 0..1
  stuck_sec     INTEGER DEFAULT 0,    -- 卡住时长（秒）
  note          TEXT DEFAULT '',
  -- 合规特征：可解释（reason）/ 可撤销（revoked）/ 可修正（PUT/PATCH）
  reason        TEXT DEFAULT '',      -- auto_capture 的记录理由（人可读）
  revoked       INTEGER DEFAULT 0,    -- 1=已撤销（软删除，仍可追溯）
  created_at    TEXT DEFAULT (datetime('now','localtime')),
  FOREIGN KEY (kp_id) REFERENCES knowledge_point(id) ON DELETE SET NULL,
  FOREIGN KEY (qid)  REFERENCES question(id) ON DELETE SET NULL
);

-- 资料块（RAG 的检索单元）：六标签挂在块上
-- kp_id 外键（可空：未挂知识点的资料块允许存在），空则存 NULL，不能存 ''。
-- 源文件元数据（溯源链的锚点：chunk.doc_id → document.doc_id）
-- 没有这张表时，doc_id 只是个字符串，说不清「这个块来自哪个文件、什么时候采的」。
CREATE TABLE IF NOT EXISTS document (
  doc_id      TEXT PRIMARY KEY,
  filename    TEXT DEFAULT '',
  path        TEXT DEFAULT '',
  mime        TEXT DEFAULT '',
  bytes       INTEGER DEFAULT 0,
  sha256      TEXT DEFAULT '',        -- 内容指纹，用于重复导入去重
  kind        TEXT DEFAULT '',        -- pdf / pptx / docx / image / audio / video
  course      TEXT DEFAULT '',
  chapter     TEXT DEFAULT '',
  page_count  INTEGER DEFAULT 0,      -- 页数或时长秒数
  source      TEXT DEFAULT '',        -- 采集方式：upload / photo / audio / import
  captured_at TEXT DEFAULT '',        -- ISO 时间；空表示未知
  version     TEXT DEFAULT 'v1'
);
CREATE INDEX IF NOT EXISTS idx_document_course ON document(course, chapter);
CREATE INDEX IF NOT EXISTS idx_document_sha ON document(sha256);

CREATE TABLE IF NOT EXISTS chunk (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id     TEXT NOT NULL,
  course     TEXT DEFAULT '',
  chapter    TEXT DEFAULT '',
  kp_id      TEXT REFERENCES knowledge_point(id) ON DELETE SET NULL,
  kp_name    TEXT DEFAULT '',
  difficulty TEXT DEFAULT '',
  source     TEXT DEFAULT '',
  version    TEXT DEFAULT 'v1',
  page       INTEGER DEFAULT 0,
  ord        INTEGER DEFAULT 0,
  confidence REAL DEFAULT 1.0,        -- B07：块级置信度，<0.8 由前端标黄
  start_ms   INTEGER DEFAULT 0,       -- 音视频块起始毫秒；0 表示非时间轴来源
  end_ms     INTEGER DEFAULT 0,       -- 音视频块结束毫秒
  text       TEXT NOT NULL
);

-- 向量与块 1:1（P02：vec 以紧凑二进制 blob 存储；旧库 JSON 文本兼容读取）
CREATE TABLE IF NOT EXISTS chunk_vec (
  chunk_id   INTEGER PRIMARY KEY REFERENCES chunk(id) ON DELETE CASCADE,
  dim        INTEGER NOT NULL,
  vec        BLOB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chunk_doc ON chunk(doc_id);
CREATE INDEX IF NOT EXISTS idx_chunk_kp  ON chunk(kp_name);
CREATE INDEX IF NOT EXISTS idx_chunk_kpid ON chunk(kp_id);

-- ④ 知识点关联关系表（S5 决议 3 / ADR-001：轻量关系表为事实源、图谱为视图，v1 不建图数据库）
-- 三类语义边：prerequisite（前置，src 是 dst 的前置）/ related（单课关联）/ shared（跨课程共享，仅预留契约不排开发）
-- 旧 knowledge_point.prereq / related_courses 降为 deprecated 派生缓存，读路径优先本表。
CREATE TABLE IF NOT EXISTS knowledge_point_relation (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  src_kp_id   TEXT NOT NULL,              -- 起点知识点 → knowledge_point.id
  dst_kp_id   TEXT NOT NULL,              -- 终点知识点
  edge_type   TEXT NOT NULL CHECK (edge_type IN ('prerequisite','related','shared')),
  course_id   TEXT,                       -- shared 边跨课程时标注目标课程；其余可空
  weight      REAL DEFAULT 1.0,           -- 边强度（可选，供串通修正用）
  source      TEXT DEFAULT 'manual',      -- 来源（manual/seed/backfill）
  created_at  TEXT DEFAULT (datetime('now','localtime')),
  UNIQUE (src_kp_id, dst_kp_id, edge_type)
);
CREATE INDEX IF NOT EXISTS idx_kpr_src ON knowledge_point_relation(src_kp_id, edge_type);
CREATE INDEX IF NOT EXISTS idx_kpr_dst ON knowledge_point_relation(dst_kp_id, edge_type);

-- ⑤ 出题可解释日志（B4：每次 /review/quiz 决策留痕；提示文案结构化进日志，可审计可追溯）
CREATE TABLE IF NOT EXISTS review_log (
  id             TEXT PRIMARY KEY,
  course         TEXT DEFAULT '',
  scope          TEXT DEFAULT 'task',        -- task 一次性 / cycle 周期偏好
  context_id     TEXT DEFAULT '',            -- 本次任务/周期标识快照（空=未应用持久意愿）
  must_include   TEXT DEFAULT '',            -- 逗号分隔快照
  exclude        TEXT DEFAULT '',
  prompt_details TEXT DEFAULT '[]',          -- JSON [{type,kp_id,message}]
  item_count     INTEGER DEFAULT 0,
  payload        TEXT DEFAULT '{}',          -- JSON 完整决策（items reason 四字段 + excluded）
  created_at     TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_review_log_course ON review_log(course, created_at);

-- ⑥ 出题意愿（B4 / UC8：必出/排除持久化，scope task/cycle + revoked_at 撤销，软删除可追溯）
CREATE TABLE IF NOT EXISTS review_intent (
  id          TEXT PRIMARY KEY,
  kp_id       TEXT NOT NULL,
  kind        TEXT NOT NULL CHECK (kind IN ('must_include','exclude')),
  course      TEXT DEFAULT '',
  scope       TEXT DEFAULT 'task' CHECK (scope IN ('task','cycle')),
  context_id  TEXT DEFAULT '',               -- task=任务ID / cycle=周期ID；空 legacy 记录不自动应用
  reason      TEXT DEFAULT '',
  revoked_at  TEXT,                          -- 非空=已撤销或 task 已消费
  consumed_at TEXT,                          -- task 首次组卷消费时间；cycle 恒空
  created_at  TEXT DEFAULT (datetime('now','localtime')),
  UNIQUE (kp_id, kind, scope)
);
CREATE INDEX IF NOT EXISTS idx_review_intent_active ON review_intent(kind, scope);

-- ===== 苏格拉底四步（产品规格 §2）=====
CREATE TABLE IF NOT EXISTS socratic_session (
  id          TEXT PRIMARY KEY,
  course      TEXT DEFAULT '',
  chapter     TEXT DEFAULT '',
  kp_id       TEXT DEFAULT '',
  kp_name     TEXT DEFAULT '',
  step        TEXT DEFAULT 'diagnose',   -- diagnose → probe → threshold → card
  probe_count INTEGER DEFAULT 0,
  payload     TEXT DEFAULT '{}'          -- JSON：questions / answers / probes / history
);

CREATE TABLE IF NOT EXISTS hole_card (
  id          TEXT PRIMARY KEY,
  course      TEXT DEFAULT '',
  chapter     TEXT DEFAULT '',
  kp_id       TEXT DEFAULT '',
  kp_name     TEXT DEFAULT '',
  summary     TEXT DEFAULT '',
  evidence    TEXT DEFAULT '{}',
  status      TEXT DEFAULT 'open',       -- open / fixed
  created_at  TEXT DEFAULT ''
);

-- ===== 四级作业模式 A–D（产品规格 §3）=====
CREATE TABLE IF NOT EXISTS assignment_session (
  id          TEXT PRIMARY KEY,
  question    TEXT DEFAULT '',
  answer_key  TEXT DEFAULT '',
  mode        TEXT DEFAULT 'A',
  attempts    INTEGER DEFAULT 0,
  payload     TEXT DEFAULT '{}',
  reviewed    INTEGER DEFAULT 0,        -- 复盘闭环是否已落库（并发幂等的关键）
  mastery_id  TEXT DEFAULT '',          -- 对应的 mastery_record.id
  created_at  TEXT DEFAULT ''
);
