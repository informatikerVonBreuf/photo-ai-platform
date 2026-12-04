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
    compare_runs,
    load_json,
)
from scripts.prepare_benchmark_annotations import named_paths


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compare retrieval stacks against one frozen human qrels suite."
    )
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--run", action="append", required=True, metavar="NAME=PATH")
    parser.add_argument("--cutoffs", type=int, nargs="+", default=[1, 5, 10, 20, 50])
    parser.add_argument("--final-stage", default="final")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    try:
        suite = load_json(args.suite)
        paths = named_paths(args.run)
        runs = {name: load_json(path) for name, path in paths.items()}
        report = compare_runs(
            suite,
            runs,
            cutoffs=args.cutoffs,
            final_stage=args.final_stage,
        )
    except BenchmarkValidationError as exc:
        print(f"Benchmark comparison error: {exc}", file=sys.stderr)
        print(
            "Complete annotation_status and relevance for every query before "
            "comparing models.",
            file=sys.stderr,
        )
        return 2

    serialized = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized + "\n", encoding="utf-8")
        print(f"Comparison report: {args.output}")
    else:
        print(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
