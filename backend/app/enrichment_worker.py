"""Worker that enriches photos with captions and tags from a cloud provider.

It runs in its own container (compose profile ``cloud``), separate from the
offline embedding worker, so only this process ever needs Internet egress.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from .config import Settings, get_settings
from .database import Database
from .enrichment import (
    EnrichmentBlockedError,
    EnrichmentError,
    EnrichmentResult,
    GeminiEnrichmentClient,
)
from .queue import JobQueue
from .worker import resolve_storage_file

LOGGER = logging.getLogger("photo_ai.enrichment_worker")
ENRICH_JOB_TYPES = ["ENRICH_PHOTO"]


class EnrichmentClient(Protocol):
    async def describe(self, content: bytes, content_type: str) -> EnrichmentResult: ...


def build_enrichment_client(settings: Settings) -> GeminiEnrichmentClient:
    if not settings.enrichment_enabled:
        raise RuntimeError(
            "Enrichment requires PHOTO_AI_CLOUD_PROVIDERS_ALLOWED=true and "
            "PHOTO_AI_ENRICHMENT_PROVIDER=gemini"
        )
    if settings.gemini_api_key is None or not settings.gemini_api_key.get_secret_value():
        raise RuntimeError("Enrichment requires PHOTO_AI_GEMINI_API_KEY")
    return GeminiEnrichmentClient(
        api_key=settings.gemini_api_key.get_secret_value(),
        model=settings.gemini_model,
        base_url=settings.gemini_base_url,
        timeout_seconds=settings.enrichment_timeout_seconds,
        max_image_side=settings.enrichment_image_max_side,
        fallback_models=settings.gemini_fallback_model_list,
    )


async def process_enrich_job(
    *,
    job: dict[str, Any],
    database: Database,
    client: EnrichmentClient,
    settings: Settings,
) -> str:
    photo_id = str(job["payload"]["photo_id"])
    photo = await asyncio.to_thread(database.get_photo, photo_id)
    if photo is None:
        raise RuntimeError(f"Photo not found: {photo_id}")

    image_path = resolve_storage_file(settings.storage_dir, str(photo["storage_key"]))
    content = await asyncio.to_thread(image_path.read_bytes)
    try:
        result = await client.describe(content, str(photo["content_type"]))
    except EnrichmentBlockedError as exc:
        # A safety refusal is a final answer, not an outage: record it so the
        # backfill does not resend the same image forever.
        await asyncio.to_thread(
            database.complete_enrich_job,
            str(job["id"]),
            photo_id,
            ai_caption="",
            ai_tags=[],
            enrichment={"status": "blocked", "reason": exc.reason},
            message=f"Enrichissement refuse par le fournisseur: {exc.reason}",
        )
        return "blocked"

    await asyncio.to_thread(
        database.complete_enrich_job,
        str(job["id"]),
        photo_id,
        ai_caption=result.ai_caption,
        ai_tags=result.tags,
        enrichment=result.metadata(),
    )
    if settings.caption_search_enabled:
        # The offline worker embeds the new description (it polls PostgreSQL),
        # so this egress-enabled process never talks to Qdrant or Ollama.
        await asyncio.to_thread(database.create_photo_job, "INDEX_CAPTION", photo_id)
    return "done"


async def run_enrichment_worker(settings: Settings) -> None:
    if not settings.persistence_enabled:
        raise RuntimeError("Enrichment worker requires PHOTO_AI_PERSISTENCE_ENABLED=true")
    client = build_enrichment_client(settings)

    database = Database(settings.postgres_dsn)
    queue = (
        JobQueue(settings.redis_url, settings.enrichment_queue_name)
        if settings.queue_enabled
        else None
    )
    await asyncio.to_thread(database.open)
    if queue is not None:
        await asyncio.to_thread(queue.ping)
    LOGGER.info(
        "Enrichment worker ready; provider=%s model=%s queue=%s",
        settings.enrichment_provider,
        settings.gemini_model,
        settings.enrichment_queue_name,
    )

    try:
        while True:
            job = None
            if queue is not None:
                queued_id = await asyncio.to_thread(queue.dequeue, 2)
                if queued_id:
                    job = await asyncio.to_thread(
                        database.claim_job, queued_id, ENRICH_JOB_TYPES
                    )
            if job is None:
                job = await asyncio.to_thread(database.claim_next_job, ENRICH_JOB_TYPES)
            if job is None:
                await asyncio.sleep(settings.worker_poll_seconds)
                continue

            try:
                outcome = await process_enrich_job(
                    job=job, database=database, client=client, settings=settings
                )
                LOGGER.info("Enrichment job %s %s", job["id"], outcome)
            except Exception as exc:
                retriable = getattr(exc, "retriable", True)
                status = await asyncio.to_thread(
                    database.retry_or_fail_job,
                    str(job["id"]),
                    f"{exc.__class__.__name__}: {exc}",
                    # Configuration errors (bad key, unknown model) fail fast.
                    max_attempts=settings.worker_max_attempts if retriable else 0,
                )
                # Log without the traceback payload: it could carry image data.
                LOGGER.warning("Enrichment job %s moved to %s: %s", job["id"], status, exc)
                if status == "PENDING":
                    delay = (
                        settings.enrichment_rate_limit_backoff_seconds
                        if isinstance(exc, EnrichmentError)
                        and getattr(exc, "status_code", None) == 429
                        else settings.worker_poll_seconds
                    )
                    await asyncio.sleep(delay)
                    if queue is not None:
                        await asyncio.to_thread(queue.enqueue, str(job["id"]))
    finally:
        if queue is not None:
            await asyncio.to_thread(queue.close)
        await asyncio.to_thread(database.close)


def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # httpx logs full request URLs at INFO; keep provider traffic out of logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run_enrichment_worker(settings))


if __name__ == "__main__":
    main()
