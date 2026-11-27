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
    apply_pool_annotations,
    load_json,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate a completed blind pool and create benchmark qrels."
    )
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--pool", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        completed = apply_pool_annotations(load_json(args.suite), load_json(args.pool))
    except (OSError, BenchmarkValidationError) as exc:
        print(f"Annotation validation error: {exc}", file=sys.stderr)
        return 3
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(completed, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Completed benchmark suite: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
