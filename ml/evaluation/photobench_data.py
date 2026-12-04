"""PhotoBench (KDD 2026) loader: real personal albums with time, GPS and faces.

PhotoBench-Protected ships pre-computed features instead of raw photos:
SigLIP 2 base/16-224 image vectors (bit-identical to ours, cosine 0.9999 on
the sample images), GPT-4o caption vectors, capture time + GPS rounded to
~10 m, and anonymised face ids. Validation queries (100 per album, 300 in
total) carry exhaustive ground truth, including zero-ground-truth queries
that test abstention.

Licence: CC BY-NC 4.0 (https://huggingface.co/datasets/SorrowTea/PhotoBench).
Data stays under ``data/external/photobench`` (gitignored); French query
translations are cached under ``data/eval_cache/photobench`` and not
committed, so no derived dataset is redistributed.

Download: ``python scripts/download_photobench.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DATA_DIR = ROOT / "data" / "external" / "photobench"
CACHE_DIR = ROOT / "data" / "eval_cache" / "photobench"
ALBUMS = ("1", "2", "3")
IMAGE_MODEL = "siglip2-base-patch16-224"
CAPTION_MODEL = "Qwen3-Embedding-0.6B"
STRATA = ("V", "M", "F", "VM", "VF", "MF", "VMF")

TRANSLATION_PROMPT = (
    "You prepare a French benchmark for a personal photo search app. "
    "Translate each English query into what a French-speaking user would "
    "type in their own photo gallery. Rules:\n"
    "- keep the exact meaning: same objects, places, dates, people, "
    "counts; add nothing, drop nothing;\n"
    "- keep personal names and nicknames unchanged (Xiaotong, Hao, Ming);\n"
    "- keep romanised place names, except when French usage has its own "
    "name (Pékin, Nankin, Canton, Séoul, Corée, Thaïlande, Viêt Nam);\n"
    "- render me/my naturally (moi, mes photos); keep the same brevity "
    "and style as the original (fragments stay fragments).\n"
    "Return a JSON array with one object per input: {id, fr}."
)


@dataclass
class Album:
    album_id: str
    filenames: list[str]
    image_vectors: np.ndarray  # (n, 768), unit norm, SigLIP 2
    caption_vectors: np.ndarray  # (n, 1024), Qwen3-Embedding-0.6B
    metadata: dict[str, dict[str, Any]]  # filename -> latitude, longitude, time
    faces: dict[str, list[str]]  # filename -> face ids
    face_names: dict[str, list[str]]  # face id -> nicknames
    queries: list[dict[str, Any]] = field(default_factory=list)

    @property
    def index(self) -> dict[str, int]:
        return {name: row for row, name in enumerate(self.filenames)}

    def taken_at(self, filename: str) -> datetime | None:
        value = self.metadata.get(filename, {}).get("time")
        return datetime.fromisoformat(value) if value else None


def read_faiss_flat(path: Path) -> np.ndarray:
    """Read a faiss IndexFlat without the faiss dependency."""
    raw = path.read_bytes()
    if raw[:4] not in (b"IxFI", b"IxF2"):
        raise ValueError(f"{path} is not a flat faiss index")
    dim = struct.unpack("<i", raw[4:8])[0]
    total = struct.unpack("<q", raw[8:16])[0]
    matrix = np.frombuffer(raw[-total * dim * 4 :], dtype="<f4").reshape(total, dim)
    return matrix.astype(np.float32)


def _feature(album_dir: Path, kind: str, model: str) -> tuple[list[str], np.ndarray]:
    base = album_dir / "images" / kind / model
    names = json.loads((base / "metadata.json").read_text(encoding="utf-8"))["filenames"]
    matrix = read_faiss_flat(base / "index.faiss")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return names, matrix / norms


def load_album(album_id: str, data_dir: Path = DATA_DIR) -> Album:
    album_dir = data_dir / f"album{album_id}"
    names, images = _feature(album_dir, "embeddings", IMAGE_MODEL)
    caption_names, captions = _feature(album_dir, "captions/en", CAPTION_MODEL)
    order = {name: row for row, name in enumerate(caption_names)}
    aligned = np.zeros((len(names), captions.shape[1]), dtype=np.float32)
    for row, name in enumerate(names):
        if name in order:
            aligned[row] = captions[order[name]]
    face_info = json.loads(
        (album_dir / "images" / "faceid" / "face_info_en.json").read_text(encoding="utf-8")
    )
    raw_queries = json.loads((album_dir / "validation_gt.json").read_text(encoding="utf-8"))
    queries = []
    for position, query in enumerate(raw_queries):
        queries.append(
            {
                "query_id": f"a{album_id}:{position:03d}",
                "album_id": album_id,
                "en": query["query_en"].strip(),
                "relevant": sorted(set(query["ground_truth"])),
                "source": query.get("Source") or "",
                "dimensions": {
                    key: query.get(key)
                    for key in ("Location", "Time", "Person", "Object", "Concept", "Genre")
                },
            }
        )
    return Album(
        album_id=album_id,
        filenames=names,
        image_vectors=images,
        caption_vectors=aligned,
        metadata=json.loads(
            (album_dir / "images" / "metadata" / "metadata.json").read_text(encoding="utf-8")
        ),
        faces=face_info.get("image_to_face_ids", {}),
        face_names=face_info.get("face_id_to_nicknames", {}),
        queries=queries,
    )


def load_albums(data_dir: Path = DATA_DIR, *, with_french: bool = True) -> list[Album]:
    albums = [load_album(album_id, data_dir) for album_id in ALBUMS]
    if with_french:
        french = load_french()
        for album in albums:
            for query in album.queries:
                query["fr"] = french.get(query["query_id"], "")
    return albums


# ------------------------------------------------------------- French queries

FRENCH_PATH = CACHE_DIR / "queries_fr.json"


def load_french() -> dict[str, str]:
    if not FRENCH_PATH.is_file():
        return {}
    return json.loads(FRENCH_PATH.read_text(encoding="utf-8"))["queries"]


async def _translate_batch(chain: list[str], key: str, rows: list[dict[str, str]]) -> dict:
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
                    "properties": {"id": {"type": "STRING"}, "fr": {"type": "STRING"}},
                    "required": ["id", "fr"],
                },
            },
        },
    }
    body, model = await post_generate_content(
        base_url="https://generativelanguage.googleapis.com",
        api_key=key,
        models=chain,
        payload=payload,
        timeout_seconds=120,
        transport=None,
    )
    text = "".join(
        part.get("text", "")
        for part in body["candidates"][0]["content"]["parts"]
        if not part.get("thought")
    )
    return {str(item["id"]): item["fr"].strip() for item in json.loads(text)}, model


async def translate_queries(albums: list[Album], batch_size: int = 50) -> dict[str, Any]:
    """Text-only call: the photos themselves are never sent."""
    from backend.app.enrichment import model_chain
    from ml.evaluation.coco_benchmark import gemini_settings

    key, model, fallbacks = gemini_settings()
    chain = model_chain(model, fallbacks)
    rows = [{"id": q["query_id"], "en": q["en"]} for album in albums for q in album.queries]
    results: dict[str, str] = {}
    used: set[str] = set()
    for offset in range(0, len(rows), batch_size):
        chunk = rows[offset : offset + batch_size]
        for attempt in range(4):
            try:
                translated, used_model = await _translate_batch(chain, key, chunk)
                missing = [row["id"] for row in chunk if not translated.get(row["id"])]
                if missing:
                    raise ValueError(f"missing ids {missing[:3]}")
                results.update(translated)
                used.add(used_model)
                print(f"translated {len(results)}/{len(rows)}")
                break
            except Exception as exc:  # retried, then surfaced
                print(f"batch retry {attempt + 1}: {exc}")
                await asyncio.sleep(5 * (attempt + 1))
        else:
            raise RuntimeError("translation failed after retries")
    payload = {
        "source": "PhotoBench validation (CC BY-NC 4.0), query_en translated by LLM",
        "models": sorted(used),
        "prompt_sha256": hashlib.sha256(TRANSLATION_PROMPT.encode()).hexdigest(),
        "queries": results,
    }
    FRENCH_PATH.parent.mkdir(parents=True, exist_ok=True)
    FRENCH_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return payload


def main() -> int:
    albums = load_albums(with_french=False)
    for album in albums:
        zero = sum(1 for query in album.queries if not query["relevant"])
        print(
            f"album {album.album_id}: {len(album.filenames)} photos, "
            f"{len(album.queries)} queries ({zero} without answer)"
        )
    if "--translate" in sys.argv:
        asyncio.run(translate_queries(albums))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
