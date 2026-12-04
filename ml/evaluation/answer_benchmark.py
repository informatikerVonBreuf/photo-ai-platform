"""Evaluate grounded answer generation (the "G" of the RAG) per model.

The production module ``backend.app.answer`` is used as is; only the
retrieval comes from the offline benchmark cache (best fused ranking), so
every model answers from the exact same evidence cards.

Question sets (French, as users ask):
- ``answerable``: templated questions built from the frozen ``fr_short``
  queries; the image described by the human caption must be cited.
- ``unanswerable``: concepts verified absent from every human *and* machine
  caption of the corpus; the model must abstain (found=false).

Metrics: citation hit rate (expected photo cited), false "found" rate on
unanswerable questions (hallucination), abstention accuracy, invalid
citation rate, JSON failures, latency p50/p95, tokens.

    python -m ml.evaluation.answer_benchmark --models ollama:qwen3:1.7b gemini
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.answer import (  # noqa: E402
    ANSWER_INSTRUCTION,
    GeminiAnswerClient,
    OllamaAnswerClient,
    answer_question,
    search_query_from_question,
)
from ml.evaluation.coco_benchmark import CAPTIONS_JSON, gemini_settings  # noqa: E402
from ml.evaluation.run_benchmark import (  # noqa: E402
    CACHE_ROOT,
    REPORTS_ROOT,
    Corpus,
    load_corpus,
    parse_weighted,
    rrf,
    run_channel,
)

# Previous instruction (ADR 0003), kept to reproduce the comparison: the
# concise one now in production answered 18 % faster with no loss (ADR 0004).
VERBOSE_INSTRUCTION = ANSWER_INSTRUCTION.replace(
    "- answer : 1 ou 2 phrases courtes (moins de 40 mots) ; cite seulement les "
    "fiches qui répondent, entre crochets, ex. [P2] ; ne décris pas chaque fiche. ",
    "- answer : 1 à 4 phrases, cite les fiches entre crochets, ex. [P2]. ",
)
assert VERBOSE_INSTRUCTION != ANSWER_INSTRUCTION

TEMPLATES = (
    "As-tu une photo avec {q} ?",
    "Montre-moi la photo où on voit {q}.",
    "Retrouve la photo : {q}.",
    "Est-ce que j'ai une image de {q} ?",
)
# Concepts absent from COCO val2017 everyday scenes; each is checked against
# every caption (human + machine) of the corpus before use.
ABSENT_CONCEPTS = {
    "une pyramide d'Égypte": ["pyramid"],
    "un dauphin qui saute": ["dolphin"],
    "une aurore boréale": ["aurora", "northern light"],
    "un panda géant": ["panda"],
    "un kangourou": ["kangaroo"],
    "un volcan en éruption": ["volcano", "lava"],
    "la tour Eiffel": ["eiffel"],
    "un phare au bord de la mer": ["lighthouse"],
    "un chameau dans le désert": ["camel"],
    "un manchot sur la glace": ["penguin"],
    "un sapin de Noël illuminé": ["christmas tree"],
    "un château médiéval": ["castle"],
    "un plongeur sous l'eau": ["scuba", "underwater", "diver"],
    "une montgolfière": ["hot air balloon", "balloon"],
    "un tigre": ["tiger"],
    "un cerf-volant en forme de dragon": ["dragon"],
    "une fusée au décollage": ["rocket"],
    "un mariage à l'église": ["wedding", "bride"],
    "une partie d'échecs": ["chess"],
    "un concert de rock": ["concert"],
}


def build_questions(corpus: Corpus, *, answerable: int, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    shorts = [q for q in corpus.queries if q["query_set"] == "fr_short"]
    picked = rng.sample(shorts, answerable)
    questions = [
        {
            "id": f"ans:{q['query_id'].split(':', 1)[1]}",
            "kind": "answerable",
            "question": rng.choice(TEMPLATES).format(q=q["text"]),
            "expected": next(iter(q["relevant"])),
        }
        for q in picked
    ]
    human = json.loads(CAPTIONS_JSON.read_text(encoding="utf-8"))
    ids = set(corpus.image_ids)
    corpus_text = " ".join(
        [a["caption"].lower() for a in human["annotations"] if str(a["image_id"]) in ids]
        + [text.lower() for docs in corpus.documents.values() for text in docs]
    )
    for index, (concept, keywords) in enumerate(ABSENT_CONCEPTS.items()):
        if any(keyword in corpus_text for keyword in keywords):
            continue  # present somewhere in the corpus: not a valid negative
        questions.append(
            {
                "id": f"neg:{index}",
                "kind": "unanswerable",
                "question": TEMPLATES[index % len(TEMPLATES)].format(q=concept),
                "expected": None,
            }
        )
    return questions


def retrieval_for(
    corpus: Corpus, questions: list[dict[str, Any]], fusion: str, threads: int
) -> dict[str, list[str]]:
    """Rank the corpus for each rewritten question with the chosen fusion."""
    texts = [search_query_from_question(q["question"]) for q in questions]
    probe = Corpus(
        name=corpus.name,
        image_ids=corpus.image_ids,
        files=corpus.files,
        queries=[
            {"query_id": q["id"], "query_set": q["kind"], "text": text, "relevant": {}}
            for q, text in zip(questions, texts, strict=True)
        ],
        documents=corpus.documents,
    )
    # Query embeddings of these new texts are not cached: use a private name.
    probe.name = f"{corpus.name}__answer_probe"
    (CACHE_ROOT / probe.name).mkdir(parents=True, exist_ok=True)
    for doc in (CACHE_ROOT / corpus.name / "emb").glob("*.npy"):
        if doc.name.startswith(("img_", "cap_")):
            target = CACHE_ROOT / probe.name / "emb" / doc.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_bytes(doc.read_bytes())
    weighted = parse_weighted(fusion)
    runs = [(run_channel(name, probe, threads), weight) for name, weight in weighted]
    return rrf(runs, [q["id"] for q in questions])


def cards_for(corpus: Corpus, ranking: list[str], source: str, k: int) -> list[dict[str, Any]]:
    by_id = dict(zip(corpus.image_ids, corpus.documents[source], strict=True))
    return [{"id": image_id, "ai_caption": by_id[image_id]} for image_id in ranking[:k]]


def make_client(spec: str) -> Any:
    if spec.startswith("ollama:"):
        return OllamaAnswerClient(
            base_url="http://127.0.0.1:11434", model=spec.split(":", 1)[1], timeout_seconds=600
        )
    if spec.startswith("gemini"):
        key, model, fallbacks = gemini_settings()
        chosen = spec.split(":", 1)[1] if ":" in spec else model
        return GeminiAnswerClient(api_key=key, model=chosen, fallback_models=fallbacks)
    raise SystemExit(f"Unknown model spec {spec}")


async def evaluate_model(
    spec: str,
    questions: list[dict[str, Any]],
    rankings: dict[str, list[str]],
    corpus: Corpus,
    *,
    source: str,
    cards: int,
    instruction: str = ANSWER_INSTRUCTION,
) -> dict[str, Any]:
    client = make_client(spec)
    rows = []
    for question in questions:
        results = cards_for(corpus, rankings[question["id"]], source, cards)
        started = time.perf_counter()
        try:
            answer = await answer_question(
                client, question["question"], results, max_cards=cards, instruction=instruction
            )
            payload = answer.as_dict()
            error = None
        except Exception as exc:  # recorded as a failure of the model
            payload, error = {}, f"{exc.__class__.__name__}: {exc}"[:200]
        cited = [c["photo_id"] for c in payload.get("citations", [])]
        rows.append(
            {
                **question,
                "in_cards": question["expected"] in [r["id"] for r in results]
                if question["expected"]
                else None,
                "found": payload.get("found"),
                "cited": cited,
                "invalid": payload.get("invalid_citations", []),
                "answer": payload.get("answer"),
                "error": error,
                "latency_ms": round(1000 * (time.perf_counter() - started), 1),
                "usage": payload.get("usage", {}),
            }
        )
        print(f"{spec} {question['id']}: found={payload.get('found')} {rows[-1]['latency_ms']} ms")
    return {"model": spec, "summary": summarize(rows), "rows": rows}


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    answerable = [r for r in rows if r["kind"] == "answerable"]
    reachable = [r for r in answerable if r["in_cards"]]
    negatives = [r for r in rows if r["kind"] == "unanswerable"]
    latencies = [r["latency_ms"] for r in rows if not r["error"]]

    def rate(items: list[dict[str, Any]], predicate: Any) -> float | None:
        return round(sum(1 for r in items if predicate(r)) / len(items), 4) if items else None

    return {
        "questions": len(rows),
        "answerable": len(answerable),
        "unanswerable": len(negatives),
        "retrieval_hit_rate": rate(answerable, lambda r: r["in_cards"]),
        "citation_hit_rate": rate(answerable, lambda r: r["expected"] in r["cited"]),
        "citation_hit_when_retrieved": rate(reachable, lambda r: r["expected"] in r["cited"]),
        "found_rate_answerable": rate(answerable, lambda r: r["found"]),
        "abstention_accuracy": rate(negatives, lambda r: r["found"] is False),
        "hallucinated_found_rate": rate(negatives, lambda r: r["found"] is True),
        "invalid_citation_rate": rate(rows, lambda r: bool(r["invalid"])),
        "error_rate": rate(rows, lambda r: bool(r["error"])),
        "latency_p50_ms": round(float(np.percentile(latencies, 50)), 1) if latencies else None,
        "latency_p95_ms": round(float(np.percentile(latencies, 95)), 1) if latencies else None,
        "mean_output_tokens": round(
            float(np.mean([r["usage"].get("output_tokens", 0) for r in rows])), 1
        ),
        **{
            f"median_{key}": round(float(np.median(values)), 1)
            for key in ("input_tokens", "load_ms", "prompt_ms", "generation_ms")
            if (values := [r["usage"][key] for r in rows if key in r["usage"]])
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dataset", type=Path, default=ROOT / "ml/evaluation/datasets/coco_val2017_1k.json"
    )
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument(
        "--fusion", default="img:siglip2+cap:gemini:embeddinggemma+bm25:gemini"
    )
    parser.add_argument("--source", default="gemini", help="caption source for evidence cards")
    parser.add_argument("--answerable", type=int, default=40)
    parser.add_argument("--cards", type=int, default=8)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--verbose-answers", action="store_true",
                        help="previous 1-4 sentence instruction (ADR 0003)")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--output-name", default="answers")
    args = parser.parse_args()

    corpus = load_corpus(args.dataset)
    questions = build_questions(corpus, answerable=args.answerable, seed=args.seed)
    print(
        f"{sum(q['kind'] == 'answerable' for q in questions)} answerable, "
        f"{sum(q['kind'] == 'unanswerable' for q in questions)} unanswerable questions"
    )
    rankings = retrieval_for(corpus, questions, args.fusion, args.threads)
    results = [
        asyncio.run(
            evaluate_model(
                spec, questions, rankings, corpus, source=args.source, cards=args.cards,
                instruction=VERBOSE_INSTRUCTION if args.verbose_answers else ANSWER_INSTRUCTION,
            )
        )
        for spec in args.models
    ]
    out = REPORTS_ROOT / corpus.name / f"{args.output_name}.json"
    out.write_text(
        json.dumps(
            {"fusion": args.fusion, "source": args.source, "cards": args.cards,
             "verbose_answers": args.verbose_answers, "models": results},
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    for result in results:
        print(result["model"], json.dumps(result["summary"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
