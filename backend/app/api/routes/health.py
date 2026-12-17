"""健康检查与运行指标路由。"""
from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from ...core.metrics import metrics_payload
from ...schemas.ops import HealthResponse, MetricsResponse, ServiceHealthResponse
from ...services import ops as ops_service

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
def health() -> dict:
    return {"status": "ok"}


@router.get("/health/live", response_model=HealthResponse)
def health_live() -> dict:
    """存活探针：只要进程能响应就返回 200，不依赖任何外部服务。"""
    return {"status": "ok"}


@router.get("/health/ready")
def health_ready() -> JSONResponse:
    """就绪探针：DB / Redis（如配置）/ 向量库全部可用才返回 200，否则 503。"""
    result = ops_service.get_readiness()
    return JSONResponse(status_code=200 if result.get("ok") else 503, content=result)


@router.get("/api/metrics", response_model=MetricsResponse)
def metrics() -> dict:
    """运行指标：缓存命中率、各知识库连通性与条数。可直接接 Prometheus/Grafana。"""
    return ops_service.get_metrics()


@router.get("/metrics")
def prometheus_metrics() -> Response:
    """Prometheus 文本格式指标（HTTP/LLM/agent/安全护栏）。"""
    body, content_type = metrics_payload()
    return Response(content=body, media_type=content_type)


@router.get("/api/health/services", response_model=ServiceHealthResponse)
def services_health() -> dict:
    """依赖服务体检：向量库 + 业务数据库。"""
    return ops_service.get_services_health()
