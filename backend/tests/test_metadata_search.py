from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.metadata_indexer import MetadataIndexer
from backend.app.query_understanding import QueryUnderstanding
from backend.tests.test_query_understanding import jpeg_with_exif, write_gazetteer

ROOT = Path(__file__).resolve().parents[2]

PHOTOS = {
    "noel": {"taken_at": datetime(2023, 12, 25, 19), "place_keys": ["gn:1", "cc:FR"],
             "country_code": "FR", "place_label": "Lyon, Rhône, France"},
    "mai": {"taken_at": datetime(2024, 5, 1, 10), "place_keys": ["gn:1", "cc:FR"],
            "country_code": "FR", "place_label": "Lyon, Rhône, France"},
    "nankin": {"taken_at": datetime(2023, 3, 12, 9), "place_keys": ["gn:3", "cc:CN"],
               "country_code": "CN", "place_label": "Nanjing, Jiangsu, China"},
    "sans_exif": {"taken_at": None, "place_keys": [], "country_code": None, "place_label": ""},
}


class MetadataDatabase:
    def __init__(self) -> None:
        self.captures: list[dict[str, Any]] = []
        self.places: list[dict[str, Any]] = []

    # API side
    def places_version(self) -> tuple[int, str]:
        return 2, "v1"

    def place_rows(self) -> list[dict[str, Any]]:
        return [
            {"key": "gn:1", "level": "locality", "name": "Lyon", "aliases": ["Lyon", "Lyons"]},
            {"key": "gn:3", "level": "locality", "name": "Nanjing", "aliases": ["Nankin"]},
        ]

    def metadata_candidates(self, **_: Any) -> list[dict[str, Any]]:
        return [{"id": key, "nearby_place_keys": [], **row} for key, row in PHOTOS.items()]

    def get_photos(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        return {
            i: {"id": i, "url": f"/media/{i}.jpg", "original_filename": f"{i}.jpg",
                "caption": "", "tags": [], "ai_caption": "", "ai_tags": [],
                "taken_at": PHOTOS[i]["taken_at"], "place_label": PHOTOS[i]["place_label"]}
            for i in ids if i in PHOTOS
        }

    def lexical_search(self, query: str, **_: Any) -> list[dict[str, Any]]:
        return []

    # worker side
    def missing_place_keys(self, keys: list[str]) -> list[str]:
        return keys

    def upsert_places(self, rows: list[dict[str, Any]]) -> None:
        self.places.extend(rows)

    def update_photo_capture(self, photo_id: str, **fields: Any) -> None:
        self.captures.append({"photo_id": photo_id, **fields})


def client_with(database: MetadataDatabase, tmp_path: Path) -> tuple[Any, TestClient]:
    settings = Settings(
        environment="test",
        storage_dir=tmp_path,
        model_registry_path=ROOT / "ml" / "model_registry.json",
    )
    app = create_app(settings)
    return app, TestClient(app)


def test_metadata_only_queries_are_exact_and_can_abstain(tmp_path: Path) -> None:
    database = MetadataDatabase()
    app, client = client_with(database, tmp_path)
    with client:
        app.state.database = database
        app.state.query_understanding = QueryUnderstanding(database)
        lyon = client.post("/search", data={"mode": "text", "query": "photos de Lyon"}).json()
        noel = client.post("/search", data={"mode": "text", "query": "Noël 2023 à Lyon"}).json()
        nankin = client.post("/search", data={"mode": "text", "query": "photos à Nankin"}).json()
        none = client.post("/search", data={"mode": "text", "query": "photos à Lyon en 2019"}).json()

    assert lyon["strategy"] == "metadata_filter"
    assert [r["id"] for r in lyon["results"]] == ["mai", "noel"]  # newest first
    assert [r["id"] for r in noel["results"]] == ["noel"]
    assert [r["id"] for r in nankin["results"]] == ["nankin"]
    assert none["strategy"] == "metadata_no_match" and none["count"] == 0
    understanding = lyon["diagnostics"]["query_understanding"]
    assert understanding["metadata_only"] and understanding["place_names"] == ["Lyon"]


def test_visual_query_with_place_adds_a_weighted_channel(tmp_path: Path) -> None:
    database = MetadataDatabase()
    app, client = client_with(database, tmp_path)
    with client:
        app.state.database = database
        app.state.query_understanding = QueryUnderstanding(database)
        body = client.post("/search", data={"mode": "text", "query": "sapin de Noël à Lyon"}).json()
    assert "metadata_filter" in body["channels"]
    # "sapin de Noël" is an object, not the 25 December: both Lyon photos stay.
    assert {r["id"] for r in body["results"]} == {"mai", "noel"}
    assert body["diagnostics"]["query_understanding"]["date"] is None


def test_ask_counts_and_dates_without_the_llm(tmp_path: Path) -> None:
    database = MetadataDatabase()
    app, client = client_with(database, tmp_path)
    with client:
        app.state.database = database
        app.state.query_understanding = QueryUnderstanding(database)
        app.state.answer_client = None  # aggregation must not need it
        count = client.post("/api/v1/ask",
                            json={"question": "Combien de photos ai-je prises à Lyon ?"}).json()
        first = client.post("/api/v1/ask", json={
            "question": "Quand suis-je allé à Lyon pour la première fois ?"}).json()
    assert count["model"] == "aggregation" and count["aggregation"]["value"] == 2
    assert count["answer"].startswith("2 photos à Lyon")
    assert {c["photo_id"] for c in count["citations"]} == {"mai", "noel"}
    assert first["aggregation"]["value"] == "2023-12-25"
    assert "25 décembre 2023" in first["answer"]


def test_metadata_indexer_reads_exif_and_registers_places(tmp_path: Path) -> None:
    indexer = MetadataIndexer(write_gazetteer(tmp_path))
    database = MetadataDatabase()
    data = jpeg_with_exif(when="2025:07:14 22:30:00", offset="+02:00",
                          gps=((45.0, 45.0, 0.0), "N", (4.0, 51.0, 0.0), "E"))
    message = asyncio.run(indexer.index_photo(database, "p1", data))  # type: ignore[arg-type]
    capture = database.captures[0]
    assert capture["capture"]["taken_at"] == "2025-07-14T22:30:00"
    assert capture["place_label"] == "Lyon, Rhône, Auvergne-Rhône-Alpes, France"
    assert "gn:1" in capture["place_keys"]
    assert any(row["key"] == "gn:1" and "Lyons" in row["aliases"] for row in database.places)
    assert message.startswith("Métadonnées : 2025-07-14")


def test_metadata_indexer_without_gazetteer_keeps_the_date(tmp_path: Path) -> None:
    indexer = MetadataIndexer(tmp_path / "missing")
    database = MetadataDatabase()
    data = jpeg_with_exif(when="2024:01:02 03:04:05",
                          gps=((45.0, 45.0, 0.0), "N", (4.0, 51.0, 0.0), "E"))
    asyncio.run(indexer.index_photo(database, "p2", data))  # type: ignore[arg-type]
    assert database.captures[0]["place_keys"] == []
    assert database.captures[0]["capture"]["latitude"] == 45.75
