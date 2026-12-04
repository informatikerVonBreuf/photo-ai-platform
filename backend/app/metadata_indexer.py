"""Worker side: EXIF capture metadata + offline place hierarchy per photo."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from .database import Database
from .geo import Gazetteer, Location
from .photo_metadata import CaptureMetadata, extract_capture_metadata

LOGGER = logging.getLogger(__name__)
METADATA_JOB_TYPE = "PHOTO_METADATA"


class MetadataIndexer:
    """Loads the gazetteer lazily: ~8 s once per worker, then ~1 ms a photo.

    Without GeoNames files the capture date is still indexed; place
    filters simply never match (the search stays correct, only less rich).
    """

    def __init__(self, geonames_dir: Path | None) -> None:
        self.geonames_dir = geonames_dir
        self._gazetteer: Gazetteer | None = None
        self._unavailable = geonames_dir is None

    def gazetteer(self) -> Gazetteer | None:
        if self._gazetteer is None and not self._unavailable:
            try:
                self._gazetteer = Gazetteer.load(self.geonames_dir)  # type: ignore[arg-type]
                LOGGER.info("Gazetteer loaded from %s", self.geonames_dir)
            except FileNotFoundError as exc:
                self._unavailable = True
                LOGGER.warning("Reverse geocoding disabled: %s", exc)
        return self._gazetteer

    def describe(self, content: bytes) -> tuple[CaptureMetadata, Location | None]:
        capture = extract_capture_metadata(content)
        location = None
        if capture.has_location:
            gazetteer = self.gazetteer()
            if gazetteer is not None:
                location = gazetteer.reverse(capture.latitude, capture.longitude)  # type: ignore[arg-type]
        return capture, location

    def place_rows(self, location: Location, keys: list[str]) -> list[dict[str, Any]]:
        gazetteer = self.gazetteer()
        aliases = gazetteer.aliases(keys) if gazetteer is not None else {}
        by_key = {place.key: place for place in location.places + location.nearby}
        return [
            {
                "key": key,
                "level": by_key[key].level,
                "name": by_key[key].name,
                "aliases": sorted(aliases.get(key, set()) | {by_key[key].name}),
            }
            for key in keys
            if key in by_key
        ]

    async def index_photo(self, database: Database, photo_id: str, content: bytes) -> str:
        capture, location = await asyncio.to_thread(self.describe, content)
        place_keys = location.keys if location else []
        nearby = [place.key for place in location.nearby] if location else []
        if location is not None:
            missing = await asyncio.to_thread(database.missing_place_keys, place_keys + nearby)
            if missing:
                rows = await asyncio.to_thread(self.place_rows, location, missing)
                await asyncio.to_thread(database.upsert_places, rows)
        await asyncio.to_thread(
            database.update_photo_capture,
            photo_id,
            capture=capture.as_dict(),
            location=location.as_dict() if location else None,
            place_keys=place_keys,
            nearby_place_keys=nearby,
            place_label=location.label() if location else "",
        )
        parts = []
        if capture.taken_at:
            parts.append(capture.taken_at.date().isoformat())
        if location:
            parts.append(location.label())
        return "Métadonnées : " + (", ".join(parts) or "aucune (pas d'EXIF)")
