"""Generate comparable retrieval runs with pinned, fully local models."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from pathlib import Path
from time import perf_counter
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml.evaluation.benchmark_contract import load_json, validate_suite
from ml.evaluation.retrieval_metrics import latency_percentiles


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
COPY_SUFFIX_PATTERN = re.compile(r"\s+-\s+copie(?:\s+\(\d+\))?$", re.IGNORECASE)
MODEL_PROFILES = {
    "tinyclip": {
        "model_id": "tinyclip-vit-8m-text-3m-yfcc15m",
        "source": "wkcn/TinyCLIP-ViT-8M-16-Text-3M-YFCC15M",
        "revision": "a2a8c6eaa2549ad66eb7c31b85022bf58273a26c",
        "path": ROOT / "models/tinyclip",
        "runtime": "clip",
    },
    "siglip2": {
        "model_id": "siglip2-base-patch16-224",
        "source": "google/siglip2-base-patch16-224",
        "revision": "75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2",
        "path": ROOT / "models/siglip2-base-patch16-224",
        "runtime": "auto",
    },
}
TEXT_MODEL_PROFILE = {
    "model_id": "gte-multilingual-base",
    "source": "Alibaba-NLP/gte-multilingual-base",
    "revision": "9bbca17d9273fd0d03d5725c7a4b0f6b45142062",
    "path": ROOT / "models/gte-multilingual-base",
}
TOKEN_PATTERN = re.compile(r"[\w'-]+", re.UNICODE)


class SplitProcessor:
    """Expose one processor interface while keeping text and pixels independent."""

    def __init__(self, *, tokenizer: Any, image_processor: Any) -> None:
        self.tokenizer = tokenizer
        self.image_processor = image_processor

    def __call__(self, *, text: Any = None, images: Any = None, **kwargs: Any) -> Any:
        if text is not None and images is None:
            return self.tokenizer(text, **kwargs)
        if images is not None and text is None:
            return self.image_processor(images=images, **kwargs)
        raise ValueError("SplitProcessor accepts either text or images, not both")


def configure_offline_runtime(threads: int) -> None:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    os.environ.setdefault("DO_NOT_TRACK", "1")
    os.environ.setdefault("OMP_NUM_THREADS", str(threads))
    os.environ.setdefault("MKL_NUM_THREADS", str(threads))


def normalize(vector: Any, torch: Any) -> Any:
    if hasattr(vector, "pooler_output"):
        vector = vector.pooler_output
    return vector / vector.norm(dim=-1, keepdim=True).clamp_min(1e-12)


def rss_mib() -> float | None:
    try:
        import psutil

        return psutil.Process().memory_info().rss / (1024 * 1024)
    except ImportError:
        return None


def tokenize(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return TOKEN_PATTERN.findall(normalized)


def is_named_copy(path: Path) -> bool:
    """Reject Explorer-style copies that would duplicate one photo in a ranking."""
    return bool(COPY_SUFFIX_PATTERN.search(path.stem))


def reciprocal_rank_fusion(rankings: list[list[str]], depth: int, k: int = 60) -> list[str]:
    scores: dict[str, float] = {}
    best_rank: dict[str, int] = {}
    for ranking in rankings:
        for rank, photo_id in enumerate(ranking[:depth], start=1):
            scores[photo_id] = scores.get(photo_id, 0.0) + 1.0 / (k + rank)
            best_rank[photo_id] = min(best_rank.get(photo_id, rank), rank)
    return sorted(scores, key=lambda item: (-scores[item], best_rank[item], item))


def load_evidence(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    if not path.is_file():
        raise FileNotFoundError(f"Florence evidence not found: {path}")
    documents: dict[str, str] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSONL at {path}:{line_number}") from exc
            if row.get("status") != "ok":
                continue
            text = "\n".join(
                str(document.get("text", "")).strip()
                for document in row.get("documents", [])
                if str(document.get("text", "")).strip()
            )
            if text:
                documents[str(row["photo_id"])] = text
    return documents


def load_local_model(profile: dict[str, Any], model_path: Path, threads: int) -> tuple[Any, Any, Any]:
    if not model_path.is_dir() or not (model_path / "model.safetensors").is_file():
        raise FileNotFoundError(
            f"Local model is missing: {model_path}. Provision {profile['model_id']} "
            "from ml/model_registry.json; automatic downloads are disabled."
        )
    import torch
    from transformers import AutoModel, AutoProcessor, CLIPModel

    torch.set_num_threads(max(1, threads))
    if profile["model_id"] == "tinyclip-vit-8m-text-3m-yfcc15m":
        from transformers import CLIPImageProcessor, CLIPTokenizerFast

        processor = SplitProcessor(
            tokenizer=CLIPTokenizerFast(
                tokenizer_file=str((model_path / "tokenizer.json").resolve()),
                bos_token="<|startoftext|>",
                eos_token="<|endoftext|>",
                unk_token="<|endoftext|>",
                pad_token="<|endoftext|>",
            ),
            image_processor=CLIPImageProcessor.from_pretrained(
                str(model_path.resolve()), local_files_only=True
            ),
        )
    elif profile["model_id"] == "siglip2-base-patch16-224":
        # The checkpoint declares GemmaTokenizer but its legacy processor
        # metadata asks for SiglipTokenizer. Load both channels explicitly.
        from transformers import GemmaTokenizerFast, SiglipImageProcessor

        processor = SplitProcessor(
            tokenizer=GemmaTokenizerFast.from_pretrained(
                str(model_path.resolve()), local_files_only=True
            ),
            image_processor=SiglipImageProcessor.from_pretrained(
                str(model_path.resolve()), local_files_only=True
            ),
        )
    else:
        processor = AutoProcessor.from_pretrained(
            str(model_path.resolve()),
            local_files_only=True,
            use_fast=False,
        )
    model_class = CLIPModel if profile["runtime"] == "clip" else AutoModel
    model = model_class.from_pretrained(
        str(model_path.resolve()),
        local_files_only=True,
    ).to("cpu")
    return model.eval(), processor, torch


def load_text_model(model_path: Path) -> tuple[Any, Any]:
    required = ("model.safetensors", "tokenizer.json", "configuration.py", "modeling.py")
    missing = [name for name in required if not (model_path / name).is_file()]
    if not model_path.is_dir() or missing:
        raise FileNotFoundError(
            f"Local text model is incomplete in {model_path}: {', '.join(missing)}. "
            f"Provision {TEXT_MODEL_PROFILE['model_id']} before using --text-dense."
        )
    import importlib.util
    import types

    from transformers import XLMRobertaTokenizerFast

    package_name = "photo_ai_pinned_gte"
    package = types.ModuleType(package_name)
    package.__path__ = [str(model_path.resolve())]
    sys.modules[package_name] = package
    loaded: dict[str, Any] = {}
    for module_name in ("configuration", "modeling"):
        qualified_name = f"{package_name}.{module_name}"
        spec = importlib.util.spec_from_file_location(
            qualified_name, model_path / f"{module_name}.py"
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load pinned GTE module {module_name}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[qualified_name] = module
        spec.loader.exec_module(module)
        loaded[module_name] = module

    tokenizer = XLMRobertaTokenizerFast.from_pretrained(
        str(model_path.resolve()), local_files_only=True
    )
    config = loaded["configuration"].NewConfig.from_pretrained(
        str(model_path.resolve()), local_files_only=True
    )
    model = loaded["modeling"].NewModel.from_pretrained(
        str(model_path.resolve()), config=config, local_files_only=True
    ).to("cpu")
    return model.eval(), tokenizer


def encode_dense_texts(
    texts: list[str],
    *,
    model: Any,
    tokenizer: Any,
    torch: Any,
    batch_size: int,
    max_tokens: int,
) -> Any:
    batches = []
    for offset in range(0, len(texts), batch_size):
        inputs = tokenizer(
            texts[offset : offset + batch_size],
            return_tensors="pt",
            padding=True,
            truncation=True,
            max_length=max_tokens,
        )
        with torch.inference_mode():
            outputs = model(**{key: value.to("cpu") for key, value in inputs.items()})
            vectors = outputs.last_hidden_state[:, 0]
        batches.append(normalize(vectors, torch).cpu().float())
    return torch.cat(batches, dim=0)


def encode_images(
    paths: list[Path],
    *,
    model: Any,
    processor: Any,
    torch: Any,
    batch_size: int,
) -> Any:
    from PIL import Image

    batches = []
    for offset in range(0, len(paths), batch_size):
        images = []
        for path in paths[offset : offset + batch_size]:
            with Image.open(path) as opened:
                images.append(opened.convert("RGB"))
        inputs = processor(images=images, return_tensors="pt")
        model_inputs = {
            key: value.to("cpu")
            for key, value in inputs.items()
            if key in {"pixel_values", "pixel_attention_mask", "spatial_shapes"}
        }
        with torch.inference_mode():
            vector = model.get_image_features(**model_inputs)
        batches.append(normalize(vector, torch).cpu().float())
        print(f"Encoded images: {min(offset + batch_size, len(paths))}/{len(paths)}")
    return torch.cat(batches, dim=0)


def encode_texts(
    texts: list[str],
    *,
    model: Any,
    processor: Any,
    torch: Any,
    batch_size: int,
) -> Any:
    max_tokens = int(getattr(model.config.text_config, "max_position_embeddings", 64))
    batches = []
    for offset in range(0, len(texts), batch_size):
        inputs = processor(
            text=texts[offset : offset + batch_size],
            return_tensors="pt",
            padding="max_length",
            truncation=True,
            max_length=max_tokens,
        )
        model_inputs = {
            key: value.to("cpu")
            for key, value in inputs.items()
            if key in {"input_ids", "attention_mask", "position_ids"}
        }
        with torch.inference_mode():
            vector = model.get_text_features(**model_inputs)
        batches.append(normalize(vector, torch).cpu().float())
    return torch.cat(batches, dim=0)


def cache_path(cache_dir: Path, profile: str, image_ids: list[str]) -> Path:
    import hashlib

    snapshot = "\n".join(image_ids).encode("utf-8")
    digest = hashlib.sha256(snapshot).hexdigest()[:16]
    return cache_dir / f"{profile}_{len(image_ids)}_{digest}.npz"


def load_or_encode_images(
    paths: list[Path],
    image_ids: list[str],
    *,
    profile_name: str,
    model: Any,
    processor: Any,
    torch: Any,
    batch_size: int,
    cache_dir: Path,
) -> tuple[Any, bool]:
    import numpy as np

    target = cache_path(cache_dir, profile_name, image_ids)
    if target.is_file():
        cached = np.load(target, allow_pickle=False)
        if cached["ids"].tolist() == image_ids:
            return torch.from_numpy(cached["vectors"]).float(), True
    vectors = encode_images(
        paths,
        model=model,
        processor=processor,
        torch=torch,
        batch_size=batch_size,
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        target,
        ids=np.asarray(image_ids),
        vectors=vectors.numpy(),
    )
    return vectors, False


def ranked_ids(scores: Any, image_ids: list[str], depth: int, *, positive_only: bool = False) -> list[str]:
    values = scores.tolist()
    order = sorted(range(len(values)), key=lambda index: (-values[index], image_ids[index]))
    if positive_only:
        order = [index for index in order if values[index] > 0]
    return [image_ids[index] for index in order[:depth]]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run TinyCLIP or SigLIP 2 against the frozen product query suite."
    )
    parser.add_argument("--profile", choices=MODEL_PROFILES, required=True)
    parser.add_argument("--images-dir", type=Path, required=True)
    parser.add_argument(
        "--suite",
        type=Path,
        default=ROOT / "ml/evaluation/product_benchmark_suite.json",
    )
    parser.add_argument("--model-path", type=Path)
    parser.add_argument("--florence-evidence", type=Path)
    parser.add_argument("--hybrid", action="store_true")
    parser.add_argument("--text-dense", action="store_true")
    parser.add_argument("--text-model-path", type=Path)
    parser.add_argument("--text-max-tokens", type=int, default=512)
    parser.add_argument("--candidate-depth", type=int, default=50)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--image-batch-size", type=int, default=4)
    parser.add_argument("--text-batch-size", type=int, default=16)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=ROOT / "ml/evaluation/local/embedding_cache",
    )
    parser.add_argument("--output", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    configure_offline_runtime(args.threads)
    if args.candidate_depth < 1:
        print("candidate-depth must be positive", file=sys.stderr)
        return 2
    if not args.images_dir.is_dir():
        print(f"Image directory not found: {args.images_dir}", file=sys.stderr)
        return 2

    try:
        suite = load_json(args.suite)
        queries = validate_suite(suite)
        profile = MODEL_PROFILES[args.profile]
        model_path = args.model_path or profile["path"]
        evidence = load_evidence(args.florence_evidence)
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
        if not paths:
            raise ValueError("No images found")

        load_started = perf_counter()
        model, processor, torch = load_local_model(profile, model_path, args.threads)
        model_load_seconds = perf_counter() - load_started
        image_ids = [path.stem for path in paths]
        image_started = perf_counter()
        image_vectors, cache_hit = load_or_encode_images(
            paths,
            image_ids,
            profile_name=args.profile,
            model=model,
            processor=processor,
            torch=torch,
            batch_size=args.image_batch_size,
            cache_dir=args.cache_dir,
        )
        image_index_seconds = perf_counter() - image_started

        text_rows = [row for row in queries if row["query_type"] == "text"]
        text_vectors = encode_texts(
            [str(row["query"]) for row in text_rows],
            model=model,
            processor=processor,
            torch=torch,
            batch_size=args.text_batch_size,
        )
        text_model = None
        text_tokenizer = None
        caption_vectors = None
        dense_query_vectors = None
        text_model_load_seconds = 0.0
        if args.text_dense:
            if not evidence:
                raise ValueError(
                    "--text-dense requires --florence-evidence with visual documents"
                )
            text_load_started = perf_counter()
            text_model, text_tokenizer = load_text_model(
                args.text_model_path or TEXT_MODEL_PROFILE["path"]
            )
            text_model_load_seconds = perf_counter() - text_load_started
            caption_vectors = encode_dense_texts(
                [evidence.get(photo_id, "") for photo_id in image_ids],
                model=text_model,
                tokenizer=text_tokenizer,
                torch=torch,
                batch_size=args.text_batch_size,
                max_tokens=args.text_max_tokens,
            )
            dense_query_vectors = encode_dense_texts(
                [str(row["query"]) for row in text_rows],
                model=text_model,
                tokenizer=text_tokenizer,
                torch=torch,
                batch_size=args.text_batch_size,
                max_tokens=args.text_max_tokens,
            )
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        print(f"Model benchmark preflight error: {exc}", file=sys.stderr)
        return 3

    bm25 = None
    if args.hybrid:
        if not evidence:
            print(
                "Hybrid mode requires --florence-evidence with successful visual documents.",
                file=sys.stderr,
            )
            return 3
        try:
            from rank_bm25 import BM25Okapi
        except ImportError as exc:
            print(f"Hybrid dependency error: {exc}", file=sys.stderr)
            return 3
        bm25 = BM25Okapi([tokenize(evidence.get(photo_id, "")) for photo_id in image_ids])

    query_latencies: list[float] = []
    run_rows = []
    text_cursor = 0
    dense_text_cursor = 0
    id_to_index = {photo_id: index for index, photo_id in enumerate(image_ids)}
    for row in queries:
        started = perf_counter()
        if row["query_type"] == "text":
            dense_scores = image_vectors @ text_vectors[text_cursor]
            text_cursor += 1
            dense = ranked_ids(dense_scores, image_ids, args.candidate_depth)
            caption_dense: list[str] = []
            if caption_vectors is not None and dense_query_vectors is not None:
                caption_scores = caption_vectors @ dense_query_vectors[dense_text_cursor]
                dense_text_cursor += 1
                caption_dense = ranked_ids(
                    caption_scores,
                    image_ids,
                    args.candidate_depth,
                )
            lexical: list[str] = []
            if bm25 is not None:
                lexical_scores = bm25.get_scores(tokenize(str(row["query"])))
                lexical = ranked_ids(
                    lexical_scores,
                    image_ids,
                    args.candidate_depth,
                    positive_only=True,
                )
            rrf = reciprocal_rank_fusion(
                [ranking for ranking in (dense, caption_dense, lexical) if ranking],
                args.candidate_depth,
            )
            final = rrf if args.hybrid or args.text_dense else dense
            stages = {
                "dense": dense,
                "caption_dense": caption_dense,
                "lexical": lexical,
                "rrf": rrf,
                "final": final,
            }
        else:
            reference_id = row.get("reference_image_id")
            if reference_id in id_to_index:
                reference_vector = image_vectors[id_to_index[str(reference_id)]]
                scores = image_vectors @ reference_vector
                dense = [
                    photo_id
                    for photo_id in ranked_ids(scores, image_ids, args.candidate_depth + 1)
                    if photo_id != reference_id
                ][: args.candidate_depth]
            else:
                dense = []
            stages = {"dense": dense, "final": dense}
        query_latencies.append((perf_counter() - started) * 1000)
        run_rows.append({"query_id": row["query_id"], "stages": stages})

    resources = {
        "hardware": {"device": "cpu", "threads": args.threads},
        "model": {
            "id": profile["model_id"],
            "source": profile["source"],
            "revision": profile["revision"],
        },
        "corpus_images": len(image_ids),
        "model_load_seconds": round(model_load_seconds, 3),
        "text_model_load_seconds": round(text_model_load_seconds, 3),
        "image_index_seconds": round(image_index_seconds, 3),
        "index_seconds_per_image": round(image_index_seconds / len(image_ids), 6),
        "embedding_cache_hit": cache_hit,
        "rss_mib_after_run": round(rss_mib() or 0.0, 1),
        "query_latency": latency_percentiles(query_latencies),
        "hybrid": args.hybrid,
        "text_dense": args.text_dense,
        "text_model": (
            {
                **TEXT_MODEL_PROFILE,
                "path": str(TEXT_MODEL_PROFILE["path"]),
            }
            if args.text_dense
            else None
        ),
        "florence_documents": len(evidence),
    }
    output = {
        "schema_version": 1,
        "experiment": (
            f"{args.profile}_hybrid"
            if args.hybrid or args.text_dense
            else f"{args.profile}_dense"
        ),
        "resources": resources,
        "queries": run_rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(output, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Run: {args.output}")
    print(json.dumps(resources, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
