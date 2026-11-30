import logging
import os
from pathlib import PurePath
from uuid import UUID

from app.db.session import create_database_engine, session_factory
from app.providers.images.openai_images import ThumbnailEditError, edit_thumbnail
from app.providers.storage.local import LocalStorageProvider, StorageError
from app.render_repository import RenderExecutionRepository
from app.services.media_service import (
    MediaProcessingError,
    capture_video_frame,
    prepare_thumbnail_image,
    thumbnail_frame_size,
)
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


def thumbnail_keys(data: dict[str, object]) -> list[str]:
    history = data.get("thumbnail_keys")
    if isinstance(history, list):
        return [key for key in history if isinstance(key, str)]
    legacy = data.get("thumbnail_key")
    return [legacy] if isinstance(legacy, str) else []


def change_thumbnail_status(
    data: dict[str, object], request_id: str, expected: str, **changes: object
) -> bool:
    if (
        data.get("thumbnail_request_id") != request_id
        or data.get("thumbnail_status") != expected
    ):
        return False
    data.update(changes)
    return True


@celery_app.task(name="ugc_creator.generate_video_thumbnail", time_limit=300)  # type: ignore[untyped-decorator]
def generate_video_thumbnail(
    asset_id: str,
    request_id: str,
    timestamp: float,
    prompt: str,
) -> None:
    engine = create_database_engine()
    if engine is None:
        raise RuntimeError("DATABASE_URL is required for thumbnail generation")
    repo = RenderExecutionRepository(session_factory(engine))
    asset_uuid = UUID(asset_id)
    claimed = repo.update_video_post_processing(
        asset_uuid,
        lambda data: change_thumbnail_status(
            data, request_id, "queued", thumbnail_status="generating"
        ),
    )
    if claimed is None:
        return

    storage = LocalStorageProvider()
    asset = repo.get_asset(asset_uuid)
    if asset is None:
        return
    history = thumbnail_keys(claimed)
    reference_id = claimed.get("thumbnail_reference_id")
    previous_key = (
        next((key for key in history if PurePath(key).stem == reference_id), None)
        if reference_id
        else (history[-1] if history else None)
    )
    output_key = f"video-thumbnails/{asset_uuid}/{request_id}.png"
    try:
        video = storage.get(asset.object_key)
        if prompt and isinstance(previous_key, str):
            frame = capture_video_frame(video, 0)
            image = storage.get(previous_key)
        else:
            frame = capture_video_frame(video, timestamp)
            image = frame
        dimensions = thumbnail_frame_size(
            frame, claimed.get("thumbnail_output_orientation")
        )
        if prompt and os.getenv("UGC_FAKE_PROVIDERS") != "1":
            image = edit_thumbnail(image, prompt, dimensions)
        if thumbnail_frame_size(image) != dimensions:
            image = prepare_thumbnail_image(
                image, "image/png", dimensions, fill=bool(prompt)
            )
        storage.put(output_key, image)
    except (MediaProcessingError, ThumbnailEditError, StorageError, OSError) as exc:
        message = (
            "Thumbnail media is unavailable."
            if isinstance(exc, (StorageError, OSError))
            else str(exc)
        )
        repo.update_video_post_processing(
            asset_uuid,
            lambda data: change_thumbnail_status(
                data,
                request_id,
                "generating",
                thumbnail_status="failed",
                thumbnail_error=message,
            ),
        )
        return

    def append_thumbnail(data: dict[str, object]) -> bool:
        return change_thumbnail_status(
            data,
            request_id,
            "generating",
            thumbnail_status="completed",
            thumbnail_keys=[*thumbnail_keys(data), output_key],
        )

    if repo.update_video_post_processing(asset_uuid, append_thumbnail) is None:
        try:
            storage.delete(output_key)
        except StorageError:
            logger.warning(
                "Could not remove unsaved thumbnail for video %s", asset_uuid
            )
