"""Download the public COCO 2017 validation set used by notebooks and benchmarks.

Images are no longer versioned in Git (about 800 MB). This script restores:

- notebooks/data/images/val2017/*.jpg  (5 000 images)
- data/coco/captions_val2017.json      (5 human captions per image)
- data/coco/instances_val2017.json     (object categories, used for analysis)

Usage:
    python scripts/download_coco_val2017.py            # images + annotations
    python scripts/download_coco_val2017.py --annotations-only

COCO is distributed under CC BY 4.0 (annotations) and the Flickr terms of use
(images); see https://cocodataset.org/#termsofuse.
"""

from __future__ import annotations

import argparse
import shutil
import ssl
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGES_DIR = ROOT / "notebooks" / "data" / "images"
ANNOTATIONS_DIR = ROOT / "data" / "coco"
IMAGES_URL = "http://images.cocodataset.org/zips/val2017.zip"
ANNOTATIONS_URL = "http://images.cocodataset.org/annotations/annotations_trainval2017.zip"
ANNOTATION_MEMBERS = ("annotations/captions_val2017.json", "annotations/instances_val2017.json")


def download(url: str, destination: Path) -> Path:
    if destination.exists():
        print(f"Already downloaded: {destination}")
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".part")
    context = ssl.create_default_context()
    context.load_default_certs()
    print(f"Downloading {url}")
    with urllib.request.urlopen(url, context=context) as response, partial.open("wb") as out:
        shutil.copyfileobj(response, out, length=1 << 20)
    partial.rename(destination)
    return destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--annotations-only", action="store_true")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / "data" / "downloads")
    args = parser.parse_args()

    archive = download(ANNOTATIONS_URL, args.cache_dir / "annotations_trainval2017.zip")
    ANNOTATIONS_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        for member in ANNOTATION_MEMBERS:
            target = ANNOTATIONS_DIR / Path(member).name
            with bundle.open(member) as source, target.open("wb") as out:
                shutil.copyfileobj(source, out)
            print(f"Wrote {target.relative_to(ROOT)}")

    if args.annotations_only:
        return 0

    images_dir = IMAGES_DIR / "val2017"
    if images_dir.is_dir() and sum(1 for _ in images_dir.glob("*.jpg")) >= 5000:
        print(f"Images already present in {images_dir.relative_to(ROOT)}")
        return 0
    archive = download(IMAGES_URL, args.cache_dir / "val2017.zip")
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(IMAGES_DIR)
    print(f"Extracted images to {images_dir.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
