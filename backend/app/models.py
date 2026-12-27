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
    vcodec: str | None = None
    is_audio_only: bool = False
    needs_audio_convert: bool = False
    download_url: str


class SubtitleTrack(BaseModel):
    lang: str
    label: str
    ext: str = "srt"
    is_auto: bool = False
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
    subtitles: list[SubtitleTrack] = Field(default_factory=list)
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
    force_h264: bool = False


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


class PlaylistInspectRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=4096)
    cookies: dict[str, str] | None = None
    limit: int = Field(default=50, ge=1, le=200)


class PlaylistEntryItem(BaseModel):
    index: int
    id: str
    title: str
    url: str
    duration_seconds: float | None = None
    thumbnail: str | None = None
    uploader: str | None = None


class PlaylistInspectResponse(BaseModel):
    is_playlist: bool
    playlist_title: str
    uploader: str | None = None
    total_count: int
    entries: list[PlaylistEntryItem] = Field(default_factory=list)


class UgeSniffRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=4096)
    cookies: dict[str, str] | None = None
    wait_ms: int = Field(default=3500, ge=500, le=12000)
    mobile: bool = False


class UgeImportRequest(BaseModel):
    page_url: str = Field(..., min_length=4, max_length=4096)
    title: str = Field(default="UGE 嗅探媒体", max_length=300)
    user_agent: str | None = None
    cookie: str | None = None
    streams: list[str] = Field(..., min_length=1, max_length=40)


class TranscodeJobCreateRequest(BaseModel):
    token: str = Field(..., min_length=8)
    mode: Literal["mp3", "h264_mp4", "mux_mp4"] = "h264_mp4"
    filename: str | None = None


class TranscodeJobStatus(BaseModel):
    job_id: str
    status: Literal["queued", "running", "completed", "failed"]
    progress_pct: int = 0
    stage: str = ""
    download_url: str | None = None
    error: str | None = None
