"""Validated multimodal image inputs and browser IP weather snapshots (v0.3 parity)."""

from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, model_validator

MAX_IMAGES = 6
MAX_IMAGE_CHARS = 1_600_000
DEFAULT_IMAGE_PROMPT = "请帮我看看这些图片。"

WEATHER_CODES: dict[int, str] = {
    0: "晴朗",
    1: "大部晴朗",
    2: "多云",
    3: "阴天",
    45: "有雾",
    48: "冻雾",
    51: "毛毛细雨",
    53: "中等细雨",
    55: "密集细雨",
    56: "轻冻细雨",
    57: "浓冻细雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "轻冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "小阵雨",
    81: "中阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴小冰雹",
    99: "雷阵雨伴大冰雹",
}


class WeatherSnapshot(BaseModel):
    """Strict browser-provided IP weather snapshot; never authority or raw IP."""

    model_config = ConfigDict(extra="forbid", strict=True)

    city: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")
    country_code: str = Field(pattern=r"^[A-Z]{2}$")
    temperature_c: float = Field(ge=-100.0, le=70.0, allow_inf_nan=False)
    weather_code: StrictInt
    humidity_percent: float = Field(ge=0.0, le=100.0, allow_inf_nan=False)
    wind_speed_kmh: float = Field(ge=0.0, le=500.0, allow_inf_nan=False)
    valid_at: StrictInt = Field(gt=0, le=9_007_199_254_740_991)
    source: Literal["Open-Meteo"]
    location_source: Literal["GeoJS IP"]

    @model_validator(mode="after")
    def _validate_freshness(self) -> WeatherSnapshot:
        age = time.time() - self.valid_at
        if (
            not self.city.strip()
            or self.weather_code not in WEATHER_CODES
            or not -300 <= age <= 3600
        ):
            raise ValueError("Unknown or stale client weather")
        return self

    def format_brief(self) -> str:
        cond = WEATHER_CODES[self.weather_code]
        return (
            f"{self.city.strip()}({self.country_code}) {cond} "
            f"{self.temperature_c:.1f}°C 湿度{self.humidity_percent:.0f}% "
            f"风速{self.wind_speed_kmh:.0f}km/h"
        )


def parse_weather_brief(raw: Any) -> str:
    """Validate optional browser IP weather and return a compact Chinese summary, or empty."""
    if not isinstance(raw, Mapping):
        return ""
    try:
        snap = WeatherSnapshot.model_validate(dict(raw))
    except (ValidationError, ValueError, TypeError):
        return ""
    return snap.format_brief()


def _matches_magic_bytes(mime: str, raw: bytes) -> bool:
    if mime == "data:image/png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "data:image/jpeg":
        return raw.startswith(b"\xff\xd8\xff")
    if mime == "data:image/webp":
        return raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"
    if mime == "data:image/gif":
        return raw.startswith((b"GIF87a", b"GIF89a"))
    return False


def validate_image_data_uris(images: Sequence[str] | None) -> list[str]:
    """Validate inline base64 image data URIs (count, size, magic bytes; blocks SSRF & SVG)."""
    if not images:
        return []
    if len(images) > MAX_IMAGES:
        raise ValueError(f"每条消息最多 {MAX_IMAGES} 张图片")
    validated: list[str] = []
    for item in images:
        if not isinstance(item, str):
            raise ValueError("图片参数格式无效")
        cleaned = item.strip()
        if not cleaned or len(cleaned) > MAX_IMAGE_CHARS:
            raise ValueError("单张图片过大或为空，请压缩后重试")
        mime, sep, encoded = cleaned.partition(";base64,")
        if not sep:
            raise ValueError("图片须为 base64 编码的数据地址")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("图片 base64 编码无效") from None
        if not _matches_magic_bytes(mime, raw):
            raise ValueError("图片类型或文件头无效，仅支持 PNG、JPEG、WebP、GIF")
        validated.append(cleaned)
    return validated


def build_multimodal_user_content(
    message: str,
    images: Sequence[str],
) -> str | list[str | dict[Any, Any]]:
    """Return plain text when no images, or OpenAI-compatible multimodal content blocks."""
    cleaned_text = message.strip()
    if not images:
        return cleaned_text
    text_part = cleaned_text or DEFAULT_IMAGE_PROMPT
    return [
        {"type": "text", "text": text_part},
        *({"type": "image_url", "image_url": {"url": uri}} for uri in images),
    ]
