from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

import httpx


def reciprocal_rank_fusion(
    channels: Mapping[str, Sequence[dict[str, Any]]],
    *,
    rank_constant: int = 60,
    limit: int = 20,
    weights: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Weighted Reciprocal Rank Fusion.

    ``weights`` maps a channel name (or a prefix such as ``image_reference``)
    to its weight; unlisted channels weigh 1.0. Weights were tuned on the
    calibration split of the benchmark (docs/adr/0002).
    """
    weights = weights or {}
    fused: dict[str, dict[str, Any]] = {}
    for channel_name, results in channels.items():
        weight = channel_weight(channel_name, weights)
        if weight <= 0:
            continue
        seen_in_channel: set[str] = set()
        for rank, result in enumerate(results, start=1):
            result_id = str(result["id"])
            if result_id in seen_in_channel:
                continue
            seen_in_channel.add(result_id)
            item = fused.setdefault(
                result_id,
                {
                    **result,
                    "id": result_id,
                    "score": 0.0,
                    "channels": {},
                },
            )
            item["score"] += weight / (rank_constant + rank)
            item["channels"][channel_name] = {
                "rank": rank,
                "raw_score": result.get("raw_score"),
            }
            for key, value in result.items():
                if key not in {"score", "channels"} and value not in (None, "", []):
                    item[key] = value

    return sorted(
        fused.values(),
        key=lambda item: (-float(item["score"]), str(item["id"])),
    )[:limit]


def channel_weight(channel_name: str, weights: Mapping[str, float]) -> float:
    if channel_name in weights:
        return float(weights[channel_name])
    for prefix, weight in weights.items():
        if channel_name.startswith(prefix):
            return float(weight)
    return 1.0


def filter_by_score_margin(
    results: Sequence[dict[str, Any]],
    *,
    margin: float,
) -> tuple[list[dict[str, Any]], float | None]:
    scores = [
        float(result["raw_score"])
        for result in results
        if result.get("raw_score") is not None
    ]
    if not scores:
        return list(results), None

    cutoff = max(scores) - margin
    return (
        [
            result
            for result in results
            if result.get("raw_score") is not None
            and float(result["raw_score"]) >= cutoff
        ],
        cutoff,
    )


class LocalRetrievalClient:
    def __init__(
        self,
        *,
        embedding_url: str,
        qdrant_url: str,
        qdrant_api_key: str,
        collection: str,
        score_threshold: float | None = None,
        timeout_seconds: float = 30,
        vector_name: str = "image",
    ) -> None:
        self.vector_name = vector_name
        self.embedding_url = embedding_url.rstrip("/")
        self.qdrant_url = qdrant_url.rstrip("/")
        self.collection = quote(collection, safe="")
        self.score_threshold = score_threshold
        self.timeout_seconds = timeout_seconds
        self.qdrant_headers = (
            {"api-key": qdrant_api_key} if qdrant_api_key else {}
        )

    async def embed_text(self, text: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                f"{self.embedding_url}/embed/text",
                json={"text": text},
            )
            response.raise_for_status()
            return response.json()

    async def model_health(self) -> dict[str, Any]:
        """Identity of the active embedding model (name, runtime)."""
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.get(f"{self.embedding_url}/health/live")
            response.raise_for_status()
            return response.json()

    async def embed_image(
        self,
        content: bytes,
        content_type: str,
        filename: str,
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                f"{self.embedding_url}/embed/image",
                files={"image": (filename, content, content_type)},
            )
            response.raise_for_status()
            return response.json()

    async def ensure_collection(self, vector_size: int) -> None:
        collection_url = f"{self.qdrant_url}/collections/{self.collection}"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.get(
                collection_url,
                headers=self.qdrant_headers,
            )
            if response.status_code == 404:
                created = await client.put(
                    collection_url,
                    headers=self.qdrant_headers,
                    json={
                        "vectors": {
                            self.vector_name: {
                                "size": vector_size,
                                "distance": "Cosine",
                            }
                        }
                    },
                )
                created.raise_for_status()
                return

            response.raise_for_status()
            config = response.json().get("result", {}).get("config", {})
            vectors = config.get("params", {}).get("vectors", {})
            configured_size = vectors.get(self.vector_name, {}).get("size")
            if configured_size is not None and configured_size != vector_size:
                raise RuntimeError(
                    "Qdrant collection vector size mismatch: "
                    f"{configured_size} != {vector_size}"
                )

    async def upsert_vector(
        self,
        *,
        photo_id: str,
        vector: list[float],
        payload: dict[str, Any],
    ) -> None:
        await self.ensure_collection(len(vector))
        url = f"{self.qdrant_url}/collections/{self.collection}/points"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.put(
                url,
                params={"wait": "true"},
                headers=self.qdrant_headers,
                json={
                    "points": [
                        {
                            "id": photo_id,
                            "vector": {self.vector_name: vector},
                            "payload": payload,
                        }
                    ]
                },
            )
            response.raise_for_status()

    async def delete_vectors(self, photo_ids: Sequence[str]) -> None:
        if not photo_ids:
            return
        url = f"{self.qdrant_url}/collections/{self.collection}/points/delete"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                url,
                params={"wait": "true"},
                headers=self.qdrant_headers,
                json={"points": list(photo_ids)},
            )
            if response.status_code == 404:
                return
            response.raise_for_status()

    async def vector_search(
        self,
        vector: list[float],
        *,
        limit: int,
        library_id: str | None = None,
        shooting_id: str | None = None,
        score_threshold: float | None = None,
        photo_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        must: list[dict[str, Any]] = []
        if library_id:
            must.append({"key": "library_id", "match": {"value": library_id}})
        if shooting_id:
            must.append({"key": "shooting_id", "match": {"value": shooting_id}})
        if photo_ids is not None:
            # Rank only these photos (e.g. those matching a date/place filter).
            must.append({"has_id": list(photo_ids)})

        body: dict[str, Any] = {
            "query": vector,
            "using": self.vector_name,
            "limit": limit,
            "with_payload": True,
        }
        if must:
            body["filter"] = {"must": must}
        effective_threshold = (
            score_threshold
            if score_threshold is not None
            else self.score_threshold
        )
        if effective_threshold is not None:
            body["score_threshold"] = effective_threshold

        url = (
            f"{self.qdrant_url}/collections/{self.collection}/points/query"
        )
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                url,
                headers=self.qdrant_headers,
                json=body,
            )
            if response.status_code == 404:
                return []
            response.raise_for_status()
            result = response.json().get("result", {})
            points = result.get("points", result if isinstance(result, list) else [])

        return [
            {
                "id": str(point["id"]),
                **(point.get("payload") or {}),
                "raw_score": point.get("score"),
            }
            for point in points
        ]

    async def fetch_vectors(self, photo_ids: Sequence[str]) -> dict[str, list[float]]:
        if not photo_ids:
            return {}
        url = f"{self.qdrant_url}/collections/{self.collection}/points"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                url,
                headers=self.qdrant_headers,
                json={"ids": list(photo_ids), "with_payload": False, "with_vector": True},
            )
            if response.status_code == 404:
                return {}
            response.raise_for_status()
            points = response.json().get("result", [])
        vectors = {}
        for point in points:
            vector = point.get("vector", {})
            values = vector.get(self.vector_name) if isinstance(vector, dict) else vector
            if values:
                vectors[str(point["id"])] = [float(value) for value in values]
        return vectors


# Task prefixes from each model card. Asymmetric retrieval (short query vs.
# long description) degrades noticeably without them.
EMBEDDING_TEMPLATES: dict[str, tuple[str, str]] = {
    "embeddinggemma": ("task: search result | query: {}", "title: none | text: {}"),
    "qwen3-embedding": (
        "Instruct: Given a photo search query, retrieve photo descriptions "
        "that match it\nQuery:{}",
        "{}",
    ),
    "nomic-embed-text": ("search_query: {}", "search_document: {}"),
}


def embedding_templates(model: str) -> tuple[str, str]:
    family = model.split(":", 1)[0]
    return EMBEDDING_TEMPLATES.get(family, ("{}", "{}"))


def _unit(vector: Sequence[float]) -> list[float]:
    norm = sum(value * value for value in vector) ** 0.5 or 1.0
    return [float(value) / norm for value in vector]


class OllamaTextEmbedder:
    """Text embeddings from a local Ollama server (caption channel)."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        timeout_seconds: float = 60,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.query_template, self.document_template = embedding_templates(model)
        self.timeout_seconds = timeout_seconds
        self.transport = transport

    async def embed(self, texts: Sequence[str], *, is_query: bool) -> list[list[float]]:
        template = self.query_template if is_query else self.document_template
        async with httpx.AsyncClient(
            timeout=self.timeout_seconds, transport=self.transport
        ) as client:
            response = await client.post(
                f"{self.base_url}/api/embed",
                json={
                    "model": self.model,
                    "input": [template.format(text) for text in texts],
                    "keep_alive": "30m",
                },
            )
            response.raise_for_status()
        vectors = response.json().get("embeddings") or []
        if len(vectors) != len(texts):
            raise RuntimeError("Ollama returned an unexpected number of embeddings")
        return [_unit(vector) for vector in vectors]


def caption_document(photo: Mapping[str, Any]) -> str:
    """Text indexed by the caption channel: AI and user descriptions + tags."""
    parts = [
        str(photo.get("ai_caption") or "").strip(),
        str(photo.get("caption") or "").strip(),
    ]
    tags = [*(photo.get("ai_tags") or []), *(photo.get("tags") or [])]
    text = " / ".join(part for part in parts if part)
    if tags:
        unique = ", ".join(dict.fromkeys(str(tag) for tag in tags))
        text = f"{text}. Tags: {unique}" if text else f"Tags: {unique}"
    return text
