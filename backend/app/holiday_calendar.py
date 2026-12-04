"""Named days people search by: "Noël 2023", "le 14 juillet", "Chinese New Year".

Windows are in the photo's local calendar. Lunar holidays come from fixed
tables (Gregorian dates published by the Hong Kong Observatory); the
others are computed. A holiday whose meaning depends on the country
("fête nationale", "labor day") resolves with the photo's country.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

# Spring Festival (1st day of the 1st lunar month).
CHINESE_NEW_YEAR = {
    2010: date(2010, 2, 14), 2011: date(2011, 2, 3), 2012: date(2012, 1, 23),
    2013: date(2013, 2, 10), 2014: date(2014, 1, 31), 2015: date(2015, 2, 19),
    2016: date(2016, 2, 8), 2017: date(2017, 1, 28), 2018: date(2018, 2, 16),
    2019: date(2019, 2, 5), 2020: date(2020, 1, 25), 2021: date(2021, 2, 12),
    2022: date(2022, 2, 1), 2023: date(2023, 1, 22), 2024: date(2024, 2, 10),
    2025: date(2025, 1, 29), 2026: date(2026, 2, 17), 2027: date(2027, 2, 6),
    2028: date(2028, 1, 26), 2029: date(2029, 2, 13), 2030: date(2030, 2, 3),
}
# Mid-Autumn Festival (15th day of the 8th lunar month).
MID_AUTUMN = {
    2010: date(2010, 9, 22), 2011: date(2011, 9, 12), 2012: date(2012, 9, 30),
    2013: date(2013, 9, 19), 2014: date(2014, 9, 8), 2015: date(2015, 9, 27),
    2016: date(2016, 9, 15), 2017: date(2017, 10, 4), 2018: date(2018, 9, 24),
    2019: date(2019, 9, 13), 2020: date(2020, 10, 1), 2021: date(2021, 9, 21),
    2022: date(2022, 9, 10), 2023: date(2023, 9, 29), 2024: date(2024, 9, 17),
    2025: date(2025, 10, 6), 2026: date(2026, 9, 25), 2027: date(2027, 9, 15),
    2028: date(2028, 10, 3), 2029: date(2029, 9, 22), 2030: date(2030, 9, 12),
}


def easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    ll = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ll) // 451
    month, day = divmod(h + ll - 7 * m + 114, 31)
    return date(year, month, day + 1)


@dataclass(frozen=True)
class Window:
    start: date
    end: date  # exclusive


def _fixed(month: int, day: int, days: int = 1, before: int = 0):
    def rule(year: int) -> Window | None:
        start = date(year, month, day) - timedelta(days=before)
        return Window(start, start + timedelta(days=days + before))

    return rule


def _table(table: dict[int, date], days: int, before: int = 0):
    def rule(year: int) -> Window | None:
        if year not in table:
            return None
        start = table[year] - timedelta(days=before)
        return Window(start, start + timedelta(days=days + before))

    return rule


def _easter_offset(offset: int, days: int = 1):
    def rule(year: int) -> Window | None:
        start = easter(year) + timedelta(days=offset)
        return Window(start, start + timedelta(days=days))

    return rule


# key -> {country or "*": rule}
RULES = {
    "new_year_day": {"*": _fixed(1, 1)},
    "new_year_eve": {"*": _fixed(12, 31)},
    "new_year": {"*": _fixed(12, 31, days=2)},
    "christmas": {"*": _fixed(12, 24, days=2)},
    "christmas_eve": {"*": _fixed(12, 24)},
    "halloween": {"*": _fixed(10, 31)},
    "valentine": {"*": _fixed(2, 14)},
    "chinese_new_year": {"*": _table(CHINESE_NEW_YEAR, days=7, before=1)},
    "mid_autumn": {"*": _table(MID_AUTUMN, days=2, before=1)},
    "labor_day": {"*": _fixed(5, 1), "CN": _fixed(5, 1, days=5)},
    "national_day": {"*": _fixed(7, 14), "CN": _fixed(10, 1, days=7)},
    "bastille_day": {"*": _fixed(7, 14)},
    "easter": {"*": _easter_offset(0, days=2)},
    "ascension": {"*": _easter_offset(39)},
    "pentecost": {"*": _easter_offset(49, days=2)},
    "all_saints": {"*": _fixed(11, 1)},
    "armistice": {"*": _fixed(11, 11)},
    "assumption": {"*": _fixed(8, 15)},
    "music_day": {"*": _fixed(6, 21)},
    "victory_day": {"*": _fixed(5, 8)},
    "may_20": {"*": _fixed(5, 20)},
}

# Folded (lowercase, no accents) phrases -> holiday key. Longest first wins.
ALIASES = {
    "chinese new year": "chinese_new_year",
    "lunar new year": "chinese_new_year",
    "spring festival": "chinese_new_year",
    "nouvel an chinois": "chinese_new_year",
    "nouvel an lunaire": "chinese_new_year",
    "fete du printemps": "chinese_new_year",
    "new year's day": "new_year_day",
    "new years day": "new_year_day",
    "new year day": "new_year_day",
    "jour de l'an": "new_year_day",
    "premier de l'an": "new_year_day",
    "new year's eve": "new_year_eve",
    "new years eve": "new_year_eve",
    "saint-sylvestre": "new_year_eve",
    "saint sylvestre": "new_year_eve",
    "reveillon du nouvel an": "new_year_eve",
    "reveillon de la saint-sylvestre": "new_year_eve",
    "nouvel an": "new_year",
    "new year": "new_year",
    "christmas eve": "christmas_eve",
    "reveillon de noel": "christmas_eve",
    "veille de noel": "christmas_eve",
    "christmas": "christmas",
    "xmas": "christmas",
    "noel": "christmas",
    "halloween": "halloween",
    "valentine's day": "valentine",
    "valentines day": "valentine",
    "valentine": "valentine",
    "saint-valentin": "valentine",
    "saint valentin": "valentine",
    "mid-autumn": "mid_autumn",
    "mid autumn": "mid_autumn",
    "moon festival": "mid_autumn",
    "fete de la mi-automne": "mid_autumn",
    "fete de la lune": "mid_autumn",
    "mi-automne": "mid_autumn",
    "labor day": "labor_day",
    "labour day": "labor_day",
    "may day": "labor_day",
    "fete du travail": "labor_day",
    "national day": "national_day",
    "fete nationale": "national_day",
    "bastille day": "bastille_day",
    "14 juillet": "bastille_day",
    "easter": "easter",
    "paques": "easter",
    "ascension": "ascension",
    "pentecote": "pentecost",
    "pentecost": "pentecost",
    "toussaint": "all_saints",
    "all saints": "all_saints",
    "armistice": "armistice",
    "11 novembre": "armistice",
    "assomption": "assumption",
    "15 aout": "assumption",
    "fete de la musique": "music_day",
    "8 mai": "victory_day",
    "1er mai": "labor_day",
    "premier mai": "labor_day",
    "520": "may_20",
}


def holiday_window(key: str, year: int, country: str | None) -> Window | None:
    rules = RULES[key]
    rule = rules.get(country or "*") or rules["*"]
    return rule(year)
