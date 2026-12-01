import base64
import os

import httpx


class ThumbnailEditError(RuntimeError):
    """A safe message for an image edit failure."""


def _image_size(dimensions: tuple[int, int]) -> str:
    width, height = dimensions
    long_side, short_side = max(dimensions), min(dimensions)
    if (
        width % 16 == height % 16 == 0
        and 655_360 <= width * height <= 8_294_400
        and long_side <= 3 * short_side
        and long_side <= 3840
    ):
        return f"{width}x{height}"
    aligned = max(512, round(96 * short_side / long_side) * 16)
    return f"{aligned}x1536" if height > width else f"1536x{aligned}"


def edit_thumbnail(image: bytes, prompt: str, dimensions: tuple[int, int]) -> bytes:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ThumbnailEditError("Configure OpenAI to edit thumbnails with a prompt.")
    try:
        response = httpx.post(
            "https://api.openai.com/v1/images/edits",
            headers={"Authorization": f"Bearer {api_key}"},
            files={"image": ("thumbnail.png", image, "image/png")},
            data={
                "model": "gpt-image-2.6-flare",
                "quality": "medium",
                "size": _image_size(dimensions),
                "output_format": "png",
                "prompt": (
                    "Edit this video thumbnail according to the instructions. "
                    "Preserve the subject. Compose for the requested output canvas, "
                    "filling it edge to edge with no letterboxing or borders. "
                    f"Instructions: {prompt}"
                ),
            },
            timeout=180,
        )
        response.raise_for_status()
        content = base64.b64decode(
            response.json()["data"][0]["b64_json"], validate=True
        )
    except httpx.TimeoutException as exc:
        raise ThumbnailEditError(
            "OpenAI timed out while generating the thumbnail."
        ) from exc
    except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError) as exc:
        raise ThumbnailEditError("Thumbnail editing failed. Try again.") from exc
    if not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ThumbnailEditError("The image editor returned an invalid thumbnail.")
    return content
