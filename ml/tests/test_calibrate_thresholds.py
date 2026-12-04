from __future__ import annotations

import numpy as np

from ml.evaluation.calibrate_thresholds import calibrate, cutoff_stats, split


def test_split_is_deterministic_and_disjoint() -> None:
    calibration, test = split(10, seed=1, calibration_share=0.4)
    assert len(calibration) == 4 and len(test) == 6
    assert not set(calibration) & set(test)
    assert (split(10, seed=1, calibration_share=0.4)[0] == calibration).all()


def test_calibration_keeps_target_share_of_relevant_items() -> None:
    rng = np.random.default_rng(0)
    docs = np.eye(50, dtype=np.float32)
    queries = docs + rng.normal(0, 0.05, size=docs.shape).astype(np.float32)
    relevant = np.arange(50)
    chosen = calibrate(queries, docs, relevant, target=0.9)
    scores = queries @ docs.T
    stats = cutoff_stats(scores, scores[relevant, relevant], **chosen)
    assert stats["recall_kept"] >= 0.85
    assert stats["mean_results"] < 5


def test_cutoff_stats_counts_results_and_empty_queries() -> None:
    scores = np.array([[0.9, 0.85, 0.1], [0.2, 0.1, 0.0]])
    stats = cutoff_stats(scores, np.array([0.85, 0.2]), threshold=0.5, margin=0.1)
    assert stats == {
        "recall_kept": 0.5,
        "mean_results": 1.0,
        "median_results": 1.0,
        "empty_rate": 0.5,
    }
