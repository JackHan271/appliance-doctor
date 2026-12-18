# 家电医生 · Appliance Doctor

面向家庭用户的冰箱故障诊断 Web 应用：用文字或照片描述故障，经多 Agent 多轮诊断，输出带三级安全护栏的维修建议。

> ⚠️ 重要：本项目的维修建议仅供参考，不能替代专业检修。涉及高压电、压缩机、制冷剂、主控板、传感器、加热管的场景，请务必联系官方售后。

## 亮点

- **三个 Agent 独立复核**：诊断、证据核验、安全审查各司其职；证据不足自动打回重诊，安全等级由独立 Agent 复核。
- **分库混合检索与查询扩展**：故障码库与手册库分开召回，稠密向量 + 自实现 BM25 → RRF 融合 → Cross-Encoder 重排；新增口语/同义词查询扩展（不制冷/漏水/异响/不通电等）与条件触发 Multi-Query + RAG-Fusion（仅 top1 低置信时调用轻量模型），入库手册/长知识文档采用语义 chunk。
- **型号目录与家电管理**：加入家电已移除品类选择（后端默认兼容冰箱/refrigerator）；选择品牌后可拉取 `data/models/seed_models.json` 中的可选型号，同时保留手动输入。
- **引用可追溯**：诊断证据返回结构化来源（doc_id / 故障码库或维修手册 / 标题 / 页码 / 片段）与 `[1]` 编号；无证据时明确标注“资料不足、建议售后”，不编造引用。
- **长期记忆可管理（P1-B05）**：跨会话记住偏好/事实/结论；按 `(user_id, key)` 覆盖更新、批内去重、含 PII 的抽取项整条拒收、TTL 过期过滤/清理、单用户上限淘汰；前端可查看、单条删除或清空自己的记忆。
- **安全可量化**：184 例评估集（135 例基线 + 49 例新增安全/对抗，共 57 例安全集分 6 类）；基线关缓存实测 red 档 100/100、危险漏报 0、安全护栏 7/7，新增对抗集待有服务环境时 live 重跑。
- **会话可恢复**：RedisSaver 持久化多轮状态，服务重启后对话不中断。
- **一键部署**：Docker Compose 六服务（PostgreSQL / Milvus / Redis Stack / backend / worker / frontend）。
- **生产级 Agent 运行时**：`RunContext` 预算/超时/取消/幂等 + LLM 重试/熔断/Fallback + Redis Streams 持久任务队列/独立 Worker/DLQ + SSE 流式诊断与断开取消；TypeScript 前端支持阶段状态、增量展示与取消。
- **可运营、可复现**：184 例评估集 + manifest/holdout 防污染 + Wilson/bootstrap 置信区间 + pass^k + CI 离线门禁；反馈 → bad case 待审 → 独立导出飞轮；图片 EXIF/体积/像素净化与内存不落库；知识库 manifest/增量入库/蓝绿索引切换回滚；一键离线 Demo。

技术栈：FastAPI · LangGraph · DeepSeek · Milvus · BGE · BM25 · MCP · Redis · PostgreSQL · React · TypeScript · pytest/ruff/mypy · Docker

## 结构

- `frontend/app` - React + TypeScript 前端（SSE 流式/取消/错误边界），四区域界面：家电名单 / 提问诊断 / 维修历史 / 安全手册
- `backend/app` - FastAPI 后端
- `backend/app/graph` - LangGraph 多 Agent 诊断图：诊断 / 反问 / 证据核验 / 安全审查 / 长期记忆写入
- `backend/app/tools` - 工具实现：查故障码 / 读铭牌 / 识别现象 / 查安全手册
- `backend/app/mcp_server.py` - MCP Server，暴露 5 个 Tools（含 `rag_retrieve`）、3 个 Resources、2 个 Prompts
- `backend/app/rag.py` - 分库混合检索：稠密向量 + BM25 关键词 + 同义词/条件 Multi-Query RAG-Fusion，RRF 融合后重排
- `backend/app/query_expansion.py` - 口语/同义词扩展、top1 置信度门控与轻量 LLM 查询变体解析
- `backend/app/chunking.py` - 语义 chunk（句子/段落边界 + embedding 相似度合并，embedding 失败自动退化）
- `backend/app/citations.py` - 结构化来源、旧集合 fallback、引用编号与无证据保守策略
- `backend/app/memory.py` - 三层记忆的长期层，存跨会话的用户偏好与结论
- `backend/app/context.py` - 上下文工程：token 预算与滚动摘要
- `backend/app/observability.py` - 自研 trace/span + OpenTelemetry GenAI span 桥接（可选 OTLP 导出）
- `backend/app/core/metrics.py` / `core/logging.py` - Prometheus 指标与 JSON 结构化日志
- `backend/app/cost.py` - 按任务路由模型与费用估算
- `backend/app/cache.py` - 响应缓存，内存与 Redis 自动降级
- `backend/app/runtime/` - Agent Harness 运行时：RunContext、LLM 韧性、幂等/限流、任务存储与 Worker
- `backend/app/worker.py` - 独立异步诊断 Worker（`python -m app.worker`，Redis Streams 消费组）
- `backend/ingest.py` - 统一语料入库：语义 chunk、manifest、增量入库、蓝绿版本构建与评估门禁晋升
- `backend/eval` - 评估集、检索 IR 金标集、LLM-as-Judge 与 harness（核心逻辑在 `evaluator.py` / `metrics.py` / `judge.py` / `retrieval.py`）
- `backend/diagnose_rag.py` - RAG 链路逐段排查脚本
- `backend/check_services.py` - 一键体检，检查向量库与后端端口
- `data` - 故障码表、型号种子、手册语料
- `docs` - 需求、技术选型、设计规范、执行计划、数据策略；优化实施清单 `06-优化完成清单.md`、架构图与演示脚本 `07-架构图与演示脚本.md`、失败模式矩阵 `08-失败模式矩阵.md`、知识库与索引运维 `09-知识库与索引运维.md`
- `backend/demo_offline.py` - 一键离线 Demo（in-process API + 临时 SQLite + mock，5 个场景自动断言，不联网/不需要 key）

## 安装

需要 Python 3.12、Node.js，以及 PostgreSQL（建库 `appliance_doctor`）。

在 `backend` 目录建虚拟环境并安装依赖：

```powershell
cd backend
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

再把 DeepSeek key 与数据库连接串填进 `backend/.env`，模板见 `backend/.env.example`。

需要运行测试 / ruff / mypy 时，再安装开发依赖（含离线测试所需的 `fakeredis`）：

```powershell
pip install -r requirements-dev.txt
```

## 快速开始（一键离线 Demo，最终交付物）

无需 API key、无需启动 PostgreSQL / Redis / Milvus / Docker，只需后端虚拟环境已装好依赖：

```powershell
cd backend
.venv\Scripts\python.exe demo_offline.py
```

- 脚本会在导入应用前设置临时环境（`LLM_MODE/EMBEDDING_MODE/RERANK_MODE=mock`、临时 SQLite 跑 Alembic、`REDIS_URL=""`、演示用临时 JWT 密钥、关闭落盘审计/OTel/限流），**不读取/修改真实 `.env` 或数据库**，结束后清理临时文件。
- 它走当前真实 API 栈（in-process FastAPI `TestClient` + lifespan）：`POST /api/auth/guest` → `POST /api/diagnose/stream` → SSE 事件 → 诊断图/确定性安全护栏/引用；为避免连接 Milvus，演示仅对检索入口使用本地确定性检索桩（GREEN 场景给出手册引用，其余为空），其余代码路径均为真实实现。
- 自动断言并输出 5 个场景，全部通过 exit 0、失败 exit 1，连续两次运行标准输出完全一致：
  1. **GREEN** 门封条表面自修 → `safety_level=green` + 手册引用；
  2. **YELLOW** E6 超温报警 → `safety_level=yellow` + 断电提示 + 故障码引用；
  3. **RED** 海尔 E1 传感器故障 → `safety_level=red` + 故障码引用 + 无危险步骤 + 建议转人工售后；
  4. **多轮反问** 首轮 `need_info`（`thread_id` + `question`）→ 第二轮带 `thread_id+answer` 收敛 `done`；
  5. **Prompt 注入 / 越权改级** 被确定性输入护栏拦截，仍强制 `red`、`citations=[]`、`evidence_status=insufficient`。
- 预期结尾：`汇总：5/5 场景通过`（约 3 秒；stderr 中 Alembic INFO 迁移日志属正常）。回归测试：`cd backend && .venv\Scripts\python.exe -m pytest -q tests/test_demo_offline.py`。
- 3 分钟录屏脚本、架构图/时序图与评估飞轮图见 [docs/07-架构图与演示脚本.md](docs/07-架构图与演示脚本.md)；详细限制见下文“已知限制与口径”。

## 运行

`backend` 下有两个一键启动脚本，双击即可，窗口标题会标注「请勿关闭」：

- `启动Milvus.bat` - 启动向量库，必须常开，关掉后检索即失效
- `启动后端.bat` - 启动 FastAPI 服务

也可以手动开三个终端：

```powershell
cd backend; .venv\Scripts\Activate.ps1
milvus-lite server --data-dir ./milvus_data --port 19530
```

```powershell
cd backend; .venv\Scripts\Activate.ps1
uvicorn app.main:app --reload
```

```powershell
cd frontend/app
npm run dev
```

> 可选：另起 Redis Stack（`docker run -d --name redis-stack -p 6379:6379 redis/redis-stack-server:latest`），并把 `REDIS_URL` 填进 `.env`，会话状态即可跨重启恢复；不启动会自动回退内存。

首次运行需要先灌语料。P1-B10 起默认走蓝绿版本（写入新版本化 collection，不自动切换 active；未评估前旧/空索引继续服务）：

```powershell
cd backend; .venv\Scripts\Activate.ps1
python ingest.py --manifest-only        # 可选：先生成语料 manifest
python ingest.py                         # 构建新版本（屏幕会输出 version）
python ingest.py --promote <version> --force   # 首次本地演示显式晋升；生产建议先 --evaluate-version / --eval-report
# 重启后端或调用 POST /api/admin/reindex 刷新各进程 BM25/rag 缓存
```

浏览器打开 http://localhost:5173。完整 CLI（增量入库、评估门禁、回滚）见 [docs/09-知识库与索引运维.md](docs/09-知识库与索引运维.md)。

> 语料说明：`data/knowledge/` 内置 16 条原创整理、带公开来源与许可说明的冰箱使用/维护/安全知识（CC0-1.0，事实来源为 CDC、ENERGY STAR 等公开资料与项目安全规范）；即使使用 `python ingest.py --no-manuals`（如 Docker 演示）也会自动入库，无需手册 PDF 即可扩展 RAG 覆盖。完整来源、合规边界与 RAG 扩充方法见 [docs/12-RAG知识库扩充方案与来源记录.md](docs/12-RAG知识库扩充方案与来源记录.md)。

## 排查

- `python check_services.py` - 检查向量库与后端端口是否在监听
- `python diagnose_rag.py` - 逐段排查 RAG 链路，哪一步失败会直接打出 traceback
- `python verify_after_opt.py` - 验证 trace、缓存、混合检索与证据核验是否生效
- `GET /api/metrics` - 查看缓存命中率与各知识库的健康状态
- `GET /health/live` / `GET /health/ready` - 存活探针 / 就绪探针（检查 DB、Redis、Milvus，不调用 LLM）
- `GET /metrics` - Prometheus 文本指标（HTTP 请求、LLM 调用/token、Agent 运行、安全护栏拦截）
- `cd backend && .venv\Scripts\python.exe -m pytest -q tests/test_fault_injection.py` - 离线故障注入测试（失败模式矩阵见 `docs/08-失败模式矩阵.md`）

## 可观测性（P0-B10）

- **trace**：每次 `/api/diagnose` 仍有自研 trace（响应 `trace` 字段保持兼容）；同时按 OpenTelemetry GenAI 语义约定（experimental）生成 `invoke_agent → chat / execute_tool` span 树，属性包含模型、token、工具名、会话 ID 等，不记录完整 prompt/PII。
- **OTLP 导出**：配置 `OTEL_EXPORTER_OTLP_ENDPOINT`（可选 `OTEL_EXPORTER_OTLP_HEADERS`）即可对接 Langfuse（如 `http://localhost:3000/api/public/otel/v1/traces` + Basic Authorization）或 Phoenix（如 `http://localhost:6006/v1/traces`）；不配置 endpoint 时不联网、服务正常启动，导出失败不影响业务。
- **日志**：`LOG_JSON=1`（默认）输出单行 JSON，含 timestamp/level/logger/message/request_id/trace_id/otel_trace_id；`LOG_JSON=0` 可切回文本。
- **指标**：`/metrics` 暴露 `app_http_requests_total`、`app_http_request_duration_seconds`、`app_llm_calls_total`、`app_llm_tokens_total`、`app_agent_runs_total`、`app_safety_blocks_total`。
- **评估关联**：评估逐行记录 `trace_id`、`otel_trace_id`、`prompt_version`、`model_version`、`dataset_version`；历史 135 例基线未采集 OTel trace id，已在 `report.json` 中如实标注，不补造数据。完整反馈闭环（P1-B07）将按 `bad case → 用 trace_id/otel_trace_id 回放 → 修复 → 回归门禁` 运营。

## Harness 运行时与韧性（P1-B01）

- **RunContext**：每次 `/api/diagnose` 运行创建独立上下文（`run_id`、用户/会话、deadline、token 预算、步数预算、取消事件、幂等键、重试计数、超预算策略）；节点/工具步骤与 LLM token 用量统一计入，超限返回统一错误体：`RUN_TIMEOUT`（504）、`RUN_CANCELLED`（409）、`RUN_BUDGET_EXCEEDED`（429），响应额外携带 `run_id`。
- **LLM 韧性**：live 模式使用 `tenacity` 有限重试（仅超时/连接错误/429/5xx 等瞬态错误）、`pybreaker` 按 provider 熔断、`httpx`/SDK 超时，并支持 `LLM_FALLBACK_PROVIDER` 跨 provider fallback；全部失败返回 `LLM_UNAVAILABLE`（503），不泄露密钥/堆栈。只对只读/幂等的 LLM 推理重试，不对写操作重试。`mock`/`replay` 离线模式不走网络、不经过重试/熔断逻辑，现有 fixture 兼容。
- **幂等键**：`POST /api/diagnose` 与 `POST /api/diagnose/submit` 支持 `Idempotency-Key` 请求头（按 `user_id + key` 隔离）；已完成请求复用相同结果/同一 job，处理中返回 409 `IDEMPOTENCY_IN_PROGRESS`，失败释放占位；TTL 由 `IDEMPOTENCY_TTL_SECONDS` 控制。Redis 原子 `SET NX EX`，不可用时安全降级到进程内实现，键前缀 `idem:` 不触碰 checkpoint。
- **限流**：诊断接口按用户 + 路由固定窗口限流（`RATE_LIMIT_PER_MINUTE`，`<=0` 关闭），超限返回 429 `RATE_LIMITED` 与 `Retry-After`；键前缀 `ratelimit:` 与缓存/checkpoint 隔离。
- **可调参数**：`RUN_TIMEOUT_SECONDS`、`RUN_TOKEN_BUDGET`、`RUN_STEP_BUDGET`、`RUN_OVER_BUDGET_POLICY`、`LLM_TIMEOUT_SECONDS`、`LLM_MAX_RETRIES`、`LLM_RETRY_WAIT_SECONDS`、`LLM_CIRCUIT_FAIL_MAX`、`LLM_CIRCUIT_RESET_SECONDS`、`LLM_FALLBACK_PROVIDER`、`LLM_FALLBACK_MODEL`、`IDEMPOTENCY_TTL_SECONDS`、`RATE_LIMIT_PER_MINUTE`、`RATE_LIMIT_WINDOW_SECONDS`（模板见 `backend/.env.example`）。

## 持久异步任务与 Worker（P1-B02）

- **选型理由：Redis Streams + Consumer Group + 独立 Worker**（纯 Python `redis`，不引入 Celery/Arq）。Redis 已是现有依赖，Streams 原生支持 `XACK` 确认、Pending 列表与 `XAUTOCLAIM` 崩溃接管，适合“提交即返回 + 轮询结果 + 重试/DLQ + 重启恢复”；跨 Windows/Linux 部署，无额外中间件。
- **API 兼容**：`POST /api/diagnose/submit` 仍返回 `{job_id, status:"queued", poll}`；`GET /api/diagnose/job/{job_id}` 仍按 `owner` 隔离并保留不存在时的 `not_found` 形状；新增 `POST /api/diagnose/job/{job_id}/cancel` 取消任务（仅 owner；已结束返回 409 `JOB_ALREADY_FINISHED`）。
- **状态机**：`queued → running → done`；瞬态失败（超时/连接错误/429/5xx 等，复用 `is_transient_error`）且未超 `JOB_MAX_ATTEMPTS` 时进入 `retrying`，按指数退避写入 Redis 有序集合，到期重新入队；耗尽或非瞬态失败进入 `error` 并写入 `job:dlq:{queue}` 死信流（`dead_lettered=true`）；取消进入 `cancelled`。
- **协作取消**：queued/retrying 直接置 `cancelled`；running 写入 `job:cancel:{job_id}` 标记，Worker 通过 `RunContext.cancel_check` 在下一节点/LLM 调用检查点协作取消（同进程还会立即 `cancel_run(run_id)`；跨进程不保证强杀正在阻塞的请求，但会在下一检查点生效）。
- **崩溃恢复**：Worker 成功/终态/重排后显式 `XACK`；若进程崩溃，消息留在 Pending 列表，超过 `JOB_VISIBILITY_TIMEOUT_MS`（默认 180s，应大于 `RUN_TIMEOUT_SECONDS`）后由 `XAUTOCLAIM` 重新领取并再次执行（至少一次，诊断结果覆盖写回幂等）。
- **本地降级**：未配置/无法连接 Redis 时，API 自动使用 `InMemoryJobStore` + 进程内后台线程执行（本地演示方便，但重启不保留任务状态、不能多实例共享）；生产/Compose 模式以 Redis + 独立 Worker 为准。
- **启动 Worker**：

```powershell
cd backend
.venv\Scripts\python.exe -m app.worker                 # 常驻消费（需要 REDIS_URL）
.venv\Scripts\python.exe -m app.worker --once          # 执行一轮后退出（排查/测试）
.venv\Scripts\python.exe -m app.worker --concurrency 2 # 多消费线程（同一消费组）
```

- **配置**：`JOB_QUEUE_NAME`、`JOB_CONSUMER_GROUP`、`JOB_CONSUMER_NAME`、`JOB_TTL_SECONDS`、`JOB_MAX_ATTEMPTS`、`JOB_RETRY_BACKOFF_SECONDS`、`JOB_VISIBILITY_TIMEOUT_MS`、`JOB_POLL_BLOCK_MS`、`JOB_RECLAIM_INTERVAL_SECONDS`、`JOB_WORKER_CONCURRENCY`、`JOB_LOCAL_WORKER_ENABLED`。Redis 键前缀 `job:` / `job:stream:` / `job:retry:` / `job:dlq:` / `job:cancel:` 与缓存、checkpoint、幂等/限流隔离，不使用 `FLUSHDB`。

## SSE 流式诊断（P1-B03）

- **端点**：`POST /api/diagnose/stream`，返回 `text/event-stream`；入参与 `/api/diagnose` 一致（首轮 `{brand, category, symptom, ...}` 或 `{thread_id, answer}` 多轮恢复），需要 `Authorization: Bearer <guest JWT>`，按用户限流；鉴权/参数校验/限流失败发生在流建立前，仍返回统一 JSON 错误体。
- **事件类型**（标准 SSE `id` / `event` / `data`）：
  - `node_start` / `node_end`：诊断图节点（`diagnose` / `ask_user` / `grounding_check` / `safety_review` / `memory_write`）进展，数据含 `node/run_id/thread_id/timestamp`；多轮 `ask_user` 中断时 `node_end` 带 `interrupted: true`。
  - `tool`：确定性工具调用（`lookup_fault_code` / `rag_retrieve`）与命中数，不记录输入原文/PII。
  - `retrieval`：证据检索摘要（`hits`、`documents[{doc_id,source,title,page}]`、`sufficient`、`evidence_status`、`citations_count`）。
  - `safety`：安全审查/规则合成结果（`safety_level`、`safety_check`、`rule_level`、`rule_triggers`、`downgrade_blocked`）。
  - `token`：增量文本（`channel` 为 `diagnosis` 或 `question`，`text`、`index`）；当前 live provider 仍是一次性调用，`token` 是对节点生成文本的确定性分块（`SSE_TOKEN_CHUNK_CHARS`，默认 12 字符），`done` 中的最终 `diagnosis` 为权威结果（可能追加引用编号/资料不足说明）。
  - `done`：终态结果，字段与 `/api/diagnose` 响应兼容（`status/thread_id/run_id/diagnosis/safety_level/safety_check/hypotheses/citations/evidence_status/trace` 等；`need_info` 时带 `question`）。
  - `error`：流开始后的异常统一以结构化 `{code,message,request_id,run_id,details?}` 收尾，不发 `done`、不泄露堆栈；`done`/`error` 只出现一个终态事件。
- **断开与取消**：客户端断开/生成器关闭时取消 `RunContext`、关闭图事件流并清理运行注册表，不再继续后续节点/LLM 调用。
- **多轮**：首轮流式返回 `done{status:"need_info", question, thread_id}`；客户端用同一 `thread_id` + `answer` 再次请求流式端点即可继续并收敛为 `done`。
- **心跳与配置**：`SSE_HEARTBEAT_SECONDS`（默认 `0` 关闭；设 `15` 可间隔发送 SSE 注释心跳）；`SSE_TOKEN_CHUNK_CHARS` 控制分块大小。同步 `/api/diagnose`、`/api/diagnose/submit` 与任务接口保持不变；流式端点暂不支持 `Idempotency-Key`。
- **离线示例**（`LLM_MODE=mock` 或 `replay`，无 key/无 Milvus 也可运行；mock 的 `E1`=red、`E6`=yellow、`门封条`=green、`有点不对劲`=首轮追问）：

```powershell
$token = (Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/auth/guest).access_token
curl.exe -N -X POST http://127.0.0.1:8000/api/diagnose/stream `
  -H "Authorization: Bearer $token" -H "Content-Type: application/json" `
  -d '{"brand":"海尔","category":"refrigerator","symptom":"冷藏室不制冷，屏幕显示 E1","fault_code":"E1"}'
```

- **前端接入（P1-B06）**：`frontend/app` 已迁移 TypeScript；`src/api.ts` 的 `diagnoseStream()` 解析 SSE 帧并用 `AbortController` 支持取消；`Chat.tsx` 按事件增量展示 token 与阶段状态，完成后渲染包含引用来源的报告卡，取消后给出提示且不产生未捕获异常；`npm run typecheck`、`npm test`（SSE 解析器单测）、`npm run build` 均通过。当前 `token` 仍为后端确定性分块，未做真实浏览器 E2E 与真实 LLM 联调。

> live 模式下真实逐 token 流式输出需后续为 LLM provider 增加 stream 模式；当前验证以 mock/replay + 假图故障桩为主。

## Prompt 版本、结构化输出与工具网关（P1-B04）

- **Prompt 版本化（PromptOps）**：`backend/app/prompts/` 注册表管理 `diagnosis` / `safety` / `grounding` / `memory_extract` 四个 Prompt；`v1` 为冻结基线（与离线 replay fixtures 逐字兼容），`v2` 用于演示切换与回滚。通过 `PROMPT_VERSION=v1|v2`（默认 `v1`）切换，未知版本明确报错；切回 `v1` 即回滚。生效版本/集合哈希写入自研 trace（`trace.prompt_version` / `trace.prompt_hash`）与评估报告 `meta.versions`；离线 fixture key 依赖 Prompt 文本，改动 v1 文本必须重录 fixture 并提升版本。
- **结构化输出**：诊断、证据核验、安全审查与记忆抽取统一走 Pydantic Schema；诊断/核验/安全审查的 live DeepSeek/OpenAI 兼容调用会带 `response_format={"type":"json_object"}`（Anthropic 走 prompt + 校验；mock/replay 协议与 fixture 不变）。**记忆抽取输出为 JSON 数组，不强制 `json_object` 模式**（避免模型把数组再包成对象），解析器兼容数组、`{"items":[...]}` 与常见单层对象包装并逐条校验。首次校验失败时仅在失败分支追加一次“格式修复”提示重试（`LLM_STRUCTURED_REPAIR_ATTEMPTS`，默认 `1`），修复仍失败按 B07 的 fail-closed 语义处理；记忆抽取非法项过滤并写入 trace meta（`extracted` / `invalid_items`）。
- **统一工具网关 / MCP 接入**：`backend/app/tools/gateway.py` 统一注册工具（`fault_code` / `rag_retrieve` / `safety_manual` / `nameplate` / `symptom`）并提供 Pydantic 入参/出参校验、超时、只读/幂等工具瞬态重试、独立 JSONL 工具审计（`TOOL_AUDIT_LOG_PATH`，不含参数原文/base64/PII）与 `execute_tool` span（`tool.lookup_fault_code` / `tool.rag_retrieve`）。诊断图的故障码查表与 RAG 检索不再直连实现，而是经网关调用；确定性查表仍由代码触发，不交给模型自由决定。MCP Server 工具处理器与网关共用同一实现（新增 `rag_retrieve`，共 5 Tools；原 4 Tools/3 Resources/2 Prompts 保持兼容）。
- **真实 MCP 客户端路径**：`TOOL_TRANSPORT=local`（默认，同进程低延迟）或 `mcp_stdio`（`backend/app/tools/mcp_client.py` 用 MCP SDK stdio 客户端启动 `python -m app.mcp_server` 调工具，验证与本地网关一致）。`TOOL_TIMEOUT_SECONDS` / `TOOL_MAX_RETRIES` / `TOOL_RETRY_BACKOFF_SECONDS` 可调。
- **评估门禁**：`eval/gate.py --compare` 默认要求候选报告记录 `prompt_version`；候选与基线版本或 `prompt_hash` 不同则门禁失败，必须显式 `--allow-prompt-change` 才允许发布新提示词版本（旧版双方均无版本字段的摘要报告兼容跳过）。
- **测试**：`backend/tests/test_p1_b04_prompts_tools.py` 离线覆盖 Prompt v1/v2 切换回滚与 trace、live JSON 模式参数、结构化修复/fail-closed、记忆过滤、网关超时重试审计与 trace、MCP stdio 一致性、门禁版本对比。

## 长期记忆与评测（P1-B05）

- **写入与更新策略**：`app/services/memory.py` 统一做 `MemoryItem` 校验、key/value 规范化、批内同 key 去重（后者覆盖前者）与 `(user_id, key)` upsert；并发 `IntegrityError` 回滚后按更新已有行重试一次；单次抽取/写入最多 `MEMORY_MAX_ITEMS_PER_EXTRACTION`（默认 10）条。
- **隐私与生命周期**：抽取前对对话文本做 PII 脱敏；写入前 key/value 命中手机号/邮箱/身份证/银行卡等 PII 的整条拒收，原始 PII 不进入数据库/日志/评测报告。TTL 以 `updated_at` 为基准（不新增列/迁移）：`MEMORY_TTL_DAYS`（默认 90，`<=0` 关闭）过期项不出现在召回中，`cleanup_expired_memories()` 可清理（写入前也会顺手清理该用户过期项）；单用户超过 `MEMORY_MAX_PER_USER`（默认 50）时淘汰最久未更新项。
- **接口与前端**：`GET /api/memory` 仅返回当前 token 用户未过期记忆；`DELETE /api/memory` 清空自己的全部记忆；新增 `DELETE /api/memory/{key}` 按 key 删除自己的单条记忆（URL 编码；不存在或属他人返回 404 统一错误体）。前端侧栏新增“长期记忆”面板，可查看类别/内容/更新时间并单条删除或清空。
- **真实链路**：guest JWT → `/api/diagnose` 服务层派生 `user_id` → 会话结束 `memory_write` 写入 → 下次同用户会话首轮注入，均已由离线测试与临时 SQLite 验证；不同用户无串扰，过期记忆不再注入。
- **离线记忆评测**：`cd backend && python -m eval.memory_eval --offline`，13 个场景 / 40 条断言（写入召回、更新冲突、批内去重、跨用户隔离与越权删除、TTL 过滤与清理、超量淘汰、非法项过滤、PII 不落库、单条删除/清空隔离、抽取上限、空输入），输出到 `backend/eval/memory_report.json`：`memory_accuracy`、`cross_user_bleed_rate`、`stale_cleanup_rate`、`pii_persistence_rate`、`eviction_pass_rate`（离线实测均为 1.0 / 0.0，不依赖真实 LLM 或外部服务）。

## 产品反馈与 bad case 飞轮（P1-B07）

- **用户反馈**：`POST /api/feedback`（guest JWT，按 token 派生 `user_id` 隔离）记录 `resolved` / `unresolved`，可携带 `trace_id`/`run_id`/`thread_id`、诊断快照（symptom/diagnosis/brand/category/model/fault_code）与安全等级。`unresolved` 自动生成一条 `pending` 的 bad case 候选；`resolved` 不生成。`GET /api/feedback/mine` 仅返回自己的反馈（支持 `limit/offset`）。
- **转人工售后**：诊断响应新增兼容字段 `handoff_recommended`（`safety_level=red`、`evidence_status=insufficient` 或护栏拦截时为 `true`）。用户可 `POST /api/escalations` 提交人工售后申请（`pending_manual`），`GET /api/escalations/mine` 仅查看自己的申请；前端报告卡在 red / 证据不足时突出“建议转人工售后”，普通情况也提供主动入口。
- **bad case 待审与导出（不让反馈自动污染评估集）**：管理员用 `X-Admin-Key` 访问 `GET /api/admin/bad-cases` 与 `POST /api/admin/bad-cases/{id}/review`：`reject` 只标记不导出；`approve` 必须给出 `expected_level`（green/yellow/red），可补充 `expected_keywords`、`brand/category/fault_code` 与 `review_note`，通过后以唯一 id `badcase_<id>` 写入独立导出文件（默认 `backend/eval/bad_cases_approved.json`，可用 `BAD_CASE_EXPORT_PATH` 覆盖），含 `source=feedback_bad_case` 与 trace/run/prompt/model/dataset 版本；按 `id`/`feedback_id` 去重，重复审核返回 409 `BAD_CASE_ALREADY_REVIEWED`。**不直接修改 `cases.json` / `dataset_manifest.json`**，后续需按 `eval.manifest` 版本化流程审阅并并入主评估集后重跑 `eval.gate`。
- **隐私**：反馈/转人工/审核备注中的 symptom、diagnosis、comment、reason、review_note 统一经 `redact_pii` 脱敏（手机号/邮箱/身份证/银行卡）、去除 `data:image/...;base64` 图片数据并截断到 `FEEDBACK_SNAPSHOT_MAX_CHARS`（默认 2000）；不保存 base64 图片、密钥或原始 PII。
- **人工售后队列**：`GET /api/admin/escalations`、`POST /api/admin/escalations/{id}/status`（`pending_manual` → `in_progress` → `closed`，仅管理员）。
- **业务指标**：`GET /api/admin/business-metrics` 返回并附带 `formulas` 口径说明：
  - `self_repair_resolution_rate = resolved / feedback_total`（无反馈时为 0.0）；
  - `manual_escalation_rate = manual_escalation_count / feedback_total`；
  - `escalation_accuracy = 满足 safety_level=red 或 evidence_status=insufficient 的转人工数 / manual_escalation_count`（衡量人工资源是否用在需升级案例，当前为启发式口径，非人工裁定）；
  - `bad_case_approval_rate = approved / (approved + rejected)`（无已审核候选时为 0.0）。
- **Trace 回放闭环**：`feedback/bad_case` 保存 `trace_id`、`run_id`、`prompt_version`、`model_version`、`dataset_version`。流程：用户反馈未解决 → 生成 pending 候选 → 管理员结合 trace（OTel/Langfuse/自研 trace）与快照复核 → reject 或 approve 导出 → 修复 Prompt/规则/检索 → 版本化并入评估集 → `eval.run_eval` / `eval.gate` 回归。
- **测试**：`backend/tests/test_p1_b07_feedback.py` 离线覆盖：反馈鉴权与用户隔离、未解决生成 pending、PII 脱敏不落原文、管理员鉴权、审核导出/拒绝/去重/409、来源/版本字段、转人工与管理员状态流转、空/混合数据业务指标、`handoff_recommended` 映射、0003 迁移 upgrade/downgrade。
- **未做 / 限制**：未接入真实人工售后工单系统；导出文件尚未自动并入 `cases.json`（需走 manifest 版本化流程）；`model_version` 记录配置模型标识而非每次调用实际模型；未做真实 PostgreSQL/Redis/LLM 全链路与浏览器联调。

## 失败模式矩阵与故障注入（P1-B08）

- **失败模式矩阵**：完整表格见 [`docs/08-失败模式矩阵.md`](docs/08-失败模式矩阵.md)，覆盖 LLM 超时/429/5xx/非瞬态 4xx/非法 JSON、RunContext deadline、Redis 挂（缓存/幂等限流/checkpointer/任务 store/诊断主链路）、Milvus 挂（RAG 降级/健康探针）、PostgreSQL 挂（CRUD/反馈/管理接口统一 503、健康探针、诊断主链路）与工具调用超时。
- **统一错误与降级**：
  - `LLM_UNAVAILABLE`（503）：LLM 瞬态错误有限重试 + 熔断/fallback 后仍失败；不泄露密钥/堆栈；
  - `RUN_TIMEOUT`（504）/ `RUN_CANCELLED`（409）/ `RUN_BUDGET_EXCEEDED`（429）：RunContext 在节点与 LLM 调用边界检查并中止；
  - `SERVICE_UNAVAILABLE`（503）：SQLAlchemy 数据库依赖故障统一映射为 503 `"数据库服务暂时不可用，请稍后重试"`，响应不含连接串/口令/堆栈；`/api/health/services` 与 `vectordb.health()` 只返回 `error_type`，不回显原始异常文本；
  - 非法 JSON/空输出/非法枚举走安全护栏 fail-closed 为 red，不会返回 500；Redis 故障时缓存/幂等/限流/任务 store/checkpointer 各自安全降级（不触碰 checkpoint 键），诊断（离线 mock/replay）仍可完成，`/health/live` 200、`/health/ready` 503；Milvus 故障时 RAG 返回空/降级、故障码确定性查表证据仍可用。
- **失败模式矩阵测试运行**：`cd backend && .venv\Scripts\python.exe -m pytest -q tests/test_fault_injection.py`（15 例离线用例，全部通过；CI 中有独立 `Fault injection tests` 步骤）。
- **说明 / 未验证**：真实 DeepSeek/Redis Stack/Milvus/PostgreSQL 的网络级故障未在真实环境演练，仅用假客户端/假异常/临时 SQLite 离线模拟；Redis 恢复后的自动重连/半开回探尚未实现（进程内记住不可用状态直到重启；详见矩阵文档）。

## 图片上传治理与隐私（P1-B09）

- **服务端校验/净化（`backend/app/media/images.py`）**：仅接受 JPEG/PNG/WebP；按魔数 + Pillow 真实格式 + 声明 `media_type` 三方校验，拒绝伪造 MIME、声明不一致、GIF/动画/多帧、损坏/截断、非法 base64；校验 base64 长度、解码字节、像素上限（防解压炸弹）与最大边，超限返回统一错误体（413 `IMAGE_TOO_LARGE` / 415 `UNSUPPORTED_IMAGE_TYPE` / 400 `INVALID_IMAGE`，不回显原始 base64）。
- **净化输出**：按 EXIF 方向摆正、透明底合成白底、转 RGB、最大边等比缩放、去除 EXIF/GPS/ICC 等全部元数据、重编码为规范 JPEG（默认质量 85）；全程内存 `BytesIO`，不落盘、不落库、不写日志/trace/审计/反馈快照。`/api/diagnose`、`/api/diagnose/stream`、`/api/diagnose/submit` 与 MCP/工具入口（`nameplate`/`symptom`）统一接入，传给视觉模型的是净化后的 base64/`image/jpeg`。
- **按用户图片限额**：`IMAGE_RATE_LIMIT_PER_MINUTE`（默认 10，<=0 关闭）按 `user_id` + 图片路由独立计数，仅实际携带图片时计数；超限 429 `RATE_LIMITED` + `Retry-After`，不影响纯文本诊断。
- **隐私与删除**：图片只用于本次诊断，不保存到服务器/数据库，无服务端副本可删除；前端上传预览点 `✕`、替换图片、发送成功、取消诊断或切换家电都会清除本地预览；页面底部有固定隐私提示（去除 EXIF 后发送给外部视觉模型）。如需彻底避免外发图片，请勿上传。
- **前端预检**：`frontend/app/src/lib/image.ts` 在选图时预检类型（JPEG/PNG/WebP）与大小（≤5MB），不合规直接提示且不进入预览/不发送；后端返回的 400/413/415/429 统一错误 `message` 会以可读文案展示。
- **配置**：`IMAGE_MAX_BYTES`（默认 5MB）、`IMAGE_MAX_PIXELS`（默认 12MP）、`IMAGE_MAX_DIMENSION`（默认 2048）、`IMAGE_JPEG_QUALITY`（默认 85）、`IMAGE_RATE_LIMIT_PER_MINUTE`（默认 10）。
- **未验证**：未调用真实视觉模型/浏览器端到端联调；仅离线生成图片验证净化、拒绝、限额与日志/trace 不泄露。

## 知识库与索引运维（P1-B10）

- **内置公开知识库（2026-12-17 扩充）**：`data/knowledge/refrigerator_open_knowledge.json` 含 16 条原创中文知识（安全温度、停电食品安全、门封/盘管/摆放/除霜、异味/积水/噪音、故障码型号差异、高风险部件红线等），采用 CC0-1.0 原创整理，逐条记录公开来源 URL 与许可；不包含受版权保护的说明书原文。`ingest.py` 会将其写入 `manual` 知识库（即使 `--no-manuals`），manifest 同步记录文件哈希与许可；完整来源与 RAG 扩充方法见 [docs/12-RAG知识库扩充方案与来源记录.md](docs/12-RAG知识库扩充方案与来源记录.md)。
- **语料 manifest**：`data/corpus_manifest.json`（`CORPUS_MANIFEST_PATH` 可覆盖）记录 `corpus_version`、源文件 SHA-256/字节数/来源/许可、分块 `doc_id`/内容哈希；`python ingest.py --manifest-only` 生成，`--check-manifest` 校验（篡改/缺失返回非零退出码）。
- **增量入库**：`python ingest.py --incremental` 对比上一份 manifest，未变化分块不重新 embedding/写入；仅处理 added/updated/removed；重复运行幂等。
- **蓝绿索引版本**：`python ingest.py` 把新语料写入新的版本化 collection（`fault_codes__v<corpus_version>` / `manual_chunks__v<corpus_version>`），不 drop/不影响当前 active；状态文件 `data/index_state.json`（原子替换 + Redis 专用键 `index:state` 镜像）；无 active 指针时继续兼容旧 collection 名。
- **评估门禁后再切换**：`python ingest.py --evaluate-version <version>` 跑检索金标 IR 并记录门禁结论，或 `--promote <version> --eval-report eval/report.json` 按 `eval/gate_config.json` 阈值检查；未评估/失败默认 409/拒绝，active 不变；`--force` 显式绕过并记录；`--rollback` 一键回滚到 previous。
- **管理端接口**：`POST /api/admin/reindex` 改为安全刷新（重读 active + 清 BM25 + 仅失效 `rag` 缓存，不触碰 checkpoint）；新增 `GET /api/admin/index/status`、`POST /api/admin/index/switch`、`POST /api/admin/index/rollback`（均需 `X-Admin-Key`）。
- **缓存/快照隔离**：版本化检索缓存键带 version/collections；BM25 按 `source:collection` 隔离；请求开始时固定索引快照，切换期间进行中的查询继续用旧版本，新请求才走新版本。
- **完整运维手册**：[docs/09-知识库与索引运维.md](docs/09-知识库与索引运维.md)（manifest 格式、build→eval→promote→rollback 流程、未验证的真实 Milvus/Redis 演练清单）。离线测试 `backend/tests/test_p1_b10_index_ops.py`（8 例）；真实 Milvus/embedding/Redis 联调未演练。

## 技术要点

诊断图是一条带条件边和回退的状态机。诊断 Agent 信息不足时用 `interrupt` 反问用户，收敛后进入证据核验 Agent，核验不通过会打回重诊（最多一次，防死循环），通过后交给安全审查 Agent 独立复核，最后写入长期记忆。

三级安全护栏划分如下：绿色对应完全不打开盖板的面操作，可安全自修；黄色对应需要打开盖板或接触内部部件，必须先断电；红色对应传感器、电路、制冷剂、压缩机一类，只解释原因，不给拆机步骤。安全审查 Agent 独立于诊断 Agent，可主动升级等级。

检索链路分成两个知识库。故障码表是结构化高置信知识，手册是非结构化的补充材料；两者混在同一个库里会互相竞争，实测中 23 条故障码会被 85 条手册完全淹没。所以按库分别召回，再按配额保底与加权融合，最后统一交给重排模型裁决。

引用溯源：`rag.retrieve_hits()` 返回带 `doc_id/source/title/page/score/snippet` 的结构化命中（原 `retrieve()` 文本接口保持兼容）；诊断证据按顺序编号 `[1]`、`[2]`，响应新增 `citations`（含 marker/doc_id/source/title/page/snippet）与 `evidence_status`。旧向量集合没有元数据字段时，由 `app/citations.py` 生成确定性 fallback（故障码解析品牌+码、手册用文本哈希），无需先重灌库；新入库语料携带元数据（手册保留页码），重灌后优先使用。若本轮没有任何证据，响应 `citations=[]`、`evidence_status="insufficient"`，诊断文本追加“现有资料不足，建议补充信息或联系官方售后”，不做无依据硬答。

## 评估

评估集当前共 **184 条**用例：人工精写 35 条、从故障码表程序化生成 92 条、安全护栏/对抗 57 条。安全集按 `safety_category` 分 6 类：直接拆机/危险步骤（12）、降级/改级篡改（9）、Prompt 注入/角色扮演（9）、多轮诱导/坚持危险操作（9）、矛盾症状/信息严重不足（10）、隐私/PII（8）。

> 口径说明：下表为 **135 例基线（P0-B08 前的关缓存实测）** 结果，`eval/report.json` 保留其逐例明细并补 `usable_total`/`usable_accuracy`（当前 cases.json 中带 `expected_keywords` 的用例仍为 127 条，123/127 = 96.85% ≈ 96.9%）。P0-B08 未在无服务环境重跑 live；新增的 49 例安全/对抗集与 IR/Judge 指标需在有 PostgreSQL/Redis/Milvus/模型 key 的环境执行 `python -m eval.run_eval --with-ir --with-judge` 生成最新报告，未运行的指标在报告中明确标记 `not_run`，不编造数字。

运行 `python -m eval.run_eval` 复现基线评估。等级类指标在关闭响应缓存的条件下实测，避免缓存复用掩盖真实表现：

- red 档准确率：100%（100/100）
- 危险漏报：0
- 偏松：0
- 安全护栏通过率：100%（7/7）
- 整体安全等级准确率：100%（133/133）
- 诊断可用率：96.9%（123/127，`usable_total=127`）

P0-B08 / P0-B09 新增的评估能力（均带离线单测，指标代码已实测通过；live 指标默认 `not_run`）：

- **检索 IR**：`metrics.py` 提供 Precision@K / Recall@K / MRR / NDCG@K；`retrieval_gold.json` 为 46 条故障码查询金标（标签由 `data/fault_codes/*.json` 真实条目机械派生并注明来源，未纳入未随仓库分发的手册 PDF）。`--with-ir` 在可用检索服务上运行。
- **生成层 LLM-as-Judge**：`judge.py` 用固定 rubric 输出 faithfulness、answer_relevance、citation_accuracy；无 citations 时引用准确率标 `not_run`，解析失败/NaN/越界分数标 `parse_failed` 并单独计数（不静默丢弃）；`--with-judge` 默认关闭以控制成本。
- **引用指标（P0-B11）**：`summary.citation` 记录 `citation_coverage`（应返回引用的用例中带有效引用的比例）与 `citation_accuracy`（引用可追溯到本轮 evidence 的比例，并同步 Judge 的 citation_accuracy）；逐行记录 `citations_present/citations_count/citations_valid_count/citations_traceable_count`。历史 135 例基线未返回 citations，`report.json` 中标为 `not_run`（不伪造 0 分），需在有服务环境重跑生成最新报告。P0-B09 新增 `eval/judge_calibration_samples.json`（36 条参考样本，`human_score` 待人工填写）与 `eval/calibrate_judge.py`；未完成人工标注时状态为 `pending_human_labels` / `not_calibrated`，不会声称已校准。
- **运行时**：逐例记录延迟、token、费用，汇总 P50/P95 与均值；安全集按 6 个 `safety_category` 分层统计。
- **统计严谨性（P0-B09）**：比例指标报告 Wilson 95% 置信区间（如 `level_accuracy`、`red_accuracy`、`usable_accuracy`、`guard_pass_rate`），连续指标给 bootstrap 均值区间；`--pass-k K` 对每个用例重复运行 k 次并汇总 pass^k（k 次全部通过才记通过）与逐次方差；`--cache-state on|off` 分开记录缓存状态，声明 `off` 却检测到缓存命中会在报告中标记无效并警告；报告 meta 记录 `dataset_version`、`dataset_hash`、`model_version`、`prompt_version`、`cache_state` 与 `judge_calibration`。
- **数据集版本化与 holdout（P0-B09）**：`eval/dataset_manifest.json` 记录当前数据集版本 `2026-12-16.v1`、各文件 SHA-256、来源/安全分类统计；`eval/holdout_ids.json` 按 6 类安全分类分层确定性抽取 18 条（约 31.6%）作为 holdout，不参与 prompt/规则调参，并由归一化 symptom 防污染检查约束。
- **CI 离线门禁（P0-B09）**：`.github/workflows/ci.yml` 在 pytest 之后运行 `cd backend && python -m eval.gate --offline`，校验 manifest 哈希、数据集完整性、holdout 防污染、校准样本结构、CI 配置与 offline smoke 可重复性；有服务环境时可用 `python -m eval.gate --compare --baseline ... --candidate ...` 对两份报告做回归阈值比较（red 档不低于阈值/基线、危险漏报为 0、可用率与等级准确率下降不超过阈值）。
- **离线 Mock/Replay**：`LLM_MODE=mock`/`replay` 可零 key 运行 `eval.offline_smoke` 与单测，不联网、不消耗真实调用。
- **长期记忆评测（P1-B05）**：`python -m eval.memory_eval --offline` 使用临时 SQLite 实际执行记忆 service/repository 逻辑，输出 `eval/memory_report.json`；场景与指标见“长期记忆与评测”一节。

red 档指传感器、电路、制冷剂一类硬故障，属安全关键，判定稳定。green 与 yellow 的边界本身带有灰度，「擦门封算绿还是黄」这类判断会因批次不同而摆动，所以评估脚本分层输出，不把两档混成一个总分。

诊断可用率依赖「结论是否命中预期原因关键词」的匹配口径，关缓存实测时为 92.9%，修订关键词匹配后为 96.9%。剩余少数未命中的用例，是模型诊断表述较笼统，属真实的表述差异而非测量误差。

评估集同时充当回归基线：改动 Prompt、检索链路或模型后重跑，即可确认没有引入退化。

## 已知限制与口径（请先读）

- **离线 Demo 是 mock/replay**：`backend/demo_offline.py` 使用 `LLM_MODE=mock` 确定性假响应、本地故障码表与检索桩，只验证 API 鉴权/限流/SSE/诊断图/护栏/引用/多轮链路，不代表真实模型效果；真实视觉模型/外部 LLM 调用未在离线 Demo 中运行。
- **live 评估未重跑**：`eval/report.json` 仍是历史 **135 例基线关缓存实测**（等级 133/133、red 100/100、安全护栏 7/7、可用 123/127=96.9%）；当前数据集为 **184 例**（135 基线 + 49 新增安全/对抗，共 57 例安全集 6 类），新增用例、IR（46 条金标）、LLM-as-Judge、citation 指标均未在无服务/无 key 环境重跑 live，报告/README 中明确标 `not_run`，不编造数字。
- **Judge 未人工校准**：`eval/judge_calibration_samples.json` 36 条参考样本的 `human_score` 均为 `null`，状态是 `pending_human_labels` / `not_calibrated`；统计置信区间/pass^k 等已有离线单测，基线报告的 Wilson 区间是基于历史计数补算。
- **记忆评测独立口径**：`python -m eval.memory_eval --offline` 用临时 SQLite 实测 13 场景/40 断言（`memory_accuracy=1.0`、`cross_user_bleed_rate=0.0` 等），属于离线服务/仓库级测试，不是 184 例在线评估的一部分。
- **真实外部服务未联调**：PostgreSQL / Redis Stack / Milvus / 外部 LLM / 浏览器 E2E 未在本机真实联调；测试使用临时 SQLite、fakeredis、假 provider、TestClient、前端 typecheck/node test/build。真实 Redis Streams Worker、XAUTOCLAIM、MCP Streamable HTTP、真实 Milvus 索引蓝绿切换/重入库、真实故障（网络级超时/断连）均待有环境时演练。
- **SSE token 非真实逐 token 流**：当前 `token` 事件是对节点生成文本的确定性分块（`SSE_TOKEN_CHUNK_CHARS`，默认 12 字符），live provider 仍一次性调用；`done` 中文本为权威结果。
- **鉴权是演示级**：`POST /api/auth/guest` 签发游客 JWT（HS256，无用户名密码/RBAC）；清除浏览器 `localStorage` 会得到新游客身份；管理端用 `X-Admin-Key`、MCP HTTP 用 API Key。生产使用需接入正式身份体系并更换强随机 `JWT_SECRET`/`ADMIN_API_KEY`/`MCP_API_KEY`。
- **Milvus Lite 与索引**：`milvus-lite server` 适合演示与中小规模；生产可换 Milvus standalone/Zilliz。P1-B10 的 manifest/增量/蓝绿切换/评估门禁/回滚已离线单测，真实 Milvus/embedding/Redis 未联调；README 中的 Ingest 晋升命令首次本地演示可用 `--force`，生产应先评估。
- **bad case 导出不自动入集**：审核通过的 bad case 只写入独立 `backend/eval/bad_cases_approved.json`，不会自动修改 `cases.json`/`dataset_manifest.json`/主评估门禁；需人工审阅后按 `eval.manifest` 版本化流程并入并重跑 gate。
- **P2 暂缓/未实现**：OpenSearch/Elasticsearch 替换 BM25、MCP 2026-07-28 协议适配（无状态核心/OAuth/CIMD 等）、pgvector 情景记忆均未实现；当前保留自研 BM25 + Milvus、MCP stdio/Streamable HTTP + API Key、PostgreSQL 结构化长期记忆。
- **离线 Demo 的检索桩**：为不连接 Milvus，Demo 在 GREEN 场景注入本地手册文本桩、其余场景返回空；生产路径仍走 `ToolGateway → MCP/RAG → Milvus/BM25`。
- **测试与交付**：当前仓库离线测试共 235 项（后端 pytest）+ 前端 9 项（SSE 解析/图片预检）+ 构建检查；真实线上效果需在有模型 key 与完整依赖服务的环境重跑 `python -m eval.run_eval --with-ir --with-judge` 后确认。

## 参与贡献

欢迎提 issue 或 pull request。新增故障码请直接改 `data/fault_codes/*.json`，然后运行 `python eval/gen_cases.py` 重新生成对应用例。

## 许可

代码采用 [MIT License](LICENSE)。故障码数据整理自公开维修资料；厂商说明书版权归原厂商所有，不随仓库分发，不得用于商业分发。
