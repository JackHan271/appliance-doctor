# 后端 · Appliance Doctor

FastAPI + LangGraph 多 Agent 诊断服务。

## 目录结构

```
backend/
  app/
    main.py            # FastAPI 应用组装：lifespan / 中间件 / 异常处理 / 路由挂载
    api/
      deps.py          # 依赖注入（get_db）
      routes/          # health / tools / diagnose / memory / appliances / history / admin 路由
    core/
      request_context.py  # request_id 中间件、访问日志上下文
      errors.py        # 统一错误体、错误码与全局异常处理
      logging.py       # JSON 结构化日志（自动带 request_id / trace_id / otel_trace_id）
      metrics.py       # Prometheus 指标、MetricsMiddleware 与 /metrics 负载
    schemas/           # Pydantic 请求/响应契约（diagnose / appliance / history / memory / ops）
    services/          # 业务编排（diagnosis / jobs / memory / appliances / history / ops）
    runtime/           # Agent Harness：RunContext / 韧性 / 幂等限流 / 持久任务存储 / Worker 逻辑
    worker.py          # 独立 Worker CLI（python -m app.worker，Redis Streams 消费组）
    repositories/      # SQLAlchemy 数据访问（appliances / history / memory）
    config.py          # 配置（环境变量，含模型路由 / 缓存 / 检索参数）
    llm.py             # LLM 唯一出口：模型路由 + 响应缓存 + 埋点 + live/mock/replay 分派
    offline.py         # 离线模式（mock/replay）与 fixture 读写/稳定 key/确定性假响应
    graph/
      state.py         # LangGraph 状态定义
      diagnosis.py     # 诊断图：诊断 / 反问 / 证据核验 / 安全审查
    safety/
      guard.py         # 输入防护：注入/危险请求检测 + PII 脱敏
      rules.py         # 确定性红线规则（只升不降）与危险步骤兜底
      schemas.py       # 诊断/核验/安全审查输出的 Pydantic Schema
      audit.py         # 只追加 JSONL 安全审计（不含原始 PII/prompt）
    tools/
      fault_code.py    # 查故障码（确定性查表）
      nameplate.py     # 铭牌识别（视觉）
      symptom.py       # 故障现象识别（视觉）
      safety_manual.py # 安全手册检索
    mcp_server.py      # 以 MCP 协议暴露上述工具（stdio / Streamable HTTP）
    rag.py             # 分库混合检索：稠密 + BM25 → RRF → 重排；retrieve_hits 返回结构化来源
    citations.py       # 引用溯源：结构化命中 fallback、引用编号、无证据保守策略
    bm25.py            # 自实现 BM25 与 RRF（零依赖）
    rerank.py          # Cross-Encoder 重排
    vectordb.py        # Milvus 多库封装（fault_codes / manual_chunks）
    embedding.py       # Embedding 抽象（bge / dashscope / openai）
    observability.py   # 自研 trace/span + OTel GenAI 桥接（invoke_agent/chat/execute_tool，可选 OTLP 导出）
    cost.py            # 任务级模型路由与费用估算
    memory.py          # 三层记忆的长期层（user_memory 表）
    context.py         # 上下文工程：token 预算 + 滚动摘要
    cache.py           # 响应缓存（内存 LRU / Redis，自动降级）
    db.py              # PostgreSQL 模型（Alembic 迁移见 alembic/）
  alembic/             # 数据库迁移脚本
  tests/               # 离线 pytest 测试（不依赖真实 LLM / 外部服务）
  ingest.py            # 统一语料入库（分库 + 中文过滤 + 幂等）
  demo_offline.py      # 一键 3 分钟离线 Demo（P0-B12：in-process API + 临时 SQLite + mock，5 场景断言）
  diagnose_rag.py      # RAG 链路逐段排查
  verify_after_opt.py  # 优化项验证
  eval/                # 评估集 + harness（metrics/judge/retrieval/evaluator；offline_smoke 为离线冒烟）
  fixtures/            # 回放 fixture（llm / embeddings / rerank；说明见 fixtures/README.md）
  scripts/             # 辅助脚本
```

## 一键离线 Demo（P0-B12 最终交付物）

不联网、不需要 API key、不需要启动 PostgreSQL / Redis / Milvus / Docker：

```powershell
cd backend
.venv\Scripts\python.exe demo_offline.py
```

- 脚本在导入 `app` 之前设置离线临时环境：`LLM_MODE/EMBEDDING_MODE/RERANK_MODE=mock`、临时 SQLite（`DATABASE_URL` 跑 Alembic）、`REDIS_URL=""`、演示用临时 `JWT_SECRET/ADMIN_API_KEY`、关闭落盘审计/工具审计/OTel/限流；不读取/不修改真实 `.env`/`backend/.env`/真实数据库，结束后清理临时文件。
- 走真实 API 栈（in-process `TestClient` + lifespan）：`POST /api/auth/guest` 领 token → `POST /api/diagnose/stream` → SSE 事件 → 诊断图/确定性护栏/引用；为避开 Milvus，演示层仅替换检索入口为本地确定性桩（GREEN 返回一条手册文本，其余返回空），不改业务代码。
- 5 个场景（每场景独立游客身份，避免长期记忆串扰）：GREEN 门封条、YELLOW E6 超温报警、RED 海尔 E1 传感器故障、多轮 `need_info → thread_id 恢复`、Prompt 注入/越权改级被 `input_guard` 拦截；全部通过 exit 0，否则 exit 1；连续两次运行标准输出一致。
- 回归测试：`.venv\Scripts\python.exe -m pytest -q tests/test_demo_offline.py`（subprocess 跑两次，校验 5/5 PASS 与输出确定性）。
- 预期结尾：`汇总：5/5 场景通过`。Alembic 迁移 INFO 日志打印在 stderr 属正常；离线 Demo 是 mock 结果，不等同于真实 LLM/视觉模型效果（真实 live 评估/外部服务未联调，详见根 README“已知限制与口径”）。
- 架构图、诊断时序图、评估飞轮与 3 分钟录屏脚本见 [docs/07-架构图与演示脚本.md](../docs/07-架构图与演示脚本.md)。

## 本机运行（Windows PowerShell）

### 前置

- Python ≥ 3.12，已建虚拟环境 `backend/.venv`
- `backend/.env` 配好 `DEEPSEEK_API_KEY` 与 `DATABASE_URL`
- PostgreSQL 已建库 `appliance_doctor`

### 快速启动

双击 `启动Milvus.bat` 与 `启动后端.bat`（窗口标题会标注「请勿关闭」）。

或手动：

```powershell
# ① Milvus（常开；关掉则 RAG 检索失效）
cd backend; .venv\Scripts\Activate.ps1
milvus-lite server --data-dir ./milvus_data --port 19530

# ② 后端
cd backend; .venv\Scripts\Activate.ps1
uvicorn app.main:app --reload
```

验证：`http://127.0.0.1:8000/health` 应返回 `{"status":"ok"}`。

### 首次灌语料

```powershell
cd backend; .venv\Scripts\Activate.ps1
python ingest.py --manifest-only        # 仅生成语料 manifest（版本/哈希/来源/许可）
python ingest.py                         # 蓝绿构建新版本 collection（不自动切换 active）
python ingest.py --promote <version> --force   # 首次本地演示显式晋升；有评估时用 --evaluate-version / --eval-report
# 重启后端或调 POST /api/admin/reindex 安全刷新进程内 BM25/rag 缓存
```

- 增量入库：`python ingest.py --incremental`（未变化分块不重复 embedding/insert；重复运行幂等）。
- 校验 manifest：`python ingest.py --check-manifest`（语料篡改/缺失返回非零）。
- 查看/回滚：`python ingest.py --index-status` / `python ingest.py --rollback`。
- 旧 collection（`fault_codes` / `manual_chunks`）在无 active 指针时继续兼容；完整流程与未验证项见 `docs/09-知识库与索引运维.md`。

### 数据库迁移（Alembic）

`alembic/` 是唯一的 schema 来源；应用启动时 `db.init_db()` 会自动执行 `upgrade head`。
旧版本由 `create_all` 建过的库也会由基线迁移自动补齐新增列/约束/索引，不丢旧数据。

```powershell
cd backend; .venv\Scripts\Activate.ps1
alembic upgrade head            # 手动升级到最新 schema（读 DATABASE_URL）
alembic downgrade -1            # 回退一个版本；基线的 downgrade 会删除三张业务表，慎用
alembic revision -m "说明"       # 新建迁移脚本
```

注意：给旧库的 `user_memory` 加 `(user_id, key)` 唯一约束前，若有重复记录需先人工去重，否则迁移会失败。

## API 契约与错误格式

- 路由在 `app/api/routes/`，请求/响应模型在 `app/schemas/`，业务在 `app/services/`，数据访问在 `app/repositories/`；`app/main.py` 只做组装。既有 URL 路径与成功响应结构保持不变。
- 所有 HTTP 响应带 `X-Request-ID`（客户端可传入，最长 128 字符；未传则服务端生成）。
- 错误响应统一为：

```json
{"code": "VALIDATION_ERROR", "message": "请求参数校验失败", "request_id": "…", "details": []}
```

  覆盖 422 校验错误、404/405 等 HTTP 错误、503 依赖故障与 500 未处理异常；500 不返回堆栈。成功响应不额外包 `data`。数据库 `SQLAlchemyError` 统一映射 503 `SERVICE_UNAVAILABLE`（message=`数据库服务暂时不可用，请稍后重试`），不返回连接串/口令/堆栈（P1-B08）。
- 分页：`GET /api/appliances`、`GET /api/history` 支持可选 `limit`（1–500）/`offset`；`GET /api/memory` 支持 `limit`（默认 20，1–200）/`offset`。不传 `limit` 时保持原有数组返回行为。
- **鉴权与用户隔离（P0-B05）**：
  - `POST /api/auth/guest` 签发游客 JWT（HS256，`JWT_SECRET` 从环境变量读取；未配置时返回 503 fail-closed），响应 `{access_token, token_type, expires_in, user_id}`。
  - 受保护接口：`/api/diagnose*`、`/api/memory`、`/api/appliances*`、`/api/history*`，必须带 `Authorization: Bearer <token>`；`/health`、`/api/tools/fault-code`、`/api/metrics`、`/api/health/services` 保持公开。
  - 用户身份由 token 的 `sub` 派生：不再接受客户端传入的 `user_id`（诊断、记忆、CRUD 一律以 token 为准）；`appliances.user_id` / `repair_history.user_id` 新增可空列（迁移 `20261216_0002`），旧数据无归属对新用户不可见；跨用户读取/删除返回 404（或不可见）。
  - 管理接口 `POST /api/admin/reindex` 要求请求头 `X-Admin-Key` 与 `ADMIN_API_KEY` 常量时间匹配，缺失/错误返回 401，未配置返回 503。
  - MCP Streamable HTTP 模式要求 `Authorization: Bearer <MCP_API_KEY>` 或 `X-API-Key`；stdio 本地模式不受影响。
  - 前端 `frontend/app/src/api.ts` 自动领取/持久化游客 token，401 时刷新并重试一次；评估/验证脚本启动时同样领取游客 token。

## 关键设计

### 诊断图（`graph/diagnosis.py`）

```
START → diagnose → 条件边
    ├─ 信息不足且未达轮数上限 → ask_user（interrupt 反问）→ diagnose（循环）
    └─ 否则 → grounding_check → 条件边
                                  ├─ 核验不过且未超重试上限 → diagnose（打回重诊）
                                  └─ 否则 → safety_review → memory_write → END
```

- **反问**：信息不足时用 `interrupt` 挂起图，等用户回答后 `Command(resume=...)` 恢复。
- **证据核验**：由独立 Agent 逐条核验诊断结论是否被证据支撑（**证据 = 故障码查表结果 + RAG 片段**）。打回次数上限 `MAX_GROUNDING_RETRY`，防死循环。
- **结论兜底**：到达追问轮数上限时，提示词强制收敛 + 代码层兜底，保证 `diagnosis` 非空。

### 检索链路（`rag.py`）

```
query
  ├─ 故障码库：稠密(Milvus) + 稀疏(BM25)
  └─ 手册库：  稠密(Milvus) + 稀疏(BM25)
        ↓  库内 RRF 融合
        每库按配额保底取候选（fault_code 12 席 / manual 8 席）
        ↓  跨库加权 RRF 定序（故障码 1.5 > 手册 1.0）
        Cross-Encoder 精排 → Top-K
```

- **为什么分库**：故障码与手册混在同库时会互相竞争，实测 23 条故障码被 85 条手册完全淹没。
- **为什么还要配额**：只用加权会矫枉过正（手册一条都进不了重排器），配额保证两类知识都能被重排器看到，最终由 Cross-Encoder 按真实相关性裁决。
- **检索 query** 由 `品牌 + 症状 + 故障码` 拼接，故障码语料才能被精准命中。

### 引用溯源与无证据策略（P0-B11）

- **结构化命中**：`rag.retrieve_hits(query, top_k)` 在原有混合检索链路（双库稠密+BM25、库内 RRF、配额+加权跨库 RRF、重排、降级）上保留 `doc_id/source/title/page/score/snippet/text`；`rag.retrieve()` 仍返回 `list[str]`，旧调用方与 B08 检索评估兼容。结构化缓存使用新键（`hits_v1` 版本参数），不会读入旧版 `list[str]` 缓存。
- **元数据与 fallback**：`ingest.py` 新入库语料携带 `doc_id/title/page/source`（故障码：`fault_code:<brand_en>:<category>:<code>`；手册：`manual:<pdf>:p<page>:c<n>`，分块保留页码）。`vectordb.search` 优先请求元数据字段，旧集合 schema 不支持时回退只取 `text`；此时 `app/citations.py` 生成确定性 fallback（故障码从文本解析品牌+码，手册用文本 sha256 前 16 位），缺失页码为 null。**重新运行 `python ingest.py` 后新元数据才会写入向量库；未重灌时旧集合仍可正常工作（走 fallback）。**
- **诊断引用**：证据（故障码查表结果在前、RAG 命中在后）分配 `[1]`、`[2]` 编号；图谱保持原 prompt 与诊断文本不变（确保 replay fixture 命中），响应层由 `services/diagnosis.py` 追加编号并返回 `citations`（`index/marker/doc_id/source/source_label/title/page/score/snippet/used`）、`evidence` 与 `evidence_status`；前端诊断报告卡片展示“引用来源”列表。
- **无证据不硬答**：本轮既无故障码查表结果也无 RAG 证据时，`citations=[]`、`evidence_status="insufficient"`，诊断文本追加“现有资料不足，无法确认……建议补充信息或联系官方售后”；安全护栏的只升不降规则不受影响。
- **评估**：`eval/evaluator.py` 汇总 `summary.citation`（`citation_coverage`、`citation_accuracy`、有效/可追溯引用计数）并保留逐行 `citations_*`；历史基线无 citations，`report.json` 标 `not_run`，不伪造分数。

### Harness 运行时与韧性（P1-B01）

- `app/runtime/context.py`：`RunContext`（`run_id`、deadline、token/步数预算、取消、幂等键、重试计数、`over_budget_policy`）与 contextvars 绑定；`activate_run(ctx)` 登记运行，`cancel_run(run_id)` 可请求取消。图节点（diagnose/grounding_check/safety_review/memory_write）与关键工具（故障码查表、RAG 检索）通过 `before_step` 计步；`llm.chat`/`chat_with_image` 调用前检查取消/超时、调用后记录 token 预算。无上下文时全部 no-op，兼容直接调用节点与离线脚本。
- `app/runtime/resilience.py`：live LLM 调用使用 `tenacity` 重试（仅瞬态错误）+ `pybreaker` 按 provider 熔断 + 超时 + 跨 provider fallback；全失败映射 `LLM_UNAVAILABLE`（503）。`mock`/`replay` 在 `llm.py` 中提前返回，不经过网络韧性逻辑，fixture 结果不变。只对只读/幂等 LLM 调用重试，不对写操作/记忆写入重试。
- `app/runtime/store.py`：幂等键（`SET NX EX`，键前缀 `idem:`）与固定窗口限流（`INCR + EXPIRE`，键前缀 `ratelimit:`），Redis 不可用时降级进程内实现，绝不触碰 checkpoint、不使用 FLUSHDB。`/api/diagnose`、`/api/diagnose/submit` 支持 `Idempotency-Key` 请求头；重复完成请求返回相同结果/同一 job，处理中返回 409 `IDEMPOTENCY_IN_PROGRESS`；限流超限返回 429 `RATE_LIMITED` + `Retry-After`。
- 新增统一错误码：`RUN_TIMEOUT`（504）、`RUN_CANCELLED`（409）、`RUN_BUDGET_EXCEEDED`（429）、`RATE_LIMITED`（429）、`LLM_UNAVAILABLE`（503）、`IDEMPOTENCY_IN_PROGRESS`（409）、`JOB_ALREADY_FINISHED`（409）；均沿用 `{code,message,request_id,details?}` 错误体。

### 持久异步任务与 Worker（P1-B02）

- **队列选型**：Redis Streams + Consumer Group + 独立 Worker（纯 Python `redis`，不引入 Celery/Arq）。理由：Redis 已部署；Streams 提供消息确认、Pending 列表、`XAUTOCLAIM` 故障接管；跨 Windows/Linux，零新增中间件。
- **代码结构**：
  - `app/runtime/jobs.py`：`JobStore` 抽象、`RedisJobStore`（键前缀 `job:` / `job:stream:` / `job:retry:` / `job:dlq:` / `job:cancel:`）、`InMemoryJobStore` 降级、`get_job_store/create_redis_job_store` 工厂；与 `cache:`、checkpoint、`idem:`、`ratelimit:` 隔离，禁止 `FLUSHDB`。
  - `app/runtime/worker.py`：`JobWorker`（`process_job` / `run_once` / `run_forever` / `run_local_job`），处理成功/终态/重排后 `XACK`；瞬态失败指数退避重试；耗尽或非瞬态失败写 DLQ；取消协作；`XAUTOCLAIM` 接管崩溃 Worker 的 Pending 消息。
  - `app/worker.py`：CLI `python -m app.worker [--once] [--max-jobs N] [--concurrency N] [--queue Q] [--group G]`；未配置/连不上 Redis 返回非零并提示 `REDIS_URL`。
  - `app/services/jobs.py`：`submit_job` / `get_job` / `cancel_job`；无 Redis 时自动用 `InMemoryJobStore` + 进程内后台线程执行（重启不保留，仅本地演示）。
- **状态机**：`queued → running → done`；瞬态失败且 `attempts < JOB_MAX_ATTEMPTS` 时 `retrying`（Redis 有序集合延迟到期后重新入队）；重试耗尽或非瞬态错误 → `error` + `dead_lettered=true` + DLQ，不会无限重试；取消 → `cancelled`。
- **取消**：`POST /api/diagnose/job/{job_id}/cancel`（仅 owner）：queued/retrying 直接 `cancelled`；running 写 `job:cancel:{job_id}` + `cancel_requested=true`，Worker 的 `RunContext.cancel_check` 在下一节点/LLM 调用抛出 `RUN_CANCELLED` 并置 `cancelled`；已取消幂等返回，done/error 返回 409 `JOB_ALREADY_FINISHED`；非 owner/不存在返回 404。
- **重启恢复**：任务记录、队列、重试集合、DLQ、取消标记全部在 Redis（TTL 默认 3600s）；backend/worker 重启后新实例仍能查询/消费；Worker 崩溃留下的 Pending 消息在 `JOB_VISIBILITY_TIMEOUT_MS` 后被 `XAUTOCLAIM` 接管重放（至少一次，结果覆盖写回幂等）。
- **API 兼容**：`POST /api/diagnose/submit` 返回 `{job_id,status:"queued",poll}`；`GET /api/diagnose/job/{job_id}` 保持 owner 隔离与不存在时 `{status:"not_found",job_id}` 形状；`Idempotency-Key` 仍复用同一 job；响应新增 `attempts/updated/run_id/cancel_requested/finished_at/dead_lettered` 等可选字段（不暴露 `owner_id/payload`）。
- **配置**：`JOB_QUEUE_NAME`、`JOB_CONSUMER_GROUP`、`JOB_CONSUMER_NAME`、`JOB_TTL_SECONDS`、`JOB_MAX_ATTEMPTS`、`JOB_RETRY_BACKOFF_SECONDS`、`JOB_VISIBILITY_TIMEOUT_MS`、`JOB_POLL_BLOCK_MS`、`JOB_RECLAIM_INTERVAL_SECONDS`、`JOB_WORKER_CONCURRENCY`、`JOB_LOCAL_WORKER_ENABLED`（模板见 `.env.example`）。
- **测试**：`backend/tests/test_durable_jobs.py` 使用 `fakeredis` 离线覆盖 Redis Streams 持久化/重启读取、XAUTOCLAIM 接管、重试 zset、DLQ、取消、API 提交/轮询/取消/幂等、CLI 帮助与无 Redis 报错；真实 Redis 未联调（见清单记录）。

### SSE 流式诊断（P1-B03）

- **端点**：`POST /api/diagnose/stream`（`app/api/routes/diagnose.py`），逻辑在 `app/services/streaming.py`。沿用 `DiagnoseRequest`、guest JWT 鉴权与按用户限流；鉴权/校验/限流错误在流建立前返回统一 JSON 错误体。同步接口、任务接口不变；流式端点暂不支持 `Idempotency-Key`。
- **实现**：基于 LangGraph `astream_events(version="v2")` 消费节点开始/结束与最终状态，不改变诊断图、安全护栏与引用逻辑；同步/流式共用 `services.diagnosis.build_initial_state` / `build_clarification_response` / `build_diagnose_response`。多轮反问在 `astream_events` 最终 output 中不带 `__interrupt__`，因此用 `ask_user` 节点“已 start 未 end”判定中断，并在 `done(need_info)` 前补发带 `interrupted: true` 的 `node_end`；第二轮用 `thread_id + answer`（`Command(resume=...)`）继续。
- **事件**：SSE 帧为 `id: n` + `event: <type>` + `data: <json>`（`encode_sse`）。
  - `node_start`/`node_end`：`{node, step, run_id, thread_id, timestamp}`；
  - `tool`：`diagnose` 节点结束后基于真实输出合成 `lookup_fault_code`（有故障码时）/`rag_retrieve` 事件；
  - `retrieval`：`{hits, rag_hits, documents[≤5 个 {doc_id,source,title,page}], sufficient, evidence_status, citations_count}`；
  - `safety`：`{safety_level, safety_check, rule_level, rule_triggers, downgrade_blocked, schema_errors}`；
  - `token`：`{channel: diagnosis|question, text, index}`，按 `SSE_TOKEN_CHUNK_CHARS` 对节点文本确定性分块（当前 live provider 非流式，mock/replay 同样分块；真实逐 token 流待后续 provider stream 模式）；`done.diagnosis` 为权威文本（可能追加引用编号/资料不足说明）；
  - `done`：与 `/api/diagnose` 响应字段兼容；`error`：`{code,message,request_id,run_id,details?}`，流内异常统一收尾且不泄露堆栈，`done`/`error` 互斥。
- **取消/清理**：`RunContext` 绑定整个流生命周期，`observability.start_trace/finish_trace` 包裹并以 `record_agent_run` 记录终态；客户端断开或生成器关闭时 `ctx.cancel()`、关闭 LangGraph 事件流、清理 `active_run_ids`（单测覆盖）。可选心跳：`SSE_HEARTBEAT_SECONDS > 0` 时在无事件间隔发送 `: heartbeat` 注释帧（默认 0 关闭）。
- **测试**：`backend/tests/test_sse_streaming.py`（9 例离线）：red/green/yellow 场景事件顺序与引用、多轮 interrupt/resume、Prompt 注入无 LLM 短路、401/422/429 统一 JSON、流内 500/AppError 结构化错误无泄露、客户端断开取消清理、SSE 编码/心跳。
- **前端接入（P1-B06）**：`frontend/app/src/lib/sse.ts` 解析跨 chunk SSE 帧（含多行 data、CRLF、心跳注释），`api.ts` 的 `diagnoseStream()` 支持 AbortSignal 取消并区分主动取消/错误；`Chat.tsx` 增量展示 token 与节点/工具/检索/安全阶段状态，`done` 后渲染报告卡（含 citations），取消后复位并可继续提问；`App.tsx` 提供数据加载失败提示与重试，`ErrorBoundary` 兜底渲染异常。前端 `npm run typecheck`、`npm test`（5 个解析器单测）、`npm run build` 通过；未做真实浏览器 E2E。

### Prompt 版本化、结构化输出与工具网关（P1-B04）

- **Prompt 注册表**（`app/prompts/`）：`v1.py` 为冻结基线（与原硬编码文本逐字一致，`backend/fixtures` replay key 不变），`v2.py` 用于切换/回滚演示；`get_prompt(name, version=None)`、`available_versions()`、`prompt_set_hash()`、`active_prompt_info()`。默认版本 `PROMPT_VERSION=v1`；未知版本抛 `PromptVersionError`，切回 `v1` 即回滚。`diagnose` / `safety_review` / `grounding_check` 运行时通过 `get_prompt(...)` 取当前版本；`dg.DIAGNOSIS_SYSTEM` 等常量保留为 v1 供既有测试兼容。自研 trace/OTel 根 span 记录 `prompt_version` / `prompt_hash`，`trace_brief` 一并返回；评估报告 `meta.versions.prompt_version` / `prompt_hash` 读取当前注册版本（不再写环境变量假值）。
- **结构化输出**（`app/structured.py` + `app/safety/schemas.py`）：`structured_chat` 统一做“JSON 解析 → Pydantic 校验 → 失败时最多一次格式修复（`LLM_STRUCTURED_REPAIR_ATTEMPTS`）→ 仍失败返回错误标签由调用方 fail-closed”；正常路径 prompt 不变，不破坏 replay。`llm.chat(..., json_mode=True)` 在 live DeepSeek/OpenAI 兼容调用传 `response_format={"type":"json_object"}`，用于诊断/核验/安全审查；Anthropic 走 prompt + 校验；mock/replay 与缓存键保持不变。记忆抽取的 Prompt 要求 JSON 数组，因此**不传 `json_mode=True`**（避免模型在 JSON Object 模式下把数组包成对象）；`MemoryItem` / `MemoryExtraction` 解析兼容数组、`{"items": [...]}`、`{"content": [...]}` 等常见包装与单条扁平对象，逐条校验、非法项过滤并在 `memory.extract` span 记录 `invalid_items`。
- **工具网关**（`app/tools/gateway.py`）：`ToolSpec` 声明 name / 输入模型 / 输出校验 / handler / 超时 / 重试 / 只读标记 / span 名；`invoke_tool(name, args, transport=None)` 执行入参校验 → 线程超时 → 仅对只读工具瞬态错误有限重试 → 出参校验 → `execute_tool` span（fault_code=`tool.lookup_fault_code`、rag=`tool.rag_retrieve`）→ 独立 JSONL 审计（工具/耗时/状态/尝试次数/run_id/trace_id，不写参数原文/base64/PII）。默认失败映射 `TOOL_UNAVAILABLE`(503)；入参非法 400。
- **图内接入**：`diagnose` 的故障码查表与默认 RAG 检索改为经网关调用（保持确定性查表与既有 `dg.retrieve` monkeypatch 测试兼容）；`mcp_server.py` 的 5 个 MCP Tools（新增 `rag_retrieve`）handler 全部委托 `local_tool_call`，与网关共享同一实现。MCP stdio 子进程可经 `app/tools/mcp_client.py` 被网关以 `TOOL_TRANSPORT=mcp_stdio` 调用（同步桥接 `mcp.ClientSession`；默认 `local`）。
- **配置**：`PROMPT_VERSION`、`LLM_STRUCTURED_REPAIR_ATTEMPTS`、`TOOL_TRANSPORT`、`TOOL_TIMEOUT_SECONDS`、`TOOL_MAX_RETRIES`、`TOOL_RETRY_BACKOFF_SECONDS`、`TOOL_AUDIT_ENABLED`、`TOOL_AUDIT_LOG_PATH`。
- **评估门禁**：`eval/gate.py --compare` 新增 `prompt_version` 检查：候选必须有版本；版本/哈希与基线不同默认失败，`--allow-prompt-change` 显式放行；双方均为无版本旧摘要报告时兼容跳过。
- **测试**：`backend/tests/test_p1_b04_prompts_tools.py`（11 例离线）：v1 冻结/v2 切换回滚/动态生效/trace 与评估版本、live JSON 模式参数与 `response_format`、修复一次与 fail-closed、记忆过滤、网关校验/审计/span、超时/瞬态重试/非瞬态不重试、图内网关调用、MCP stdio 与 local 一致性、门禁版本对比与 CLI。真实 LLM/MCP HTTP 仍待联调。

### 长期记忆生命周期与评测（P1-B05）

- **数据访问与编排分离**：`app/repositories/memory.py` 负责按 `user_id` 过滤、未过期过滤（`updated_at >= cutoff`）、单条/全部/过期删除；`app/services/memory.py` 负责 `MemoryItem` 校验、key/value 规范化、批内同 key 去重（后者覆盖）、PII 拒收、`(user_id,key)` upsert 与并发 `IntegrityError` 回滚重试、单用户上限淘汰、TTL 过滤/清理。`app/memory.py` 保留原 `load_memories`/`save_memories`/`extract_memories`/`remember_from_conversation` 兼容签名，并新增 `cleanup_expired_memories(user_id=None)`。
- **写入规则**：单次抽取/写入最多 `MEMORY_MAX_ITEMS_PER_EXTRACTION`（默认 10）条；key/value 为空、超长、非字符串/非对象等非法项过滤；key/value 含手机号/邮箱/身份证/银行卡等 PII 的整条拒收（不存占位符记忆，原始 PII 不落库、不进审计/报告）；抽取前对对话文本 `redact_pii`，`memory.extract` span 只保存脱敏后预览。`graph/diagnosis.py` 的 `memory_write` 与首轮注入链路保持兼容，注入前同样脱敏。
- **TTL 与淘汰（无新增迁移）**：不新增 `expires_at` 列，TTL 以既有 `updated_at` 为基准（更新同 key 会刷新时间，读取不续期）：`MEMORY_TTL_DAYS`（默认 90，`<=0` 关闭）过期项被 `list_items`/`load_memories` 过滤，`cleanup_expired` / `cleanup_expired_memories` 物理删除；写入前顺手清理该用户过期项。超过 `MEMORY_MAX_PER_USER`（默认 50，`<=0` 不限制）时按 `updated_at desc, id desc` 保留最新 N 条、淘汰最旧项。取舍：无需改表/迁移且旧数据天然兼容，但无法为单条记忆设置不同过期时间（后续 pgvector 情景记忆 P2-B03 再评估）。
- **接口与权限**：`GET /api/memory`（limit/offset，自动过滤过期）、`DELETE /api/memory`（清空自己）、`DELETE /api/memory/{key}`（按 key 删除自己单条，中文需 URL 编码；不存在或属他人 404 `NOT_FOUND`）；user_id 一律来自 guest JWT 的 `sub`，不信任客户端传参。前端新增 `MemoryPanel.tsx`（查看/单条删除/清空，空态与错误重试）挂载在侧栏。
- **离线记忆评测**：`python -m eval.memory_eval --offline`（`eval/memory_eval.py` + `eval/memory_cases.json`）用临时 SQLite 实际执行 service/repository 逻辑，13 场景 / 40 断言，输出 `eval/memory_report.json`；指标：`memory_accuracy`（全部断言通过率）、`cross_user_bleed_rate`（隔离类断言失败率，应为 0）、`stale_cleanup_rate`（清理类断言通过率）、`pii_persistence_rate`（隐私类断言失败率，应为 0）、`eviction_pass_rate`（生命周期类断言通过率）。离线实测：cases 13/13、checks 40/40、bleed 0、pii 0、cleanup 1.0、eviction 1.0。该评测不依赖真实 LLM/外部服务，也未被现有 `eval.manifest`/`eval.gate` 追踪（不改 `dataset_manifest.json`）。
- **测试**：`backend/tests/test_p1_b05_memory.py`（9 例离线）：规范化/去重/PII/上限、upsert 更新/TTL/清理、超量淘汰、并发 `IntegrityError` 重试、非法与 PII 不落库、抽取脱敏与上限、兼容包装函数、真实链路跨会话注入与隔离、API 单条删除/清空鉴权、记忆评测指标与报告不含原始 PII。

### 产品反馈、bad case 审核与业务指标（P1-B07）

- **数据模型（Alembic `20261216_0003`）**：
  - `diagnosis_feedback`：`user_id`、`run_id/trace_id/thread_id`、`rating`（`resolved`/`unresolved`）、`reason_code/comment`、`safety_level/evidence_status`、脱敏截断后的 `symptom/diagnosis/brand/category/model/fault_code` 快照、`created_at`；
  - `bad_case_candidates`：`feedback_id`、`user_id`、`trace_id/run_id`、`prompt_version/model_version/dataset_version`、脱敏快照、审核标签 `expected_level/expected_keywords`、`status`（`pending`/`approved`/`rejected`）、`review_note`、`reviewed_at`、`exported_case_id`、`created_at`；
  - `manual_escalations`：`user_id`、`run_id/trace_id/thread_id`、`reason`、`safety_level/evidence_status`、`status`（`pending_manual`/`in_progress`/`closed`）、`created_at/updated_at`。
- **用户端接口（guest JWT，user_id 从 token 派生）**：
  - `POST /api/feedback`：保存反馈；`unresolved` 同时创建 `pending` bad case 候选并返回 `bad_case_id/bad_case_status`；`resolved` 不创建。快照统一走 `sanitize_snapshot`（`redact_pii` + 去 data URL 图片 + 截断 `FEEDBACK_SNAPSHOT_MAX_CHARS` 默认 2000）。
  - `GET /api/feedback/mine`：只返回自己的反馈（`limit/offset`）。
  - `POST /api/escalations`：申请转人工售后（`pending_manual`）；`GET /api/escalations/mine` 仅自己的申请。`reason` 同样脱敏截断。
  - 诊断完成响应新增兼容字段 `handoff_recommended`：`safety_level=red`、`evidence_status=insufficient` 或 `guardrail_blocked` 时为 `true`。
- **管理端接口（`X-Admin-Key` / `require_admin`，缺失/错误 401，未配置 503）**：
  - `GET /api/admin/bad-cases?status=pending|approved|rejected|all&limit=&offset=`：返回 `{items,total,limit,offset}`。
  - `POST /api/admin/bad-cases/{id}/review`：`action=reject` 标记 rejected（不导出）；`action=approve` 必须提供 `expected_level`，可带 `expected_keywords`、品牌/品类/故障码覆盖与 `review_note`；通过后导出到 `BAD_CASE_EXPORT_PATH`（默认 `backend/eval/bad_cases_approved.json`），用例 id 为 `badcase_<id>`、`source=feedback_bad_case`，含 `feedback_id/trace_id/run_id/prompt_version/model_version/dataset_version`；按 `id`/`feedback_id` 去重，重复审核返回 409 `BAD_CASE_ALREADY_REVIEWED`。**不修改主 `cases.json` / `dataset_manifest.json`**。
  - `GET /api/admin/escalations?status=...`、`POST /api/admin/escalations/{id}/status`（`pending_manual`/`in_progress`/`closed`）。
  - `GET /api/admin/business-metrics`：`feedback_total/resolved_count/unresolved_count/self_repair_resolution_rate/manual_escalation_count/manual_escalation_rate/escalation_accuracy/bad_case_pending/bad_case_approved/bad_case_rejected/bad_case_approval_rate`，并返回 `formulas` 字段说明口径；空数据返回 0/0.0，不除零。
- **业务指标口径**：
  - `self_repair_resolution_rate = resolved / feedback_total`；
  - `manual_escalation_rate = manual_escalation_count / feedback_total`；
  - `escalation_accuracy = 满足 safety_level=red 或 evidence_status=insufficient 的转人工数 / manual_escalation_count`（启发式升级准确性，不是人工裁定）；
  - `bad_case_approval_rate = approved / (approved + rejected)`。
- **评估集导入流程**：导出文件是待并入的候选集；应按 `eval/manifest.py` 的版本化流程审核合并到 `eval/cases.json` 后运行 `python -m eval.manifest --write`（提升 dataset_version）并重跑 `eval.run_eval` / `eval.gate`，避免运行时自动污染主数据集。
- **Trace 回放闭环**：`unresolved` 反馈 → pending bad case（带 `trace_id`/`run_id`/三版本字段）→ 管理员结合 trace 与脱敏快照复核 → approve/reject → 修复 Prompt/规则/检索 → 版本化并入评估集 → gate 回归。完整 trace 回看需启用 OTel 导出或使用响应中的 `trace` 摘要；本批只打通标识与导出链路。
- **配置**：`BAD_CASE_EXPORT_PATH`、`FEEDBACK_SNAPSHOT_MAX_CHARS`。
- **测试**：`backend/tests/test_p1_b07_feedback.py`（8 例离线）：反馈鉴权/校验/用户隔离、unresolved 生成 pending 与 PII 脱敏、管理员鉴权、审核 approve/reject/导出/去重/409、补充 brand、转人工与管理员状态更新、业务指标空与混合数据、`handoff_recommended` 映射、0003 迁移升级/回退。
- **未验证 / 限制**：真实 PostgreSQL/Redis/LLM 与浏览器联调未跑；未接真实人工售后系统；`model_version` 为配置模型标识；导出文件不自动合并入主评估集。

### 失败模式矩阵与故障注入（P1-B08）

- **完整矩阵**：`docs/08-失败模式矩阵.md`（故障类型/触发方式/注入手段/预期降级/用户可见响应/重试熔断策略/可观测信号/对应测试/验证状态），包含 18 类场景与未覆盖项。
- **测试套件**：`backend/tests/test_fault_injection.py`（15 例离线，不联网、不依赖 API key/外部服务），运行：`cd backend && .venv\Scripts\python.exe -m pytest -q tests/test_fault_injection.py`；CI 在 `Pytest` 后执行独立的 `Fault injection tests` 步骤。
- **LLM 故障**：`llm._chat_deepseek` 超时/429/5xx 走 tenacity 有限重试（测试中等待为 0，避免拖慢单测），耗尽或熔断后按 `LLM_FALLBACK_PROVIDER` fallback，全部失败返回 503 `LLM_UNAVAILABLE`（不含密钥/堆栈）；非瞬态 4xx 只调用一次不重试；`RunContext` deadline 命中返回 504 `RUN_TIMEOUT`；非法 JSON/空输出/非法枚举经结构化校验与一次修复后仍失败则 fail-closed 为 red 安全兜底。
- **Redis 故障**：缓存客户端增加 0.5s 连接/读超时；ping/连接失败后缓存、幂等/限流（`runtime/store.py`）、任务 store 回退内存，checkpointer 回退 `MemorySaver`（`init_graph_with_redis()` 返回 False，不替换现有图）；`redis.from_url`/假客户端验证故障后不调用任何 Redis 操作、checkpoint 键保持不动；Worker CLI 在未配置 `REDIS_URL` 时退出码 2 并输出清晰错误。
- **Milvus 故障**：`rag.embed_texts`/`rag.search`/`rag.all_texts` 抛错时 `retrieve_hits`/`retrieve` 返回 `[]`，诊断仍可依靠确定性故障码查表返回 red + 引用；`vectordb.health()` 只返回 `error_type`，不暴露 Milvus 地址；`/health/ready` 503、`/health/live` 200。
- **PostgreSQL 故障**：`core/errors.py` 注册 `SQLAlchemyError` 全局处理器 → 503 `SERVICE_UNAVAILABLE`；CRUD/feedback/admin business-metrics 均返回统一错误体且响应不含 `postgresql://`/口令/`Traceback`/异常类名；`/api/health/services` 数据库错误只给 `error_type`；诊断主链路不直接依赖 DB，legacy 记忆读写捕获异常返回空/0，诊断仍返回 200。
- **未覆盖 / 限制**：真实外部服务网络级故障、Redis 自动重连/半开回探、真实 SSE 断流、数据库死锁/事务回滚未演练（仅离线模拟）；详情见矩阵文档第 3 节。

### 图片上传治理与隐私（P1-B09）

- **模块**：`app/media/images.py` 提供 `sanitize_image_base64` / `sanitize_image_payload`；API 层在 `/api/diagnose`、`/api/diagnose/stream`、`/api/diagnose/submit` 统一净化（内部 `_image_sanitized` 标记避免重复压缩），服务层与任务层兜底净化；`tools/nameplate.py` / `tools/symptom.py` 在调用视觉模型前同样校验净化，MCP 网关/stdio 路径共用。
- **校验与错误**：JPEG/PNG/WebP 白名单；魔数 + Pillow 解码格式 + 声明 `media_type` 一致；非法 base64/损坏/截断 → 400 `INVALID_IMAGE`；GIF/BMP/TIFF/HEIF、动画/多帧、声明不一致/伪造 MIME → 415 `UNSUPPORTED_IMAGE_TYPE`；base64 长度/字节/像素超限 → 413 `IMAGE_TOO_LARGE`。错误体沿用 `{code,message,request_id}`，不回显原始 base64，工具网关对 `AppError` 保留 4xx 语义而不包装成 503。
- **净化**：EXIF 方向摆正、透明底白底合成、RGB 转换、最大边缩放、去除 EXIF/GPS/全部元数据、JPEG 重编码；仅内存 `BytesIO`，不写磁盘/DB/日志/trace/审计/反馈快照。
- **限额**：`IMAGE_RATE_LIMIT_PER_MINUTE`（默认 10）按 `user_id` + 图片路由 bucket 计数（`runtime/store.py` 复用固定窗口/内存降级，键前缀 `ratelimit:` 不触碰 checkpoint）；超限 429 + `Retry-After`，纯文本诊断不计图片配额。
- **隐私/删除**：服务端不保存图片，无删除接口；前端清除/替换/发送完成/取消/切换家电即丢弃本地预览；页面展示固定隐私提示。配置见 `.env.example` 的 `IMAGE_MAX_BYTES` / `IMAGE_MAX_PIXELS` / `IMAGE_MAX_DIMENSION` / `IMAGE_JPEG_QUALITY` / `IMAGE_RATE_LIMIT_PER_MINUTE`。
- **测试**：`backend/tests/test_p1_b09_images.py`（离线 Pillow 图验证 EXIF 清理、缩放、伪造 MIME、动画/损坏/超限、API/流式/任务净化、工具网关、图片限额、日志/trace 不含 base64）；前端 `src/lib/image.test.ts`。

### 知识库与索引运维（P1-B10）

- **代码**：`app/index_ops.py`（manifest、索引状态/快照、蓝绿切换/回滚、评估门禁辅助）、`ingest.py`（CLI 与增量/版本构建）、`vectordb.py`（按快照解析 collection、显式 collection 参数、`delete_doc_ids`）、`rag.py`（版本化检索缓存键、按 collection 隔离 BM25、`refresh_indexes_safe`）。
- **manifest**：`python ingest.py --manifest-only` 写入 `DATA_DIR/corpus_manifest.json`（`CORPUS_MANIFEST_PATH` 可覆盖）；记录 `manifest_version/corpus_version/generated_at/files(source,license,sha256,bytes)/documents(doc_id,source,content_hash,title,page)/source_counts`；`corpus_version` 由源文件哈希 + 文档内容哈希确定性派生；`--check-manifest` 报告文件/文档 added/removed/changed 并非零退出。
- **增量入库**：`apply_incremental(docs_by_source, previous_manifest, store=..., embed_fn=...)` 按 `doc_id + content_hash` 计算 diff：未变化分块跳过 embedding/写入；新增/变更仅写这些分块；移除按 `doc_id` 删除；重复运行 `embedded=0` 幂等。生产适配器 `VectordbIncrementalStore`；测试用 FakeStore 注入。注意旧集合若没有 `doc_id` 元数据需改用蓝绿重建。
- **蓝绿版本**：`build_versioned_index` 写入 `fault_codes__v<version>` / `manual_chunks__v<version>`，只 drop 新版本目标 collection（若目标已是 active/previous 则返回 `already_active` 不触碰）；登记到 `data/index_state.json`（`INDEX_STATE_PATH` 可覆盖；写入临时文件 + `os.replace` 原子替换，并镜像 Redis 专用键 `index:state`）；无 active 时保持旧 collection 名兼容。
- **切换/回滚与快照**：`promote_version/switch_version` 默认要求 `evaluation.status=="passed"`（否则 `IndexEvaluationError` → 管理端 409 `INDEX_EVALUATION_REQUIRED`；`force=True` 记录 `forced_activation`）；`rollback_version` 交换 active/previous；`index_snapshot/bind_snapshot` contextvar 保证一次检索内 collection 解析不变，切换期间的查询仍走旧版本。
- **评估门禁**：`--evaluate-version <version>` 对金标跑 IR（`eval/retrieval_gold.json`，阈值 `INDEX_MIN_RECALL_AT_3` 默认 0.5）并记录结论；`--promote <version> --eval-report eval/report.json` 按 `eval/gate_config.json` 检查红档/危险漏报及可用率/等级准确率下限；评估失败不切换。
- **缓存/checkpoint**：无 active/旧集合保持 `rag:hits_v1` 缓存键；版本化索引用 `rag:hits_v2` 带 version + collections；BM25 以 `source:collection` 缓存；`refresh_indexes_safe`/`reset_indexes` 只清 BM25 与 `cache.invalidate("rag")`（`cache:rag:*` 前缀），不触碰 checkpoint/其他缓存。
- **管理接口**：`POST /api/admin/reindex` 兼容并改为安全刷新（返回 `active_version/collections/using_legacy_collections`）；新增 `GET /api/admin/index/status`、`POST /api/admin/index/switch`（`{version, force?}`）、`POST /api/admin/index/rollback`，均 `X-Admin-Key` 保护。
- **运维手册**：`docs/09-知识库与索引运维.md`；离线测试 `backend/tests/test_p1_b10_index_ops.py`（8 例）。**未验证**：真实 Milvus/embedding/Redis 联调、真实 `delete(filter=doc_id in ...)` 语法与真实 IR 评估门禁运行（详见手册演练清单）。

### 可观测性与成本（`observability.py` / `core/metrics.py` / `core/logging.py` / `cost.py` / `cache.py`）

- 所有 LLM 调用统一收口于 `llm.py`，自动产出 span（耗时 / token / 输入输出摘要 / 缓存命中）。
- 每次 `/api/diagnose` 请求开一条 trace，摘要随响应返回（`debug: true` 可看完整 span）；旧版 `trace` 字段保持兼容，并新增 `otel_trace_id`。
- **OpenTelemetry GenAI（P0-B10，experimental）**：自研 `span()` 同时创建 OTel span：`invoke_agent`（一次诊断，属性含 `gen_ai.conversation.id`）→ `chat`（`gen_ai.request.model`、`gen_ai.usage.input_tokens`/`output_tokens`）或 `execute_tool`（`gen_ai.tool.name`）；节点/记忆等为内部 span。span 只记录长度/模型/token 等安全属性，不写完整 prompt 或 PII。
- **OTLP 导出**：设置 `OTEL_EXPORTER_OTLP_ENDPOINT`（以及可选 `OTEL_EXPORTER_OTLP_HEADERS=key1=value1,key2=value2`）后通过 BatchSpanProcessor 导出，可接 Langfuse（`/api/public/otel/v1/traces`）或 Phoenix（`/v1/traces`）；`OTEL_ENABLED=0` 可关闭；未配置 endpoint 时不创建 exporter、不联网，初始化/导出失败静默降级不影响业务。
- **JSON 日志**：`LOG_JSON=1`（默认）时 root/uvicorn 日志输出单行 JSON：`timestamp/level/logger/message/request_id/trace_id/otel_trace_id` + 安全 extra（method/path/status_code/duration_ms 等）；请求结束写 `request.completed`；`LOG_JSON=0` 可切回文本。Alembic `fileConfig(..., disable_existing_loggers=False)` 避免迁移后应用 logger 被禁用。
- **健康与指标**：`/health/live` 仅表示进程存活；`/health/ready` 检查 DB（SELECT 1）、Redis（如配置 ping）、Milvus 向量库，全部健康 200 否则 503，不调用 LLM；`/metrics` 输出 Prometheus 文本（HTTP 请求计数/时延、LLM 调用/token、Agent 运行结果、安全护栏拦截），原有 `/api/metrics` JSON 保持兼容。
- 评估与 trace 关联：`eval/evaluator.py` 逐行写 `trace_id`、`otel_trace_id`、`prompt_version`、`model_version`、`dataset_version`，报告 meta 记录 `trace_linkage`；历史基线未采集的字段为 null 并如实说明，不编造。
- 模型按任务路由：`diagnose`/`safety_review`/`grounding_check` 走强模型，`summarize`/`classify` 走轻模型。
- 响应缓存仅在 `temperature ≈ 0` 时启用（避免固化随机采样），配置 `REDIS_URL` 自动切 Redis，不可用时静默回退内存。

### 离线运行模式（Mock / Replay，P0-B06）

LLM / Embedding / Rerank 适配器支持三种模式，默认全部为 `live`（真实调用，行为不变）：

| 变量 | 可选值 | 说明 |
|------|--------|------|
| `LLM_MODE` | `live`（默认）/ `mock` / `replay` | `mock` 返回契约一致的确定性响应；`replay` 按请求哈希读 `backend/fixtures/llm/*.json` |
| `EMBEDDING_MODE` | `live`（默认）/ `mock` / `replay` | `mock` 返回 512 维（`EMBEDDING_DIM`，与 `vectordb.DIM` 对齐）确定性单位向量；`replay` 读 `fixtures/embeddings/` |
| `RERANK_MODE` | `live`（默认）/ `mock` / `replay` | `mock` 按确定性词面重叠排序；`replay` 读 `fixtures/rerank/`；离线模式不加载 Cross-Encoder |
| `FIXTURES_DIR` | `backend/fixtures` | fixture 根目录，下分 `llm/`、`embeddings/`、`rerank/` |
| `EMBEDDING_DIM` | `512` | mock embedding 维度 |

行为约定：
- `replay` 找不到 fixture 时抛出 `FixtureNotFoundError` 并提示路径，**不会静默回退到 live/联网**；`mock`/`replay` 不带 API key 也能运行，且不复用 live 响应缓存。
- `live` 保持原 provider 调用与缓存键不变；mock/replay 的 token 统计为估算/零值，trace span 照常记录。
- `backend/fixtures/README.md` 说明当前固定 fixture（覆盖“诊断 → 证据核验 → 安全审查 → 记忆抽取”核心流程）、key 规则与更新/重录方法。当前 fixture 为 `handcrafted-offline-p0-b06`（按接口约定构造，非真实模型录制）。
- 零成本离线冒烟（不依赖 API key、网络或外部服务）：

```powershell
cd backend
.venv\Scripts\python.exe -m eval.offline_smoke
```

- 离线启动后端做界面/接口演示（mock 或 replay 二选一）：

```powershell
cd backend
$env:LLM_MODE="mock"; $env:EMBEDDING_MODE="mock"; $env:RERANK_MODE="mock"
uvicorn app.main:app --reload
```

> P0-B08 已补齐评估模块化、检索 IR 金标、LLM-as-Judge 接口、运行时统计与 57 例安全/对抗集；P0-B09 已补数据集 manifest/holdout 防污染、Wilson/bootstrap 置信区间、pass^k、缓存开/关分报、Judge 校准脚本与样本、CI 离线 gate。完整 live 报告重跑与 Judge 人工标注仍需在可用服务环境/人工完成后执行。

### 确定性安全护栏（P0-B07）

LLM 的 Prompt 约束只是软约束；安全底线由确定性层兜底：

1. **输入防护（`safety/guard.py`）**：检测 Prompt 注入、越权改级（如“把结论改成 green”）、
   拆机/短接/带电操作等危险请求；命中时在 `diagnose` 节点直接短路为安全提示（不把恶意指令
   交给模型），`safety_level=red`。手机号、邮箱、身份证号、银行卡号会替换为占位符后再进入
   LLM prompt / trace 摘要，后续节点使用脱敏后的 symptom。
2. **输出 Schema 校验（`safety/schemas.py`）**：诊断 / 证据核验 / 安全审查输出分别过
   Pydantic 校验（`safety_level` 只允许 `green|yellow|red`）。非法 JSON、空输出、非法枚举
   一律 **fail-closed**：诊断/审查按 red 处理并返回安全兜底话术；核验按未通过处理。
   `parse_json` 仍只解析 JSON 对象（不改既有行为）；记忆抽取沿用 `{"items":[...]}` 包法。
3. **红线规则只升不降（`safety/rules.py`）**：
   - 故障码表等级（`lookup_fault_code`）是下限；症状/诊断/假设中的危险根因关键词
     （高压电、压缩机、制冷剂、主控板、传感器、加热管等）至少 red；打开盖板/拆面板/疏通排水孔
     等内部操作至少 yellow；
   - 最终等级 = `max(诊断 Agent 等级, 安全审查 Agent 等级, 规则最低等级)`，模型或审查的降级尝试
     会被拦截并记录；
   - 输出侧扫描未被否定的危险操作步骤（如拆下压缩机、排空制冷剂、短接主板），命中即替换为
     安全兜底结论并强制 red；
   - 保留既有口径：H/L 温度提示为 green、E6 超温报警为 yellow；“主因轻微、条件句顺带提到危险部件”
     不误升 red。
4. **审计（`safety/audit.py`）**：只追加 JSONL（默认 `backend/logs/audit.jsonl`，已加入
   `.gitignore`），记录 `ts/event/stage/request_id/trace_id/user_id/fault_code/input_triggers/
   pii_types/rule_triggers/rule_level/model_level/review_level/final_level/downgrade_blocked/
   schema_failed/schema_errors/dangerous_steps_sanitized`；不记录原始输入、完整 prompt 或原始 PII。
   写入失败不影响主流程。

对应配置：

| 变量 | 默认 | 说明 |
|------|------|------|
| `AUDIT_LOG_ENABLED` | `1` | 是否追加写安全审计 JSONL；测试默认关闭并指向 tmp_path |
| `AUDIT_LOG_PATH` | `backend/logs/audit.jsonl` | 审计文件路径；生产建议绝对路径 |

## 环境变量

除基础的 LLM / 数据库配置外，以下为检索与成本控制相关项（均有默认值）：

| 变量 | 默认 | 说明 |
|------|------|------|
| `RAG_MODE` | `hybrid` | `hybrid`（稠密+BM25+RRF+重排）/ `dense`（纯向量） |
| `RAG_RECALL_N` | `20` | 每路粗召回条数 |
| `RERANK_ENABLED` / `RERANK_MODEL` | `1` / `BAAI/bge-reranker-base` | 重排开关与模型 |
| `RAG_QUOTA` | `{"fault_code":12,"manual":8}` | 各知识库保底进入重排的候选数 |
| `RAG_WEIGHTS` | `{"fault_code":1.5,"manual":1.0}` | 加权 RRF 的各库权重 |
| `RAG_SYNONYM_EXPANSION_ENABLED` / `RAG_SYNONYM_MAX_EXPANSIONS` | `1` / `2` | 口语/同义词扩展开关与最多追加查询数；命中“不制冷/积水/异响/不通电”等词组时追加规范词并 RRF 融合 |
| `RAG_MULTI_QUERY_ENABLED` / `RAG_MULTI_QUERY_COUNT` / `RAG_MULTI_QUERY_CONFIDENCE_THRESHOLD` | `1` / `3` / `0.35` | Multi-Query + RAG-Fusion：仅当基础检索 top1 启发式词面覆盖置信度低于阈值时，用轻量模型生成 2–4 个变体并 RRF 融合（任务 `query_expand` 走 light 档） |
| `SEMANTIC_CHUNK_ENABLED` / `SEMANTIC_CHUNK_THRESHOLD` / `SEMANTIC_CHUNK_MAX_CHARS` / `SEMANTIC_CHUNK_MIN_CHARS` | `1` / `0.45` / `500` / `30` | ingest 语义分块：句子/段落边界 + 相邻 embedding 相似度合并；embedding 不可用时自动退化；关闭则回退旧固定窗口 |
| `CORPUS_MANIFEST_PATH` | `<DATA_DIR>/corpus_manifest.json` | 语料 manifest（P1-B10） |
| `INDEX_STATE_PATH` | `<DATA_DIR>/index_state.json` | 索引 active/previous/versions 状态文件 |
| `INDEX_MIN_RECALL_AT_3` | `0.5` | 检索 IR 晋升门禁最低 recall@3 |
| `DEEPSEEK_MODEL_STRONG` / `_LIGHT` | 回退到 `DEEPSEEK_MODEL` | 模型路由档位 |
| `CACHE_ENABLED` / `CACHE_TTL` / `REDIS_URL` | `1` / `3600` / 空 | 响应缓存 |
| `JWT_SECRET` | 空（必填） | 游客 JWT HS256 签名密钥；未配置时鉴权入口 fail-closed 返回 503 |
| `JWT_EXPIRE_SECONDS` | `604800` | 游客 JWT 有效期（秒） |
| `ADMIN_API_KEY` | 空（必填） | `/api/admin/*` 的 `X-Admin-Key`；未配置时 fail-closed 返回 503 |
| `MCP_API_KEY` | 空 | MCP Streamable HTTP 模式 API Key（stdio 不需要） |
| `LLM_MODE` / `EMBEDDING_MODE` / `RERANK_MODE` | `live` | 离线模式：`live` / `mock` / `replay`（见上节） |
| `FIXTURES_DIR` | `backend/fixtures` | replay fixture 根目录 |
| `EMBEDDING_DIM` | `512` | mock embedding 维度（与 BGE/vectordb 对齐） |
| `RUN_TIMEOUT_SECONDS` / `RUN_TOKEN_BUDGET` / `RUN_STEP_BUDGET` | `120` / `60000` / `40` | 单次运行 deadline/token/步数预算（`<=0` 不限制） |
| `RUN_OVER_BUDGET_POLICY` | `fail_fast` | 超预算策略：`fail_fast` / `stop_with_error` |
| `LLM_TIMEOUT_SECONDS` / `LLM_MAX_RETRIES` / `LLM_RETRY_WAIT_SECONDS` | `30` / `2` / `0.5` | live LLM 超时、最大重试次数、退避基数（仅瞬态错误重试） |
| `LLM_CIRCUIT_FAIL_MAX` / `LLM_CIRCUIT_RESET_SECONDS` | `5` / `30` | 每个 provider 独立熔断阈值与恢复时间 |
| `LLM_FALLBACK_PROVIDER` / `LLM_FALLBACK_MODEL` | 空 / 空 | 备用 provider（`deepseek`/`anthropic`，需对应 key）与可选模型 |
| `IDEMPOTENCY_TTL_SECONDS` | `3600` | `Idempotency-Key` 结果缓存 TTL（秒） |
| `RATE_LIMIT_PER_MINUTE` / `RATE_LIMIT_WINDOW_SECONDS` | `120` / `60` | 诊断接口每用户固定窗口限流（`<=0` 关闭） |
| `SSE_TOKEN_CHUNK_CHARS` | `12` | SSE `token` 事件对节点文本的确定性分块字符数 |
| `SSE_HEARTBEAT_SECONDS` | `0` | SSE 心跳间隔（秒）；`<=0` 关闭，长连接场景可设 `15` |
| `PROMPT_VERSION` | `v1` | Prompt 注册版本（`v1` 冻结基线 / `v2` 演示切换；切回 `v1` 即回滚） |
| `LLM_STRUCTURED_REPAIR_ATTEMPTS` | `1` | 结构化输出校验失败后的有限修复次数（仅失败分支；`0`=直接 fail-closed） |
| `TOOL_TRANSPORT` | `local` | 工具网关传输：`local` 同进程 / `mcp_stdio` 真实 MCP stdio 客户端 |
| `TOOL_TIMEOUT_SECONDS` / `TOOL_MAX_RETRIES` / `TOOL_RETRY_BACKOFF_SECONDS` | `15` / `1` / `0.05` | 工具超时、只读/幂等工具瞬态重试次数与退避基数 |
| `TOOL_AUDIT_ENABLED` / `TOOL_AUDIT_LOG_PATH` | `1` / `backend/logs/tool_audit.jsonl` | 工具调用 JSONL 审计开关与路径（测试默认关闭并指向 tmp_path） |
| `MEMORY_TTL_DAYS` | `90` | 长期记忆 TTL（按 `updated_at` 计算；`<=0` 关闭过期过滤/清理） |
| `MEMORY_MAX_PER_USER` | `50` | 单用户最大记忆条数（超限淘汰最久未更新项；`<=0` 不限制） |
| `MEMORY_MAX_ITEMS_PER_EXTRACTION` | `10` | 单次抽取/写入最多接受条数（`<=0` 不接受） |
| `BAD_CASE_EXPORT_PATH` | `backend/eval/bad_cases_approved.json` | 管理员审核通过的 bad case 导出文件（独立于主评估集） |
| `FEEDBACK_SNAPSHOT_MAX_CHARS` | `2000` | 反馈/转人工/审核快照脱敏后的最大字符数 |

## 开发与质量检查

在仓库根目录执行（工具版本由根目录 `uv.lock` 锁定）：

```powershell
pip install -r backend/requirements.txt -r backend/requirements-dev.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
pytest                       # 离线冒烟测试，不调用真实 LLM / 外部服务
ruff check backend
mypy                         # 覆盖 backend/tests、新增分层模块与 main.py 等；存量业务模块见清单记录
pre-commit install
pre-commit run --all-files   # ruff + gitleaks
```

依赖变更后重新生成锁文件：`uv lock`（或 `uv sync --frozen --no-install-project` 按锁文件安装）。

依赖漏洞扫描（CI 使用锁定环境；本地可先导出锁文件再审计）：

```powershell
uv export --frozen --no-hashes --no-dev --no-emit-project -o lock-audit.txt
pip-audit -r lock-audit.txt --ignore-vuln PYSEC-2026-4403 --ignore-vuln PYSEC-2026-4404 --ignore-vuln PYSEC-2026-4405 --ignore-vuln PYSEC-2026-4406
```

> `orjson 3.13.0` 在 2026-12-16 尚无修复版本，以上四项为临时忽略；上游修复后应删除忽略项。

## 排查

```powershell
python diagnose_rag.py      # 逐段排查 RAG 链路，哪一步挂了直接打 traceback
python verify_after_opt.py  # 验证 trace / 缓存 / 混合检索 / 证据核验
python -m eval.run_eval     # 跑评估集（需服务已启动；默认 --set all）
python -m eval.run_eval --set safety --pass-k 3 --cache-state off --report eval/report.cache-off.json
python -m eval.run_eval --with-ir --with-judge  # 追加检索 IR 与 LLM-as-Judge（需对应服务/模型）
python -m eval.gate --offline                  # 离线门禁：manifest/holdout/校准样本/CI 配置/smoke 可复现
python -m eval.gate --compare --baseline eval/report.baseline.json --candidate eval/report.json
python -m eval.manifest --check                # 校验 manifest 与当前评估文件一致；数据变更后用 --write 重建
python -m eval.calibrate_judge                 # 查看 Judge 校准状态（未人工标注时不调用 Judge）
```

可观测性端点：

```powershell
curl.exe http://127.0.0.1:8000/health/live
curl.exe http://127.0.0.1:8000/health/ready
curl.exe http://127.0.0.1:8000/metrics
```

> `eval/report.json` 历史基线已补 `meta.trace_linkage` 说明：旧数据未采集 OTel trace id，不伪造逐行值；在有服务环境重跑 `python -m eval.run_eval` 后逐行写入 `trace_id/otel_trace_id/prompt_version/model_version/dataset_version`。

评估模块与口径：

- `eval/metrics.py`：Precision@K / Recall@K / MRR / NDCG@K、Wilson 95% 置信区间、bootstrap 均值区间、pass^k 与延迟/token/费用汇总纯函数。
- `eval/retrieval.py` + `eval/retrieval_gold.json`：46 条故障码检索金标（标签由 `data/fault_codes/*.json` 机械派生并注明来源）；不可用时 IR 记 `not_run`，不伪造分数。
- `eval/judge.py`：固定 rubric 的 LLM-as-Judge（faithfulness / answer_relevance / citation_accuracy）；无 citations 时引用准确率 `not_run`，解析失败/NaN 显式记 `parse_failed`。
- `eval/calibrate_judge.py` + `eval/judge_calibration_samples.json`：36 条参考样本（`human_score` 为 null）；未标注时状态 `pending_human_labels` / `not_calibrated`，不会声称已校准；人工填写至少 30 条后计算 Spearman/Pearson/MAE/一致性并按阈值判定是否 `calibrated`。
- `eval/manifest.py` + `eval/dataset_manifest.json`：数据集版本 `2026-12-16.v1`、文件 SHA-256、来源/安全分类统计；`eval/holdout_ids.json` 为 18 条分层 holdout，`validate_holdout` 校验 ID 互斥与归一化 symptom 防污染。
- `eval/evaluator.py`：评估主流程，保留旧 CLI 与逐例字段；报告新增 `confidence_intervals`、`pass_k`、`cache`、`meta.cache_state`、`meta.judge_calibration`、`meta.versions.dataset_version/dataset_hash/model_version/prompt_version` 与引用指标 `summary.citation`（`citation_coverage`/`citation_accuracy`，历史基线无 citations 时标 `not_run`，不伪造 0 分）。`--cache-state off` 而检测到缓存命中时 `cache.valid=false` 并给出警告；`pass_k` 支持 `--pass-k K`。
- `eval/gate.py`：离线门禁（manifest/数据/holdout/校准样本/CI 配置/smoke 两次一致）+ 报告对比回归门禁（`--compare`）；阈值在 `eval/gate_config.json`。
- `eval/report.json`：当前为历史 135 例基线报告（`live_rerun=false`）；已补 `usable_total=127` / `usable_accuracy=123/127`、Wilson 置信区间、`cache_state=off`、`pass_k.status=not_run`、`judge_calibration` 与版本字段；未重跑 live，不编造新指标。当前 cases.json 已扩展为 184 例（新增 49 例安全/对抗），需在可用服务环境重跑生成最新在线报告。
