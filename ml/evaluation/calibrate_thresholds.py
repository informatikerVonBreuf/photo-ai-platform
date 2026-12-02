"""Calibrate the score cutoffs of a dense channel on held-out queries.

Production keeps a *variable* number of dense results: an absolute score
threshold, then a relative margin below the best score. Both are model
specific (TinyCLIP and SigLIP 2 cosines live on very different scales), so
they must be re-derived whenever the encoder changes.

Protocol (ADR 0001): queries are split 40 % calibration / 60 % test with a
fixed seed. Cutoffs are chosen on calibration to keep a target share of the
relevant images, then reported once on test with the average number of
results each cutoff lets through.

    python -m ml.evaluation.calibrate_thresholds --channel img:siglip2 --target-recall 0.95
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml.evaluation.run_benchmark import CACHE_ROOT, REPORTS_ROOT, load_corpus  # noqa: E402


def channel_matrices(corpus_name: str, channel: str) -> tuple[np.ndarray, np.ndarray]:
    kind, _, rest = channel.partition(":")
    emb = CACHE_ROOT / corpus_name / "emb"
    if kind == "img":
        return np.load(emb / f"q_{rest}.npy"), np.load(emb / f"img_{rest}.npy")
    if kind == "cap":
        source, _, embedder = rest.partition(":")
        return np.load(emb / f"q_{embedder}.npy"), np.load(emb / f"cap_{source}_{embedder}.npy")
    raise SystemExit(f"Only dense channels can be calibrated: {channel}")


def split(n: int, seed: int, calibration_share: float) -> tuple[np.ndarray, np.ndarray]:
    order = np.random.default_rng(seed).permutation(n)
    cut = round(n * calibration_share)
    return order[:cut], order[cut:]


def cutoff_stats(
    scores: np.ndarray, relevant_scores: np.ndarray, *, threshold: float, margin: float
) -> dict[str, float]:
    top = scores.max(axis=1)
    floor = np.maximum(threshold, top - margin)
    kept = (scores >= floor[:, None]).sum(axis=1)
    hit = relevant_scores >= floor
    return {
        "recall_kept": round(float(hit.mean()), 4),
        "mean_results": round(float(kept.mean()), 2),
        "median_results": float(np.median(kept)),
        "empty_rate": round(float((kept == 0).mean()), 4),
    }


def calibrate(
    queries: np.ndarray, docs: np.ndarray, relevant_index: np.ndarray, target: float
) -> dict[str, float]:
    scores = queries @ docs.T
    relevant = scores[np.arange(len(scores)), relevant_index]
    top = scores.max(axis=1)
    gaps = top - relevant
    # Absolute floor: keep `target` of relevant scores on its own.
    threshold = float(np.quantile(relevant, 1 - target))
    # Margin: keep `target` of relevant items within `margin` of the best score.
    margin = float(np.quantile(gaps, target))
    return {"threshold": round(threshold, 4), "margin": round(margin, 4)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dataset", type=Path, default=ROOT / "ml/evaluation/datasets/coco_val2017_1k.json"
    )
    parser.add_argument("--channel", required=True)
    parser.add_argument("--target-recall", type=float, default=0.95)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--calibration-share", type=float, default=0.4)
    args = parser.parse_args()

    corpus = load_corpus(args.dataset)
    queries, docs = channel_matrices(corpus.name, args.channel)
    position = {image_id: i for i, image_id in enumerate(corpus.image_ids)}
    relevant_index = np.array(
        [position[next(iter(query["relevant"]))] for query in corpus.queries]
    )
    sets = np.array([query["query_set"] for query in corpus.queries])
    calibration, test = split(len(corpus.queries), args.seed, args.calibration_share)

    chosen = calibrate(
        queries[calibration], docs, relevant_index[calibration], args.target_recall
    )
    scores = queries[test] @ docs.T
    relevant_scores = scores[np.arange(len(test)), relevant_index[test]]
    report: dict[str, Any] = {
        "channel": args.channel,
        "target_recall": args.target_recall,
        "calibration_queries": len(calibration),
        "test_queries": len(test),
        "chosen": chosen,
        "test": {"all": cutoff_stats(scores, relevant_scores, **chosen)},
        "score_scale": {
            "relevant_p05": round(float(np.quantile(relevant_scores, 0.05)), 4),
            "relevant_median": round(float(np.median(relevant_scores)), 4),
            "top1_median": round(float(np.median(scores.max(axis=1))), 4),
            "random_pair_median": round(float(np.median(scores)), 4),
        },
    }
    for query_set in sorted(set(sets)):
        mask = sets[test] == query_set
        report["test"][query_set] = cutoff_stats(
            scores[mask], relevant_scores[mask], **chosen
        )
    out = REPORTS_ROOT / corpus.name / f"calibration_{args.channel.replace(':', '_')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
