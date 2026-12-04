"""Rules-first query understanding: dates, places and intent, FR + EN.

A query is split into structured constraints (when, where, who) and a
visual residual sent to the embedding channels:

    "photos de Noël 2023 à Lyon avec des sapins"
      -> date: christmas 2023 · place: Lyon · residual: "avec des sapins"

Rules come first because they are exact, instant and auditable: on a
personal-album benchmark a rules parser reached 0.96 exact match against
0.08 for a schema-constrained LLM (photo-search, 2026), and PhotoBench
(KDD 2026) shows embeddings reach ~7 % recall@10 on metadata-only queries
that filters solve. Places are matched only against names that occur in
the user's own library (``PlaceVocabulary``), which keeps false matches
rare: "Paris" is a place only if the library has photos there.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .geo import PlaceVocabulary, fold, normalize_place_name
from .holiday_calendar import ALIASES as HOLIDAY_ALIASES
from .holiday_calendar import holiday_window

MONTHS = {
    "january": 1, "janvier": 1, "jan": 1, "janv": 1,
    "february": 2, "fevrier": 2, "feb": 2, "fev": 2, "fevr": 2,
    "march": 3, "mars": 3, "mar": 3,
    "april": 4, "avril": 4, "apr": 4, "avr": 4,
    "may": 5, "mai": 5,
    "june": 6, "juin": 6, "jun": 6,
    "july": 7, "juillet": 7, "jul": 7, "juil": 7,
    "august": 8, "aout": 8, "aug": 8,
    "september": 9, "septembre": 9, "sep": 9, "sept": 9,
    "october": 10, "octobre": 10, "oct": 10,
    "november": 11, "novembre": 11, "nov": 11,
    "december": 12, "decembre": 12, "dec": 12,
}
# Abbreviations and English words that are also ordinary words only count
# as months next to a day or a year ("Mar 2024", "may 2023").
WEAK_MONTHS = {"jan", "janv", "feb", "fev", "fevr", "mar", "apr", "avr", "jun", "jul", "juil",
               "aug", "sep", "sept", "oct", "nov", "dec", "may", "mars"}
SEASONS = {
    "spring": (3, 4, 5), "printemps": (3, 4, 5),
    "summer": (6, 7, 8), "ete": (6, 7, 8),
    "autumn": (9, 10, 11), "fall": (9, 10, 11), "automne": (9, 10, 11),
    "winter": (12, 1, 2), "hiver": (12, 1, 2),
}
MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))
SEASON_RE = "|".join(sorted(SEASONS, key=len, reverse=True))
YEAR_RE = r"(?:19[7-9]\d|20[0-4]\d)"

FILLER = frozenset(
    ["photo", "photos", "pic", "pics", "picture", "pictures", "image", "images", "shot", "shots", "taken", "prise", "prises", "pris", "from", "in", "at", "on", "of", "during", "the", "a", "an", "my", "mes", "ma", "mon", "de", "du", "des", "d", "en", "au", "aux", "le", "la", "les", "l", "dans", "pendant", "lors", "et", "and", "me", "moi", "myself", "i", "je", "j", "avec", "with", "show", "montre", "montrez", "find", "trouve", "trouver", "all", "toutes", "tous", "tout", "every", "any", "some", "quelques"]
)
# Words that are also place names somewhere ("Bay", "Golden", "Nice") but
# are usually ordinary words in a photo query: read as a place only when
# written with a capital ("photos à Nice", not "nice view").
PLACE_STOPWORDS = FILLER | frozenset(
    ["bay", "park", "lake", "beach", "river", "station", "street", "road", "port", "city", "town", "night", "day", "morning", "evening", "sunset", "view", "home", "house", "hotel", "school", "market", "center", "centre", "golden", "new", "old", "north", "south", "east", "west", "central", "temple", "garden", "mountain", "hill", "island", "bridge", "tower", "square", "plage", "parc", "lac", "riviere", "gare", "rue", "route", "ville", "nuit", "jour", "matin", "soir", "maison", "ecole", "marche", "jardin", "montagne", "colline", "ile", "pont", "tour", "place", "nouveau", "nouvelle", "vieux", "vieille", "nord", "sud", "est", "ouest", "centre", "belle", "beau", "grand", "grande", "petit", "petite", "saint", "sainte", "nice"]
)
EDGE_WORDS = frozenset(
    ["in", "at", "on", "of", "from", "during", "the", "a", "an", "de", "du", "des", "d", "en", "au", "aux", "le", "la", "les", "l", "dans", "pendant", "lors", "et", "and", "avec", "with", "par", "by", "a", "for", "pour"]
)

HOLIDAY_OBJECT_BEFORE = re.compile(
    r"\b(sapin|arbre|marche|decorations?|illuminations?|pull|cadeaux?|carte|village|boules?|"
    r"pere|avant|apres|before|after)\s+(?:de\s+|du\s+|d')?$"
)
HOLIDAY_OBJECT_AFTER = re.compile(
    r"\s+(trees?|decorations?|lights?|markets?|cards?|sweaters?|jumpers?|gifts?|presents?|"
    r"ornaments?|village|wreaths?|cookies?|hats?)\b"
)

INTENT_PATTERNS = (
    ("count", re.compile(r"\b(combien|how many|how often|nombre de|number of)\b")),
    ("first", re.compile(r"\b(premiere fois|first time|for the first|la premiere photo|"
                         r"le premier|earliest|did i first|i first)\b")),
    ("last", re.compile(r"\b(derniere fois|last time|most recent|plus recente?s?|latest|"
                        r"la derniere photo|did i last|i last)\b")),
    ("when", re.compile(r"^(quand|when)\b|\b(a quelle date|what date|which year|what year|"
                        r"en quelle annee|quel jour|quelle annee)\b")),
)


def fold_with_map(text: str) -> tuple[str, list[int]]:
    """Folded text plus, for each folded char, its index in ``text``."""
    out: list[str] = []
    mapping: list[int] = []
    for index, char in enumerate(text):
        for folded in fold(char):
            out.append(folded)
            mapping.append(index)
    return "".join(out), mapping


@dataclass(frozen=True)
class DateFilter:
    ranges: tuple[tuple[date, date], ...] = ()  # [start, end)
    months: frozenset[int] = frozenset()  # any year
    holidays: tuple[str, ...] = ()
    holiday_years: tuple[int, ...] = ()  # empty: every year
    label: str = ""

    def matches(self, day: date | datetime | None, country: str | None = None) -> bool:
        if day is None:
            return False
        if isinstance(day, datetime):
            day = day.date()
        if any(start <= day < end for start, end in self.ranges):
            return True
        if day.month in self.months:
            return True
        for key in self.holidays:
            years = self.holiday_years or (day.year - 1, day.year)
            for year in years:
                window = holiday_window(key, year, country)
                if window and window.start <= day < window.end:
                    return True
        return False

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "ranges": [[start.isoformat(), end.isoformat()] for start, end in self.ranges],
            "months": sorted(self.months),
            "holidays": list(self.holidays),
            "holiday_years": list(self.holiday_years),
        }


@dataclass
class ParsedQuery:
    text: str
    residual: str
    content_tokens: list[str]
    date: DateFilter | None = None
    place_keys: frozenset[str] = frozenset()
    persons: frozenset[str] = frozenset()
    intent: str = "search"
    chips: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_filters(self) -> bool:
        return self.date is not None or bool(self.place_keys) or bool(self.persons)

    @property
    def metadata_only(self) -> bool:
        return self.has_filters and not self.content_tokens

    def as_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "residual": self.residual,
            "intent": self.intent,
            "date": self.date.as_dict() if self.date else None,
            "place_keys": sorted(self.place_keys),
            "persons": sorted(self.persons),
            "metadata_only": self.metadata_only,
            "chips": self.chips,
        }


def _month_range(year: int, month: int) -> tuple[date, date]:
    end = date(year + (month == 12), month % 12 + 1, 1)
    return date(year, month, 1), end


def _season_ranges(year: int, months: Iterable[int]) -> list[tuple[date, date]]:
    return [_month_range(year, month) for month in months]


def _relative(folded: str, today: date) -> list[tuple[re.Match[str], list[tuple[date, date]]]]:
    found: list[tuple[re.Match[str], list[tuple[date, date]]]] = []

    def add(pattern: str, ranges: list[tuple[date, date]]) -> None:
        for match in re.finditer(pattern, folded):
            found.append((match, ranges))

    year = today.year
    add(r"\b(aujourd'?hui|today)\b", [(today, today + timedelta(days=1))])
    add(r"\b(hier|yesterday)\b", [(today - timedelta(days=1), today)])
    monday = today - timedelta(days=today.weekday())
    add(r"\b(cette semaine|this week)\b", [(monday, today + timedelta(days=1))])
    add(r"\b(la semaine derniere|la semaine passee|last week)\b",
        [(monday - timedelta(days=7), monday)])
    first = today.replace(day=1)
    add(r"\b(ce mois[- ]ci|ce mois|this month)\b", [(first, today + timedelta(days=1))])
    previous = (first - timedelta(days=1)).replace(day=1)
    add(r"\b(le mois dernier|le mois passe|last month)\b", [(previous, first)])
    add(r"\b(cette annee|this year)\b", [(date(year, 1, 1), today + timedelta(days=1))])
    add(r"\b(l'?annee derniere|l'?an dernier|l'?annee passee|l'?an passe|last year)\b",
        [(date(year - 1, 1, 1), date(year, 1, 1))])
    for name, months in SEASONS.items():
        # "l'été dernier": the most recent season of that name already over.
        for candidate_year in (year, year - 1, year - 2):
            start = date(candidate_year - (months[0] == 12), months[0], 1)
            end_index = start.year * 12 + start.month - 1 + 3
            end = date(end_index // 12, end_index % 12 + 1, 1)
            if end <= today:
                add(rf"\b(l'?{name} dernier|l'?{name} passe|last {name})\b", [(start, end)])
                break
    relative_patterns = (
        r"\bil y a (\d{1,2}) (jours?|semaines?|mois|ans|annees)\b",
        r"\b(\d{1,2}) (days?|weeks?|months?|years?) ago\b",
    )
    matches = [m for pattern in relative_patterns for m in re.finditer(pattern, folded)]
    for match in matches:
        count, unit = int(match.group(1)), match.group(2)
        if unit.startswith(("jour", "day")):
            center = today - timedelta(days=count)
            found.append((match, [(center - timedelta(days=1), center + timedelta(days=2))]))
        elif unit.startswith(("semaine", "week")):
            center = today - timedelta(weeks=count)
            found.append((match, [(center - timedelta(days=4), center + timedelta(days=4))]))
        elif unit.startswith(("mois", "month")):
            month_index = today.year * 12 + today.month - 1 - count
            found.append((match, [_month_range(month_index // 12, month_index % 12 + 1)]))
        else:
            found.append((match, [(date(year - count, 1, 1), date(year - count + 1, 1, 1))]))
    return found


class QueryParser:
    def __init__(
        self,
        places: PlaceVocabulary | None = None,
        persons: dict[str, set[str]] | None = None,
        *,
        today: date | None = None,
    ) -> None:
        self.places = places or PlaceVocabulary()
        self.persons = {self._norm(name): ids for name, ids in (persons or {}).items()}
        self.today = today or date.today()

    @staticmethod
    def _norm(text: str) -> str:
        return " ".join(re.findall(r"[^\W_]+", fold(text)))

    # ----------------------------------------------------------------- parse

    def parse(self, text: str) -> ParsedQuery:
        folded, mapping = fold_with_map(text)
        taken: list[tuple[int, int]] = []  # removed from the visual residual
        blocked: list[tuple[int, int]] = []  # not parsed further, but kept as text
        chips: list[dict[str, Any]] = []

        def free(start: int, end: int) -> bool:
            return all(end <= s or start >= e for s, e in taken + blocked)

        def take(start: int, end: int, kind: str, value: Any = None) -> None:
            taken.append((start, end))
            o_start = mapping[start] if start < len(mapping) else len(text)
            o_end = mapping[end - 1] + 1 if end - 1 < len(mapping) else len(text)
            chips.append({"kind": kind, "text": text[o_start:o_end], "value": value})

        ranges: list[tuple[date, date]] = []
        labels: list[str] = []
        years: list[int] = []
        months: set[int] = set()
        seasons: set[str] = set()
        holidays: list[str] = []

        # 1. Explicit calendar dates, longest patterns first.
        patterns = [
            (rf"\b({YEAR_RE})-(\d{{1,2}})-(\d{{1,2}})\b", "ymd"),
            (rf"\b({MONTH_RE})\.? (\d{{1,2}})(?:st|nd|rd|th)?,? ({YEAR_RE})\b", "mdy"),
            (rf"\b(?:le )?(\d{{1,2}})(?:er|st|nd|rd|th)?(?: of)? ({MONTH_RE})\.?,? ({YEAR_RE})\b",
             "dmy"),
            (rf"\b({MONTH_RE})\.?,? (?:of |de |d')?({YEAR_RE})\b", "my"),
            (rf"\b(first|1st|premier|premiere|second|2nd|deuxieme|seconde) (?:half|semestre|"
             rf"moitie)(?: of| de| d')? ?({YEAR_RE})\b", "half"),
        ]
        for pattern, kind in patterns:
            for match in re.finditer(pattern, folded):
                if not free(match.start(), match.end()):
                    continue
                try:
                    if kind == "ymd":
                        day = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
                        window = (day, day + timedelta(days=1))
                    elif kind == "mdy":
                        day = date(int(match.group(3)), MONTHS[match.group(1)], int(match.group(2)))
                        window = (day, day + timedelta(days=1))
                    elif kind == "dmy":
                        day = date(int(match.group(3)), MONTHS[match.group(2)], int(match.group(1)))
                        window = (day, day + timedelta(days=1))
                    elif kind == "my":
                        window = _month_range(int(match.group(2)), MONTHS[match.group(1)])
                    else:
                        year = int(match.group(2))
                        first_half = match.group(1) in {"first", "1st", "premier", "premiere"}
                        window = (date(year, 1, 1), date(year, 7, 1)) if first_half else (
                            date(year, 7, 1), date(year + 1, 1, 1))
                except (ValueError, KeyError):
                    continue
                ranges.append(window)
                labels.append(text[mapping[match.start()]: mapping[match.end() - 1] + 1])
                take(match.start(), match.end(), "date")

        # 2. Relative expressions ("l'été dernier", "il y a 2 ans").
        for match, windows in _relative(folded, self.today):
            if free(match.start(), match.end()):
                ranges.extend(windows)
                labels.append(text[mapping[match.start()]: mapping[match.end() - 1] + 1].strip())
                take(match.start(), match.end(), "date")

        # 3. Named days, longest alias first. "Sapin de Noël" or "Christmas
        #    tree" name an object, and "avant Noël" is not the day itself:
        #    those stay in the visual residual.
        for alias in sorted(HOLIDAY_ALIASES, key=len, reverse=True):
            for match in re.finditer(rf"(?<![\w']){re.escape(alias)}(?![\w])", folded):
                if not free(match.start(), match.end()):
                    continue
                before = folded[max(0, match.start() - 24): match.start()]
                after = folded[match.end(): match.end() + 16]
                if HOLIDAY_OBJECT_BEFORE.search(before) or HOLIDAY_OBJECT_AFTER.match(after):
                    blocked.append((match.start(), match.end()))
                    continue
                holidays.append(HOLIDAY_ALIASES[alias])
                labels.append(text[mapping[match.start()]: mapping[match.end() - 1] + 1])
                take(match.start(), match.end(), "date", HOLIDAY_ALIASES[alias])
                end = match.end()
                tail = re.match(r"(?:'s)? ?(festival|day|fete)\b", folded[end:])
                if tail:
                    taken.append((end, end + tail.end()))

        # 4. Places and people present in this library (longest n-gram
        #    first), before bare months so "Chiang Mai" stays a place.
        tokens = list(re.finditer(r"[^\W_]+", folded))
        place_keys: set[str] = set()
        persons: set[str] = set()
        for size in range(5, 0, -1):
            for offset in range(0, len(tokens) - size + 1):
                window = tokens[offset: offset + size]
                start, end = window[0].start(), window[-1].end()
                if not free(start, end):
                    continue
                phrase = " ".join(token.group(0) for token in window)
                if phrase in self.persons:
                    persons.update(self.persons[phrase])
                    take(start, end, "person", phrase)
                    continue
                if all(token.group(0) in FILLER for token in window):
                    continue
                keys = self.places.names.get(normalize_place_name(phrase))
                if not keys:
                    continue
                if size == 1 and phrase in PLACE_STOPWORDS and not text[
                        mapping[start]: mapping[end - 1] + 1][:1].isupper():
                    continue
                if size == 1 and self._inside_proper_name(text, mapping, tokens, offset):
                    continue  # "Xiao Chen", "Lyon Part-Dieu": part of a longer name
                place_keys.update(keys)
                take(start, end, "place", sorted(keys))

        # 5. Standalone years, seasons, months.
        for match in re.finditer(rf"(?<![\w-])({YEAR_RE})(?![\w-])", folded):
            if free(match.start(), match.end()):
                years.append(int(match.group(1)))
                take(match.start(), match.end(), "date")
        for match in re.finditer(rf"\b({SEASON_RE})\b", folded):
            if free(match.start(), match.end()):
                seasons.add(match.group(1))
                take(match.start(), match.end(), "date")
        for match in re.finditer(rf"\b({MONTH_RE})\b", folded):
            word = match.group(1)
            if not free(match.start(), match.end()):
                continue
            original = text[mapping[match.start()]: mapping[match.end() - 1] + 1]
            if word in WEAK_MONTHS and not (word == "may" and original[:1].isupper()) \
                    and word not in {"mars"}:
                continue
            if word == "mars" and not re.search(r"\b(en|de|du|mois de) mars\b", folded):
                continue
            index = next((i for i, t in enumerate(tokens) if t.start() == match.start()), None)
            if original[:1].isupper() and index is not None and \
                    self._inside_proper_name(text, mapping, tokens, index):
                continue  # "Chiang Mai", "Pointe Mai"
            months.add(MONTHS[word])
            take(match.start(), match.end(), "date")

        date_filter = self._combine(ranges, years, months, seasons, holidays, labels)

        intent = "search"
        for name, pattern in INTENT_PATTERNS:
            match = pattern.search(folded)
            if match:
                intent = name
                taken.append((match.start(), match.end()))
                break

        residual, content = self._residual(text, mapping, taken)
        return ParsedQuery(
            text=text,
            residual=residual,
            content_tokens=content,
            date=date_filter,
            place_keys=frozenset(place_keys),
            persons=frozenset(persons),
            intent=intent,
            chips=chips,
        )

    @staticmethod
    def _inside_proper_name(
        text: str, mapping: list[int], tokens: list[re.Match[str]], index: int
    ) -> bool:
        """True when token ``index`` is glued to another capitalised word.

        "Xiao Chen" (a person), "Nanjing Road" (a street), "Chiang Mai" (a
        city, not May): a single word that matches a place or a month but
        is part of a longer proper name is not that place or month.
        """

        def original(token: re.Match[str]) -> str:
            return text[mapping[token.start()]: mapping[token.end() - 1] + 1]

        def glued(left: re.Match[str], right: re.Match[str]) -> bool:
            between = text[mapping[left.end() - 1] + 1: mapping[right.start()]]
            return between.strip() == "" and between != ""

        for neighbor, left_side in ((index - 1, True), (index + 1, False)):
            if not 0 <= neighbor < len(tokens):
                continue
            other = tokens[neighbor]
            word = original(other)
            if not word[:1].isupper() or other.group(0) in FILLER:
                continue
            if left_side and neighbor == 0 and not original(tokens[index])[:1].isupper():
                continue
            pair = (other, tokens[index]) if left_side else (tokens[index], other)
            if glued(*pair):
                return True
        return False

    @staticmethod
    def _combine(
        ranges: list[tuple[date, date]],
        years: list[int],
        months: set[int],
        seasons: set[str],
        holidays: list[str],
        labels: list[str],
    ) -> DateFilter | None:
        label = " ".join(dict.fromkeys(labels))
        season_months = {month for name in seasons for month in SEASONS[name]}
        if holidays:
            return DateFilter(holidays=tuple(dict.fromkeys(holidays)),
                              holiday_years=tuple(sorted(set(years))), label=label)
        if ranges:
            return DateFilter(ranges=tuple(ranges), label=label)
        wanted = months | season_months
        if years and wanted:
            spans = [_month_range(year, month) for year in sorted(set(years))
                     for month in sorted(wanted)]
            return DateFilter(ranges=tuple(spans), label=label)
        if years:
            spans = [(date(year, 1, 1), date(year + 1, 1, 1)) for year in sorted(set(years))]
            return DateFilter(ranges=tuple(spans), label=label)
        if wanted:
            return DateFilter(months=frozenset(wanted), label=label)
        return None

    @staticmethod
    def _residual(text: str, mapping: list[int], taken: list[tuple[int, int]]) -> tuple[str, list[str]]:
        removed = [False] * len(text)
        for start, end in taken:
            if start >= len(mapping):
                continue
            o_start = mapping[start]
            o_end = mapping[min(end, len(mapping)) - 1] + 1
            for index in range(o_start, o_end):
                removed[index] = True
        kept = "".join(" " if removed[i] else char for i, char in enumerate(text))
        words = re.findall(r"[^\s,;:!?.()]+", kept)
        # Drop prepositions left dangling at the edges ("photos taken in").
        while words and fold(words[0]).strip("'") in EDGE_WORDS:
            words.pop(0)
        while words and fold(words[-1]).strip("'") in EDGE_WORDS:
            words.pop()
        residual = " ".join(words)
        content = [
            token for token in re.findall(r"[^\W_]+", fold(residual))
            if token not in FILLER and not token.isdigit()
        ]
        return residual, content


def month_name(month: int) -> str:
    return calendar.month_name[month]
