import { ref, computed } from 'vue'
import api from '../utils/api.js'
import { FAMILY_ORDER, FAMILY_LABELS } from '../utils/genreFamilies.js'

/*
 * C16 canonical genre reference (GET /api/genres/taxonomy), loaded ONCE per
 * session and shared by every consumer (module-level singleton — no Pinia, so the
 * listing views and their tests need no store plugin).
 *
 * Network failure never breaks a page: `families` falls back to the static
 * FAMILY_ORDER / FAMILY_LABELS (the filter shows its family boxes without the
 * genre detail) and `failed` is set; a later load() retries.
 *
 * Shape exposed:
 *   families  [{ key, label, trackCount, genres: [{ id, name, family, subGenres: [{ id, name }] }] }]
 *             trackCount = classified tracks of the family (null = unknown / fallback)
 *   byId      Map id → { id, name, family, kind: 'genre'|'sub_genre', parentId }
 *   loaded / failed  refs
 */

const FALLBACK_FAMILIES = FAMILY_ORDER.map((key) => ({ key, label: FAMILY_LABELS[key] }))

const rawFamilies = ref(null) // [{ key, label, genre_count, track_count }] from the API
const rawGenres = ref([]) // [{ id, name, family, sub_genres }]
const loaded = ref(false)
const failed = ref(false)
let inflight = null

const families = computed(() => {
  const base = rawFamilies.value && rawFamilies.value.length ? rawFamilies.value : FALLBACK_FAMILIES
  return base.map((f) => ({
    key: f.key,
    label: f.label || FAMILY_LABELS[f.key] || f.key,
    trackCount: Number.isFinite(f.track_count) ? f.track_count : null,
    genres: rawGenres.value
      .filter((g) => g.family === f.key)
      .map((g) => ({
        id: g.id,
        name: g.name,
        family: g.family,
        subGenres: (g.sub_genres || []).map((s) => ({ id: s.id, name: s.name })),
      })),
  }))
})

const byId = computed(() => {
  const map = new Map()
  for (const g of rawGenres.value) {
    map.set(g.id, { id: g.id, name: g.name, family: g.family, kind: 'genre', parentId: null })
    for (const s of g.sub_genres || []) {
      map.set(s.id, { id: s.id, name: s.name, family: g.family, kind: 'sub_genre', parentId: g.id })
    }
  }
  return map
})

async function load() {
  if (loaded.value) return
  if (inflight) return inflight
  inflight = (async () => {
    try {
      const { data } = await api.get('/api/genres/taxonomy')
      const fams = Array.isArray(data?.families) ? data.families : []
      const genres = Array.isArray(data?.genres) ? data.genres : []
      if (!fams.length) throw new Error('empty taxonomy')
      rawFamilies.value = fams
      rawGenres.value = genres
      loaded.value = true
      failed.value = false
    } catch {
      // Filter stays usable on the static families, without genre detail.
      failed.value = true
    } finally {
      inflight = null
    }
  })()
  return inflight
}

export function useGenreTaxonomy() {
  return { families, byId, loaded, failed, load }
}

/** Test helper: forget the session cache. */
export function resetGenreTaxonomy() {
  rawFamilies.value = null
  rawGenres.value = []
  loaded.value = false
  failed.value = false
  inflight = null
}
