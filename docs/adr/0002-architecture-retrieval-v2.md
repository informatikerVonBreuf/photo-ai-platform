# ADR 0002 — Architecture de retrieval v2 : SigLIP 2 + canal légendes multilingue

- Statut : accepté
- Date : 2026-12-03
- Mesures : `reports/benchmarks/coco_val2017_1k/` (protocole ADR 0001)

## Contexte

La v1 fusionnait par RRF un index lexical PostgreSQL et TinyCLIP (8 M de
paramètres, entraîné en anglais sur YFCC). Le produit est francophone et le
benchmark montre que TinyCLIP s'effondre en français : nDCG@10 de 0,597 en
anglais, 0,247 en français.

## Résultats déterminants (1 000 images, 3 000 requêtes, nDCG@10)

| Système | EN | FR traduit | FR court |
| --- | --- | --- | --- |
| v1 : TinyCLIP + lexical (légendes Gemini) | 0,669 | 0,454 | 0,443 |
| TinyCLIP seul | 0,597 | 0,247 | 0,247 |
| SigLIP 2 seul | 0,814 | 0,760 | 0,702 |
| BM25 sur légendes Gemini | 0,588 | 0,595 | 0,558 |
| Légendes Gemini + EmbeddingGemma | 0,792 | 0,779 | 0,714 |
| SigLIP 2 + lexical (RRF 1:1) | 0,742 | 0,727 | 0,682 |
| SigLIP 2 + légendes + lexical (RRF 1:1:1) | 0,776 | 0,762 | 0,717 |
| **SigLIP 2 + légendes (RRF 1:1)** | **0,836** | **0,807** | **0,744** |
| Local seul : SigLIP 2 + légendes BLIP + BM25 | 0,606 | 0,620 | 0,571 |

Poids RRF choisis sur le split de calibration (40 %), mesurés une fois sur le
test (60 %) : image 1, légendes 1, lexical 0 → nDCG@10 test 0,789 ; poids
égaux 1:1:1 → 0,746. Un poids lexical de 0,1 coûte moins de 0,5 point.

Échelle des scores : la médiane du cosinus de l'image pertinente vaut 0,131
avec SigLIP 2 (contre ~0,3 avec TinyCLIP). Le seuil v1 de 0,28 aurait vidé
les résultats ; la calibration donne 0,078 et une marge relative de 0,04
(93 % du rappel conservé, 8 résultats en moyenne contre ~160 pour TinyCLIP à
rappel égal).

## Décision

1. **Encodeur image : SigLIP 2 base/16-224** à la place de TinyCLIP
   (`EMBEDDING_RUNTIME=transformers_siglip`), collection Qdrant dédiée et
   migration par `POST /api/v1/index/images/reindex`.
2. **Canal « légendes » dense** : descriptions IA + utilisateur encodées par
   **EmbeddingGemma 300M** via Ollama (préfixes de tâche de la fiche modèle),
   collection Qdrant séparée (`photos_caption_v1`).
3. **RRF pondérée** : `{"lexical": 0.1}`. Le lexical reste indispensable
   pour ce que COCO ne mesure pas (noms d'albums, fichiers, tags saisis) et
   comme preuve textuelle, mais ne pilote plus le classement.
4. **Politique de preuve textuelle** élargie à la preuve sémantique (canal
   légendes au-dessus du seuil calibré) : les synonymes et correspondances
   inter-langues ne sont plus éliminés.
5. **Mode 100 % local** : SigLIP 2 seul (+ lexical à 0,1). Les légendes BLIP
   *dégradent* la fusion ; un canal légendes local n'est activé qu'avec un
   captionneur au moins aussi bon (voir ADR 0003).

## Conséquences

- +17 à +35 points de nDCG@10 par rapport à la v1 selon la langue.
- Indexation plus coûteuse (SigLIP 2 ~0,6 s/image sur le CPU cible, en tâche
  de fond) ; requête : un encodage texte SigLIP 2 + un embedding EmbeddingGemma.
- Les seuils et poids sont liés à l'encodeur : tout changement de modèle
  impose de relancer `calibrate_thresholds` et la grille de poids.
- Le canal légendes dépend de la qualité du captionneur : la valeur ajoutée
  mesurée vient des légendes Gemini (opt-in).
