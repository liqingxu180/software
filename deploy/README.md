# StudyFlow 后端部署（本地优先）

> 依据 `docs/tech-stack.md`「部署策略：**本地优先**（存储/计算默认在端，仅手写/公式 OCR 与 LLM 推理上云）」。
> 后端是**纯标准库 Python**（`sqlite3` / `http.server` / `hashlib` / `json` / `struct` / `threading`），
> **不需要 pip install**。

---

## 一、三种部署方式（按场景选）

| 场景 | 用哪个 | 说明 |
|---|---|---|
| **自己电脑 / 演示机（Windows）** | 仓库根 `run_backend.cmd` | 双击即起，打印局域网 IP |
| **Linux 服务器 / 比赛机** | `deploy/run_server.sh` | 等价于上面，带环境变量检查 |
| **容器（可选）** | `deploy/docker-compose.yml` | 需要 Docker；**本机无 Docker，未实测** |
| **开机自启（可选）** | `deploy/studyflow-backend.service`（systemd） | Linux 服务器用 |

> 最短路径：`python backend/server.py`（默认 `HOST=0.0.0.0 PORT=8000`）。

---

## 二、必需 / 可选的环境变量

**全部只走环境变量，绝不写进代码或仓库文件。**

| 变量 | 作用 | 不设会怎样 |
|---|---|---|
| `HOST` | 绑定地址，默认 `0.0.0.0` | 默认即可（Android 要连它） |
| `PORT` | 端口，默认 `8000` | 默认即可 |
| `STUDYFLOW_TOKENPLAN_KEY` | 百炼 Token Plan 专属 Key（`sk-sp-`） | — |
| `STUDYFLOW_BAILIAN_KEY` | 百炼按量付费 Key（`sk-`） | — |
| `DASHSCOPE_API_KEY` | 早期变量名（兼容） | — |
| `STUDYFLOW_DB` | SQLite 文件路径，默认 `backend/data/kb.sqlite3` | 默认即可 |
| `STUDYFLOW_OCR_DEBUG` | `1` 时常驻 OCR worker 打调试日志 | 默认不打 |

**三个 Key 一个都不设**也能跑：`/ocr` `/asr` `/formula` `/structure` 都会返回
`degraded=true` + `reason`，界面照常显示，只是 AI 能力不可用（**这是刻意设计，不是故障**）。

`sk-sp-` 开头是 **Token Plan 专属 Key**，只能配专属端点；误配到按量付费端点会 401/403。
`backend/llm.py` 与 `rag.py` 都会**按 Key 前缀自动选端点**。

---

## 三、启动与健康检查

```bash
python backend/server.py
# 另开一个终端：
curl http://127.0.0.1:8000/health
```

`/health` 返回 200 且有 `"ok": true` 即成功。

**部署后请跑一次冒烟测试**（不是只 ping 一下，而是把关键接口都走一遍）：

```bash
python deploy/smoke_test.py --base http://127.0.0.1:8000
```

冒烟覆盖：`/health`、`/stats`、`/search`、`/ocr`、`/asr`、`/formula`、
`/structure`、`/review/ranking`、`/socratic/start`、`/assignment/start`、`/hole_cards`
—— 并断言**无 Key 时正确降级（不是 500）**。

---

## 四、让 Android 连上（局域网）

1. 启动后端，记下控制台打印的局域网地址（`run_backend.cmd` 会直接打印）。
2. Android 与电脑连**同一个 Wi-Fi**。
3. Android 里把「后端地址」填 `http://<电脑局域网IP>:8000`。
4. 连不上时依次查：
   - Windows 防火墙是否放行 **Python / 8000 端口**；
   - 别填 `localhost`（那指向手机自己）；
   - 手机和电脑是否真的在同一网段（有些校园网隔离内网互访）。

> 明文流量：Android 9+ 默认拦截 http，仓库里已在上游提交 `usesCleartextTraffic` 修过；
> 上架前应收敛为 `networkSecurityConfig` 白名单（该注释在 `AndroidManifest.xml` 里）。

---

## 五、数据与备份

| 项 | 位置 |
|---|---|
| 数据库（单文件） | `backend/data/kb.sqlite3` |
| 首次启动自动导入 | `backend/seed/`（CS 红黑树 / 中文文心雕龙） |
| 测试产物 | `backend/data/test-*.sqlite3`（跑完自动删） |

**备份**：停服后直接复制 `backend/data/kb.sqlite3` 即可（含 WAL 时同时带 `-wal`/`-shm`）。

```bash
# 热备份更稳的做法
sqlite3 backend/data/kb.sqlite3 ".backup 'kb.backup.sqlite3'"
```

**迁移**：`schema.sql` 建表 + `store._ADDED_COLUMNS` 自动补列，旧库直接拷过来启动即可升级。

---

## 六、Docker（可选，**本机未实测**）

```bash
cd <仓库根>
docker compose -f deploy/docker-compose.yml up -d
docker compose -f deploy/docker-compose.yml logs -f
```

- 数据卷：`deploy/data`（**首次 `docker compose up` 时自动创建**）→ 容器内 `/app/backend/data`
- 密钥：`cp deploy/.env.example deploy/.env` 再填（compose 默认读 compose 文件同目录的 `.env`）；
  `.env` 已在 `.gitignore` 里。也可以用 `docker compose --env-file <文件>` 指定。
- 镜像基于 `python:3.11-slim`，**没有任何 pip 依赖**，启动很快

> 因为 docker 在本机不存在，这一节**没有实测**，标为可选路径；本地优先场景用脚本启动即可。

---

## 七、systemd（可选，Linux 服务器）

```bash
sudo cp deploy/studyflow-backend.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now studyflow-backend
sudo systemctl status studyflow-backend
```

改端口 / Key：编辑 service 里的 `Environment=` 行，或放一个 `EnvironmentFile`（推荐，别把 Key 写进 unit 文件）。

---

## 八、反向代理（可选）

`deploy/nginx-studyflow.conf` 是给「要 HTTPS / 要换端口」的场景准备的示例。
**本地优先场景不需要它**（Android 直连局域网即可）。

---

## 九、排错清单

| 现象 | 原因 / 处理 |
|---|---|
| 端口占用 | `set PORT=8123`（Windows）或 `PORT=8123 ./deploy/run_server.sh` |
| `no module named ...` | 只应依赖标准库；若报第三方模块，说明抄了别的版本 |
| 接口都返回 `degraded` | 没设 Key（正常降级）；设 Key 后确认前缀与端点匹配 |
| Android 连不上 | 防火墙 / 不同网段 / 填了 localhost（见第四节） |
| 手写识别率低 | 端侧 OCR 对手写只有 5.5%，**必须走云端**（`mode` 不传即云端） |
| `/formula` 很慢（约 23 s） | 公式是长输出，**只能异步**；不要放进同步交互路径 |
