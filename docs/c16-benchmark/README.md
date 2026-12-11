# C16 — Benchmark curation des genres (2026-12-07 → 2026-12-11)

Outillage et résultats du benchmark qui cadre [C16](../prompts/C16-curation-genres.md). Rien ici ne tourne en
prod : scripts de mesure locaux, plus deux sondes lancées dans le conteneur `api` (lecture seule).

## Données

| Donnée | Où | Note |
|---|---|---|
| Relecture Beatport des ~833k titres à `beatport_id` | VPS `/root/genre_reread/reread.ndjson` (160 Mo, hors git) | 1 ligne/titre : `{catalog_id, beatport_id, found, genre:[id,name], sub_genre, stored, fetched_at}`. Lue via `/catalog/tracks/?id=…` (100 ids/appel), 2026-12-07 → 2026-12-11. AUCUNE écriture en base. |
| Vérité terrain sur titres SANS Beatport | [`validation_answers.json`](validation_answers.json) | 320 titres validés par William (lot 1 = 200 au hasard, lot 2 = 120 avec pré-écoute) + 20 titres signalés IA. |
| Tables de signaux | dump local lecture seule (`dump.sh` → `sig/*.csv.gz`, hors git) | catalog, catalog_artists, catalog_albums, albums, set_tracks, sets, set_artists, radar_tracks, watched_entities, track_embeddings (ids). |

## Scripts

| Script | Rôle |
|---|---|
| `bp_genre_reread.py` + `run_genre_reread.sh` | Relecture Beatport (dans le conteneur api, jeton VPS, plafond compteur partagé − réserve). |
| `analyze_reread.py` | Stats de la relecture (genres, sous-genres, dérive stocké/actuel). |
| `analyze_knn.py` | Genre par vote des voisins audio EffNet (pgvector). |
| `build_signals.py` + `add_signals.py` | Signaux leave-one-out par titre (artiste, album, label, ISRC, sets, DJ, chaîne, playlists, artiste-DJ, co-joués). |
| `eval_signals.py` | Chaque signal seul + combinaison (régression logistique). `numeric(simulate_target=True)` simule les trous de la cible (BPM 47 %, date 77 %, clé absente). |
| `predict_target.py` | Entraîne sur Beatport, prédit des titres cibles (paramétré par env `IDS_FILE`…). |
| `binary_eval.py`, `binary_eval2.py` | Classifieur électro / Autre, évalué sur la vérité William (leave-one-out puis lot ↔ lot). |
| `discogs_probe.py` | Sonde Discogs (recherche artiste + titre), dans le conteneur api. |
| `dz_fetch.py` | Genre d'album Deezer (API publique, reprenable). |
| `review_page.tpl.html` | Page de validation (artifact claude.ai + db). |

Piège outillage : sur le Python local de William, `HistGradientBoostingClassifier` de scikit-learn est cassé
(6 % même à l'entraînement) — utiliser la régression logistique ou une forêt.

## Résultats clés

**Relecture Beatport (829 055 trouvés / 833 006).** 47 genres ; sous-genre sur 7,2 % seulement (fort sur
Mainstage, Caribbean, Trance Raw, Latin, Bass/Club, UKG ; quasi nul sur House/Techno/Electronica). Genre stocké ≠
genre actuel : 0,9 %, dont ~4 600 vers Indie Tech (genre créé 08/2026) ; dérive 3,2 % sur les titres les plus anciens
→ 0,05 % sur les récents.

**Population cible (441 380 titres visibles sans Beatport) — elle n'est PAS majoritairement électro.**
Validation William : 60 % (lot 1) et 64 % (lot 2) hors électro. Genre d'album Deezer sur 5 000 titres au hasard :
75 % couverts, électro ~42 % une fois corrigé. 28/44 titres sans pré-écoute inclassables même pour un humain.
Musique IA : 7/200 (lot 1), 13/120 (lot 2).

**Électro / Autre** (régression logistique, appris sur un lot, testé sur l'autre) : 82-88 % justes ;
confiance ≥ 0,8 → 70-76 % des titres à 90-94 % ; ≥ 0,9 → 43-53 % à 92-95 %. Indices dominants : vote des
voisins audio, proba « Open Format » du modèle de genre, genre d'album Deezer, nombre de sets.

**Genre fin sur l'électro sans Beatport** : 50-68 % justes (n = 42 et 68), top-3 ~65 %. Famille ~72 %.

**Signaux seuls (titres Beatport, leave-one-out)** : album 80 %, artiste 60 %, label 58 %, sets 46 %, voisins de
set 45 %, audio 41 %, ISRC 37 %. Discogs : 37 % de la cible trouvée, styles justes en famille mais trop grossiers
pour les sous-genres House.
