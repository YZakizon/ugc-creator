from typing import Protocol

from pydantic import BaseModel, Field


class PlatformMetadata(BaseModel):
    title: str
    description: str
    hashtags: list[str] = Field(min_length=1, max_length=20)


class VideoPostingText(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=10000)
    hashtags: list[str] = Field(min_length=1, max_length=10)


class UGCContent(BaseModel):
    speech_script: str = Field(min_length=1)
    hook: str = Field(min_length=1)
    instagram: PlatformMetadata
    tiktok: PlatformMetadata


class UGCContentRequest(BaseModel):
    topic: str = Field(min_length=1)
    target_duration_seconds: int = Field(ge=5, le=180)


class UGCContentResult(BaseModel):
    content: UGCContent
    provider: str
    model: str
    prompt_version: str
    request_id: str | None = None


class LLMProvider(Protocol):
    async def generate_ugc_content(
        self, request: UGCContentRequest
    ) -> UGCContentResult: ...


class LLMProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        category: str,
        retriable: bool,
        provider_request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.retriable = retriable
        self.provider_request_id = provider_request_id
