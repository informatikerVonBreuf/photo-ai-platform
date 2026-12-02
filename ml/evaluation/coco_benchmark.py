"""Build the COCO val2017 retrieval benchmark (text -> image, FR + EN).

Ground truth comes from the *human* COCO captions, so no model output is used
as a label. For each sampled image we keep one human caption and derive:

- ``en_caption``: the human caption itself (standard COCO 1K protocol);
- ``fr_caption``: its French translation;
- ``fr_short``: a short French query (2-6 words) a user would type.

The French variants are produced once by an LLM, frozen in
``ml/evaluation/datasets/`` and reviewed by spot checks; they only rephrase
the human caption, so the relevant image stays the one it describes.

Document-side captions (what the system indexes) come from independent
captioners: BLIP (local, pre-computed) or Gemini (opt-in cloud). They are
never derived from the human captions.

COCO annotations: CC BY 4.0, https://cocodataset.org/#termsofuse.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

IMAGES_DIR = ROOT / "notebooks" / "data" / "images" / "val2017"
CAPTIONS_JSON = ROOT / "data" / "coco" / "captions_val2017.json"
BLIP_CAPTIONS = ROOT / "notebooks" / "data" / "artifacts" / "captions_blip.json"
DATASETS_DIR = ROOT / "ml" / "evaluation" / "datasets"
QUERY_SETS = ("en_caption", "fr_caption", "fr_short")

TRANSLATION_PROMPT = (
    "You prepare a French image-search benchmark. For each English photo "
    "caption, return:\n"
    "- fr_caption: a faithful, natural French translation (keep every "
    "object, count, colour and relation; add nothing);\n"
    "- fr_short: a short French search query of 2 to 6 words that a person "
    "would type to find this exact photo, keeping its most distinctive "
    "elements.\n"
    "Return a JSON array with one object per input, in the same order, "
    "each with keys id, fr_caption, fr_short."
)


def load_dotenv_value(name: str) -> str | None:
    value = os.environ.get(name)
    if value:
        return value
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return None
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].strip().strip("'\"") or None
    return None


def gemini_settings() -> tuple[str, str, list[str]]:
    key = load_dotenv_value("GEMINI_API_KEY") or load_dotenv_value("GOOGLE_API_KEY")
    if not key:
        raise SystemExit("Set GOOGLE_API_KEY (or GEMINI_API_KEY) to build French queries")
    bundle = ROOT / "infra" / "certs" / "ca-bundle.pem"
    if bundle.is_file() and not os.environ.get("SSL_CERT_FILE"):
        # Same TLS-inspection workaround as the containers (see README).
        os.environ["SSL_CERT_FILE"] = str(bundle)
    model = load_dotenv_value("GEMINI_MODEL") or "gemini-2.5-flash-lite"
    fallbacks = [
        name.strip()
        for name in (load_dotenv_value("GEMINI_FALLBACK_MODELS") or "").split(",")
        if name.strip()
    ]
    return key, model, fallbacks


def blip_captions_by_file() -> dict[str, str]:
    """BLIP captions were computed over the sorted file list without copies."""
    captions = json.loads(BLIP_CAPTIONS.read_text(encoding="utf-8"))
    files = sorted(
        path.name for path in IMAGES_DIR.glob("*.jpg") if " - Copie" not in path.stem
    )
    if len(files) != len(captions):
        raise SystemExit(f"BLIP captions ({len(captions)}) do not match images ({len(files)})")
    return dict(zip(files, captions, strict=True))


def sample_images(count: int, seed: int) -> tuple[list[dict[str, Any]], dict[int, list[str]]]:
    coco = json.loads(CAPTIONS_JSON.read_text(encoding="utf-8"))
    by_image: dict[int, list[str]] = {}
    for annotation in coco["annotations"]:
        by_image.setdefault(int(annotation["image_id"]), []).append(
            " ".join(str(annotation["caption"]).split())
        )
    images = sorted(
        (
            {"image_id": int(image["id"]), "file_name": image["file_name"]}
            for image in coco["images"]
            if (IMAGES_DIR / image["file_name"]).is_file()
        ),
        key=lambda item: item["image_id"],
    )
    rng = random.Random(seed)
    sampled = sorted(rng.sample(images, count), key=lambda item: item["image_id"])
    return sampled, by_image


async def translate_batch(
    client: Any, model_chain: list[str], key: str, rows: list[dict[str, str]]
) -> dict[str, dict[str, str]]:
    from backend.app.enrichment import post_generate_content

    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": TRANSLATION_PROMPT},
                    {"text": json.dumps(rows, ensure_ascii=False)},
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "id": {"type": "STRING"},
                        "fr_caption": {"type": "STRING"},
                        "fr_short": {"type": "STRING"},
                    },
                    "required": ["id", "fr_caption", "fr_short"],
                },
            },
        },
    }
    body, _ = await post_generate_content(
        base_url="https://generativelanguage.googleapis.com",
        api_key=key,
        models=model_chain,
        payload=payload,
        timeout_seconds=120,
        transport=None,
    )
    text = "".join(
        part.get("text", "")
        for part in body["candidates"][0]["content"]["parts"]
        if not part.get("thought")
    )
    return {str(item["id"]): item for item in json.loads(text)}


async def build_french_queries(
    captions: dict[str, str], *, batch_size: int = 40, concurrency: int = 4
) -> dict[str, dict[str, str]]:
    from backend.app.enrichment import model_chain

    key, model, fallbacks = gemini_settings()
    chain = model_chain(model, fallbacks)
    ids = list(captions)
    semaphore = asyncio.Semaphore(concurrency)
    results: dict[str, dict[str, str]] = {}

    async def run(chunk: list[str]) -> None:
        rows = [{"id": item, "caption": captions[item]} for item in chunk]
        async with semaphore:
            for attempt in range(4):
                try:
                    translated = await translate_batch(None, chain, key, rows)
                    missing = [item for item in chunk if item not in translated]
                    if missing:
                        raise ValueError(f"missing ids {missing[:3]}")
                    results.update({item: translated[item] for item in chunk})
                    print(f"translated {len(results)}/{len(ids)}")
                    return
                except Exception as exc:  # retried, then surfaced
                    print(f"batch retry {attempt + 1}: {exc}")
                    await asyncio.sleep(5 * (attempt + 1))
            raise RuntimeError("translation batch failed after retries")

    await asyncio.gather(
        *(run(ids[offset : offset + batch_size]) for offset in range(0, len(ids), batch_size))
    )
    return results


def clean_query(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().strip(".")


def build(count: int, seed: int, output: Path) -> dict[str, Any]:
    sampled, human = sample_images(count, seed)
    rng = random.Random(seed + 1)
    blip = blip_captions_by_file()
    chosen = {str(image["image_id"]): rng.choice(human[image["image_id"]]) for image in sampled}
    french = asyncio.run(build_french_queries(chosen))

    queries: list[dict[str, Any]] = []
    for image in sampled:
        image_id = str(image["image_id"])
        variants = {
            "en_caption": chosen[image_id],
            "fr_caption": french[image_id]["fr_caption"],
            "fr_short": french[image_id]["fr_short"],
        }
        for query_set, text in variants.items():
            queries.append(
                {
                    "query_id": f"{query_set}:{image_id}",
                    "query_set": query_set,
                    "text": clean_query(text),
                    "relevant": {image_id: 2},
                }
            )
    dataset = {
        "schema_version": 1,
        "name": f"coco-val2017-{count // 1000}k-fr-en",
        "seed": seed,
        "source": "COCO 2017 val captions (CC BY 4.0); French variants by LLM, frozen",
        "images": [
            {
                "image_id": str(image["image_id"]),
                "file_name": image["file_name"],
                "caption_blip": blip.get(image["file_name"], ""),
            }
            for image in sampled
        ],
        "queries": queries,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(dataset, ensure_ascii=False, indent=1), encoding="utf-8")
    return dataset


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the COCO FR/EN retrieval benchmark")
    parser.add_argument("--count", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--output", type=Path, default=DATASETS_DIR / "coco_val2017_1k.json")
    args = parser.parse_args()
    dataset = build(args.count, args.seed, args.output)
    print(f"Wrote {args.output} ({len(dataset['images'])} images, {len(dataset['queries'])} queries)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
