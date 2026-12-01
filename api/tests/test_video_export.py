import json
import shutil
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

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

    response = await download_full_hd_video(uuid4(), repo=repo)
    output = tmp_path / "output.mp4"
    with output.open("wb") as file:
        async for chunk in response.body_iterator:
            file.write(chunk)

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
