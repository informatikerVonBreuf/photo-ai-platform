from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml.evaluation.benchmark_contract import (
    BenchmarkValidationError,
    build_blind_pool,
    load_json,
)


def named_paths(values: list[str]) -> dict[str, Path]:
    parsed: dict[str, Path] = {}
    for value in values:
        name, separator, raw_path = value.partition("=")
        if not separator or not name.strip() or not raw_path.strip():
            raise BenchmarkValidationError(
                f"Invalid --run {value!r}; expected NAME=PATH"
            )
        if name in parsed:
            raise BenchmarkValidationError(f"Duplicate run name: {name}")
        parsed[name] = Path(raw_path)
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build a blind human-annotation pool from model runs."
    )
    parser.add_argument(
        "--suite",
        type=Path,
        default=ROOT / "ml/evaluation/product_benchmark_suite.json",
    )
    parser.add_argument("--run", action="append", default=[], metavar="NAME=PATH")
    parser.add_argument("--depth", type=int, default=50)
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "ml/evaluation/local/annotation_pool.json",
    )
    args = parser.parse_args()

    try:
        suite = load_json(args.suite)
        paths = named_paths(args.run)
        runs = {name: load_json(path) for name, path in paths.items()}
        if not runs:
            raise BenchmarkValidationError(
                "No runs supplied. Generate A/B/C candidate runs, then pass "
                "--run baseline=... --run siglip2=... --run hybrid=..."
            )
        pool = build_blind_pool(suite, runs, depth=args.depth)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(pool, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except BenchmarkValidationError as exc:
        print(f"Benchmark preparation error: {exc}", file=sys.stderr)
        return 2

    candidate_count = sum(len(row["candidate_ids"]) for row in pool["queries"])
    print(f"Annotation pool: {args.output}")
    print(f"Queries: {len(pool['queries'])}; query-image pairs: {candidate_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
