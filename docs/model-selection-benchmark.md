# Benchmark local des modeles

## Objectif

Ce protocole choisit les modeles sur des mesures reproductibles plutot que sur
quelques captures d'ecran. Tous les calculs restent locaux et chaque modele
travaille sur le meme instantane d'images.

Le benchmark ne modifie ni la collection Qdrant de production ni les poids
TinyCLIP existants. Les artefacts temporaires sont ecrits dans
`ml/evaluation/local/`, ignore par Git.

## Architecture evaluee

```text
Import d'une image
  -> Florence 2, asynchrone: caption detaillee, objets, regions, OCR
  -> SigLIP 2: vecteur multimodal image
  -> GTE multilingual: vecteurs des documents visuels, sans moyenne
  -> BM25: index lexical des memes documents
  -> metadonnees: personne, album, date, lieu

Requete
  -> filtres explicites du frontend
  -> Qwen3 1.7B local, optionnel: JSON structure
  -> rappel SigLIP 2 + GTE + BM25
  -> fusion RRF des rangs
  -> mMARCO MiniLM: reranking textuel de 50 candidats
  -> seuil calibre: nombre variable de resultats
  -> SmolVLM, optionnel: verification des seuls cas ambigus
```

Les vecteurs image et texte ne sont jamais moyennes. Ils restent des
representations nommees independantes, puis leurs listes sont fusionnees par
RRF. Cela conserve les signaux fins et evite de comparer directement un score
cosinus avec un score BM25.

## Experiences

| ID | Pipeline | Question mesuree |
|---|---|---|
| A | TinyCLIP | baseline CPU actuelle |
| B | SigLIP 2 | gain du nouvel encodeur multimodal |
| C | SigLIP 2 + GTE + BM25 + RRF | gain du rappel hybride structure |
| D | C + Qwen parser + MiniLM | reduction des faux positifs sans relire les pixels |
| E | C + SmolVLM | gain marginal d'une verification visuelle locale |

La version E n'est retenue que si son gain de precision justifie sa latence.
Sur la machine 8 Gio sans GPU, elle est destinee d'abord a l'evaluation hors
ligne et aux requetes ambigues.

## Jeu d'evaluation

`ml/evaluation/product_benchmark_suite.json` contient 60 intentions couvrant :

- objets simples et composes ;
- actions, relations spatiales, comptage et negations ;
- paires francais/anglais ;
- personnes, dates, lieux et albums ;
- recherche image vers image.

Les 10 references image doivent etre choisies dans l'instantane avant
l'annotation. Pour chaque requete, le pool est l'union aveugle des 50 premiers
candidats de tous les systemes. L'annotateur attribue `0`, `1` ou `2` sans voir
le modele source. Une requete sans resultat est valide seulement si
`annotation_status` vaut `complete`.

Le split de calibration (40 %) sert aux seuils. Le split test (60 %) n'est
utilise qu'une fois pour la decision. Un minimum de 1 000 images detecte les
problemes evidents ; 5 000 images sont recommandees avant le choix produit.

## Metriques

Le classement est mesure par `Recall@5/10/20/50`, precision, Average Precision
et `nDCG@10`. La sortie produit de taille variable est mesuree par precision,
rappel, F1 et exactitude des requetes sans correspondance.

Chaque etape publie aussi le nombre de candidats, le rappel conserve et les
pertinents perdus. Les mesures operationnelles couvrent temps d'indexation par
photo, latence p50/p95, memoire RSS, chargement des modeles et taux de JSON
structure valide.

Un cutoff metrique n'est jamais une limite produit. Le rappel est mesure a
plusieurs profondeurs, puis un seuil calibre decide si la sortie contient 0,
3, 17 ou davantage d'images.

## Execution

Depuis la racine, avec le kernel Conda du projet :

```powershell
& 'C:\Users\choun\miniconda3\envs\env\python.exe' `
  scripts\provision_embedding_model.py `
  --model-id siglip2-base-patch16-224 --accept-license

& 'C:\Users\choun\miniconda3\envs\env\python.exe' `
  scripts\provision_embedding_model.py `
  --model-id microsoft-florence-2-base-ft --accept-license
```

Provisionner de la meme facon `gte-multilingual-base` et
`mmarco-mminilmv2-l12-h384-v1`. Pour Qwen :

```powershell
ollama pull qwen3:1.7b
```

Ouvrir ensuite
`notebooks/recherche_textuelle_texte_image/04_selection_modeles_locale.ipynb`
et executer les sections dans l'ordre. Le notebook donne les commandes exactes,
les controles de preflight et les planches de resultats.

## Regles de decision

Le challenger doit conserver au moins 95 % de rappel dans le pool de 50 et 90 %
apres filtrage. La perte de rappel introduite par un juge ne doit pas depasser
2 points. La voie interactive sans juge doit rester sous 2 secondes au p95 et
sous 4 Gio de RAM sur la machine de reference.

Un modele ne passe a `approved_for_production: true` dans
`ml/model_registry.json` qu'apres validation des metriques, de la licence, des
checksums, du budget memoire et de la procedure de reindexation.

## Resultats smoke du 14 aout 2026

Ces mesures valident le runtime, pas encore la pertinence globale :

| Composant | Resultat CPU local |
|---|---|
| TinyCLIP | 100 images, 0,093 s/image, environ 496 Mio RSS |
| SigLIP 2 | 100 images sous Transformers 4.49, 0,637 s/image, environ 1,22 Gio RSS |
| Florence 2 | 1 image, 4 taches en 51,5 s, environ 1,45 Gio RSS |
| SigLIP + GTE + BM25 | chemin complet execute, environ 2,32 Gio RSS |
| mMARCO MiniLM | 50 jugements a un candidat, environ 259 ms/requete apres chargement |
| Qwen3 1.7B | run chaud: JSON 100 %, 26,0 s/requete, rappel concept 88,9 %, filtres 95,6 % |

Qwen3 1.7B echoue donc le budget interactif CPU et reste hors du chemin produit.
Les filtres controles du frontend sont autoritaires. Le benchmark A/B/C/D sur
1 000 puis 5 000 images et les annotations humaines restent necessaires avant
d'approuver SigLIP, Florence, GTE ou MiniLM.

Le controle visuel des runs A/B sur 100 images montre que les deux modeles
echouent encore sur `people are playing football`: ils remontent tennis,
baseball ou personnes tenant des disques. Pour `food on a table with no people`,
les bons repas arrivent en tete mais des tables vides et des scenes avec une
personne subsistent. Ce resultat justifie le rappel hybride, le traitement
explicite des negations et un seuil de non-correspondance calibre.

## Sources techniques

- SigLIP 2 officiel : https://huggingface.co/google/siglip2-base-patch16-224
- Florence 2 officiel : https://huggingface.co/microsoft/Florence-2-base-ft
- GTE multilingual officiel : https://huggingface.co/Alibaba-NLP/gte-multilingual-base
- mMARCO MiniLM : https://huggingface.co/cross-encoder/mmarco-mMiniLMv2-L12-H384-v1
- Structured Outputs Ollama : https://docs.ollama.com/capabilities/structured-outputs
- Requetes hybrides Qdrant : https://qdrant.tech/documentation/search/hybrid-queries/
- Representations multiples Qdrant : https://qdrant.tech/documentation/tutorials-search-engineering/multi-representation-search/
