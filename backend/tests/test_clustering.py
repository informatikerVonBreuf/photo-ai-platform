from backend.app.clustering import category_for, cluster_photos


def photo(photo_id: str, caption: str) -> dict[str, object]:
    return {"id": photo_id, "caption": caption, "tags": [], "url": f"/media/{photo_id}.jpg"}


def test_category_uses_caption_and_tags() -> None:
    assert category_for(photo("1", "A dog running in a park")) == "Animaux"


def test_mutual_knn_groups_similar_photos_inside_same_category() -> None:
    photos = [photo("1", "a dog"), photo("2", "another dog"), photo("3", "a car")]
    clusters = cluster_photos(
        photos,
        {"1": [1.0, 0.0], "2": [0.99, 0.01], "3": [1.0, 0.0]},
        top_k=1,
        threshold=0.9,
    )
    assert [item["id"] for item in clusters[0]["photos"]] == ["1", "2"]
    assert clusters[0]["label"] == "Animaux"
    assert clusters[1]["label"] == "Vehicules"


def test_singletons_are_kept_when_similarity_is_too_low() -> None:
    photos = [photo("1", "a dog"), photo("2", "another dog")]
    clusters = cluster_photos(
        photos,
        {"1": [1.0, 0.0], "2": [0.0, 1.0]},
        threshold=0.9,
    )
    assert len(clusters) == 2
    assert all(cluster["description"] == "Photo isolee" for cluster in clusters)
