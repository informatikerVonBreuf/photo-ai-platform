from __future__ import annotations

import math
import re
from collections import defaultdict, deque
from typing import Any

TOKEN_PATTERN = re.compile(r"[^\W_]+", re.UNICODE)
CATEGORY_KEYWORDS = {
    "Personnes": {"person", "people", "man", "woman", "child", "girl", "boy", "group"},
    "Animaux": {"dog", "cat", "bear", "horse", "zebra", "giraffe", "elephant", "bird", "cow"},
    "Vehicules": {"bus", "car", "truck", "train", "airplane", "motorcycle", "bike", "bicycle", "boat"},
    "Cuisine et repas": {"pizza", "cake", "food", "plate", "table", "kitchen", "fruit", "wine", "glass"},
    "Sports": {"tennis", "baseball", "ski", "skis", "snowboard", "surf", "skateboard", "sport"},
    "Interieur": {"room", "sofa", "couch", "bed", "bathroom", "sink", "laptop", "desk", "furniture"},
    "Exterieur": {"street", "road", "park", "field", "grass", "beach", "water", "snow", "branch"},
}


def tokens(value: str) -> set[str]:
    return {term.casefold() for term in TOKEN_PATTERN.findall(value)}


def category_for(photo: dict[str, Any]) -> str:
    terms = tokens(" ".join([str(photo.get("caption") or ""), *(photo.get("tags") or [])]))
    matches = [
        (len(terms & keywords), label)
        for label, keywords in CATEGORY_KEYWORDS.items()
        if terms & keywords
    ]
    # ``key`` keeps the insertion order when scores tie, so a concrete subject
    # (for example an animal) wins over a generic scene such as "park".
    return max(matches, key=lambda item: item[0])[1] if matches else "Autres"


def cosine(left: list[float], right: list[float]) -> float:
    numerator = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    return numerator / (left_norm * right_norm) if left_norm and right_norm else 0.0


def cluster_photos(
    photos: list[dict[str, Any]],
    vectors: dict[str, list[float]],
    *,
    top_k: int = 5,
    threshold: float = 0.75,
) -> list[dict[str, Any]]:
    """Build category-constrained mutual-kNN connected components."""
    available = [photo for photo in photos if str(photo["id"]) in vectors]
    buckets: dict[str, list[int]] = defaultdict(list)
    for index, photo in enumerate(available):
        buckets[category_for(photo)].append(index)

    nearest: dict[int, set[int]] = {}
    scores: dict[tuple[int, int], float] = {}
    for indices in buckets.values():
        for left in indices:
            ranked = []
            for right in indices:
                if left == right:
                    continue
                score = cosine(vectors[str(available[left]["id"])], vectors[str(available[right]["id"])])
                scores[(left, right)] = score
                ranked.append((score, right))
            nearest[left] = {right for _, right in sorted(ranked, reverse=True)[:top_k]}

    graph = [set() for _ in available]
    for left, neighbors in nearest.items():
        for right in neighbors:
            if left in nearest.get(right, set()) and scores[(left, right)] >= threshold:
                graph[left].add(right)
                graph[right].add(left)

    components = []
    seen: set[int] = set()
    for start in range(len(available)):
        if start in seen:
            continue
        queue = deque([start])
        seen.add(start)
        component = []
        while queue:
            current = queue.popleft()
            component.append(current)
            for neighbor in graph[current]:
                if neighbor not in seen:
                    seen.add(neighbor)
                    queue.append(neighbor)
        components.append(component)

    records = []
    for component in sorted(components, key=lambda item: (-len(item), item[0])):
        members = [available[index] for index in component]
        pair_scores = [
            scores.get((left, right), scores.get((right, left), 0.0))
            for position, left in enumerate(component)
            for right in component[position + 1 :]
        ]
        records.append(
            {
                "label": category_for(members[0]),
                "description": "Groupe visuel mutual-kNN" if len(members) > 1 else "Photo isolee",
                "confidence": sum(pair_scores) / len(pair_scores) if pair_scores else None,
                "photos": members,
            }
        )
    return records
