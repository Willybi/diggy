/*
 * C16 canonical genre families (Beatport reference) — front mirror of
 * server/workers/genre_families.py (FAMILY_ORDER / FAMILY_LABELS).
 *
 * Static on purpose: the display of a track's canonical genre (GenreTag) and the
 * filter's fallback (taxonomy fetch failed) must never depend on a network call.
 * The live order/labels come from GET /api/genres/taxonomy when available
 * (composables/useGenreTaxonomy.js).
 */

export const OTHER_FAMILY = 'other'

export const FAMILY_ORDER = [
  'house',
  'techno',
  'trance',
  'bass',
  'hard',
  'mainstage',
  'electronica',
  'dj_tools',
  OTHER_FAMILY,
]

export const FAMILY_LABELS = {
  house: 'House',
  techno: 'Techno',
  trance: 'Trance',
  bass: 'Bass',
  hard: 'Hard',
  mainstage: 'Mainstage / Dance',
  electronica: 'Electronica / Chill',
  dj_tools: 'Outils DJ',
  [OTHER_FAMILY]: 'Autre',
}

export function familyLabel(key) {
  return FAMILY_LABELS[key] || key
}

function refName(ref) {
  return ref && typeof ref === 'object' && ref.name ? String(ref.name) : null
}

/**
 * Canonical genre display of a track (CatalogEntryOut C16 fields), or null when
 * the track is unclassified (no canonical field at all → caller keeps its raw
 * fallback display).
 *
 *   « Autre »            → { family: 'other', label: 'Autre · Jazz', kind: 'other' }
 *   sub-genre known      → label = sub-genre name                    kind: 'genre'
 *   genre known          → label = genre name                        kind: 'genre'
 *   family only          → label = family label                      kind: 'family'
 *
 * `title` is the full hover text (« Techno (Peak Time) › Driving » style).
 */
export function canonicalGenre(track) {
  if (!track) return null
  const family = track.genre_family || null
  const genre = refName(track.genre)
  const sub = refName(track.sub_genre)

  if (family === OTHER_FAMILY) {
    const detail = track.genre_detail ? String(track.genre_detail).trim() : ''
    const label = detail
      ? `${FAMILY_LABELS[OTHER_FAMILY]} · ${detail}`
      : FAMILY_LABELS[OTHER_FAMILY]
    return { family, label, title: label, kind: 'other' }
  }
  if (genre || sub) {
    const label = sub || genre
    const title = sub && genre ? `${genre} › ${sub}` : label
    return { family, label, title, kind: 'genre' }
  }
  if (family) {
    const label = familyLabel(family)
    return { family, label, title: label, kind: 'family' }
  }
  return null
}
