import asyncio
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.routes import download_full_hd_video
from app.services.media_service import full_hd_video_command


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_size", "expected_size"),
    [
        ("160x90", (1920, 1080)),
        ("90x160", (1080, 1920)),
    ],
)
async def test_video_export_uses_oriented_full_hd_and_mono(
    source_size, expected_size, tmp_path, monkeypatch
):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe are required")
    source = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=blue:size={source_size}:rate=8",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "0.25",
            "-c:v",
            "libx264",
            "-ac",
            "2",
            "-metadata",
            "comment=workflow",
            str(source),
        ],
        check=True,
    )
    monkeypatch.setenv("MEDIA_STORAGE_ROOT", str(tmp_path))
    asset = SimpleNamespace(kind="video", object_key=source.name, filename="clip.mp4")
    repo = SimpleNamespace(get_asset=lambda _: asset)

    capacity = asyncio.BoundedSemaphore(1)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(video_export_capacity=capacity))
    )
    response = await download_full_hd_video(uuid4(), request, repo=repo)
    output = tmp_path / "output.mp4"
    with output.open("wb") as file:
        async for chunk in response.body_iterator:
            file.write(chunk)
    assert not capacity.locked()

    info = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(output),
            ]
        )
    )
    video, audio = info["streams"]
    assert (video["width"], video["height"]) == expected_size
    assert audio["channels"] == 1
    assert "comment" not in info["format"]["tags"]
    assert response.headers["content-disposition"].endswith("clip-1080p.mp4")
    assert "-af" not in full_hd_video_command(source)


@pytest.mark.asyncio
async def test_video_export_rejects_overlap_and_releases_slot_on_disconnect(
    tmp_path, monkeypatch
):
    source = tmp_path / "source.mp4"
    source.touch()
    monkeypatch.setenv("MEDIA_STORAGE_ROOT", str(tmp_path))
    repo = SimpleNamespace(
        get_asset=lambda _: SimpleNamespace(
            kind="video",
            object_key=source.name,
            filename="clip.mp4",
        )
    )
    capacity = asyncio.BoundedSemaphore(1)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(video_export_capacity=capacity))
    )
    monkeypatch.setattr(
        "app.api.routes.full_hd_video_command",
        lambda _: [
            sys.executable,
            "-u",
            "-c",
            "import time; print('header'); time.sleep(60)",
        ],
    )
    spawn = asyncio.create_subprocess_exec
    processes = []

    async def track_process(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr("app.api.routes.asyncio.create_subprocess_exec", track_process)
    response = await download_full_hd_video(uuid4(), request, repo=repo)
    with pytest.raises(HTTPException) as busy:
        await download_full_hd_video(uuid4(), request, repo=repo)
    assert busy.value.status_code == 503
    assert busy.value.headers == {"Retry-After": "15"}
    assert len(processes) == 1

    async def receive():
        return {"type": "http.disconnect"}

    async def send(_message):
        pass

    await response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
    assert processes[0].returncode is not None
    assert not capacity.locked()

    response = await download_full_hd_video(uuid4(), request, repo=repo)
    await response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
    assert len(processes) == 2
    assert not capacity.locked()
