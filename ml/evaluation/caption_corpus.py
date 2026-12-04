"""Caption the benchmark images with a document-side captioner.

Providers:
- ``gemini``: the production opt-in enrichment client (same prompt, same
  EXIF-free downscaling, same model fallback chain);
- ``ollama:<model>``: a local vision model served by Ollama, e.g.
  ``ollama:qwen3-vl:2b`` or ``ollama:gemma4:e2b``.

Output is JSONL, one line per image, and the run resumes where it stopped:
``data/eval_cache/<dataset>/captions_<provider>.jsonl``.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml.evaluation.coco_benchmark import IMAGES_DIR, gemini_settings  # noqa: E402

CACHE_ROOT = ROOT / "data" / "eval_cache"
OLLAMA_URL = "http://127.0.0.1:11434"
LOCAL_CAPTION_PROMPT = (
    "Describe this photo for a search index in one factual English sentence "
    "(at most 35 words): main subjects, actions, setting, colours, counts. "
    "Then on a new line write 'Tags:' followed by 8 to 15 lowercase keywords "
    "separated by commas. Do not guess identities."
)


def cache_file(dataset: Path, provider: str) -> Path:
    safe = provider.replace(":", "_").replace("/", "_")
    return CACHE_ROOT / dataset.stem / f"captions_{safe}.jsonl"


def load_done(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return {row["image_id"]: row for row in rows}


async def caption_gemini(images: list[dict[str, Any]], out: Path, concurrency: int) -> None:
    from backend.app.enrichment import EnrichmentBlockedError, GeminiEnrichmentClient

    key, model, fallbacks = gemini_settings()
    client = GeminiEnrichmentClient(
        api_key=key, model=model, fallback_models=fallbacks, timeout_seconds=90
    )
    semaphore = asyncio.Semaphore(concurrency)
    lock = asyncio.Lock()

    async def one(image: dict[str, Any]) -> None:
        content = (IMAGES_DIR / image["file_name"]).read_bytes()
        async with semaphore:
            started = time.perf_counter()
            for attempt in range(5):
                try:
                    result = await client.describe(content, "image/jpeg")
                    row = {
                        "image_id": image["image_id"],
                        "caption_en": result.caption_en,
                        "caption_fr": result.caption_fr,
                        "tags": result.tags,
                        "model": result.model,
                        "usage": result.usage,
                        "seconds": round(time.perf_counter() - started, 3),
                    }
                    break
                except EnrichmentBlockedError as exc:
                    row = {"image_id": image["image_id"], "blocked": exc.reason}
                    break
                except Exception as exc:
                    print(f"{image['image_id']} retry {attempt + 1}: {exc}")
                    await asyncio.sleep(10 * (attempt + 1))
            else:
                return
        async with lock:
            with out.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    await asyncio.gather(*(one(image) for image in images))


def caption_ollama(images: list[dict[str, Any]], out: Path, model: str) -> None:
    import httpx

    from backend.app.enrichment import prepare_image_for_provider

    with httpx.Client(timeout=600) as client:
        for index, image in enumerate(images, start=1):
            content = (IMAGES_DIR / image["file_name"]).read_bytes()
            jpeg, _ = prepare_image_for_provider(content, max_side=768)
            started = time.perf_counter()
            response = client.post(
                f"{OLLAMA_URL}/api/chat",
                json={
                    "model": model,
                    "stream": False,
                    "think": False,
                    "keep_alive": "30m",
                    "options": {"temperature": 0.1, "num_predict": 160},
                    "messages": [
                        {
                            "role": "user",
                            "content": LOCAL_CAPTION_PROMPT,
                            "images": [base64.b64encode(jpeg).decode("ascii")],
                        }
                    ],
                },
            )
            response.raise_for_status()
            body = response.json()
            text = body["message"]["content"].strip()
            caption, _, tags = text.partition("Tags:")
            row = {
                "image_id": image["image_id"],
                "caption_en": " ".join(caption.split()),
                "caption_fr": "",
                "tags": [tag.strip().lower() for tag in tags.split(",") if tag.strip()],
                "model": model,
                "seconds": round(time.perf_counter() - started, 3),
                "eval_tokens": body.get("eval_count"),
            }
            with out.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(f"{index}/{len(images)} {row['seconds']} s")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--provider", required=True, help="gemini | ollama:<model>")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args()

    dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
    out = cache_file(args.dataset, args.provider)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = load_done(out)
    images = [image for image in dataset["images"] if image["image_id"] not in done]
    if args.limit is not None:
        images = images[: max(0, args.limit - len(done))]
    print(f"{len(done)} cached, {len(images)} to caption -> {out}")
    if args.provider == "gemini":
        asyncio.run(caption_gemini(images, out, args.concurrency))
    elif args.provider.startswith("ollama:"):
        caption_ollama(images, out, args.provider.split(":", 1)[1])
    else:
        raise SystemExit(f"Unknown provider {args.provider}")
    print(f"done: {len(load_done(out))} captions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
