"""Run retrieval experiments on a frozen benchmark and report metrics.

A *channel* turns a query into a ranking of image ids:

- ``img:<encoder>``            text -> image with a dual encoder (tinyclip, siglip2)
- ``cap:<source>:<embedder>``  query vs. machine captions with a text embedder
- ``bm25:<source>``            BM25 over the same machine captions

Captions come from an independent captioner (``blip``, ``gemini``,
``ollama_<model>``), never from the human captions used as ground truth.

Fusions combine channels with Reciprocal Rank Fusion (optionally weighted);
a reranker can then reorder the top of a fusion with a cross-encoder.

Every embedding is cached under ``data/eval_cache/<dataset>/`` so new
combinations cost seconds. Results go to ``reports/benchmarks/<dataset>/``.

Example:
    python -m ml.evaluation.run_benchmark \\
        --dataset ml/evaluation/datasets/coco_val2017_1k.json \\
        --channels img:tinyclip img:siglip2 cap:gemini:embeddinggemma bm25:gemini \\
        --fusion hybrid=img:siglip2+cap:gemini:embeddinggemma+bm25:gemini \\
        --rerank hybrid:mmarco
"""

from __future__ import annotations

import argparse
import json
import platform
import re
import sys
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml.evaluation.coco_benchmark import IMAGES_DIR  # noqa: E402
from ml.evaluation.retrieval_metrics import (  # noqa: E402
    ndcg_at_k,
    recall_at_k,
    reciprocal_rank,
)

CACHE_ROOT = ROOT / "data" / "eval_cache"
REPORTS_ROOT = ROOT / "reports" / "benchmarks"
MODELS_DIR = ROOT / "models"
OLLAMA_URL = "http://127.0.0.1:11434"
DEPTH = 100
RRF_K = 60

# Task prefixes recommended by each model card; without them asymmetric
# retrieval quality drops noticeably.
OLLAMA_EMBEDDERS: dict[str, dict[str, str]] = {
    "embeddinggemma": {
        "model": "embeddinggemma:300m",
        "query": "task: search result | query: {}",
        "document": "title: none | text: {}",
    },
    "qwen3emb": {
        "model": "qwen3-embedding:0.6b",
        "query": (
            "Instruct: Given a photo search query, retrieve photo descriptions "
            "that match it\nQuery:{}"
        ),
        "document": "{}",
    },
    "nomic": {
        "model": "nomic-embed-text:latest",
        "query": "search_query: {}",
        "document": "search_document: {}",
    },
}

STOPWORDS = set(
    ["a", "an", "the", "of", "on", "in", "at", "to", "with", "and", "or", "is", "are", "be", "for", "from", "by", "its", "it", "this", "that", "as", "into", "near", "over", "under", "while", "two", "three", "some", "there", "their", "his", "her", "le", "la", "les", "un", "une", "des", "de", "du", "d", "l", "au", "aux", "et", "ou", "en", "sur", "sous", "dans", "avec", "pour", "par", "est", "sont", "qui", "que", "se", "sa", "son", "ses", "leur", "leurs", "ce", "cette", "ces", "a"]
)


# --------------------------------------------------------------------------- utils


def normalize_rows(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (matrix / norms).astype(np.float32)


def fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in text if not unicodedata.combining(char))


def tokenize(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", fold(text))
    out = []
    for token in tokens:
        if token in STOPWORDS or len(token) < 2:
            continue
        # Light plural folding, shared by French and English.
        if len(token) > 3 and token.endswith(("s", "x")):
            token = token[:-1]
        out.append(token)
    return out


@dataclass
class Corpus:
    name: str
    image_ids: list[str]
    files: list[str]
    queries: list[dict[str, Any]]
    documents: dict[str, list[str]] = field(default_factory=dict)

    @property
    def query_sets(self) -> list[str]:
        return sorted({query["query_set"] for query in self.queries})


def load_corpus(dataset_path: Path) -> Corpus:
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    images = dataset["images"]
    corpus = Corpus(
        name=dataset_path.stem,
        image_ids=[image["image_id"] for image in images],
        files=[image["file_name"] for image in images],
        queries=dataset["queries"],
    )
    corpus.documents["blip"] = [image.get("caption_blip", "") for image in images]
    cache_dir = CACHE_ROOT / corpus.name
    for path in sorted(cache_dir.glob("captions_*.jsonl")):
        source = path.stem.removeprefix("captions_")
        rows = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if line:
                row = json.loads(line)
                rows[row["image_id"]] = row
        corpus.documents[source] = [document_text(rows.get(i)) for i in corpus.image_ids]
    return corpus


def document_text(row: dict[str, Any] | None) -> str:
    """Mirror production: bilingual AI caption plus AI tags."""
    if not row or row.get("blocked"):
        return ""
    parts = [row.get("caption_fr", ""), row.get("caption_en", "")]
    caption = " / ".join(part for part in parts if part)
    tags = ", ".join(row.get("tags", []))
    return f"{caption}. Tags: {tags}" if tags else caption


# ----------------------------------------------------------------------- encoders


class Timer:
    def __init__(self) -> None:
        self.seconds = 0.0

    def __enter__(self) -> Timer:
        self.started = time.perf_counter()
        return self

    def __exit__(self, *exc: object) -> None:
        self.seconds += time.perf_counter() - self.started


def cached(path: Path, build: Callable[[], np.ndarray]) -> tuple[np.ndarray, float | None]:
    """Return (matrix, seconds) where seconds is None when read from cache."""
    if path.is_file():
        return np.load(path), None
    path.parent.mkdir(parents=True, exist_ok=True)
    with Timer() as timer:
        matrix = build()
    np.save(path, matrix)
    meta = path.with_suffix(".time.json")
    meta.write_text(json.dumps({"seconds": timer.seconds, "rows": len(matrix)}))
    return matrix, timer.seconds


def recorded_seconds(path: Path) -> float | None:
    meta = path.with_suffix(".time.json")
    if meta.is_file():
        return float(json.loads(meta.read_text())["seconds"])
    return None


class DualEncoder:
    """TinyCLIP / SigLIP 2 through the pinned loaders of the model benchmark."""

    def __init__(self, name: str, threads: int) -> None:
        from ml.experiments.retrieval_model_benchmark import MODEL_PROFILES, load_local_model

        profile = dict(MODEL_PROFILES[name])
        self.model, self.processor, self.torch = load_local_model(
            profile, MODELS_DIR / Path(profile["path"]).name, threads
        )

    def images(self, paths: list[Path]) -> np.ndarray:
        from ml.experiments.retrieval_model_benchmark import encode_images

        matrix = encode_images(
            paths, model=self.model, processor=self.processor, torch=self.torch, batch_size=16
        )
        return matrix.numpy()

    def texts(self, texts: list[str]) -> np.ndarray:
        from ml.experiments.retrieval_model_benchmark import encode_texts

        matrix = encode_texts(
            texts, model=self.model, processor=self.processor, torch=self.torch, batch_size=64
        )
        return matrix.numpy()


class GteEncoder:
    def __init__(self, threads: int) -> None:
        import torch

        from ml.experiments.retrieval_model_benchmark import load_text_model

        torch.set_num_threads(threads)
        self.torch = torch
        self.model, self.tokenizer = load_text_model(MODELS_DIR / "gte-multilingual-base")

    def encode(self, texts: list[str], *, is_query: bool) -> np.ndarray:
        from ml.experiments.retrieval_model_benchmark import encode_dense_texts

        matrix = encode_dense_texts(
            texts,
            model=self.model,
            tokenizer=self.tokenizer,
            torch=self.torch,
            batch_size=32,
            max_tokens=256,
        )
        return matrix.numpy()


class OllamaEmbedder:
    def __init__(self, key: str) -> None:
        import httpx

        self.spec = OLLAMA_EMBEDDERS[key]
        self.client = httpx.Client(timeout=600)

    def encode(self, texts: list[str], *, is_query: bool) -> np.ndarray:
        template = self.spec["query" if is_query else "document"]
        vectors: list[list[float]] = []
        for offset in range(0, len(texts), 64):
            batch = [template.format(text or "empty") for text in texts[offset : offset + 64]]
            response = self.client.post(
                f"{OLLAMA_URL}/api/embed",
                json={"model": self.spec["model"], "input": batch, "keep_alive": "10m"},
            )
            response.raise_for_status()
            vectors.extend(response.json()["embeddings"])
        return normalize_rows(np.asarray(vectors, dtype=np.float32))


def text_embedder(key: str, threads: int) -> Any:
    if key == "gte":
        return GteEncoder(threads)
    return OllamaEmbedder(key)


# ----------------------------------------------------------------------- channels


@dataclass
class ChannelRun:
    name: str
    rankings: dict[str, list[str]]  # query_id -> image ids
    index_seconds: float | None
    query_ms: float | None
    scores: dict[str, list[float]] = field(default_factory=dict)


def rank_matrix(
    query_ids: list[str], scores: np.ndarray, image_ids: list[str], depth: int = DEPTH
) -> tuple[dict[str, list[str]], dict[str, list[float]]]:
    order = np.argsort(-scores, axis=1)[:, :depth]
    rankings, values = {}, {}
    for row, query_id in enumerate(query_ids):
        rankings[query_id] = [image_ids[col] for col in order[row]]
        values[query_id] = [float(scores[row, col]) for col in order[row]]
    return rankings, values


def run_dense_channel(
    name: str,
    corpus: Corpus,
    *,
    doc_key: str,
    build_docs: Callable[[], np.ndarray],
    query_key: str,
    build_queries: Callable[[list[str]], np.ndarray],
) -> ChannelRun:
    cache_dir = CACHE_ROOT / corpus.name / "emb"
    docs_path = cache_dir / f"{doc_key}.npy"
    docs, _ = cached(docs_path, build_docs)
    texts = [query["text"] for query in corpus.queries]
    queries_path = cache_dir / f"{query_key}.npy"
    queries, _ = cached(queries_path, lambda: build_queries(texts))
    scores = queries @ docs.T
    query_ids = [query["query_id"] for query in corpus.queries]
    rankings, values = rank_matrix(query_ids, scores, corpus.image_ids)
    index_seconds = recorded_seconds(docs_path)
    query_seconds = recorded_seconds(queries_path)
    return ChannelRun(
        name=name,
        rankings=rankings,
        scores=values,
        index_seconds=index_seconds / len(docs) if index_seconds else None,
        query_ms=1000 * query_seconds / len(texts) if query_seconds else None,
    )


def run_channel(name: str, corpus: Corpus, threads: int) -> ChannelRun:
    kind, _, rest = name.partition(":")
    if kind == "img":
        encoder: DualEncoder | None = None

        def get_encoder() -> DualEncoder:
            nonlocal encoder
            encoder = encoder or DualEncoder(rest, threads)
            return encoder

        paths = [IMAGES_DIR / file for file in corpus.files]
        return run_dense_channel(
            name,
            corpus,
            doc_key=f"img_{rest}",
            build_docs=lambda: get_encoder().images(paths),
            query_key=f"q_{rest}",
            build_queries=lambda texts: get_encoder().texts(texts),
        )
    if kind == "cap":
        source, _, embedder_key = rest.partition(":")
        documents = corpus.documents[source]
        holder: dict[str, Any] = {}

        def embedder() -> Any:
            if "e" not in holder:
                holder["e"] = text_embedder(embedder_key, threads)
            return holder["e"]

        return run_dense_channel(
            name,
            corpus,
            doc_key=f"cap_{source}_{embedder_key}",
            build_docs=lambda: embedder().encode(documents, is_query=False),
            query_key=f"q_{embedder_key}",
            build_queries=lambda texts: embedder().encode(texts, is_query=True),
        )
    if kind == "bm25":
        from rank_bm25 import BM25Okapi

        documents = corpus.documents[rest]
        with Timer() as index_timer:
            bm25 = BM25Okapi([tokenize(doc) or ["_empty_"] for doc in documents])
        rankings, values = {}, {}
        with Timer() as query_timer:
            for query in corpus.queries:
                scores = bm25.get_scores(tokenize(query["text"]))
                order = np.argsort(-scores)[:DEPTH]
                rankings[query["query_id"]] = [
                    corpus.image_ids[i] for i in order if scores[i] > 0
                ]
                values[query["query_id"]] = [float(scores[i]) for i in order if scores[i] > 0]
        return ChannelRun(
            name=name,
            rankings=rankings,
            scores=values,
            index_seconds=index_timer.seconds / len(documents),
            query_ms=1000 * query_timer.seconds / len(corpus.queries),
        )
    raise SystemExit(f"Unknown channel {name}")


# ------------------------------------------------------------------------ fusion


def parse_weighted(spec: str) -> list[tuple[str, float]]:
    parts = []
    for item in spec.split("+"):
        name, _, weight = item.partition("@")
        parts.append((name, float(weight) if weight else 1.0))
    return parts


def rrf(
    runs: Sequence[tuple[ChannelRun, float]], query_ids: list[str], k: int = RRF_K
) -> dict[str, list[str]]:
    fused: dict[str, list[str]] = {}
    for query_id in query_ids:
        scores: dict[str, float] = {}
        for run, weight in runs:
            for rank, image_id in enumerate(run.rankings.get(query_id, []), start=1):
                scores[image_id] = scores.get(image_id, 0.0) + weight / (k + rank)
        fused[query_id] = [
            image_id for image_id, _ in sorted(scores.items(), key=lambda item: -item[1])
        ][:DEPTH]
    return fused


# ---------------------------------------------------------------------- reranker


class CrossEncoderReranker:
    def __init__(self, name: str, threads: int) -> None:
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        paths = {"mmarco": MODELS_DIR / "mmarco-mminilm"}
        path = paths[name]
        torch.set_num_threads(threads)
        self.torch = torch
        self.tokenizer = AutoTokenizer.from_pretrained(str(path), local_files_only=True)
        self.model = AutoModelForSequenceClassification.from_pretrained(
            str(path), local_files_only=True
        ).eval()

    def scores(self, query: str, documents: list[str]) -> list[float]:
        inputs = self.tokenizer(
            [query] * len(documents),
            documents,
            padding=True,
            truncation=True,
            max_length=256,
            return_tensors="pt",
        )
        with self.torch.inference_mode():
            logits = self.model(**inputs).logits.squeeze(-1)
        return [float(value) for value in logits.reshape(-1)]


def rerank(
    fused: dict[str, list[str]],
    corpus: Corpus,
    *,
    reranker: CrossEncoderReranker,
    source: str,
    top_k: int,
    query_sets: set[str] | None = None,
) -> tuple[dict[str, list[str]], float]:
    text_by_id = dict(zip(corpus.image_ids, corpus.documents[source], strict=True))
    out: dict[str, list[str]] = {}
    with Timer() as timer:
        count = 0
        for query in corpus.queries:
            ranking = fused[query["query_id"]]
            if query_sets and query["query_set"] not in query_sets:
                out[query["query_id"]] = ranking
                continue
            head, tail = ranking[:top_k], ranking[top_k:]
            values = reranker.scores(query["text"], [text_by_id[i] or "-" for i in head])
            reordered = [i for _, _, i in sorted(zip(values, range(len(head)), head, strict=True), key=lambda t: (-t[0], t[1]))]
            out[query["query_id"]] = reordered + tail
            count += 1
    return out, 1000 * timer.seconds / max(1, count)


# ----------------------------------------------------------------------- metrics


def evaluate(rankings: dict[str, list[str]], corpus: Corpus) -> dict[str, dict[str, float]]:
    by_set: dict[str, list[dict[str, float]]] = {}
    for query in corpus.queries:
        ranking = rankings.get(query["query_id"], [])
        relevance = query["relevant"]
        by_set.setdefault(query["query_set"], []).append(
            {
                "R@1": recall_at_k(ranking, relevance, 1),
                "R@5": recall_at_k(ranking, relevance, 5),
                "R@10": recall_at_k(ranking, relevance, 10),
                "MRR@10": reciprocal_rank(ranking[:10], relevance),
                "nDCG@10": ndcg_at_k(ranking, relevance, 10),
                "R@100": recall_at_k(ranking, relevance, 100),
            }
        )
    summary = {}
    for query_set, rows in sorted(by_set.items()):
        summary[query_set] = {key: round(float(np.mean([r[key] for r in rows])), 4) for key in rows[0]}
        summary[query_set]["n"] = len(rows)
    return summary


def bootstrap_delta(
    a: dict[str, list[str]], b: dict[str, list[str]], corpus: Corpus, query_set: str,
    metric: Callable[[Sequence[str], dict[str, int]], float] | None = None,
    samples: int = 2000, seed: int = 7,
) -> dict[str, float]:
    """Paired bootstrap of the nDCG@10 difference (b - a) on one query set."""
    metric = metric or (lambda ranking, rel: ndcg_at_k(ranking, rel, 10))
    queries = [q for q in corpus.queries if q["query_set"] == query_set]
    deltas = np.array(
        [metric(b[q["query_id"]], q["relevant"]) - metric(a[q["query_id"]], q["relevant"]) for q in queries]
    )
    rng = np.random.default_rng(seed)
    means = rng.choice(deltas, size=(samples, len(deltas)), replace=True).mean(axis=1)
    return {
        "delta": round(float(deltas.mean()), 4),
        "ci95_low": round(float(np.percentile(means, 2.5)), 4),
        "ci95_high": round(float(np.percentile(means, 97.5)), 4),
    }


# -------------------------------------------------------------------------- main


def markdown_table(results: dict[str, Any], query_sets: list[str]) -> str:
    def fmt(value: float | None, pattern: str) -> str:
        return "-" if value is None else format(value, pattern)

    header = (
        ["System"]
        + [f"{s} nDCG@10" for s in query_sets]
        + [f"{s} R@1" for s in query_sets]
        + ["Index s/img", "Query ms"]
    )
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for name, row in results.items():
        metrics = row["metrics"]
        cells = [f"`{name}`"]
        cells += [f"{metrics[s]['nDCG@10']:.3f}" for s in query_sets]
        cells += [f"{metrics[s]['R@1']:.3f}" for s in query_sets]
        cells += [
            fmt(row.get("index_seconds_per_image"), ".3f"),
            fmt(row.get("query_ms"), ".1f"),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--channels", nargs="+", default=[])
    parser.add_argument(
        "--fusion", action="append", default=[],
        help="name=channel[@weight]+channel[@weight]...",
    )
    parser.add_argument(
        "--rerank", action="append", default=[],
        help="fusion_or_channel:reranker[:source[:top_k]]",
    )
    parser.add_argument(
        "--rerank-sample", type=int, default=None,
        help="rerank only N seeded queries per query set (paired comparison on them)",
    )
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--output-name", default="results")
    args = parser.parse_args()

    args.dataset = args.dataset.resolve()
    corpus = load_corpus(args.dataset)
    query_ids = [query["query_id"] for query in corpus.queries]
    print(f"{corpus.name}: {len(corpus.image_ids)} images, {len(query_ids)} queries, "
          f"caption sources: {sorted(corpus.documents)}")

    needed = list(dict.fromkeys(
        args.channels + [c for f in args.fusion for c, _ in parse_weighted(f.split("=", 1)[1])]
    ))
    runs: dict[str, ChannelRun] = {}
    for name in needed:
        started = time.perf_counter()
        runs[name] = run_channel(name, corpus, args.threads)
        print(f"channel {name}: {time.perf_counter() - started:.1f} s")

    systems: dict[str, dict[str, Any]] = {}
    rankings_by_system: dict[str, dict[str, list[str]]] = {}
    for name in args.channels:
        run = runs[name]
        rankings_by_system[name] = run.rankings
        systems[name] = {
            "kind": "channel",
            "index_seconds_per_image": run.index_seconds,
            "query_ms": run.query_ms,
        }
    for spec in args.fusion:
        fusion_name, _, members = spec.partition("=")
        weighted = parse_weighted(members)
        rankings_by_system[fusion_name] = rrf([(runs[c], w) for c, w in weighted], query_ids)
        index = [runs[c].index_seconds for c, _ in weighted if runs[c].index_seconds]
        query = [runs[c].query_ms for c, _ in weighted if runs[c].query_ms]
        systems[fusion_name] = {
            "kind": "rrf",
            "members": members,
            "index_seconds_per_image": sum(index) if index else None,
            "query_ms": sum(query) if query else None,
        }
    for spec in args.rerank:
        parts = spec.split(":")
        base, reranker_name = parts[0], parts[1]
        source = parts[2] if len(parts) > 2 else "gemini"
        top_k = int(parts[3]) if len(parts) > 3 else 30
        reranker = CrossEncoderReranker(reranker_name, args.threads)
        name = f"{base}+rerank_{reranker_name}_{source}_top{top_k}"
        target = corpus
        if args.rerank_sample:
            rng = np.random.default_rng(2026)
            keep: list[dict[str, Any]] = []
            for query_set in corpus.query_sets:
                pool = [q for q in corpus.queries if q["query_set"] == query_set]
                picks = rng.choice(len(pool), size=min(args.rerank_sample, len(pool)), replace=False)
                keep += [pool[i] for i in sorted(picks)]
            target = Corpus(corpus.name, corpus.image_ids, corpus.files, keep, corpus.documents)
            sample_base = f"{base}@sample{args.rerank_sample}"
            rankings_by_system[sample_base] = rankings_by_system[base]
            systems[sample_base] = {**systems[base], "kind": "sample", "evaluated_on": "sample"}
            name += f"@sample{args.rerank_sample}"
        rankings_by_system[name], rerank_ms = rerank(
            rankings_by_system[base], target, reranker=reranker, source=source, top_k=top_k
        )
        base_query = systems[base].get("query_ms") or 0.0
        systems[name] = {
            "kind": "rerank",
            "base": base,
            "index_seconds_per_image": systems[base].get("index_seconds_per_image"),
            "query_ms": base_query + rerank_ms,
        }
        print(f"rerank {name}: {rerank_ms:.0f} ms/query")

    sampled = None
    if args.rerank_sample:
        rng = np.random.default_rng(2026)
        keep = []
        for query_set in corpus.query_sets:
            pool = [q for q in corpus.queries if q["query_set"] == query_set]
            picks = rng.choice(len(pool), size=min(args.rerank_sample, len(pool)), replace=False)
            keep += [pool[i] for i in sorted(picks)]
        sampled = Corpus(corpus.name, corpus.image_ids, corpus.files, keep, corpus.documents)
    for name, rankings in rankings_by_system.items():
        on_sample = sampled is not None and "@sample" in name
        systems[name]["metrics"] = evaluate(rankings, sampled if on_sample else corpus)

    query_sets = corpus.query_sets
    output_dir = REPORTS_ROOT / corpus.name
    output_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "dataset": args.dataset.resolve().relative_to(ROOT).as_posix(),
        "images": len(corpus.image_ids),
        "queries": len(query_ids),
        "machine": {"cpu": platform.processor(), "threads": args.threads},
        "systems": systems,
    }
    (output_dir / f"{args.output_name}.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    table = markdown_table(systems, query_sets)
    (output_dir / f"{args.output_name}.md").write_text(table + "\n", encoding="utf-8")
    print(table)
    return 0


if __name__ == "__main__":
    sys.exit(main())
