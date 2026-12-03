# ADR 0004 — Métadonnées de prise de vue, compréhension des requêtes et réponses exactes

- Statut : accepté
- Date : 2026-12-04
- Mesures : `reports/benchmarks/photobench/`, `reports/benchmarks/fusion_weights_by_language.json`,
  `reports/benchmarks/coco_val2017_1k/{answers_cards8,answers_cards4,answers_cards8_concise,judge_listwise}.json`

## Contexte

Le benchmark COCO (ADR 0001) ne contient ni date, ni GPS, ni personne
récurrente : il mesure la correspondance texte-image, pas la recherche dans
une photothèque personnelle. Une revue de l'état de l'art (systèmes du
Lifelog Search Challenge, PhotoBench KDD 2026, Google Ask Photos, Immich,
LibrePhotos) indiquait que les gains restants viennent de la structure des
photos personnelles (quand, où, qui) plutôt que de l'encodeur.

Sept pistes ont été testées : un benchmark réaliste (0), les métadonnées
EXIF + lieux comme filtres (1), les métadonnées converties en texte (2), un
`/ask` plus rapide (3), des réponses exactes aux questions d'agrégation (4),
des poids de fusion par langue (5) et un juge VLM listwise (6).

## Protocole

**PhotoBench** (arXiv 2603.01493, KDD 2026, CC BY-NC 4.0) : 3 albums réels
(1 047 à 1 466 photos, 2017-2025, 83 % géolocalisées), 300 requêtes de
validation avec vérité terrain exhaustive dont 30 sans réponse, classées par
source : V (visuel), M (métadonnées : date, lieu), F (visages) et leurs
combinaisons. Les vecteurs SigLIP 2 base/16-224 fournis sont identiques aux
nôtres (cosinus 0,9999 vérifié sur les images d'exemple), le canal image
mesuré est donc exactement celui de Multipix. Le canal légendes utilise les
vecteurs Qwen3-Embedding-0.6B des légendes GPT-4o du benchmark (substitut :
les légendes elles-mêmes ne sont pas publiées). Les 300 requêtes ont été
traduites en français par Gemini (texte seul, jamais les photos) ; la
traduction reste dans `data/` et n'est pas redistribuée.

Les filtres, le géocodage et l'analyseur sont les modules de production
(`backend/app/query_parser.py`, `geo.py`, `holiday_calendar.py`) : le
benchmark mesure le code livré. Intervalles de confiance : bootstrap apparié
(4 000 tirages).

## Résultats

### Étapes 0-1 : filtres date/lieu (nDCG@10, 270 requêtes avec réponse)

| Système | EN | FR | Requêtes avec M (EN / FR) | Visuelles seules (EN / FR) | Abstention, 30 sans réponse |
| --- | --- | --- | --- | --- | --- |
| v2 (SigLIP 2 + légendes, RRF) | 0,446 | 0,410 | 0,295 / 0,278 | 0,564 / 0,513 | 0 % |
| Filtre strict | 0,613 | 0,581 | 0,666 / 0,665 | 0,572 / 0,516 | 17 % |
| **Hybride (retenu)** | **0,616** | **0,579** | **0,672 / 0,657** | 0,572 / 0,518 | 17 % |
| Filtre + visages (oracle, non livré) | 0,666 | 0,626 | — | — | — |

Gain de l'hybride sur v2 : **+0,170 [+0,129 ; +0,213]** en anglais,
**+0,168 [+0,130 ; +0,210]** en français. Sur les requêtes purement
date/lieu (M), le nDCG@10 passe de 0,07 à 0,81 (EN) et de 0,11 à 0,81 (FR).
L'analyse d'une requête prend 0,9 ms (p50).

*Hybride* : une requête qui n'est qu'une date et/ou un lieu renvoie
exactement les photos correspondantes ; une requête qui décrit aussi quelque
chose de visuel garde les canaux habituels et ajoute les photos
correspondantes comme canal de fusion de poids 2 (une photo sans GPS ou un
lieu mal reconnu n'est donc pas perdu) ; des critères qui ne correspondent à
aucune photo donnent une réponse vide. Le filtre strict fait jeu égal mais
élimine les photos sans métadonnées.

Erreurs corrigées pendant la mesure (et couvertes par des tests) :
« Chiang Mai » lu comme le mois de mai, « sapin de Noël » lu comme le
25 décembre, prénoms pris pour des lieux (« Xiao Chen »), districts
attribués au mauvais centre (GeoNames n'a pas de frontières : les districts
voisins plausibles sont acceptés en second rang, +0,009).

### Étape 2 : métadonnées converties en texte — rejeté

Ajouter un canal « date + lieu en texte » (EmbeddingGemma) : +0,008
[−0,010 ; +0,027] au poids 0,5, −0,029 au poids 1. En BM25 : +0,031. Les
légendes de PhotoBench contiennent déjà date et lieu et ne font pourtant pas
mieux que SigLIP sur les requêtes M (R@10 7,9 contre 7,2 dans l'article) :
un embedding ne sait pas exprimer « en avril 2025 ». Le filtre gagne de
+0,17.

### Étape 5 : poids de fusion par langue — rejeté

Sur COCO avec les canaux de production, des poids choisis par langue sur le
split de calibration ne font pas mieux que les poids actuels sur le split
de test (EN +0,003 [−0,004 ; +0,010], FR 0,000). Sur PhotoBench (validation
croisée par album), le français préfère *moins* de poids pour les légendes
(+0,018), car les légendes du benchmark sont en anglais : l'hypothèse « le
français veut plus de légendes » est réfutée. Un seul jeu de poids.

### Étape 6 : juge VLM listwise — rejeté

COCO, 60 requêtes françaises courtes + 9 sans réponse, 16 candidats,
Gemini flash-lite :

| Juge | Bonne photo en tête | Bonne photo conservée | Faux positifs (sans réponse) | Latence p50 |
| --- | --- | --- | --- | --- |
| **Une photo par appel (actuel)** | **0,593** | **0,915** | 0 | 3,1 s |
| 16 verdicts en un appel | 0,593 | 0,797 | 0 | 3,9 s |
| Listwise (une liste ordonnée) | 0,475 | 0,712 | 0 | 2,3 s |

Le gain rapporté par arXiv 2610.28435 ne se reproduit pas : le juge
listwise rejette plus souvent la bonne photo. Le juge actuel est conservé.

### Étape 3 : latence de `/ask`

Gemma 4 E2B local, 20 questions avec réponse et 9 sans :

| Variante | Photo attendue citée | Abstention correcte | Latence p50 (lecture / écriture) |
| --- | --- | --- | --- |
| **8 fiches (actuel)** | **0,65** | 0,78 | 27,7 s (13,0 / 15,1) |
| 4 fiches | 0,50 | 0,89 | 18,9 s (7,0 / 11,3) |
| **8 fiches, réponse concise (retenu)** | **0,70** | **0,89** | **22,8 s** (13,1 / 9,7) |

Réduire les fiches coûte 15 points de citations : rejeté. Retenu : `/ask`
**à deux vitesses** (`POST /api/v1/ask/stream`, Server-Sent Events) — les
photos retrouvées s'affichent dès la fin de la recherche (~1 s), la réponse
rédigée suit. La consigne « 1 ou 2 phrases courtes, moins de 40 mots »
(au lieu de « 1 à 4 phrases ») réduit l'écriture de 15,1 à 9,7 s sans
perte (sur 20 + 9 questions, les écarts de qualité restent dans le bruit) :
elle devient la consigne de production.

### Étape 4 : questions « combien / quand »

33 questions générées depuis les métadonnées des albums (« Combien de
photos ai-je prises à Xiaoshan ? », « Quand suis-je allé à Handan pour la
première fois ? », « Combien de photos ai-je prises en avril 2025 ? »),
Gemma 4 E2B local (`reports/benchmarks/photobench/aggregation.json`) :

| Méthode | Réponses exactes | Latence p50 |
| --- | --- | --- |
| `/ask` actuel (8 fiches, date et lieu ajoutés aux fiches) | 1/33 (3 %) | 7,5 s |
| Filtres + 8 fiches + LLM | 8/33 (24 %), aucun compte juste | 12,2 s |
| **Agrégation par le code** | **33/33 (100 %)** | **0,3 ms** |

Un LLM qui ne voit que 8 fiches ne peut pas compter 332 photos ni trouver
la première visite parmi elles. Les questions par mois ont une vérité
terrain indépendante de notre code (6/6 pour l'agrégation, 0/6 pour le
LLM) ; pour les lieux, la vérité terrain utilise le même géocodage pour
toutes les méthodes : ce tableau compare les mécanismes de réponse, le
géocodage est mesuré par le benchmark de recherche.

## Décision

1. **Indexer la date de prise de vue et le GPS** (EXIF) à l'import, et les
   **noms de lieux** par géocodage inverse hors ligne (GeoNames, CC BY 4.0 ;
   noms de pays français CLDR). Aucun service externe n'est appelé.
2. **Analyser chaque requête par règles** (FR + EN) : dates explicites et
   relatives, saisons, fêtes (dépendantes du pays de la photo), lieux connus
   de la bibliothèque. Politique de recherche **hybride** ci-dessus.
3. **Répondre par le code** aux questions d'agrégation (« combien »,
   « quand », « première / dernière fois ») dans `/ask`, avec citations.
4. `/ask` en **deux temps** : preuves d'abord, réponse ensuite.
5. Rejeter : métadonnées en texte, poids par langue, juge listwise,
   réduction du nombre de fiches.

## Conséquences

- Nouvelles colonnes `photos.taken_at`, `latitude`, `longitude`,
  `place_keys`, `nearby_place_keys`, `place_label` et table `places` ;
  `POST /api/v1/index/metadata/backfill` pour les photos déjà importées.
- Le worker charge le gazetteer une fois (~8 s, ~1 ms par photo ensuite) ;
  sans fichiers GeoNames, seules les dates sont indexées.
- L'interface affiche les filtres compris (📅 / 📍) : un filtre mal reconnu
  est visible.
- Les visages restent hors périmètre (biométrie, consentement) ; l'oracle
  montre qu'ils apporteraient encore +0,05 nDCG@10, surtout sur les
  requêtes « avec Xiaotong », « mes photos ».
- Limites : PhotoBench est chinois (lieux, fêtes) ; la traduction française
  est automatique ; aucun benchmark de photothèque française n'existe.
