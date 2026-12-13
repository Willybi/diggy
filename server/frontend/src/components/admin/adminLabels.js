// Libellés FR partagés de la console admin (D13-L4). AFFICHAGE uniquement : les
// valeurs envoyées à l'API restent les clés brutes (success, pending…).

// Statut d'un run (crawl_logs) — pill + filtres d'AdminCrawl, tableau d'AdminMonitoring.
const RUN_STATUS_FR = {
  success: 'Réussi',
  error: 'Erreur',
  degraded: 'Dégradé',
  running: 'En cours',
}

export function runStatusFr(status) {
  return RUN_STATUS_FR[status] || status
}

// Statut d'un flag artiste : pluriel pour les filtres (« les validés »), singulier
// pour la pastille d'une ligne et l'état vide (« aucun flag validé »).
const FLAG_STATUS_FR = {
  pending: { plural: 'En attente', singular: 'En attente' },
  validated: { plural: 'Validés', singular: 'Validé' },
  skipped: { plural: 'Ignorés', singular: 'Ignoré' },
}

export function flagStatusFr(status, { plural = false } = {}) {
  const l = FLAG_STATUS_FR[status]
  if (!l) return status
  return plural ? l.plural : l.singular
}

// Raison d'une proposition de liaison chaîne YouTube ↔ artiste/organisateur
// (C14.d, `reason` de channel_link_proposals, cf. workers/channel_link_rules.py).
const CHANNEL_PROPOSAL_REASON_FR = {
  official: 'Lien officiel (Wikidata / MusicBrainz), sources d’accord',
  sources_disagree: 'Lien officiel, mais les sources se contredisent',
  discogs_only: 'Discogs seul',
  discogs_sets_agree: 'Discogs confirmé par les sets',
  discogs_sets_disagree: 'Discogs et les sets désignent des chaînes différentes',
  sets_exact: 'Nom identique à la chaîne des sets',
  sets_exact_non_latin_title: 'Nom identique dans les sets, titre non latin',
  sets_exact_short_name: 'Nom identique dans les sets, nom trop court',
  sets_included: 'Nom inclus dans la chaîne des sets',
  existing_topic_vevo: 'Chaîne actuelle « Topic » ou VEVO',
  existing_disagrees: 'Chaîne actuelle absente de toutes les sources',
  organizer: 'Chaîne dominante des sets de l’organisateur',
}

export function channelProposalReasonFr(reason) {
  if (!reason) return '—'
  return CHANNEL_PROPOSAL_REASON_FR[reason] || reason
}

// Type de tâche (crawl_logs.task_type) — partagé par AdminCrawl (filtre),
// AdminMonitoring (derniers runs) et AdminOverview (alertes). Clé inconnue →
// la valeur brute.
const TASK_TYPE_FR = {
  enrich_catalog: 'Enrich Deezer',
  enrich_beatport: 'Enrich Beatport',
  crawl_radar: 'Crawl playlists',
  crawl_single_playlist: 'Crawl playlist',
  crawl_trackid_latest: 'Crawl TrackID',
  backfill_trackid_sets: 'Backfill sets',
  recrawl_incomplete_sets: 'Recrawl sets',
  compute_trends: 'Tendances',
  check_followed_artists: 'Artistes suivis',
  link_set_artists: 'Artistes sets',
  recompute_artist_cohort: 'Cohorte artistes',
  // C16 — genre canonique.
  classify_genres: 'Classement des genres',
  genre_families: 'Familles de genres',
}

export function taskTypeFr(taskType) {
  return TASK_TYPE_FR[taskType] || taskType
}
