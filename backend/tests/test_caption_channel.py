from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.app.answer import search_query_from_question
from backend.app.api import apply_text_evidence_policy
from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.retrieval import OllamaTextEmbedder, caption_document, embedding_templates
from backend.app.worker import CaptionIndexer, process_caption_job

ROOT = Path(__file__).resolve().parents[2]

GIRAFFE = {
    "id": "giraffe",
    "url": "/media/giraffe.jpg",
    "original_filename": "giraffe.jpg",
    "caption": "",
    "tags": [],
    "ai_caption": "Deux girafes sous un arbre / Two giraffes under a tree",
    "ai_tags": ["girafe", "arbre"],
    "library_id": None,
    "shooting_id": None,
}


def test_caption_document_merges_ai_and_user_text() -> None:
    photo = {**GIRAFFE, "caption": "Safari 2024", "tags": ["vacances", "girafe"]}
    assert caption_document(photo) == (
        "Deux girafes sous un arbre / Two giraffes under a tree / Safari 2024. "
        "Tags: girafe, arbre, vacances"
    )
    assert caption_document({"tags": ["chien"]}) == "Tags: chien"
    assert caption_document({}) == ""


def test_embedding_templates_follow_model_cards() -> None:
    assert embedding_templates("embeddinggemma:300m")[0].startswith("task: search result")
    assert embedding_templates("qwen3-embedding:0.6b")[0].startswith("Instruct:")
    assert embedding_templates("unknown:1b") == ("{}", "{}")


def test_ollama_embedder_prefixes_and_normalizes() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"embeddings": [[3.0, 4.0]]})

    embedder = OllamaTextEmbedder(
        base_url="http://ollama:11434",
        model="embeddinggemma:300m",
        transport=httpx.MockTransport(handler),
    )
    [vector] = asyncio.run(embedder.embed(["girafes"], is_query=True))
    assert seen["input"] == ["task: search result | query: girafes"]
    assert vector == [0.6, 0.8]


class FakeEmbedder:
    model = "fake"

    async def embed(self, texts: list[str], *, is_query: bool) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]


class FakeIndex:
    def __init__(self) -> None:
        self.upserts: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.searches: list[float | None] = []

    async def upsert_vector(self, *, photo_id: str, vector: list[float], payload: dict) -> None:
        self.upserts.append({"id": photo_id, "payload": payload})

    async def delete_vectors(self, photo_ids: list[str]) -> None:
        self.deleted.extend(photo_ids)

    async def vector_search(self, vector, *, limit, library_id, shooting_id, score_threshold):
        self.searches.append(score_threshold)
        return [{"id": "giraffe", "raw_score": 0.71}]


class FakeDatabase:
    def __init__(self, photo: dict[str, Any] | None) -> None:
        self.photo = photo
        self.completed: list[tuple[str, str]] = []

    def get_photo(self, photo_id: str) -> dict[str, Any] | None:
        return self.photo

    def get_photos(self, photo_ids: list[str]) -> dict[str, dict[str, Any]]:
        return {"giraffe": GIRAFFE} if "giraffe" in photo_ids else {}

    def complete_job(self, job_id: str, message: str) -> None:
        self.completed.append((job_id, message))

    def lexical_search(self, query: str, **_: Any) -> list[dict[str, Any]]:
        return []


def indexer_with_fakes(settings: Settings) -> tuple[CaptionIndexer, FakeIndex]:
    indexer = CaptionIndexer(settings)
    index = FakeIndex()
    indexer.embedder = FakeEmbedder()  # type: ignore[assignment]
    indexer.index = index  # type: ignore[assignment]
    return indexer, index


def test_caption_job_upserts_document_payload(tmp_path: Path) -> None:
    indexer, index = indexer_with_fakes(Settings(storage_dir=tmp_path))
    database = FakeDatabase(GIRAFFE)
    asyncio.run(
        process_caption_job(
            job={"id": "job-1", "payload": {"photo_id": "giraffe"}},
            database=database,  # type: ignore[arg-type]
            indexer=indexer,
        )
    )
    assert index.upserts[0]["id"] == "giraffe"
    assert index.upserts[0]["payload"]["document"].startswith("Deux girafes")
    assert database.completed == [("job-1", "Description indexee (fake)")]


def test_caption_job_removes_photos_without_text(tmp_path: Path) -> None:
    indexer, index = indexer_with_fakes(Settings(storage_dir=tmp_path))
    empty = {**GIRAFFE, "ai_caption": "", "ai_tags": []}
    asyncio.run(
        process_caption_job(
            job={"id": "job-2", "payload": {"photo_id": "giraffe"}},
            database=FakeDatabase(empty),  # type: ignore[arg-type]
            indexer=indexer,
        )
    )
    assert index.deleted == ["giraffe"] and index.upserts == []


def test_semantic_evidence_rescues_cross_lingual_matches() -> None:
    results = [{"id": "giraffe"}, {"id": "image-only"}]
    kept, diagnostics = apply_text_evidence_policy(
        results,
        query="giraffes under a tree",
        lexical_results=[],
        semantic_results=[{"id": "giraffe", "raw_score": 0.7}],
    )
    assert [item["id"] for item in kept] == ["giraffe"]
    assert diagnostics["mode"] == "text_evidence_required"
    assert diagnostics["semantic_supported"] == 1


def test_question_rewrite_keeps_visual_content() -> None:
    assert search_query_from_question("Montre-moi les photos où on voit des girafes ?") == (
        "les des girafes"
    )
    assert search_query_from_question("photos ?") == "photos ?"


class StubAnswer:
    model = "stub"

    async def complete(self, instruction: str, user_prompt: str):
        assert "girafes" in user_prompt
        return {"found": True, "answer": "Oui, deux girafes [P1].", "photos": ["P1"]}, {}


def test_search_and_ask_use_the_caption_channel(tmp_path: Path) -> None:
    settings = Settings(
        environment="test",
        storage_dir=tmp_path,
        model_registry_path=ROOT / "ml" / "model_registry.json",
        caption_search_enabled=True,
        caption_score_threshold=0.5,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        index = FakeIndex()
        app.state.database = FakeDatabase(GIRAFFE)
        app.state.caption_index = index
        app.state.caption_embedder = FakeEmbedder()
        app.state.answer_client = StubAnswer()
        search = client.post("/search", data={"mode": "text", "query": "girafes"})
        ask = client.post("/api/v1/ask", json={"question": "As-tu des photos de girafes ?"})

    assert search.status_code == 200
    assert search.json()["channels"] == ["lexical", "caption_dense"]
    assert [item["id"] for item in search.json()["results"]] == ["giraffe"]
    assert index.searches == [0.5, 0.5]
    assert ask.status_code == 200
    body = ask.json()
    assert body["found"] is True and body["grounded"] is True
    assert body["citations"][0]["photo_id"] == "giraffe"
    assert body["citations"][0]["url"] == "/media/giraffe.jpg"
    assert body["retrieval"]["search_query"] == "des de girafes"


def test_weighted_rrf_downweights_and_drops_channels() -> None:
    from backend.app.retrieval import reciprocal_rank_fusion

    channels = {
        "lexical": [{"id": "a"}, {"id": "b"}],
        "text_image": [{"id": "b"}, {"id": "c"}],
        "image_reference_1": [{"id": "c"}],
    }
    equal = reciprocal_rank_fusion(channels, limit=3)
    weighted = reciprocal_rank_fusion(
        channels, limit=3, weights={"lexical": 0.1, "image_reference": 0}
    )
    assert equal[0]["id"] == "b"
    assert [item["id"] for item in weighted] == ["b", "c", "a"]
    assert "image_reference_1" not in weighted[1]["channels"]


def test_ask_stream_sends_photos_before_the_answer(tmp_path: Path) -> None:
    settings = Settings(
        environment="test",
        storage_dir=tmp_path,
        model_registry_path=ROOT / "ml" / "model_registry.json",
        caption_search_enabled=True,
        caption_score_threshold=0.5,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        app.state.database = FakeDatabase(GIRAFFE)
        app.state.caption_index = FakeIndex()
        app.state.caption_embedder = FakeEmbedder()
        app.state.answer_client = StubAnswer()
        response = client.post("/api/v1/ask/stream", json={"question": "As-tu des girafes ?"})
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [block for block in response.text.split("\n\n") if block.strip()]
    names = [block.splitlines()[0].removeprefix("event: ") for block in events]
    assert names == ["retrieval", "answer"]
    retrieval = json.loads(events[0].splitlines()[1].removeprefix("data: "))
    answer = json.loads(events[1].splitlines()[1].removeprefix("data: "))
    assert retrieval["photos"][0]["photo_id"] == "giraffe"
    assert answer["found"] is True and answer["citations"][0]["photo_id"] == "giraffe"
