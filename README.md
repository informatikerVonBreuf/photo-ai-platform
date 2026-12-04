# Multipix — recherche photo multimodale et RAG, local-first

[![CI](https://github.com/informatikerVonBreuf/photo-ai-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/informatikerVonBreuf/photo-ai-platform/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB)
![React 19](https://img.shields.io/badge/react-19-61DAFB)
![Local first](https://img.shields.io/badge/inference-local--first-2E7D32)

Multipix retrouve des photos à partir d'une phrase en **français ou en
anglais**, d'une image de référence ou d'une question (« As-tu une photo de
girafes sous un arbre ? »), et répond en **citant les photos** qui le
prouvent. Tout tourne sur un portable sans GPU ; les modèles cloud (Google
Gemini) ne sont utilisés que si on les active explicitement, rôle par rôle.

## Points clés

- **Retrieval hybride mesuré** : SigLIP 2 (pixels) + légendes multilingues
  EmbeddingGemma + lexical PostgreSQL, fusionnés par RRF pondérée, seuils
  calibrés et politique de preuve textuelle.
- **Dates et lieux compris** : « Noël 2023 à Lyon », « photos de l'été
  dernier », « à Nankin » deviennent des filtres sur l'EXIF et un géocodage
  inverse hors ligne (GeoNames) ; les questions « combien / quand » reçoivent
  une réponse exacte calculée par le code.
- **RAG ancré** : `POST /api/v1/ask` répond à partir de fiches de preuve, en
  JSON contraint ; chaque citation est vérifiée, sinon le système s'abstient.
  `/api/v1/ask/stream` affiche les photos dès la fin de la recherche.
- **Évaluation reproductible** : benchmark COCO à vérité terrain humaine
  (FR/EN), bootstrap apparié, calibration sur split séparé, rapports versionnés.
- **Vie privée par conception** : services liés à `127.0.0.1`, cloud opt-in
  déclaré dans `/api/v1/system/privacy`, images envoyées sans EXIF/GPS.

## Résultats (COCO val2017, 1 000 images, 3 000 requêtes)

| Système | nDCG@10 EN | nDCG@10 FR | nDCG@10 FR court |
| --- | --- | --- | --- |
| v1 — TinyCLIP + lexical | 0,669 | 0,454 | 0,443 |
| v2 local — SigLIP 2 | 0,814 | 0,760 | 0,702 |
| **v2 — SigLIP 2 + légendes Gemini + lexical (1 : 1 : 0,1)** | **0,831** | **0,804** | **0,750** |

Détails, options écartées (cross-encoder, Qwen3-Embedding, GTE, Nomic) et
intervalles de confiance : [ADR 0002](docs/adr/0002-architecture-retrieval-v2.md)
et [`reports/benchmarks/`](reports/benchmarks/coco_val2017_1k/results.md).

### Photothèques réelles (PhotoBench, KDD 2026 : 3 albums, 300 requêtes)

COCO n'a ni dates ni lieux. Sur trois vraies photothèques, avec des
requêtes comme « photos de novembre 2022 » ou « forêt dans le district de
Xihu » :

| Système | nDCG@10 EN | nDCG@10 FR | Requêtes date/lieu seules |
| --- | --- | --- | --- |
| v2 (images + légendes) | 0,446 | 0,410 | 0,07 / 0,11 |
| **v2.1 + dates et lieux (ADR 0004)** | **0,616** | **0,579** | **0,81 / 0,81** |

Gain +0,17 (IC95 [+0,13 ; +0,21]) dans les deux langues. Les pistes
mesurées sans gain (métadonnées en texte, poids par langue, juge listwise)
sont documentées dans l'[ADR 0004](docs/adr/0004-metadonnees-et-comprehension-des-requetes.md).

## Architecture

```mermaid
flowchart LR
    UI[React + nginx] --> API[FastAPI]
    API --> PG[(PostgreSQL<br/>catalogue, jobs, lexical)]
    API --> QD[(Qdrant<br/>image + légendes)]
    API --> RD[(Redis<br/>files de jobs)]
    API --> EMB[Service SigLIP 2]
    API --> OL[Ollama<br/>EmbeddingGemma, Gemma 4]
    W[Worker] --> EMB & OL & QD & PG
    EN[Enricher opt-in] -->|légendes FR/EN| GEM[Gemini]
    EN --> PG
```

Le détail des canaux, de la fusion et de la génération est dans
[docs/architecture-rag-multimodal.md](docs/architecture-rag-multimodal.md).

## Démarrage rapide

Prérequis : Docker Desktop, Python 3.12 (Conda), Node 22.

```powershell
Copy-Item .env.example .env                     # puis renseigner les mots de passe
python scripts\provision_embedding_model.py --model-id siglip2-base-patch16-224 --accept-license
.\scripts\prepare_backend_wheels.ps1
.\scripts\prepare_embedding_wheels.ps1
python scripts\download_geonames.py --countries FR   # lieux hors ligne (≈ 60 Mo)
docker compose --profile ml --profile ollama up -d --build
docker compose exec ollama ollama pull embeddinggemma:300m
docker compose exec ollama ollama pull gemma4:e2b
```

Si Ollama est déjà installé sur la machine (recommandé sans GPU : les
modèles disposent de toute la RAM au lieu de la limite de la VM Docker),
ne pas activer le profil `ollama` et pointer l'API vers lui :
`OLLAMA_URL=http://host.docker.internal:11434` dans `.env`, puis
`ollama pull embeddinggemma:300m` et `ollama pull gemma4:e2b` sur l'hôte.

| Service | Adresse |
| --- | --- |
| Application | http://127.0.0.1:5173 (port `FRONTEND_PORT`) |
| API + OpenAPI | http://127.0.0.1:8000/docs (port `API_PORT`) |
| Qdrant | http://127.0.0.1:6333/dashboard |

Après un changement d'encodeur, réindexer :
`POST /api/v1/index/images/reindex` puis `POST /api/v1/index/captions/backfill`.
Pour des photos importées avant la v0.5 : `POST /api/v1/index/metadata/backfill`
(dates et lieux).

Activer les rôles cloud (légendes Gemini, juge, réponses) :
voir [docs/exploitation.md](docs/exploitation.md#fournisseurs-cloud-opt-in).

## Développement

```powershell
python -m pytest                                  # backend + évaluation
python -m ruff check backend ml scripts
cd frontend; npm ci; npm run lint; npm test; npm run build
python scripts\verify_model_registry.py --strict   # poids présents et checksums
```

Reproduire le benchmark :

```powershell
python scripts\download_coco_val2017.py
python -m ml.evaluation.caption_corpus --dataset ml\evaluation\datasets\coco_val2017_1k.json --provider gemini
python -m ml.evaluation.run_benchmark --dataset ml\evaluation\datasets\coco_val2017_1k.json `
  --fusion "v2=img:siglip2+cap:gemini:embeddinggemma+bm25:gemini@0.1"
python -m ml.evaluation.answer_benchmark --models ollama:gemma4:e2b
python scripts\download_photobench.py
python -m ml.evaluation.photobench_data --translate   # requêtes FR (Gemini, texte seul)
python -m ml.evaluation.photobench --lang en fr
```

Les contributions suivent [CONTRIBUTING.md](CONTRIBUTING.md) ; toute PR qui
change le classement publie son delta de nDCG@10.

## Structure

```text
backend/        API FastAPI, workers, retrieval, génération ancrée
frontend/       application React + Vite, servie par nginx
ml/
  evaluation/   benchmarks, calibration, jeux gelés, métriques
  services/     service d'embedding (SigLIP 2 / TinyCLIP)
  model_registry.json   modèles, licences, révisions, preuves
docs/           architecture, ADR, exploitation, gouvernance
reports/        résultats de benchmark versionnés
scripts/        provisionnement, vérifications, téléchargements
notebooks/      recherche exploratoire historique
compose.yaml    stack privée (profils ml, vlm, cloud)
```

## Documentation

- [Architecture du RAG multimodal](docs/architecture-rag-multimodal.md)
- [Décisions d'architecture (ADR)](docs/adr/README.md)
- [Exploitation : dates et lieux, backfill](docs/exploitation.md)
- [Exploitation : stack, VLM, cloud, TLS](docs/exploitation.md)
- [Gouvernance des données et modèles IA](docs/gouvernance-donnees-ia.md)
- [Architecture complète avec exemples](docs/architecture-complete.md)
- [Évaluation du RAG multimodal](docs/evaluation-multimodal-rag.md)
- [Gestion des erreurs et incidents](docs/gestion-erreurs-incidents.md)
- [Sélection des modèles (historique)](docs/model-selection-benchmark.md)
- [Benchmark des VLM locaux](docs/vlm-local-benchmark.md)
- [Couche ML](ml/README.md) · [Notebooks](notebooks/README.md)

## Confidentialité

- Aucune image ni aucun prompt n'est envoyé à un fournisseur externe, sauf
  rôle cloud explicitement activé (`CLOUD_PROVIDERS_ALLOWED=true` + rôle).
- Hôtes cloud en liste blanche ; un seul conteneur reçoit chaque clé.
- Modèles chargés depuis des fichiers locaux épinglés (révision, SHA-256).
- L'écran de connexion n'est qu'une session locale : la plateforme doit rester
  liée à `127.0.0.1` tant qu'une authentification serveur n'existe pas.

Signaler une vulnérabilité : [SECURITY.md](SECURITY.md).

## Licence

La licence du code reste à choisir par les auteurs. Les licences des poids
sont suivies dans `ml/model_registry.json` (EmbeddingGemma et Gemma 4 : Gemma
Terms of Use ; InsightFace : non commercial, non approuvé).
