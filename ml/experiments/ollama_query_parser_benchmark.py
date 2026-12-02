"""Evaluate a local Ollama model as a structured query parser."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from time import perf_counter
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import contextlib

from ml.evaluation.benchmark_contract import load_json, validate_suite
from ml.evaluation.retrieval_metrics import latency_percentiles

QUERY_SCHEMA = {
    "type": "object",
    "properties": {
        "semantic_query": {"type": "string"},
        "keywords": {"type": "array", "items": {"type": "string"}},
        "filters": {
            "type": "object",
            "properties": {
                "person": {"type": ["string", "null"]},
                "location": {"type": ["string", "null"]},
                "date_from": {"type": ["string", "null"]},
                "date_to": {"type": ["string", "null"]},
                "album": {"type": ["string", "null"]},
                "month": {"type": ["integer", "null"]},
                "focal_length_mm": {"type": ["integer", "null"]},
                "rating": {"type": ["integer", "null"]},
                "orientation": {"type": ["string", "null"]},
                "camera": {"type": ["string", "null"]},
                "format": {"type": ["string", "null"]},
                "shooting": {"type": ["string", "null"]},
                "edited": {"type": ["boolean", "null"]},
                "time_before": {"type": ["string", "null"]},
                "import_period": {"type": ["string", "null"]},
            },
            "required": [
                "person", "location", "date_from", "date_to", "album", "month",
                "focal_length_mm", "rating", "orientation", "camera", "format",
                "shooting", "edited", "time_before", "import_period"
            ],
        },
        "subjects": {"type": "array", "items": {"type": "string"}},
        "actions": {"type": "array", "items": {"type": "string"}},
        "objects": {"type": "array", "items": {"type": "string"}},
        "relations": {"type": "array", "items": {"type": "string"}},
        "negations": {"type": "array", "items": {"type": "string"}},
        "counts": {"type": "array", "items": {"type": "integer"}},
    },
    "required": [
        "semantic_query",
        "keywords",
        "filters",
        "subjects",
        "actions",
        "objects",
        "relations",
        "negations",
        "counts",
    ],
}

SYSTEM_PROMPT = """You parse photo-library search requests. Return only JSON matching the schema.
Preserve every visible constraint, including counts, negations, relations, dates, people and places.
Do not infer camera settings or metadata. Every filter not explicit in the request must be null.
Negations must contain the excluded concept (for example people), not the word no or non.
Counts must contain only quantities explicitly written by the user.
Keep semantic_query as a natural multilingual visual description."""


def normalized_tokens(value: Any) -> set[str]:
    text = unicodedata.normalize("NFKD", str(value)).casefold()
    text = "".join(character for character in text if not unicodedata.combining(character))
    return set(re.findall(r"[a-z0-9]+", text))


def parser_diagnostics(expected: dict[str, Any], parsed: dict[str, Any]) -> dict[str, Any]:
    searchable = normalized_tokens(json.dumps(parsed, ensure_ascii=False))
    required = list(expected.get("required_concepts", []))
    required_hits = [
        concept
        for concept in required
        if normalized_tokens(concept) <= searchable
    ]
    negation_tokens = normalized_tokens(parsed.get("negations", []))
    forbidden = list(expected.get("forbidden_concepts", []))
    forbidden_hits = [
        concept
        for concept in forbidden
        if normalized_tokens(concept) <= negation_tokens
    ]
    filters = expected.get("metadata_filters", {})
    parsed_filters = parsed.get("filters", {})
    filter_checks = {
        key: (
            parsed_filters.get(key) is None
            if key not in filters
            else normalized_tokens(parsed_filters.get(key)) == normalized_tokens(filters[key])
        )
        for key in QUERY_SCHEMA["properties"]["filters"]["required"]
    }
    false_positive_filters = [
        key for key in filter_checks if key not in filters and parsed_filters.get(key) is not None
    ]
    return {
        "required_concept_recall": len(required_hits) / len(required) if required else 1.0,
        "required_concepts_found": required_hits,
        "negation_recall": len(forbidden_hits) / len(forbidden) if forbidden else 1.0,
        "forbidden_concepts_in_negations": forbidden_hits,
        "metadata_filter_accuracy": (
            sum(filter_checks.values()) / len(filter_checks) if filter_checks else 1.0
        ),
        "metadata_filter_checks": filter_checks,
        "false_positive_filters": false_positive_filters,
    }


def get_json(url: str, timeout: float) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        value = json.loads(response.read().decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Ollama returned a non-object response")
    return value


def post_json(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        value = json.loads(response.read().decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Ollama returned a non-object response")
    return value


def parse_query(
    base_url: str,
    model: str,
    query: str,
    timeout: float,
    keep_alive: str,
) -> dict[str, Any]:
    response = post_json(
        f"{base_url.rstrip('/')}/api/chat",
        {
            "model": model,
            "stream": False,
            "think": False,
            "format": QUERY_SCHEMA,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": query},
            ],
            "options": {"temperature": 0},
            "keep_alive": keep_alive,
        },
        timeout,
    )
    content = response.get("message", {}).get("content")
    parsed = json.loads(content)
    missing = [field for field in QUERY_SCHEMA["required"] if field not in parsed]
    if missing:
        raise ValueError(f"Structured response misses: {', '.join(missing)}")
    return parsed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchmark local structured query parsing.")
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--model", default="qwen3:1.7b")
    parser.add_argument("--base-url", default="http://127.0.0.1:11434")
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--keep-alive", default="5m")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--query-id", action="append")
    parser.add_argument("--output", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        queries = [
            row
            for row in validate_suite(load_json(args.suite))
            if row["query_type"] == "text"
        ]
        if args.query_id:
            selected_ids = set(args.query_id)
            queries = [row for row in queries if row["query_id"] in selected_ids]
            missing_ids = selected_ids - {str(row["query_id"]) for row in queries}
            if missing_ids:
                raise ValueError(f"Unknown text query ids: {', '.join(sorted(missing_ids))}")
        if args.limit is not None:
            queries = queries[: args.limit]
        tags = get_json(f"{args.base_url.rstrip('/')}/api/tags", 5)
        available = {row.get("name") for row in tags.get("models", [])}
        if args.model not in available:
            raise ValueError(
                f"Ollama model {args.model!r} is not installed. Run: ollama pull {args.model}"
            )
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
        print(f"Query parser preflight error: {exc}", file=sys.stderr)
        return 3

    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    successes = 0
    for index, row in enumerate(queries, start=1):
        started = perf_counter()
        result: dict[str, Any] = {"query_id": row["query_id"], "query": row["query"]}
        try:
            result["parsed"] = parse_query(
                args.base_url,
                args.model,
                str(row["query"]),
                args.timeout,
                args.keep_alive,
            )
            result["diagnostics"] = parser_diagnostics(row, result["parsed"])
            result["status"] = "ok"
            successes += 1
        except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
            result["status"] = "error"
            result["error"] = f"{exc.__class__.__name__}: {exc}"
        result["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
        latencies.append(result["elapsed_ms"])
        rows.append(result)
        print(f"[{index}/{len(queries)}] {row['query_id']}: {result['status']}")

    successful_diagnostics = [
        row["diagnostics"] for row in rows if row.get("status") == "ok"
    ]
    semantic_metrics = {
        metric: (
            sum(float(row[metric]) for row in successful_diagnostics)
            / len(successful_diagnostics)
            if successful_diagnostics
            else 0.0
        )
        for metric in (
            "required_concept_recall",
            "negation_recall",
            "metadata_filter_accuracy",
        )
    }
    output = {
        "schema_version": 1,
        "model": args.model,
        "structured_output_success_rate": successes / len(rows) if rows else 0.0,
        "query_latency": latency_percentiles(latencies),
        "semantic_metrics": semantic_metrics,
        "queries": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {key: value for key, value in output.items() if key != "queries"},
            indent=2,
        )
    )
    with contextlib.suppress(OSError, ValueError, urllib.error.URLError, json.JSONDecodeError):
        post_json(
            f"{args.base_url.rstrip('/')}/api/generate",
            {"model": args.model, "keep_alive": 0},
            30,
        )
    return 0 if successes == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
