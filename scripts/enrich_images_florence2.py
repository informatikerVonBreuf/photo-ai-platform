from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from time import perf_counter
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
COPY_SUFFIX_PATTERN = re.compile(r"\s+-\s+copie(?:\s+\(\d+\))?$", re.IGNORECASE)
DEFAULT_TASKS = (
    "<MORE_DETAILED_CAPTION>",
    "<OD>",
    "<DENSE_REGION_CAPTION>",
    "<OCR>",
)


def configure_offline_runtime() -> None:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
    os.environ.setdefault("DO_NOT_TRACK", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    os.environ.setdefault(
        "HF_MODULES_CACHE",
        str(ROOT / "ml/evaluation/local/hf_modules"),
    )
    os.environ.setdefault("OMP_NUM_THREADS", "4")
    os.environ.setdefault("MKL_NUM_THREADS", "4")


def current_rss_mib() -> float | None:
    try:
        import psutil

        return psutil.Process().memory_info().rss / (1024 * 1024)
    except ImportError:
        return None


def json_safe(value: Any) -> Any:
    if hasattr(value, "tolist"):
        return value.tolist()
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def task_value(parsed: dict[str, Any], task: str) -> Any:
    return parsed.get(task, parsed)


def useful_text(value: Any) -> str:
    text = str(value).strip()
    return "" if text.casefold() in {"", "-", "none", "n/a", "null"} else text


def is_named_copy(path: Path) -> bool:
    """Ignore Explorer-style copies so one image cannot appear twice in evidence."""
    return bool(COPY_SUFFIX_PATTERN.search(path.stem))


def region_documents(kind: str, value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    labels = value.get("labels") or []
    boxes = value.get("bboxes") or value.get("quad_boxes") or []
    documents = []
    for index, label in enumerate(labels):
        text = useful_text(label)
        if not text:
            continue
        document: dict[str, Any] = {"kind": kind, "text": text}
        if index < len(boxes):
            document["bbox"] = json_safe(boxes[index])
        documents.append(document)
    return documents


def build_visual_documents(outputs: dict[str, Any]) -> list[dict[str, Any]]:
    documents: list[dict[str, Any]] = []
    caption = outputs.get("more_detailed_caption")
    if isinstance(caption, str) and useful_text(caption):
        documents.append({"kind": "global_caption", "text": useful_text(caption)})

    documents.extend(region_documents("object", outputs.get("objects")))
    documents.extend(region_documents("region_caption", outputs.get("regions")))
    ocr = outputs.get("ocr")
    if isinstance(ocr, str) and useful_text(ocr):
        documents.append({"kind": "ocr", "text": useful_text(ocr)})
    elif isinstance(ocr, dict):
        documents.extend(region_documents("ocr", ocr))
    return documents


def completed_ids(output: Path) -> set[str]:
    if not output.is_file():
        return set()
    completed: set[str] = set()
    with output.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("status") == "ok" and row.get("photo_id"):
                completed.add(str(row["photo_id"]))
    return completed


def load_model(model_path: Path, threads: int) -> tuple[Any, Any, Any]:
    required = ["config.json", "model.safetensors", "preprocessor_config.json"]
    missing = [name for name in required if not (model_path / name).is_file()]
    if missing:
        raise FileNotFoundError(
            f"Florence-2 is incomplete in {model_path}: missing {', '.join(missing)}. "
            "Provision the pinned registry model before running enrichment."
        )

    import torch
    from transformers import AutoModelForCausalLM, AutoProcessor

    torch.set_num_threads(max(1, threads))
    processor = AutoProcessor.from_pretrained(
        str(model_path.resolve()),
        local_files_only=True,
        trust_remote_code=True,
    )
    model = AutoModelForCausalLM.from_pretrained(
        str(model_path.resolve()),
        local_files_only=True,
        trust_remote_code=True,
        torch_dtype=torch.float32,
    ).to("cpu")
    return model.eval(), processor, torch


def run_task(
    *,
    model: Any,
    processor: Any,
    torch: Any,
    image: Any,
    task: str,
    max_new_tokens: int,
) -> Any:
    inputs = processor(text=task, images=image, return_tensors="pt")
    with torch.inference_mode():
        generated_ids = model.generate(
            input_ids=inputs["input_ids"],
            pixel_values=inputs["pixel_values"],
            max_new_tokens=max_new_tokens,
            num_beams=3,
            do_sample=False,
        )
    generated = processor.batch_decode(generated_ids, skip_special_tokens=False)[0]
    parsed = processor.post_process_generation(
        generated,
        task=task,
        image_size=image.size,
    )
    return json_safe(task_value(parsed, task))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate resumable structured visual evidence with local Florence-2."
    )
    parser.add_argument("--images-dir", type=Path, required=True)
    parser.add_argument(
        "--model-path",
        type=Path,
        default=ROOT / "models/florence2-base-ft",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "ml/evaluation/local/florence2_evidence.jsonl",
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--max-new-tokens", type=int, default=512)
    parser.add_argument("--task", action="append", choices=DEFAULT_TASKS)
    parser.add_argument("--overwrite", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    configure_offline_runtime()
    if not args.images_dir.is_dir():
        print(f"Image directory not found: {args.images_dir}", file=sys.stderr)
        return 2
    if args.overwrite:
        args.output.unlink(missing_ok=True)

    tasks = tuple(args.task or DEFAULT_TASKS)
    paths = sorted(
        path
        for path in args.images_dir.iterdir()
        if (
            path.is_file()
            and path.suffix.lower() in IMAGE_EXTENSIONS
            and not is_named_copy(path)
        )
    )
    if args.limit is not None:
        paths = paths[: args.limit]
    done = completed_ids(args.output)
    pending = [path for path in paths if path.stem not in done]
    if not pending:
        print("No pending image: the enrichment file is already complete.")
        return 0

    try:
        load_started = perf_counter()
        model, processor, torch = load_model(args.model_path, args.threads)
        load_seconds = perf_counter() - load_started
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        print(f"Florence-2 preflight error: {exc}", file=sys.stderr)
        return 3

    from PIL import Image, UnidentifiedImageError

    args.output.parent.mkdir(parents=True, exist_ok=True)
    task_keys = {
        "<MORE_DETAILED_CAPTION>": "more_detailed_caption",
        "<OD>": "objects",
        "<DENSE_REGION_CAPTION>": "regions",
        "<OCR>": "ocr",
    }
    peak_rss = current_rss_mib() or 0.0
    timings: list[float] = []
    failures = 0
    with args.output.open("a", encoding="utf-8") as output:
        for index, path in enumerate(pending, start=1):
            started = perf_counter()
            row: dict[str, Any] = {
                "photo_id": path.stem,
                "filename": path.name,
                "model": "microsoft/Florence-2-base-ft",
                "model_revision": "f6c1a25888ffc1d945ee8a1a77ac833c7303d46e",
            }
            try:
                with Image.open(path) as opened:
                    image = opened.convert("RGB")
                    row["width"], row["height"] = image.size
                    evidence = {
                        task_keys[task]: run_task(
                            model=model,
                            processor=processor,
                            torch=torch,
                            image=image,
                            task=task,
                            max_new_tokens=args.max_new_tokens,
                        )
                        for task in tasks
                    }
                row["status"] = "ok"
                row["evidence"] = evidence
                row["documents"] = build_visual_documents(evidence)
            except (OSError, RuntimeError, ValueError, UnidentifiedImageError) as exc:
                failures += 1
                row["status"] = "error"
                row["error"] = f"{exc.__class__.__name__}: {exc}"
            row["elapsed_seconds"] = round(perf_counter() - started, 3)
            timings.append(float(row["elapsed_seconds"]))
            rss = current_rss_mib()
            if rss is not None:
                peak_rss = max(peak_rss, rss)
                row["rss_mib"] = round(rss, 1)
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
            output.flush()
            print(f"[{index}/{len(pending)}] {path.name}: {row['status']}")

    summary = {
        "model_load_seconds": round(load_seconds, 3),
        "processed": len(pending),
        "failed": failures,
        "mean_seconds_per_image": round(sum(timings) / len(timings), 3),
        "peak_rss_mib": round(peak_rss, 1),
        "tasks": list(tasks),
        "output": str(args.output),
    }
    summary_path = args.output.with_suffix(args.output.suffix + ".summary.json")
    summary_path.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
