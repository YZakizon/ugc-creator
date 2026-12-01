import json
import subprocess
import tempfile
from pathlib import Path
from struct import unpack


class MediaProcessingError(RuntimeError):
    """Raised when media metadata cannot be measured safely."""


def probe_audio_duration(audio: bytes, filename: str) -> float:
    suffix = Path(filename).suffix
    with tempfile.NamedTemporaryFile(suffix=suffix) as temporary_audio:
        temporary_audio.write(audio)
        temporary_audio.flush()
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "json",
                    temporary_audio.name,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            raise MediaProcessingError("Audio duration could not be measured.") from exc

    try:
        duration = float(json.loads(result.stdout)["format"]["duration"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise MediaProcessingError("Audio duration could not be measured.") from exc
    if duration <= 0:
        raise MediaProcessingError("Audio duration must be greater than zero.")
    return duration


def capture_video_frame(video: bytes, timestamp: float) -> bytes:
    with tempfile.NamedTemporaryFile() as source:
        source.write(video)
        source.flush()
        seek_options = [("-ss", str(timestamp))]
        if timestamp > 0:
            # The player can report a time after the final video frame.
            seek_options.extend([("-sseof", "-0.25"), ("-ss", "0")])
        try:
            for seek in seek_options:
                result = subprocess.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-nostdin",
                        *seek,
                        "-i",
                        source.name,
                        "-map",
                        "0:v:0",
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=round(iw*sar):ih,setsar=1",
                        "-c:v",
                        "png",
                        "-threads",
                        "1",
                        "-f",
                        "image2pipe",
                        "pipe:1",
                    ],
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
                if result.stdout:
                    return result.stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise MediaProcessingError(
                "Could not capture a frame from the video."
            ) from exc
    raise MediaProcessingError("The video does not contain a readable frame.")


def thumbnail_frame_size(frame: bytes, orientation: object = "auto") -> tuple[int, int]:
    if len(frame) < 24 or not frame.startswith(b"\x89PNG\r\n\x1a\n"):
        raise MediaProcessingError("Could not determine the video frame size.")
    width, height = unpack(">II", frame[16:24])
    ratios = {"16:9": (16, 9), "9:16": (9, 16), "3:4": (3, 4), "1:1": (1, 1)}
    ratio = ratios.get(orientation) if isinstance(orientation, str) else None
    if ratio is not None:
        ratio_width, ratio_height = ratio
        multiplier = max(1, max(width, height) // max(ratio))
        return ratio_width * multiplier, ratio_height * multiplier
    if width == height and orientation in ("landscape", "portrait"):
        short_side = max(1, round(width * 9 / 16))
        return (
            (width, short_side) if orientation == "landscape" else (short_side, height)
        )
    if (orientation == "landscape" and height > width) or (
        orientation == "portrait" and width > height
    ):
        return height, width
    return width, height


def prepare_thumbnail_image(
    image: bytes,
    content_type: str,
    dimensions: tuple[int, int],
    *,
    fill: bool = False,
) -> bytes:
    width, height = dimensions
    if fill:
        sizing = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1"
        )
    else:
        sizing = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"setsar=1,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
        )
    codec = {"image/png": "png", "image/jpeg": "mjpeg", "image/webp": "webp"}[
        content_type
    ]
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-f",
                "image2pipe",
                "-c:v",
                codec,
                "-max_pixels",
                "40000000",
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-vf",
                sizing,
                "-c:v",
                "png",
                "-threads",
                "1",
                "-f",
                "image2pipe",
                "pipe:1",
            ],
            input=image,
            check=True,
            capture_output=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaProcessingError(
            "Could not fit the image to the video frame."
        ) from exc
    if not result.stdout:
        raise MediaProcessingError("Could not fit the image to the video frame.")
    return result.stdout


def full_hd_video_command(source: Path) -> list[str]:
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,sample_aspect_ratio:stream_side_data=rotation",
                "-of",
                "json",
                str(source),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        stream = json.loads(result.stdout)["streams"][0]
        width, height = int(stream["width"]), int(stream["height"])
        sar = stream.get("sample_aspect_ratio")
        if sar and sar not in {"N/A", "0:1"}:
            numerator, denominator = map(int, sar.split(":"))
            width *= numerator
            height *= denominator
        rotation = next(
            (
                side["rotation"]
                for side in stream.get("side_data_list", [])
                if "rotation" in side
            ),
            0,
        )
        if rotation % 180 == 90:
            width, height = height, width
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
    ) as exc:
        raise MediaProcessingError("Video dimensions could not be measured.") from exc

    width, height = (1080, 1920) if height > width else (1920, 1080)
    return [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-filter_threads",
        "1",
        "-vf",
        (
            f"scale='min({width},trunc({height}*dar/2)*2)':"
            f"'min({height},trunc({width}/dar/2)*2)':flags=lanczos,"
            f"setsar=1,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
        ),
        "-c:v",
        "libx264",
        "-threads:v",
        "2",
        "-preset",
        "slow",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ac",
        "1",
        "-movflags",
        "+frag_keyframe+empty_moov+default_base_moof",
        "-frag_duration",
        "1000000",
        "-f",
        "mp4",
        "pipe:1",
    ]
