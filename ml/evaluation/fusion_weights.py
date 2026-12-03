"""Step 5: should the fusion weights depend on the query language?

PhotoBench reports caption retrieval beating SigLIP 2 on Chinese queries
(46.8 vs 36.0 nDCG@10) but not on English ones. If French behaved like
Chinese, French queries would want a heavier caption channel.

Protocol: weights are chosen per language on a calibration split and
scored on held-out queries, against the production weights.
- COCO 1K (production channels: SigLIP 2, EmbeddingGemma over Gemini
  captions, BM25): split by image (40 % calibration), seed 2026.
- PhotoBench (SigLIP 2, caption proxy): leave-one-album-out.

    python -m ml.evaluation.fusion_weights
"""

from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml.evaluation.retrieval_metrics import ndcg_at_k  # noqa: E402
from ml.evaluation.run_benchmark import REPORTS_ROOT, load_corpus, run_channel  # noqa: E402

CAPTION_WEIGHTS = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0)
LEXICAL_WEIGHTS = (0.0, 0.05, 0.1, 0.2, 0.3)
PRODUCTION = (1.0, 0.1)
RRF_K = 60
LANG_OF_SET = {"en_caption": "en", "fr_caption": "fr", "fr_short": "fr"}


def fuse(runs: list[tuple[list[str], float]], depth: int = 100) -> list[str]:
    scores: dict[str, float] = {}
    for ranking, weight in runs:
        if weight <= 0:
            continue
        for rank, item in enumerate(ranking[:depth], start=1):
            scores[item] = scores.get(item, 0.0) + weight / (RRF_K + rank)
    return [item for item, _ in sorted(scores.items(), key=lambda x: -x[1])][:depth]


def mean_ndcg(queries: list[dict[str, Any]], channels: dict[str, Any], w_cap: float,
              w_lex: float) -> tuple[float, list[float]]:
    values = []
    for q in queries:
        qid = q["query_id"]
        ranking = fuse([(channels["img"].rankings[qid], 1.0),
                        (channels["cap"].rankings[qid], w_cap),
                        (channels["lex"].rankings[qid], w_lex)])
        values.append(ndcg_at_k(ranking, q["relevant"], 10))
    return float(np.mean(values)), values


def bootstrap(a: list[float], b: list[float], seed: int = 3) -> dict[str, float]:
    delta = np.asarray(b) - np.asarray(a)
    rng = np.random.default_rng(seed)
    means = rng.choice(delta, size=(4000, len(delta)), replace=True).mean(axis=1)
    return {"delta": round(float(delta.mean()), 4),
            "ci95_low": round(float(np.percentile(means, 2.5)), 4),
            "ci95_high": round(float(np.percentile(means, 97.5)), 4)}


def coco() -> dict[str, Any]:
    corpus = load_corpus(ROOT / "ml/evaluation/datasets/coco_val2017_1k.json")
    channels = {
        "img": run_channel("img:siglip2", corpus, 4),
        "cap": run_channel("cap:gemini:embeddinggemma", corpus, 4),
        "lex": run_channel("bm25:gemini", corpus, 4),
    }
    images = sorted({next(iter(q["relevant"])) for q in corpus.queries})
    order = np.random.default_rng(2026).permutation(len(images))
    calibration_images = {images[i] for i in order[: int(0.4 * len(images))]}
    out: dict[str, Any] = {}
    for query_set in ("en_caption", "fr_caption", "fr_short"):
        queries = [q for q in corpus.queries if q["query_set"] == query_set]
        cal = [q for q in queries if next(iter(q["relevant"])) in calibration_images]
        test = [q for q in queries if next(iter(q["relevant"])) not in calibration_images]
        grid = {(c, lx): mean_ndcg(cal, channels, c, lx)[0]
                for c, lx in itertools.product(CAPTION_WEIGHTS, LEXICAL_WEIGHTS)}
        best = max(grid, key=grid.get)
        prod_score, prod_values = mean_ndcg(test, channels, *PRODUCTION)
        best_score, best_values = mean_ndcg(test, channels, *best)
        out[query_set] = {
            "best_on_calibration": {"caption": best[0], "lexical": best[1],
                                    "calibration_ndcg": round(grid[best], 4)},
            "production_on_calibration": round(grid[PRODUCTION], 4),
            "test_production": round(prod_score, 4),
            "test_best": round(best_score, 4),
            "bootstrap_best_vs_production": bootstrap(prod_values, best_values),
            "test_queries": len(test),
        }
    return out


def photobench() -> dict[str, Any]:
    """Leave-one-album-out choice of the caption weight (img = 1)."""
    from ml.evaluation.photobench import (
        QWEN_QUERY,
        TextCache,
        ollama_encoder,
        ranking,
        rrf,
        siglip_encoder,
    )
    from ml.evaluation.photobench_data import load_albums

    albums = load_albums()
    siglip = TextCache("siglip2", siglip_encoder())
    qwen = TextCache("qwen3emb06", ollama_encoder("qwen3-embedding:0.6b", QWEN_QUERY))
    out: dict[str, Any] = {}
    for lang in ("en", "fr"):
        per_album: dict[str, dict[float, list[float]]] = {}
        for album in albums:
            queries = [q for q in album.queries if q["relevant"]]
            texts = [q[lang] for q in queries]
            img = siglip.get(texts) @ album.image_vectors.T
            cap = qwen.get(texts) @ album.caption_vectors.T
            per_album[album.album_id] = {}
            for weight in CAPTION_WEIGHTS:
                values = []
                for qi, q in enumerate(queries):
                    rows = rrf([(ranking(img[qi]), 1.0), (ranking(cap[qi]), weight)])
                    names = [album.filenames[r] for r in rows]
                    values.append(ndcg_at_k(names, set(q["relevant"]), 10))
                per_album[album.album_id][weight] = values
        folds = []
        chosen_values, default_values = [], []
        for held in per_album:
            train = {w: np.mean([v for a, d in per_album.items() if a != held for v in d[w]])
                     for w in CAPTION_WEIGHTS}
            best = max(train, key=train.get)
            folds.append({"held_out_album": held, "chosen_caption_weight": best})
            chosen_values += per_album[held][best]
            default_values += per_album[held][1.0]
        out[lang] = {
            "folds": folds,
            "all_weights_mean": {str(w): round(float(np.mean(
                [v for d in per_album.values() for v in d[w]])), 4) for w in CAPTION_WEIGHTS},
            "held_out_default": round(float(np.mean(default_values)), 4),
            "held_out_chosen": round(float(np.mean(chosen_values)), 4),
            "bootstrap_chosen_vs_default": bootstrap(default_values, chosen_values),
        }
    return out


def main() -> int:
    result = {"coco": coco(), "photobench": photobench()}
    path = REPORTS_ROOT / "fusion_weights_by_language.json"
    path.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
