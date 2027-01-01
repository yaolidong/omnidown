from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, StrictInt

PlatformType = Literal[
    "douyin",
    "xiaohongshu",
    "kuaishou",
    "weibo",
    "twitter_x",
    "bilibili",
    "youtube",
    "weixin",
    "universal",
]
MediaKind = Literal["video", "gallery", "audio"]
AudioFormatType = Literal["mp3", "m4a", "wav", "flac", "opus"]
TranscodeModeType = Literal[
    "mp3",
    "m4a",
    "wav",
    "flac",
    "opus",
    "h264_mp4",
    "mux_mp4",
    "mute_mp4",
    "gif",
]


class MediaVariant(BaseModel):
    member_id: str | None = None
    id: str
    label: str
    format: str
    quality: str
    width: int | None = None
    height: int | None = None
    filesize: int | None = None
    bitrate: int | None = None
    vcodec: str | None = None
    audio_id: str | None = None
    is_audio_only: bool = False
    needs_audio_convert: bool = False
    is_gif_source: bool = False
    download_url: str


class SubtitleTrack(BaseModel):
    lang: str
    label: str
    ext: str = "srt"
    is_auto: bool = False
    token: str | None = None
    download_url: str


class ChapterItem(BaseModel):
    title: str
    start_seconds: float
    end_seconds: float


class SponsorSegment(BaseModel):
    category: str = "sponsor"
    start_seconds: float
    end_seconds: float


class GalleryImage(BaseModel):
    member_id: str | None = None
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
    chapters: list[ChapterItem] = Field(default_factory=list)
    sponsor_segments: list[SponsorSegment] = Field(default_factory=list)
    gallery: list[GalleryImage] = Field(default_factory=list)
    audio_extract_url: str | None = None
    gif_convert_url: str | None = None
    zip_download_url: str | None = None
    danmaku_url: str | None = None
    already_downloaded: bool = False
    archived_outputs: list[str] = Field(default_factory=list)
    extractor_engine: str
    created_at: str
    raw_metadata: dict[str, Any] = Field(default_factory=dict)


class ExtractRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=20000)
    quality_preset: Literal["best", "audio", "manual"] = "best"
    cookies: dict[str, str] | None = None
    force_h264: bool = False
    check_sponsorblock: bool = True
    auto_uge_fallback: bool = True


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


class BrowserCookieImportRequest(BaseModel):
    browser: Literal["chrome", "edge", "chromium", "brave", "firefox", "safari"] = "chrome"
    platforms: list[PlatformType] | None = None


class PlaylistInspectRequest(BaseModel):
    url: str = Field(..., min_length=4, max_length=4096)
    cookies: dict[str, str] | None = None
    limit: int = Field(default=50, ge=1, le=200)
    skip_downloaded: bool = False


class PlaylistEntryItem(BaseModel):
    index: int
    id: str
    title: str
    url: str
    duration_seconds: float | None = None
    thumbnail: str | None = None
    uploader: str | None = None
    already_downloaded: bool = False


class PlaylistInspectResponse(BaseModel):
    is_playlist: bool
    source_kind: Literal["playlist", "profile", "multi_video", "single"] = "playlist"
    playlist_title: str
    uploader: str | None = None
    total_count: int
    skipped_archived_count: int = 0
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
    # Optional for older extensions. Only indices into the selected, uploaded URLs.
    hls_indices: list[StrictInt] = Field(default_factory=list, max_length=40)


class TranscodeJobCreateRequest(BaseModel):
    request_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    token: str = Field(..., min_length=8)
    mode: TranscodeModeType = "h264_mp4"
    filename: str | None = None
    start_time: str | float | None = None
    end_time: str | float | None = None
    subtitle_token: str | None = None
    secondary_subtitle_token: str | None = None
    remove_sponsor: bool = False
    sponsor_segments: list[SponsorSegment] = Field(default_factory=list)
    use_aria2: bool = True


JobStatus = Literal["queued", "running", "completed", "failed", "cancelled", "interrupted"]


class TranscodeJobStatus(BaseModel):
    job_id: str
    status: JobStatus
    error_code: str | None = None
    progress_pct: int = 0
    stage: str = ""
    download_url: str | None = None
    error: str | None = None


class ArchiveMarkRequest(BaseModel):
    output_key: str | None = None
    platform: PlatformType = "universal"
    source_url: str = Field(..., min_length=4, max_length=4096)
    title: str = ""
    author: str = ""
    media_id: str | None = None
