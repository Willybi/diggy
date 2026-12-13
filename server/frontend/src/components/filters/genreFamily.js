/*
 * C16 family → genre filter: value model, URL contract, chip summary, API params.
 *
 * Value (flat-state entry `genres`):
 *   { families: ['house', …],   // WHOLE families checked (never 'other')
 *     genreIds: [12, 34, …],    // genres / sub-genres picked inside partial families
 *     includeOther: false }     // the single greyed « Autre » box, OFF by default
 *
 * Default = nothing checked = every electronic family + unclassified titles,
 * « Autre » hidden (backend default include_other=false).
 *
 * URL (short, default absent):  fam=house,techno · g=12,34 · other=1
 *
 * Families-only mode (Sets / Artistes / Playlists — their APIs filter on the
 * DOMINANT family of the item, never on a fine genre): same value with
 * genreIds always [], URL fam / other only (a stray g= is dropped), API params
 * built by familyParams() under the list's own family param name.
 *
 * API (GET /api/catalog/ + /api/radar/feed — the backend UNIONs family and
 * genre_id: a title passes if it is in a whole family OR carries a picked id):
 *   - family = whole families (+ other when « Autre » is checked alongside
 *     another selection, so « Autre » joins the union)
 *   - genre_id = genres / sub-genres picked inside partial families
 *   - include_other=true ONLY when « Autre » is checked.
 */
import { FAMILY_ORDER, OTHER_FAMILY, familyLabel } from '../../utils/genreFamilies.js'

const ELECTRONIC_FAMILIES = FAMILY_ORDER.filter((f) => f !== OTHER_FAMILY)
const SUMMARY_MAX = 3

export function defaultGenreFilter() {
  return { families: [], genreIds: [], includeOther: false }
}

export function isGenreFilterActive(v) {
  return !!v && (v.families?.length > 0 || v.genreIds?.length > 0 || v.includeOther === true)
}

export function serializeGenreFilter(v) {
  const value = v || defaultGenreFilter()
  return {
    fam: value.families?.length ? value.families.join(',') : undefined,
    g: value.genreIds?.length ? value.genreIds.join(',') : undefined,
    other: value.includeOther ? '1' : undefined,
  }
}

function first(raw) {
  return Array.isArray(raw) ? raw[0] : raw
}

export function deserializeGenreFilter(query) {
  const q = query || {}
  const famRaw = first(q.fam)
  const gRaw = first(q.g)
  const otherRaw = first(q.other)
  const families = famRaw
    ? [...new Set(String(famRaw).split(','))].filter((f) => ELECTRONIC_FAMILIES.includes(f))
    : []
  const genreIds = gRaw
    ? [
        ...new Set(
          String(gRaw)
            .split(',')
            .map((s) => Number(s))
            .filter((n) => Number.isInteger(n) && n > 0),
        ),
      ]
    : []
  const includeOther = otherRaw === '1' || otherRaw === 'true'
  return { families, genreIds, includeOther }
}

/**
 * Chip text: « House, Techno · Autre » / « Deep House +2 » / « Autre inclus ».
 * `byId` (taxonomy Map) resolves genre names; unknown ids show as #id.
 */
export function summarizeGenreFilter(v, byId) {
  const value = v || defaultGenreFilter()
  const names = [
    ...value.families.map(familyLabel),
    ...value.genreIds.map((id) => byId?.get?.(id)?.name || `#${id}`),
  ]
  if (!names.length) return value.includeOther ? 'Autre inclus' : ''
  let text = names.slice(0, SUMMARY_MAX).join(', ')
  if (names.length > SUMMARY_MAX) text += ` +${names.length - SUMMARY_MAX}`
  if (value.includeOther) text += ' · Autre'
  return text
}

/**
 * Criterion descriptor for FilterBar / useFilterState (type 'custom', multi-param).
 * `getById` is read lazily so the chip follows the taxonomy once it loads.
 */
export function genreFamilyCriterion({
  getById = () => null,
  label = 'Genre',
  familiesOnly = false,
} = {}) {
  return {
    key: 'genres',
    type: 'custom',
    label,
    params: familiesOnly ? ['fam', 'other'] : ['fam', 'g', 'other'],
    default: defaultGenreFilter,
    isActive: isGenreFilterActive,
    chipValue: (v) => summarizeGenreFilter(v, getById()),
    serialize: familiesOnly
      ? (v) => {
          const { fam, other } = serializeGenreFilter(v)
          return { fam, other }
        }
      : serializeGenreFilter,
    deserialize: familiesOnly
      ? (query) => ({ ...deserializeGenreFilter(query), genreIds: [] })
      : deserializeGenreFilter,
  }
}

/**
 * Append the C16 genre params to a URLSearchParams (union semantics, see the
 * header). « Autre » alone stays include_other=true: family=other would
 * restrict the list to the « Autre » titles.
 */
export function appendGenreParams(p, v) {
  const value = v || defaultGenreFilter()
  const fams = [...value.families]
  if (value.includeOther && (fams.length || value.genreIds.length)) fams.push(OTHER_FAMILY)
  if (fams.length) p.set('family', fams.join(','))
  if (value.genreIds.length) p.set('genre_id', value.genreIds.join(','))
  if (value.includeOther) p.set('include_other', 'true')
}

/**
 * Families-only API params as a plain object (Sets → `family`, Artistes →
 * `genre_family`; the name is the caller's, the semantics are the same: CSV of
 * the dominant families, « Autre » joins it when checked alongside a family,
 * include_other=true ONLY when « Autre » is checked). Default value → {}.
 */
export function familyParams(v, familyParam = 'family') {
  const value = v || defaultGenreFilter()
  const out = {}
  const fams = [...(value.families || [])]
  if (value.includeOther && fams.length) fams.push(OTHER_FAMILY)
  if (fams.length) out[familyParam] = fams.join(',')
  if (value.includeOther) out.include_other = true
  return out
}
