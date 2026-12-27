from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

PlatformType = Literal["douyin", "xiaohongshu", "twitter_x", "universal"]
MediaKind = Literal["video", "gallery", "audio"]


class MediaVariant(BaseModel):
    id: str
    label: str
    format: str
    quality: str
    width: int | None = None
    height: int | None = None
    filesize: int | None = None
    bitrate: int | None = None
    is_audio_only: bool = False
    needs_audio_convert: bool = False
    download_url: str


class GalleryImage(BaseModel):
    index: int
    preview_url: str
    download_url: str
    live_video_url: str | None = None


class ExtractedMedia(BaseModel):
    task_id: str
    platform: PlatformType
    platform_label: str
    source_url: str
    resolved_url: str
    title: str
    author: str
    author_handle: str | None = None
    cover_url: str | None = None
    duration_seconds: float | None = None
    media_kind: MediaKind
    variants: list[MediaVariant] = Field(default_factory=list)
    gallery: list[GalleryImage] = Field(default_factory=list)
    audio_extract_url: str | None = None
    zip_download_url: str | None = None
    extractor_engine: str
    created_at: str
    raw_metadata: dict[str, Any] = Field(default_factory=dict)


class ExtractRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=20000)
    quality_preset: Literal["best", "audio", "manual"] = "best"
    cookies: dict[str, str] | None = None


class ExtractError(BaseModel):
    url: str
    platform: PlatformType
    error: str
    hint: str | None = None


class BatchExtractResponse(BaseModel):
    detected_urls: list[str]
    items: list[ExtractedMedia]
    errors: list[ExtractError]


class CookieUpdateRequest(BaseModel):
    platform: PlatformType
    cookie: str
