import base64
import shutil
import subprocess

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes import (
    delete_video_thumbnails,
    download_video_thumbnail,
    get_video_post_processing,
    queue_video_thumbnail,
    save_video_post_processing,
    upload_video_thumbnail,
)
from app.db.models import Base, Batch, MediaAsset, TopicJob
from app.providers.llm.openai_responses import OpenAIResponsesProvider
from app.render_repository import RenderExecutionRepository
from app.schemas import (
    VideoPostProcessingEdit,
    VideoThumbnailRequest,
    VideoThumbnailUpload,
)
from app.services.media_service import thumbnail_frame_size
from app.workers import thumbnail_tasks


@pytest.mark.parametrize(
    ("video_size", "timestamp"), [((64, 96), 0.4), ((96, 64), 1.0)]
)
def test_video_post_processing_captures_frame_and_edits_it(
    tmp_path, monkeypatch, video_size, timestamp
):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is required")
    source = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=blue:size={video_size[0]}x{video_size[1]}:rate=10",
            "-t",
            "1",
            "-c:v",
            "libx264",
            str(source),
        ],
        check=True,
    )
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    with factory() as session:
        asset = MediaAsset(
            job=TopicJob(batch=Batch(name="Created videos"), topic="Editor"),
            kind="video",
            filename="clip.mp4",
            object_key=source.name,
            size_bytes=10,
        )
        session.add(asset)
        session.commit()
        asset_id = asset.id
    repo = RenderExecutionRepository(factory)
    monkeypatch.setenv("MEDIA_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("UGC_FAKE_PROVIDERS", raising=False)
    monkeypatch.setattr(thumbnail_tasks, "create_database_engine", lambda: engine)
    queued = []
    monkeypatch.setattr(
        thumbnail_tasks.generate_video_thumbnail,
        "delay",
        lambda *args: queued.append(args),
    )

    draft = VideoPostProcessingEdit(
        title="My title",
        description="My description",
        tags="#demo",
        thumbnail_prompt="Make the background warmer.",
    )
    assert not get_video_post_processing(asset_id, repo).saved
    assert save_video_post_processing(asset_id, draft, repo).saved
    capture = VideoThumbnailRequest(
        **draft.model_dump(), timestamp=timestamp, use_frame=True
    )
    assert queue_video_thumbnail(asset_id, capture, repo).thumbnail_status == "queued"
    assert queued[-1][-2:] == (timestamp, "")
    thumbnail_tasks.generate_video_thumbnail.run(*queued.pop())
    assert get_video_post_processing(asset_id, repo).thumbnail_status == "completed"
    screenshot = download_video_thumbnail(asset_id, False, repo).body
    assert screenshot.startswith(b"\x89PNG")
    original = get_video_post_processing(asset_id, repo).thumbnails[0]

    def edit(image: bytes, prompt: str, dimensions: tuple[int, int]) -> bytes:
        assert image == screenshot
        assert dimensions == video_size
        assert "thumbnail headline: My title" in prompt
        assert draft.thumbnail_prompt in prompt
        assert "tilted yellow headline banner" in prompt
        assert "softbox key" in prompt
        assert "clipped highlights" in prompt
        return image

    monkeypatch.setattr(thumbnail_tasks, "edit_thumbnail", edit)
    queue_video_thumbnail(
        asset_id,
        VideoThumbnailRequest(
            **{
                **draft.model_dump(),
                "thumbnail_template": "amanda_banner",
                "thumbnail_color": "studio",
                "selected_thumbnail_id": original.id,
            }
        ),
        repo,
    )
    thumbnail_tasks.generate_video_thumbnail.run(*queued.pop())
    saved = get_video_post_processing(asset_id, repo)
    assert saved.title == "My title"
    assert saved.description == "My description"
    assert saved.tags == "#demo"
    assert saved.thumbnail_status == "completed"
    assert (
        download_video_thumbnail(asset_id, True, repo).headers["content-disposition"]
        == "attachment"
    )
    assert len(saved.thumbnails) == 2
    assert saved.thumbnails[0] == original
    assert saved.thumbnails[1].id != original.id
    assert (
        download_video_thumbnail(asset_id, True, repo, v=original.id).body == screenshot
    )

    remaining = delete_video_thumbnails(asset_id, repo, v=original.id)
    assert [thumb.id for thumb in remaining.thumbnails] == [saved.thumbnails[1].id]
    assert remaining.selected_thumbnail_id is None
    assert len(list(tmp_path.glob("video-thumbnails/*/*.png"))) == 1
    assert not delete_video_thumbnails(asset_id, repo).thumbnails
    assert not list(tmp_path.glob("video-thumbnails/*/*.png"))

    wide_image = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:size=128x64",
            "-frames:v",
            "1",
            "-threads",
            "1",
            "-c:v",
            "png",
            "-f",
            "image2pipe",
            "pipe:1",
        ]
    )
    uploaded = upload_video_thumbnail(
        asset_id,
        VideoThumbnailUpload(
            content_type="image/png",
            filename="uploaded-reference.png",
            content_base64=base64.b64encode(wide_image).decode(),
        ),
        repo,
    )
    assert uploaded.selected_thumbnail_id == uploaded.thumbnails[0].id
    assert uploaded.thumbnails[0].filename == "uploaded-reference.png"
    uploaded_bytes = download_video_thumbnail(asset_id, False, repo).body
    assert thumbnail_frame_size(uploaded_bytes) == video_size

    orientation = "landscape" if video_size[0] < video_size[1] else "portrait"
    expected_dimensions = (video_size[1], video_size[0])

    def mismatched_edit(
        image: bytes, prompt: str, dimensions: tuple[int, int]
    ) -> bytes:
        assert dimensions == expected_dimensions
        assert thumbnail_frame_size(image) == video_size
        assert "thumbnail headline" in prompt
        assert "Do not apply a color grade" in prompt
        assert "clipped highlights" not in prompt
        return wide_image

    monkeypatch.setattr(thumbnail_tasks, "edit_thumbnail", mismatched_edit)
    queue_video_thumbnail(
        asset_id,
        VideoThumbnailRequest(
            **{
                **draft.model_dump(),
                "thumbnail_orientation": orientation,
                "selected_thumbnail_id": uploaded.selected_thumbnail_id,
            }
        ),
        repo,
    )
    thumbnail_tasks.generate_video_thumbnail.run(*queued.pop())
    edited_bytes = download_video_thumbnail(asset_id, False, repo).body
    assert thumbnail_frame_size(edited_bytes) == expected_dimensions
    rgb = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ],
        input=edited_bytes,
        capture_output=True,
        check=True,
    ).stdout
    assert rgb[0] > 200 and rgb[1] < 20 and rgb[2] < 20
    updated = get_video_post_processing(asset_id, repo)
    assert updated.selected_thumbnail_id == uploaded.selected_thumbnail_id
    assert updated.thumbnails[0].filename == "uploaded-reference.png"

    captures = []

    def capture(_video: bytes, timestamp: float) -> bytes:
        captures.append(timestamp)
        return screenshot

    def edit_frame(image: bytes, _prompt: str, _dimensions: tuple[int, int]) -> bytes:
        assert image == screenshot
        assert image != uploaded_bytes
        return image

    monkeypatch.setattr(thumbnail_tasks, "capture_video_frame", capture)
    monkeypatch.setattr(thumbnail_tasks, "edit_thumbnail", edit_frame)
    queue_video_thumbnail(
        asset_id, VideoThumbnailRequest(**draft.model_dump(), timestamp=0.5), repo
    )
    thumbnail_tasks.generate_video_thumbnail.run(*queued.pop())
    assert captures == [0.5]
    assert get_video_post_processing(asset_id, repo).thumbnail_status == "completed"


@pytest.mark.asyncio
async def test_posting_text_uses_structured_output_and_video_context():
    def respond(request: httpx.Request) -> httpx.Response:
        import json

        payload = json.loads(request.content)
        context = json.loads(payload["input"])
        assert context["script"] == "How I learned to make better coffee"
        assert payload["text"]["format"]["schema"]["required"] == [
            "title",
            "description",
            "hashtags",
        ]
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "title": "The coffee mistake I kept making",
                        "description": "Here is the brewing step I changed.",
                        "hashtags": ["#coffee", "#coffeetips"],
                    }
                )
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = OpenAIResponsesProvider(api_key="test-key", client=client)
        result = await provider.generate_video_posting_text(
            topic="Coffee",
            script="How I learned to make better coffee",
            video_prompt="",
        )
    assert result.title == "The coffee mistake I kept making"
    assert result.hashtags == ["#coffee", "#coffeetips"]


@pytest.mark.parametrize(
    ("dimensions", "size"), [((704, 1280), "704x1280"), ((1280, 704), "1280x704")]
)
def test_image_provider_requests_source_orientation(monkeypatch, dimensions, size):
    from app.providers.images.openai_images import edit_thumbnail

    image = b"\x89PNG\r\n\x1a\n"
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    def post(url, **kwargs):
        assert kwargs["data"]["size"] == size
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"data": [{"b64_json": base64.b64encode(image).decode()}]},
        )

    monkeypatch.setattr(httpx, "post", post)
    assert edit_thumbnail(image, "A sample headline", dimensions) == image


@pytest.mark.parametrize(
    ("orientation", "expected"),
    [
        ("auto", (704, 1280)),
        ("16:9", (1280, 720)),
        ("9:16", (720, 1280)),
        ("3:4", (960, 1280)),
        ("1:1", (1280, 1280)),
    ],
)
def test_thumbnail_screen_ratios(orientation, expected):
    from struct import pack

    frame = b"\x89PNG\r\n\x1a\n" + bytes(8) + pack(">II", 704, 1280)
    assert thumbnail_frame_size(frame, orientation) == expected
    assert (
        VideoThumbnailRequest(thumbnail_orientation=orientation).thumbnail_orientation
        == orientation
    )
