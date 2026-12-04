# Architecture du RAG multimodal (v2.1)

Ce document décrit le système de recherche et de réponse de Multipix tel
qu'il est implémenté, les raisons de chaque choix et les mesures qui les
justifient. Les décisions sont tracées dans [`docs/adr/`](adr/README.md) ;
les chiffres viennent de `reports/benchmarks/` et se reproduisent avec
`ml/evaluation/` (protocole : [ADR 0001](adr/0001-protocole-evaluation-retrieval.md)).

## Contraintes de conception

| Contrainte | Conséquence |
| --- | --- |
| Machine cible : CPU 4 cœurs / 8 threads, 15 Gio, pas de GPU | modèles < 1 Md de paramètres, indexation en tâche de fond, rien de lourd au moment de la requête |
| Utilisateurs francophones, photos sans texte | encodeurs **multilingues** ; le français ne doit pas être un cas dégradé |
| Local par défaut, cloud opt-in par rôle | chaque rôle a une implémentation locale ; le cloud est déclaré dans `/api/v1/system/privacy` |
| Résultats de taille variable | seuils calibrés plutôt qu'un top-k fixe ; une requête peut légitimement ne rien renvoyer |

## Vue d'ensemble

```mermaid
flowchart TB
    subgraph ingest[Indexation, asynchrone]
        U[Import photo] --> J1[INGEST_PHOTO<br/>worker]
        J1 --> S2[SigLIP 2<br/>vecteur image]
        S2 --> QI[(Qdrant<br/>photos_siglip2_v1)]
        J1 --> MD[EXIF : date, GPS<br/>géocodage hors ligne]
        MD --> PG
        U --> J2[ENRICH_PHOTO<br/>enricher]
        J2 --> CAP[Légende FR/EN + tags<br/>Gemini opt-in]
        CAP --> PG[(PostgreSQL<br/>tsvector)]
        CAP --> J3[INDEX_CAPTION<br/>worker]
        EDIT[Édition manuelle<br/>légende / tags] --> J3
        J3 --> EG[EmbeddingGemma 300M<br/>via Ollama]
        EG --> QC[(Qdrant<br/>photos_caption_v1)]
    end

    subgraph query[Recherche, interactive]
        Q[Requête FR/EN] --> QP[Analyse par règles<br/>dates, fêtes, lieux]
        QP -->|date/lieu seuls| MF[Photos correspondantes<br/>réponse exacte]
        QP --> C1[Canal image<br/>SigLIP 2 texte]
        QP --> C2[Canal légendes<br/>EmbeddingGemma]
        QP --> C3[Canal lexical<br/>PostgreSQL]
        QP --> C4[Canal métadonnées<br/>poids 2]
        C1 --> RRF[RRF pondérée<br/>1 : 1 : 0,1 : 2]
        C2 --> RRF
        C3 --> RRF
        C4 --> RRF
        RRF --> EV[Politique de preuve<br/>lexicale ou sémantique]
        EV --> JG{Vérification VLM ?}
        JG -->|option| VLM[Juge pixels<br/>SmolVLM / Gemini]
        JG -->|non| R[Résultats]
        VLM --> R
    end

    subgraph ask[Réponse ancrée, /api/v1/ask]
        QQ[Question] --> AG{combien / quand ?}
        AG -->|oui| AGG[Agrégation exacte<br/>par le code]
        AG -->|non| RW[Réécriture<br/>question → requête]
        RW --> query
        R --> CARDS[Fiches P1..Pn<br/>légendes, tags, albums]
        CARDS --> LLM[LLM, sortie JSON contrainte<br/>Ollama ou Gemini opt-in]
        LLM --> VAL[Validation des citations<br/>abstention si aucune preuve]
        VAL --> A[Réponse + photos citées]
    end
```

## Les trois canaux de rappel

**Image (SigLIP 2).** Encodeur dual texte-image entraîné avec une perte
sigmoïde sur des données multilingues. Il compare directement la requête aux
pixels : c'est le canal le plus robuste quand aucune description n'existe.
Le texte est complété à 64 tokens (`padding="max_length"`), comme à
l'entraînement ; un padding dynamique dégrade silencieusement les vecteurs.

**Légendes (EmbeddingGemma).** Les descriptions générées (et celles saisies
par l'utilisateur) sont encodées par un embedder texte multilingue, avec les
préfixes de tâche asymétriques de la fiche modèle
(`task: search result | query:` / `title: none | text:`). Ce canal apporte
ce que l'encodeur image voit mal : actions, relations, comptes, contexte.
Les représentations restent séparées (collections distinctes) et ne sont
jamais moyennées : la fusion se fait sur les rangs.

**Lexical (PostgreSQL).** Correspondance exacte sur noms de fichiers, tags,
albums et légendes. Faible sur des descriptions libres, il est conservé avec
un poids de 0,1 pour les noms propres et comme preuve textuelle.

## Dates, lieux et questions d'agrégation (ADR 0004)

Une photothèque personnelle porte une structure que COCO n'a pas : la date
et le lieu de chaque photo. Sur PhotoBench (trois albums réels), les
embeddings, même enrichis de légendes contenant la date et le lieu, ne
retrouvent quasiment rien sur « photos de novembre 2022 » ou « photos à
Nankin » (nDCG@10 ≈ 0,07).

- **À l'import**, le worker lit l'EXIF (date locale, fuseau, GPS, appareil)
  et traduit le GPS en hiérarchie de lieux hors ligne (GeoNames : localité,
  quartier, district, département/préfecture, région, pays). Sans frontières
  dans GeoNames, les districts voisins plausibles sont gardés en second rang.
- **À la requête**, un analyseur par règles (< 1 ms) extrait dates, mois,
  saisons, fêtes (dépendantes du pays de la photo) et lieux, uniquement parmi
  les lieux présents dans la bibliothèque. Une requête qui n'est qu'une date
  ou un lieu renvoie exactement les photos correspondantes ; sinon, ces
  photos forment un canal de fusion de poids 2 ; si aucune photo ne
  correspond, la réponse est vide.
- **Dans `/ask`**, « combien », « quand », « première / dernière fois » sont
  des agrégations : le code compte et date les photos correspondantes,
  sans LLM, et cite des photos à l'appui.

Résultat sur PhotoBench : nDCG@10 0,446 → 0,616 en anglais, 0,410 → 0,579
en français (+0,17, IC95 [+0,13 ; +0,21]).

## Fusion et sortie de taille variable

La **Reciprocal Rank Fusion** combine les rangs sans comparer des scores
d'échelles différentes (cosinus SigLIP, cosinus EmbeddingGemma, rang
PostgreSQL). Les poids ont été choisis sur le split de calibration
(ADR 0002).

Chaque canal dense applique ensuite un **seuil absolu et une marge relative
calibrés** sur le benchmark (`ml/evaluation/calibrate_thresholds.py`) : la
sortie contient 0, 3 ou 40 photos selon la requête, pas un top-k arbitraire.

La **politique de preuve textuelle** retire les candidats qui ne viennent
que du canal image dès qu'une preuve textuelle existe. Une preuve est
lexicale (les concepts de la requête apparaissent dans les descriptions) ou
sémantique (le canal légendes a retrouvé la photo au-dessus de son seuil).

Le **juge VLM** (optionnel, case « Vérification ») regarde les pixels des
survivants et rejette les faux positifs. C'est un vérificateur de précision,
pas un moteur de rappel.

## Génération ancrée

`POST /api/v1/ask` réutilise tout le pipeline de recherche, puis construit
des **fiches de preuve** numérotées (`P1..Pn`) à partir des photos
retrouvées. Le modèle reçoit la question et les fiches, jamais les chemins
ni d'autres données, et doit répondre en **JSON contraint par schéma**
(`found`, `answer`, `photos`) :

- les citations sont **validées** contre les fiches envoyées ; une étiquette
  inconnue est signalée dans `invalid_citations` ;
- une réponse positive sans citation valide est rétrogradée en abstention ;
- les fiches sont présentées comme des données, et la question est
  échappée : une consigne cachée dans une légende n'est pas exécutée.

Le modèle par défaut (Gemma 4 E2B) tourne localement via Ollama — de préférence l'Ollama natif de l'hôte (`OLLAMA_URL=http://host.docker.internal:11434`), qui dispose de toute la RAM ; Gemini est un rôle cloud
opt-in comme les autres (`ANSWER_PROVIDER=gemini`), texte uniquement.

## Ce qui a été mesuré puis écarté

| Option | Résultat | Décision |
| --- | --- | --- |
| TinyCLIP | nDCG@10 FR 0,247 | remplacé par SigLIP 2 |
| Fusion RRF à poids égaux avec le lexical | -4,3 points de nDCG@10 | lexical à 0,1 |
| Légendes BLIP (local) dans la fusion | dégrade SigLIP 2 seul | désactivé en mode local |
| GTE multilingual base (légendes) | inférieur à EmbeddingGemma, plus lent | écarté |
| Moyenne des vecteurs image + texte | perd les signaux fins (benchmarks précédents) | jamais de moyenne |

Les chiffres complets, y compris Qwen3-Embedding, Nomic et le reranking
cross-encoder, sont dans
[`reports/benchmarks/coco_val2017_1k/`](../reports/benchmarks/coco_val2017_1k/).

## Performances mesurées sur la machine cible

| Étape | Mesure |
| --- | --- |
| Recherche texte (3 canaux + fusion), 30 requêtes FR | p50 1,07 s, p95 1,53 s |
| Encodage texte SigLIP 2 (conteneur, 4 threads) | ~540 ms |
| Embedding requête EmbeddingGemma | ~90–250 ms |
| Analyse de la requête (dates, lieux) | p50 0,9 ms |
| Réponse ancrée Gemma 4 E2B (8 fiches, consigne concise) | p50 22,8 s ; photos affichées dès ~1 s (`/ask/stream`) |
| Question « combien / quand » | réponse exacte sans LLM, quelques ms |
| Réponse ancrée Gemini flash-lite (opt-in) | p50 0,7 s |

La quantification dynamique int8 de la tour texte SigLIP 2 divise sa
latence par deux mais déforme les vecteurs (cosinus 0,77–0,95 avec fp32) :
rejetée, les seuils et le classement mesurés ne seraient plus valides.

## Limites connues

- COCO est un proxy : une seule image pertinente par requête, photos grand
  public. PhotoBench (albums réels) le complète depuis l'ADR 0004, mais ses
  albums sont chinois et ses requêtes françaises sont traduites : aucun jeu
  de photothèque française annotée n'existe encore.
- Les visages ne sont pas indexés (biométrie) ; sur PhotoBench, un oracle
  de visages ajouterait encore +0,05 nDCG@10.
- Le canal légendes vaut ce que vaut le captionneur ; le gain mesuré repose
  sur Gemini (opt-in).
- Sur la machine cible, le gestionnaire de mémoire de WSL/Docker peut
  retenir plusieurs gigaoctets ; limiter la mémoire de la VM
  (`.wslconfig`) évite le thrashing pendant l'indexation.
