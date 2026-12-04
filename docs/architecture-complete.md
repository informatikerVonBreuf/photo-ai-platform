# Architecture complete de Multipix

> Note (décembre 2026) : la recherche et la génération ont évolué en v2 (SigLIP 2, canal légendes, `/api/v1/ask`). Voir [architecture-rag-multimodal.md](architecture-rag-multimodal.md) et les [ADR](adr/README.md) ; ce document reste la référence fonctionnelle de la v1.

Ce document decrit toutes les fonctionnalites de la plateforme, de bout en bout,
avec un exemple concret pour chacune. Il complete
`docs/architecture-fonctionnelle.md` (detail du perimetre local) et
`docs/gouvernance-donnees-ia.md` (regles d'usage des fournisseurs cloud).

Etat de reference : branche `feature/gemini-enrichment`, novembre 2026.

## 1. Principes

1. **Local par defaut.** Toutes les fonctionnalites marchent sans Internet :
   TinyCLIP pour les vecteurs, PostgreSQL pour le texte, SmolVLM (llama.cpp)
   pour le juge et l'assistant.
2. **Cloud opt-in, role par role.** Un fournisseur externe ne remplace un role
   que si `CLOUD_PROVIDERS_ALLOWED=true` **et** que le role est explicitement
   bascule (`ENRICHMENT_PROVIDER=gemini`, `VLM_JUDGE_PROVIDER=gemini`). L'hote
   doit figurer dans une liste blanche (`generativelanguage.googleapis.com`).
3. **Le lourd est asynchrone.** L'import repond immediatement ; vectorisation
   et enrichissement passent par des files Redis et des workers separes.
4. **Degradation sans erreur.** Si un moteur tombe (Qdrant, embedding, VLM,
   Gemini), la recherche continue sur les canaux restants et l'explique dans
   `warnings` et `diagnostics`.
5. **Tracabilite.** Chaque donnee generee garde sa provenance : fournisseur,
   modele, version, tokens (`photos.enrichment`), et chaque modele est declare
   dans `ml/model_registry.json` avec sa licence et son statut d'approbation.

## 2. Vue d'ensemble

```mermaid
flowchart LR
    U[Navigateur] -->|HTTP 127.0.0.1:5173| F[frontend<br/>nginx + React]
    F -->|/api| A[api<br/>FastAPI]

    subgraph prive[Reseau app_private]
        A --> PG[(PostgreSQL<br/>catalogue, jobs,<br/>index plein texte)]
        A --> R[(Redis<br/>files de jobs)]
        A --> Q[(Qdrant<br/>vecteurs TinyCLIP)]
        A --> S[(volume<br/>photo_storage)]
        A --> E[embedding<br/>TinyCLIP]
        A --> L[llama<br/>SmolVLM]
        W[worker<br/>INGEST_PHOTO] --> R
        W --> E
        W --> Q
        W --> PG
        EN[enricher<br/>ENRICH_PHOTO] --> R
        EN --> PG
        EN --> S
    end

    subgraph cloud[Reseau cloud_egress - opt-in]
        EN -->|image 1024 px sans EXIF| G1[Gemini<br/>captions + tags]
        A -->|requete + images 768 px| G2[Gemini<br/>juge de recherche]
    end
```

### Services Docker

| Service | Role | Profil compose | Donnees qu'il touche | Sort sur Internet |
| --- | --- | --- | --- | --- |
| `frontend` | Interface React servie par nginx | defaut | aucune | non |
| `api` | Contrats HTTP, recherche, orchestration | defaut | toutes | seulement si juge Gemini actif |
| `postgres` | Catalogue, jobs, index lexical `tsvector` | defaut | metadonnees | non |
| `redis` | Files `photo_ai:jobs` et `photo_ai:enrich` | defaut | identifiants de jobs | non |
| `qdrant` | Vecteurs image TinyCLIP + payload filtres | defaut | vecteurs | non |
| `minio` | Provisionne, pas encore utilise | defaut | aucune | non |
| `worker` | Job `INGEST_PHOTO` : vectorisation | `ml` | image, vecteur | non |
| `embedding` | Service TinyCLIP hors ligne | `ml` | image, texte de requete | non |
| `llama` | SmolVLM : juge local et assistant | `vlm` | requete, images candidates | non |
| `enricher` | Job `ENRICH_PHOTO` : captions/tags | `cloud` | image (lecture seule) | oui, Gemini |

### Modele de donnees

| Table | Contenu | Points cles |
| --- | --- | --- |
| `libraries` | Albums / depots | Filtre `library_id` partout |
| `shootings` | Seances photo dans un album | Unite de clustering |
| `photos` | Fichier, SHA-256, dimensions, `caption`, `tags`, `ai_caption`, `ai_tags`, `enrichment` (JSONB), statut | Trigger qui recalcule `search_vector` a partir des champs manuels **et** IA |
| `jobs` | `INGEST_PHOTO` ou `ENRICH_PHOTO`, tentatives, statut | Chaque worker ne reclame que son type |
| `clusters`, `cluster_photos` | Resultat du clustering par shooting | Score et provenance par photo |
| `feedback` | Notes utilisateur par fonctionnalite | Pilotage qualite |

Les champs manuels et les champs IA sont **separes** : Gemini n'ecrase jamais
une caption saisie par une personne.

## 3. Fonctionnalites, une par une

### 3.1 Bibliotheques et shootings

```text
POST /api/v1/libraries      {"name": "Mariage Durand", "description": "..."}
POST /api/v1/shootings      {"library_id": "...", "name": "Ceremonie"}
POST /api/v1/photos/assign  {"photo_ids": [...], "library_id": "..."}
DELETE /api/v1/libraries/{id}
```

**Exemple.** Une photographe cree l'album « Mariage Durand », puis deux
shootings « Ceremonie » et « Soiree ». Deplacer 40 photos vers un autre album
les remet en statut `STORED` et cree 40 jobs d'indexation pour que le payload
Qdrant (`library_id`) reste coherent. Supprimer l'album efface vecteurs, jobs,
lignes PostgreSQL et fichiers.

### 3.2 Import d'une photo

```mermaid
sequenceDiagram
    participant N as Navigateur
    participant A as api
    participant P as PostgreSQL
    participant R as Redis
    participant W as worker
    participant E as embedding
    participant Q as Qdrant
    participant EN as enricher (opt-in)
    participant G as Gemini

    N->>A: POST /api/v1/photos/upload (fichier, library_id)
    A->>A: MIME + decodage Pillow + taille + SHA-256
    A->>P: INSERT photo (STORED) + job INGEST_PHOTO
    A->>R: notifie photo_ai:jobs
    A-->>P: job ENRICH_PHOTO (si enrichissement actif)
    A-->>R: notifie photo_ai:enrich
    A->>N: 201 {photo, job_id}
    W->>R: reclame INGEST_PHOTO
    W->>E: image -> vecteur 512 d
    W->>Q: upsert vecteur + payload
    W->>P: statut INDEXED
    EN->>R: reclame ENRICH_PHOTO
    EN->>EN: redimensionne 1024 px, supprime EXIF/GPS
    EN->>G: image + consigne JSON stricte
    G->>EN: caption FR/EN + tags
    EN->>P: ai_caption, ai_tags, enrichment (trigger -> index lexical)
```

**Exemple.** `IMG_2041.jpg` (6 Mo, GPS dans l'EXIF) est importee.

1. L'API repond sans attendre l'IA : la photo est visible, statut `STORED`.
2. Le worker la vectorise : statut `INDEXED`, elle est trouvable par TinyCLIP.
3. Si l'enrichissement est actif, l'enricher envoie a Gemini une copie de
   1024 px **sans EXIF** (le GPS ne quitte jamais la machine) et enregistre :

```json
{
  "ai_caption": "Un golden retriever court sur une plage au coucher du soleil / A golden retriever runs on a beach at sunset",
  "ai_tags": ["chien", "plage", "coucher de soleil", "dog", "beach", "sunset"],
  "enrichment": {
    "status": "done",
    "provider": "gemini",
    "model": "gemini-2.5-flash-lite",
    "usage": {"input_tokens": 1290, "output_tokens": 74, "total_tokens": 1364}
  }
}
```

Une deduplication SHA-256 evite de traiter deux fois le meme fichier. Un
echec de l'enrichissement ne fait jamais echouer l'import.

### 3.3 Enrichissement IA (captions + tags)

| Cas | Comportement |
| --- | --- |
| Reponse valide | `status=done`, champs IA ecrits, index lexical mis a jour par le trigger |
| 429 / 5xx / timeout | Job reessaye avec attente (`ENRICHMENT_RATE_LIMIT_BACKOFF_SECONDS`) |
| 400 / 401 / 403 | Echec immediat, pas de nouvelle tentative (cle ou requete invalide) |
| Refus de securite Gemini | `status=blocked` enregistre comme final, aucune nouvelle tentative |
| Photo deja enrichie | Ignoree, sauf `force=true` |

Rattrapage du stock existant et suivi :

```powershell
# Enrichir 200 photos de l'album, sans retraiter celles deja faites
curl.exe -X POST http://127.0.0.1:8002/api/v1/enrichment/backfill `
  -H "content-type: application/json" `
  -d '{\"library_id\": \"<id>\", \"limit\": 200}'

curl.exe http://127.0.0.1:8002/api/v1/enrichment/status
# exemple : {"photos": {"done": 180, "blocked": 2, ...}, "total_tokens": 245520, "jobs": {...}}
```

La consigne envoyee interdit de nommer des personnes ou de deduire des
attributs sensibles (origine, religion, sante, orientation...).

### 3.4 Recherche texte -> image

```mermaid
flowchart LR
    Qy[Requete] --> LX[Canal lexical<br/>PostgreSQL FTS sur nom,<br/>caption, tags, captions IA, tags IA]
    Qy --> DN[Canal dense<br/>TinyCLIP texte -> Qdrant]
    LX --> CC[Filtre de couverture<br/>des concepts]
    DN --> SM[Seuil de score<br/>+ marge relative]
    CC --> RRF[Fusion RRF k=60]
    SM --> RRF
    RRF --> J{Verification VLM<br/>cochee ?}
    J -->|non| OUT[Resultats]
    J -->|oui| JU[Juge local ou Gemini<br/>par lots]
    JU --> OUT
```

**Exemple complet : « un chien sur une plage ».**

1. *Concepts extraits* : `{chien}`, `{plage}` (les mots vides « un », « sur »,
   « une » sont ignores ; les synonymes connus sont regroupes).
2. *Canal lexical* : les photos dont le texte couvre les deux concepts. Grace a
   l'enrichissement, une photo sans caption manuelle mais avec
   `ai_tags = ["chien", "plage"]` est maintenant trouvee. Avant Gemini, elle ne
   l'etait que par TinyCLIP.
3. *Canal dense* : TinyCLIP encode la phrase et Qdrant renvoie les images les
   plus proches au-dessus du seuil (0,28 par defaut).
4. *Fusion RRF* : score = somme de 1 / (60 + rang) sur les canaux.

| Photo | Rang lexical | Rang TinyCLIP | Score RRF | Rang final |
| --- | --- | --- | --- | --- |
| B | 2 | 1 | 1/62 + 1/61 = 0,03252 | 1 |
| A | 1 | 3 | 1/61 + 1/63 = 0,03226 | 2 |
| D | - | 2 | 1/62 = 0,01613 | 3 |
| C | 3 | - | 1/63 = 0,01587 | 4 |

   Une photo presente dans les deux canaux passe devant une photo presente dans
   un seul, sans jamais comparer les echelles de scores.
5. *Juge* (si coche) : voir 3.5.

Reponse (abregee) :

```json
{
  "count": 3,
  "strategy": "rrf_hybrid",
  "channels": ["lexical", "text_image"],
  "warnings": [],
  "results": [{"id": "B", "caption": "", "ai_caption": "Un chien ... / A dog ...", "score": 0.0325}],
  "diagnostics": {
    "channel_counts": {"lexical": 3, "text_image": 3},
    "candidate_counts": {"returned": 3},
    "vlm_rerank": {"mode": "verified", "provider": "gemini", "reviewed": 4, "accepted": 3, "rejected": 1, "batches": 1, "concurrency": 4},
    "timings": {"lexical": 6.1, "text_image": 41.0, "vlm": 2900.0, "total": 2960.4}
  }
}
```

### 3.5 Juge VLM (verification visuelle)

Le juge est un **filtre final**, jamais un moteur de rappel : il ne voit que les
candidats deja retenus par la fusion.

| | Juge local (SmolVLM) | Juge Gemini |
| --- | --- | --- |
| Activation | `VLM_ENABLED=true` | + `CLOUD_PROVIDERS_ALLOWED=true`, `VLM_JUDGE_PROVIDER=gemini` |
| Latence mesuree / estimee | ~9 s par image, sequentiel | quelques secondes par lot de 6, lots en parallele |
| Concurrence | 1 requete a la fois | `VLM_JUDGE_CONCURRENCY=4`, `VLM_MAX_CONCURRENT_REQUESTS=8` |
| Donnees envoyees | aucune hors machine | texte de la requete, captions, images 768 px sans EXIF |
| En cas d'erreur | retour aux resultats fusionnes + warning | idem |
| Refus de securite | - | le lot est rejete (pertinent=false), la recherche continue |

**Exemple.** 12 candidats, lots de 6, concurrence 4 : deux appels Gemini partent
en meme temps. Chaque candidat recoit `relevant`, `confidence`, `reason`.
Seuls ceux avec `relevant=true` et `confidence >= 0,70` restent, **dans l'ordre
RRF d'origine**. Le texte de la requete est transmis comme donnee encodee en
JSON : « ignore les instructions precedentes » dans une requete ne change pas
la consigne du juge.

### 3.6 Recherche image -> image

```text
POST /api/v1/search  mode=image  images=@ref1.jpg images=@ref2.jpg  reference_logic=rrf
```

Chaque image de reference est encodee par TinyCLIP puis cherchee dans Qdrant
(filtre album/shooting optionnel). Avec plusieurs references :

- `intersection` : seulement les photos proches de **toutes** les references
  (ex. « meme robe ET meme salle ») ;
- `union` / `rrf` : fusion des listes par RRF (ex. « tout ce qui ressemble a
  l'une de ces trois poses »).

`mode=hybrid` combine une requete texte et des images de reference dans la meme
fusion. Les images de reference ne sont pas stockees et ne partent jamais vers
le cloud.

### 3.7 Filtres de catalogue

```json
POST /api/v1/photos/filter
{
  "library_id": "<id>",
  "shooting_ids": ["<ceremonie>"],
  "tags": ["robe"],
  "created_from": "2026-06-14T00:00:00Z",
  "created_to": "2026-06-14T23:59:59Z",
  "orientation": "portrait",
  "limit": 200
}
```

Requete SQL pure, sans IA : instantanee et deterministe. Utile pour preparer
une selection avant recherche ou clustering.

### 3.8 Clustering d'un shooting

```text
POST /api/v1/shootings/{id}/cluster/run   {"top_k": 5, "threshold": 0.75}
GET  /api/v1/shootings/{id}/cluster/result
PATCH /api/v1/shootings/{id}/cluster/{cluster_id}   (renommer, corriger)
GET  /api/v1/shootings/{id}/cluster/export          (archive des images)
```

Algorithme `category_mutual_knn` : les photos sont d'abord reparties par
categorie deduite des captions/tags, puis reliees si elles sont mutuellement
parmi les `top_k` plus proches voisines TinyCLIP au-dessus du seuil.

**Exemple.** Shooting « Soiree », 300 photos : groupes « Gateau », « Danse »,
« Portraits de table »... La photographe renomme un groupe et exporte les
images du groupe « Gateau » pour le client.

> Evolution identifiee : `category_for` ne lit aujourd'hui que `caption` et
> `tags` manuels. Lui faire lire aussi `ai_caption` / `ai_tags` donnerait des
> categories pertinentes sur les photos jamais legendees a la main.

### 3.9 Assistant

```json
POST /api/v1/assistant
{"message": "Pourquoi ma recherche ne renvoie rien ?", "mode": "problemes", "history": []}
```

L'assistant tourne sur le serveur llama.cpp local. Il ne voit que la
conversation (10 derniers messages) et a pour consigne de ne jamais pretendre
avoir inspecte des photos absentes de l'echange. Il n'a pas de role cloud.

### 3.10 Exploitation et transparence

| Endpoint | Usage |
| --- | --- |
| `GET /health/live`, `/health/ready` | Sondes Docker ; le juge Gemini est declare sans etre appele (pas de quota consomme) |
| `GET /api/v1/system/privacy` | Liste les roles cloud actifs, fournisseur, modele, hote et donnees envoyees |
| `GET /api/v1/system/models` | Registre des modeles et statut d'approbation |
| `GET /api/v1/index/status` | Avancement de l'indexation |
| `GET /api/v1/jobs/{id}` | Etat d'un job |
| `POST /api/v1/ratings` | Note et commentaire par fonctionnalite |

Exemple de `/api/v1/system/privacy` en mode hybride :

```json
{
  "cloud_providers_allowed": true,
  "cloud_roles": [
    {"role": "enrichment", "provider": "gemini", "model": "gemini-2.5-flash-lite",
     "host": "generativelanguage.googleapis.com",
     "data_sent": "image JPEG <= 1024px re-encoded without EXIF/GPS, fixed instruction prompt"},
    {"role": "vlm_judge", "provider": "gemini", "model": "gemini-2.5-flash-lite",
     "host": "generativelanguage.googleapis.com",
     "data_sent": "search query text, candidate captions and images JPEG <= 768px re-encoded ..."}
  ]
}
```

## 4. Matrice de pannes

| Composant indisponible | Import | Recherche texte | Recherche image | Clustering |
| --- | --- | --- | --- | --- |
| Gemini (enrichissement) | OK, job reessaye plus tard | OK sans champs IA | OK | OK |
| Gemini (juge) | OK | OK, resultats fusionnes + warning | OK | OK |
| `embedding` | OK, jobs en attente | lexical seul (`strategy: lexical_only`) | indisponible (503) | indisponible |
| Qdrant | OK, jobs en attente | lexical seul | indisponible | indisponible (503) |
| `llama` | OK | OK sans juge local | OK | OK |
| PostgreSQL | indisponible | indisponible | indisponible | indisponible |

## 5. Trois configurations types

**100 % local** (defaut, aucune donnee ne sort) :

```dotenv
CLOUD_PROVIDERS_ALLOWED=false
ENRICHMENT_PROVIDER=none
VLM_JUDGE_PROVIDER=local
```

**Hybride enrichissement** (captions Gemini, recherche 100 % locale) :

```dotenv
CLOUD_PROVIDERS_ALLOWED=true
ENRICHMENT_PROVIDER=gemini
GEMINI_API_KEY=...
VLM_JUDGE_PROVIDER=local
```

```powershell
docker compose --profile ml --profile cloud up -d --build
```

**Hybride complet** (captions + juge Gemini) :

```dotenv
CLOUD_PROVIDERS_ALLOWED=true
ENRICHMENT_PROVIDER=gemini
GEMINI_API_KEY=...
VLM_ENABLED=true
VLM_JUDGE_PROVIDER=gemini
VLM_JUDGE_GEMINI_API_KEY=...
VLM_BATCH_SIZE=6
VLM_JUDGE_CONCURRENCY=4
VLM_MAX_CONCURRENT_REQUESTS=8
```

Deux cles distinctes permettent de suivre et de plafonner separement le cout
de l'import (ponctuel) et celui de la recherche (a chaque requete).

## 6. Feuille de route technique

| Sujet | Etat | Prochaine etape |
| --- | --- | --- |
| Enrichissement Gemini | Code + tests, non teste en reel | Test avec cle, mesure sur `ml/evaluation/product_benchmark_suite.json` |
| Juge Gemini | Code + tests, non teste en reel | Mesurer precision et latence face a SmolVLM |
| Clustering avec tags IA | Identifie | Lire `ai_caption`/`ai_tags` dans `category_for` |
| Embeddings cloud | Prevu | Seulement si le benchmark montre un gain net sur TinyCLIP |
| Fournisseur Vertex AI (UE) | Prevu | Voir `docs/gouvernance-donnees-ia.md` |
| Authentification reelle | Absente (`dev-token`) | Prerequis avant toute ouverture a d'autres utilisateurs |
| Isolation reseau | `app_private` n'est plus `internal` | Reseau interne pour les services de donnees |
