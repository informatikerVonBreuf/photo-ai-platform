"""Offline reverse geocoding from GeoNames dumps (CC BY 4.0, geonames.org).

A photo's GPS fix becomes a place hierarchy, most specific first:

    locality -> subdistrict (ADM4) -> district (ADM3) -> admin2 -> admin1 -> country

so that "photos à Keqiao", "à Shaoxing" and "en Chine" all match the same
photo. Nothing leaves the machine: no geocoding API is called.

Files (``scripts/download_geonames.py``): ``cities500.txt`` (worldwide
populated places), ``admin1CodesASCII.txt``, ``admin2Codes.txt``,
``countryInfo.txt`` and optional per-country detail packs (``FR.txt``,
``CN.txt``) that add districts and sub-districts. GeoNames gives points,
not boundaries, so a district is the nearest district centre inside the
photo's admin2 area: exact for compact urban districts, approximate for
very large rural ones.

Pure Python (no numpy) so it can run in the API and worker images.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LEVELS = ("locality", "subdistrict", "district", "admin2", "admin1", "country")
CELL_DEGREES = 0.25
EARTH_KM = 6371.0
LOCALITY_RADIUS_KM = 30.0
DISTRICT_RADIUS_KM = 40.0
SUBDISTRICT_RADIUS_KM = 12.0
NEARBY_RATIO = 1.7

# Administrative words that name the *kind* of place, not the place:
# "Nanjing Shi" and "Nanjing" are the same name; "Xihu District" is "Xihu".
SUFFIX_WORDS = frozenset(
    ["shi", "qu", "xian", "zhen", "xiang", "jiedao", "shiqu", "zizhiqu", "zizhizhou", "zizhixian", "sheng", "diqu", "district", "county", "city", "province", "town", "township", "prefecture", "municipality", "region", "subdistrict", "village", "area", "ward", "borough"]
)
PREFIX_WORDS = frozenset(
    ["arrondissement", "departement", "region", "commune", "canton", "province", "district", "ville", "agglomeration", "communaute", "metropole"]
)
LINK_WORDS = frozenset({"de", "du", "des", "d", "la", "le", "l", "of", "the"})
# Everyday short forms that official names (CLDR, GeoNames) do not carry.
COUNTRY_SHORT_NAMES = {
    "KR": {"Corée", "Korea"},
    "US": {"USA", "Amérique", "America"},
    "GB": {"Angleterre", "England", "UK"},
    "NL": {"Hollande", "Holland"},
    "VN": {"Vietnam", "Viêt Nam"},
    "CZ": {"Tchéquie", "Czechia"},
    "AE": {"Émirats", "Dubaï"},
}


def fold(text: str) -> str:
    """Case- and accent-insensitive form used for every comparison."""
    text = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in text if not unicodedata.combining(char))


def place_tokens(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", fold(text))


def normalize_place_name(name: str) -> str:
    """'Nanjing Shi' -> 'nanjing'; 'Arrondissement de Lyon' -> 'lyon'."""
    tokens = place_tokens(name)
    while len(tokens) > 1 and tokens[0] in PREFIX_WORDS:
        tokens = tokens[1:]
        while len(tokens) > 1 and tokens[0] in LINK_WORDS:
            tokens = tokens[1:]
    while len(tokens) > 1 and tokens[-1] in SUFFIX_WORDS:
        tokens = tokens[:-1]
    return " ".join(tokens)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(a)))


@dataclass(frozen=True)
class Place:
    key: str  # "gn:<geonameid>" or "cc:<ISO>"
    level: str
    name: str


@dataclass(frozen=True)
class Location:
    """``places`` is the best guess; ``nearby`` holds the other districts
    whose centre is almost as close. GeoNames has no boundaries, so a photo
    near a border plausibly belongs to either: filters accept both but rank
    ``places`` matches first."""

    places: tuple[Place, ...]
    country_code: str | None
    distance_km: float | None = None
    nearby: tuple[Place, ...] = ()

    @property
    def keys(self) -> list[str]:
        return [place.key for place in self.places]

    @property
    def all_keys(self) -> list[str]:
        return [place.key for place in self.places + self.nearby]

    def label(self) -> str:
        """Human label without repeated names: 'Keqiao, Shaoxing, Zhejiang, China'."""
        seen: set[str] = set()
        parts = []
        for place in self.places:
            norm = normalize_place_name(place.name)
            if norm and norm not in seen:
                seen.add(norm)
                parts.append(place.name)
        return ", ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "country_code": self.country_code,
            "distance_km": self.distance_km,
            "places": [[p.key, p.level, p.name] for p in self.places],
            "nearby": [[p.key, p.level, p.name] for p in self.nearby],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Location | None:
        if not data:
            return None
        return cls(
            places=tuple(Place(*item) for item in data.get("places", [])),
            country_code=data.get("country_code"),
            distance_km=data.get("distance_km"),
            nearby=tuple(Place(*item) for item in data.get("nearby", [])),
        )


@dataclass
class _Points:
    """Points bucketed in a lat/lon grid for radius queries."""

    lat: list[float] = field(default_factory=list)
    lon: list[float] = field(default_factory=list)
    rows: list[tuple[int, str, str, str, str]] = field(default_factory=list)
    grid: dict[tuple[int, int], list[int]] = field(default_factory=dict)

    def add(self, lat: float, lon: float, row: tuple[int, str, str, str, str]) -> None:
        index = len(self.rows)
        self.lat.append(lat)
        self.lon.append(lon)
        self.rows.append(row)
        cell = (math.floor(lat / CELL_DEGREES), math.floor(lon / CELL_DEGREES))
        self.grid.setdefault(cell, []).append(index)

    def within(
        self, lat: float, lon: float, radius_km: float, accept: Any = None
    ) -> list[tuple[int, float]]:
        """Points within ``radius_km``, nearest first."""
        lat_cells = math.ceil(radius_km / 111.0 / CELL_DEGREES)
        cos_lat = max(0.05, math.cos(math.radians(lat)))
        lon_cells = math.ceil(radius_km / (111.0 * cos_lat) / CELL_DEGREES)
        base_lat = math.floor(lat / CELL_DEGREES)
        base_lon = math.floor(lon / CELL_DEGREES)
        found: list[tuple[int, float]] = []
        for dlat in range(-lat_cells, lat_cells + 1):
            for dlon in range(-lon_cells, lon_cells + 1):
                for index in self.grid.get((base_lat + dlat, base_lon + dlon), ()):
                    if accept is not None and not accept(self.rows[index]):
                        continue
                    distance = haversine_km(lat, lon, self.lat[index], self.lon[index])
                    if distance <= radius_km:
                        found.append((index, distance))
        return sorted(found, key=lambda item: item[1])

    def nearest(
        self, lat: float, lon: float, radius_km: float, accept: Any = None
    ) -> tuple[int, float] | None:
        found = self.within(lat, lon, radius_km, accept)
        return found[0] if found else None


class Gazetteer:
    def __init__(self) -> None:
        self.localities = _Points()  # row: (gid, name, cc, admin1, admin2)
        self.districts = _Points()
        self.subdistricts = _Points()
        self.admin1: dict[str, tuple[int, str]] = {}
        self.admin2: dict[str, tuple[int, str]] = {}
        self.countries: dict[str, tuple[int, str]] = {}
        self.country_aliases: dict[str, set[str]] = {}
        self.sources: list[Path] = []

    # ------------------------------------------------------------------ load

    @classmethod
    def load(cls, directory: Path) -> Gazetteer:
        directory = Path(directory)
        gazetteer = cls()
        gazetteer._load_codes(directory)
        seen: set[int] = set()
        base = directory / "cities500.txt"
        if not base.is_file():
            raise FileNotFoundError(f"{base} missing: run scripts/download_geonames.py")
        gazetteer._load_places(base, seen, detail=False)
        for pack in sorted(directory.glob("[A-Z][A-Z].txt")):
            gazetteer._load_places(pack, seen, detail=True)
        names_fr = directory / "country_names_fr.json"
        if names_fr.is_file():
            for code, name in json.loads(names_fr.read_text(encoding="utf-8")).items():
                gazetteer.country_aliases.setdefault(code, set()).add(name)
        for code, names in COUNTRY_SHORT_NAMES.items():
            gazetteer.country_aliases.setdefault(code, set()).update(names)
        return gazetteer

    def _load_codes(self, directory: Path) -> None:
        for filename, target in (
            ("admin1CodesASCII.txt", self.admin1),
            ("admin2Codes.txt", self.admin2),
        ):
            path = directory / filename
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                parts = line.split("\t")
                if len(parts) >= 4 and parts[3].isdigit():
                    target[parts[0]] = (int(parts[3]), parts[1])
        info = directory / "countryInfo.txt"
        if info.is_file():
            for line in info.read_text(encoding="utf-8").splitlines():
                if line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) > 16 and parts[16].isdigit():
                    self.countries[parts[0]] = (int(parts[16]), parts[4])
                    self.country_aliases.setdefault(parts[0], set()).add(parts[4])

    def _load_places(self, path: Path, seen: set[int], *, detail: bool) -> None:
        self.sources.append(path)
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                c = line.rstrip("\n").split("\t")
                if len(c) < 15 or not c[0].isdigit():
                    continue
                feature_class, code = c[6], c[7]
                gid = int(c[0])
                try:
                    lat, lon = float(c[4]), float(c[5])
                except ValueError:
                    continue
                row = (gid, c[1], c[8], c[10], c[11])
                if feature_class == "P":
                    population = int(float(c[14] or 0))
                    # Detail packs list every hamlet; keep named seats and
                    # populated places so memory stays bounded.
                    if detail and code == "PPL" and population == 0:
                        continue
                    if gid in seen:
                        continue
                    seen.add(gid)
                    self.localities.add(lat, lon, row)
                elif feature_class == "A" and code == "ADM3":
                    self.districts.add(lat, lon, row)
                elif feature_class == "A" and code == "ADM4":
                    self.subdistricts.add(lat, lon, row)
                elif feature_class == "A" and code in ("PCLI", "PCLD", "PCLS", "PCLF"):
                    names = {c[1], c[2], *c[3].split(",")}
                    self.country_aliases.setdefault(c[8], set()).update(
                        name for name in names if usable_alias(name)
                    )

    # --------------------------------------------------------------- reverse

    def reverse(self, latitude: float, longitude: float) -> Location | None:
        hit = self.localities.nearest(latitude, longitude, LOCALITY_RADIUS_KM)
        if hit is None:
            return None
        index, distance = hit
        gid, name, cc, admin1, admin2 = self.localities.rows[index]
        places: list[Place] = [Place(f"gn:{gid}", "locality", name)]
        if not admin1 or admin1 == "00":
            # Some places carry no admin codes: borrow them from the nearest
            # place that has them, so the hierarchy is not lost.
            coded = self.localities.nearest(
                latitude, longitude, LOCALITY_RADIUS_KM, lambda r: r[3] not in ("", "00")
            )
            if coded is not None:
                _, _, cc, admin1, admin2 = self.localities.rows[coded[0]]

        def same_area(row: tuple[int, str, str, str, str]) -> bool:
            if row[2] != cc or row[3] != admin1:
                return False
            return not (admin2 and row[4] and row[4] != admin2)

        nearby: list[Place] = []
        for points, level, radius, slack in (
            (self.subdistricts, "subdistrict", SUBDISTRICT_RADIUS_KM, 1.0),
            (self.districts, "district", DISTRICT_RADIUS_KM, 2.0),
        ):
            found = points.within(latitude, longitude, radius, same_area)
            if not found:
                continue
            best = found[0][1]
            row = points.rows[found[0][0]]
            places.append(Place(f"gn:{row[0]}", level, row[1]))
            # Centres almost as close as the nearest one: the photo may lie
            # in that unit (no boundaries in GeoNames).
            for index, distance in found[1:]:
                if distance > NEARBY_RATIO * best + slack:
                    break
                row = points.rows[index]
                nearby.append(Place(f"gn:{row[0]}", level, row[1]))
        if admin2 and f"{cc}.{admin1}.{admin2}" in self.admin2:
            code_gid, code_name = self.admin2[f"{cc}.{admin1}.{admin2}"]
            places.append(Place(f"gn:{code_gid}", "admin2", code_name))
        if f"{cc}.{admin1}" in self.admin1:
            code_gid, code_name = self.admin1[f"{cc}.{admin1}"]
            places.append(Place(f"gn:{code_gid}", "admin1", code_name))
        if cc:
            places.append(Place(f"cc:{cc}", "country", self.countries.get(cc, (0, cc))[1]))
        unique = tuple(dict.fromkeys(places))
        others = tuple(p for p in dict.fromkeys(nearby) if p not in unique)
        return Location(places=unique, country_code=cc or None,
                        distance_km=round(distance, 2), nearby=others)

    # --------------------------------------------------------------- aliases

    def aliases(self, keys: Iterable[str]) -> dict[str, set[str]]:
        """All names of the given places (second pass over the dumps).

        Called once per library refresh with the keys present in it, so the
        alternate names of the ~10^6 gazetteer entries are never held in
        memory at the same time.
        """
        wanted = {int(key[3:]): key for key in keys if key.startswith("gn:")}
        out: dict[str, set[str]] = {key: set() for key in keys}
        for key in keys:
            if key.startswith("cc:"):
                code = key[3:]
                out[key].update(self.country_aliases.get(code, set()))
                out[key].add(code)  # ISO code itself is filtered later
        for code_map in (self.admin1, self.admin2):
            for gid, name in code_map.values():
                if gid in wanted:
                    out[wanted[gid]].add(name)
        for path in self.sources:
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    gid_text = line.partition("\t")[0]
                    if not gid_text.isdigit() or int(gid_text) not in wanted:
                        continue
                    c = line.rstrip("\n").split("\t")
                    out[wanted[int(gid_text)]].update({c[1], c[2], *c[3].split(",")})
        return {key: {name for name in names if usable_alias(name)} for key, names in out.items()}


def usable_alias(name: str) -> bool:
    """Drop codes (IATA 'NKG', ISO 'CN'), URLs and one-letter noise."""
    name = name.strip()
    if len(name) < 2 or "http" in name or "/" in name:
        return False
    if name.isascii() and name.isupper() and len(name) <= 4:
        return False
    return not name.isdigit()


@dataclass
class PlaceVocabulary:
    """Normalised place names present in one library -> place keys."""

    names: dict[str, set[str]] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)

    @classmethod
    def build(
        cls, aliases: dict[str, set[str]], labels: dict[str, str], stopwords: Iterable[str] = ()
    ) -> PlaceVocabulary:
        blocked = {fold(word) for word in stopwords}
        vocabulary = cls(labels=dict(labels))
        for key, names in aliases.items():
            for name in names | {labels.get(key, "")}:
                norm = normalize_place_name(name)
                if len(norm) < 3 or norm in blocked:
                    continue
                vocabulary.names.setdefault(norm, set()).add(key)
        return vocabulary
