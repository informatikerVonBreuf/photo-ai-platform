"""Download the PhotoBench features used by ml/evaluation/photobench.py.

PhotoBench (KDD 2026, arXiv 2603.01493) is built from three real personal
albums. Only pre-computed features are fetched (~26 MB): SigLIP 2 image
vectors, caption vectors, capture time + GPS, face ids and the validation
queries with ground truth. Raw photos are not needed.

Licence: CC BY-NC 4.0. The files stay under data/ (gitignored) and are not
redistributed by this repository.

    python scripts/download_photobench.py
"""

from __future__ import annotations

import argparse
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTECTED = "https://huggingface.co/datasets/SorrowTea/PhotoBench-Protected/resolve/main"
FULL = "https://huggingface.co/datasets/SorrowTea/PhotoBench/resolve/main"
FEATURES = (
    "images/embeddings/siglip2-base-patch16-224/index.faiss",
    "images/embeddings/siglip2-base-patch16-224/metadata.json",
    "images/captions/en/Qwen3-Embedding-0.6B/index.faiss",
    "images/captions/en/Qwen3-Embedding-0.6B/metadata.json",
    "images/metadata/metadata.json",
    "images/faceid/face_info_en.json",
    "query.json",
)


def fetch(url: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "multipix-benchmark/1.0"})
    with urllib.request.urlopen(request, timeout=300) as response:
        target.write_bytes(response.read())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target", type=Path, default=ROOT / "data" / "external" / "photobench")
    args = parser.parse_args()
    for album in ("1", "2", "3"):
        base = args.target / f"album{album}"
        for path in FEATURES:
            print(f"album{album}/{path}")
            fetch(f"{PROTECTED}/protected/album{album}/{path}", base / path)
        fetch(f"{FULL}/data/validation/album{album}_validation.json", base / "validation_gt.json")
    print(f"done: {args.target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
