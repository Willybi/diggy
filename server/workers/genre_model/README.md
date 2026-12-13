# Modèle de genre (C16 L5b)

Ce dossier accueille `model.json`, le fichier lu par `workers/genre_classifier.load_model()`
(chemin surchargeable par la variable d'environnement `GENRE_MODEL_PATH`).

**Aucun `model.json` n'est livré par défaut.** Sans fichier (ou avec un fichier d'un autre
format / d'une autre version que `MODEL_FORMAT` / `MODEL_VERSION` du module), `load_model()`
renvoie `None` et les appelants ne classent rien.

## D'où vient le fichier

Il est produit HORS du serveur par l'outil local `worker/genre_classifier/train.py`
(numpy + scikit-learn, jamais installés sur le VPS), à partir d'exports de prod en lecture
seule (`server/api/scripts/export_genre_signals.py`) et du gold set de William
(`docs/c16-benchmark/validation_answers.json`). Il contient :

- les classes du modèle de genre (PK `genre_taxonomy` + id Beatport + famille) ;
- la spec de featurisation (prior des classes, groupes de signaux, mots-clés du titre,
  genres d'album Deezer électro) ;
- la standardisation et les coefficients des deux régressions logistiques
  (A = genre, B = électro / Autre) ;
- les seuils proposés (`binary_min`, `fine_min`, `family_min`) et le résumé des métriques.

Le serveur ne fait que de l'inférence en Python pur (aucun LLM, invariant #5).

## Régénérer

Voir `worker/genre_classifier/README.md` (exports, commande d'entraînement, lecture du
rapport). Après régénération, les seuils peuvent être ajustés sans ré-entraîner via
`GENRE_MODEL_BINARY_MIN`, `GENRE_MODEL_FINE_MIN`, `GENRE_MODEL_FAMILY_MIN`.
