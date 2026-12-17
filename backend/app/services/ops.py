"""运维与工具类业务编排：指标、健康检查、索引刷新、故障码查表。"""
from __future__ import annotations

from .. import cache
from ..tools.fault_code import lookup_fault_code


def lookup_fault_code_result(
    brand: str,
    category: str,
    code: str,
    load_type: str | None = None,
) -> dict:
    result = lookup_fault_code(brand, category, code, load_type)
    if result is None:
        return {"found": False}
    return {"found": True, **result}


def get_metrics() -> dict:
    """运行指标：缓存命中率、各知识库连通性与条数。"""
    from ..vectordb import health as vectordb_health

    return {"cache": cache.stats(), "vectordb": vectordb_health()}


def refresh_indexes() -> dict:
    """安全刷新：重读 active 索引版本、清 BM25、仅失效 rag 缓存（不影响 checkpoint）。"""
    from ..rag import refresh_indexes_safe

    info = refresh_indexes_safe()
    return {
        "ok": True,
        "message": "active 索引指针与关键词索引已刷新（仅失效 rag 检索缓存，未触碰 checkpoint）",
        **info,
    }


def get_index_status() -> dict:
    from .. import index_ops

    return index_ops.index_status()


def switch_index_version(version: str, *, force: bool = False) -> dict:
    """评估通过后切换 active 索引版本（管理端调用；force 会被记录）。"""
    from .. import index_ops
    from ..core.errors import AppError, ErrorCode

    try:
        return index_ops.promote_version(version, force=force)
    except index_ops.IndexVersionNotFound as exc:
        raise AppError(str(exc), status_code=404, code=ErrorCode.INDEX_VERSION_NOT_FOUND) from exc
    except index_ops.IndexEvaluationError as exc:
        raise AppError(str(exc), status_code=409, code=ErrorCode.INDEX_EVALUATION_REQUIRED) from exc


def rollback_index() -> dict:
    """回滚到 previous 索引版本。"""
    from .. import index_ops
    from ..core.errors import AppError, ErrorCode

    try:
        return index_ops.rollback_version()
    except index_ops.IndexErrorBase as exc:
        raise AppError(str(exc), status_code=409, code=ErrorCode.INDEX_EVALUATION_REQUIRED) from exc


def get_services_health() -> dict:
    """依赖服务体检：向量库 + 业务数据库。

    单独做一个端点，是为了把“服务没起”这类问题变成一眼可见的显式报错——
    否则表现只是“检索返回空”“接口 500”，排查成本很高。
    """
    from sqlalchemy import text

    from ..db import engine
    from ..vectordb import health as vectordb_health

    db_ok, db_error_type = True, ""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        # 不把原始异常文本（可能含连接串/主机/口令）返回给客户端
        db_ok, db_error_type = False, type(exc).__name__

    vdb = vectordb_health()
    database: dict = {"ok": db_ok}
    if not db_ok:
        database["error_type"] = db_error_type
    return {
        "ok": bool(vdb.get("ok")) and db_ok,
        "vectordb": vdb,
        "database": database,
    }


# ---------------------------------------------------------------- readiness（P0-B10）
def _check_database() -> dict:
    from sqlalchemy import text

    from ..db import engine

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error_type": type(exc).__name__}


def _check_redis() -> dict:
    from ..config import settings

    if not settings.redis_url:
        return {"ok": True, "configured": False, "status": "not_configured"}
    try:
        import redis

        client = redis.from_url(
            settings.redis_url,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
            decode_responses=True,
        )
        client.ping()
        return {"ok": True, "configured": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "configured": True, "error_type": type(exc).__name__}


def _check_vectordb() -> dict:
    try:
        from ..vectordb import health as vectordb_health

        vdb = vectordb_health()
        ok = bool(vdb.get("ok"))
        return {"ok": ok, "details": vdb}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error_type": type(exc).__name__}


def get_readiness() -> dict:
    """就绪探针：检查 DB / Redis（如配置）/ 向量库；不调用 LLM、不产生费用。"""
    checks = {
        "database": _check_database(),
        "redis": _check_redis(),
        "vectordb": _check_vectordb(),
    }
    ok = all(bool(item.get("ok")) for item in checks.values())
    return {"status": "ready" if ok else "not_ready", "ok": ok, "checks": checks}
