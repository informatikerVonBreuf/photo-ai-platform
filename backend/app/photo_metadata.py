"""Capture metadata (when, where, which camera) read from EXIF.

Personal photos carry structure that pixels do not: the moment and place
they were taken. Retrieval benchmarks built on real albums (PhotoBench,
KDD 2026) show image/text embeddings reach only ~7 % recall@10 on
"photos from Nanjing" or "April 2025" queries, while metadata filters solve
them. This module extracts that structure once, at ingest, from the
original bytes. It never modifies the stored file.
"""

from __future__ import annotations

import io
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from PIL import Image

EXIF_IFD = 0x8769
GPS_IFD = 0x8825
TAG_MAKE = 271
TAG_MODEL = 272
TAG_DATETIME = 306
TAG_DATETIME_ORIGINAL = 36867
TAG_DATETIME_DIGITIZED = 36868
TAG_OFFSET_TIME_ORIGINAL = 36881
TAG_OFFSET_TIME = 36880
EXIF_DATE_FORMAT = "%Y:%m:%d %H:%M:%S"


@dataclass(frozen=True)
class CaptureMetadata:
    """``taken_at`` is the local wall-clock time shown on the camera.

    ``utc_offset_minutes`` is set when the camera recorded it (recent
    phones do); queries such as "le 14 juillet" or "le soir" are about
    local time, so filters use the local value.
    """

    taken_at: datetime | None = None
    utc_offset_minutes: int | None = None
    latitude: float | None = None
    longitude: float | None = None
    altitude: float | None = None
    camera_make: str | None = None
    camera_model: str | None = None

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["taken_at"] = self.taken_at.isoformat() if self.taken_at else None
        return {key: value for key, value in data.items() if value is not None}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> CaptureMetadata:
        if not data:
            return cls()
        taken_at = data.get("taken_at")
        return cls(
            taken_at=datetime.fromisoformat(taken_at) if taken_at else None,
            utc_offset_minutes=data.get("utc_offset_minutes"),
            latitude=data.get("latitude"),
            longitude=data.get("longitude"),
            altitude=data.get("altitude"),
            camera_make=data.get("camera_make"),
            camera_model=data.get("camera_model"),
        )


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore")
    text = str(value).replace("\x00", "").strip()
    return text or None


def parse_exif_datetime(value: Any) -> datetime | None:
    text = _text(value)
    if not text or text.startswith("0000"):
        return None
    try:
        return datetime.strptime(text[:19], EXIF_DATE_FORMAT)
    except ValueError:
        return None


def parse_offset(value: Any) -> int | None:
    """'+08:00' -> 480 minutes."""
    text = _text(value)
    if not text or len(text) < 6 or text[0] not in "+-":
        return None
    try:
        hours, minutes = int(text[1:3]), int(text[4:6])
    except ValueError:
        return None
    sign = 1 if text[0] == "+" else -1
    total = sign * (hours * 60 + minutes)
    return total if abs(total) <= 14 * 60 else None


def _rational(value: Any) -> float:
    if isinstance(value, tuple) and len(value) == 2:
        numerator, denominator = value
        return float(numerator) / float(denominator) if denominator else 0.0
    return float(value)


def dms_to_degrees(dms: Any, ref: Any) -> float | None:
    try:
        degrees, minutes, seconds = (_rational(part) for part in dms)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    value = degrees + minutes / 60.0 + seconds / 3600.0
    reference = (_text(ref) or "").upper()
    if reference in {"S", "W"}:
        value = -value
    return value


def parse_gps(gps: dict[int, Any]) -> tuple[float | None, float | None, float | None]:
    if not gps or 2 not in gps or 4 not in gps:
        return None, None, None
    latitude = dms_to_degrees(gps[2], gps.get(1))
    longitude = dms_to_degrees(gps[4], gps.get(3))
    if latitude is None or longitude is None:
        return None, None, None
    # (0, 0) is what many apps write when the fix is missing.
    if abs(latitude) > 90 or abs(longitude) > 180 or (latitude == 0 and longitude == 0):
        return None, None, None
    altitude = None
    if 6 in gps:
        try:
            altitude = _rational(gps[6])
            if gps.get(5) in (1, b"\x01"):
                altitude = -altitude
        except (TypeError, ValueError, ZeroDivisionError):
            altitude = None
    return round(latitude, 6), round(longitude, 6), altitude


def extract_capture_metadata(data: bytes) -> CaptureMetadata:
    """Read EXIF from image bytes; returns an empty result when absent."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            exif = image.getexif()
    except Exception:  # unreadable or non-image bytes: metadata is optional
        return CaptureMetadata()
    if not exif:
        return CaptureMetadata()
    sub = exif.get_ifd(EXIF_IFD)
    taken_at = (
        parse_exif_datetime(sub.get(TAG_DATETIME_ORIGINAL))
        or parse_exif_datetime(sub.get(TAG_DATETIME_DIGITIZED))
        or parse_exif_datetime(exif.get(TAG_DATETIME))
    )
    offset = parse_offset(sub.get(TAG_OFFSET_TIME_ORIGINAL)) or parse_offset(
        sub.get(TAG_OFFSET_TIME)
    )
    latitude, longitude, altitude = parse_gps(exif.get_ifd(GPS_IFD))
    return CaptureMetadata(
        taken_at=taken_at,
        utc_offset_minutes=offset,
        latitude=latitude,
        longitude=longitude,
        altitude=altitude,
        camera_make=_text(exif.get(TAG_MAKE)),
        camera_model=_text(exif.get(TAG_MODEL)),
    )


def taken_at_utc(metadata: CaptureMetadata) -> datetime | None:
    if metadata.taken_at is None:
        return None
    if metadata.utc_offset_minutes is None:
        return None
    return (metadata.taken_at - timedelta(minutes=metadata.utc_offset_minutes)).replace(
        tzinfo=UTC
    )
