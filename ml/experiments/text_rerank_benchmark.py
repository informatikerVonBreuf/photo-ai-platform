"""Rerank a frozen retrieval run using local text evidence only."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from time import perf_counter
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml.evaluation.benchmark_contract import load_json, validate_run, validate_suite
from ml.evaluation.retrieval_metrics import latency_percentiles

MODEL_ID = "mmarco-mminilmv2-l12-h384-v1"
MODEL_REVISION = "1427fd652930e4ba29e8149678df786c240d8825"


def configure_offline_runtime(threads: int) -> None:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    os.environ.setdefault("OMP_NUM_THREADS", str(threads))
    os.environ.setdefault("MKL_NUM_THREADS", str(threads))


def load_evidence(path: Path) -> dict[str, str]:
    documents: dict[str, str] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSONL at {path}:{line_number}") from exc
            if row.get("status") != "ok" or not row.get("photo_id"):
                continue
            parts = [
                f"{document.get('kind', 'evidence')}: {str(document.get('text', '')).strip()}"
                for document in row.get("documents", [])
                if str(document.get("text", "")).strip()
            ]
            if parts:
                documents[str(row["photo_id"])] = "\n".join(parts)
    return documents


def sigmoid(value: float) -> float:
    if value >= 0:
        z = math.exp(-value)
        return 1.0 / (1.0 + z)
    z = math.exp(value)
    return z / (1.0 + z)


def rank_scored_candidates(
    candidates: list[str], logits: list[float]
) -> list[tuple[str, float]]:
    if len(candidates) != len(logits):
        raise ValueError("Candidate and score counts differ")
    rows = [
        (photo_id, sigmoid(float(score)), position)
        for position, (photo_id, score) in enumerate(zip(candidates, logits, strict=True))
    ]
    rows.sort(key=lambda item: (-item[1], item[2]))
    return [(photo_id, score) for photo_id, score, _ in rows]


def load_model(model_path: Path, threads: int) -> tuple[Any, Any, Any]:
    required = ("config.json", "model.safetensors", "tokenizer.json")
    missing = [name for name in required if not (model_path / name).is_file()]
    if missing:
        raise FileNotFoundError(
            f"Local reranker is incomplete in {model_path}: {', '.join(missing)}"
        )
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    torch.set_num_threads(max(1, threads))
    tokenizer = AutoTokenizer.from_pretrained(
        str(model_path.resolve()), local_files_only=True, use_fast=True
    )
    model = AutoModelForSequenceClassification.from_pretrained(
        str(model_path.resolve()), local_files_only=True
    ).to("cpu")
    return model.eval(), tokenizer, torch


def predict(
    query: str,
    documents: list[str],
    *,
    model: Any,
    tokenizer: Any,
    torch: Any,
    batch_size: int,
    max_tokens: int,
) -> list[float]:
    logits: list[float] = []
    for offset in range(0, len(documents), batch_size):
        batch = documents[offset : offset + batch_size]
        inputs = tokenizer(
            [query] * len(batch),
            batch,
            padding=True,
            truncation=True,
            max_length=max_tokens,
            return_tensors="pt",
        )
        with torch.inference_mode():
            output = model(**{key: value.to("cpu") for key, value in inputs.items()})
        logits.extend(output.logits.reshape(-1).cpu().float().tolist())
    return logits


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rerank RRF candidates with a pinned local multilingual cross-encoder."
    )
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--base-run", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument(
        "--model-path", type=Path, default=ROOT / "models/mmarco-mminilm"
    )
    parser.add_argument("--source-stage", default="rrf")
    parser.add_argument("--candidate-depth", type=int, default=50)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--max-tokens", type=int, default=512)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument(
        "--threshold",
        type=float,
        help="Calibrated probability threshold. Omit it to retain every reranked candidate.",
    )
    parser.add_argument("--output", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    configure_offline_runtime(args.threads)
    if args.candidate_depth < 1 or args.batch_size < 1:
        print("candidate-depth and batch-size must be positive", file=sys.stderr)
        return 2
    if args.threshold is not None and not 0 <= args.threshold <= 1:
        print("threshold must be between 0 and 1", file=sys.stderr)
        return 2

    try:
        suite = load_json(args.suite)
        queries = validate_suite(suite)
        query_ids = {str(row["query_id"]) for row in queries}
        base_payload = load_json(args.base_run)
        base_run = validate_run(base_payload, suite_query_ids=query_ids)
        evidence = load_evidence(args.evidence)
        load_started = perf_counter()
        model, tokenizer, torch = load_model(args.model_path, args.threads)
        model_load_seconds = perf_counter() - load_started
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        print(f"Text reranker preflight error: {exc}", file=sys.stderr)
        return 3

    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    scored_candidates = 0
    missing_evidence = 0
    for query in queries:
        query_id = str(query["query_id"])
        stages = dict(base_run.get(query_id, {}))
        if query["query_type"] != "text":
            stages["text_judge"] = list(stages.get("final", []))
            rows.append({"query_id": query_id, "stages": stages})
            continue
        source = list(stages.get(args.source_stage, stages.get("final", [])))[
            : args.candidate_depth
        ]
        available = [photo_id for photo_id in source if photo_id in evidence]
        unavailable = [photo_id for photo_id in source if photo_id not in evidence]
        missing_evidence += len(unavailable)
        started = perf_counter()
        logits = (
            predict(
                str(query["query"]),
                [evidence[photo_id] for photo_id in available],
                model=model,
                tokenizer=tokenizer,
                torch=torch,
                batch_size=args.batch_size,
                max_tokens=args.max_tokens,
            )
            if available
            else []
        )
        scored = rank_scored_candidates(available, logits)
        latencies.append((perf_counter() - started) * 1000)
        scored_candidates += len(scored)
        ranked = [photo_id for photo_id, _ in scored] + unavailable
        selected = (
            [photo_id for photo_id, score in scored if score >= args.threshold]
            if args.threshold is not None
            else ranked
        )
        stages["text_judge"] = ranked
        stages["final"] = selected
        rows.append(
            {
                "query_id": query_id,
                "stages": stages,
                "judge_scores": {photo_id: round(score, 6) for photo_id, score in scored},
            }
        )

    output = {
        "schema_version": 1,
        "experiment": "hybrid_text_judge",
        "resources": {
            "model": {"id": MODEL_ID, "revision": MODEL_REVISION},
            "model_load_seconds": round(model_load_seconds, 3),
            "query_latency": latency_percentiles(latencies),
            "candidate_depth": args.candidate_depth,
            "scored_candidates": scored_candidates,
            "missing_evidence": missing_evidence,
            "threshold": args.threshold,
            "threshold_policy": (
                "calibration_split_only" if args.threshold is not None else "disabled"
            ),
        },
        "queries": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"Run: {args.output}")
    print(json.dumps(output["resources"], indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
