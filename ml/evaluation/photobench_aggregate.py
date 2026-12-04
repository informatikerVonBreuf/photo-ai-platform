"""Step 4: "how many / first / last" questions over real albums.

Questions are generated from PhotoBench capture metadata, with exact
answers: counts and dates over the photos of a place or a month. Month
questions have a ground truth fully independent of our code; place
questions use the offline gazetteer's place sets (the same for every
system), so they compare *answering mechanisms*, not geocoders (the
geocoder is measured by the retrieval benchmark).

Systems:
- ``rag_topk``     current /ask: v2 retrieval, 8 evidence cards (with date
                   and place added to the cards), local LLM answers;
- ``filter_topk``  same, but the cards come from the parsed filters;
- ``router``       parser intent + filters -> deterministic aggregation.

    python -m ml.evaluation.photobench_aggregate --model gemma4:e2b
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.aggregation import (  # noqa: E402
    FR_MONTHS,
    PhotoFact,
    answer_aggregate,
)
from backend.app.answer import OllamaAnswerClient, answer_question  # noqa: E402
from backend.app.geo import normalize_place_name  # noqa: E402
from ml.evaluation.photobench import (  # noqa: E402
    QWEN_QUERY,
    REPORT_DIR,
    AlbumIndex,
    TextCache,
    build_index,
    ollama_encoder,
    ranking,
    rrf,
    siglip_encoder,
)
from ml.evaluation.photobench_data import CACHE_DIR, load_albums  # noqa: E402

TEMPLATES = {
    "count": "Combien de photos ai-je prises à {p} ?",
    "first": "Quand suis-je allé à {p} pour la première fois ?",
    "last": "Quand ai-je pris des photos à {p} pour la dernière fois ?",
    "count_month": "Combien de photos ai-je prises en {m} ?",
}


def place_questions(index: AlbumIndex, rng: random.Random, per_album: int) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    for fact in index.facts:
        if fact.location:
            for place in fact.location.places:
                if place.level in ("locality", "district", "admin2"):
                    counts[place.key] += 1
    names: dict[str, set[str]] = {}
    for norm, keys in index.vocabulary.names.items():
        for key in keys:
            names.setdefault(key, set()).add(norm)
    candidates = []
    for key, count in counts.items():
        label = index.vocabulary.labels.get(key, "")
        norm = normalize_place_name(label)
        if 3 <= count <= 400 and norm and norm in index.vocabulary.names and norm.isascii():
            candidates.append((norm, count))
    candidates = sorted(set(candidates))
    picked = rng.sample(candidates, min(per_album, len(candidates)))
    questions = []
    for norm, _ in picked:
        keys = index.vocabulary.names[norm]
        rows = [r for r, f in enumerate(index.facts) if keys & f.keys]
        days = sorted(index.facts[r].day for r in rows if index.facts[r].day)
        surface = norm.title()
        for intent in ("count", "first", "last"):
            questions.append({
                "album": index.album.album_id, "intent": intent, "kind": "place",
                "question": TEMPLATES[intent].format(p=surface),
                "expected": len(rows) if intent == "count" else
                (days[0] if intent == "first" else days[-1]).isoformat(),
            })
    return questions


def month_questions(index: AlbumIndex, rng: random.Random, per_album: int) -> list[dict[str, Any]]:
    months = Counter((f.day.year, f.day.month) for f in index.facts if f.day)
    eligible = sorted(m for m, c in months.items() if c >= 3)
    picked = rng.sample(eligible, min(per_album, len(eligible)))
    return [{
        "album": index.album.album_id, "intent": "count", "kind": "month",
        "question": TEMPLATES["count_month"].format(m=f"{FR_MONTHS[month - 1]} {year}"),
        "expected": months[(year, month)],
    } for year, month in picked]


DATE_PATTERNS = (
    (re.compile(r"(\d{4})-(\d{2})-(\d{2})"), "ymd"),
    (re.compile(r"(\d{1,2})(?:er)? (" + "|".join(FR_MONTHS) + r") (\d{4})", re.IGNORECASE), "dmy"),
)


def extract(answer: str, intent: str) -> Any:
    if intent == "count":
        match = re.search(r"\b(\d+)\b", answer)
        return int(match.group(1)) if match else None
    for pattern, kind in DATE_PATTERNS:
        match = pattern.search(answer)
        if match:
            if kind == "ymd":
                return date(*map(int, match.groups())).isoformat()
            day, month, year = match.groups()
            return date(int(year), FR_MONTHS.index(month.lower()) + 1, int(day)).isoformat()
    return None


def card(index: AlbumIndex, row: int) -> dict[str, Any]:
    fact = index.facts[row]
    taken = index.album.taken_at(index.album.filenames[row])
    when = f"{taken.day} {FR_MONTHS[taken.month - 1]} {taken.year}" if taken else "date inconnue"
    where = fact.location.label() if fact.location else "lieu inconnu"
    return {"id": index.album.filenames[row], "ai_caption": f"Prise le {when}, à {where}"}


async def run(model: str, per_album: int, seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    albums = load_albums(with_french=False)
    indexes = [build_index(album, lambda: None) for album in albums]  # caches exist
    siglip = TextCache("siglip2", siglip_encoder())
    qwen = TextCache("qwen3emb06", ollama_encoder("qwen3-embedding:0.6b", QWEN_QUERY))
    client = OllamaAnswerClient(base_url="http://127.0.0.1:11434", model=model,
                                timeout_seconds=600)
    rows_out = []
    for index in indexes:
        questions = place_questions(index, rng, per_album) + month_questions(index, rng, 2)
        texts = [q["question"] for q in questions]
        img = siglip.get(texts) @ index.album.image_vectors.T
        cap = qwen.get(texts) @ index.album.caption_vectors.T
        for qi, q in enumerate(questions):
            parsed = index.parser.parse(q["question"])
            # As in production (/ask): direct place matches, neighbouring
            # districts only when nothing matched directly.
            filtered = index.filter_rows(parsed, nearby=False) or index.filter_rows(parsed) or []
            # router
            started = time.perf_counter()
            facts = [PhotoFact(index.album.filenames[r], index.album.taken_at(index.album.filenames[r]))
                     for r in filtered]
            intent = parsed.intent if parsed.intent in ("count", "first", "last", "when") else "count"
            agg = answer_aggregate(intent, facts)
            router_ms = 1000 * (time.perf_counter() - started)
            result = {**q, "parsed_intent": parsed.intent, "filtered": len(filtered),
                      "router": {"value": agg.value, "answer": agg.answer,
                                 "correct": agg.value == q["expected"], "ms": round(router_ms, 2)}}
            # LLM systems
            base = rrf([(ranking(img[qi]), 1.0), (ranking(cap[qi]), 1.0)])
            for name, rows in (("rag_topk", base), ("filter_topk", filtered[:8] or base)):
                cards = [card(index, r) for r in rows[:8]]
                started = time.perf_counter()
                answer = await answer_question(client, q["question"], cards, max_cards=8)
                value = extract(answer.answer, q["intent"])
                result[name] = {"value": value, "answer": answer.answer,
                                "correct": value == q["expected"],
                                "ms": round(1000 * (time.perf_counter() - started))}
            rows_out.append(result)
            print(f"{q['question']} | gt={q['expected']} | router={agg.value} | "
                  f"rag={result['rag_topk']['value']} | filt={result['filter_topk']['value']}")
    summary = {}
    for system in ("router", "rag_topk", "filter_topk"):
        by_intent = {}
        for intent in ("count", "first", "last"):
            items = [r for r in rows_out if r["intent"] == intent]
            by_intent[intent] = round(float(np.mean([r[system]["correct"] for r in items])), 3)
        summary[system] = {
            "accuracy": round(float(np.mean([r[system]["correct"] for r in rows_out])), 3),
            "by_intent": by_intent,
            "latency_p50_ms": round(float(np.median([r[system]["ms"] for r in rows_out])), 2),
        }
    return {"model": model, "questions": len(rows_out), "summary": summary, "rows": rows_out}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="gemma4:e2b")
    parser.add_argument("--per-album", type=int, default=3)
    parser.add_argument("--seed", type=int, default=2026)
    args = parser.parse_args()
    result = asyncio.run(run(args.model, args.per_album, args.seed))
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    # Per-question rows name places and dates of the album owners: they stay
    # in the local cache; only the summary is published.
    (CACHE_DIR / "aggregation_rows.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    summary = {key: value for key, value in result.items() if key != "rows"}
    (REPORT_DIR / "aggregation.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(result["summary"], indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
