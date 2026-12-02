# Photo AI Platform

Plateforme locale de gestion, de recherche et de regroupement de photographies.
Le produit vise les photographes et les equipes qui doivent conserver le
controle de leurs images, de leurs index et de leurs modeles.

## Capacites

- import et organisation de bibliotheques et de shootings ;
- recherche texte -> image avec fusion lexicale et visuelle ;
- recherche image -> image et filtre par personne ;
- regroupement par metadonnees et graphe de similarite ;
- enrichissement optionnel par modele vision-langage local ;
- visualisation et validation des resultats dans le frontend.

## Etat du projet

Le frontend, les benchmarks ML et le premier pipeline backend local sont
fonctionnels. L'API persiste les imports dans PostgreSQL, publie les jobs dans
Redis, indexe les images avec un worker TinyCLIP local et recherche dans
PostgreSQL/Qdrant. Les pages de recherche texte et image utilisent ces contrats
reels ; elles n'affichent plus les anciens resultats aleatoires.

L'ecran d'entree ouvre uniquement une session locale dans le navigateur. Il ne
constitue pas une authentification et aucun mot de passe n'est demande. La
plateforme doit rester liee a `127.0.0.1` tant qu'une authentification serveur,
des autorisations et une gestion de session securisee ne sont pas implementees.

Approches actuellement validees :

- recherche texte -> image avec index lexical PostgreSQL + TinyCLIP + RRF ;
- recherche image -> image avec TinyCLIP et Qdrant ;
- reranking des prompts complexes avec contraintes positives et negatives ;
- clustering par buckets de metadonnees et graphe mutual-kNN ;
- assignation d'une categorie a chaque image, y compris les singletons.

La recherche, l'ingestion, les filtres avances, le clustering graphe et
l'assistant llama.cpp local sont relies au backend et exposes dans la
navigation. Le clustering est persiste dans PostgreSQL et repose sur les
vecteurs Qdrant. Le filtre facial specialise reste un travail de recherche et
n'est pas presente comme une fonctionnalite produit autonome.

Validation automatisee : `python -m pytest backend/tests`, `npm test`,
`npm run lint` et `npm run build`. Les parcours reels sont aussi verifies via
le proxy Nginx de la stack Compose.

Les notebooks de recherche historiques sont conserves. Les notebooks `02` et
`ml/experiments/artifact_benchmark.py` servent de reference reproductible.

Le prochain stack n'est pas encore declare gagnant. Un protocole reproductible
compare TinyCLIP, SigLIP 2, Florence 2, GTE, BM25/RRF et les juges locaux sur
60 intentions et un meme instantane de 1 000 a 5 000 images. Voir
[`docs/model-selection-benchmark.md`](docs/model-selection-benchmark.md) et le
notebook `04_selection_modeles_locale.ipynb`.

## Architecture cible

```text
Frontend React
    -> API FastAPI
        -> PostgreSQL : metadonnees et jobs
        -> Qdrant : vecteurs de recherche
        -> stockage local/MinIO : images
        -> Redis : file de traitements
        -> workers ML locaux
            -> TinyCLIP (candidat leger)
            -> VLM local optionnel
```

Par defaut, les modeles ne sont pas appeles via une API externe. Les poids
sont stockes hors Git, verifies par checksum et charges depuis un chemin local.
Des fournisseurs cloud peuvent etre actives role par role (voir
[Fournisseurs cloud](#fournisseurs-cloud-opt-in)).

## Structure

```text
backend/                  API FastAPI
frontend/                 application React + Vite
infra/                    configuration d'infrastructure
ml/                       benchmarks et registre de modeles
notebooks/                recherche organisee par capacite
docs/                     architecture et decisions
scripts/                  installation et audits
compose.yaml              stack locale privee
```

## Demarrage du frontend

```powershell
cd frontend
npm.cmd ci
npm.cmd run dev
```

Le frontend est disponible sur `http://127.0.0.1:5173`.

En mode developpement, le proxy Vite transmet les appels vers l'API Docker
publiee sur `http://127.0.0.1:8002`. Pour desactiver les donnees de demonstration :

```powershell
$env:VITE_USE_MOCK = "false"
$env:VITE_DEV_API_TARGET = "http://127.0.0.1:8002"
npm.cmd run dev
```

## Environnement ML

```powershell
.\scripts\setup_ml_env.ps1
conda activate env
python ml\experiments\artifact_benchmark.py --top-k 10 --text-batch-size 8
```

Dans Jupyter, selectionner le kernel `Python (photo-ai-platform)`.

Les rapports sont generes dans `reports/algorithm_tests/latest/` et ne sont pas
versionnes.

## Stack locale

Le premier provisionnement telecharge explicitement le modele depuis sa
revision figee. Apres cette etape, l'inference et les builds Docker sont hors
ligne :

```powershell
Copy-Item .env.example .env
.\scripts\setup_ml_env.ps1
& 'c:\Users\choun\miniconda3\envs\env\python.exe' scripts\provision_embedding_model.py --accept-license
.\scripts\prepare_backend_wheels.ps1
.\scripts\prepare_embedding_wheels.ps1
.\scripts\build_frontend_production.ps1
docker compose --profile ml config
docker compose --profile ml up --build
```

Services :

- frontend Docker : `http://127.0.0.1:5174` ;
- frontend Vite developpement : `http://127.0.0.1:5173` ;
- API : `http://127.0.0.1:8002` ;
- documentation API : `http://127.0.0.1:8002/docs` ;
- tableau de bord Qdrant : `http://127.0.0.1:6335/dashboard` ;
- console MinIO : `http://127.0.0.1:19001`.

Les interfaces Qdrant et MinIO sont liees uniquement a `127.0.0.1` pour
l'inspection locale. Leurs identifiants sont declares dans `.env`
(`QDRANT_API_KEY`, `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`). PostgreSQL, Redis,
le worker et le service d'embedding restent sur le reseau Docker prive.

Qdrant ne contient pas les fichiers image : la collection
`photos_tinyclip_v1` contient les vecteurs et leurs metadonnees. Les fichiers
sont actuellement conserves dans le volume Docker `photo_storage` et servis par
l'API sous `/media`. MinIO est provisionne pour la future migration vers le
stockage objet, mais aucun bucket applicatif n'est encore utilise.

Pour inspecter les donnees :

- `GET /api/v1/photos` liste le catalogue et les URLs des images ;
- `GET /api/v1/index/status` compare les statuts du catalogue ;
- le tableau de bord Qdrant affiche les points de `photos_tinyclip_v1` ;
- la bibliotheque du frontend affiche les fichiers via le proxy `/media`.

Une photo n'est recherchable que lorsque son statut est `INDEXED`.

Test d'integration reel, avec nettoyage automatique :

```powershell
docker compose --profile ml run --rm --no-deps `
  -e PHOTO_AI_SMOKE_WITH_WORKER=true `
  -e PHOTO_AI_EMBEDDING_SERVICE_ENABLED=true `
  -e PHOTO_AI_VECTOR_SEARCH_ENABLED=true `
  -e PHOTO_AI_TEXT_VECTOR_SCORE_THRESHOLD=0 `
  api python smoke_stack.py
```

La commande verifie l'import, le job Redis/PostgreSQL, l'embedding local,
Qdrant, la fusion RRF, un prompt long et la recherche image -> image.

L'etat reel de l'index est disponible sur `GET /api/v1/index/status`.

Pour enrichir uniquement le benchmark COCO avec les captions BLIP deja
versionnees dans le projet :

```powershell
python scripts\backfill_benchmark_captions.py --api-base http://127.0.0.1:8002
```

Cet import sert aux tests. En production, les captions et tags doivent provenir
d'un modele local approuve ou de metadonnees metier.

Le VLM est optionnel et ne demarre jamais automatiquement :

```powershell
& 'c:\Users\choun\miniconda3\envs\env\python.exe' `
  scripts\provision_embedding_model.py `
  --model-id smolvlm-500m-instruct-gguf `
  --accept-license

# Dans .env : VLM_ENABLED=true
docker compose --profile ml --profile vlm up -d --build
```

Le provisionnement recupere la revision figee de SmolVLM-500M Q8 et son
projecteur, puis verifie leurs SHA-256. Les deux fichiers occupent environ
546 Mo. Ils restent dans `models/smolvlm/`, hors de Git. Quand le VLM
est active, l'API lui transmet en base64 tous les survivants RRF, par lots
configurables. Le serveur rejette les images seulement proches qui ne
satisfont pas directement la requete ; le nombre final reste variable. En cas
d'indisponibilite, l'API applique le filtre textuel de secours et indique
`diagnostics.vlm_rerank.mode=failed_open`.

La requete et le frontend laissent le VLM desactive par defaut. Sur le Ryzen 5
de developpement, un candidat prend environ 9 secondes et deux candidats 17 a
18 secondes avec le profil 384 tokens. Qwen2.5-VL 3B reste une reference
asynchrone, mais ses 150 secondes pour deux images excluent le parcours
interactif CPU. Une seconde requete simultanee revient rapidement en mode
`busy` avec le filtre textuel de secours.

Dans la recherche texte, l'utilisateur peut afficher tous les resultats
valides ou fixer un plafond de 10, 20 ou 50, et activer/desactiver le VLM. Le
frontend affiche le mode reellement applique, le nombre de candidats verifies
et la latence totale.

## Fournisseurs cloud (opt-in)

Le local reste le comportement par defaut. Un role peut etre confie a un
fournisseur cloud uniquement si `CLOUD_PROVIDERS_ALLOWED=true` **et** si le
role nomme un fournisseur. Les hotes autorises sont en liste blanche dans
`backend/app/config.py` ; tout autre hote fait echouer le demarrage.

| Role | Fournisseur | Variable | Etat |
|------|-------------|----------|------|
| Captions + tags a l'import | Google Gemini | `ENRICHMENT_PROVIDER=gemini` | disponible |
| Juge VLM de la recherche | Google Gemini | `VLM_JUDGE_PROVIDER=gemini` | disponible |
| Embeddings multimodaux | - | - | a venir |

### Enrichissement a l'import (Gemini)

Chaque photo importee recoit une caption francais + anglais et des tags dans
`photos.ai_caption` et `photos.ai_tags`. Ces champs sont separes de
`caption`/`tags` : une saisie manuelle n'est jamais ecrasee. Ils alimentent
l'index lexical PostgreSQL et le filtre de couverture des concepts, donc la
fusion RRF, y compris pour les requetes en francais que TinyCLIP comprend mal.

Donnees envoyees : un JPEG redimensionne a `ENRICHMENT_IMAGE_MAX_SIDE`
(1024 px par defaut), re-encode depuis les pixels, donc **sans EXIF ni GPS**,
et une consigne fixe. Aucun nom de fichier, prompt utilisateur ou
metadonnee n'est transmis. La consigne interdit l'identification de personnes
et les attributs sensibles. Un refus de securite du fournisseur est enregistre
(`enrichment.status=blocked`) et n'est pas renvoye en boucle.

Isolation : seul le conteneur `enricher` (profil `cloud`) recoit la cle et le
reseau `cloud_egress`. Le worker d'embeddings ne reclame que les jobs
`INGEST_PHOTO` et reste hors ligne.

```powershell
# 1. Verifier la cle et choisir le modele, hors Docker
$env:GEMINI_API_KEY = "..."
python scripts\smoke_gemini_enrichment.py --list-models
python scripts\smoke_gemini_enrichment.py --limit 3

# 2. Dans .env
#    CLOUD_PROVIDERS_ALLOWED=true
#    ENRICHMENT_PROVIDER=gemini
#    GEMINI_API_KEY=...
#    GEMINI_MODEL=gemini-2.5-flash-lite
docker compose --profile ml --profile cloud up -d --build

# 3. Enrichir les photos deja importees
Invoke-RestMethod -Method Post http://127.0.0.1:8002/api/v1/enrichment/backfill `
  -ContentType application/json -Body '{"limit": 500}'
Invoke-RestMethod http://127.0.0.1:8002/api/v1/enrichment/status
```

`GET /api/v1/system/privacy` liste les roles cloud actifs, l'hote contacte et
les donnees envoyees. `GET /api/v1/enrichment/status` donne le nombre de
photos enrichies, bloquees ou manquantes, et les tokens consommes.

### Juge VLM de la recherche (Gemini)

Remplace SmolVLM (environ 9 s par image sur CPU) pour la case « Verification
VLM » de la recherche texte. Le contrat est identique : chaque survivant RRF
est juge, l'ordre RRF est conserve, et en cas d'erreur la recherche retombe
sur le filtre textuel (`failed_open`). Les lots partent en parallele
(`VLM_JUDGE_CONCURRENCY`) et plusieurs recherches peuvent utiliser le juge en
meme temps (`VLM_MAX_CONCURRENT_REQUESTS`).

Donnees envoyees, uniquement quand l'utilisateur coche la verification : le
texte de la requete, les captions candidates et les images candidates
(JPEG <= 768 px, sans EXIF). Un refus de securite rejette le lot concerne.
La sonde `/health/ready` n'appelle jamais le fournisseur.

```powershell
# Test hors Docker
python scripts\smoke_gemini_enrichment.py --judge "un chien sur une plage" --limit 6

# Dans .env
#    CLOUD_PROVIDERS_ALLOWED=true
#    VLM_ENABLED=true
#    VLM_JUDGE_PROVIDER=gemini
#    VLM_JUDGE_GEMINI_API_KEY=...
#    VLM_JUDGE_BATCH_SIZE=6
#    VLM_JUDGE_CONCURRENCY=4
#    VLM_MAX_CONCURRENT_REQUESTS=8
#    VLM_TIMEOUT_SECONDS=60
#    VLM_COOLDOWN_SECONDS=30
docker compose --profile ml up -d --build api
```

L'API recoit alors la cle et le reseau `cloud_egress`. Le profil `vlm`
(llama.cpp) n'est plus necessaire pour le juge, mais reste utilise par
l'assistant local (`/api/v1/assistant`).

### Cle unique, modeles de repli et inspection TLS

- `GOOGLE_API_KEY` sert de cle commune : elle est utilisee quand
  `GEMINI_API_KEY` (enrichissement) ou `VLM_JUDGE_GEMINI_API_KEY` (juge) est
  vide.
- `GEMINI_FALLBACK_MODELS` (liste separee par des virgules) : si le modele
  principal repond 404 (inconnu/retire), 429 (quota) ou 5xx (surcharge), le
  modele suivant est essaye dans la meme requete. Les erreurs de configuration
  (400/401/403) ne declenchent pas de repli. Le modele reellement utilise est
  enregistre dans `photos.enrichment.model`.
- Le juge utilise `GEMINI_JUDGE_MODEL`, sinon `GEMINI_EXPERT_MODEL`.
- Si un antivirus (Avast, Kaspersky...) ou un proxy inspecte le TLS sortant,
  les conteneurs echouent avec `CERTIFICATE_VERIFY_FAILED`. Exporter sa racine
  et construire un bundle (certificats publics uniquement, fichiers ignores
  par Git) :

```powershell
powershell scripts\export_local_root_ca.ps1 "Avast Web/Mail Shield Root"
python scripts\build_ca_bundle.py
# Dans .env : EXTRA_CA_BUNDLE=/certs/ca-bundle.pem
docker compose --profile ml --profile vlm --profile cloud up -d
```

  Alternative sans bundle : exclure `generativelanguage.googleapis.com` de
  l'analyse HTTPS de l'antivirus.

Avant une production commerciale : verifier les conditions d'utilisation des
donnees du palier payant de l'API Gemini (le palier gratuit peut utiliser les
contenus pour ameliorer les produits Google), signer un DPA et mesurer le gain
sur le benchmark de recherche.

## Confidentialite

La production doit respecter les regles suivantes :

- aucune image ni aucun prompt envoye vers un fournisseur externe, sauf role
  cloud explicitement active (voir ci-dessus) ;
- services de donnees non exposes publiquement ;
- modeles charges uniquement depuis des fichiers locaux ;
- telemetrie des bibliotheques desactivee ;
- journaux sans contenu d'image ni donnees biometriques ;
- sauvegardes chiffrees de PostgreSQL, Qdrant et du stockage objet.

Verifier le registre :

```powershell
python scripts\verify_model_registry.py
python scripts\provision_embedding_model.py --verify-only
python scripts\verify_model_registry.py --strict
```

Le mode `--strict` est destine a la release et echoue tant que les roles
obligatoires ne disposent pas d'un modele explicitement approuve. TinyCLIP
reste un candidat jusqu'a validation de licence et benchmark produit.

## Documentation

- [Architecture complete avec exemples](docs/architecture-complete.md)
- [Architecture fonctionnelle et modeles](docs/architecture-fonctionnelle.md)
- [Gouvernance des donnees et modeles IA](docs/gouvernance-donnees-ia.md)
- [Architecture produit](docs/product-search-architecture.md)
- [Plan de mise en production](docs/production-local-first.md)
- [Plan de recherche](docs/retrieval-production-plan.md)
- [Evaluation du RAG multimodal](docs/evaluation-multimodal-rag.md)
- [Benchmark des VLM locaux](docs/vlm-local-benchmark.md)
- [Gestion des erreurs et incidents](docs/gestion-erreurs-incidents.md)
- [Organisation des notebooks](notebooks/README.md)
- [Couche ML](ml/README.md)

## Licence

La licence du projet doit encore etre choisie. Les licences du code et des
poids de chaque modele sont suivies separement dans
`ml/model_registry.json`. Les poids InsightFace fournis publiquement ne sont
pas approuves pour une production commerciale.
