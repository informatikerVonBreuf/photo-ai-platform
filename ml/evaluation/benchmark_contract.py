from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .retrieval_metrics import evaluate_retrieval_run


class BenchmarkValidationError(ValueError):
    """Raised when a benchmark artifact violates the shared contract."""


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkValidationError(f"Unable to read {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise BenchmarkValidationError(f"{path} must contain a JSON object")
    return value


def _queries(payload: Mapping[str, Any], *, label: str) -> list[dict[str, Any]]:
    rows = payload.get("queries")
    if not isinstance(rows, list):
        raise BenchmarkValidationError(f"{label} must contain a queries list")
    return rows


def validate_suite(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    if payload.get("schema_version") != 1:
        raise BenchmarkValidationError("Unsupported benchmark suite schema_version")
    rows = _queries(payload, label="Benchmark suite")
    seen: set[str] = set()
    allowed_types = {"text", "image"}
    allowed_statuses = {"pending", "complete"}

    for position, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise BenchmarkValidationError(f"Query #{position} must be an object")
        query_id = str(row.get("query_id", "")).strip()
        if not query_id or query_id in seen:
            raise BenchmarkValidationError(
                f"Query #{position} has a missing or duplicate query_id"
            )
        seen.add(query_id)
        query_type = row.get("query_type")
        if query_type not in allowed_types:
            raise BenchmarkValidationError(
                f"{query_id}: query_type must be text or image"
            )
        if query_type == "text" and not str(row.get("query", "")).strip():
            raise BenchmarkValidationError(f"{query_id}: text query is empty")
        # Image references are deliberately completed by the annotator.
        if (
            query_type == "image"
            and not row.get("reference_image_id")
            and row.get("annotation_status") == "complete"
        ):
            raise BenchmarkValidationError(
                f"{query_id}: complete image query has no reference_image_id"
            )
        status = row.get("annotation_status", "pending")
        if status not in allowed_statuses:
            raise BenchmarkValidationError(
                f"{query_id}: invalid annotation_status {status!r}"
            )
        relevance = row.get("relevance", {})
        if not isinstance(relevance, dict):
            raise BenchmarkValidationError(f"{query_id}: relevance must be an object")
        for photo_id, grade in relevance.items():
            if not str(photo_id).strip() or grade not in {0, 1, 2}:
                raise BenchmarkValidationError(
                    f"{query_id}: relevance grades must be 0, 1, or 2"
                )
    return rows


def validate_run(
    payload: Mapping[str, Any],
    *,
    suite_query_ids: set[str] | None = None,
) -> dict[str, dict[str, list[str]]]:
    rows = _queries(payload, label="Benchmark run")
    runs: dict[str, dict[str, list[str]]] = {}
    for position, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise BenchmarkValidationError(f"Run query #{position} must be an object")
        query_id = str(row.get("query_id", "")).strip()
        if not query_id or query_id in runs:
            raise BenchmarkValidationError(
                f"Run query #{position} has a missing or duplicate query_id"
            )
        if suite_query_ids is not None and query_id not in suite_query_ids:
            raise BenchmarkValidationError(f"Run contains unknown query_id {query_id}")
        stages = row.get("stages")
        if not isinstance(stages, dict) or not stages:
            raise BenchmarkValidationError(f"{query_id}: stages must be non-empty")
        normalized: dict[str, list[str]] = {}
        for stage, ranking in stages.items():
            if not isinstance(ranking, list):
                raise BenchmarkValidationError(
                    f"{query_id}/{stage}: ranking must be a list"
                )
            normalized[str(stage)] = list(dict.fromkeys(str(item) for item in ranking))
        runs[query_id] = normalized
    return runs


def suite_qrels(
    suite: Mapping[str, Any],
    *,
    require_complete: bool = True,
) -> dict[str, dict[str, float]]:
    rows = validate_suite(suite)
    pending = [
        str(row["query_id"])
        for row in rows
        if row.get("annotation_status", "pending") != "complete"
    ]
    if require_complete and pending:
        preview = ", ".join(pending[:5])
        suffix = "..." if len(pending) > 5 else ""
        raise BenchmarkValidationError(
            f"{len(pending)} queries are not annotated: {preview}{suffix}"
        )
    return {
        str(row["query_id"]): {
            str(photo_id): float(grade)
            for photo_id, grade in row.get("relevance", {}).items()
            if float(grade) > 0
        }
        for row in rows
    }


def build_blind_pool(
    suite: Mapping[str, Any],
    named_runs: Mapping[str, Mapping[str, Any]],
    *,
    depth: int,
    preferred_stages: Sequence[str] = ("final", "judge", "rrf", "dense"),
) -> dict[str, Any]:
    if depth < 1:
        raise BenchmarkValidationError("Pool depth must be positive")
    rows = validate_suite(suite)
    query_ids = {str(row["query_id"]) for row in rows}
    normalized_runs = {
        name: validate_run(run, suite_query_ids=query_ids)
        for name, run in named_runs.items()
    }
    pooled_queries = []
    audit: dict[str, Any] = {}
    for row in rows:
        query_id = str(row["query_id"])
        candidates: list[str] = []
        sources: dict[str, list[str]] = {}
        for run_name, run in normalized_runs.items():
            stages = run.get(query_id, {})
            selected_stage = next(
                (stage for stage in preferred_stages if stage in stages),
                next(iter(stages), None),
            )
            ranking = stages.get(selected_stage, [])[:depth] if selected_stage else []
            sources[run_name] = ranking
            candidates.extend(ranking)
        pooled_queries.append(
            {
                "query_id": query_id,
                "query_type": row["query_type"],
                "query": row.get("query"),
                "reference_image_id": row.get("reference_image_id"),
                "candidate_ids": list(dict.fromkeys(candidates)),
                "labels": {},
                "annotation_status": "pending",
            }
        )
        audit[query_id] = sources
    return {
        "schema_version": 1,
        "blind": True,
        "pool_depth_per_run": depth,
        "queries": pooled_queries,
        "_audit_do_not_show_annotator": audit,
    }


def apply_pool_annotations(
    suite: Mapping[str, Any],
    pool: Mapping[str, Any],
) -> dict[str, Any]:
    """Create completed qrels only when every pooled candidate was judged."""
    suite_rows = validate_suite(suite)
    pool_rows = _queries(pool, label="Annotation pool")
    pool_by_id = {str(row.get("query_id")): row for row in pool_rows}
    completed_rows: list[dict[str, Any]] = []
    for source in suite_rows:
        query_id = str(source["query_id"])
        annotation = pool_by_id.get(query_id)
        if annotation is None:
            raise BenchmarkValidationError(f"Annotation pool misses {query_id}")
        candidates = [str(item) for item in annotation.get("candidate_ids", [])]
        labels = annotation.get("labels")
        if not isinstance(labels, dict):
            raise BenchmarkValidationError(f"{query_id}: labels must be an object")
        missing = set(candidates) - {str(item) for item in labels}
        unexpected = {str(item) for item in labels} - set(candidates)
        if missing or unexpected:
            raise BenchmarkValidationError(
                f"{query_id}: annotate exactly every candidate "
                f"(missing={len(missing)}, unexpected={len(unexpected)})"
            )
        normalized: dict[str, int] = {}
        for photo_id, grade in labels.items():
            if grade not in {0, 1, 2}:
                raise BenchmarkValidationError(
                    f"{query_id}/{photo_id}: grade must be 0, 1, or 2"
                )
            if grade > 0:
                normalized[str(photo_id)] = int(grade)
        row = dict(source)
        if row["query_type"] == "image" and annotation.get("reference_image_id"):
            row["reference_image_id"] = str(annotation["reference_image_id"])
        row["relevance"] = normalized
        row["annotation_status"] = "complete"
        completed_rows.append(row)
    return {**dict(suite), "queries": completed_rows}


def compare_runs(
    suite: Mapping[str, Any],
    named_runs: Mapping[str, Mapping[str, Any]],
    *,
    cutoffs: Sequence[int],
    final_stage: str = "final",
) -> dict[str, Any]:
    qrels = suite_qrels(suite, require_complete=True)
    query_ids = set(qrels)
    reports: dict[str, Any] = {}
    for name, payload in named_runs.items():
        run = validate_run(payload, suite_query_ids=query_ids)
        reports[name] = evaluate_retrieval_run(
            qrels,
            run,
            cutoffs=cutoffs,
            final_stage=final_stage,
        )
        reports[name]["resources"] = payload.get("resources", {})

    baseline_name = next(iter(reports), None)
    deltas: dict[str, Any] = {}
    if baseline_name:
        baseline = reports[baseline_name]["aggregate"]
        baseline_ranking = baseline["ranking"]
        baseline_set = baseline["final_variable_set"]
        for name, report in reports.items():
            aggregate = report["aggregate"]
            deltas[name] = {
                "average_precision": (
                    aggregate["ranking"].get("average_precision", 0.0)
                    - baseline_ranking.get("average_precision", 0.0)
                ),
                "ndcg_at_10": (
                    aggregate["ranking"].get("ndcg_at_10", 0.0)
                    - baseline_ranking.get("ndcg_at_10", 0.0)
                ),
                "variable_f1": (
                    aggregate["final_variable_set"].get("f1", 0.0)
                    - baseline_set.get("f1", 0.0)
                ),
            }
    return {
        "baseline": baseline_name,
        "cutoffs": list(cutoffs),
        "reports": reports,
        "deltas_vs_baseline": deltas,
    }
