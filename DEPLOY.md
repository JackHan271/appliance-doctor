# Docker 一键部署

六个服务：PostgreSQL（业务数据库）、Milvus（向量库，milvus-lite server）、Redis Stack（缓存 + 会话状态持久化 + 异步任务队列/幂等/限流）、backend（FastAPI + LangGraph）、worker（独立异步诊断 Worker，消费 Redis Streams）、frontend（React build + nginx）。

## 一键离线 Demo（无需启动 Docker）

只演示/录屏、不想启动六服务时，直接用一键离线 Demo（不需要 `.env`、API key 或任何外部服务）：

```powershell
cd backend
.venv\Scripts\python.exe demo_offline.py
```

脚本用 mock 模型 + 临时 SQLite（Alembic）在进程内走 `POST /api/auth/guest` → `POST /api/diagnose/stream` → SSE → 诊断图/确定性护栏/引用，自动断言 5 个场景（GREEN/YELLOW/RED/多轮反问/Prompt 注入），预期输出 `汇总：5/5 场景通过` 且 exit 0；重复运行输出一致。注意离线 Demo 使用 mock 响应与本地检索桩（不连 Milvus），不等同于真实 LLM/视觉模型效果；架构图、时序图与 3 分钟录屏脚本见 [docs/07-架构图与演示脚本.md](docs/07-架构图与演示脚本.md)，口径限制见根 README“已知限制与口径”。

## 前置（完整 Docker 部署）

1. 安装并启动 Docker Desktop（右下角鲸鱼图标变绿）。
2. 复制根目录模板 `cp .env.example .env`（PowerShell 用 `Copy-Item .env.example .env`），填写以下项（按实际使用场景准备必填项）：

```
DEEPSEEK_API_KEY=你的key
POSTGRES_PASSWORD=请换成强密码
JWT_SECRET=请换成32位以上随机字符串
ADMIN_API_KEY=请换成随机管理员Key
MCP_API_KEY=请换成随机MCP Key
```

- `JWT_SECRET`、`ADMIN_API_KEY` 必填（缺失时 `docker compose` 报错拒绝启动）；`MCP_API_KEY` 仅在使用 MCP Streamable HTTP 模式时必填。
- 前端首次访问会自动调用 `POST /api/auth/guest` 领取游客 JWT 并保存在 `localStorage`，后续请求自动携带 `Authorization: Bearer <token>`；游客身份仅用于演示与数据隔离，清除浏览器存储会得到新的游客身份。
- 管理接口 `POST /api/admin/reindex` 需要请求头 `X-Admin-Key`；MCP HTTP 端口需携带 `Authorization: Bearer <MCP_API_KEY>` 或 `X-API-Key`。

- `POSTGRES_PASSWORD` 必填，没有默认密码；未设置时 `docker compose` 会直接报错拒绝启动。
- `JWT_SECRET`、`ADMIN_API_KEY` 必填（缺失时 `docker compose` 报错拒绝启动）；`MCP_API_KEY` 仅在使用 MCP Streamable HTTP 模式时必填；`DEEPSEEK_API_KEY` 仅在真实 live 诊断时需要（离线 Demo / mock 模式不需要）。
- 密码会拼进 backend 的连接串，建议只用字母、数字、`-`、`_` 等 URL 安全字符（避免 `@ : /`）。
- 根目录 `.env` 与 `backend/.env` 都已被 `.gitignore` 忽略，不要把真实密钥提交到仓库；`backend/.env.example` 另列有运行预算、限流、图片治理、缓存/队列/索引等可调参数。

## 一键启动

在项目根目录打开 PowerShell：

```powershell
docker compose up --build
```

首次会拉镜像 + 构建 + 下载依赖，比较久（几分钟到十几分钟）。backend 首次启动还会后台下载 BGE embedding 与重排模型（约 1.5GB，走 HF 镜像），属正常现象。

启动完成后：

- 前端：http://localhost:5173
- 后端健康检查：http://localhost:8000/health（存活 `/health/live`、就绪 `/health/ready`）
- 运行指标（缓存后端、各知识库健康）：http://localhost:8000/api/metrics；Prometheus 文本指标：http://localhost:8000/metrics

## 灌语料

Docker 镜像里不含原始手册 PDF（版权原因，`.dockerignore` 已排除），所以容器内只能灌故障码知识：

```powershell
docker exec -it $(docker ps -qf "name=backend") python ingest.py --no-manuals
```

或先找到 backend 容器名：

```powershell
docker ps
```

然后 `docker exec -it <容器名> python ingest.py --no-manuals`。P1-B10 起入库默认构建**版本化蓝绿索引**（写入新 collection，不自动切换 active）：

```powershell
# 查看构建出的 version 与 active/previous 状态
docker exec -it <backend容器名> python ingest.py --index-status

# 首次本地演示可显式晋升（记录 forced=true）；有评估环境时改用 --eval-report eval/report.json 或 --evaluate-version <version>
docker exec -it <backend容器名> python ingest.py --promote <version> --force

# 回滚到 previous
docker exec -it <backend容器名> python ingest.py --rollback
```

切换/回滚后，调用 `POST /api/admin/reindex` 安全刷新各进程 BM25/rag 缓存（不会清 checkpoint），需要管理员请求头：

```powershell
curl.exe -X POST http://localhost:8000/api/admin/reindex -H "X-Admin-Key: <ADMIN_API_KEY>"
```

完整 manifest/增量/评估门禁流程见 [docs/09-知识库与索引运维.md](docs/09-知识库与索引运维.md)。`docker compose` 的 postgres 未映射 5432 到宿主机，需要 psql 时请用 `docker compose exec postgres psql ...`。

## 验证会话持久化

Redis 承担会话状态持久化：发一次诊断（返回 need_info 拿 thread_id），重启 backend 容器后用同一 thread_id 继续，应能接着上一轮。

## 验证异步任务与 Worker（P1-B02）

Compose 会同时启动 `worker` 服务（`python -m app.worker`）消费 Redis Streams 队列。提交任务前先用 `POST /api/auth/guest` 领游客 JWT，并带 `Authorization: Bearer <token>`：

```powershell
# 提交异步任务，得到 job_id
curl.exe -X POST http://localhost:8000/api/diagnose/submit -H "Content-Type: application/json" -H "Authorization: Bearer <token>" -d '{"brand":"海尔","symptom":"不制冷"}'

# 轮询任务状态（queued/running/retrying/done/error/cancelled；error 带 dead_lettered）
curl.exe http://localhost:8000/api/diagnose/job/<job_id> -H "Authorization: Bearer <token>"

# 协作取消（仅 owner；running 在下一次节点/LLM 检查点生效）
curl.exe -X POST http://localhost:8000/api/diagnose/job/<job_id>/cancel -H "Authorization: Bearer <token>"
```

- 查看 Worker 日志与 DLQ：`docker compose logs -f worker`；Redis 键前缀 `job:` / `job:stream:` / `job:retry:` / `job:dlq:` / `job:cancel:`（与 checkpoint、缓存隔离）。
- Worker 崩溃留下的 Pending 消息会在 `JOB_VISIBILITY_TIMEOUT_MS` 后被 `XAUTOCLAIM` 接管；任务记录 TTL 由 `JOB_TTL_SECONDS` 控制（默认 3600 秒）。
- 本地不启动 Redis 时后端会降级为进程内内存任务表 + 后台线程（仅演示；重启丢失，不支持多实例）。

## 停止 / 清理

```powershell
docker compose down          # 停止（保留数据）
docker compose down -v       # 停止并删除数据卷（清空数据库、向量库、Redis）
```

## 端口

| 端口 | 服务 |
|------|------|
| 5173 | 前端 |
| 8000 | 后端（`/health`、`/api/*`、`/metrics`） |
| 19530 | Milvus |
| 6379 | Redis |

> PostgreSQL 5432 未映射到宿主机，仅在 Compose 网络内由 backend/worker 访问；需要直连时用 `docker compose exec postgres psql -U postgres -d appliance_doctor`。worker 服务不暴露端口，通过 `docker compose logs -f worker` 查看消费/DLQ 日志。

## 生产注意

- `milvus-lite server` 适合开发与中小规模演示；数据量大或需高可用时，替换为 `milvusdb/milvus` standalone 或 Zilliz Cloud，代码侧只需改 `MILVUS_URI`。
- Compose 已移除默认数据库口令：必须通过根目录 `.env` 的 `POSTGRES_PASSWORD` 注入；部署到公网前请使用独立强口令并限制端口暴露。
- backend 容器以非 root 用户运行并配置了 `/health` 健康检查；`docker compose ps` 中服务均应显示 `healthy` 后再进行演示；`worker` 复用 backend 镜像，`docker compose ps` 显示其运行状态，日志在 `docker compose logs -f worker`。
- 异步任务在 Compose 模式下依赖 Redis 持久化队列与 `worker` 服务：只启动 backend 不启动 worker 时任务会停在 `queued`（不会退回进程内执行）。
