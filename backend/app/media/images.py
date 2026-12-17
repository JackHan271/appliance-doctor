# -*- coding: utf-8 -*-
"""图片上传校验与净化（P1-B09）。

目标：在图片进入诊断图、视觉模型或后台任务队列之前，把不可信/超限/带元数据的
原始上传转换为规范化的内存 JPEG：

- 类型白名单：JPEG / PNG / WebP；魔数 + Pillow 真实解码格式 + 声明 media_type
  三方一致，拒绝伪造 MIME、GIF/动画、损坏/截断与非法 base64；
- 体量限制：解码前 base64 字符上限、解码后字节上限、像素上限（防解压炸弹）、
  最大边缩放；错误统一映射为 AppError（413/415/400），消息不回显原始 base64；
- 元数据清理：按 EXIF 方向摆正、透明底合成白底、转 RGB、重编码为 JPEG，
  不携带 EXIF/GPS/ICC/XMP 等元数据；
- 全程内存 BytesIO，不落盘、不落库、不写日志/审计/trace。

调用方可通过 payload 内部标记 `_image_sanitized=True` 避免同一请求被重复压缩；
该字段不会被 DiagnoseRequest 接受（extra=ignore），只在服务端内部传递。
"""
from __future__ import annotations

import base64
import binascii
import warnings
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from ..config import settings
from ..core.errors import AppError, ErrorCode

ALLOWED_FORMATS: dict[str, str] = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}
ALLOWED_MEDIA_TYPES = frozenset(ALLOWED_FORMATS.values())
SANITIZED_MEDIA_TYPE = "image/jpeg"
SANITIZED_FLAG = "_image_sanitized"


@dataclass(frozen=True)
class SanitizedImage:
    """净化后的图片（只携带规范化结果，不保留原始 base64/原始元数据）。"""

    image_base64: str
    media_type: str
    width: int
    height: int
    original_format: str
    original_bytes: int
    output_bytes: int


def _too_large(message: str = "图片体积超过限制") -> AppError:
    return AppError(
        message,
        status_code=413,
        code=ErrorCode.IMAGE_TOO_LARGE,
    )


def _invalid(message: str = "图片内容无效或已损坏") -> AppError:
    return AppError(
        message,
        status_code=400,
        code=ErrorCode.INVALID_IMAGE,
    )


def _unsupported(message: str = "仅支持 JPEG/PNG/WebP 图片") -> AppError:
    return AppError(
        message,
        status_code=415,
        code=ErrorCode.UNSUPPORTED_IMAGE_TYPE,
    )


def _detect_magic(raw: bytes) -> str | None:
    """按文件魔数识别真实格式；返回 Pillow 格式名，未知返回 None。"""
    if raw.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "WEBP"
    # 明确识别但不在白名单：用于返回“不支持的类型”而不是泛化的“无效”
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if raw.startswith(b"BM"):
        return "BMP"
    if raw.startswith((b"II*\x00", b"MM\x00*")):
        return "TIFF"
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        return "HEIF"
    return None


def _normalize_declared_media_type(media_type: str | None) -> str | None:
    if media_type is None:
        return None
    declared = media_type.strip().lower()
    if not declared:
        return None
    if declared not in ALLOWED_MEDIA_TYPES:
        raise _unsupported("仅支持 image/jpeg、image/png、image/webp 图片")
    return declared


def sanitize_image_base64(
    image_base64: str,
    media_type: str | None = None,
) -> SanitizedImage:
    """校验并净化单张图片；任何失败均抛 AppError（不含原始输入）。"""
    if not isinstance(image_base64, str):
        raise _invalid("图片数据格式无效")
    declared = _normalize_declared_media_type(media_type)

    if image_base64.lstrip().lower().startswith("data:"):
        raise _invalid("请上传去除 data URL 前缀后的图片 base64")
    encoded = "".join(image_base64.split())
    if not encoded:
        raise _invalid("图片数据不能为空")

    max_encoded = int(settings.image_max_encoded_chars)
    if len(encoded) > max_encoded:
        raise _too_large("图片编码体积超过限制")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise _invalid("图片 base64 编码非法") from exc
    if not raw:
        raise _invalid("图片数据不能为空")
    max_bytes = max(1, int(settings.image_max_bytes))
    if len(raw) > max_bytes:
        raise _too_large("图片体积超过限制")

    detected = _detect_magic(raw)
    if detected is None:
        raise _invalid("无法识别的图片格式或文件已损坏")
    if detected not in ALLOWED_FORMATS:
        raise _unsupported("仅支持 JPEG/PNG/WebP 图片，不支持 GIF/BMP/TIFF/HEIF 等格式")
    detected_media = ALLOWED_FORMATS[detected]
    if declared is not None and declared != detected_media:
        raise _unsupported("图片声明的 MIME 类型与实际格式不一致")

    max_pixels = max(1, int(settings.image_max_pixels))
    max_dimension = max(1, int(settings.image_max_dimension))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(raw)) as probe:
                if probe.format != detected:
                    raise _invalid("图片内容与文件头不一致")
                width, height = probe.size
                if width <= 0 or height <= 0:
                    raise _invalid("图片尺寸无效")
                if width * height > max_pixels:
                    raise _too_large("图片像素或尺寸超过限制")
                if getattr(probe, "is_animated", False) or getattr(probe, "n_frames", 1) > 1:
                    raise _unsupported("不支持动画/多帧图片")
                probe.load()
                image = ImageOps.exif_transpose(probe)

            if image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info
            ):
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background
            elif image.mode != "RGB":
                image = image.convert("RGB")

            if max(image.size) > max_dimension:
                ratio = max_dimension / float(max(image.size))
                new_size = (
                    max(1, int(round(image.size[0] * ratio))),
                    max(1, int(round(image.size[1] * ratio))),
                )
                image = image.resize(new_size, Image.Resampling.LANCZOS)

            out = BytesIO()
            quality = min(95, max(40, int(settings.image_jpeg_quality)))
            image.save(out, format="JPEG", quality=quality, optimize=True)
            sanitized = out.getvalue()
            out_width, out_height = image.size
    except AppError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise _too_large("图片像素或尺寸超过限制") from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise _invalid("图片内容无效或已损坏") from exc

    if not sanitized or _detect_magic(sanitized) != "JPEG":
        raise _invalid("图片净化失败")

    return SanitizedImage(
        image_base64=base64.b64encode(sanitized).decode("ascii"),
        media_type=SANITIZED_MEDIA_TYPE,
        width=out_width,
        height=out_height,
        original_format=detected,
        original_bytes=len(raw),
        output_bytes=len(sanitized),
    )


def sanitize_image_fields(image_base64: str, media_type: str | None = None) -> dict[str, str]:
    """返回可直接写回 payload/tool 参数的净化后字段。"""
    result = sanitize_image_base64(image_base64, media_type)
    return {"image_base64": result.image_base64, "media_type": result.media_type}


def sanitize_image_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """对含图片的请求/任务 payload 做净化；无图片或已净化则原样返回浅拷贝。"""
    data = dict(payload)
    image = data.get("image_base64")
    if not image:
        # 没有图片时不保留无关 media_type，也不改变其它字段
        return data
    if data.get(SANITIZED_FLAG) is True:
        return data
    fields = sanitize_image_fields(str(image), data.get("media_type"))
    data.update(fields)
    data[SANITIZED_FLAG] = True
    return data


__all__ = [
    "ALLOWED_FORMATS",
    "ALLOWED_MEDIA_TYPES",
    "SANITIZED_FLAG",
    "SANITIZED_MEDIA_TYPE",
    "SanitizedImage",
    "sanitize_image_base64",
    "sanitize_image_fields",
    "sanitize_image_payload",
]
