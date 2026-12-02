# ADR 0001 — Protocole d'évaluation du retrieval multimodal

- Statut : accepté
- Date : 2026-12-02

## Contexte

Les choix de modèles reposaient sur des runs smoke (100 images) et sur des
pertinences dérivées des captions BLIP, c'est-à-dire du même signal que
certains moteurs évalués. Le jeu produit de 60 intentions attend toujours des
annotations humaines. Il fallait une mesure reproductible, indépendante des
moteurs et disponible tout de suite, sur la machine cible (CPU 4 cœurs,
15 Gio).

## Décision

1. **Vérité terrain humaine.** Le benchmark principal est construit sur COCO
   val2017. Pour chacune des 1 000 images tirées avec une graine fixe
   (`seed=2026`), une des cinq captions *humaines* devient la requête ; l'image
   qu'elle décrit est la seule pertinente (protocole « COCO 1K » de la
   littérature texte-image).
2. **Trois familles de requêtes** pour coller au produit francophone :
   `en_caption` (caption humaine), `fr_caption` (traduction fidèle),
   `fr_short` (2 à 6 mots, comme une saisie utilisateur). Les variantes
   françaises sont générées une seule fois par LLM, gelées dans
   `ml/evaluation/datasets/` et vérifiées par échantillonnage ; elles ne font
   que reformuler la caption humaine.
3. **Indépendance documents / labels.** Les captions indexées viennent d'un
   captionneur indépendant (BLIP local, Gemini opt-in, VLM Ollama), jamais des
   captions humaines.
4. **Métriques** : nDCG@10 (principale), R@1/5/10, MRR@10, R@100 (plafond de
   rappel du pool de reranking), latence de requête et coût d'indexation par
   image. Les différences entre systèmes sont testées par bootstrap apparié
   (IC 95 %) sur les requêtes.
5. **Cache et traçabilité.** Les embeddings sont mis en cache par système
   (`data/eval_cache/`, ignoré par Git) ; les rapports JSON/Markdown sont
   versionnés dans `reports/benchmarks/`.

## Conséquences

- Toute modification du ranking doit publier son delta nDCG@10 par famille de
  requêtes (gabarit de PR).
- COCO reste un proxy : photos grand public, une seule image pertinente par
  requête. Le jeu produit annoté (60 intentions, pertinences multiples,
  requêtes sans réponse) reste nécessaire avant une mise en production
  commerciale.
- Les requêtes françaises dérivées d'une traduction sont plus « propres » que
  de vraies saisies ; `fr_short` atténue ce biais sans le supprimer.

## Reproduire

```powershell
python scripts\download_coco_val2017.py
python -m ml.evaluation.coco_benchmark            # jeu gelé déjà versionné
python -m ml.evaluation.caption_corpus --dataset ml\evaluation\datasets\coco_val2017_1k.json --provider gemini
python -m ml.evaluation.run_benchmark --dataset ml\evaluation\datasets\coco_val2017_1k.json --channels img:siglip2 bm25:gemini
```
