import base64
import os

import httpx


class ThumbnailEditError(RuntimeError):
    """A safe message for an image edit failure."""


def edit_thumbnail(image: bytes, prompt: str) -> bytes:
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
                "output_format": "png",
                "prompt": (
                    "Edit this video thumbnail according to the instructions. "
                    "Preserve the subject and orientation unless instructed otherwise. "
                    f"Instructions: {prompt}"
                ),
            },
            timeout=180,
        )
        response.raise_for_status()
        content = base64.b64decode(
            response.json()["data"][0]["b64_json"], validate=True
        )
    except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError) as exc:
        raise ThumbnailEditError("Thumbnail editing failed. Try again.") from exc
    if not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ThumbnailEditError("The image editor returned an invalid thumbnail.")
    return content
