"""Live check of the Gemini enrichment contract, outside Docker.

Reads the key from the GEMINI_API_KEY environment variable (never from the
command line, so it does not land in shell history).

    $env:GEMINI_API_KEY = "..."
    python scripts/smoke_gemini_enrichment.py --list-models
    python scripts/smoke_gemini_enrichment.py --model gemini-2.5-flash-lite --limit 3
    python scripts/smoke_gemini_enrichment.py --judge "un chien sur une plage" --limit 6
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from time import perf_counter

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.cloud_vlm import GeminiVlmJudgeClient  # noqa: E402
from backend.app.enrichment import GeminiEnrichmentClient  # noqa: E402
from backend.app.vlm import VlmCandidate  # noqa: E402

DEFAULT_IMAGES = ROOT / "notebooks" / "data" / "images" / "val2017"
BASE_URL = "https://generativelanguage.googleapis.com"


def list_models(api_key: str) -> None:
    response = httpx.get(
        f"{BASE_URL}/v1beta/models",
        headers={"x-goog-api-key": api_key},
        params={"pageSize": 200},
        timeout=30,
    )
    response.raise_for_status()
    for model in response.json().get("models", []):
        methods = model.get("supportedGenerationMethods", [])
        if "generateContent" in methods and "flash" in model.get("name", ""):
            print(model["name"].removeprefix("models/"), "-", model.get("displayName", ""))


async def describe_images(api_key: str, model: str, images: list[Path]) -> None:
    client = GeminiEnrichmentClient(api_key=api_key, model=model, base_url=BASE_URL)
    total_tokens = 0
    for path in images:
        started = perf_counter()
        result = await client.describe(path.read_bytes(), "image/jpeg")
        elapsed = perf_counter() - started
        total_tokens += result.usage.get("total_tokens", 0)
        print(f"\n== {path.name} ({elapsed:.1f}s, model={result.model})")
        print(json.dumps(
            {"caption": result.ai_caption, "tags": result.tags, "usage": result.usage},
            ensure_ascii=False,
            indent=2,
        ))
    print(f"\n{len(images)} image(s), {total_tokens} tokens au total")


async def judge_images(api_key: str, model: str, query: str, images: list[Path]) -> None:
    judge = GeminiVlmJudgeClient(api_key=api_key, model=model, base_url=BASE_URL)
    batch = [
        VlmCandidate(f"candidate_{index}", path.read_bytes(), "image/jpeg", "")
        for index, path in enumerate(images, start=1)
    ]
    started = perf_counter()
    judgements = await judge.judge_candidates(query=query, candidates=batch)
    elapsed = perf_counter() - started
    by_id = {item.candidate_id: item for item in judgements}
    print(f"Requete: {query!r} - {len(batch)} images en {elapsed:.1f}s (un seul lot)")
    for candidate, path in zip(batch, images, strict=True):
        item = by_id.get(candidate.candidate_id)
        if item is None:
            print(f"  {path.name}: AUCUN JUGEMENT")
            continue
        verdict = "OUI" if item.relevant else "non"
        print(f"  {path.name}: {verdict} ({item.confidence:.2f}) {item.reason}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default=os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite"))
    parser.add_argument("--images-dir", type=Path, default=DEFAULT_IMAGES)
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--list-models", action="store_true")
    parser.add_argument("--judge", metavar="QUERY", help="tester le juge de recherche")
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        print("GEMINI_API_KEY n'est pas defini.", file=sys.stderr)
        return 2
    if args.list_models:
        list_models(api_key)
        return 0

    images = sorted(
        path for path in args.images_dir.glob("*.jpg") if " - Copie" not in path.stem
    )[: args.limit]
    if not images:
        print(f"Aucune image dans {args.images_dir}", file=sys.stderr)
        return 2
    if args.judge:
        asyncio.run(judge_images(api_key, args.model, args.judge, images))
    else:
        asyncio.run(describe_images(api_key, args.model, images))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
