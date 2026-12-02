from __future__ import annotations

import pytest

from ml.evaluation.benchmark_contract import (
    BenchmarkValidationError,
    apply_pool_annotations,
    build_blind_pool,
    compare_runs,
    suite_qrels,
)
from ml.experiments.ollama_query_parser_benchmark import parser_diagnostics
from ml.experiments.text_rerank_benchmark import rank_scored_candidates


def suite(*, complete: bool = True) -> dict[str, object]:
    return {
        "schema_version": 1,
        "queries": [
            {
                "query_id": "food",
                "query_type": "text",
                "query": "food on a table",
                "annotation_status": "complete" if complete else "pending",
                "relevance": {"meal": 2, "apples": 1},
            },
            {
                "query_id": "absent",
                "query_type": "text",
                "query": "an absent scene",
                "annotation_status": "complete" if complete else "pending",
                "relevance": {},
            },
        ],
    }


def test_pending_annotations_cannot_be_used_as_no_match_qrels() -> None:
    with pytest.raises(BenchmarkValidationError, match="not annotated"):
        suite_qrels(suite(complete=False))


def test_blind_pool_unions_runs_without_exposing_scores() -> None:
    pool = build_blind_pool(
        suite(),
        {
            "a": {
                "queries": [
                    {"query_id": "food", "stages": {"final": ["meal", "wrong"]}},
                    {"query_id": "absent", "stages": {"final": ["wrong"]}},
                ]
            },
            "b": {
                "queries": [
                    {"query_id": "food", "stages": {"rrf": ["apples", "meal"]}},
                    {"query_id": "absent", "stages": {"rrf": []}},
                ]
            },
        },
        depth=10,
    )

    row = pool["queries"][0]
    assert row["candidate_ids"] == ["meal", "wrong", "apples"]
    assert row["labels"] == {}
    assert pool["blind"] is True


def test_comparison_uses_same_qrels_for_every_model() -> None:
    report = compare_runs(
        suite(),
        {
            "baseline": {
                "queries": [
                    {"query_id": "food", "stages": {"final": ["wrong", "meal"]}},
                    {"query_id": "absent", "stages": {"final": ["wrong"]}},
                ]
            },
            "hybrid": {
                "queries": [
                    {"query_id": "food", "stages": {"final": ["meal", "apples"]}},
                    {"query_id": "absent", "stages": {"final": []}},
                ]
            },
        },
        cutoffs=(1, 10),
    )

    assert report["baseline"] == "baseline"
    assert report["deltas_vs_baseline"]["hybrid"]["average_precision"] > 0
    assert report["reports"]["hybrid"]["aggregate"]["no_match_accuracy"] == 1


def test_text_reranker_preserves_source_order_for_equal_scores() -> None:
    ranked = rank_scored_candidates(["b", "a", "c"], [0.0, 2.0, 0.0])

    assert [photo_id for photo_id, _ in ranked] == ["a", "b", "c"]
    assert ranked[0][1] > ranked[1][1]


def test_annotations_must_cover_every_blind_candidate() -> None:
    pool = build_blind_pool(
        suite(),
        {
            "a": {
                "queries": [
                    {"query_id": "food", "stages": {"final": ["meal", "wrong"]}},
                    {"query_id": "absent", "stages": {"final": []}},
                ]
            }
        },
        depth=10,
    )
    pool["queries"][0]["labels"] = {"meal": 2}

    with pytest.raises(BenchmarkValidationError, match="annotate exactly"):
        apply_pool_annotations(suite(), pool)


def test_query_parser_penalizes_invented_filters() -> None:
    parsed = {
        "semantic_query": "food on a table without people",
        "keywords": ["food", "table"],
        "filters": {key: None for key in (
            "person", "location", "date_from", "date_to", "album", "month",
            "focal_length_mm", "rating", "orientation", "camera", "format",
            "shooting", "edited", "time_before", "import_period"
        )},
        "subjects": [], "actions": [], "objects": ["food", "table"],
        "relations": [], "negations": ["people"], "counts": [],
    }
    parsed["filters"]["camera"] = "invented camera"

    diagnostics = parser_diagnostics(
        {"required_concepts": ["food", "table"], "forbidden_concepts": ["people"]},
        parsed,
    )

    assert diagnostics["negation_recall"] == 1
    assert diagnostics["metadata_filter_accuracy"] < 1
    assert diagnostics["false_positive_filters"] == ["camera"]
