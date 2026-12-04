from __future__ import annotations

import io
from datetime import date, datetime
from pathlib import Path

import pytest
from PIL import Image

from backend.app.aggregation import PhotoFact, answer_aggregate
from backend.app.geo import Gazetteer, PlaceVocabulary, normalize_place_name
from backend.app.holiday_calendar import easter, holiday_window
from backend.app.photo_metadata import extract_capture_metadata, taken_at_utc
from backend.app.query_parser import QueryParser

# ------------------------------------------------------------------ EXIF


def jpeg_with_exif(*, when: str | None, gps: tuple | None, offset: str | None = None) -> bytes:
    image = Image.new("RGB", (8, 8), "white")
    exif = Image.Exif()
    exif[271] = "Apple"
    exif[272] = "iPhone 16 Pro Max"
    sub = exif.get_ifd(0x8769)
    if when:
        sub[36867] = when
    if offset:
        sub[36881] = offset
    if gps:
        lat, lat_ref, lon, lon_ref = gps
        exif.get_ifd(0x8825).update({1: lat_ref, 2: lat, 3: lon_ref, 4: lon})
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif.tobytes())
    return buffer.getvalue()


def test_exif_date_offset_and_gps() -> None:
    data = jpeg_with_exif(
        when="2025:11:06 18:16:33",
        offset="+08:00",
        gps=((30.0, 14.0, 44.7), "N", (120.0, 17.0, 56.17), "E"),
    )
    meta = extract_capture_metadata(data)
    assert meta.taken_at == datetime(2025, 11, 6, 18, 16, 33)
    assert meta.utc_offset_minutes == 480
    assert meta.latitude == pytest.approx(30.24575, abs=1e-4)
    assert meta.longitude == pytest.approx(120.29894, abs=1e-4)
    assert meta.camera_model == "iPhone 16 Pro Max"
    assert taken_at_utc(meta).hour == 10


def test_exif_southern_western_and_missing() -> None:
    meta = extract_capture_metadata(
        jpeg_with_exif(when=None, gps=((33.0, 51.0, 0.0), "S", (151.0, 12.0, 0.0), "W"))
    )
    assert meta.taken_at is None
    assert meta.latitude < 0 and meta.longitude < 0
    assert extract_capture_metadata(b"not an image").taken_at is None


def test_exif_zero_gps_is_ignored() -> None:
    meta = extract_capture_metadata(
        jpeg_with_exif(when="2024:01:01 00:00:00", gps=((0.0, 0.0, 0.0), "N", (0.0, 0.0, 0.0), "E"))
    )
    assert not meta.has_location


# ------------------------------------------------------------- geocoding


def write_gazetteer(root: Path) -> Path:
    def row(gid, name, alt, lat, lon, cls, code, cc, a1, a2, pop=0):
        cols = [str(gid), name, name, alt, str(lat), str(lon), cls, code, cc, "", a1, a2, "", "",
                str(pop), "", "", "", ""]
        return "\t".join(cols)

    (root / "cities500.txt").write_text("\n".join([
        row(1, "Lyon", "Lyons,Lione", 45.75, 4.85, "P", "PPLA", "FR", "84", "69", 500000),
        row(2, "Villeurbanne", "", 45.77, 4.88, "P", "PPL", "FR", "84", "69", 150000),
        row(3, "Nanjing", "Nankin,Nanking,NKG", 32.06, 118.78, "P", "PPLA", "CN", "04", "3201", 9000000),
    ]) + "\n", encoding="utf-8")
    (root / "admin1CodesASCII.txt").write_text(
        "FR.84\tAuvergne-Rhône-Alpes\tAuvergne-Rhone-Alpes\t11071625\n"
        "CN.04\tJiangsu\tJiangsu\t1806260\n", encoding="utf-8")
    (root / "admin2Codes.txt").write_text(
        "FR.84.69\tRhône\tRhone\t2987410\nCN.04.3201\tNanjing Shi\tNanjing Shi\t1799960\n",
        encoding="utf-8")
    (root / "countryInfo.txt").write_text(
        "#ISO\n" + "\t".join(["FR", "FRA", "250", "FR", "France"] + [""] * 11 + ["3017382"]) + "\n"
        + "\t".join(["CN", "CHN", "156", "CH", "China"] + [""] * 11 + ["1814991"]) + "\n",
        encoding="utf-8")
    (root / "CN.txt").write_text("\n".join([
        row(10, "Xuanwu Qu", "Xuanwu District", 32.05, 118.80, "A", "ADM3", "CN", "04", "3201"),
        row(11, "Gulou Qu", "", 32.07, 118.76, "A", "ADM3", "CN", "04", "3201"),
        row(1814991, "China", "Chine,Chinese,中国", 35.0, 105.0, "A", "PCLI", "CN", "00", ""),
    ]) + "\n", encoding="utf-8")
    return root


def test_reverse_geocoding_hierarchy_and_aliases(tmp_path: Path) -> None:
    gazetteer = Gazetteer.load(write_gazetteer(tmp_path))
    location = gazetteer.reverse(32.051, 118.801)
    levels = [p.level for p in location.places]
    assert levels == ["locality", "district", "admin2", "admin1", "country"]
    assert location.label() == "Nanjing, Xuanwu Qu, Jiangsu, China"
    aliases = gazetteer.aliases(location.keys)
    assert "Nankin" in aliases["gn:3"]
    assert "NKG" not in aliases["gn:3"]  # airport code filtered
    assert "Chine" in aliases["cc:CN"]
    assert gazetteer.reverse(0.0, -30.0) is None  # middle of the ocean


def test_normalize_place_names() -> None:
    assert normalize_place_name("Nanjing Shi") == "nanjing"
    assert normalize_place_name("Xihu District") == "xihu"
    assert normalize_place_name("Arrondissement de Lyon") == "lyon"
    assert normalize_place_name("Île-de-France") == "ile de france"


# ---------------------------------------------------------------- parser


@pytest.fixture
def parser() -> QueryParser:
    vocabulary = PlaceVocabulary(names={"nanjing": {"gn:3"}, "nankin": {"gn:3"},
                                        "lyon": {"gn:1"}, "chine": {"cc:CN"}})
    return QueryParser(vocabulary, today=date(2025, 12, 31))


@pytest.mark.parametrize(
    ("text", "start", "end"),
    [
        ("photos du 6 octobre 2025", date(2025, 10, 6), date(2025, 10, 7)),
        ("photos taken on October 6, 2025", date(2025, 10, 6), date(2025, 10, 7)),
        ("novembre 2022", date(2022, 11, 1), date(2022, 12, 1)),
        ("first half of 2024 photos", date(2024, 1, 1), date(2024, 7, 1)),
        ("photos du premier semestre 2024", date(2024, 1, 1), date(2024, 7, 1)),
        ("photos de l'été dernier", date(2025, 6, 1), date(2025, 9, 1)),
        ("photos de l'an dernier", date(2024, 1, 1), date(2025, 1, 1)),
    ],
)
def test_dates(parser: QueryParser, text: str, start: date, end: date) -> None:
    parsed = parser.parse(text)
    assert parsed.date is not None
    assert (start, end) in parsed.date.ranges
    assert parsed.metadata_only


def test_season_with_year_and_month_alone(parser: QueryParser) -> None:
    summer = parser.parse("Summer 2025 trip").date
    assert summer.matches(date(2025, 7, 14)) and not summer.matches(date(2025, 9, 2))
    may = parser.parse("prepping ingredients in the kitchen, May").date
    assert may.matches(date(2021, 5, 3)) and not may.matches(date(2021, 6, 3))
    # "may" as a verb is not a month
    assert parser.parse("what may be a cat").date is None


def test_holidays_are_country_aware(parser: QueryParser) -> None:
    cny = parser.parse("photos du nouvel an chinois 2025").date
    assert cny.matches(date(2025, 1, 30), "CN")
    assert not cny.matches(date(2025, 3, 1), "CN")
    national = parser.parse("fête nationale").date
    assert national.matches(date(2023, 7, 14), "FR")
    assert national.matches(date(2023, 10, 3), "CN")
    assert not national.matches(date(2023, 10, 3), "FR")
    assert holiday_window("easter", 2024, "FR").start == date(2024, 3, 31)
    assert easter(2025) == date(2025, 4, 20)


def test_places_only_from_the_library(parser: QueryParser) -> None:
    parsed = parser.parse("photos prises à Nankin")
    assert parsed.place_keys == {"gn:3"}
    assert parsed.metadata_only
    visual = parser.parse("forêt en Chine")
    assert visual.place_keys == {"cc:CN"}
    assert visual.residual == "forêt"
    assert not visual.metadata_only
    assert parser.parse("photos à Paris").place_keys == frozenset()


def test_intents(parser: QueryParser) -> None:
    assert parser.parse("Combien de photos à Lyon ?").intent == "count"
    assert parser.parse("Quand suis-je allé à Lyon pour la première fois ?").intent == "first"
    assert parser.parse("When did I last go to Lyon?").intent == "last"
    assert parser.parse("chat sous la voiture").intent == "search"


# ----------------------------------------------------------- aggregation


def test_aggregate_count_first_last() -> None:
    facts = [
        PhotoFact("a", datetime(2023, 3, 12, 10)),
        PhotoFact("b", datetime(2023, 3, 12, 11)),
        PhotoFact("c", datetime(2024, 5, 1, 9), "Lyon"),
    ]
    count = answer_aggregate("count", facts, scope="à Lyon")
    assert count.value == 3 and "3 photos à Lyon" in count.answer and "2 jours" in count.answer
    first = answer_aggregate("first", facts)
    assert first.value == "2023-03-12" and first.photo_ids == ["a", "b"]
    last = answer_aggregate("last", facts)
    assert last.value == "2024-05-01" and "1er mai 2024" in last.answer
    empty = answer_aggregate("count", [], scope="à Nankin")
    assert not empty.found and empty.value == 0
