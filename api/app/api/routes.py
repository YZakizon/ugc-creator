import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from pathlib import PurePath
from typing import cast
from urllib.parse import quote
from uuid import UUID, uuid4

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response, StreamingResponse
from kombu.exceptions import OperationalError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from app.core.content_prompts import (
    DEFAULT_CONTENT_PROMPT_TEMPLATE,
    SUPPORTED_CONTENT_PROMPT_PLACEHOLDERS,
    content_prompt_version,
)
from app.core.media_naming import generated_media_filename
from app.core.startup import content_generation_configured, speech_generation_configured
from app.core.statuses import JobStatus
from app.core.urls import validate_render_node_url
from app.providers.llm.contracts import LLMProviderError, VideoPostingText
from app.providers.llm.openai_responses import OpenAIResponsesProvider
from app.providers.render.comfyui import ComfyUIProviderError, ComfyUIRenderer
from app.providers.render.comfyui_controls import rendered_ltx_controls
from app.providers.storage.local import LocalStorageProvider, StorageError
from app.providers.tts.contracts import TTSProviderError, TTSUsage
from app.providers.tts.elevenlabs import ElevenLabsTTSProvider
from app.render_repository import RenderExecutionRepository
from app.repositories import (
    BatchRepository,
    ConfigurationRepository,
    VoiceProfileInUseError,
    batch_to_dict,
    character_to_dict,
    job_to_dict,
    render_profile_to_dict,
    topic_summary_to_dict,
    topic_to_dict,
    voice_preview_to_dict,
    voice_profile_to_dict,
    workflow_template_to_dict,
)
from app.schemas import (
    BatchCreate,
    BatchList,
    BatchRead,
    CharacterCreate,
    CharacterList,
    CharacterRead,
    ContentList,
    ContentPromptSettingsRead,
    ContentPromptSettingsUpdate,
    CreatedVideoRenderRequest,
    DashboardSummary,
    JobAudioUpload,
    JobElevenLabsVoiceAttach,
    JobImageUpload,
    JobRead,
    JobRenderOverridesUpdate,
    JobRenderProfileUpdate,
    JobScriptUpdate,
    JobVoiceProfileUpdate,
    JobWorkflowTemplateUpdate,
    OnDemandVideoSave,
    RenderAttemptList,
    RenderAttemptRead,
    RenderNodeCreate,
    RenderNodeList,
    RenderNodeRead,
    RenderProfileCreate,
    RenderProfileList,
    RenderProfileRead,
    RenderProfileSetupCreate,
    RenderProfileUpdate,
    TopicBulkCreate,
    TopicBulkRead,
    TopicCreate,
    TopicList,
    TopicRead,
    TopicSummaryRead,
    TTSAccountUsageRead,
    TTSVoiceList,
    TTSVoiceRead,
    VideoPostProcessingEdit,
    VideoPostProcessingRead,
    VideoThumbnailRequest,
    VideoThumbnailUpload,
    VoicePreviewCreate,
    VoicePreviewList,
    VoicePreviewRead,
    VoiceProfileCreate,
    VoiceProfileList,
    VoiceProfileRead,
    VoiceProfileUpdate,
    WorkflowMediaUpload,
    WorkflowMediaUploadRead,
    WorkflowTemplateCreate,
    WorkflowTemplateList,
    WorkflowTemplateRead,
)
from app.services.media_service import (
    MediaProcessingError,
    capture_video_frame,
    full_hd_video_command,
    prepare_thumbnail_image,
    probe_audio_duration,
    thumbnail_frame_size,
)
from app.services.workflow_service import (
    WorkflowValidationError,
    validate_bindings,
    workflow_checksum,
)
from app.workers.content_tasks import generate_job_content
from app.workers.render_tasks import submit_render
from app.workers.thumbnail_tasks import (
    change_thumbnail_status,
    generate_video_thumbnail,
    thumbnail_keys,
)
from app.workers.tts_tasks import generate_job_tts, generate_voice_preview

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")


def _delete_object_keys(object_keys: tuple[str, ...]) -> None:
    storage = LocalStorageProvider()
    try:
        for object_key in object_keys:
            storage.delete(object_key)
    except StorageError as exc:
        raise HTTPException(
            status_code=503, detail="Media storage is unavailable"
        ) from exc


def content_prompt_settings_read(
    prompt_template: str, prompt_version: str
) -> ContentPromptSettingsRead:
    return ContentPromptSettingsRead(
        provider="openai",
        prompt_template=prompt_template,
        prompt_version=prompt_version,
        default_prompt_template=DEFAULT_CONTENT_PROMPT_TEMPLATE,
        supported_placeholders=list(SUPPORTED_CONTENT_PROMPT_PLACEHOLDERS),
    )


@router.get("/tts-providers/elevenlabs/usage", response_model=TTSAccountUsageRead)
async def get_elevenlabs_usage(request: Request) -> TTSAccountUsageRead:
    if os.getenv("UGC_FAKE_PROVIDERS") == "1":
        usage = TTSUsage(
            account_used_units=125,
            account_limit_units=10_000,
            account_remaining_units=9_875,
        )
        configured = True
    else:
        provider = ElevenLabsTTSProvider()
        if not provider.api_key:
            return TTSAccountUsageRead(
                provider="elevenlabs",
                configured=False,
                used_units=None,
                limit_units=None,
                remaining_units=None,
                resets_at_unix=None,
                unit="characters",
            )
        try:
            usage = await provider.get_account_usage()
            configured = True
        except TTSProviderError:
            repo = cast(
                ConfigurationRepository, request.app.state.configuration_repository
            )
            latest = repo.get_latest_voice_preview_usage()
            if latest is None:
                return TTSAccountUsageRead(
                    provider="elevenlabs",
                    configured=True,
                    used_units=None,
                    limit_units=None,
                    remaining_units=None,
                    resets_at_unix=None,
                    unit="characters",
                )
            usage = TTSUsage(
                account_used_units=latest.account_used_units,
                account_limit_units=latest.account_limit_units,
                account_remaining_units=latest.account_remaining_units,
                resets_at_unix=latest.usage_resets_at_unix,
                unit=latest.usage_unit or "characters",
            )
            configured = True
    return TTSAccountUsageRead(
        provider="elevenlabs",
        configured=configured,
        used_units=usage.account_used_units,
        limit_units=usage.account_limit_units,
        remaining_units=usage.account_remaining_units,
        resets_at_unix=usage.resets_at_unix,
        unit=usage.unit,
    )


@router.get("/tts-providers/elevenlabs/voices", response_model=TTSVoiceList)
async def get_elevenlabs_voices() -> TTSVoiceList:
    if os.getenv("UGC_FAKE_PROVIDERS") == "1":
        items = [
            TTSVoiceRead(
                voice_id="fake-voice-hope",
                name="Hope",
                category="generated",
                description="Deterministic fake ElevenLabs voice.",
                preview_url=None,
            )
        ]
    else:
        provider = ElevenLabsTTSProvider()
        if not provider.api_key:
            return TTSVoiceList(items=[], total=0)
        try:
            voices = await provider.list_voices()
        except TTSProviderError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": exc.category, "message": str(exc)},
            ) from exc
        items = [
            TTSVoiceRead.model_validate(voice, from_attributes=True) for voice in voices
        ]
    return TTSVoiceList(items=items, total=len(items))


def repository(request: Request) -> BatchRepository:
    return cast(BatchRepository, request.app.state.batch_repository)


def configuration_repository(request: Request) -> ConfigurationRepository:
    return cast(ConfigurationRepository, request.app.state.configuration_repository)


async def content_settings_repository(request: Request) -> ConfigurationRepository:
    return cast(ConfigurationRepository, request.app.state.configuration_repository)


@router.get("/settings/content-generation", response_model=ContentPromptSettingsRead)
async def get_content_prompt_settings(
    repo: ConfigurationRepository = Depends(content_settings_repository),
) -> ContentPromptSettingsRead:
    setting = repo.get_content_prompt_setting("openai")
    if setting is None:
        return content_prompt_settings_read(
            DEFAULT_CONTENT_PROMPT_TEMPLATE,
            content_prompt_version(DEFAULT_CONTENT_PROMPT_TEMPLATE),
        )
    return content_prompt_settings_read(setting.prompt_template, setting.prompt_version)


@router.put("/settings/content-generation", response_model=ContentPromptSettingsRead)
async def update_content_prompt_settings(
    payload: ContentPromptSettingsUpdate,
    repo: ConfigurationRepository = Depends(content_settings_repository),
) -> ContentPromptSettingsRead:
    version = content_prompt_version(payload.prompt_template)
    setting = repo.upsert_content_prompt_setting(
        "openai", payload.prompt_template, version
    )
    return content_prompt_settings_read(setting.prompt_template, setting.prompt_version)


def render_repository(request: Request) -> RenderExecutionRepository:
    repo = getattr(request.app.state, "render_repository", None)
    if not isinstance(repo, RenderExecutionRepository):
        raise HTTPException(status_code=503, detail="Render persistence is unavailable")
    return repo


def render_node_read(node: object) -> RenderNodeRead:
    return RenderNodeRead.model_validate(node, from_attributes=True)


def render_attempt_read(attempt: object) -> RenderAttemptRead:
    data = {
        key: getattr(attempt, key)
        for key in (
            "id",
            "job_id",
            "render_profile_id",
            "render_node_id",
            "workflow_template_id",
            "provider",
            "status",
            "progress",
            "external_job_id",
            "error_message",
            "output_filename",
            "output_deleted_at",
            "effective_values",
            "submitted_at",
            "completed_at",
            "created_at",
            "updated_at",
        )
    }
    values = data["effective_values"]
    snapshot = values.get("requested_inputs", {})
    if snapshot:
        public_snapshot = dict(snapshot)
        for kind in ("audio", "source_image"):
            public_snapshot[kind] = {
                key: value
                for key, value in snapshot[kind].items()
                if key != "object_key"
            }
        data["effective_values"] = {**values, "requested_inputs": public_snapshot}
    data["assets"] = [
        {
            "id": asset.id,
            "job_id": asset.job_id,
            "render_attempt_id": asset.render_attempt_id,
            "kind": asset.kind,
            "filename": asset.filename,
            "content_type": asset.content_type,
            "size_bytes": asset.size_bytes,
            "generation_metadata": asset.generation_metadata,
            "download_url": f"/api/v1/assets/{asset.id}/download",
            "created_at": asset.created_at,
        }
        for asset in getattr(attempt, "assets", [])
    ]
    data["rendered_controls"] = rendered_ltx_controls(
        getattr(attempt, "workflow_snapshot", {}),
        getattr(attempt, "binding_snapshot", None),
    )
    return RenderAttemptRead.model_validate(data)


@router.post(
    "/render-nodes", response_model=RenderNodeRead, status_code=status.HTTP_201_CREATED
)
def create_render_node(
    payload: RenderNodeCreate,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> RenderNodeRead:
    try:
        validated_url = validate_render_node_url(payload.base_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return render_node_read(
        repo.create_node(payload.model_copy(update={"base_url": validated_url}))
    )


@router.get("/render-nodes", response_model=RenderNodeList)
def list_render_nodes(
    repo: RenderExecutionRepository = Depends(render_repository),
) -> RenderNodeList:
    items = repo.list_nodes()
    return RenderNodeList(
        items=[render_node_read(item) for item in items], total=len(items)
    )


@router.post("/render-nodes/{node_id}/health", response_model=RenderNodeRead)
async def check_render_node(
    node_id: UUID, repo: RenderExecutionRepository = Depends(render_repository)
) -> RenderNodeRead:
    node = repo.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="Render node not found")
    try:
        healthy = await ComfyUIRenderer(base_url=node.base_url).health_check()
        updated = repo.update_node_health(
            node_id, healthy, None if healthy else "ComfyUI health check failed"
        )
    except ComfyUIProviderError as exc:
        updated = repo.update_node_health(node_id, False, str(exc))
    return render_node_read(updated)


@router.delete("/render-nodes/{node_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_render_node(
    node_id: UUID, repo: RenderExecutionRepository = Depends(render_repository)
) -> None:
    try:
        deleted = repo.delete_node(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Render node not found")


@router.post(
    "/jobs/{job_id}/render",
    response_model=RenderAttemptRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def queue_render(
    job_id: UUID,
    node_id: UUID,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> RenderAttemptRead:
    return _queue_render(repo, job_id, node_id)


@router.post(
    "/jobs/{job_id}/render/queued",
    response_model=RenderAttemptRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def queue_created_video_render(
    job_id: UUID,
    node_id: UUID,
    payload: CreatedVideoRenderRequest,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> RenderAttemptRead:
    return _queue_render(repo, job_id, node_id, payload)


def _queue_render(
    repo: RenderExecutionRepository,
    job_id: UUID,
    node_id: UUID,
    payload: CreatedVideoRenderRequest | None = None,
) -> RenderAttemptRead:
    try:
        attempt = (
            repo.queue_attempt(job_id, node_id, payload)
            if payload is not None
            else repo.queue_attempt(job_id, node_id)
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        submit_render.delay(str(attempt.id))
    except OperationalError:
        if payload is None:
            raise
        logger.warning(
            "Render %s saved for queue recovery after broker failure", attempt.id
        )
    loaded = repo.get_attempt(attempt.id)
    return render_attempt_read(loaded or attempt)


@router.post(
    "/render-attempts/{attempt_id}/cancel",
    response_model=RenderAttemptRead,
)
async def cancel_render_attempt(
    attempt_id: UUID,
    queued_only: bool = False,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> RenderAttemptRead:
    if queued_only:
        try:
            removed = repo.cancel_attempt(attempt_id, queued_only=True)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if removed is None:
            raise HTTPException(status_code=404, detail="Render attempt not found")
        return render_attempt_read(removed)
    try:
        attempt, _job, _profile, node, _template = repo.execution_context(attempt_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if attempt.status in {"completed", "failed", "cancelled"}:
        return render_attempt_read(attempt)
    external_job_id = attempt.external_job_id
    if external_job_id or attempt.submission_started_at:
        renderer = ComfyUIRenderer(
            base_url=node.base_url,
            client_id=attempt.client_id,
        )
        try:
            if not external_job_id and attempt.client_id:
                external_job_id = await renderer.find_submission(attempt.client_id)
                if external_job_id:
                    repo.save_submission(attempt_id, external_job_id, attempt.client_id)
            if external_job_id:
                await renderer.cancel(external_job_id)
        except ComfyUIProviderError as exc:
            raise HTTPException(
                status_code=503,
                detail="ComfyUI render cancellation failed. Try again.",
            ) from exc
    try:
        cancelled = repo.cancel_attempt(
            attempt_id, upstream_cancelled=external_job_id is not None
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if cancelled is None:
        raise HTTPException(status_code=404, detail="Render attempt not found")
    return render_attempt_read(cancelled)


@router.delete(
    "/jobs/{job_id}/failed-render-attempts", status_code=status.HTTP_204_NO_CONTENT
)
def delete_failed_render_attempts(
    job_id: UUID,
    attempt_id: UUID | None = None,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> None:
    repo.delete_failed_attempts(job_id, attempt_id)


@router.get("/render-attempts", response_model=RenderAttemptList)
def list_render_attempts(
    job_id: UUID | None = None,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> RenderAttemptList:
    items = repo.list_attempts(job_id)
    return RenderAttemptList(
        items=[render_attempt_read(item) for item in items], total=len(items)
    )


def _video_post_processing(data: dict[str, object]) -> dict[str, object]:
    stored = data.get("post_processing")
    return dict(stored) if isinstance(stored, dict) else {}


def _thumbnail_expired(data: dict[str, object]) -> bool:
    queued_at = data.get("thumbnail_queued_at")
    return isinstance(queued_at, (int, float)) and time.time() - queued_at > 600


def _post_processing_read(
    asset_id: UUID, data: dict[str, object]
) -> VideoPostProcessingRead:
    names = data.get("thumbnail_names")
    filenames = names if isinstance(names, dict) else {}
    thumbnails = [
        {
            "id": image_id,
            "url": f"/api/v1/assets/{asset_id}/thumbnail?v={image_id}",
            "filename": filenames.get(image_id),
        }
        for image_id in (PurePath(key).stem for key in thumbnail_keys(data))
    ]
    result = {
        **data,
        "thumbnails": thumbnails,
        "thumbnail_url": thumbnails[-1]["url"] if thumbnails else None,
        "saved": "title" in data,
    }
    if data.get("thumbnail_status") in ("queued", "generating") and _thumbnail_expired(
        data
    ):
        result.update(
            thumbnail_status="failed", thumbnail_error="Thumbnail generation timed out."
        )
    return VideoPostProcessingRead.model_validate(result)


def _validate_thumbnail_selection(
    data: dict[str, object], thumbnail_id: str | None
) -> None:
    if thumbnail_id is not None and not any(
        PurePath(key).stem == thumbnail_id for key in thumbnail_keys(data)
    ):
        raise HTTPException(
            status_code=422, detail="The selected thumbnail is unavailable."
        )


@router.get(
    "/assets/{asset_id}/post-processing", response_model=VideoPostProcessingRead
)
def get_video_post_processing(
    asset_id: UUID,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> VideoPostProcessingRead:
    asset = repo.get_asset(asset_id)
    if asset is None or asset.kind != "video":
        raise HTTPException(status_code=404, detail="Video asset not found")
    return _post_processing_read(
        asset_id, _video_post_processing(asset.generation_metadata or {})
    )


@router.put(
    "/assets/{asset_id}/post-processing", response_model=VideoPostProcessingRead
)
def save_video_post_processing(
    asset_id: UUID,
    payload: VideoPostProcessingEdit,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> VideoPostProcessingRead:
    def update(data: dict[str, object]) -> bool:
        _validate_thumbnail_selection(data, payload.selected_thumbnail_id)
        data.update(payload.model_dump())
        return True

    data = repo.update_video_post_processing(asset_id, update)
    if data is None:
        raise HTTPException(status_code=404, detail="Video asset not found")
    return _post_processing_read(asset_id, data)


@router.post(
    "/assets/{asset_id}/post-processing/generate-text", response_model=VideoPostingText
)
async def generate_video_posting_text(
    asset_id: UUID,
    repo: RenderExecutionRepository = Depends(render_repository),
    batch_repo: BatchRepository = Depends(repository),
) -> VideoPostingText:
    asset = await run_in_threadpool(repo.get_asset, asset_id)
    if asset is None or asset.kind != "video":
        raise HTTPException(status_code=404, detail="Video asset not found")
    job = await run_in_threadpool(batch_repo.get_job, asset.job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Video job not found")
    attempt = (
        await run_in_threadpool(repo.get_attempt, asset.render_attempt_id)
        if asset.render_attempt_id
        else None
    )
    values = attempt.effective_values or {} if attempt else {}
    snapshot = values.get("requested_inputs")
    if isinstance(snapshot, dict) and isinstance(snapshot.get("values"), dict):
        values = snapshot["values"]
    topic = str(values.get("topic") or job.topic)
    script = str(values.get("script") or job.speech_script or "")
    video_prompt = str(values.get("video_prompt") or "")
    if os.getenv("UGC_FAKE_PROVIDERS") == "1":
        return VideoPostingText(
            title=topic[:200], description=script[:10000] or topic, hashtags=["#ugc"]
        )
    try:
        return await OpenAIResponsesProvider().generate_video_posting_text(
            topic=topic,
            script=script,
            video_prompt=video_prompt,
        )
    except LLMProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post(
    "/assets/{asset_id}/thumbnail",
    status_code=202,
    response_model=VideoPostProcessingRead,
)
def queue_video_thumbnail(
    asset_id: UUID,
    payload: VideoThumbnailRequest,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> VideoPostProcessingRead:
    request_id = str(uuid4())
    prompt = ""
    if not payload.use_frame:
        title = (payload.thumbnail_title or "").strip() or payload.title.strip()
        if not title:
            raise HTTPException(
                status_code=422,
                detail="Enter a video title before generating a thumbnail.",
            )
        prompt = f"Use this video title as the thumbnail headline: {title}"
        styles = {
            "bold": "High contrast, bold headings, and a simple background.",
            "editorial": "Editorial layout with restrained type and generous spacing.",
            "cinematic": "Cinematic framing and understated type.",
            "minimal": "Sparse composition, negative space, and clean sans-serif type.",
            "split": "Two panels with a clear divider and a shared headline.",
            "lifestyle": "Candid lifestyle framing and understated captions.",
            "banner": (
                "Place a wide headline banner behind the character. Bring them "
                "forward so their silhouette overlaps the banner edge while keeping "
                "the face and headline clearly visible."
            ),
            "amanda_banner": (
                "Use a wide, tilted yellow headline banner across the upper left, "
                "with condensed dark uppercase type and a brush-stroke underline. "
                "Keep the presenter in the foreground on the right, overlapping the "
                "banner’s lower edge without covering the text. Use a deep blue "
                "studio backdrop and let the selected color preset guide lighting "
                "and skin tones."
            ),
            "amanda_panel": (
                "Place a navy rounded headline panel with a thin yellow border on "
                "the left. Use bold, condensed uppercase type with cream and yellow "
                "emphasis. Keep the presenter on the right, overlapping the panel’s "
                "edge. Leave the panel legible and use only the supplied headline."
            ),
        }
        if style := styles.get(payload.thumbnail_template):
            prompt = f"{prompt}\nStyle: {style}"
        color_presets = {
            "preserve": (
                "Match the reference image’s color palette, white balance, skin tones, "
                "lighting, and exposure. Do not apply a color grade."
            ),
            "bright": (
                "Bright neutral whites, soft window light, and true-to-life skin tones."
            ),
            "warm": (
                "Soft warm-neutral daylight and subtle beige accents. "
                "Avoid orange casts or redness in skin."
            ),
            "studio": (
                "Neutral gray or white studio backdrop with a softbox key and gentle "
                "fill. Preserve natural skin tones and controlled highlights."
            ),
        }
        prompt = (
            f"{prompt}\nColor and lighting: {color_presets[payload.thumbnail_color]}"
        )
        if payload.thumbnail_color != "preserve":
            prompt += (
                " Preserve natural skin texture. Avoid red casts, heavy saturation, "
                "glossy skin, and clipped highlights."
            )
        if extra_prompt := payload.thumbnail_prompt.strip():
            prompt = f"{prompt}\nAdditional visual direction: {extra_prompt}"
    if prompt and not (
        os.getenv("OPENAI_API_KEY") or os.getenv("UGC_FAKE_PROVIDERS") == "1"
    ):
        raise HTTPException(
            status_code=422, detail="Configure OpenAI to edit thumbnails with a prompt."
        )

    def update(data: dict[str, object]) -> bool:
        if data.get("thumbnail_status") in (
            "queued",
            "generating",
        ) and not _thumbnail_expired(data):
            raise HTTPException(
                status_code=409, detail="Thumbnail generation is already in progress"
            )
        _validate_thumbnail_selection(data, payload.selected_thumbnail_id)
        data.update(payload.model_dump(exclude={"timestamp", "use_frame"}))
        data.update(
            thumbnail_request_id=request_id,
            thumbnail_status="queued",
            thumbnail_reference_id=payload.selected_thumbnail_id,
            thumbnail_output_orientation=payload.thumbnail_orientation,
            thumbnail_queued_at=time.time(),
            thumbnail_error=None,
        )
        return True

    data = repo.update_video_post_processing(asset_id, update)
    if data is None:
        raise HTTPException(status_code=404, detail="Video asset not found")
    try:
        generate_video_thumbnail.delay(
            str(asset_id), request_id, payload.timestamp, prompt
        )
    except OperationalError as exc:
        repo.update_video_post_processing(
            asset_id,
            lambda current: change_thumbnail_status(
                current,
                request_id,
                "queued",
                thumbnail_status="failed",
                thumbnail_error="Thumbnail could not be queued.",
            ),
        )
        raise HTTPException(
            status_code=503, detail="Thumbnail could not be queued"
        ) from exc
    return _post_processing_read(asset_id, data)


@router.post(
    "/assets/{asset_id}/thumbnail/upload", response_model=VideoPostProcessingRead
)
def upload_video_thumbnail(
    asset_id: UUID,
    payload: VideoThumbnailUpload,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> VideoPostProcessingRead:
    asset = repo.get_asset(asset_id)
    if asset is None or asset.kind != "video":
        raise HTTPException(status_code=404, detail="Video asset not found")
    try:
        image = base64.b64decode(payload.content_base64, validate=True)
        if len(image) > 8 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Choose an image under 8 MB.")
        frame = capture_video_frame(LocalStorageProvider().get(asset.object_key), 0)
        png = prepare_thumbnail_image(
            image,
            payload.content_type,
            thumbnail_frame_size(frame, payload.thumbnail_orientation),
        )
    except StorageError as exc:
        raise HTTPException(
            status_code=503, detail="Video media is unavailable."
        ) from exc
    except (ValueError, MediaProcessingError) as exc:
        raise HTTPException(
            status_code=422, detail="Could not read the uploaded image."
        ) from exc

    thumbnail_id = str(uuid4())
    key = f"video-thumbnails/{asset_id}/{thumbnail_id}.png"
    storage = LocalStorageProvider()

    def update(data: dict[str, object]) -> bool:
        if data.get("thumbnail_status") in (
            "queued",
            "generating",
        ) and not _thumbnail_expired(data):
            raise HTTPException(
                status_code=409, detail="Wait for thumbnail generation to finish."
            )
        names = data.get("thumbnail_names")
        filenames = dict(names) if isinstance(names, dict) else {}
        if payload.filename:
            filenames[thumbnail_id] = PurePath(payload.filename.replace("\\", "/")).name
        data.update(
            thumbnail_names=filenames,
            thumbnail_keys=[*thumbnail_keys(data), key],
            selected_thumbnail_id=thumbnail_id,
            thumbnail_status="completed",
            thumbnail_error=None,
            thumbnail_request_id=None,
        )
        return True

    try:
        storage.put(key, png)
        try:
            data = repo.update_video_post_processing(asset_id, update)
            if data is None:
                raise HTTPException(status_code=404, detail="Video asset not found")
        except Exception:
            storage.delete(key)
            raise
    except (StorageError, OSError) as exc:
        raise HTTPException(
            status_code=503, detail="Thumbnail storage is unavailable."
        ) from exc
    return _post_processing_read(asset_id, data)


@router.get("/assets/{asset_id}/thumbnail")
def download_video_thumbnail(
    asset_id: UUID,
    download: bool = False,
    repo: RenderExecutionRepository = Depends(render_repository),
    v: str | None = None,
) -> Response:
    asset = repo.get_asset(asset_id)
    if asset is None or asset.kind != "video":
        raise HTTPException(status_code=404, detail="Video asset not found")
    keys = thumbnail_keys(_video_post_processing(asset.generation_metadata or {}))
    key = (
        next((key for key in keys if PurePath(key).stem == v), None)
        if v is not None
        else (keys[-1] if keys else None)
    )
    if key is None:
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    try:
        content = LocalStorageProvider().get(key)
    except StorageError as exc:
        raise HTTPException(status_code=503, detail="Thumbnail is unavailable") from exc
    return Response(
        content,
        media_type="image/png",
        headers={
            "Content-Disposition": "attachment" if download else "inline",
            "Cache-Control": "no-store",
        },
    )


@router.delete("/assets/{asset_id}/thumbnail", response_model=VideoPostProcessingRead)
def delete_video_thumbnails(
    asset_id: UUID,
    repo: RenderExecutionRepository = Depends(render_repository),
    v: str | None = None,
) -> VideoPostProcessingRead:
    removed: list[str] = []

    def update(data: dict[str, object]) -> bool:
        if data.get("thumbnail_status") in (
            "queued",
            "generating",
        ) and not _thumbnail_expired(data):
            raise HTTPException(
                status_code=409, detail="Wait for thumbnail generation to finish."
            )
        keys = thumbnail_keys(data)
        removed.extend(key for key in keys if v is None or PurePath(key).stem == v)
        if v is not None and not removed:
            raise HTTPException(status_code=404, detail="Thumbnail not found")
        remaining = [key for key in keys if key not in removed]
        names = data.get("thumbnail_names")
        if isinstance(names, dict):
            data["thumbnail_names"] = {
                PurePath(key).stem: names[PurePath(key).stem]
                for key in remaining
                if PurePath(key).stem in names
            }
        data.pop("thumbnail_key", None)
        data.update(
            thumbnail_keys=remaining,
            thumbnail_status="completed" if remaining else None,
            thumbnail_error=None,
            thumbnail_request_id=None,
        )
        if v is None or data.get("selected_thumbnail_id") == v:
            data["selected_thumbnail_id"] = None
        return True

    data = repo.update_video_post_processing(asset_id, update)
    if data is None:
        raise HTTPException(status_code=404, detail="Video asset not found")
    _delete_object_keys(tuple(removed))
    return _post_processing_read(asset_id, data)


@router.get("/assets/{asset_id}/download")
def download_asset(
    asset_id: UUID,
    inline: bool = Query(default=False),
    repo: RenderExecutionRepository = Depends(render_repository),
) -> Response:
    asset = repo.get_asset(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Media asset not found")
    try:
        content = LocalStorageProvider().get(asset.object_key)
    except StorageError as exc:
        raise HTTPException(
            status_code=503, detail="Media asset is unavailable"
        ) from exc
    return Response(
        content=content,
        media_type=asset.content_type or "application/octet-stream",
        headers={
            "Content-Disposition": (
                f'{"inline" if inline else "attachment"}; filename="{asset.filename}"'
            )
        },
    )


class _VideoExportResponse(StreamingResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        cleanup, self.background = self.background, None
        try:
            await super().__call__(scope, receive, send)
        finally:
            if cleanup is not None:
                await cleanup()


@router.get("/assets/{asset_id}/download-1080p")
async def download_full_hd_video(
    asset_id: UUID,
    request: Request,
    repo: RenderExecutionRepository = Depends(render_repository),
) -> StreamingResponse:
    asset = await run_in_threadpool(repo.get_asset, asset_id)
    if asset is None or asset.kind != "video":
        raise HTTPException(status_code=404, detail="Video asset not found")

    capacity: asyncio.BoundedSemaphore = request.app.state.video_export_capacity
    if capacity.locked():
        raise HTTPException(
            status_code=503,
            detail="A 1080p export is already running. Try again when it finishes.",
            headers={"Retry-After": "15"},
        )
    await capacity.acquire()
    process: asyncio.subprocess.Process | None = None
    deadline: asyncio.TimerHandle | None = None
    released = False

    def kill_encoder() -> None:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

    async def stop_encoder() -> None:
        nonlocal released
        if released:
            return
        released = True
        with anyio.CancelScope(shield=True):
            if deadline is not None:
                deadline.cancel()
            if process is not None:
                kill_encoder()
                await process.communicate()
            capacity.release()

    try:
        source = await run_in_threadpool(
            LocalStorageProvider().get_path, asset.object_key
        )
        command = await run_in_threadpool(full_hd_video_command, source)
        with anyio.CancelScope(shield=True):
            encoder = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        process = encoder
        deadline = asyncio.get_running_loop().call_later(300, kill_encoder)
        stdout = encoder.stdout
        assert stdout is not None
        first_chunk = await asyncio.wait_for(stdout.read(65536), timeout=60)
        if not first_chunk:
            raise MediaProcessingError("Video conversion produced no output")
    except BaseException as exc:
        await stop_encoder()
        if isinstance(exc, StorageError):
            raise HTTPException(
                status_code=503, detail="Video asset is unavailable"
            ) from exc
        if isinstance(exc, TimeoutError):
            raise HTTPException(
                status_code=504, detail="Video conversion timed out"
            ) from exc
        if isinstance(exc, (OSError, MediaProcessingError)):
            raise HTTPException(
                status_code=422, detail="Video could not be converted"
            ) from exc
        raise

    async def stream_video() -> AsyncIterator[bytes]:
        try:
            yield first_chunk
            while chunk := await asyncio.wait_for(stdout.read(65536), timeout=120):
                yield chunk
            if await encoder.wait():
                raise MediaProcessingError("Video conversion did not complete")
        finally:
            await stop_encoder()

    filename = f"{PurePath(asset.filename).stem}-1080p.mp4"
    disposition = f"attachment; filename*=UTF-8''{quote(filename, safe='')}"
    return _VideoExportResponse(
        stream_video(),
        media_type="video/mp4",
        background=BackgroundTask(stop_encoder),
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "no-store",
        },
    )


@router.delete("/assets/{asset_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_media_asset(
    asset_id: UUID,
    request: Request,
    batch_repo: BatchRepository = Depends(repository),
) -> None:
    repo = getattr(request.app.state, "render_repository", None)
    asset = (
        repo.get_asset(asset_id)
        if isinstance(repo, RenderExecutionRepository)
        else None
    )
    if asset is None:
        try:
            deleted_audio = batch_repo.delete_job_audio_asset(asset_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if deleted_audio is None:
            raise HTTPException(status_code=404, detail="Media asset not found")
        object_key, _job = deleted_audio
        try:
            LocalStorageProvider().delete(object_key)
        except StorageError as exc:
            raise HTTPException(
                status_code=503, detail="Media storage cleanup is incomplete"
            ) from exc
        return
    if asset.kind in {"audio", "audio_archive"} and asset.render_attempt_id is None:
        try:
            deleted_audio = batch_repo.delete_job_audio_asset(asset_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if deleted_audio is None:
            raise HTTPException(status_code=404, detail="Media asset not found")
        object_key, _job = deleted_audio
        try:
            LocalStorageProvider().delete(object_key)
        except StorageError as exc:
            raise HTTPException(
                status_code=503, detail="Media storage cleanup is incomplete"
            ) from exc
        return
    if asset.kind != "video" or asset.render_attempt_id is None:
        raise HTTPException(
            status_code=422, detail="Only generated audio or video can be deleted"
        )
    if not isinstance(repo, RenderExecutionRepository):
        raise HTTPException(status_code=503, detail="Render persistence is unavailable")
    attempt = repo.get_attempt(asset.render_attempt_id)
    if attempt is None or attempt.status != "completed":
        raise HTTPException(
            status_code=409, detail="Video cannot be deleted before rendering completes"
        )
    try:
        deleted = repo.delete_video_asset(asset_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Media asset not found")
    try:
        storage = LocalStorageProvider()
        storage.delete(asset.object_key)
        for thumbnail_key in thumbnail_keys(
            _video_post_processing(asset.generation_metadata or {})
        ):
            storage.delete(thumbnail_key)
    except StorageError as exc:
        raise HTTPException(
            status_code=503, detail="Media storage cleanup is incomplete"
        ) from exc


@router.post("/batches", response_model=BatchRead, status_code=status.HTTP_201_CREATED)
def create_batch(
    payload: BatchCreate,
    repo: BatchRepository = Depends(repository),
    configuration_repo: ConfigurationRepository = Depends(configuration_repository),
) -> BatchRead:
    if len(payload.topics) != 1:
        raise HTTPException(
            status_code=422,
            detail=(
                "Legacy batch creation accepts one topic. Use /api/v1/topics/bulk "
                "to create multiple independent topics."
            ),
        )
    if payload.default_render_profile_id is not None:
        profile = configuration_repo.get_render_profile(
            payload.default_render_profile_id
        )
        if profile is None:
            raise HTTPException(status_code=422, detail="Render profile not found")
        if profile.voice_profile_id is None:
            raise HTTPException(
                status_code=422,
                detail="Render profile requires a connected voice profile",
            )
    return BatchRead.model_validate(batch_to_dict(repo.create_batch(payload)))


@router.get("/batches", response_model=BatchList)
def list_batches(
    repo: BatchRepository = Depends(repository),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> BatchList:
    batches, total = repo.list_batches(limit, offset)
    return BatchList(
        items=[BatchRead.model_validate(batch_to_dict(batch)) for batch in batches],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/batches/{batch_id}", response_model=BatchRead)
def get_batch(batch_id: UUID, repo: BatchRepository = Depends(repository)) -> BatchRead:
    batch = repo.get_batch(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    return BatchRead.model_validate(batch_to_dict(batch))


@router.post("/topics", response_model=TopicRead, status_code=status.HTTP_201_CREATED)
def create_topic(
    payload: TopicCreate,
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> TopicRead:
    profile = config_repo.get_render_profile(payload.render_profile_id)
    if profile is None or not profile.is_active:
        raise HTTPException(status_code=422, detail="Active render profile not found")
    if profile.voice_profile_id is None:
        raise HTTPException(
            status_code=422,
            detail="Render profile requires a connected voice profile",
        )
    title = payload.topic.splitlines()[0].strip()[:160] or "Untitled topic"
    topic = repo.create_batch(
        BatchCreate(
            name=title,
            topics=[payload.topic],
            default_render_profile_id=payload.render_profile_id,
            target_duration_seconds=payload.target_duration_seconds,
            auto_fit_duration=payload.auto_fit_duration,
        )
    )
    return TopicRead.model_validate(topic_to_dict(topic))


@router.post(
    "/topics/bulk",
    response_model=TopicBulkRead,
    status_code=status.HTTP_201_CREATED,
)
def create_topics(
    payload: TopicBulkCreate,
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> TopicBulkRead:
    profile = config_repo.get_render_profile(payload.render_profile_id)
    if profile is None or not profile.is_active:
        raise HTTPException(status_code=422, detail="Active render profile not found")
    if profile.voice_profile_id is None:
        raise HTTPException(
            status_code=422,
            detail="Render profile requires a connected voice profile",
        )
    topics = repo.create_topics(payload)
    items = [TopicRead.model_validate(topic_to_dict(topic)) for topic in topics]
    return TopicBulkRead(items=items, total=len(items))


@router.get("/topics", response_model=TopicList)
def list_topics(
    repo: BatchRepository = Depends(repository),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> TopicList:
    topics, total = repo.list_topics(limit, offset)
    return TopicList(
        items=[
            TopicSummaryRead.model_validate(topic_summary_to_dict(topic))
            for topic in topics
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


def _validate_on_demand_profile(
    render_profile_id: UUID, config_repo: ConfigurationRepository
) -> object:
    profile = config_repo.get_render_profile(render_profile_id)
    if profile is None or not profile.is_active:
        raise HTTPException(status_code=422, detail="Active render profile not found")
    return profile


def _workflow_for_on_demand_payload(
    payload: OnDemandVideoSave,
    profile: object,
    config_repo: ConfigurationRepository,
) -> object | None:
    workflow_template_id = payload.workflow_template_id or getattr(
        profile, "workflow_template_id"
    )
    if workflow_template_id is None:
        return None
    workflow = config_repo.get_workflow_template(workflow_template_id)
    if workflow is None:
        raise HTTPException(status_code=404, detail="Workflow template not found")
    if workflow.renderer_provider != getattr(profile, "renderer_provider"):
        raise HTTPException(
            status_code=422,
            detail="Workflow provider does not match the render profile provider",
        )
    return workflow


@router.get("/on-demand-videos", response_model=TopicList)
def list_on_demand_videos(
    repo: BatchRepository = Depends(repository),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> TopicList:
    videos, total = repo.list_on_demand_videos(limit, offset)
    return TopicList(
        items=[
            TopicSummaryRead.model_validate(topic_summary_to_dict(video))
            for video in videos
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/on-demand-videos",
    response_model=TopicRead,
    status_code=status.HTTP_201_CREATED,
)
def create_on_demand_video(
    payload: OnDemandVideoSave,
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> TopicRead:
    profile = _validate_on_demand_profile(payload.render_profile_id, config_repo)
    workflow = _workflow_for_on_demand_payload(payload, profile, config_repo)
    topic = repo.create_on_demand_video(
        title=payload.title,
        render_profile_id=payload.render_profile_id,
        voice_profile_id=getattr(profile, "voice_profile_id"),
        workflow_template_id=getattr(workflow, "id", None),
        target_duration_seconds=payload.target_duration_seconds,
        speech_script=payload.speech_script,
        render_overrides=payload.render_overrides.compact(),
    )
    return TopicRead.model_validate(topic_to_dict(topic))


@router.put("/on-demand-videos/{topic_id}", response_model=TopicRead)
def update_on_demand_video(
    topic_id: UUID,
    payload: OnDemandVideoSave,
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> TopicRead:
    profile = _validate_on_demand_profile(payload.render_profile_id, config_repo)
    workflow = _workflow_for_on_demand_payload(payload, profile, config_repo)
    existing = repo.get_batch(topic_id)
    existing_job = (
        min(existing.jobs, key=lambda item: item.content_number)
        if existing is not None and existing.jobs
        else None
    )
    current_profile_id = (
        existing_job.render_profile_id if existing_job is not None else None
    )
    voice_profile_id = (
        existing_job.voice_profile_id
        if existing_job is not None
        and existing_job.voice_profile_id is not None
        and current_profile_id == payload.render_profile_id
        else getattr(profile, "voice_profile_id")
    )
    try:
        topic = repo.update_on_demand_video(
            topic_id,
            title=payload.title,
            render_profile_id=payload.render_profile_id,
            voice_profile_id=voice_profile_id,
            workflow_template_id=getattr(workflow, "id", None),
            target_duration_seconds=payload.target_duration_seconds,
            speech_script=payload.speech_script,
            render_overrides=payload.render_overrides.compact(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if topic is None:
        raise HTTPException(status_code=404, detail="Created video not found")
    return TopicRead.model_validate(topic_to_dict(topic))


@router.post(
    "/on-demand-videos/{topic_id}/clone",
    response_model=TopicRead,
    status_code=status.HTTP_201_CREATED,
)
def clone_on_demand_video(
    topic_id: UUID, repo: BatchRepository = Depends(repository)
) -> TopicRead:
    topic = repo.clone_on_demand_video(topic_id)
    if topic is None:
        raise HTTPException(status_code=404, detail="Created video not found")
    return TopicRead.model_validate(topic_to_dict(topic))


@router.get("/topics/{topic_id}", response_model=TopicRead)
def get_topic(topic_id: UUID, repo: BatchRepository = Depends(repository)) -> TopicRead:
    topic = repo.get_batch(topic_id)
    if topic is None:
        raise HTTPException(status_code=404, detail="Topic not found")
    return TopicRead.model_validate(topic_to_dict(topic))


@router.get("/topics/{topic_id}/contents", response_model=ContentList)
def list_topic_contents(
    topic_id: UUID,
    repo: BatchRepository = Depends(repository),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ContentList:
    result = repo.list_topic_contents(topic_id, limit, offset)
    if result is None:
        raise HTTPException(status_code=404, detail="Topic not found")
    contents, total = result
    return ContentList(
        items=[JobRead.model_validate(job_to_dict(content)) for content in contents],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/topics/{topic_id}/contents",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def generate_more_content(
    topic_id: UUID, repo: BatchRepository = Depends(repository)
) -> JobRead:
    if repo.get_batch(topic_id) is None:
        raise HTTPException(status_code=404, detail="Topic not found")
    if not content_generation_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "provider_not_configured",
                "provider": "openai",
                "message": (
                    "OpenAI is not configured. Configure it before generating more "
                    "content."
                ),
                "retriable": False,
            },
        )
    content = repo.create_content(topic_id)
    if content is None:
        raise HTTPException(status_code=404, detail="Topic has no source content")
    queued = repo.queue_job_for_content(content.id)
    if queued is None:
        raise HTTPException(status_code=404, detail="Content not found")
    try:
        generate_job_content.delay(str(content.id))
    except Exception as exc:
        repo.discard_unstarted_content(content.id)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "provider_unavailable",
                "provider": "celery",
                "message": "Content could not be queued. Try again.",
                "retriable": True,
            },
        ) from exc
    return JobRead.model_validate(job_to_dict(queued))


@router.delete("/topics/{topic_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_topic(
    topic_id: UUID, repo: BatchRepository = Depends(repository)
) -> Response:
    try:
        deleted = repo.delete_topic(topic_id, _delete_object_keys)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Topic not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/contents/{content_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_content(
    content_id: UUID, repo: BatchRepository = Depends(repository)
) -> Response:
    try:
        deleted = repo.delete_content(content_id, _delete_object_keys)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Content not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/jobs/{job_id}", response_model=JobRead)
def get_job(job_id: UUID, repo: BatchRepository = Depends(repository)) -> JobRead:
    job = repo.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(job))


@router.patch("/jobs/{job_id}/script", response_model=JobRead)
def update_job_script(
    job_id: UUID,
    payload: JobScriptUpdate,
    repo: BatchRepository = Depends(repository),
) -> JobRead:
    try:
        job = repo.update_job_script(job_id, payload.speech_script)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(job))


@router.patch("/jobs/{job_id}/render-overrides", response_model=JobRead)
def update_job_render_overrides(
    job_id: UUID,
    payload: JobRenderOverridesUpdate,
    repo: BatchRepository = Depends(repository),
) -> JobRead:
    try:
        job = repo.update_job_render_overrides(job_id, payload.compact())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(job))


@router.post("/jobs/{job_id}/elevenlabs-voice", response_model=JobRead)
def attach_elevenlabs_voice(
    job_id: UUID,
    payload: JobElevenLabsVoiceAttach,
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> JobRead:
    job = repo.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    existing_profiles, _total = config_repo.list_voice_profiles()
    desired_extra_settings = {
        "voice_name": payload.name,
        "output_format": payload.output_format,
        "use_speaker_boost": payload.speaker_boost,
        "internal_create_video": True,
    }
    profile = next(
        (
            item
            for item in existing_profiles
            if item.provider == "elevenlabs"
            and item.provider_voice_id == payload.voice_id
            and item.provider_model == payload.model
            and item.speed == payload.speed
            and item.stability == payload.stability
            and item.similarity == payload.similarity
            and item.style_exaggeration == payload.style_exaggeration
            and item.extra_settings.get("output_format") == payload.output_format
            and item.extra_settings.get("use_speaker_boost") == payload.speaker_boost
        ),
        None,
    )
    if profile is None:
        profile = config_repo.create_voice_profile(
            VoiceProfileCreate(
                name=f"{payload.name} · Create Video",
                provider="elevenlabs",
                provider_voice_id=payload.voice_id,
                provider_model=payload.model,
                speed=payload.speed,
                stability=payload.stability,
                similarity=payload.similarity,
                style_exaggeration=payload.style_exaggeration,
                extra_settings=desired_extra_settings,
            )
        )
    try:
        updated = repo.update_job_voice_profile(job_id, profile.id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(updated))


@router.patch("/jobs/{job_id}/audio/{asset_id}/active", response_model=JobRead)
def select_job_audio(
    job_id: UUID,
    asset_id: UUID,
    repo: BatchRepository = Depends(repository),
) -> JobRead:
    try:
        job = repo.select_job_audio(job_id, asset_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(job))


@router.patch("/jobs/{job_id}/render-profile", response_model=JobRead)
def update_job_render_profile(
    job_id: UUID,
    payload: JobRenderProfileUpdate,
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> JobRead:
    job = repo.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in {
        JobStatus.QUEUED.value,
        JobStatus.SUBMITTING_RENDER.value,
        JobStatus.RENDERING.value,
        JobStatus.DOWNLOADING_OUTPUT.value,
    }:
        raise HTTPException(
            status_code=409,
            detail="Render profile cannot change while this job is active",
        )
    profile = config_repo.get_render_profile(payload.render_profile_id)
    if profile is None or not profile.is_active:
        raise HTTPException(status_code=422, detail="Active render profile not found")
    current_profile = (
        config_repo.get_render_profile(job.render_profile_id)
        if job.render_profile_id
        else None
    )
    current_voice_id = job.voice_profile_id or (
        current_profile.voice_profile_id if current_profile else None
    )
    updated = repo.update_job_render_profile(
        job,
        profile,
        archive_audio=current_voice_id != profile.voice_profile_id,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(updated))


@router.patch("/jobs/{job_id}/voice-profile", response_model=JobRead)
def update_job_voice_profile(
    job_id: UUID,
    payload: JobVoiceProfileUpdate,
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> JobRead:
    job = repo.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in {
        JobStatus.GENERATING_TTS.value,
        JobStatus.QUEUED.value,
        JobStatus.SUBMITTING_RENDER.value,
        JobStatus.RENDERING.value,
        JobStatus.DOWNLOADING_OUTPUT.value,
    }:
        raise HTTPException(
            status_code=409,
            detail=("Voice profile cannot change while speech or video is active"),
        )
    voice = config_repo.get_voice_profile(payload.voice_profile_id)
    if voice is None:
        raise HTTPException(status_code=422, detail="Voice profile not found")
    profile = (
        config_repo.get_render_profile(job.render_profile_id)
        if job.render_profile_id
        else None
    )
    current_voice_id = job.voice_profile_id or (
        profile.voice_profile_id if profile else None
    )
    if current_voice_id == voice.id:
        return JobRead.model_validate(job_to_dict(job))
    try:
        updated = repo.update_job_voice_profile(job_id, voice.id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(updated))


@router.patch("/jobs/{job_id}/workflow-template", response_model=JobRead)
def update_job_workflow_template(
    job_id: UUID,
    payload: JobWorkflowTemplateUpdate,
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> JobRead:
    job = repo.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in {
        JobStatus.QUEUED.value,
        JobStatus.SUBMITTING_RENDER.value,
        JobStatus.RENDERING.value,
        JobStatus.DOWNLOADING_OUTPUT.value,
    }:
        raise HTTPException(
            status_code=409,
            detail="Workflow cannot change while this job is active",
        )
    workflow = config_repo.get_workflow_template(payload.workflow_template_id)
    if workflow is None:
        raise HTTPException(status_code=422, detail="Workflow not found")
    profile = (
        config_repo.get_render_profile(job.render_profile_id)
        if job.render_profile_id
        else None
    )
    if profile is None:
        raise HTTPException(status_code=422, detail="Job has no render profile")
    if workflow.renderer_provider != profile.renderer_provider:
        raise HTTPException(
            status_code=422,
            detail="Workflow provider does not match the render profile provider",
        )
    updated = repo.update_job_workflow_template(job_id, workflow.id)
    if updated is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(updated))


@router.post("/jobs/{job_id}/audio", response_model=JobRead)
def upload_job_audio(
    job_id: UUID,
    payload: JobAudioUpload,
    repo: BatchRepository = Depends(repository),
) -> JobRead:
    job = repo.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in {
        JobStatus.GENERATING_TTS.value,
        JobStatus.QUEUED.value,
        JobStatus.SUBMITTING_RENDER.value,
        JobStatus.RENDERING.value,
        JobStatus.DOWNLOADING_OUTPUT.value,
    }:
        raise HTTPException(
            status_code=409,
            detail="Audio cannot change while speech or video is active",
        )
    source_filename = PurePath(payload.filename).name
    if not source_filename or source_filename in {".", ".."}:
        raise HTTPException(status_code=422, detail="A safe audio filename is required")
    if not payload.content_type.lower().startswith("audio/"):
        raise HTTPException(status_code=422, detail="Select a supported audio file")
    try:
        content = base64.b64decode(payload.content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(
            status_code=422, detail="Audio content is not valid base64"
        ) from exc
    if not content:
        raise HTTPException(status_code=422, detail="Audio file cannot be empty")
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(
            status_code=413, detail="Audio file must be 25 MB or smaller"
        )
    try:
        duration_seconds = probe_audio_duration(content, source_filename)
    except MediaProcessingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    extension = PurePath(source_filename).suffix.lstrip(".") or "mp3"
    assets = job.__dict__.get("media_assets", [])
    audio_number = sum(asset.kind in {"audio", "audio_archive"} for asset in assets) + 1
    filename = generated_media_filename(
        job.topic, job.content_number, audio_number, extension
    )
    object_key = f"topics/{job.batch_id}/contents/{job.id}/audio/{uuid4()}/{filename}"
    storage = LocalStorageProvider()
    try:
        storage.put(object_key, content)
    except StorageError as exc:
        raise HTTPException(
            status_code=503, detail="Media storage is unavailable"
        ) from exc
    updated = repo.replace_job_audio(
        job_id,
        object_key=object_key,
        filename=filename,
        content_type=payload.content_type,
        size_bytes=len(content),
        generation_metadata={
            "source": "upload",
            "duration_seconds": duration_seconds,
            "original_filename": source_filename,
        },
    )
    if updated is None:
        storage.delete(object_key)
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(updated))


@router.post("/jobs/{job_id}/source-image", response_model=JobRead)
def upload_job_source_image(
    job_id: UUID,
    payload: JobImageUpload,
    repo: BatchRepository = Depends(repository),
) -> JobRead:
    job = repo.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in {
        JobStatus.QUEUED.value,
        JobStatus.SUBMITTING_RENDER.value,
        JobStatus.RENDERING.value,
        JobStatus.DOWNLOADING_OUTPUT.value,
    }:
        raise HTTPException(
            status_code=409,
            detail="Source image cannot change while video is active",
        )
    source_filename = PurePath(payload.filename).name
    if not source_filename or source_filename in {".", ".."}:
        raise HTTPException(status_code=422, detail="A safe image filename is required")
    if not payload.content_type.lower().startswith("image/"):
        raise HTTPException(status_code=422, detail="Select a supported image file")
    try:
        content = base64.b64decode(payload.content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(
            status_code=422, detail="Image content is not valid base64"
        ) from exc
    if not content:
        raise HTTPException(status_code=422, detail="Image file cannot be empty")
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(
            status_code=413, detail="Image file must be 25 MB or smaller"
        )
    extension = PurePath(source_filename).suffix.lstrip(".") or "png"
    filename = generated_media_filename(job.topic, job.content_number, 1, extension)
    object_key = (
        f"topics/{job.batch_id}/contents/{job.id}/source-image/{uuid4()}/{filename}"
    )
    storage = LocalStorageProvider()
    try:
        storage.put(object_key, content)
    except StorageError as exc:
        raise HTTPException(
            status_code=503, detail="Media storage is unavailable"
        ) from exc
    updated = repo.replace_job_source_image(
        job_id,
        object_key=object_key,
        filename=filename,
        content_type=payload.content_type,
        size_bytes=len(content),
        generation_metadata={"source": "upload", "original_filename": source_filename},
    )
    if updated is None:
        storage.delete(object_key)
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job_to_dict(updated))


@router.post(
    "/jobs/{job_id}/generate-content",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def queue_content_generation(
    job_id: UUID, repo: BatchRepository = Depends(repository)
) -> JobRead:
    if repo.get_job(job_id) is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if not content_generation_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "provider_not_configured",
                "provider": "openai",
                "message": (
                    "OpenAI is not configured. Set OPENAI_API_KEY in the root "
                    ".env file and restart Docker before generating content."
                ),
                "retriable": False,
            },
        )
    job = repo.queue_job_for_content(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        generate_job_content.delay(str(job_id))
    except Exception as exc:
        repo.recover_job_content_enqueue(job_id)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "provider_unavailable",
                "provider": "celery",
                "message": "Content could not be queued. Try again.",
                "retriable": True,
            },
        ) from exc
    return JobRead.model_validate(job_to_dict(job))


@router.post(
    "/jobs/{job_id}/generate-tts",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def queue_tts_generation(
    job_id: UUID,
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> JobRead:
    job = repo.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if not speech_generation_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "provider_not_configured",
                "provider": "elevenlabs",
                "message": (
                    "ElevenLabs is not configured. Set ELEVENLABS_API_KEY in "
                    "the root .env file and restart Docker before generating speech."
                ),
                "retriable": False,
            },
        )
    profile = (
        config_repo.get_render_profile(job.render_profile_id)
        if job.render_profile_id
        else None
    )
    voice_profile_id = job.voice_profile_id or (
        profile.voice_profile_id if profile else None
    )
    if voice_profile_id is None:
        raise HTTPException(status_code=422, detail="Job has no voice profile")
    if config_repo.get_voice_profile(voice_profile_id) is None:
        raise HTTPException(status_code=422, detail="Voice profile is unavailable")
    try:
        queued = repo.queue_job_for_tts(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if queued is None:
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        generate_job_tts.delay(str(job_id))
    except Exception as exc:
        repo.recover_job_tts_enqueue(job_id)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "provider_unavailable",
                "provider": "elevenlabs",
                "message": "Speech could not be queued. Your current audio was kept.",
                "retriable": True,
            },
        ) from exc
    return JobRead.model_validate(job_to_dict(queued))


@router.post(
    "/characters", response_model=CharacterRead, status_code=status.HTTP_201_CREATED
)
def create_character(
    payload: CharacterCreate,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> CharacterRead:
    try:
        character = repo.create_character(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return CharacterRead.model_validate(character_to_dict(character))


@router.get("/characters", response_model=CharacterList)
def list_characters(
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> CharacterList:
    items, total = repo.list_characters()
    return CharacterList(
        items=[CharacterRead.model_validate(character_to_dict(item)) for item in items],
        total=total,
    )


@router.post(
    "/voice-profiles",
    response_model=VoiceProfileRead,
    status_code=status.HTTP_201_CREATED,
)
def create_voice_profile(
    payload: VoiceProfileCreate,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> VoiceProfileRead:
    profile = repo.create_voice_profile(payload)
    return VoiceProfileRead.model_validate(voice_profile_to_dict(profile))


@router.get("/voice-profiles", response_model=VoiceProfileList)
def list_voice_profiles(
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> VoiceProfileList:
    items, total = repo.list_voice_profiles()
    visible_items = [
        item
        for item in items
        if item.extra_settings.get("internal_create_video") is not True
        and not item.name.endswith(" · Create Video")
    ]
    return VoiceProfileList(
        items=[
            VoiceProfileRead.model_validate(voice_profile_to_dict(item))
            for item in visible_items
        ],
        total=len(visible_items),
    )


@router.patch("/voice-profiles/{profile_id}", response_model=VoiceProfileRead)
def update_voice_profile(
    profile_id: UUID,
    payload: VoiceProfileUpdate,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> VoiceProfileRead:
    profile = repo.update_voice_profile(profile_id, payload)
    if profile is None:
        raise HTTPException(status_code=404, detail="Voice profile not found")
    return VoiceProfileRead.model_validate(voice_profile_to_dict(profile))


@router.delete("/voice-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_voice_profile(
    profile_id: UUID,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> None:
    try:
        deleted = repo.delete_voice_profile(profile_id)
    except VoiceProfileInUseError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "voice_profile_in_use",
                "message": str(exc),
                "render_profiles": exc.render_profiles,
                "characters": exc.characters,
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Voice profile not found")


@router.post(
    "/voice-profiles/{profile_id}/previews",
    response_model=VoicePreviewRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_voice_preview(
    profile_id: UUID,
    payload: VoicePreviewCreate,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> VoicePreviewRead:
    profile = repo.get_voice_profile(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Voice profile not found")
    if profile.provider != "elevenlabs":
        raise HTTPException(
            status_code=422, detail="Voice preview requires an ElevenLabs voice profile"
        )
    text = payload.text.strip()
    fingerprint_payload = {
        "voice_profile_id": str(profile.id),
        "voice_updated_at": profile.updated_at.isoformat(),
        "text": text,
        "voice": voice_profile_to_dict(profile),
    }
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    preview, created = repo.create_voice_preview(profile_id, text, fingerprint)
    if created:
        generate_voice_preview.delay(str(preview.id))
    return VoicePreviewRead.model_validate(voice_preview_to_dict(preview))


@router.get("/voice-previews/{preview_id}", response_model=VoicePreviewRead)
def get_voice_preview(
    preview_id: UUID,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> VoicePreviewRead:
    preview = repo.get_voice_preview(preview_id)
    if preview is None:
        raise HTTPException(status_code=404, detail="Voice preview not found")
    return VoicePreviewRead.model_validate(voice_preview_to_dict(preview))


@router.get("/voice-profiles/{profile_id}/previews", response_model=VoicePreviewList)
def list_voice_previews(
    profile_id: UUID,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> VoicePreviewList:
    if repo.get_voice_profile(profile_id) is None:
        raise HTTPException(status_code=404, detail="Voice profile not found")
    items, total = repo.list_voice_previews(profile_id)
    return VoicePreviewList(
        items=[
            VoicePreviewRead.model_validate(voice_preview_to_dict(item))
            for item in items
        ],
        total=total,
    )


@router.delete("/voice-previews/{preview_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_voice_preview(
    preview_id: UUID,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> None:
    preview = repo.get_voice_preview(preview_id)
    if preview is None:
        raise HTTPException(status_code=404, detail="Voice preview not found")
    if preview.status in {"queued", "generating"}:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "voice_preview_in_progress",
                "message": (
                    "Generated speech cannot be deleted while generation is in "
                    "progress."
                ),
            },
        )
    if preview.asset_key:
        try:
            LocalStorageProvider().delete(preview.asset_key)
        except StorageError as exc:
            raise HTTPException(
                status_code=503, detail="Voice preview audio could not be deleted"
            ) from exc
    repo.delete_voice_preview(preview_id)


@router.get("/voice-previews/{preview_id}/audio")
def download_voice_preview(
    preview_id: UUID,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> Response:
    preview = repo.get_voice_preview(preview_id)
    if preview is None:
        raise HTTPException(status_code=404, detail="Voice preview not found")
    if preview.status != "completed" or not preview.asset_key:
        raise HTTPException(status_code=409, detail="Voice preview audio is not ready")
    try:
        content = LocalStorageProvider().get(preview.asset_key)
    except StorageError as exc:
        raise HTTPException(
            status_code=503, detail="Voice preview audio is unavailable"
        ) from exc
    filename = preview.filename or "voice-preview.mp3"
    return Response(
        content=content,
        media_type=preview.content_type or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/render-profiles",
    response_model=RenderProfileRead,
    status_code=status.HTTP_201_CREATED,
)
def create_render_profile(
    payload: RenderProfileCreate,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> RenderProfileRead:
    try:
        profile = repo.create_render_profile(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RenderProfileRead.model_validate(render_profile_to_dict(profile))


@router.post(
    "/render-profiles/setup",
    response_model=RenderProfileRead,
    status_code=status.HTTP_201_CREATED,
)
def create_render_profile_setup(
    payload: RenderProfileSetupCreate,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> RenderProfileRead:
    try:
        profile = repo.create_render_profile_setup(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RenderProfileRead.model_validate(render_profile_to_dict(profile))


@router.get("/render-profiles", response_model=RenderProfileList)
def list_render_profiles(
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> RenderProfileList:
    items, total = repo.list_render_profiles()
    return RenderProfileList(
        items=[
            RenderProfileRead.model_validate(render_profile_to_dict(item))
            for item in items
        ],
        total=total,
    )


@router.patch("/render-profiles/{profile_id}", response_model=RenderProfileRead)
def update_render_profile(
    profile_id: UUID,
    payload: RenderProfileUpdate,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> RenderProfileRead:
    try:
        profile = repo.update_render_profile(profile_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if profile is None:
        raise HTTPException(status_code=404, detail="Render profile not found")
    return RenderProfileRead.model_validate(render_profile_to_dict(profile))


@router.delete("/render-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_render_profile(
    profile_id: UUID,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> None:
    if not repo.delete_render_profile(profile_id):
        raise HTTPException(status_code=404, detail="Render profile not found")


@router.post(
    "/workflow-templates",
    response_model=WorkflowTemplateRead,
    status_code=status.HTTP_201_CREATED,
)
def create_workflow_template(
    payload: WorkflowTemplateCreate,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> WorkflowTemplateRead:
    try:
        validate_bindings(
            payload.workflow_json,
            [binding.model_dump() for binding in payload.bindings],
        )
        template = repo.create_workflow_template(
            payload, workflow_checksum(payload.workflow_json)
        )
    except WorkflowValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return WorkflowTemplateRead.model_validate(workflow_template_to_dict(template))


@router.get("/workflow-templates", response_model=WorkflowTemplateList)
def list_workflow_templates(
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> WorkflowTemplateList:
    items, total = repo.list_workflow_templates()
    return WorkflowTemplateList(
        items=[
            WorkflowTemplateRead.model_validate(workflow_template_to_dict(item))
            for item in items
        ],
        total=total,
    )


@router.get("/workflow-templates/{template_id}", response_model=WorkflowTemplateRead)
def get_workflow_template(
    template_id: UUID,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> WorkflowTemplateRead:
    template = repo.get_workflow_template(template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="Workflow template not found")
    return WorkflowTemplateRead.model_validate(workflow_template_to_dict(template))


@router.delete(
    "/workflow-templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT
)
def delete_workflow_template(
    template_id: UUID,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> None:
    dependent_count = repo.count_render_profiles_for_workflow(template_id)
    if dependent_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Workflow template is connected to {dependent_count} render profile"
                f"{'s' if dependent_count != 1 else ''}; disconnect it before deleting."
            ),
        )
    try:
        deleted = repo.delete_workflow_template(template_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Workflow template not found")


@router.put(
    "/workflow-templates/{template_id}",
    response_model=WorkflowTemplateRead,
)
def update_workflow_template(
    template_id: UUID,
    payload: WorkflowTemplateCreate,
    repo: ConfigurationRepository = Depends(configuration_repository),
) -> WorkflowTemplateRead:
    try:
        validate_bindings(
            payload.workflow_json,
            [binding.model_dump() for binding in payload.bindings],
        )
        template = repo.update_workflow_template(
            template_id, payload, workflow_checksum(payload.workflow_json)
        )
    except WorkflowValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if template is None:
        raise HTTPException(status_code=404, detail="Workflow template not found")
    return WorkflowTemplateRead.model_validate(workflow_template_to_dict(template))


@router.post(
    "/workflow-media",
    response_model=WorkflowMediaUploadRead,
    status_code=status.HTTP_201_CREATED,
)
async def upload_workflow_media(
    payload: WorkflowMediaUpload,
) -> WorkflowMediaUploadRead:
    filename = PurePath(payload.filename).name
    if not filename or filename in {".", ".."}:
        raise HTTPException(status_code=422, detail="A safe media filename is required")
    try:
        content = base64.b64decode(payload.content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(
            status_code=422, detail="Media content is not valid base64"
        ) from exc
    if not content:
        raise HTTPException(status_code=422, detail="Media file cannot be empty")
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(
            status_code=413, detail="Media file must be 25 MB or smaller"
        )
    asset_key = f"workflow-media/{uuid4()}-{filename}"
    try:
        LocalStorageProvider().put(asset_key, content)
    except StorageError as exc:
        raise HTTPException(
            status_code=503, detail="Media storage is unavailable"
        ) from exc
    return WorkflowMediaUploadRead(
        asset_key=asset_key,
        filename=filename,
        input_type=payload.input_type,
    )


@router.get("/dashboard/summary", response_model=DashboardSummary)
def dashboard_summary(
    repo: BatchRepository = Depends(repository),
    config_repo: ConfigurationRepository = Depends(configuration_repository),
) -> DashboardSummary:
    return DashboardSummary(
        in_progress=repo.count_jobs(
            {
                JobStatus.GENERATING_CONTENT,
                JobStatus.GENERATING_TTS,
                JobStatus.FITTING_DURATION,
                JobStatus.SUBMITTING_RENDER,
                JobStatus.RENDERING,
                JobStatus.DOWNLOADING_OUTPUT,
            }
        ),
        ready_to_render=repo.count_jobs({JobStatus.READY_TO_RENDER}),
        completed_videos=repo.count_jobs({JobStatus.COMPLETED}),
        render_profiles=config_repo.count_render_profiles(),
        recent_jobs=[
            JobRead.model_validate(job_to_dict(job)) for job in repo.list_jobs()
        ],
    )
