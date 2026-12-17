"""FastAPI 应用组装入口（只做 lifespan、中间件、异常处理与路由挂载）。"""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import observability
from .api.routes import admin, appliances, auth, diagnose, feedback, health, history, memory, tools
from .core.errors import register_exception_handlers
from .core.logging import configure_logging
from .core.metrics import MetricsMiddleware
from .core.request_context import RequestIDMiddleware

logger = logging.getLogger("app.main")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：启动时迁移数据库、切换 Redis checkpointer、后台预热本地模型。"""
    configure_logging()
    logger.info("application.startup")
    from .db import init_db

    init_db()

    # 尝试把会话状态 checkpointer 从内存切到 Redis（跨重启持久化）。
    # 失败静默回退内存，不阻塞启动。
    from .graph.diagnosis import init_graph_with_redis

    redis_ok = init_graph_with_redis()
    logger.info(
        "checkpointer.ready",
        extra={"stage": "startup"},
    )
    print(f"[lifespan] 会话状态 checkpointer：{'Redis（跨重启持久化）' if redis_ok else '内存（重启即丢）'}")

    # 后台线程预热本地模型，不阻塞服务启动
    import threading

    threading.Thread(target=_warmup_models, daemon=True).start()
    try:
        yield
    finally:
        logger.info("application.shutdown")
        observability.shutdown_otel()


def _warmup_models() -> None:
    """预热本地模型（BGE embedding + Cross-Encoder 重排）。

    实测：重排模型首次加载约 40 秒，若发生在用户请求里就是“第一枪特别慢”。
    启动时预热一次，把这份成本从请求路径上挪走。
    失败静默——预热失败不影响可用性（真正调用时会再尝试加载）。
    """
    import os

    if os.getenv("WARMUP_MODELS", "1") in ("0", "false", "False"):
        return
    try:
        from .embedding import embed_texts

        embed_texts(["预热"])
    except Exception:
        pass
    try:
        from .rerank import warmup

        warmup()
    except Exception:
        pass


def create_app() -> FastAPI:
    app = FastAPI(title="Appliance Doctor", lifespan=lifespan)
    # 添加顺序：后添加的在最外层；RequestID 需包住 Metrics/日志上下文
    app.add_middleware(MetricsMiddleware)
    app.add_middleware(RequestIDMiddleware)
    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(tools.router)
    app.include_router(diagnose.router)
    app.include_router(memory.router)
    app.include_router(appliances.router)
    app.include_router(history.router)
    app.include_router(feedback.router)
    app.include_router(admin.router)
    app.include_router(feedback.admin_router)
    return app


app = create_app()
