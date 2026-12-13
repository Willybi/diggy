<template>
  <div class="artists-view">
    <!-- Header -->
    <div class="page-head">
      <div class="titles">
        <h1>Artistes</h1>
        <div class="sub">
          <template v-if="isFiltered"
            >{{ fmtNum(total) }} / {{ fmtNum(totalUnfiltered) }} artistes</template
          >
          <template v-else>{{ fmtNum(totalUnfiltered) }} artistes</template>
          <span v-if="isOpinionSortActive && capped" class="cap-note">· 100 premiers affichés</span>
        </div>
      </div>
      <div class="head-tools">
        <SearchBox
          v-model="searchQuery"
          placeholder="Rechercher un artiste…"
          @update:modelValue="fetchArtists(true)"
        />
        <SegFilter
          v-model="sortBy"
          :options="[
            { value: 'catalog', label: 'Catalog' },
            { value: 'lib', label: 'In Bib' },
            { value: 'liked', label: 'Liked', cls: 'liked' },
            { value: 'disliked', label: 'Disliked', cls: 'disliked' },
            { value: 'followed', label: 'Suivis' },
            { value: 'alpha', label: 'A–Z' },
          ]"
        />
      </div>
    </div>

    <!-- Family filter + « Sans Deezer » toggle (+ contextual genre chip, D8) -->
    <div class="tools-row">
      <FilterChip
        v-if="genreFilter"
        label="Style"
        :value="genreFilter"
        class="genre-chip"
        @remove="clearGenre"
      />
      <!-- C16 canonical family filter (families only: the artist's DOMINANT
           family) — « Autre » greyed and hidden by default. -->
      <GenreFamilyFilter v-model="genreFamilyValue" families-only class="fam-filter" />
      <button
        v-if="auth.user?.is_admin"
        type="button"
        class="no-dz"
        :class="{ on: noDeezer }"
        role="switch"
        :aria-checked="noDeezer"
        title="Restreindre aux artistes non liés à Deezer (backlog d'enrichissement)"
        @click="toggleNoDeezer"
      >
        <span class="no-dz-label">Sans Deezer</span>
        <span class="no-dz-track"><span class="no-dz-thumb"></span></span>
      </button>
    </div>

    <!-- Skeleton loading -->
    <div v-if="loading && !items.length" class="artist-grid">
      <SkeletonGrid :count="10" />
    </div>

    <!-- Empty state: « Suivis » filter with no followed artist (frequent) -->
    <div v-else-if="!items.length && sortBy === 'followed'" class="empty-follow">
      <span class="ef-icon">
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <path
            d="M12 22c1.1 0 2-.9 2-2h-4c0 1.1.9 2 2 2zm6-6v-5c0-3.07-1.63-5.64-4.5-6.32V4c0-.83-.67-1.5-1.5-1.5S10.5 3.17 10.5 4v.68C7.64 5.36 6 7.92 6 11v5l-2 2v1h16v-1l-2-2z"
          />
        </svg>
      </span>
      <p class="ef-title">Tu ne suis aucun artiste pour l'instant.</p>
      <p class="ef-sub">
        La pastille en haut à gauche de chaque card suit un artiste sans ouvrir sa fiche. Les
        artistes suivis alimentent les nouveautés du hub.
      </p>
      <button class="btn btn--sm" @click="showAll">Voir tout le catalogue</button>
    </div>

    <!-- Empty state: search / filter with no result -->
    <div v-else-if="!items.length && !loading" class="empty-search">
      <span class="es-icon">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" aria-hidden="true">
          <circle cx="11" cy="11" r="7" stroke-width="1.8" />
          <path d="m20 20-3.2-3.2" stroke-width="1.8" stroke-linecap="round" />
        </svg>
      </span>
      <p class="es-title">Aucun artiste ne correspond.</p>
      <p class="es-sub">
        <template v-if="searchQuery.trim()"
          >Aucun artiste ne contient «&nbsp;{{ searchQuery.trim() }}&nbsp;» dans son nom. Vérifie
          l'orthographe ou élargis les filtres.</template
        >
        <template v-else>Aucun artiste ne correspond à cette combinaison de filtres.</template>
      </p>
    </div>

    <!-- Card grid -->
    <div v-else class="artist-grid">
      <ArtistCard
        v-for="a in displayItems"
        :key="a.id"
        :artist="a"
        :collectible="auth.isAuthenticated"
        show-family
      />
    </div>

    <!-- Sentinel (infinite scroll) -->
    <div ref="sentinel" class="sentinel" :class="{ on: hasMore }">
      <span class="spin"></span>Chargement…
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onActivated } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth.js'
import ArtistCard from '../components/ArtistCard.vue'
import SearchBox from '../components/SearchBox.vue'
import SegFilter from '../components/SegFilter.vue'
import GenreFamilyFilter from '../components/filters/GenreFamilyFilter.vue'
import {
  deserializeGenreFilter,
  familyParams,
  isGenreFilterActive,
  serializeGenreFilter,
} from '../components/filters/genreFamily.js'
import SkeletonGrid from '../components/SkeletonGrid.vue'
import FilterChip from '../components/filters/FilterChip.vue'
import { usePaginatedList } from '../composables/usePaginatedList.js'
import { useOpinionOneShot } from '../composables/useOpinionOneShot.js'
import { useUrlSync } from '../composables/useUrlSync.js'
import { useScrollRestore } from '../composables/useScrollRestore.js'
import api from '../utils/api.js'
import { fmtNum } from '../utils/format'

// Explicit name so <KeepAlive :include> in App.vue matches this cached listing.
defineOptions({ name: 'ArtistsView' })

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()

// -- Filters --
const searchQuery = ref('')
const sortBy = ref('catalog')
const noDeezer = ref(false)
// D8: contextual genre filter (raw name), URL-synced, landed from Genre Detail's
// « Voir les N autres » shelf renvoi. Orthogonal to the C16 family filter — this
// is the fine raw genre name. No picker; the chip is removable.
const genreFilter = ref('')
// C16 family filter, kept as the two URL scalars (same short names as Explorer:
// fam=house,techno · other=1) so useUrlSync mirrors them as-is; the filter's
// v-model is the composite value rebuilt from them (validated on read — a stale
// pre-C16 pillar like fam=autres is dropped).
const famCsv = ref('')
const otherFlag = ref('')
const genreFamilyValue = computed({
  get: () => {
    const v = deserializeGenreFilter({ fam: famCsv.value, other: otherFlag.value })
    return { ...v, genreIds: [] }
  },
  set: (v) => {
    const { fam, other } = serializeGenreFilter({ ...v, genreIds: [] })
    famCsv.value = fam || ''
    otherFlag.value = other || ''
  },
})

// Filters ↔ URL so a back-return restores them (before the refetch watchers so
// the initial hydrate doesn't trigger a spurious fetch).
useUrlSync(
  [
    { ref: sortBy, param: 'sort', default: 'catalog' },
    { ref: famCsv, param: 'fam', default: '' },
    { ref: otherFlag, param: 'other', default: '' },
    { ref: searchQuery, param: 'q', default: '', debounce: true },
    { ref: noDeezer, param: 'nodeezer', default: false },
    { ref: genreFilter, param: 'genre', default: '' },
  ],
  { router, route },
)

// « Suivis » is a server filter (followed=true) sent with a valid default sort;
// « Sans Deezer » restricts the corpus for every sort; « genre » (D8) narrows to
// artists with >=1 track of that style; the C16 family filter rides
// `genre_family` (NOT `family`, which stays the legacy pillar param) +
// include_other=true only when « Autre » is checked. All ride the shared
// paginated list via extraParams (opt-in, so other views stay untouched).
function filterParams() {
  const p = {}
  if (noDeezer.value) p.no_deezer = true
  if (genreFilter.value) p.genre = genreFilter.value
  Object.assign(p, familyParams(genreFamilyValue.value, 'genre_family'))
  return p
}
const extraParams = () => {
  const p = filterParams()
  if (sortBy.value === 'followed') p.followed = true
  return Object.keys(p).length ? p : undefined
}

// -- Paginated list (shared trunk) --
const { items, total, loading, hasMore, sentinel, fetch, fetchUpTo } = usePaginatedList({
  endpoint: '/api/artists/',
  pageSize: 24,
  // « followed » is not a backend sort value — map it to a valid default and
  // carry the filter through extraParams.
  sort: () => (sortBy.value === 'followed' ? 'catalog' : sortBy.value),
  query: () => searchQuery.value,
  extraParams,
})

// Scroll restoration on a back/forward return. The grid scrolls inside
// .app-main (#main-content); on return we reload the rows in one burst
// (fetchUpTo) then re-apply the offset. Opinion facets (liked/disliked) are
// not paginated — they reload wholesale through the fetchArtists wrapper.
const isOpinionSort = () => sortBy.value === 'liked' || sortBy.value === 'disliked'
const scrollRestore = useScrollRestore({
  scroller: () => document.getElementById('main-content'),
  getCount: () => items.value.length,
})

const isFiltered = computed(
  () =>
    searchQuery.value.trim() ||
    isGenreFilterActive(genreFamilyValue.value) ||
    sortBy.value === 'liked' ||
    sortBy.value === 'disliked' ||
    sortBy.value === 'followed' ||
    noDeezer.value ||
    genreFilter.value,
)

const displayItems = computed(() => items.value)

// Head « N / base » count. The base is the size of the whole artist corpus,
// « Autre » INCLUDED (C16: the default listing hides it, so its total can't be
// reused as the base) — fetched once on mount (limit=1, include_other=true).
const totalUnfiltered = ref(0)
async function fetchBaseCount() {
  try {
    const { data } = await api.get('/api/artists/', { params: { limit: 1, include_other: true } })
    totalUnfiltered.value = data.total
  } catch {
    /* the head keeps its last known base */
  }
}

function toggleNoDeezer() {
  noDeezer.value = !noDeezer.value
}

function showAll() {
  sortBy.value = 'catalog'
}

function clearGenre() {
  genreFilter.value = ''
}

// -- Opinion one-shot (liked/disliked) : shared helper --
// The opinion facets resolve their id set from the opinions store and fire ONE
// non-paginated request (limit 100), writing the shared refs. `capped` flags a
// truncated list so the head can show « 100 premiers affichés ». Artists carries
// no « à explorer » facet, so no exclude_ids variant.
const opinionOneShot = useOpinionOneShot({
  endpoint: '/api/artists/',
  kind: 'artist',
  refs: { items, total, hasMore, loading },
  buildParams: () => {
    const p = { sort: 'alpha', limit: 100, offset: 0, ...filterParams() }
    if (searchQuery.value.trim()) p.q = searchQuery.value.trim()
    return p
  },
})
const { capped } = opinionOneShot
const isOpinionSortActive = computed(() => sortBy.value === 'liked' || sortBy.value === 'disliked')

// -- Fetch --
// Normal sorts (incl. « followed » via extraParams) go through the shared
// paginated list; opinion filters (liked/disliked) go through the one-shot.
async function fetchArtists(reset = true) {
  if (!isOpinionSortActive.value) {
    await fetch(reset)
    return
  }
  if (!reset) return // no pagination for opinion filters
  return opinionOneShot.run(sortBy.value)
}

// -- Sort, family, « Sans Deezer » & genre: immediate reload --
watch(sortBy, () => fetchArtists(true))
watch([famCsv, otherFlag], () => fetchArtists(true))
watch(noDeezer, () => fetchArtists(true))
watch(genreFilter, () => fetchArtists(true))

onMounted(() => {
  scrollRestore.restore({
    initialFetch: () => fetchArtists(true),
    hydrate: (count) => (isOpinionSort() ? fetchArtists(true) : fetchUpTo(count)),
  })
  fetchBaseCount()
})

// Cached return under <KeepAlive>: reactivated (no onMounted), rows/filters still
// in memory — only re-apply the scroll offset, no refetch. The first activation
// follows onMounted (which already restored scroll) and is skipped.
let firstActivate = true
onActivated(() => {
  if (firstActivate) {
    firstActivate = false
    return
  }
  scrollRestore.reapply()
})
</script>

<style scoped>
.artists-view {
  min-width: 0;
  display: flex;
  flex-direction: column;
  max-width: var(--page-max-w);
  margin-inline: auto;
  width: 100%;
}

/* -- Header -- */
.titles h1 {
  margin: 0;
  font: 600 var(--fs-xl)/1.1 var(--font-ui);
  letter-spacing: -0.3px;
  color: var(--ink);
}
.sub {
  margin-top: var(--space-1);
  font: 500 var(--fs-sm)/1 var(--font-mono);
  color: var(--ink-3);
}
.cap-note {
  margin-left: var(--space-1);
  color: var(--ink-2);
}
.head-tools {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

/* -- Tools row: family filter + « Sans Deezer » toggle -- */
.tools-row {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  padding: 0 var(--page-px) var(--space-4);
}
.fam-filter {
  flex: 1;
  min-width: 0;
  padding-top: var(--space-1);
}
/* Contextual genre chip (D8) sits before the family filter, never shrinks. */
.genre-chip {
  flex: none;
}
.no-dz {
  margin-left: auto;
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  height: 32px;
  padding: 0 var(--space-25);
  border-radius: var(--r-pill);
  border: 1px solid var(--line-2);
  background: var(--surface);
  color: var(--ink-2);
  font: 500 var(--fs-sm)/1 var(--font-ui);
  cursor: pointer;
  white-space: nowrap;
  transition:
    background 0.14s,
    border-color 0.14s,
    color 0.14s;
}
.no-dz-track {
  position: relative;
  width: 26px;
  height: 15px;
  border-radius: var(--r-pill);
  background: var(--surface-3);
  flex: none;
  transition: background 0.14s;
}
.no-dz-thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 11px;
  height: 11px;
  border-radius: 50%;
  background: var(--ink-2);
  transition:
    transform 0.14s,
    background 0.14s;
}
.no-dz.on {
  background: var(--accent-soft);
  border-color: var(--accent-soft-2);
  color: var(--accent-ink);
}
.no-dz.on .no-dz-track {
  background: var(--accent);
}
.no-dz.on .no-dz-thumb {
  transform: translateX(11px);
  background: var(--on-accent);
}
.no-dz:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

/* -- Grid -- */
.artist-grid {
  padding: var(--space-05) var(--page-px) var(--space-8);
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(208px, 1fr));
  gap: var(--space-4);
}

/* -- Empty states -- */
.empty-search,
.empty-follow {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: var(--space-2);
  padding: var(--space-15x) var(--page-px);
}
.es-icon,
.ef-icon {
  display: grid;
  place-items: center;
  width: 52px;
  height: 52px;
  border-radius: 50%;
  margin-bottom: var(--space-2);
}
.es-icon {
  background: var(--surface-2);
  color: var(--ink-3);
}
.ef-icon {
  background: var(--accent-soft);
  color: var(--accent-ink);
}
.es-icon svg,
.ef-icon svg {
  width: 26px;
  height: 26px;
  display: block;
}
.ef-icon svg {
  fill: currentColor;
}
.es-title,
.ef-title {
  margin: 0;
  font: 600 var(--fs-md)/1.3 var(--font-ui);
  color: var(--ink);
}
.es-sub,
.ef-sub {
  margin: 0;
  max-width: 42ch;
  font: 500 var(--fs-sm)/1.5 var(--font-ui);
  color: var(--ink-2);
}
.empty-follow .btn {
  margin-top: var(--space-2);
}

/* -- Sentinel -- */
.sentinel {
  display: none;
  align-items: center;
  justify-content: center;
  gap: var(--space-25);
  padding: var(--space-2) var(--page-px) var(--space-10);
  color: var(--ink-3);
  font: 500 var(--fs-xs)/1 var(--font-mono);
}
.sentinel.on {
  display: flex;
}
.spin {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  border: 2px solid var(--line-2);
  border-top-color: var(--accent);
  animation: spin 0.7s linear infinite;
}
@media (prefers-reduced-motion: reduce) {
  .spin {
    animation: none;
  }
}

/* -- Responsive (container queries) -- */
@container (max-width: 820px) {
  .head-tools {
    width: 100%;
    margin-left: 0;
  }
  :deep(.search) {
    flex: 1;
    min-width: 0;
  }
}
@container (max-width: 720px) {
  .artist-grid {
    grid-template-columns: repeat(auto-fill, minmax(168px, 1fr));
    gap: var(--space-3);
  }
}
@container (max-width: 640px) {
  .page-head,
  .artist-grid,
  .sentinel,
  .tools-row {
    padding-left: var(--page-px-mobile);
    padding-right: var(--page-px-mobile);
  }
  :deep(.search) {
    flex: 1 1 100%;
  }
  .artist-grid {
    grid-template-columns: repeat(2, 1fr);
  }
}
</style>
