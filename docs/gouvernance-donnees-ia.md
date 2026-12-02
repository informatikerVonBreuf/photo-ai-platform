# Gouvernance des donnees et des modeles IA

Ce document repond a trois questions pour les roles cloud de Multipix
(enrichissement et juge de recherche, via Gemini) :

1. Google reutilise-t-il nos donnees pour entrainer ses modeles ?
2. Les modeles Gemini sont-ils appropries ?
3. Les donnees que nous envoyons sont-elles appropriees ?

Sources : conditions Gemini API en vigueur au 23 mars 2026 et documentation
Vertex AI consultees le 28 novembre 2026 (liens en fin de document). Les
conditions changent regulierement : relire les pages avant toute mise en
production. Ce document n'est pas un avis juridique ; les points RGPD sont a
valider avec un DPO.

## 1. Reutilisation des donnees pour l'entrainement

Google distingue trois cadres. Ce qui compte n'est pas le modele, mais
**le compte et le niveau de service** par lequel on l'appelle.

| Cadre | Entrainement sur nos prompts/images | Relecture humaine | Conservation |
| --- | --- | --- | --- |
| Gemini API **gratuite** (hors EEE/Suisse/UK) | **Oui** : contenus et reponses servent a ameliorer les produits Google | **Oui**, apres dissociation du compte | Non precisee |
| Gemini API gratuite **utilisee depuis l'EEE, la Suisse ou le UK** | Non : les regles « Paid Services » s'appliquent | Non | Journaux limites (abus) |
| Gemini API **payante** (projet avec facturation Cloud active) | **Non** ; traitement selon le Data Processing Addendum | Non decrite | Journalisation « pour une duree limitee », uniquement pour detecter les abus ; peut etre stockee ou mise en cache dans tout pays |
| **Vertex AI** (Google Cloud) | **Non**, sans autorisation prealable | Possible seulement sur contenu signale par les classifieurs d'abus | Cache 24 h max, desactivable ; journaux d'abus jusqu'a 90 jours si contenu signale, dans la region choisie ; exemption possible |

### Ce que cela implique pour Multipix

- **Vous etes en France, donc dans l'EEE.** Meme avec une cle gratuite, Google
  s'engage a ne pas entrainer ses modeles sur vos envois. C'est suffisant pour
  **vos propres tests de developpement**.
- **Pour proposer l'application a d'autres personnes dans l'EEE, la cle
  gratuite est interdite.** Les conditions imposent : *« You may use only Paid
  Services when making API Clients available to users in the European Economic
  Area, Switzerland, or the United Kingdom. »* Une demo publique, un pilote client
  ou un deploiement exigent donc un projet avec facturation active.
- **Ne jamais envoyer de donnees personnelles au niveau gratuit.** Les
  conditions le disent explicitement : *« Do not submit sensitive, confidential,
  or personal information to the Unpaid Services. »*
- **Age minimum : 18 ans** pour utiliser l'API.
- **Activer la facturation sur le projet de la cle** fait passer tous les appels
  de ce projet en « Paid Service » pour l'usage des donnees, y compris dans le
  quota gratuit.

## 2. Les modeles Gemini sont-ils appropries ?

### Pour quels roles : oui

| Role | Pourquoi Gemini convient | Limites a surveiller |
| --- | --- | --- |
| Captions + tags a l'import | Comprehension multimodale nettement superieure aux captions BLIP/SmolVLM locales ; sortie JSON contrainte par schema ; bilingue FR/EN ; cout par image faible (Flash-Lite) | Hallucinations ponctuelles ; refus de securite sur certaines images ; sortie non deterministe |
| Juge de recherche | Remplace un juge local a ~9 s/image par des lots paralleles de quelques secondes | Chaque recherche verifiee coute des tokens ; latence reseau ; dependance a un fournisseur |
| Identification de personnes | **Non approprie et interdit par la consigne** | Donnee biometrique (RGPD art. 9) ; hors perimetre |

### Garde-fous deja en place dans le code

- Les champs IA sont **separes** des champs manuels et marques « IA » dans
  l'interface (bordure en pointilles) : obligation de transparence sur le
  contenu genere.
- Chaque resultat garde **fournisseur, modele, version et tokens**
  (`photos.enrichment`), pour auditer ou regenerer apres un changement de modele.
- Le modele est **configurable** (`GEMINI_MODEL`) et declare dans
  `ml/model_registry.json` avec le statut `candidate_cloud`, **non approuve**.
- Le juge n'est qu'un filtre final : une erreur de Gemini ne peut pas faire
  apparaitre une photo que la recherche n'avait pas trouvee.
- Le texte de recherche est transmis comme donnee encodee : il ne peut pas
  modifier la consigne du juge (injection de prompt).

### Processus d'approbation propose

Un modele cloud passe de `candidate_cloud` a `approved` seulement si :

1. le benchmark produit (`ml/evaluation/product_benchmark_suite.json`) montre un
   gain mesurable sur la configuration locale (rappel, precision du juge) ;
2. le taux de refus et le cout pour 1 000 photos sont mesures ;
3. une version precise du modele est epinglee (les alias « latest » changent
   sans prevenir) ;
4. le cadre contractuel (section 4) correspond a l'usage vise.

## 3. Les donnees envoyees sont-elles appropriees ?

### Inventaire de ce qui sort

| Donnee | Envoyee ? | Traitement avant envoi |
| --- | --- | --- |
| Pixels de la photo (enrichissement) | Oui | Redimensionnee a 1024 px, re-encodee en JPEG |
| Pixels des candidats (juge) | Oui, si « Verification VLM » cochee | 768 px, re-encodee |
| EXIF : GPS, appareil, date, numero de serie | **Non** | Supprimes par la re-encodage |
| Nom de fichier, album, shooting | **Non** | - |
| Texte de la recherche, captions des candidats | Oui (juge seulement) | Encodes comme donnees |
| Cle API | En-tete HTTP uniquement | Jamais dans les journaux ni dans `/system/privacy` |
| Vecteurs, catalogue, comptes | **Non** | Restent locaux |

C'est une **minimisation correcte** : rien n'est envoye au-dela de ce que la
tache necessite.

### Mais une photo reste une donnee personnelle

Des qu'une personne est reconnaissable, la photo est une donnee personnelle au
sens du RGPD, meme sans GPS ni nom. Selon le contenu, elle peut reveler des
donnees sensibles (sante, religion, enfants). Consequences :

| Jeu de donnees | Adequat pour Gemini ? |
| --- | --- |
| COCO val2017 (`notebooks/data/images`), tests de developpement | Oui, y compris avec la cle gratuite depuis l'EEE. Images publiques sous licences Flickr, deja diffusees |
| Vos propres photos, sans tiers identifiables | Oui, niveau payant de preference |
| Photos de clients ou de tiers (mariages, evenements, enfants) | Seulement avec niveau payant ou Vertex AI, base legale, information des personnes et DPA |
| Photos medicales, documents d'identite | Non |

### Obligations RGPD a couvrir avant d'utiliser des photos de tiers

1. **Base legale** : contrat avec le client photographe, et information des
   personnes photographiees que des descriptions sont generees par un
   sous-traitant.
2. **Sous-traitance** : accepter le Data Processing Addendum de Google
   (niveau payant) et l'inscrire au registre des traitements.
3. **Transferts hors UE** : la Gemini API peut stocker ou mettre en cache les
   donnees « dans tout pays ». Pour une residence UE, utiliser Vertex AI avec un
   point de terminaison regional europeen (pas le point `global`).
4. **AIPD** recommandee si le volume de photos de personnes est important.
5. **Droit a l'effacement** : supprimer une photo efface aussi `ai_caption`,
   `ai_tags` et `enrichment` en base. Cote Google, seuls les journaux d'abus
   temporaires subsistent (niveau payant / Vertex).

## 4. Choisir le bon cadre selon l'usage

| Usage | Cadre recommande | Pourquoi |
| --- | --- | --- |
| Developpement, tests sur COCO | Cle Gemini gratuite (AI Studio) | Regles EEE : pas d'entrainement ; donnees publiques |
| Soutenance, demo devant un jury | Cle sur projet avec facturation + alerte de budget | L'application est montree a des tiers dans l'EEE |
| Pilote avec un photographe | Gemini API payante, DPA accepte, consentement par album | Donnees personnelles de tiers |
| Production clients | **Vertex AI**, region europeenne, cache desactive | Engagement de non-entrainement contractuel, residence UE, journaux d'abus regionaux |

## 5. Ecarts encore ouverts dans Multipix

Par ordre de priorite :

1. **Pas d'authentification reelle** (`dev-token` dans `LoginPage.jsx`).
   Prerequis avant d'ouvrir l'application a quiconque.
2. **Pas de choix par album.** L'opt-in est global. Il faudrait un indicateur
   `cloud_enrichment_allowed` par bibliotheque, que l'API respecte a l'import
   et au rattrapage, pour exclure par exemple les albums d'enfants.
3. **Pas de fournisseur Vertex AI.** La liste blanche ne contient que
   `generativelanguage.googleapis.com`. Ajouter un client Vertex
   (`{region}-aiplatform.googleapis.com`, authentification par compte de
   service) pour la residence UE.
4. **Isolation reseau degradee.** Le reseau `app_private` n'est plus
   `internal: true` : tous les conteneurs peuvent sortir sur Internet, pas
   seulement `api` et `enricher`. Recreer un reseau interne pour PostgreSQL,
   Qdrant, Redis, embedding et llama.
5. **Pas de purge des champs IA** quand on desactive le cloud. Prevoir un
   endpoint qui efface `ai_caption`/`ai_tags`/`enrichment` d'un album.
6. **Pas de plafond de cout cote application.** Le rattrapage est borne a
   5 000 photos par appel, mais rien ne limite le juge. Configurer une alerte de
   budget dans Google Cloud et, a terme, un quota journalier dans l'API.

## Sources

- [Gemini API Additional Terms of Service (en vigueur au 23 mars 2026)](https://ai.google.dev/gemini-api/terms)
- [Gemini API - Billing](https://ai.google.dev/gemini-api/docs/billing)
- [Vertex AI - Data governance et zero data retention](https://cloud.google.com/vertex-ai/generative-ai/docs/data-governance)
- [Vertex AI - Abuse monitoring](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/abuse-monitoring)
