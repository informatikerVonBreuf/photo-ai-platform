from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

# Cloud provider hosts that may receive data when cloud providers are
# explicitly allowed. Anything else is rejected at startup.
CLOUD_PROVIDER_HOSTS = {
    "gemini": {"generativelanguage.googleapis.com"},
}


LOCAL_SERVICE_HOSTS = {
    "embedding",
    "ollama",
    # Docker Desktop alias of the host machine (e.g. a native Ollama server).
    "host.docker.internal",
    "localhost",
    "postgres",
    "qdrant",
    "redis",
    "minio",
    "llama",
}


def is_private_host(host: str | None) -> bool:
    if not host:
        return False
    normalized = host.strip("[]").lower()
    if normalized in LOCAL_SERVICE_HOSTS:
        return True
    try:
        return ipaddress.ip_address(normalized).is_private
    except ValueError:
        return False


def endpoint_host(value: str) -> str | None:
    return urlparse(value).hostname


class PrefixedDotEnvSettingsSource(DotEnvSettingsSource):
    """Read only PHOTO_AI_* keys from the .env file.

    The repository .env also feeds docker compose with unprefixed keys such as
    VLM_ENABLED or GEMINI_MODEL. pydantic-settings would otherwise match those
    against field names (its "extra" handling ignores env_prefix), silently
    enabling cloud roles for tests and local runs.
    """

    def _load_env_vars(self) -> Mapping[str, str | None]:
        prefix = self.env_prefix.lower()
        return {
            key: value
            for key, value in super()._load_env_vars().items()
            if key.lower().startswith(prefix)
        }


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PHOTO_AI_",
        env_file=".env",
        env_file_encoding="utf-8",
        # Compose passes unset optional values as empty strings.
        env_ignore_empty=True,
        extra="ignore",
    )

    app_name: str = "Photo AI Platform API"
    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://127.0.0.1:5173", "http://localhost:5173"]
    )

    storage_dir: Path = Path("var/photos")
    model_registry_path: Path = Path("ml/model_registry.json")
    max_upload_mb: int = Field(default=50, ge=1, le=500)
    max_upload_files: int = Field(default=100, ge=1, le=1000)

    external_network_allowed: bool = False
    offline_required: bool = True
    require_infrastructure: bool = False
    persistence_enabled: bool = False
    queue_enabled: bool = False
    vector_search_enabled: bool = False
    embedding_service_enabled: bool = False
    vlm_enabled: bool = False

    postgres_dsn: str = "postgresql://photo_ai:photo_ai@127.0.0.1:5432/photo_ai"
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: str = "change-me"
    qdrant_collection: str = "photos_tinyclip_v1"
    redis_url: str = "redis://127.0.0.1:6379/0"
    redis_queue_name: str = "photo_ai:jobs"
    worker_poll_seconds: float = Field(default=2.0, ge=0.1, le=60)
    worker_max_attempts: int = Field(default=3, ge=1, le=20)
    minio_url: str = "http://127.0.0.1:9000"
    embedding_service_url: str = "http://127.0.0.1:8001"
    model_server_url: str = "http://127.0.0.1:8080"
    search_candidate_limit: int = Field(default=50, ge=10, le=500)
    search_max_query_chars: int = Field(default=2000, ge=100, le=20_000)
    rrf_rank_constant: int = Field(default=60, ge=1, le=1000)
    # Per-channel RRF weights, e.g. {"lexical": 0.1}. Unlisted channels = 1.0.
    rrf_weights: dict[str, float] = Field(default_factory=dict)
    vector_score_threshold: float | None = Field(default=None, ge=-1, le=1)
    text_vector_score_threshold: float | None = Field(default=0.28, ge=-1, le=1)
    text_vector_relative_margin: float = Field(default=0.06, ge=0, le=2)
    image_vector_score_threshold: float | None = Field(default=0.40, ge=-1, le=1)
    # Caption channel: multilingual dense retrieval over AI + user captions,
    # embedded by a local Ollama model and stored in its own Qdrant collection.
    caption_search_enabled: bool = False
    ollama_url: str = "http://127.0.0.1:11434"
    caption_embedding_model: str = "embeddinggemma:300m"
    caption_collection: str = "photos_caption_v1"
    caption_score_threshold: float | None = Field(default=None, ge=-1, le=1)
    # Query understanding (ADR 0004): dates, places and "how many / when"
    # questions, from EXIF + an offline GeoNames gazetteer.
    query_understanding_enabled: bool = True
    metadata_filter_weight: float = Field(default=2.0, ge=0, le=10)
    metadata_result_limit: int = Field(default=500, ge=10, le=5000)
    geonames_dir: Path | None = None
    # Grounded answers ("ask your photos"): local Ollama model by default.
    answer_provider: Literal["ollama", "gemini"] = "ollama"
    answer_model: str = "qwen3:1.7b"
    answer_max_cards: int = Field(default=8, ge=1, le=20)
    answer_timeout_seconds: float = Field(default=120, ge=5, le=900)
    vlm_model_alias: str = "smolvlm-500m"
    vlm_judge_batch_size: int = Field(default=1, ge=1, le=20)
    vlm_relevance_threshold: float = Field(default=0.70, ge=0, le=1)
    vlm_timeout_seconds: float = Field(default=240, ge=10, le=900)
    vlm_cooldown_seconds: float = Field(default=90, ge=0, le=900)

    # Hybrid opt-in cloud providers. Local remains the default: nothing leaves
    # the platform unless cloud_providers_allowed is true AND a role names a
    # provider. The API key is only needed by the enrichment worker.
    cloud_providers_allowed: bool = False
    enrichment_provider: Literal["none", "gemini"] = "none"
    enrichment_queue_name: str = "photo_ai:enrich"
    enrichment_timeout_seconds: float = Field(default=60, ge=5, le=600)
    enrichment_image_max_side: int = Field(default=1024, ge=256, le=3072)
    enrichment_rate_limit_backoff_seconds: float = Field(default=30, ge=1, le=600)
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-2.5-flash-lite"
    # Comma-separated models tried in order when the primary model is
    # unknown, rate limited or overloaded (HTTP 404/429/5xx).
    gemini_fallback_models: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com"

    # Interactive search judge. "local" keeps the llama.cpp SmolVLM path.
    vlm_judge_provider: Literal["local", "gemini"] = "local"
    gemini_judge_model: str = "gemini-2.5-flash-lite"
    gemini_judge_image_max_side: int = Field(default=768, ge=256, le=2048)
    # Batches reviewed in parallel inside one search (1 for a CPU judge).
    vlm_judge_concurrency: int = Field(default=1, ge=1, le=16)
    # Searches allowed to use the judge at the same time; extra searches get
    # the "busy" text-evidence fallback.
    vlm_max_concurrent_requests: int = Field(default=1, ge=1, le=64)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            PrefixedDotEnvSettingsSource(
                settings_cls,
                env_file=getattr(dotenv_settings, "env_file", None),
                env_file_encoding=getattr(dotenv_settings, "env_file_encoding", None),
            ),
            file_secret_settings,
        )

    @property
    def gemini_fallback_model_list(self) -> list[str]:
        return [
            name.strip()
            for name in self.gemini_fallback_models.split(",")
            if name.strip()
        ]

    @property
    def enrichment_enabled(self) -> bool:
        return self.cloud_providers_allowed and self.enrichment_provider != "none"

    @property
    def cloud_vlm_judge_enabled(self) -> bool:
        return (
            self.cloud_providers_allowed
            and self.vlm_enabled
            and self.vlm_judge_provider != "local"
        )

    def cloud_roles(self) -> list[dict[str, str]]:
        """Roles currently delegated to a cloud provider, for disclosure."""
        roles = []
        host = endpoint_host(self.gemini_base_url) or "invalid"
        if self.enrichment_enabled:
            roles.append(
                {
                    "role": "enrichment",
                    "provider": self.enrichment_provider,
                    "model": self.gemini_model,
                    "fallback_models": ", ".join(self.gemini_fallback_model_list),
                    "host": host,
                    "data_sent": (
                        f"image JPEG <= {self.enrichment_image_max_side}px "
                        "re-encoded without EXIF/GPS, fixed instruction prompt"
                    ),
                }
            )
        if self.cloud_vlm_judge_enabled:
            roles.append(
                {
                    "role": "vlm_judge",
                    "provider": self.vlm_judge_provider,
                    "model": self.gemini_judge_model,
                    "fallback_models": ", ".join(self.gemini_fallback_model_list),
                    "host": host,
                    "data_sent": (
                        "search query text, candidate captions and images JPEG "
                        f"<= {self.gemini_judge_image_max_side}px re-encoded "
                        "without EXIF/GPS, only when the user enables the "
                        "VLM check"
                    ),
                }
            )
        if self.cloud_answer_enabled:
            roles.append(
                {
                    "role": "answer",
                    "provider": self.answer_provider,
                    "model": self.answer_model,
                    "fallback_models": ", ".join(self.gemini_fallback_model_list),
                    "host": host,
                    "data_sent": (
                        "question text and text descriptions (captions, tags, "
                        "album names) of the retrieved photos; no image"
                    ),
                }
            )
        return roles

    @property
    def cloud_answer_enabled(self) -> bool:
        return self.cloud_providers_allowed and self.answer_provider == "gemini"

    @model_validator(mode="after")
    def reject_external_dependencies(self) -> Settings:
        if self.queue_enabled and not self.persistence_enabled:
            raise ValueError("queue_enabled requires persistence_enabled")
        if self.vector_search_enabled and not self.embedding_service_enabled:
            raise ValueError(
                "vector_search_enabled requires embedding_service_enabled"
            )

        cloud_providers = {
            "enrichment_provider": self.enrichment_provider,
            "vlm_judge_provider": self.vlm_judge_provider,
            "answer_provider": self.answer_provider,
        }
        for setting, provider in cloud_providers.items():
            if provider in {"none", "local", "ollama"}:
                continue
            if not self.cloud_providers_allowed:
                raise ValueError(
                    f"{setting}={provider} requires cloud_providers_allowed=true"
                )
            host = endpoint_host(self.gemini_base_url)
            if host not in CLOUD_PROVIDER_HOSTS[provider] and not is_private_host(host):
                raise ValueError(
                    f"Cloud provider host {host or 'invalid'} is not allowlisted"
                )

        if self.external_network_allowed:
            return self

        endpoints = {
            "postgres_dsn": self.postgres_dsn,
            "qdrant_url": self.qdrant_url,
            "redis_url": self.redis_url,
            "minio_url": self.minio_url,
            "embedding_service_url": self.embedding_service_url,
            "model_server_url": self.model_server_url,
            "ollama_url": self.ollama_url,
        }
        external = [
            f"{name}={endpoint_host(value) or 'invalid'}"
            for name, value in endpoints.items()
            if not is_private_host(endpoint_host(value))
        ]
        if external:
            raise ValueError(
                "External service endpoints are forbidden: " + ", ".join(external)
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
