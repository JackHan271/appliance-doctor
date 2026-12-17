# -*- coding: utf-8 -*-
"""P1-B09 图片上传治理与隐私测试（全部离线，不联网/不调真实 LLM）。"""
from __future__ import annotations

import base64
import json
from collections.abc import Generator, Iterator
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.api.routes import diagnose as diagnose_routes
from app.config import settings
from app.core.errors import AppError, ErrorCode
from app.db import Base
from app.graph import diagnosis as dg
from app.main import create_app
from app.media.images import (
    SANITIZED_FLAG,
    sanitize_image_base64,
    sanitize_image_payload,
)
from app.tools import gateway, nameplate, symptom

TEST_SECRET = "test-secret-key-at-least-32-bytes-long"
TEST_IMAGE_B64_PREFIX = "data:image"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _jpeg_bytes(size: tuple[int, int] = (400, 200), color: tuple[int, int, int] = (200, 30, 30)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _jpeg_with_exif(size: tuple[int, int] = (400, 200)) -> bytes:
    exif = Image.Exif()
    exif[0x010F] = "TestCam"
    exif[0x0110] = "SECRET_MODEL_MARKER"
    exif[0x0112] = 6  # Orientation: rotate 90° -> (h, w)
    gps = exif.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (31.0, 0.0, 0.0)
    gps[3] = "E"
    gps[4] = (121.0, 0.0, 0.0)
    buf = BytesIO()
    Image.new("RGB", size, (20, 120, 220)).save(buf, format="JPEG", quality=90, exif=exif.tobytes())
    return buf.getvalue()


def _png_rgba_bytes() -> bytes:
    img = Image.new("RGBA", (40, 40), (255, 0, 0, 0))
    for x in range(10, 30):
        for y in range(10, 30):
            img.putpixel((x, y), (10, 200, 10, 255))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _webp_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (60, 30), (10, 200, 30)).save(buf, format="WEBP")
    return buf.getvalue()


def _gif_bytes() -> bytes:
    buf = BytesIO()
    Image.new("P", (20, 20), 1).save(buf, format="GIF")
    return buf.getvalue()


def _animated_webp_bytes() -> bytes:
    frames = [Image.new("RGB", (20, 20), c) for c in ((255, 0, 0), (0, 0, 255))]
    buf = BytesIO()
    frames[0].save(buf, format="WEBP", save_all=True, append_images=frames[1:], duration=100, loop=0)
    return buf.getvalue()


@pytest.fixture
def image_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """离线 TestClient：mock 模式 + 内存 SQLite + 不连真实记忆/向量库。"""
    monkeypatch.setattr(settings, "jwt_secret", TEST_SECRET)
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(settings, "embedding_mode", "mock")
    monkeypatch.setattr(settings, "rerank_mode", "mock")
    monkeypatch.setattr(settings, "cache_enabled", False)
    monkeypatch.setattr(settings, "rate_limit_per_minute", 120)
    monkeypatch.setattr(settings, "image_rate_limit_per_minute", 10)
    monkeypatch.setattr(settings, "image_max_bytes", 5 * 1024 * 1024)
    monkeypatch.setattr(settings, "image_max_pixels", 12_000_000)
    monkeypatch.setattr(settings, "image_max_dimension", 2048)
    monkeypatch.setattr(settings, "data_dir", settings.data_dir)
    monkeypatch.setattr(dg, "load_memories", lambda user_id, limit=20: [])
    monkeypatch.setattr(dg, "remember_from_conversation", lambda *a, **k: 0)
    monkeypatch.setattr(dg, "retrieve", None)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    testing_session_local = sessionmaker(bind=engine, autoflush=False)
    app = create_app()

    def override_get_db() -> Generator[Session, None, None]:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    test_client = TestClient(app)
    try:
        yield test_client
    finally:
        test_client.close()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _headers(client: TestClient) -> dict[str, str]:
    response = client.post("/api/auth/guest")
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# ---------------------------------------------------------------- 净化逻辑


def test_sanitize_jpeg_strips_exif_gps_orientation_and_resizes(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _jpeg_with_exif((400, 200))
    assert b"SECRET_MODEL_MARKER" in raw
    monkeypatch.setattr(settings, "image_max_dimension", 128)
    result = sanitize_image_base64(_b64(raw), "image/jpeg")

    assert result.media_type == "image/jpeg"
    assert result.original_format == "JPEG"
    assert result.output_bytes > 0 and result.original_bytes == len(raw)
    # Orientation=6：400x200 摆正为 200x400，再按最大边 128 等比缩放 -> 64x128
    assert (result.width, result.height) == (64, 128)
    out_raw = base64.b64decode(result.image_base64)
    assert out_raw.startswith(b"\xff\xd8\xff")
    assert b"SECRET_MODEL_MARKER" not in out_raw
    with Image.open(BytesIO(out_raw)) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        assert out.size == (64, 128)
        assert len(out.getexif()) == 0
    assert result.image_base64 not in ("", _b64(raw))


def test_sanitize_png_alpha_webp_and_idempotent_payload() -> None:
    png = sanitize_image_base64(_b64(_png_rgba_bytes()), "image/png")
    with Image.open(BytesIO(base64.b64decode(png.image_base64))) as out:
        assert out.format == "JPEG" and out.mode == "RGB" and out.size == (40, 40)
        # 透明角落被合成到白底，中心仍接近绿色
        corner = cast(tuple[int, int, int], out.getpixel((0, 0)))
        center = cast(tuple[int, int, int], out.getpixel((20, 20)))
        assert corner[0] > 240 and corner[1] > 240
        assert center[1] > 120 and center[0] < 120

    webp = sanitize_image_base64(_b64(_webp_bytes()), "image/webp")
    assert webp.media_type == "image/jpeg" and webp.original_format == "WEBP"

    data = {"brand": "海尔", "image_base64": _b64(_jpeg_bytes()), "media_type": "image/jpeg"}
    once = sanitize_image_payload(data)
    assert once[SANITIZED_FLAG] is True and once["media_type"] == "image/jpeg"
    assert once["image_base64"] != data["image_base64"]
    # 已净化标记：不重复压缩，保持逐字节一致
    twice = sanitize_image_payload(once)
    assert twice["image_base64"] == once["image_base64"]
    # 无图片 payload 不被改写
    plain = {"brand": "海尔", "symptom": "不制冷"}
    assert sanitize_image_payload(plain) == plain


@pytest.mark.parametrize(
    ("image_bytes", "media_type", "expected_code", "expected_status"),
    [
        (b"not an image at all", "image/jpeg", ErrorCode.INVALID_IMAGE, 400),
        (_png_rgba_bytes(), "image/jpeg", ErrorCode.UNSUPPORTED_IMAGE_TYPE, 415),
        (_png_rgba_bytes(), "image/gif", ErrorCode.UNSUPPORTED_IMAGE_TYPE, 415),
        (_gif_bytes(), "image/gif", ErrorCode.UNSUPPORTED_IMAGE_TYPE, 415),
        (_gif_bytes(), None, ErrorCode.UNSUPPORTED_IMAGE_TYPE, 415),
    ],
)
def test_reject_fake_mime_mismatch_and_unsupported_formats(
    image_bytes: bytes, media_type: str | None, expected_code: str, expected_status: int
) -> None:
    raw_b64 = _b64(image_bytes)
    with pytest.raises(AppError) as ei:
        sanitize_image_base64(raw_b64, media_type)
    exc = ei.value
    assert exc.code == expected_code and exc.status_code == expected_status
    # 错误信息/详情不回显原始 base64
    assert raw_b64 not in exc.message
    assert raw_b64 not in json.dumps(exc.details or {}, ensure_ascii=False)


def test_reject_invalid_base64_data_url_animated_and_truncated() -> None:
    with pytest.raises(AppError) as ei:
        sanitize_image_base64("!!!not-base64!!!", "image/jpeg")
    assert ei.value.code == ErrorCode.INVALID_IMAGE

    with pytest.raises(AppError) as ei:
        sanitize_image_base64(f"{TEST_IMAGE_B64_PREFIX}/jpeg;base64,{_b64(_jpeg_bytes())}", "image/jpeg")
    assert ei.value.code == ErrorCode.INVALID_IMAGE

    if _animated_webp_bytes():
        with pytest.raises(AppError) as ei:
            sanitize_image_base64(_b64(_animated_webp_bytes()), "image/webp")
        assert ei.value.code == ErrorCode.UNSUPPORTED_IMAGE_TYPE

    truncated = _jpeg_bytes((800, 600))[:120]
    with pytest.raises(AppError) as ei:
        sanitize_image_base64(_b64(truncated), "image/jpeg")
    assert ei.value.code == ErrorCode.INVALID_IMAGE


def test_reject_oversize_bytes_pixels_and_encoded_length(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _jpeg_bytes((300, 300))
    monkeypatch.setattr(settings, "image_max_bytes", 200)
    with pytest.raises(AppError) as ei:
        sanitize_image_base64(_b64(raw), "image/jpeg")
    assert ei.value.code == ErrorCode.IMAGE_TOO_LARGE and ei.value.status_code == 413

    monkeypatch.setattr(settings, "image_max_bytes", 5 * 1024 * 1024)
    monkeypatch.setattr(settings, "image_max_pixels", 100)
    with pytest.raises(AppError) as ei:
        sanitize_image_base64(_b64(_jpeg_bytes((20, 20))), "image/jpeg")
    assert ei.value.code == ErrorCode.IMAGE_TOO_LARGE and ei.value.status_code == 413

    monkeypatch.setattr(settings, "image_max_bytes", 10)
    huge_encoded = "A" * 5000
    with pytest.raises(AppError) as ei:
        sanitize_image_base64(huge_encoded, "image/jpeg")
    assert ei.value.code == ErrorCode.IMAGE_TOO_LARGE
    assert huge_encoded not in ei.value.message


# ---------------------------------------------------------------- 工具 / MCP 入口


def test_tools_and_gateway_sanitize_image_before_vision(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_chat_with_image(prompt: str, image_base64: str, media_type: str = "image/jpeg", **kwargs: Any) -> str:
        captured.update(image_base64=image_base64, media_type=media_type)
        return json.dumps({"brand": "海尔", "model": "BCD-1", "category": "refrigerator"})

    monkeypatch.setattr(nameplate, "chat_with_image", fake_chat_with_image)
    raw_b64 = _b64(_jpeg_with_exif((400, 200)))
    result = gateway.invoke_tool(
        "nameplate",
        {"image_base64": raw_b64, "media_type": "image/jpeg"},
    )
    assert result["brand"] == "海尔"
    assert captured["media_type"] == "image/jpeg"
    assert captured["image_base64"] != raw_b64
    assert b"SECRET_MODEL_MARKER" not in base64.b64decode(captured["image_base64"])

    # 非法图片在网关层保留 4xx 错误语义，不被包装成 TOOL_UNAVAILABLE
    captured.clear()
    with pytest.raises(AppError) as ei:
        gateway.invoke_tool("nameplate", {"image_base64": _b64(b"fake"), "media_type": "image/jpeg"})
    assert ei.value.code == ErrorCode.INVALID_IMAGE and ei.value.status_code == 400
    assert captured == {}

    # 直接调用工具函数同样经过校验/净化
    monkeypatch.setattr(symptom, "chat_with_image", lambda *a, **k: json.dumps({"symptom": "漏水", "parts": [], "possible_causes": []}))
    with pytest.raises(AppError) as ei:
        symptom.identify_symptom(_b64(b"not image"), "image/png")
    assert ei.value.code == ErrorCode.INVALID_IMAGE


# ---------------------------------------------------------------- API 入口与限流


def test_api_sync_stream_submit_sanitize_before_downstream(
    image_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_b64 = _b64(_jpeg_with_exif((320, 160)))
    captured: dict[str, dict] = {}

    def fake_run(payload: dict) -> dict:
        captured["sync"] = payload
        return {"status": "done", "thread_id": "t-1", "diagnosis": "ok", "safety_level": "green"}

    async def fake_stream(payload: dict, **kwargs: Any):
        captured["stream"] = payload
        yield ("done", {"status": "done", "thread_id": "t-2", "diagnosis": "ok", "safety_level": "green"})

    async def fake_submit(payload: dict, user_id: str) -> dict:
        captured["submit"] = {**payload, "user_id_from_arg": user_id}
        return {"job_id": "job-1", "status": "queued", "poll": "/api/diagnose/job/job-1"}

    monkeypatch.setattr(diagnose_routes, "run_diagnosis", fake_run)
    monkeypatch.setattr(diagnose_routes, "stream_diagnosis_events", fake_stream)
    monkeypatch.setattr(diagnose_routes.jobs_service, "submit_job", fake_submit)
    headers = _headers(image_client)

    base_payload = {
        "brand": "海尔",
        "category": "refrigerator",
        "symptom": "屏幕显示故障码",
        "image_base64": raw_b64,
        "media_type": "image/jpeg",
    }

    r_sync = image_client.post("/api/diagnose", json=base_payload, headers=headers)
    assert r_sync.status_code == 200
    assert raw_b64 not in r_sync.text
    assert captured["sync"]["image_base64"] != raw_b64
    assert captured["sync"]["media_type"] == "image/jpeg"
    assert captured["sync"][SANITIZED_FLAG] is True
    assert b"SECRET_MODEL_MARKER" not in base64.b64decode(captured["sync"]["image_base64"])

    r_stream = image_client.post("/api/diagnose/stream", json=base_payload, headers=headers)
    assert r_stream.status_code == 200
    assert raw_b64 not in r_stream.text
    assert captured["stream"]["image_base64"] != raw_b64
    assert captured["stream"]["media_type"] == "image/jpeg"

    r_submit = image_client.post("/api/diagnose/submit", json=base_payload, headers=headers)
    assert r_submit.status_code == 200
    assert captured["submit"]["image_base64"] != raw_b64
    assert captured["submit"]["media_type"] == "image/jpeg"
    assert captured["submit"]["user_id_from_arg"]


def test_api_rejects_invalid_image_with_unified_error_and_no_base64_echo(
    image_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = _headers(image_client)
    raw_b64 = _b64(b"this-is-not-an-image")
    for path in ("/api/diagnose", "/api/diagnose/stream", "/api/diagnose/submit"):
        response = image_client.post(
            path,
            json={
                "brand": "海尔",
                "category": "refrigerator",
                "symptom": "不制冷",
                "image_base64": raw_b64,
                "media_type": "image/jpeg",
            },
            headers=headers,
        )
        assert response.status_code == 400, path
        body = response.json()
        assert body["code"] == ErrorCode.INVALID_IMAGE
        assert body["message"] and body["request_id"]
        assert raw_b64 not in response.text
        assert "Traceback" not in response.text

    # 伪造 MIME：PNG 声明为 JPEG -> 415
    png_b64 = _b64(_png_rgba_bytes())
    response = image_client.post(
        "/api/diagnose",
        json={
            "brand": "海尔",
            "category": "refrigerator",
            "symptom": "不制冷",
            "image_base64": png_b64,
            "media_type": "image/jpeg",
        },
        headers=headers,
    )
    assert response.status_code == 415
    assert response.json()["code"] == ErrorCode.UNSUPPORTED_IMAGE_TYPE
    assert png_b64 not in response.text

    # 超限 -> 413
    monkeypatch.setattr(settings, "image_max_bytes", 50)
    jpg_b64 = _b64(_jpeg_bytes((200, 200)))
    response = image_client.post(
        "/api/diagnose",
        json={
            "brand": "海尔",
            "category": "refrigerator",
            "symptom": "不制冷",
            "image_base64": jpg_b64,
            "media_type": "image/jpeg",
        },
        headers=headers,
    )
    assert response.status_code == 413
    assert response.json()["code"] == ErrorCode.IMAGE_TOO_LARGE
    assert jpg_b64 not in response.text


def test_image_rate_limit_per_user_and_text_unaffected(
    image_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "image_rate_limit_per_minute", 1)
    monkeypatch.setattr(
        diagnose_routes,
        "run_diagnosis",
        lambda payload: {"status": "done", "thread_id": "t", "diagnosis": "ok", "safety_level": "green"},
    )
    headers_a = _headers(image_client)
    image_payload = {
        "brand": "海尔",
        "category": "refrigerator",
        "symptom": "不制冷",
        "image_base64": _b64(_jpeg_bytes((60, 60))),
        "media_type": "image/jpeg",
    }
    assert image_client.post("/api/diagnose", json=image_payload, headers=headers_a).status_code == 200
    limited = image_client.post("/api/diagnose", json=image_payload, headers=headers_a)
    assert limited.status_code == 429
    assert limited.json()["code"] == ErrorCode.RATE_LIMITED
    assert limited.headers.get("Retry-After")

    # 图片限额耗尽不影响纯文本请求
    text = {"brand": "海尔", "category": "refrigerator", "symptom": "门封条不严"}
    assert image_client.post("/api/diagnose", json=text, headers=headers_a).status_code == 200

    # 另一个用户不受用户 A 的图片限额影响
    headers_b = _headers(image_client)
    assert image_client.post("/api/diagnose", json=image_payload, headers=headers_b).status_code == 200


def test_full_offline_diagnose_with_image_keeps_logs_and_trace_clean(
    image_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    audit_path = tmp_path / "audit.jsonl"
    tool_audit_path = tmp_path / "tool_audit.jsonl"
    monkeypatch.setattr(settings, "audit_log_enabled", True)
    monkeypatch.setattr(settings, "audit_log_path", audit_path)
    monkeypatch.setattr(settings, "tool_audit_enabled", True)
    monkeypatch.setattr(settings, "tool_audit_log_path", tool_audit_path)

    raw_b64 = _b64(_jpeg_with_exif((320, 160)))
    headers = _headers(image_client)
    response = image_client.post(
        "/api/diagnose",
        json={
            "brand": "海尔",
            "category": "refrigerator",
            "symptom": "冷藏室不制冷，屏幕显示 E1",
            "fault_code": "E1",
            "image_base64": raw_b64,
            "media_type": "image/jpeg",
            "debug": True,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    text = response.text
    assert raw_b64 not in text
    body = response.json()
    assert body["status"] == "done"
    assert body.get("diagnosis")

    for path in (audit_path, tool_audit_path):
        if path.exists():
            content = path.read_text(encoding="utf-8")
            assert raw_b64 not in content
            assert "SECRET_MODEL_MARKER" not in content
