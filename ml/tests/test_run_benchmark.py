from __future__ import annotations

import numpy as np

from ml.evaluation.run_benchmark import (
    ChannelRun,
    Corpus,
    bootstrap_delta,
    document_text,
    evaluate,
    parse_weighted,
    rank_matrix,
    rrf,
    tokenize,
)


def corpus() -> Corpus:
    return Corpus(
        name="toy",
        image_ids=["a", "b", "c"],
        files=["a.jpg", "b.jpg", "c.jpg"],
        queries=[
            {"query_id": "en:a", "query_set": "en", "text": "dog", "relevant": {"a": 2}},
            {"query_id": "en:b", "query_set": "en", "text": "cat", "relevant": {"b": 2}},
        ],
    )


def test_tokenize_folds_accents_plurals_and_stopwords() -> None:
    assert tokenize("Les Girafes sous un arbre") == ["girafe", "arbre"]
    assert tokenize("Two dogs on the beach") == ["dog", "beach"]


def test_document_text_mirrors_production_fields() -> None:
    row = {"caption_fr": "Un chien", "caption_en": "A dog", "tags": ["chien", "dog"]}
    assert document_text(row) == "Un chien / A dog. Tags: chien, dog"
    assert document_text({"blocked": "SAFETY"}) == ""
    assert document_text(None) == ""


def test_rank_matrix_orders_by_score() -> None:
    rankings, scores = rank_matrix(["q"], np.array([[0.1, 0.9, 0.5]]), ["a", "b", "c"], depth=2)
    assert rankings == {"q": ["b", "c"]}
    assert scores["q"] == [0.9, 0.5]


def test_weighted_rrf_prefers_agreement_and_weights() -> None:
    first = ChannelRun("x", {"q": ["a", "b", "c"]}, None, None)
    second = ChannelRun("y", {"q": ["b", "a"]}, None, None)
    assert rrf([(first, 1.0), (second, 1.0)], ["q"])["q"][:2] in (["a", "b"], ["b", "a"])
    assert rrf([(first, 1.0), (second, 3.0)], ["q"])["q"][0] == "b"
    assert parse_weighted("img:siglip2@0.5+bm25:gemini") == [
        ("img:siglip2", 0.5),
        ("bm25:gemini", 1.0),
    ]


def test_evaluate_single_relevant_metrics() -> None:
    metrics = evaluate({"en:a": ["a", "b"], "en:b": ["a", "c", "b"]}, corpus())["en"]
    assert metrics["R@1"] == 0.5
    assert metrics["R@5"] == 1.0
    assert metrics["MRR@10"] == round((1 + 1 / 3) / 2, 4)
    assert metrics["n"] == 2


def test_bootstrap_delta_is_zero_for_identical_runs() -> None:
    run = {"en:a": ["a"], "en:b": ["b"]}
    result = bootstrap_delta(run, run, corpus(), "en", samples=50)
    assert result == {"delta": 0.0, "ci95_low": 0.0, "ci95_high": 0.0}
