"""Deterministic answers to "how many / when / first / last" questions.

Top-k retrieval + an LLM cannot count: with 8 evidence cards the model
never sees the 37 photos of a trip, and dates are not in the cards. These
questions are aggregations over the photos that match the structured
filters (and, when the question also names something visual, over the
retrieved set). They are answered by code, exactly, in milliseconds, and
cite the photos that support the answer.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

FR_MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
             "septembre", "octobre", "novembre", "décembre"]
EN_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
             "September", "October", "November", "December"]
AGGREGATE_INTENTS = frozenset({"count", "first", "last", "when"})
# Words that make up the question itself, not what is searched for.
QUESTION_WORDS = frozenset(
    ["combien", "quand", "ou", "suis", "je", "j", "ai", "alle", "allee", "alles", "allees", "etais", "etait", "fois", "premiere", "premier", "derniere", "dernier", "pris", "prise", "prises", "photographie", "photographies", "vu", "visite", "visites", "how", "many", "when", "did", "do", "i", "go", "went", "visit", "visited", "have", "has", "take", "took", "taken", "times", "time", "first", "last", "was", "were", "been", "most", "recent", "latest", "earliest", "often", "number", "nombre", "total", "il", "y", "a", "t", "est", "ce", "que", "qu", "quel", "quelle", "quels", "quelles", "date", "annee", "jour", "mois", "year", "day", "month"]
)


@dataclass(frozen=True)
class PhotoFact:
    photo_id: str
    taken_at: datetime | None
    place: str | None = None


@dataclass
class AggregateAnswer:
    found: bool
    answer: str
    intent: str
    value: Any = None
    photo_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "answer": self.answer,
            "intent": self.intent,
            "value": self.value,
            "photo_ids": self.photo_ids,
        }


def format_day(moment: datetime, lang: str = "fr") -> str:
    if lang == "fr":
        day = "1er" if moment.day == 1 else str(moment.day)
        return f"{day} {FR_MONTHS[moment.month - 1]} {moment.year}"
    return f"{EN_MONTHS[moment.month - 1]} {moment.day}, {moment.year}"


def is_aggregate(intent: str, content_tokens: Sequence[str]) -> bool:
    return intent in AGGREGATE_INTENTS


def visual_terms(content_tokens: Sequence[str]) -> list[str]:
    return [token for token in content_tokens if token not in QUESTION_WORDS]


def answer_aggregate(
    intent: str,
    facts: Sequence[PhotoFact],
    *,
    scope: str = "",
    lang: str = "fr",
    max_cited: int = 6,
) -> AggregateAnswer:
    """Answer from the exact set of matching photos.

    ``scope`` is a short human description of the filters ("à Nankin en
    2023") repeated in the answer so the user sees what was counted.
    """
    dated = sorted((f for f in facts if f.taken_at), key=lambda f: f.taken_at)
    scope_text = f" {scope}" if scope else ""
    if not facts:
        text = (f"Aucune photo{scope_text} dans la bibliothèque." if lang == "fr"
                else f"No photo{scope_text} in the library.")
        return AggregateAnswer(False, text, intent, 0 if intent == "count" else None)

    if intent == "count":
        days = sorted({f.taken_at.date() for f in dated})
        total = len(facts)
        if lang == "fr":
            text = f"{total} photo{'s' if total > 1 else ''}{scope_text}"
            if days:
                if len(days) == 1:
                    text += f", prises le {format_day(dated[0].taken_at, lang)}"
                else:
                    text += (f", prises sur {len(days)} jours, du "
                             f"{format_day(dated[0].taken_at, lang)} au "
                             f"{format_day(dated[-1].taken_at, lang)}")
            text += "."
        else:
            text = f"{total} photo{'s' if total > 1 else ''}{scope_text}"
            if len(days) > 1:
                text += (f", taken on {len(days)} days, from {format_day(dated[0].taken_at, lang)}"
                         f" to {format_day(dated[-1].taken_at, lang)}")
            text += "."
        cited = _spread([f.photo_id for f in (dated or facts)], max_cited)
        return AggregateAnswer(True, text, intent, total, cited)

    if not dated:
        text = ("Ces photos n'ont pas de date de prise de vue." if lang == "fr"
                else "These photos have no capture date.")
        return AggregateAnswer(False, text, intent)

    if intent in {"first", "last"}:
        pick = dated[0] if intent == "first" else dated[-1]
        same_day = [f for f in dated if f.taken_at.date() == pick.taken_at.date()]
        place = f" ({pick.place})" if pick.place else ""
        if lang == "fr":
            word = "première" if intent == "first" else "dernière"
            text = f"La {word} photo{scope_text} date du {format_day(pick.taken_at, lang)}{place}."
        else:
            word = "first" if intent == "first" else "last"
            text = f"The {word} photo{scope_text} was taken on {format_day(pick.taken_at, lang)}{place}."
        return AggregateAnswer(True, text, intent, pick.taken_at.date().isoformat(),
                               [f.photo_id for f in same_day][:max_cited])

    # when: the distinct days (or months when there are many)
    days = sorted({f.taken_at.date() for f in dated})
    if len(days) <= 5:
        labels = [format_day(datetime(d.year, d.month, d.day), lang) for d in days]
    else:
        months = sorted({(d.year, d.month) for d in days})
        names = FR_MONTHS if lang == "fr" else EN_MONTHS
        labels = [f"{names[m - 1]} {y}" for y, m in months][:8]
    joined = ", ".join(labels)
    text = (f"Photos{scope_text} prises : {joined}." if lang == "fr"
            else f"Photos{scope_text} taken: {joined}.")
    first_per_day = []
    seen = set()
    for fact in dated:
        if fact.taken_at.date() not in seen:
            seen.add(fact.taken_at.date())
            first_per_day.append(fact.photo_id)
    return AggregateAnswer(True, text, intent, [d.isoformat() for d in days],
                           first_per_day[:max_cited])


def _spread(ids: Sequence[str], count: int) -> list[str]:
    """Evenly spaced examples across the time span rather than the first N."""
    if len(ids) <= count:
        return list(ids)
    step = (len(ids) - 1) / (count - 1)
    return [ids[round(i * step)] for i in range(count)]
