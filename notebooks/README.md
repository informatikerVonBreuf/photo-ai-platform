# Notebooks

Les notebooks sont organises par capacite produit.

```text
notebooks/
  recherche_image_image/
  recherche_textuelle_texte_image/
  clustering_images/
```

## Recherche image -> image

Notebook de reference:

```text
notebooks/recherche_image_image/01_filter_by_image_insightface_qdrant.ipynb
```

Ce notebook est conserve car il implemente un filtre par image base sur les
visages avec InsightFace, FAISS et Qdrant. Il est particulierement important
pour le produit: retrouver les photos ou une personne apparait.

Notebook de benchmark/production:

```text
notebooks/recherche_image_image/02_benchmark_image_image_strategies.ipynb
```

Le notebook `02` lit le rapport du runner actuel et compare la similarite
visuelle generale avec l'hybride image+caption.

## Recherche texte -> image

Notebook de recherche:

```text
notebooks/recherche_textuelle_texte_image/01_recherche_textuelle_rrf_llm_from_original.ipynb
```

Notebook de benchmark/production:

```text
notebooks/recherche_textuelle_texte_image/02_benchmark_texte_image_open_source.ipynb
```

Notebook d'evaluation produit:

```text
notebooks/recherche_textuelle_texte_image/03_evaluation_rag_multimodal.ipynb
```

Notebook de selection des modeles locaux:

```text
notebooks/recherche_textuelle_texte_image/04_selection_modeles_locale.ipynb
```

Le notebook `02` execute le runner actuel `ml/experiments/artifact_benchmark.py`
et compare les canaux BM25, OpenCLIP, RRF, linear fusion et deux-stage rerank.
Le notebook `03` calcule les metriques par etape a partir de qrels humains et
visualise la perte de rappel entre RRF, juge et sortie finale.
Le notebook `04` recalcule TinyCLIP et SigLIP 2 sur le meme corpus, ajoute
Florence 2, GTE, BM25, RRF et un juge textuel, puis genere un pool d'annotation
aveugle. Il est le notebook de decision pour le futur index de production.
Par defaut, il analyse les artefacts existants sans recharger les modeles. Le
commutateur explicite `REBUILD_ARTIFACTS` active la reconstruction separee de
Florence et des runs A/B/C/D. La creation, le suivi et l'application du pool
d'annotation restent trois etapes distinctes afin qu'une annotation incomplete
ne soit jamais interpretee comme une erreur du pipeline.

## Clustering

Notebook de recherche:

```text
notebooks/clustering_images/01_clustering_thematique_from_original.ipynb
```

Notebook de benchmark/production:

```text
notebooks/clustering_images/02_benchmark_clustering_metadata_graph.ipynb
```

Le notebook `02` utilise le clustering graphe du runner actuel:

```text
metadata/category buckets
-> mutual kNN
-> visual/token consistency
-> connected components
```

## Regle importante

Les notebooks de recherche restent disponibles. Les notebooks `02` servent de
pont vers une implementation production plus maintenable.
