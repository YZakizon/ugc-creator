from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
)

from app.core.content_prompts import validate_content_prompt_template
from app.core.statuses import BatchStatus, JobStatus


class ContentPromptSettingsUpdate(BaseModel):
    prompt_template: str = Field(min_length=1, max_length=20_000)

    @field_validator("prompt_template")
    @classmethod
    def validate_prompt_template(cls, value: str) -> str:
        return validate_content_prompt_template(value)


class ContentPromptSettingsRead(BaseModel):
    provider: str
    prompt_template: str
    prompt_version: str
    default_prompt_template: str
    supported_placeholders: list[str]


class BatchCreate(BaseModel):
    name: str = Field(default="Untitled batch", min_length=1, max_length=160)
    topics: list[str] = Field(min_length=1, max_length=100)
    default_render_profile_id: UUID | None = None
    target_duration_seconds: int = Field(default=30, ge=5, le=180)
    auto_fit_duration: bool = True

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Batch name cannot be empty")
        return cleaned

    @field_validator("topics")
    @classmethod
    def clean_topics(cls, value: list[str]) -> list[str]:
        topics = [topic.strip() for topic in value if topic.strip()]
        if not topics:
            raise ValueError("At least one topic is required")
        return topics


class TopicCreate(BaseModel):
    topic: str = Field(min_length=1, max_length=5_000)
    render_profile_id: UUID
    target_duration_seconds: int = Field(default=30, ge=5, le=180)
    auto_fit_duration: bool = True

    @field_validator("topic")
    @classmethod
    def clean_topic(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Topic cannot be empty")
        return cleaned


class TopicBulkCreate(BaseModel):
    topics: list[Annotated[str, Field(min_length=1, max_length=5_000)]] = Field(
        min_length=2, max_length=100
    )
    render_profile_id: UUID
    target_duration_seconds: int = Field(default=30, ge=5, le=180)
    auto_fit_duration: bool = True

    @field_validator("topics")
    @classmethod
    def clean_topics(cls, value: list[str]) -> list[str]:
        topics = [topic.strip() for topic in value if topic.strip()]
        if len(topics) < 2:
            raise ValueError("At least two topics are required")
        return topics


class MediaAssetRead(BaseModel):
    id: UUID
    job_id: UUID
    render_attempt_id: UUID | None
    kind: str
    filename: str
    content_type: str | None
    size_bytes: int
    generation_metadata: dict[str, object] | None
    download_url: str
    created_at: datetime


class OnDemandRenderOverrides(BaseModel):
    workflow_controls: dict[str, StrictBool | StrictFloat | StrictInt | StrictStr] = (
        Field(default_factory=dict, max_length=64)
    )
    video_prompt: str | None = Field(default=None, max_length=20_000)
    fps: int | None = Field(default=None, ge=1, le=120)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    duration: int | None = Field(default=None, ge=1, le=180)
    seed: int | None = Field(default=None, ge=0)
    create_video: dict[str, object] = Field(default_factory=dict)

    @field_validator("video_prompt")
    @classmethod
    def clean_video_prompt(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def compact(self) -> dict[str, object]:
        return {
            key: value
            for key, value in self.model_dump().items()
            if value is not None and value != {}
        }


class JobRead(BaseModel):
    id: UUID
    batch_id: UUID
    topic: str
    content_number: int
    status: JobStatus
    render_profile_id: UUID | None
    voice_profile_id: UUID | None
    workflow_template_id: UUID | None
    target_duration_seconds: int
    error_message: str | None
    speech_script: str | None
    hook: str | None
    instagram_metadata: dict[str, object] | None
    tiktok_metadata: dict[str, object] | None
    llm_provider: str | None
    llm_model: str | None
    prompt_version: str | None
    tts_provider: str | None
    tts_voice_id: str | None
    tts_model: str | None
    tts_provider_request_id: str | None
    render_overrides: dict[str, object] = Field(default_factory=dict)
    source_image_asset: MediaAssetRead | None = None
    audio_asset: MediaAssetRead | None = None
    audio_assets: list[MediaAssetRead] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class JobRenderProfileUpdate(BaseModel):
    render_profile_id: UUID


class JobVoiceProfileUpdate(BaseModel):
    voice_profile_id: UUID


class JobWorkflowTemplateUpdate(BaseModel):
    workflow_template_id: UUID


class JobAudioUpload(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1, max_length=35_000_000)
    content_type: str = Field(default="audio/mpeg", min_length=1, max_length=100)


ThumbnailOrientation = Literal[
    "auto", "16:9", "9:16", "3:4", "1:1", "landscape", "portrait"
]


class VideoPostProcessingEdit(BaseModel):
    title: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=12002)
    tags: str = Field(default="", max_length=2000)
    thumbnail_prompt: str = Field(default="", max_length=4000)
    thumbnail_title: str | None = Field(default=None, max_length=200)
    thumbnail_template: Literal[
        "custom",
        "bold",
        "editorial",
        "cinematic",
        "minimal",
        "split",
        "lifestyle",
        "banner",
        "amanda_banner",
        "amanda_panel",
    ] = "custom"
    thumbnail_orientation: ThumbnailOrientation = "auto"
    thumbnail_color: Literal["preserve", "bright", "warm", "studio"] = "preserve"
    selected_thumbnail_id: str | None = Field(default=None, max_length=64)


class VideoThumbnailRequest(VideoPostProcessingEdit):
    timestamp: float = Field(default=0, ge=0, le=86400)
    use_frame: bool = False


class VideoThumbnailUpload(BaseModel):
    filename: str | None = Field(default=None, max_length=255)
    thumbnail_orientation: ThumbnailOrientation = "auto"
    content_type: Literal["image/png", "image/jpeg", "image/webp"]
    content_base64: str = Field(min_length=1, max_length=11_184_812)


class VideoThumbnailRead(BaseModel):
    id: str
    url: str
    filename: str | None = None


class VideoPostProcessingRead(VideoPostProcessingEdit):
    saved: bool = False
    thumbnail_url: str | None = None
    thumbnails: list[VideoThumbnailRead] = Field(default_factory=list)
    thumbnail_status: Literal["queued", "generating", "completed", "failed"] | None = (
        None
    )
    thumbnail_error: str | None = None


class JobImageUpload(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1, max_length=35_000_000)
    content_type: str = Field(default="image/png", min_length=1, max_length=100)


class JobScriptUpdate(BaseModel):
    speech_script: str = Field(min_length=1, max_length=20_000)

    @field_validator("speech_script")
    @classmethod
    def clean_script(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Audio script cannot be empty")
        return cleaned


class JobRenderOverridesUpdate(OnDemandRenderOverrides):
    pass


class JobElevenLabsVoiceAttach(BaseModel):
    voice_id: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=160)
    model: str | None = Field(default=None, max_length=160)
    speed: float = Field(default=1.0, gt=0, le=2)
    stability: float | None = Field(default=0.5, ge=0, le=1)
    similarity: float | None = Field(default=0.75, ge=0, le=1)
    style_exaggeration: float | None = Field(default=0.5, ge=0, le=1)
    output_format: str = Field(default="mp3_44100_128", max_length=80)
    speaker_boost: bool = True

    @field_validator("voice_id", "name")
    @classmethod
    def clean_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value cannot be empty")
        return cleaned


class OnDemandVideoSave(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    render_profile_id: UUID
    workflow_template_id: UUID | None = None
    target_duration_seconds: int = Field(default=30, ge=5, le=180)
    speech_script: str | None = Field(default=None, max_length=20_000)
    render_overrides: OnDemandRenderOverrides = Field(
        default_factory=OnDemandRenderOverrides
    )

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Title cannot be empty")
        return cleaned

    @field_validator("speech_script")
    @classmethod
    def clean_optional_script(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class CreatedVideoRenderRequest(OnDemandVideoSave):
    audio_asset_id: UUID
    source_image_asset_id: UUID


class BatchRead(BaseModel):
    id: UUID
    name: str
    status: BatchStatus
    default_render_profile_id: UUID | None
    target_duration_seconds: int
    auto_fit_duration: bool
    job_count: int
    creation_mode: str = "topic"
    created_at: datetime
    updated_at: datetime
    jobs: list[JobRead] = Field(default_factory=list)


class BatchList(BaseModel):
    items: list[BatchRead]
    total: int
    limit: int
    offset: int


class TopicRead(BaseModel):
    id: UUID
    name: str
    status: BatchStatus
    default_render_profile_id: UUID | None
    target_duration_seconds: int
    auto_fit_duration: bool
    creation_mode: str = "topic"
    content_count: int
    created_at: datetime
    updated_at: datetime
    contents: list[JobRead] = Field(default_factory=list)


class TopicSummaryRead(BaseModel):
    id: UUID
    name: str
    status: BatchStatus
    default_render_profile_id: UUID | None
    target_duration_seconds: int
    auto_fit_duration: bool
    creation_mode: str = "topic"
    content_count: int
    created_at: datetime
    updated_at: datetime


class TopicList(BaseModel):
    items: list[TopicSummaryRead]
    total: int
    limit: int
    offset: int


class ContentList(BaseModel):
    items: list[JobRead]
    total: int
    limit: int
    offset: int


class TopicBulkRead(BaseModel):
    items: list[TopicRead]
    total: int


class DashboardSummary(BaseModel):
    in_progress: int
    ready_to_render: int
    completed_videos: int
    render_profiles: int
    recent_jobs: list[JobRead]


class CharacterCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    slug: str | None = Field(default=None, max_length=180)
    description: str | None = None
    default_voice_profile_id: UUID | None = None
    default_prompt: str | None = None
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def clean_character_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Character name cannot be empty")
        return cleaned


class CharacterRead(BaseModel):
    id: UUID
    name: str
    slug: str
    description: str | None
    default_voice_profile_id: UUID | None
    default_prompt: str | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class VoiceProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    provider: str = Field(min_length=1, max_length=64)
    provider_voice_id: str = Field(min_length=1, max_length=160)
    provider_model: str | None = Field(default=None, max_length=160)
    speed: float = Field(default=1.0, gt=0, le=2)
    stability: float | None = Field(default=0.5, ge=0, le=1)
    similarity: float | None = Field(default=0.75, ge=0, le=1)
    style_exaggeration: float | None = Field(default=0.5, ge=0, le=1)
    extra_settings: dict[str, object] = Field(default_factory=dict)


class VoiceProfileUpdate(VoiceProfileCreate):
    pass


class VoiceProfileRead(BaseModel):
    id: UUID
    name: str
    provider: str
    provider_voice_id: str
    provider_model: str | None
    speed: float
    stability: float | None
    similarity: float | None
    style_exaggeration: float | None
    extra_settings: dict[str, object]
    created_at: datetime
    updated_at: datetime


class RenderProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    character_id: UUID
    voice_profile_id: UUID
    renderer_provider: str = Field(min_length=1, max_length=64)
    render_node_id: UUID | None = None
    workflow_template_id: UUID | None = None
    prompt_template: str = ""
    negative_prompt_template: str | None = None
    default_parameters: dict[str, object] = Field(default_factory=dict)
    parameter_schema: dict[str, object] = Field(default_factory=dict)
    capabilities: dict[str, object] = Field(default_factory=dict)
    is_active: bool = True


class RenderProfileSetupCreate(BaseModel):
    profile_name: str = Field(min_length=1, max_length=160)
    character_name: str = Field(min_length=1, max_length=160)
    voice_profile_id: UUID
    renderer_provider: str = Field(default="comfyui", min_length=1, max_length=64)
    workflow_template_id: UUID | None = None


class RenderProfileUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    character_name: str | None = Field(default=None, min_length=1, max_length=160)
    voice_profile_id: UUID | None = None
    workflow_template_id: UUID | None = None


class RenderProfileRead(BaseModel):
    id: UUID
    name: str
    character_id: UUID
    voice_profile_id: UUID | None
    renderer_provider: str
    render_node_id: UUID | None
    workflow_template_id: UUID | None
    prompt_template: str
    negative_prompt_template: str | None
    default_parameters: dict[str, object]
    parameter_schema: dict[str, object]
    capabilities: dict[str, object]
    is_active: bool
    created_at: datetime
    updated_at: datetime


class CharacterList(BaseModel):
    items: list[CharacterRead]
    total: int


class VoiceProfileList(BaseModel):
    items: list[VoiceProfileRead]
    total: int


class VoicePreviewCreate(BaseModel):
    text: str = Field(min_length=1, max_length=5000)


class VoicePreviewRead(BaseModel):
    id: UUID
    voice_profile_id: UUID
    text: str
    status: Literal["queued", "generating", "completed", "failed"]
    provider: str
    provider_request_id: str | None
    generated_usage_units: int | None
    account_used_units: int | None
    account_limit_units: int | None
    account_remaining_units: int | None
    usage_resets_at_unix: int | None
    usage_unit: str | None
    content_type: str | None
    filename: str | None
    error_message: str | None
    download_url: str | None
    created_at: datetime
    updated_at: datetime


class VoicePreviewList(BaseModel):
    items: list[VoicePreviewRead]
    total: int


class TTSAccountUsageRead(BaseModel):
    provider: str
    configured: bool
    used_units: int | None
    limit_units: int | None
    remaining_units: int | None
    resets_at_unix: int | None
    unit: str


class TTSVoiceRead(BaseModel):
    voice_id: str
    name: str
    category: str | None
    description: str | None
    preview_url: str | None


class TTSVoiceList(BaseModel):
    items: list[TTSVoiceRead]
    total: int


class RenderProfileList(BaseModel):
    items: list[RenderProfileRead]
    total: int


WorkflowValueType = Literal[
    "string",
    "template",
    "integer",
    "number",
    "boolean",
]


class WorkflowParameterBindingCreate(BaseModel):
    semantic_key: str = Field(min_length=1, max_length=64)
    node_id: str = Field(min_length=1, max_length=160)
    input_name: str = Field(min_length=1, max_length=160)
    value_type: WorkflowValueType
    transform: dict[str, object] = Field(default_factory=dict)
    required: bool = True


class WorkflowParameterBindingRead(WorkflowParameterBindingCreate):
    id: UUID


class WorkflowTemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    description: str | None = None
    renderer_provider: Literal["comfyui"] = "comfyui"
    workflow_json: dict[str, object]
    metadata_json: dict[str, object] = Field(default_factory=dict)
    version: int = Field(default=1, ge=1)
    bindings: list[WorkflowParameterBindingCreate] = Field(default_factory=list)


class WorkflowTemplateRead(BaseModel):
    id: UUID
    logical_id: UUID
    name: str
    description: str | None
    renderer_provider: str
    workflow_json: dict[str, object]
    metadata_json: dict[str, object]
    version: int
    checksum: str
    bindings: list[WorkflowParameterBindingRead]
    created_at: datetime
    updated_at: datetime


class WorkflowTemplateList(BaseModel):
    items: list[WorkflowTemplateRead]
    total: int


class WorkflowMediaUpload(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1, max_length=35_000_000)
    input_type: Literal["image", "audio"]


class WorkflowMediaUploadRead(BaseModel):
    asset_key: str
    filename: str
    input_type: Literal["image", "audio"]


class RenderNodeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    base_url: str = Field(min_length=8, max_length=500)
    is_active: bool = True


class RenderNodeRead(RenderNodeCreate):
    id: UUID
    provider: str
    health_status: Literal["unknown", "healthy", "unavailable"]
    health_message: str | None
    health_checked_at: datetime | None
    created_at: datetime
    updated_at: datetime


class RenderNodeList(BaseModel):
    items: list[RenderNodeRead]
    total: int


class RenderedWorkflowControlRead(BaseModel):
    label: str
    node_id: str
    input_name: str
    value: object


class RenderAttemptRead(BaseModel):
    id: UUID
    job_id: UUID
    render_profile_id: UUID
    render_node_id: UUID
    workflow_template_id: UUID
    provider: str
    status: str
    progress: int
    external_job_id: str | None
    error_message: str | None
    output_filename: str | None
    output_deleted_at: datetime | None
    effective_values: dict[str, object] = Field(default_factory=dict)
    rendered_controls: list[RenderedWorkflowControlRead] = Field(default_factory=list)
    submitted_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    assets: list[MediaAssetRead] = Field(default_factory=list)


class RenderAttemptList(BaseModel):
    items: list[RenderAttemptRead]
    total: int
