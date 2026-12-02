from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from backend.app.config import Settings
from backend.app.enrichment import (
    EnrichmentBlockedError,
    EnrichmentProviderError,
    EnrichmentResult,
    GeminiEnrichmentClient,
    normalize_tags,
    prepare_image_for_provider,
)
from backend.app.enrichment_worker import build_enrichment_client, process_enrich_job
from backend.app.query_concepts import concept_coverage


def jpeg_with_exif(size: tuple[int, int] = (2400, 1600)) -> bytes:
    image = Image.new("RGB", size, (200, 30, 30))
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMaker"  # Make
    exif[0x010E] = "GPS 48.85N 2.35E"  # ImageDescription
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif)
    return buffer.getvalue()


def gemini_body(payload: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"parts": [{"text": json.dumps(payload)}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 300,
            "candidatesTokenCount": 80,
            "totalTokenCount": 380,
        },
        "modelVersion": "gemini-test",
        **extra,
    }


def make_client(handler) -> GeminiEnrichmentClient:
    return GeminiEnrichmentClient(
        api_key="test-key",
        model="gemini-test",
        transport=httpx.MockTransport(handler),
        max_image_side=512,
    )


def test_prepared_image_is_downscaled_and_has_no_exif() -> None:
    original = jpeg_with_exif()
    assert b"SecretCameraMaker" in original

    prepared, content_type = prepare_image_for_provider(original, max_side=512)

    assert content_type == "image/jpeg"
    assert b"SecretCameraMaker" not in prepared
    with Image.open(io.BytesIO(prepared)) as image:
        assert max(image.size) == 512
        assert not image.getexif()


def test_tags_are_normalized_and_deduplicated() -> None:
    assert normalize_tags(
        ["Chien", "chien ", "plage!", "x", 3],
        ["Dog", "beach", "chien"],
    ) == ["chien", "plage", "dog", "beach"]


def test_gemini_request_contract_and_parsing() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json=gemini_body(
                {
                    "caption_en": "A red dog runs on a sandy beach.",
                    "caption_fr": "Un chien roux court sur une plage de sable.",
                    "tags_en": ["dog", "beach"],
                    "tags_fr": ["chien", "plage"],
                }
            ),
        )

    result = asyncio.run(make_client(handler).describe(jpeg_with_exif(), "image/jpeg"))

    assert seen["url"].endswith("/v1beta/models/gemini-test:generateContent")
    assert seen["key"] == "test-key"
    assert "key=" not in seen["url"]
    config = seen["body"]["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert config["responseSchema"]["required"] == [
        "caption_en",
        "caption_fr",
        "tags_en",
        "tags_fr",
    ]
    inline = seen["body"]["contents"][0]["parts"][1]["inline_data"]
    assert inline["mime_type"] == "image/jpeg"
    assert b"SecretCameraMaker" not in base64.b64decode(inline["data"])

    assert result.tags == ["chien", "plage", "dog", "beach"]
    assert result.ai_caption.startswith("Un chien roux")
    assert "red dog" in result.ai_caption
    assert result.usage == {"input_tokens": 300, "output_tokens": 80, "total_tokens": 380}
    assert result.metadata()["status"] == "done"


def test_thought_parts_are_ignored() -> None:
    body = gemini_body({"caption_en": "A cat.", "caption_fr": "Un chat.", "tags_en": [], "tags_fr": []})
    body["candidates"][0]["content"]["parts"].insert(0, {"text": "thinking...", "thought": True})
    result = make_client(lambda r: httpx.Response(200, json=body)).parse_response(body)
    assert result.caption_en == "A cat."


@pytest.mark.parametrize(
    "body",
    [
        {"promptFeedback": {"blockReason": "SAFETY"}},
        {"candidates": [{"finishReason": "IMAGE_SAFETY", "content": {"parts": []}}]},
    ],
)
def test_safety_blocks_are_final(body: dict[str, Any]) -> None:
    client = make_client(lambda r: httpx.Response(200, json=body))
    with pytest.raises(EnrichmentBlockedError) as error:
        asyncio.run(client.describe(jpeg_with_exif((64, 64)), "image/jpeg"))
    assert error.value.retriable is False


@pytest.mark.parametrize(
    ("status", "retriable"),
    [(429, True), (503, True), (400, False), (403, False)],
)
def test_http_errors_are_classified(status: int, retriable: bool) -> None:
    client = make_client(
        lambda r: httpx.Response(status, json={"error": {"message": "nope key=abc"}})
    )
    with pytest.raises(EnrichmentProviderError) as error:
        asyncio.run(client.describe(jpeg_with_exif((64, 64)), "image/jpeg"))
    assert error.value.retriable is retriable
    assert error.value.status_code == status
    assert "key=abc" not in str(error.value)


@pytest.mark.parametrize("status", [404, 429, 503])
def test_fallback_model_is_tried_after_model_failure(status: int) -> None:
    calls: list[str] = []
    payload = {"caption_en": "A red wall", "caption_fr": "Un mur rouge", "tags_en": ["wall"], "tags_fr": ["mur"]}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if "primary" in request.url.path:
            return httpx.Response(status, json={"error": {"message": "unavailable"}})
        body = gemini_body(payload)
        body.pop("modelVersion")
        return httpx.Response(200, json=body)

    client = GeminiEnrichmentClient(
        api_key="test-key",
        model="primary",
        fallback_models=["backup", "primary", " "],
        transport=httpx.MockTransport(handler),
    )
    assert client.models == ["primary", "backup"]
    result = asyncio.run(client.describe(jpeg_with_exif((64, 64)), "image/jpeg"))
    assert calls == ["/v1beta/models/primary:generateContent", "/v1beta/models/backup:generateContent"]
    assert result.model == "backup"


def test_config_errors_do_not_try_fallbacks() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(403, json={"error": {"message": "forbidden"}})

    client = GeminiEnrichmentClient(
        api_key="test-key",
        model="primary",
        fallback_models=["backup"],
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(EnrichmentProviderError) as error:
        asyncio.run(client.describe(jpeg_with_exif((64, 64)), "image/jpeg"))
    assert error.value.retriable is False
    assert len(calls) == 1


def test_unprefixed_dotenv_keys_are_ignored(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "VLM_ENABLED=true\nGEMINI_MODEL=leaked\nPHOTO_AI_LOG_LEVEL=DEBUG\n",
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    assert settings.vlm_enabled is False
    assert settings.gemini_model == "gemini-2.5-flash-lite"
    assert settings.log_level == "DEBUG"


def test_fallback_models_setting_is_comma_separated() -> None:
    settings = Settings(gemini_fallback_models="a, b,,c ")
    assert settings.gemini_fallback_model_list == ["a", "b", "c"]


def test_invalid_json_is_retriable() -> None:
    body = {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "{\"cap"}]}}]}
    client = make_client(lambda r: httpx.Response(200, json=body))
    with pytest.raises(EnrichmentProviderError) as error:
        asyncio.run(client.describe(jpeg_with_exif((64, 64)), "image/jpeg"))
    assert error.value.retriable is True


def test_cloud_provider_is_opt_in() -> None:
    assert Settings().enrichment_enabled is False
    with pytest.raises(ValidationError, match="cloud_providers_allowed"):
        Settings(enrichment_provider="gemini")
    with pytest.raises(ValidationError, match="not allowlisted"):
        Settings(
            enrichment_provider="gemini",
            cloud_providers_allowed=True,
            gemini_base_url="https://evil.example.com",
        )
    settings = Settings(enrichment_provider="gemini", cloud_providers_allowed=True)
    assert settings.enrichment_enabled is True


def test_worker_requires_api_key() -> None:
    settings = Settings(enrichment_provider="gemini", cloud_providers_allowed=True)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        build_enrichment_client(settings)


class FakeDatabase:
    def __init__(self, photo: dict[str, Any]) -> None:
        self.photo = photo
        self.completed: list[dict[str, Any]] = []

    def get_photo(self, photo_id: str) -> dict[str, Any] | None:
        return self.photo if photo_id == self.photo["id"] else None

    def complete_enrich_job(self, job_id: str, photo_id: str, **kwargs: Any) -> None:
        self.completed.append({"job_id": job_id, "photo_id": photo_id, **kwargs})


class FakeClient:
    def __init__(self, outcome: EnrichmentResult | Exception) -> None:
        self.outcome = outcome

    async def describe(self, content: bytes, content_type: str) -> EnrichmentResult:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def run_job(tmp_path: Path, outcome: EnrichmentResult | Exception) -> tuple[str, FakeDatabase]:
    (tmp_path / "abc.jpg").write_bytes(jpeg_with_exif((32, 32)))
    database = FakeDatabase(
        {"id": "p1", "storage_key": "abc.jpg", "content_type": "image/jpeg"}
    )
    result = asyncio.run(
        process_enrich_job(
            job={"id": "j1", "payload": {"photo_id": "p1"}},
            database=database,  # type: ignore[arg-type]
            client=FakeClient(outcome),
            settings=Settings(storage_dir=tmp_path),
        )
    )
    return result, database


def test_worker_stores_enrichment(tmp_path: Path) -> None:
    outcome, database = run_job(
        tmp_path,
        EnrichmentResult(
            caption_en="A dog.",
            caption_fr="Un chien.",
            tags=["chien", "dog"],
            provider="gemini",
            model="gemini-test",
        ),
    )
    assert outcome == "done"
    stored = database.completed[0]
    assert stored["ai_caption"] == "Un chien. / A dog."
    assert stored["ai_tags"] == ["chien", "dog"]
    assert stored["enrichment"]["provider"] == "gemini"


def test_worker_records_safety_block_without_retry(tmp_path: Path) -> None:
    outcome, database = run_job(tmp_path, EnrichmentBlockedError("SAFETY"))
    assert outcome == "blocked"
    assert database.completed[0]["enrichment"] == {"status": "blocked", "reason": "SAFETY"}


def test_ai_fields_count_as_lexical_evidence() -> None:
    item = {
        "caption": "",
        "original_filename": "IMG_0001.jpg",
        "tags": [],
        "ai_caption": "Un chien court sur la plage / A dog runs on the beach",
        "ai_tags": ["chien", "plage"],
    }
    matched, total, minimum = concept_coverage("chien plage", item)
    assert matched == total == minimum == 2


def api_settings(tmp_path: Path, **overrides: Any) -> Settings:
    from backend.tests.test_api import ROOT

    return Settings(
        environment="test",
        storage_dir=tmp_path,
        model_registry_path=ROOT / "ml" / "model_registry.json",
        require_infrastructure=False,
        **overrides,
    )


def test_privacy_reports_no_cloud_role_by_default(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from backend.app.main import create_app

    with TestClient(create_app(api_settings(tmp_path))) as client:
        privacy = client.get("/api/v1/system/privacy").json()
        assert privacy["cloud_providers_allowed"] is False
        assert privacy["cloud_roles"] == []
        backfill = client.post("/api/v1/enrichment/backfill", json={})
        assert backfill.status_code == 409
        assert client.get("/api/v1/enrichment/status").json()["enabled"] is False


def test_privacy_discloses_active_cloud_role(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from backend.app.main import create_app

    settings = api_settings(
        tmp_path,
        cloud_providers_allowed=True,
        enrichment_provider="gemini",
        gemini_api_key="must-not-leak",
    )
    with TestClient(create_app(settings)) as client:
        response = client.get("/api/v1/system/privacy")
        roles = response.json()["cloud_roles"]
        assert [role["host"] for role in roles] == ["generativelanguage.googleapis.com"]
        assert "EXIF" in roles[0]["data_sent"]
        assert "must-not-leak" not in response.text
