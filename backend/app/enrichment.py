"""Opt-in photo enrichment (captions + tags) through a cloud vision provider.

The local path stays the default. This module is only used when
``PHOTO_AI_ENRICHMENT_PROVIDER`` names a provider and cloud providers were
explicitly allowed. Images are downscaled and re-encoded before leaving the
platform, which also drops EXIF metadata such as GPS coordinates.
"""

from __future__ import annotations

import base64
import io
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
from PIL import Image, ImageOps


MAX_TAGS_PER_LANGUAGE = 25
MAX_TAG_CHARS = 40
MAX_CAPTION_CHARS = 600
TAG_PATTERN = re.compile(r"[^\w\s'-]+", re.UNICODE)

BLOCKING_FINISH_REASONS = frozenset(
    {
        "SAFETY",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "SPII",
        "IMAGE_SAFETY",
        "RECITATION",
    }
)

ENRICHMENT_PROMPT = (
    "You index photographs for a private photo-library search engine. "
    "Describe only what is visible in the image.\n"
    "Return JSON with:\n"
    "- caption_en: one factual English sentence (at most 40 words) naming the "
    "main subjects, their actions, the setting, and salient attributes such "
    "as colours, counts and spatial relations.\n"
    "- caption_fr: the same description written in natural French.\n"
    "- tags_en: 8 to 20 lowercase English keywords, mostly single words: "
    "visible objects, scene type, activity, dominant colours, lighting, "
    "indoor/outdoor.\n"
    "- tags_fr: the equivalent lowercase French keywords.\n"
    "Rules: never identify real people by name; never guess ethnicity, "
    "religion, health, sexual orientation or political opinion; do not "
    "invent details that are not visible; avoid generic words such as "
    "'image' or 'photo'."
)

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "caption_en": {"type": "STRING"},
        "caption_fr": {"type": "STRING"},
        "tags_en": {"type": "ARRAY", "items": {"type": "STRING"}},
        "tags_fr": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["caption_en", "caption_fr", "tags_en", "tags_fr"],
    "propertyOrdering": ["caption_en", "caption_fr", "tags_en", "tags_fr"],
}


class EnrichmentError(RuntimeError):
    """Base error for enrichment providers."""

    retriable = True


class EnrichmentProviderError(EnrichmentError):
    """HTTP or contract failure from the provider."""

    def __init__(self, message: str, *, retriable: bool, status_code: int | None = None) -> None:
        super().__init__(message)
        self.retriable = retriable
        self.status_code = status_code


class EnrichmentBlockedError(EnrichmentError):
    """The provider refused to describe the image (safety filters)."""

    retriable = False

    def __init__(self, reason: str) -> None:
        super().__init__(f"Provider blocked the image: {reason}")
        self.reason = reason


@dataclass(frozen=True)
class EnrichmentResult:
    caption_en: str
    caption_fr: str
    tags: list[str]
    provider: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)

    @property
    def ai_caption(self) -> str:
        """Bilingual caption stored for lexical search and display."""
        parts = [self.caption_fr, self.caption_en]
        return " / ".join(part for part in parts if part)

    def metadata(self) -> dict[str, Any]:
        return {
            "status": "done",
            "provider": self.provider,
            "model": self.model,
            "caption_en": self.caption_en,
            "caption_fr": self.caption_fr,
            "usage": self.usage,
        }


def prepare_image_for_provider(
    content: bytes,
    *,
    max_side: int = 1024,
    quality: int = 85,
) -> tuple[bytes, str]:
    """Downscale and re-encode an image as JPEG without any metadata.

    Re-encoding from pixels means EXIF (GPS, camera serial, author) and ICC
    blobs are never forwarded to an external provider.
    """
    with Image.open(io.BytesIO(content)) as image:
        image = ImageOps.exif_transpose(image)
        if image.mode not in {"RGB", "L"}:
            image = image.convert("RGB")
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, optimize=True)
    return buffer.getvalue(), "image/jpeg"


def normalize_tags(*groups: Any) -> list[str]:
    tags: list[str] = []
    seen: set[str] = set()
    for group in groups:
        if not isinstance(group, list):
            continue
        for raw in group[:MAX_TAGS_PER_LANGUAGE]:
            if not isinstance(raw, str):
                continue
            tag = " ".join(TAG_PATTERN.sub(" ", raw).casefold().split())
            tag = tag[:MAX_TAG_CHARS].strip()
            if len(tag) < 2 or tag in seen:
                continue
            seen.add(tag)
            tags.append(tag)
    return tags


def clean_caption(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:MAX_CAPTION_CHARS]


# Statuses after which the next configured model is tried: unknown or retired
# model (404), quota exhausted for this model (429), provider overload (5xx).
FALLBACK_STATUSES = frozenset({404, 429, 500, 502, 503, 504})


def model_chain(model: str, fallback_models: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Primary model first, then distinct fallbacks, in configured order."""
    chain: list[str] = []
    for name in (model, *fallback_models):
        name = name.strip()
        if name and name not in chain:
            chain.append(name)
    return chain


async def post_generate_content(
    *,
    base_url: str,
    api_key: str,
    models: list[str],
    payload: dict[str, Any],
    timeout_seconds: float,
    transport: httpx.AsyncBaseTransport | None,
    label: str = "Gemini",
) -> tuple[dict[str, Any], str]:
    """POST generateContent, falling back to the next model on transient or
    model-specific failures. Returns the response body and the model used."""
    last_error: EnrichmentProviderError | None = None
    async with httpx.AsyncClient(timeout=timeout_seconds, transport=transport) as client:
        for model in models:
            url = f"{base_url}/v1beta/models/{model}:generateContent"
            try:
                response = await client.post(
                    url,
                    headers={"x-goog-api-key": api_key},
                    json=payload,
                )
            except httpx.HTTPError as exc:
                last_error = EnrichmentProviderError(
                    f"{label} request failed ({model}): {exc.__class__.__name__}",
                    retriable=True,
                )
                last_error.__cause__ = exc
                continue
            if response.status_code < 400:
                return response.json(), model
            last_error = EnrichmentProviderError(
                f"{label} returned HTTP {response.status_code} ({model}): "
                f"{provider_error_message(response)}",
                # 429 and 5xx are transient; 400/401/403/404 need a config fix.
                retriable=response.status_code == 429 or response.status_code >= 500,
                status_code=response.status_code,
            )
            if response.status_code not in FALLBACK_STATUSES:
                break
    assert last_error is not None
    raise last_error


class GeminiEnrichmentClient:
    provider = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://generativelanguage.googleapis.com",
        timeout_seconds: float = 60,
        max_image_side: int = 1024,
        fallback_models: list[str] | tuple[str, ...] = (),
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("A Gemini API key is required")
        self.api_key = api_key
        self.model = model
        self.models = model_chain(model, fallback_models)
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_image_side = max_image_side
        self.transport = transport

    def build_payload(self, image: bytes, content_type: str) -> dict[str, Any]:
        return {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": ENRICHMENT_PROMPT},
                        {
                            "inline_data": {
                                "mime_type": content_type,
                                "data": base64.b64encode(image).decode("ascii"),
                            }
                        },
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 1024,
                "responseMimeType": "application/json",
                "responseSchema": RESPONSE_SCHEMA,
            },
        }

    async def describe(self, content: bytes, content_type: str) -> EnrichmentResult:
        image, image_type = prepare_image_for_provider(
            content,
            max_side=self.max_image_side,
        )
        body, model = await post_generate_content(
            base_url=self.base_url,
            api_key=self.api_key,
            models=self.models,
            payload=self.build_payload(image, image_type),
            timeout_seconds=self.timeout_seconds,
            transport=self.transport,
        )
        return self.parse_response(body, model=model)

    def parse_response(
        self, body: dict[str, Any], *, model: str | None = None
    ) -> EnrichmentResult:
        block_reason = (body.get("promptFeedback") or {}).get("blockReason")
        if block_reason:
            raise EnrichmentBlockedError(str(block_reason))

        candidates = body.get("candidates") or []
        if not candidates:
            raise EnrichmentProviderError(
                "Gemini returned no candidate", retriable=True
            )
        candidate = candidates[0]
        finish_reason = str(candidate.get("finishReason") or "")
        if finish_reason in BLOCKING_FINISH_REASONS:
            raise EnrichmentBlockedError(finish_reason)

        parts = (candidate.get("content") or {}).get("parts") or []
        text = "".join(
            str(part.get("text", ""))
            for part in parts
            if isinstance(part, dict) and not part.get("thought")
        )
        try:
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                raise TypeError("response is not an object")
        except (TypeError, ValueError) as exc:
            raise EnrichmentProviderError(
                f"Gemini returned invalid JSON (finishReason={finish_reason or 'none'})",
                retriable=True,
            ) from exc

        caption_en = clean_caption(parsed.get("caption_en"))
        caption_fr = clean_caption(parsed.get("caption_fr"))
        tags = normalize_tags(parsed.get("tags_fr"), parsed.get("tags_en"))
        if not (caption_en or caption_fr) and not tags:
            raise EnrichmentProviderError(
                "Gemini returned an empty description", retriable=True
            )

        raw_usage = body.get("usageMetadata") or {}
        usage = {
            key: int(raw_usage[source])
            for key, source in (
                ("input_tokens", "promptTokenCount"),
                ("output_tokens", "candidatesTokenCount"),
                ("total_tokens", "totalTokenCount"),
            )
            if isinstance(raw_usage.get(source), int)
        }
        return EnrichmentResult(
            caption_en=caption_en,
            caption_fr=caption_fr,
            tags=tags,
            provider=self.provider,
            model=str(body.get("modelVersion") or model or self.model),
            usage=usage,
        )


def provider_error_message(response: httpx.Response) -> str:
    try:
        message = response.json().get("error", {}).get("message", "")
    except ValueError:
        message = response.text
    # Never echo anything that could contain the key back into job messages.
    return str(message)[:300].replace("key=", "key=***")
