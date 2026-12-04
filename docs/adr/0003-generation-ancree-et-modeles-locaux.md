# ADR 0003 — Génération ancrée et revue des modèles locaux (Ollama)

- Statut : accepté
- Date : 2026-12-03
- Mesures : `reports/benchmarks/coco_val2017_1k/answers.json`

## Contexte

Multipix devait répondre à des questions sur la photothèque (« As-tu une
photo de girafes sous un arbre ? ») sans inventer de photo. La machine cible
n'a pas de GPU ; plusieurs modèles Ollama étaient installés sans évaluation.

## Protocole

`ml/evaluation/answer_benchmark.py` appelle le module de production
`backend/app/answer.py` avec les mêmes fiches de preuve pour chaque modèle
(retrieval v2, 8 fiches) :

- 24 questions **avec réponse**, construites à partir des requêtes
  `fr_short` gelées ; la photo décrite par la caption humaine doit être citée ;
- 9 questions **sans réponse** sur des concepts absents de toutes les
  légendes humaines et machine du corpus (11 concepts candidats ont été
  écartés car présents) ; le modèle doit répondre `found=false`.

## Résultats

| Métrique | Gemma 4 E2B (local) | Qwen3 1.7B (local) | Gemini 3.5 flash-lite (cloud) |
| --- | --- | --- | --- |
| Photo attendue citée, quand retrouvée | **0,85** | 0,70 | 0,80 |
| Abstention correcte (sans réponse) | 0,89 | 0,00 | **1,00** |
| « Trouvé » inventé (sans réponse) | 0,11 | 0,78 | **0,00** |
| Citations invalides | 0,00 | 0,00 | 0,00 |
| JSON invalide | 0,00 | 0,15 | 0,00 |
| Latence p50 / p95 | 30 s / 38 s | 50 s / 60 s | **0,7 s / 0,9 s** |

Le retrieval retrouve la photo attendue dans les 8 fiches pour 83 % des
questions : c'est le plafond de la citation.

Captionneurs locaux testés (8 images, CPU cible) :

| Modèle | Temps / image | Qualité |
| --- | --- | --- |
| Gemma 4 E2B (Ollama) | ~10 s | **faux** : décrit des motifs abstraits, l'image n'est pas vue correctement par ce build |
| Qwen3-VL 2B (Ollama) | ~100 s | légendes vides (budget de tokens consommé par le raisonnement) |
| Gemini 3.5 flash-lite (cloud) | 2,4 s (8 en parallèle) | légendes FR/EN détaillées, 0 refus sur 1 000 |

## Décision

1. **Réponses locales : Gemma 4 E2B** (`ANSWER_MODEL=gemma4:e2b`), sortie JSON
   contrainte, citations validées. Gemini reste un rôle opt-in
   (`ANSWER_PROVIDER=gemini`) pour un usage interactif rapide.
2. **Captions** : Gemini (opt-in) est le seul captionneur validé. En mode
   100 % local, le canal légendes n'indexe que les descriptions saisies par
   l'utilisateur ; la recherche repose sur SigLIP 2 (ADR 0002).
3. **Nettoyage Ollama** : sont supprimés les modèles dominés sur cette machine
   (re-téléchargeables) :
   - `llama3.1:8b` : 183 s par réponse, 4,9 Go ;
   - `qwen3:1.7b` : 78 % de réponses positives inventées, 15 % de JSON invalide ;
   - `qwen3-embedding:0.6b`, `nomic-embed-text` : voir ADR 0002 ;
   - `qwen3-vl:2b` : 100 s par image sans sortie exploitable.
   Restent `embeddinggemma:300m` et `gemma4:e2b`.

## Conséquences

- Une réponse locale prend ~30 s sur CPU : l'interface l'annonce (modèle et
  latence affichés) ; la recherche elle-même reste interactive.
- Le taux d'abstention de Gemma 4 (89 %) n'est pas parfait : la validation
  des citations empêche de citer une photo non retrouvée, mais pas de
  qualifier à tort une photo proche. Le juge VLM (pixels) est le recours pour
  les cas critiques.
- Pistes : réduire les fiches (8 → 5) pour diviser la latence de lecture du
  prompt, évaluer SmolVLM (déjà déployé pour le juge) comme captionneur local
  asynchrone, et réévaluer les VLM 2–4 B sur une machine avec GPU.
