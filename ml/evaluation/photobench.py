"""Personal-album retrieval experiments on PhotoBench (FR + EN).

Each *system* maps a query to a ranked list of photos (possibly empty: an
empty answer is the correct one for zero-ground-truth queries). Results are
broken down by PhotoBench's source taxonomy: V (visual), M (metadata: time,
place), F (faces) and their combinations.

Channels:
- ``img``  SigLIP 2 base/16-224 text tower vs PhotoBench's image vectors
           (identical to Multipix's, verified at cosine 0.9999);
- ``cap``  Qwen3-Embedding-0.6B vs PhotoBench's GPT-4o caption vectors
           (captions already include time and place, as in the paper);
- ``meta_dense`` / ``meta_bm25``  our own date + place descriptor of each
           photo, from capture metadata and the offline gazetteer.

Filters come from ``backend.app.query_parser`` so the benchmark measures
the code that ships.

    python -m ml.evaluation.photobench --lang en fr
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.geo import Gazetteer, Location, PlaceVocabulary  # noqa: E402
from backend.app.query_parser import (  # noqa: E402
    FILLER,
    ParsedQuery,
    QueryParser,
)
from ml.evaluation.photobench_data import CACHE_DIR, STRATA, Album, load_albums  # noqa: E402
from ml.evaluation.retrieval_metrics import ndcg_at_k, recall_at_k  # noqa: E402

GEONAMES_DIR = ROOT / "data" / "geonames"
REPORT_DIR = ROOT / "reports" / "benchmarks" / "photobench"
OLLAMA_URL = "http://127.0.0.1:11434"
RRF_K = 60
DEPTH = 100
# The dataset's own reference date: queries were written in December 2025.
REFERENCE_DAY = date(2025, 12, 31)

QWEN_QUERY = (
    "Instruct: Given a web search query, retrieve relevant passages that answer the query\n"
    "Query:{}"
)
FR_WEEKDAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
FR_MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
             "septembre", "octobre", "novembre", "décembre"]
EN_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
             "September", "October", "November", "December"]
SEASON_FR = {12: "hiver", 1: "hiver", 2: "hiver", 3: "printemps", 4: "printemps",
             5: "printemps", 6: "été", 7: "été", 8: "été", 9: "automne", 10: "automne",
             11: "automne"}
SEASON_EN = {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
             6: "summer", 7: "summer", 8: "summer", 9: "autumn", 10: "autumn", 11: "autumn"}


# --------------------------------------------------------------- encoders


class TextCache:
    """Vectors cached by text, so every new system costs seconds."""

    def __init__(self, name: str, encode: Callable[[list[str]], np.ndarray]) -> None:
        self.path = CACHE_DIR / f"text_{name}.npz"
        self.encode_fn = encode
        self.vectors: dict[str, np.ndarray] = {}
        if self.path.is_file():
            data = np.load(self.path, allow_pickle=False)
            for key in data.files:
                self.vectors[key] = data[key]
        self.timings: list[float] = []

    @staticmethod
    def key(text: str) -> str:
        return hashlib.sha1(text.encode("utf-8")).hexdigest()

    def get(self, texts: Sequence[str]) -> np.ndarray:
        missing = list(dict.fromkeys(t for t in texts if self.key(t) not in self.vectors))
        if missing:
            started = time.perf_counter()
            matrix = self.encode_fn(missing)
            self.timings.append((time.perf_counter() - started) / len(missing))
            for text, vector in zip(missing, matrix, strict=True):
                self.vectors[self.key(text)] = vector.astype(np.float32)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            np.savez(self.path, **self.vectors)
        return np.stack([self.vectors[self.key(t)] for t in texts])


def unit(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (matrix / norms).astype(np.float32)


def siglip_encoder() -> Callable[[list[str]], np.ndarray]:
    state: dict[str, Any] = {}

    def encode(texts: list[str]) -> np.ndarray:
        if "model" not in state:
            from ml.evaluation.run_benchmark import DualEncoder

            state["model"] = DualEncoder("siglip2", 4)
        return unit(state["model"].texts([t or " " for t in texts]))

    return encode


def ollama_encoder(model: str, template: str) -> Callable[[list[str]], np.ndarray]:
    import httpx

    client = httpx.Client(timeout=600)

    def encode(texts: list[str]) -> np.ndarray:
        vectors: list[list[float]] = []
        for offset in range(0, len(texts), 32):
            batch = [template.format(t or "empty") for t in texts[offset: offset + 32]]
            response = client.post(
                f"{OLLAMA_URL}/api/embed",
                # A short context keeps the KV cache small (32k would take 4.6 GB).
                json={"model": model, "input": batch, "keep_alive": "15m",
                      "options": {"num_ctx": 512}},
            )
            response.raise_for_status()
            vectors.extend(response.json()["embeddings"])
        return unit(np.asarray(vectors, dtype=np.float32))

    return encode


# ------------------------------------------------------- album structure


@dataclass
class PhotoFacts:
    day: date | None
    country: str | None
    keys: frozenset[str]  # best-guess place hierarchy
    location: Location | None
    nearby_keys: frozenset[str] = frozenset()  # plausible neighbouring districts


@dataclass
class AlbumIndex:
    album: Album
    facts: list[PhotoFacts]
    vocabulary: PlaceVocabulary
    parser: QueryParser
    oracle_parser: QueryParser  # + face names (upper bound, not a product feature)
    descriptors: list[str]

    def filter_rows(self, parsed: ParsedQuery, *, persons: bool = False,
                    nearby: bool = True) -> list[int] | None:
        """Rows matching every structured constraint, best matches first.

        None when the query has no constraint. Photos matched only through a
        neighbouring district come after the photos matched directly.
        """
        if not parsed.date and not parsed.place_keys and not (persons and parsed.persons):
            return None
        direct, near = [], []
        for row, fact in enumerate(self.facts):
            if parsed.date and not parsed.date.matches(fact.day, fact.country):
                continue
            is_near = False
            if parsed.place_keys and not (parsed.place_keys & fact.keys):
                if not (nearby and parsed.place_keys & fact.nearby_keys):
                    continue
                is_near = True
            if persons and parsed.persons:
                faces = set(self.album.faces.get(self.album.filenames[row], []))
                if not parsed.persons <= faces:
                    continue
            (near if is_near else direct).append(row)
        def by_day(part: list[int]) -> list[int]:
            return sorted(part, key=lambda r: (self.facts[r].day or date.min, r))
        return by_day(direct) + by_day(near)


def geocode_album(album: Album, gazetteer: Gazetteer | None) -> list[Location | None]:
    cache = CACHE_DIR / f"geo_album{album.album_id}.json"
    if cache.is_file():
        raw = json.loads(cache.read_text(encoding="utf-8"))
        return [Location.from_dict(raw.get(name)) for name in album.filenames]
    assert gazetteer is not None
    out: dict[str, Any] = {}
    locations: list[Location | None] = []
    for name in album.filenames:
        meta = album.metadata.get(name, {})
        location = None
        if meta.get("latitude") is not None and meta.get("longitude") is not None:
            location = gazetteer.reverse(float(meta["latitude"]), float(meta["longitude"]))
        locations.append(location)
        out[name] = location.as_dict() if location else None
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return locations


def album_aliases(album: Album, keys: set[str], gazetteer_loader: Callable[[], Gazetteer]):
    cache = CACHE_DIR / f"aliases_album{album.album_id}.json"
    if cache.is_file():
        return {k: set(v) for k, v in json.loads(cache.read_text(encoding="utf-8")).items()}
    aliases = gazetteer_loader().aliases(keys)
    cache.write_text(json.dumps({k: sorted(v) for k, v in aliases.items()}, ensure_ascii=False),
                     encoding="utf-8")
    return aliases


def descriptor(fact: PhotoFacts, taken: datetime | None, aliases: dict[str, set[str]]) -> str:
    """Bilingual date + place text of a photo (the 'metadata in text' idea)."""
    parts = []
    if taken:
        parts.append(
            f"{FR_WEEKDAYS[taken.weekday()]} {taken.day} {FR_MONTHS[taken.month - 1]} "
            f"{taken.year}, {SEASON_FR[taken.month]} / {EN_MONTHS[taken.month - 1]} "
            f"{taken.day}, {taken.year}, {SEASON_EN[taken.month]}"
        )
    if fact.location:
        names = []
        for place in fact.location.places:
            names.append(place.name)
            latin = sorted(a for a in aliases.get(place.key, ()) if a.isascii())[:3]
            names.extend(latin)
        parts.append(" ".join(dict.fromkeys(names)))
    return " | ".join(parts) or "photo"


def build_index(album: Album, gazetteer_loader: Callable[[], Gazetteer]) -> AlbumIndex:
    cache = CACHE_DIR / f"geo_album{album.album_id}.json"
    locations = geocode_album(album, None if cache.is_file() else gazetteer_loader())
    facts = []
    keys: set[str] = set()
    labels: dict[str, str] = {}
    for name, location in zip(album.filenames, locations, strict=True):
        taken = album.taken_at(name)
        facts.append(
            PhotoFacts(
                day=taken.date() if taken else None,
                country=location.country_code if location else None,
                keys=frozenset(location.keys) if location else frozenset(),
                location=location,
                nearby_keys=frozenset(p.key for p in location.nearby) if location else frozenset(),
            )
        )
        if location:
            keys.update(location.all_keys)
            labels.update({p.key: p.name for p in location.places + location.nearby})
    aliases = album_aliases(album, keys, gazetteer_loader)
    vocabulary = PlaceVocabulary.build(aliases, labels, stopwords=FILLER)
    persons: dict[str, set[str]] = defaultdict(set)
    for face_id, names in album.face_names.items():
        for name in names:
            persons[name].add(face_id)
    descriptors = [
        descriptor(fact, album.taken_at(name), aliases)
        for fact, name in zip(facts, album.filenames, strict=True)
    ]
    return AlbumIndex(
        album=album,
        facts=facts,
        vocabulary=vocabulary,
        parser=QueryParser(vocabulary, today=REFERENCE_DAY),
        oracle_parser=QueryParser(vocabulary, persons, today=REFERENCE_DAY),
        descriptors=descriptors,
    )


# ----------------------------------------------------------------- systems


def ranking(scores: np.ndarray, rows: Sequence[int] | None = None) -> list[int]:
    if rows is None:
        return [int(i) for i in np.argsort(-scores)[:DEPTH]]
    rows = list(rows)
    order = np.argsort(-scores[rows])[:DEPTH]
    return [rows[int(i)] for i in order]


def rrf(runs: Sequence[tuple[list[int], float]]) -> list[int]:
    fused: dict[int, float] = defaultdict(float)
    for rows, weight in runs:
        for rank, row in enumerate(rows, start=1):
            fused[row] += weight / (RRF_K + rank)
    return [row for row, _ in sorted(fused.items(), key=lambda item: -item[1])][:DEPTH]


def bm25_scores(documents: list[list[str]], query: list[str]) -> np.ndarray:
    from rank_bm25 import BM25Okapi

    if not query:
        return np.zeros(len(documents), dtype=np.float32)
    return np.asarray(BM25Okapi(documents).get_scores(query), dtype=np.float32)


@dataclass
class QueryContext:
    query: dict[str, Any]
    text: str
    parsed: ParsedQuery
    oracle: ParsedQuery
    img_full: np.ndarray
    cap_full: np.ndarray
    img_res: np.ndarray
    cap_res: np.ndarray
    meta_dense: np.ndarray | None = None
    meta_bm25: np.ndarray | None = None


def chronological(index: AlbumIndex, rows: Sequence[int]) -> list[int]:
    """``filter_rows`` already orders direct matches, then nearby, by date."""
    return list(rows)[:DEPTH]


def run_systems(index: AlbumIndex, ctx: QueryContext) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    img = ranking(ctx.img_full)
    cap = ranking(ctx.cap_full)
    base = rrf([(img, 1.0), (cap, 1.0)])
    out["img"] = img
    out["cap"] = cap
    out["v2_rrf"] = base

    def filtered(parsed: ParsedQuery, *, residual: bool, fallback: bool, persons: bool = False,
                 nearby: bool = True):
        rows = index.filter_rows(parsed, persons=persons, nearby=nearby)
        if rows is None:
            return base
        if not rows:
            return base if fallback else []
        if parsed.metadata_only and not (persons and parsed.persons and parsed.content_tokens):
            return chronological(index, rows)
        i_scores = ctx.img_res if residual else ctx.img_full
        c_scores = ctx.cap_res if residual else ctx.cap_full
        return rrf([(ranking(i_scores, rows), 1.0), (ranking(c_scores, rows), 1.0)])

    out["filter_hard"] = filtered(ctx.parsed, residual=True, fallback=False)
    out["filter_hard_fullq"] = filtered(ctx.parsed, residual=False, fallback=False)
    out["filter_fallback"] = filtered(ctx.parsed, residual=True, fallback=True)
    out["filter_hard_no_nearby"] = filtered(ctx.parsed, residual=True, fallback=False,
                                            nearby=False)
    out["filter_hard+faces_oracle"] = filtered(ctx.oracle, residual=True, fallback=False,
                                               persons=True)
    rows = index.filter_rows(ctx.parsed)
    if rows:
        boost = ranking(ctx.img_res, rows)
        for weight in (0.5, 1.0, 2.0):
            out[f"filter_soft@{weight}"] = rrf([(img, 1.0), (cap, 1.0), (boost, weight)])
    else:
        for weight in (0.5, 1.0, 2.0):
            out[f"filter_soft@{weight}"] = base
    # Hybrid: exact answer for pure date/place queries, a strong boost (not
    # a hard cut) when the query also describes something visual, and an
    # empty answer when no photo matches the constraints.
    for weight in (1.5, 2.0, 3.0):
        if rows is None:
            out[f"hybrid@{weight}"] = base
        elif not rows:
            out[f"hybrid@{weight}"] = []
        elif ctx.parsed.metadata_only:
            out[f"hybrid@{weight}"] = chronological(index, rows)
        else:
            boost = ranking(ctx.img_res, rows)
            out[f"hybrid@{weight}"] = rrf([(img, 1.0), (cap, 1.0), (boost, weight)])
    if ctx.meta_dense is not None:
        meta = ranking(ctx.meta_dense)
        for weight in (0.5, 1.0):
            out[f"meta_dense@{weight}"] = rrf([(img, 1.0), (cap, 1.0), (meta, weight)])
    if ctx.meta_bm25 is not None:
        lexical = ranking(ctx.meta_bm25) if ctx.meta_bm25.max() > 0 else []
        for weight in (0.5, 1.0):
            out[f"meta_bm25@{weight}"] = rrf([(img, 1.0), (cap, 1.0), (lexical, weight)])
    return out


# ----------------------------------------------------------------- metrics


def score(rows: list[int], album: Album, relevant: list[str]) -> dict[str, float]:
    names = [album.filenames[r] for r in rows]
    if not relevant:
        return {"abstained": float(len(names) == 0)}
    rel = set(relevant)
    return {
        "nDCG@10": ndcg_at_k(names, rel, 10),
        "R@1": recall_at_k(names, rel, 1),
        "R@10": recall_at_k(names, rel, 10),
        "R@100": recall_at_k(names, rel, 100),
        "empty": float(len(names) == 0),
    }


def summarize(per_query: list[dict[str, Any]], system: str) -> dict[str, Any]:
    groups: dict[str, list[dict[str, float]]] = defaultdict(list)
    zero: list[float] = []
    for row in per_query:
        metrics = row["systems"][system]
        if "abstained" in metrics:
            zero.append(metrics["abstained"])
            continue
        groups[row["source"]].append(metrics)
        groups["all"].append(metrics)
        if "M" in row["source"]:
            groups["has_M"].append(metrics)
        else:
            groups["no_M"].append(metrics)
    out: dict[str, Any] = {}
    for name, rows in groups.items():
        out[name] = {
            "n": len(rows),
            **{k: round(float(np.mean([r[k] for r in rows])), 4)
               for k in ("nDCG@10", "R@10", "R@100", "empty")},
        }
    out["zero_gt"] = {"n": len(zero), "abstain_rate": round(float(np.mean(zero)), 4) if zero else None}
    return out


def bootstrap(per_query: list[dict[str, Any]], a: str, b: str, subset: str = "all",
              samples: int = 4000, seed: int = 11) -> dict[str, float]:
    deltas = []
    for row in per_query:
        ma, mb = row["systems"][a], row["systems"][b]
        if "nDCG@10" not in ma:
            continue
        if subset == "has_M" and "M" not in row["source"]:
            continue
        if subset == "no_M" and "M" in row["source"]:
            continue
        deltas.append(mb["nDCG@10"] - ma["nDCG@10"])
    values = np.asarray(deltas)
    rng = np.random.default_rng(seed)
    means = rng.choice(values, size=(samples, len(values)), replace=True).mean(axis=1)
    return {
        "delta": round(float(values.mean()), 4),
        "ci95_low": round(float(np.percentile(means, 2.5)), 4),
        "ci95_high": round(float(np.percentile(means, 97.5)), 4),
        "n": len(values),
    }


# -------------------------------------------------------------------- main


def run(langs: list[str]) -> dict[str, Any]:
    albums = load_albums()
    gazetteer: dict[str, Gazetteer] = {}

    def loader() -> Gazetteer:
        if "g" not in gazetteer:
            started = time.perf_counter()
            gazetteer["g"] = Gazetteer.load(GEONAMES_DIR)
            print(f"gazetteer loaded in {time.perf_counter() - started:.1f}s")
        return gazetteer["g"]

    indexes = [build_index(album, loader) for album in albums]
    siglip = TextCache("siglip2", siglip_encoder())
    qwen = TextCache("qwen3emb06", ollama_encoder("qwen3-embedding:0.6b", QWEN_QUERY))
    gemma_q = TextCache("egemma_q", ollama_encoder(
        "embeddinggemma:300m", "task: search result | query: {}"))
    gemma_d = TextCache("egemma_d", ollama_encoder(
        "embeddinggemma:300m", "title: none | text: {}"))

    results: dict[str, Any] = {"langs": {}, "parse_ms": None}
    parse_times: list[float] = []
    for lang in langs:
        per_query: list[dict[str, Any]] = []
        for index in indexes:
            album = index.album
            texts = [q[lang] for q in album.queries]
            parsed, oracle = [], []
            for text in texts:
                started = time.perf_counter()
                parsed.append(index.parser.parse(text))
                parse_times.append(time.perf_counter() - started)
                oracle.append(index.oracle_parser.parse(text))
            residuals = [p.residual or p.text for p in parsed]
            q_img = siglip.get(texts + residuals)
            q_cap = qwen.get(texts + residuals)
            img_scores = q_img @ album.image_vectors.T
            cap_scores = q_cap @ album.caption_vectors.T
            n = len(texts)
            meta_docs = gemma_d.get(index.descriptors)
            meta_q = gemma_q.get(texts)
            meta_dense = meta_q @ meta_docs.T
            from backend.app.query_parser import fold_with_map

            def toks(text: str) -> list[str]:
                return [t for t in fold_with_map(text)[0].replace("|", " ").split()
                        if t not in FILLER and len(t) > 1]

            docs = [toks(d) for d in index.descriptors]
            for qi, query in enumerate(album.queries):
                ctx = QueryContext(
                    query=query, text=texts[qi], parsed=parsed[qi], oracle=oracle[qi],
                    img_full=img_scores[qi], cap_full=cap_scores[qi],
                    img_res=img_scores[n + qi], cap_res=cap_scores[n + qi],
                    meta_dense=meta_dense[qi], meta_bm25=bm25_scores(docs, toks(texts[qi])),
                )
                systems = run_systems(index, ctx)
                per_query.append({
                    "query_id": query["query_id"],
                    "source": query["source"],
                    "text": texts[qi],
                    "parsed": parsed[qi].as_dict(),
                    "relevant": len(query["relevant"]),
                    "systems": {name: score(rows, album, query["relevant"])
                                for name, rows in systems.items()},
                    "top": {name: [album.filenames[r] for r in rows[:5]]
                            for name, rows in systems.items() if name in ("v2_rrf", "filter_hard")},
                })
        names = list(per_query[0]["systems"])
        summary = {name: summarize(per_query, name) for name in names}
        deltas = {
            name: {subset: bootstrap(per_query, "v2_rrf", name, subset)
                   for subset in ("all", "has_M", "no_M")}
            for name in names if name != "v2_rrf"
        }
        results["langs"][lang] = {"summary": summary, "bootstrap_vs_v2": deltas,
                                  "per_query": per_query}
    results["parse_ms"] = {
        "p50": round(1000 * float(np.median(parse_times)), 3),
        "p95": round(1000 * float(np.percentile(parse_times, 95)), 3),
    }
    return results


def markdown(results: dict[str, Any]) -> str:
    lines = ["# PhotoBench validation (300 queries, 3 real albums)", ""]
    for lang, block in results["langs"].items():
        summary = block["summary"]
        lines += [f"## {lang.upper()}", "",
                  "| System | nDCG@10 all | nDCG@10 with M | nDCG@10 without M | R@10 all | "
                  "zero-GT abstain | Δ vs v2 (all, CI95) |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        for name, data in summary.items():
            delta = block["bootstrap_vs_v2"].get(name, {}).get("all")
            delta_text = (f"{delta['delta']:+.3f} [{delta['ci95_low']:+.3f}, {delta['ci95_high']:+.3f}]"
                          if delta else "—")
            lines.append(
                f"| {name} | {data['all']['nDCG@10']:.3f} | {data['has_M']['nDCG@10']:.3f} | "
                f"{data['no_M']['nDCG@10']:.3f} | {data['all']['R@10']:.3f} | "
                f"{data['zero_gt']['abstain_rate']:.2f} | {delta_text} |")
        lines += ["", "nDCG@10 by source (V visual, M metadata, F faces):", "",
                  "| System | " + " | ".join(STRATA) + " |",
                  "| --- |" + " --- |" * len(STRATA)]
        for name, data in summary.items():
            cells = [f"{data[s]['nDCG@10']:.3f}" if s in data else "—" for s in STRATA]
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
        counts = [str(summary["v2_rrf"].get(s, {}).get("n", 0)) for s in STRATA]
        lines += ["| n | " + " | ".join(counts) + " |", ""]
    lines.append(f"Query parsing latency: p50 {results['parse_ms']['p50']} ms, "
                 f"p95 {results['parse_ms']['p95']} ms.")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lang", nargs="+", default=["en", "fr"])
    parser.add_argument("--name", default="results")
    args = parser.parse_args()
    results = run(args.lang)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    slim = {
        "parse_ms": results["parse_ms"],
        "langs": {lang: {k: v for k, v in block.items() if k != "per_query"}
                  for lang, block in results["langs"].items()},
    }
    (REPORT_DIR / f"{args.name}.json").write_text(json.dumps(slim, indent=1), encoding="utf-8")
    (CACHE_DIR / f"{args.name}_per_query.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    text = markdown(results)
    (REPORT_DIR / f"{args.name}.md").write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
