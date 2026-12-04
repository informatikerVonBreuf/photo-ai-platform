"""API side of query understanding: library vocabulary + metadata filters.

Search policy measured on PhotoBench (ADR 0004, ``reports/benchmarks/
photobench``): a query that is *only* a date and/or a place returns exactly
the photos matching those constraints; a query that also describes
something visual keeps the normal channels and adds the matching photos as
a strongly weighted fusion channel (weight 2), so a photo without GPS or a
wrongly parsed place is not lost; constraints that match no photo give an
empty answer.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from .database import Database
from .geo import PlaceVocabulary
from .query_parser import FILLER, ParsedQuery, QueryParser

VOCABULARY_TTL_SECONDS = 30.0


class QueryUnderstanding:
    def __init__(self, database: Database, *, ttl_seconds: float = VOCABULARY_TTL_SECONDS) -> None:
        self.database = database
        self.ttl_seconds = ttl_seconds
        self._vocabulary = PlaceVocabulary()
        self._labels: dict[str, str] = {}
        self._version: tuple[int, str] | None = None
        self._checked_at = 0.0

    def vocabulary(self) -> PlaceVocabulary:
        now = time.monotonic()
        if now - self._checked_at >= self.ttl_seconds:
            self._checked_at = now
            version = self.database.places_version()
            if version != self._version:
                rows = self.database.place_rows()
                aliases = {row["key"]: set(row["aliases"] or []) for row in rows}
                self._labels = {row["key"]: row["name"] for row in rows}
                self._vocabulary = PlaceVocabulary.build(aliases, self._labels, stopwords=FILLER)
                self._version = version
        return self._vocabulary

    def parse(self, text: str, *, today: date | None = None) -> ParsedQuery:
        return QueryParser(self.vocabulary(), today=today).parse(text)

    def place_names(self, keys: Sequence[str]) -> list[str]:
        return [self._labels.get(key, key) for key in keys]


@dataclass
class MetadataMatch:
    """Photo ids matching the structured constraints, best matches first."""

    photo_ids: list[str]
    direct: int  # how many of them matched the place directly

    def __bool__(self) -> bool:
        return bool(self.photo_ids)


def match_photos(parsed: ParsedQuery, candidates: Sequence[dict[str, Any]]) -> MetadataMatch | None:
    """None when the query has no date/place constraint."""
    if parsed.date is None and not parsed.place_keys:
        return None
    direct: list[dict[str, Any]] = []
    near: list[dict[str, Any]] = []
    for row in candidates:
        taken = row.get("taken_at")
        if parsed.date is not None and not parsed.date.matches(taken, row.get("country_code")):
            continue
        if parsed.place_keys:
            if parsed.place_keys & set(row.get("place_keys") or ()):
                direct.append(row)
            elif parsed.place_keys & set(row.get("nearby_place_keys") or ()):
                near.append(row)
            continue
        direct.append(row)

    def newest_first(rows: list[dict[str, Any]]) -> list[str]:
        ordered = sorted(rows, key=lambda r: r.get("taken_at") or datetime.min, reverse=True)
        return [str(r["id"]) for r in ordered]

    return MetadataMatch(newest_first(direct) + newest_first(near), len(direct))


def scope_label(parsed: ParsedQuery, understanding: QueryUnderstanding | None = None) -> str:
    """Short French description of the constraints: 'à Nankin, en 2023'."""
    parts = []
    places = [chip["text"] for chip in parsed.chips if chip["kind"] == "place"]
    if places:
        parts.append("à " + ", ".join(dict.fromkeys(places)))
    dates = [chip["text"] for chip in parsed.chips if chip["kind"] == "date"]
    if dates:
        parts.append("(" + " ".join(dict.fromkeys(dates)) + ")")
    return " ".join(parts)
