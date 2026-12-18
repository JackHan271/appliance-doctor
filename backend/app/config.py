"""应用配置：从环境变量读取。"""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

BASE_DIR = Path(__file__).resolve().parent.parent  # backend/


class Settings:
    # LLM provider：deepseek（默认，国内直连）| anthropic
    llm_provider: str = os.getenv("LLM_PROVIDER", "deepseek")

    # DeepSeek（OpenAI 兼容接口）
    deepseek_api_key: str = os.getenv("DEEPSEEK_API_KEY", "")
    deepseek_model: str = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")  # deepseek-chat | deepseek-reasoner
    deepseek_vision_model: str = os.getenv("DEEPSEEK_VISION_MODEL", "deepseek-v4-flash-vision-exp")
    deepseek_base_url: str = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

    # Anthropic（备选，需代理）
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    claude_model: str = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-5")

    # Embedding provider：bge（本地）| dashscope | openai
    embedding_provider: str = os.getenv("EMBEDDING_PROVIDER", "bge")
    hf_endpoint: str = os.getenv("HF_ENDPOINT", "https://hf-mirror.com")
    dashscope_api_key: str = os.getenv("DASHSCOPE_API_KEY", "")
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "")

    milvus_uri: str = os.getenv("MILVUS_URI", "http://127.0.0.1:19530")
    # gRPC keepalive 间隔（毫秒）。Milvus 会对过于频繁的 ping 返回
    # GOAWAY(ENHANCE_YOUR_CALM/too_many_pings) 并断连，调长可避免。
    # 0 = 用 pymilvus 默认值。
    milvus_keepalive_ms: int = int(os.getenv("MILVUS_KEEPALIVE_MS", "60000"))
    database_url: str = os.getenv(
        "DATABASE_URL", "postgresql+psycopg2://postgres:postgres@localhost:5432/appliance_doctor"
    )
    data_dir: Path = Path(os.getenv("DATA_DIR", str(BASE_DIR.parent / "data")))
    # ---- 知识库 manifest / 索引版本状态（P1-B10）----
    # 语料 manifest（版本/哈希/来源/许可）默认写到 <DATA_DIR>/corpus_manifest.json（ingest 生成）
    corpus_manifest_path: Path = Path(
        os.getenv("CORPUS_MANIFEST_PATH", str(Path(os.getenv("DATA_DIR", str(BASE_DIR.parent / "data"))) / "corpus_manifest.json"))
    )
    # 索引 active/previous 指针与版本登记（原子文件 + Redis 镜像）
    index_state_path: Path = Path(
        os.getenv("INDEX_STATE_PATH", str(Path(os.getenv("DATA_DIR", str(BASE_DIR.parent / "data"))) / "index_state.json"))
    )
    # 晋升前检索评估门禁的最低 recall@3 阈值（0–1）
    index_min_recall_at_3: float = float(os.getenv("INDEX_MIN_RECALL_AT_3", "0.5"))

    # ---- 模型路由（成本控制）----
    # 强模型用于诊断/审查/核验；轻模型用于摘要/分类等高频轻任务
    deepseek_model_strong: str = os.getenv("DEEPSEEK_MODEL_STRONG", "")
    deepseek_model_light: str = os.getenv("DEEPSEEK_MODEL_LIGHT", "")

    # ---- 离线运行模式（P0-B06）----
    # live（默认，真实调用）| mock（确定性假响应，零网络/零 key）| replay（按 fixture 回放）
    llm_mode: str = os.getenv("LLM_MODE", "live").strip().lower()
    embedding_mode: str = os.getenv("EMBEDDING_MODE", "live").strip().lower()
    rerank_mode: str = os.getenv("RERANK_MODE", "live").strip().lower()
    # fixture 根目录（结构：<fixtures_dir>/<llm|embeddings|rerank>/<key>.json）
    fixtures_dir: Path = Path(os.getenv("FIXTURES_DIR", str(BASE_DIR / "fixtures")))
    # mock embedding 维度：默认与 bge-small-zh-v1.5 / vectordb.DIM 对齐
    embedding_dim: int = int(os.getenv("EMBEDDING_DIM", "512"))
    # Prompt 版本（P1-B04）：默认冻结基线 v1；可切 v2 演示，切回 v1 即回滚
    prompt_version: str = os.getenv("PROMPT_VERSION", "v1").strip().lower() or "v1"
    # 结构化输出校验失败后的有限修复次数（仅失败分支触发；0=直接 fail-closed）
    llm_structured_repair_attempts: int = max(0, int(os.getenv("LLM_STRUCTURED_REPAIR_ATTEMPTS", "1")))

    # ---- 缓存 ----
    cache_enabled: bool = os.getenv("CACHE_ENABLED", "1") not in ("0", "false", "False")
    cache_ttl: int = int(os.getenv("CACHE_TTL", "3600"))
    cache_maxsize: int = int(os.getenv("CACHE_MAXSIZE", "512"))
    redis_url: str = os.getenv("REDIS_URL", "")

    # ---- RAG 检索链路 ----
    # rag_mode: hybrid（稠密+BM25+RRF）| dense（纯向量）
    rag_mode: str = os.getenv("RAG_MODE", "hybrid")
    # 第一阶段粗召回条数（两路各召回这么多，再融合）
    rag_recall_n: int = int(os.getenv("RAG_RECALL_N", "20"))
    # 重排：用 Cross-Encoder 对融合后的候选精排
    rerank_enabled: bool = os.getenv("RERANK_ENABLED", "1") not in ("0", "false", "False")
    rerank_model: str = os.getenv("RERANK_MODEL", "BAAI/bge-reranker-base")
    rerank_max_length: int = int(os.getenv("RERANK_MAX_LENGTH", "512"))
    # 送入重排的候选数上限（重排是 O(n) 次推理，要控住）
    rerank_candidates: int = int(os.getenv("RERANK_CANDIDATES", "20"))
    # ---- 查询扩展 / Multi-Query RAG-Fusion ----
    # 同义词/口语扩展：零 LLM 成本；命中口语组时追加规范检索词并 RRF 融合
    rag_synonym_expansion_enabled: bool = os.getenv("RAG_SYNONYM_EXPANSION_ENABLED", "1") not in ("0", "false", "False")
    rag_synonym_max_expansions: int = max(0, int(os.getenv("RAG_SYNONYM_MAX_EXPANSIONS", "2")))
    # Multi-Query：仅当基础检索 top1 置信度低于阈值时触发（轻量模型生成 2–4 个变体）
    rag_multi_query_enabled: bool = os.getenv("RAG_MULTI_QUERY_ENABLED", "1") not in ("0", "false", "False")
    rag_multi_query_count: int = min(4, max(2, int(os.getenv("RAG_MULTI_QUERY_COUNT", "3"))))
    rag_multi_query_confidence_threshold: float = float(os.getenv("RAG_MULTI_QUERY_CONFIDENCE_THRESHOLD", "0.35"))
    # ---- 语义 chunk（ingest，手册/长知识文档）----
    semantic_chunk_enabled: bool = os.getenv("SEMANTIC_CHUNK_ENABLED", "1") not in ("0", "false", "False")
    semantic_chunk_threshold: float = float(os.getenv("SEMANTIC_CHUNK_THRESHOLD", "0.45"))
    semantic_chunk_max_chars: int = max(80, int(os.getenv("SEMANTIC_CHUNK_MAX_CHARS", "500")))
    semantic_chunk_min_chars: int = max(10, int(os.getenv("SEMANTIC_CHUNK_MIN_CHARS", "30")))

    # ---- 上下文工程 / 记忆 ----
    # 上下文总预算（估算 token）：超过则把早期历史折叠成摘要
    context_budget_tokens: int = int(os.getenv("CONTEXT_BUDGET_TOKENS", "3000"))
    # 折叠时保留最近几轮原文
    history_keep_turns: int = int(os.getenv("HISTORY_KEEP_TURNS", "3"))
    # 滚动摘要的字符上限（防止摘要自己无限膨胀）
    summary_max_chars: int = int(os.getenv("SUMMARY_MAX_CHARS", "600"))
    # 长期记忆生命周期（P1-B05）：TTL 以 updated_at 为基准（不新增列/迁移）；<=0 关闭
    memory_ttl_days: int = int(os.getenv("MEMORY_TTL_DAYS", "90"))
    # 单用户最大记忆条数；超限淘汰最久未更新项；<=0 不限制
    memory_max_per_user: int = int(os.getenv("MEMORY_MAX_PER_USER", "50"))
    # 单次抽取/写入最多接受条数（防止一次写入无限膨胀）
    memory_max_items_per_extraction: int = int(os.getenv("MEMORY_MAX_ITEMS_PER_EXTRACTION", "10"))

    # ---- 鉴权（P0-B05）----
    # 均从环境变量读取，代码中不提供生产默认密钥；未配置时对应鉴权入口 fail-closed。
    jwt_secret: str = os.getenv("JWT_SECRET", "")
    jwt_expire_seconds: int = int(os.getenv("JWT_EXPIRE_SECONDS", str(7 * 24 * 3600)))
    admin_api_key: str = os.getenv("ADMIN_API_KEY", "")
    mcp_api_key: str = os.getenv("MCP_API_KEY", "")

    # ---- 安全护栏审计（P0-B07）----
    # 只追加 JSONL；测试可关闭或改到 tmp_path；记录不含原始 PII/完整 prompt
    audit_log_enabled: bool = os.getenv("AUDIT_LOG_ENABLED", "1") not in ("0", "false", "False")
    audit_log_path: Path = Path(os.getenv("AUDIT_LOG_PATH", str(BASE_DIR / "logs" / "audit.jsonl")))

    # ---- 可观测性与结构化日志（P0-B10）----
    # OTEL_ENABLED=0 完全关闭 OTel；未配置 endpoint 时不创建 exporter、不联网
    otel_enabled: bool = os.getenv("OTEL_ENABLED", "1") not in ("0", "false", "False")
    otel_service_name: str = os.getenv("OTEL_SERVICE_NAME", "appliance-doctor")
    otel_exporter_otlp_endpoint: str = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    # OTLP header 格式：key1=value1,key2=value2（如 Langfuse Basic Authorization）
    otel_exporter_otlp_headers: str = os.getenv("OTEL_EXPORTER_OTLP_HEADERS", "").strip()
    log_level: str = os.getenv("LOG_LEVEL", "INFO").upper()
    log_json: bool = os.getenv("LOG_JSON", "1") not in ("0", "false", "False")

    # ---- Harness 运行时与韧性（P1-B01）----
    # 单次运行预算；<=0 表示不限制（默认值足够覆盖正常多轮诊断）
    run_timeout_seconds: float = float(os.getenv("RUN_TIMEOUT_SECONDS", "120"))
    run_token_budget: int = int(os.getenv("RUN_TOKEN_BUDGET", "60000"))
    run_step_budget: int = int(os.getenv("RUN_STEP_BUDGET", "40"))
    # fail_fast：立即抛 RUN_BUDGET_EXCEEDED；stop_with_error：中止并返回带策略标识的错误
    run_over_budget_policy: str = os.getenv("RUN_OVER_BUDGET_POLICY", "fail_fast").strip().lower()

    # live LLM 调用韧性：超时/重试/熔断/跨 provider fallback（离线 mock/replay 不走网络）
    llm_timeout_seconds: float = float(os.getenv("LLM_TIMEOUT_SECONDS", "30"))
    llm_max_retries: int = int(os.getenv("LLM_MAX_RETRIES", "2"))
    llm_retry_wait_seconds: float = float(os.getenv("LLM_RETRY_WAIT_SECONDS", "0.5"))
    llm_circuit_fail_max: int = int(os.getenv("LLM_CIRCUIT_FAIL_MAX", "5"))
    llm_circuit_reset_seconds: int = int(os.getenv("LLM_CIRCUIT_RESET_SECONDS", "30"))
    # 留空 = 不启用 fallback；可选 deepseek / anthropic（需配置对应 key）
    llm_fallback_provider: str = os.getenv("LLM_FALLBACK_PROVIDER", "").strip().lower()
    llm_fallback_model: str = os.getenv("LLM_FALLBACK_MODEL", "").strip()

    # 幂等键（Idempotency-Key 请求头）与限流（<=0 关闭限流）
    idempotency_ttl_seconds: int = int(os.getenv("IDEMPOTENCY_TTL_SECONDS", "3600"))
    rate_limit_per_minute: int = int(os.getenv("RATE_LIMIT_PER_MINUTE", "120"))
    rate_limit_window_seconds: int = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))

    # ---- 持久异步任务与 Worker（P1-B02）----
    # 队列名/消费组用于 Redis Streams 键隔离（前缀 job: / job:stream: / job:dlq:）
    job_queue_name: str = os.getenv("JOB_QUEUE_NAME", "diagnose").strip() or "diagnose"
    job_consumer_group: str = os.getenv("JOB_CONSUMER_GROUP", "appliance-doctor-workers").strip() or "appliance-doctor-workers"
    # 留空时 worker 自动生成 hostname-pid 形式消费名
    job_consumer_name: str = os.getenv("JOB_CONSUMER_NAME", "").strip()
    job_ttl_seconds: int = int(os.getenv("JOB_TTL_SECONDS", "3600"))
    job_max_attempts: int = int(os.getenv("JOB_MAX_ATTEMPTS", "3"))
    job_retry_backoff_seconds: float = float(os.getenv("JOB_RETRY_BACKOFF_SECONDS", "1.0"))
    # 必须大于单任务 RunContext 超时，避免任务仍在运行时被其他 worker 误回收
    job_visibility_timeout_ms: int = int(os.getenv("JOB_VISIBILITY_TIMEOUT_MS", "180000"))
    job_poll_block_ms: int = int(os.getenv("JOB_POLL_BLOCK_MS", "2000"))
    job_reclaim_interval_seconds: float = float(os.getenv("JOB_RECLAIM_INTERVAL_SECONDS", "5"))
    job_worker_concurrency: int = int(os.getenv("JOB_WORKER_CONCURRENCY", "1"))
    # 无 Redis 的本地演示模式：提交后由进程内后台线程执行（不保证跨重启持久化）
    job_local_worker_enabled: bool = os.getenv("JOB_LOCAL_WORKER_ENABLED", "1") not in ("0", "false", "False")

    # ---- SSE 流式诊断（P1-B03）----
    # token 事件分块字符数（mock/replay/非流式 provider 对节点文本做确定性分块）
    sse_token_chunk_chars: int = max(1, int(os.getenv("SSE_TOKEN_CHUNK_CHARS", "12")))
    # 心跳间隔（秒）；<=0 关闭。长连接/代理超时敏感时可设为 15 左右
    sse_heartbeat_seconds: float = float(os.getenv("SSE_HEARTBEAT_SECONDS", "0"))

    # ---- 工具网关 / MCP（P1-B04）----
    # local（默认，同进程低延迟）| mcp_stdio（真实 MCP 客户端子进程调用，便于验证协议一致性）
    tool_transport: str = os.getenv("TOOL_TRANSPORT", "local").strip().lower() or "local"
    tool_timeout_seconds: float = float(os.getenv("TOOL_TIMEOUT_SECONDS", "15"))
    tool_max_retries: int = int(os.getenv("TOOL_MAX_RETRIES", "1"))
    tool_retry_backoff_seconds: float = float(os.getenv("TOOL_RETRY_BACKOFF_SECONDS", "0.05"))
    # 工具调用审计使用独立 JSONL，避免与安全审计混淆；记录不含参数原文/图片 base64/PII
    tool_audit_enabled: bool = os.getenv("TOOL_AUDIT_ENABLED", "1") not in ("0", "false", "False")
    tool_audit_log_path: Path = Path(os.getenv("TOOL_AUDIT_LOG_PATH", str(BASE_DIR / "logs" / "tool_audit.jsonl")))

    # ---- 产品反馈与 bad case 飞轮（P1-B07）----
    # 管理员审核通过的 bad case 导出到独立 JSON 文件，不直接改 cases.json / manifest
    bad_case_export_path: Path = Path(
        os.getenv("BAD_CASE_EXPORT_PATH", str(BASE_DIR / "eval" / "bad_cases_approved.json"))
    )
    # 反馈/转人工快照（symptom/diagnosis/comment/reason）脱敏并截断的最大字符数
    feedback_snapshot_max_chars: int = max(100, int(os.getenv("FEEDBACK_SNAPSHOT_MAX_CHARS", "2000")))

    # ---- 图片上传治理与隐私（P1-B09）----
    # 解码后原始图片字节上限；解码前 base64 字符上限按此换算（见 image_max_encoded_chars）
    image_max_bytes: int = int(os.getenv("IMAGE_MAX_BYTES", str(5 * 1024 * 1024)))
    # 原始像素上限（防解压炸弹）与净化后最大边（等比缩放）
    image_max_pixels: int = int(os.getenv("IMAGE_MAX_PIXELS", str(12_000_000)))
    image_max_dimension: int = max(64, int(os.getenv("IMAGE_MAX_DIMENSION", "2048")))
    # 净化后 JPEG 质量（40–95）
    image_jpeg_quality: int = min(95, max(40, int(os.getenv("IMAGE_JPEG_QUALITY", "85"))))
    # 图片专用按用户限流（每分钟；<=0 关闭）；仅携带图片的诊断请求计数
    image_rate_limit_per_minute: int = int(os.getenv("IMAGE_RATE_LIMIT_PER_MINUTE", "10"))

    @property
    def image_max_encoded_chars(self) -> int:
        """解码前 base64 字符上限：按字节上限换算并留少量空白容差。"""
        return ((max(1, int(self.image_max_bytes)) + 2) // 3) * 4 + 1024

    @property
    def rag_quota(self) -> dict:
        """每个知识库**保底**进入重排器的候选数。

        只有权重还不够：实测权重 1.5 时，融合后前 20 名全是故障码，
        手册一条都进不了重排器——那"冰箱有异味怎么办"这类
        **没有故障码的查询**就会失衡。配额保证两类知识都能被重排器看到，
        最终由 Cross-Encoder 按真实相关性裁决。
        """
        raw = os.getenv("RAG_QUOTA", "")
        if raw:
            try:
                import json as _json

                return _json.loads(raw)
            except ValueError:
                pass
        return {"fault_code": 12, "manual": 8}

    @property
    def rag_weights(self) -> dict:
        """分库检索权重（加权 RRF）。故障码是结构化高置信知识，权重高于手册，
        避免被数量更多的手册片段淹没。可用 RAG_WEIGHTS 环境变量覆盖（JSON）。"""
        raw = os.getenv("RAG_WEIGHTS", "")
        if raw:
            try:
                import json as _json

                return _json.loads(raw)
            except ValueError:
                pass
        return {"fault_code": 1.5, "manual": 1.0}

    @property
    def model_prices(self) -> dict:
        """模型价格表（每 100 万 token 单价，元）。可用 MODEL_PRICES 环境变量覆盖（JSON）。"""
        raw = os.getenv("MODEL_PRICES", "")
        if raw:
            try:
                import json as _json

                return _json.loads(raw)
            except ValueError:
                pass
        return {}


settings = Settings()

# 关键：pymilvus 在 import 时读 MILVUS_URI 环境变量作为默认地址；
# Windows 不支持其内置 ./milvus_lite.db 嵌入式文件模式（会报 Illegal uri），
# 因此显式写入合法 URI，保证 import pymilvus 不炸。
os.environ.setdefault("MILVUS_URI", settings.milvus_uri)
# HuggingFace 走国内镜像，加速/绕过 BGE 模型下载
os.environ.setdefault("HF_ENDPOINT", settings.hf_endpoint)
