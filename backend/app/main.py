from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .answer import GeminiAnswerClient, OllamaAnswerClient
from .api import router
from .assistant import LocalAssistantClient
from .cloud_vlm import GeminiVlmJudgeClient
from .config import Settings, get_settings
from .database import Database
from .query_understanding import QueryUnderstanding
from .queue import JobQueue
from .retrieval import LocalRetrievalClient, OllamaTextEmbedder
from .vlm import LocalVlmJudgeClient


def build_answer_client(
    settings: Settings,
) -> OllamaAnswerClient | GeminiAnswerClient:
    if settings.cloud_answer_enabled:
        api_key = settings.gemini_api_key
        if api_key is None or not api_key.get_secret_value():
            raise RuntimeError("ANSWER_PROVIDER=gemini requires PHOTO_AI_GEMINI_API_KEY")
        return GeminiAnswerClient(
            api_key=api_key.get_secret_value(),
            model=settings.answer_model,
            fallback_models=settings.gemini_fallback_model_list,
            base_url=settings.gemini_base_url,
            timeout_seconds=settings.answer_timeout_seconds,
        )
    return OllamaAnswerClient(
        base_url=settings.ollama_url,
        model=settings.answer_model,
        timeout_seconds=settings.answer_timeout_seconds,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    active_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        active_settings.storage_dir.mkdir(parents=True, exist_ok=True)
        database: Database | None = None
        job_queue: JobQueue | None = None
        enrichment_queue: JobQueue | None = None
        app.state.database = None
        app.state.query_understanding = None
        app.state.job_queue = None
        app.state.enrichment_queue = None
        app.state.retrieval = None
        app.state.vlm_judge = None
        app.state.caption_index = None
        app.state.caption_embedder = None
        app.state.answer_client = build_answer_client(active_settings)
        # A Semaphore(1) behaves like the former Lock for the CPU judge.
        app.state.vlm_lock = asyncio.Semaphore(
            active_settings.vlm_max_concurrent_requests
        )
        app.state.vlm_retry_after = 0.0
        app.state.assistant = LocalAssistantClient(
            server_url=active_settings.model_server_url,
            model=active_settings.vlm_model_alias,
            timeout_seconds=active_settings.vlm_timeout_seconds,
        )

        try:
            if active_settings.persistence_enabled:
                database = Database(active_settings.postgres_dsn)
                await asyncio.to_thread(database.open)
                app.state.database = database
                app.state.query_understanding = QueryUnderstanding(database)

            if active_settings.queue_enabled:
                job_queue = JobQueue(
                    active_settings.redis_url,
                    active_settings.redis_queue_name,
                )
                await asyncio.to_thread(job_queue.ping)
                app.state.job_queue = job_queue
                if active_settings.enrichment_enabled:
                    enrichment_queue = JobQueue(
                        active_settings.redis_url,
                        active_settings.enrichment_queue_name,
                    )
                    app.state.enrichment_queue = enrichment_queue

            if active_settings.embedding_service_enabled:
                app.state.retrieval = LocalRetrievalClient(
                    embedding_url=active_settings.embedding_service_url,
                    qdrant_url=active_settings.qdrant_url,
                    qdrant_api_key=active_settings.qdrant_api_key,
                    collection=active_settings.qdrant_collection,
                    score_threshold=active_settings.vector_score_threshold,
                )

            if active_settings.caption_search_enabled:
                app.state.caption_embedder = OllamaTextEmbedder(
                    base_url=active_settings.ollama_url,
                    model=active_settings.caption_embedding_model,
                    timeout_seconds=30,
                )
                app.state.caption_index = LocalRetrievalClient(
                    embedding_url=active_settings.embedding_service_url,
                    qdrant_url=active_settings.qdrant_url,
                    qdrant_api_key=active_settings.qdrant_api_key,
                    collection=active_settings.caption_collection,
                    vector_name="caption",
                )

            if active_settings.cloud_vlm_judge_enabled:
                api_key = active_settings.gemini_api_key
                if api_key is None or not api_key.get_secret_value():
                    raise RuntimeError(
                        "VLM_JUDGE_PROVIDER=gemini requires PHOTO_AI_GEMINI_API_KEY"
                    )
                app.state.vlm_judge = GeminiVlmJudgeClient(
                    api_key=api_key.get_secret_value(),
                    model=active_settings.gemini_judge_model,
                    base_url=active_settings.gemini_base_url,
                    timeout_seconds=active_settings.vlm_timeout_seconds,
                    max_image_side=active_settings.gemini_judge_image_max_side,
                    fallback_models=active_settings.gemini_fallback_model_list,
                )
            elif active_settings.vlm_enabled:
                app.state.vlm_judge = LocalVlmJudgeClient(
                    server_url=active_settings.model_server_url,
                    model=active_settings.vlm_model_alias,
                    timeout_seconds=active_settings.vlm_timeout_seconds,
                )

            yield
        finally:
            if job_queue is not None:
                await asyncio.to_thread(job_queue.close)
            if enrichment_queue is not None:
                await asyncio.to_thread(enrichment_queue.close)
            if database is not None:
                await asyncio.to_thread(database.close)

    app = FastAPI(
        title=active_settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = active_settings
    app.add_middleware(
        CORSMiddleware,
        allow_origins=active_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    app.include_router(router)
    app.mount(
        "/media",
        StaticFiles(directory=active_settings.storage_dir, check_dir=False),
        name="media",
    )
    return app


app = create_app()
