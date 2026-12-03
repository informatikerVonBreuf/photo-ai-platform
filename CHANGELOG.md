# Changelog

Format inspiré de [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/).

## [0.4.0] — 2026-12-03

### Ajouté
- Retrieval v2 : encodeur SigLIP 2 (multilingue), canal « légendes » dense
  (EmbeddingGemma via Ollama), RRF pondérée, preuve sémantique dans la
  politique de filtrage ([ADR 0002](docs/adr/0002-architecture-retrieval-v2.md)).
- `POST /api/v1/ask` : réponses ancrées avec citations vérifiées et
  abstention ; mode « Mes photos » dans l'Assistant
  ([ADR 0003](docs/adr/0003-generation-ancree-et-modeles-locaux.md)).
- Banc d'évaluation reproductible COCO 1K FR/EN à vérité terrain humaine,
  calibration des seuils, bootstrap apparié, benchmark de génération
  ([ADR 0001](docs/adr/0001-protocole-evaluation-retrieval.md)).
- `POST /api/v1/index/images/reindex` et `/api/v1/index/captions/backfill`.
- Rôles Gemini opt-in : chaîne de modèles de repli, clé partagée
  `GOOGLE_API_KEY`, bundle CA pour l'inspection TLS.
- Standards du dépôt : ruff, `.gitattributes`, modèles d'issue et de PR,
  Dependabot, CODEOWNERS, SECURITY.md, CI renforcée.

### Modifié
- Seuils dense recalibrés pour SigLIP 2 (0,078 / marge 0,04 ; image→image 0,56).
- Registre des modèles : SigLIP 2, EmbeddingGemma et Gemma 4 E2B approuvés
  avec leurs preuves ; vérification des poids réservée au mode `--strict`.
- Le jeu COCO (images) n'est plus versionné : `scripts/download_coco_val2017.py`.

### Corrigé
- Les clés non préfixées du `.env` de compose activaient des rôles cloud dans
  les tests et les exécutions locales (pydantic-settings).
- nginx renvoyait 502 après la recréation du conteneur `api`.
- Variables d'environnement vides refusées pour les champs optionnels.

### Retiré
- Modèles Ollama dominés sur la machine cible : `llama3.1:8b`, `qwen3:1.7b`,
  `qwen3-embedding:0.6b`, `nomic-embed-text`, `qwen3-vl:2b`.
