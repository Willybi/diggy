<template>
  <!-- À valider (C14.d) : propositions de liaison chaîne YouTube ↔ artiste ou
       organisateur, produites chaque nuit par autolink_official_channels. Trois vues :
       à valider (artistes en revue), auto (ce que la tâche aurait lié seule, mode
       observation) et organisateurs. Pagination serveur, l'API trie déjà (tier puis
       récence, organisateurs en dernier). -->
  <div class="at-region cpp-region">
    <div class="at-head">
      <h2 class="at-title">
        À valider
        <span v-if="total" class="at-count">{{ fmtInt(total) }}</span>
      </h2>
      <div class="at-seg" role="group" aria-label="Filtrer les propositions">
        <button
          v-for="f in FILTERS"
          :key="f.key"
          class="at-seg-b"
          :class="{ active: filter === f.key }"
          @click="setFilter(f.key)"
        >
          {{ f.label }}
        </button>
      </div>
    </div>

    <div v-if="loading" class="at-empty">Chargement…</div>
    <div v-else-if="error" class="at-empty">Erreur de chargement des propositions.</div>
    <div v-else-if="items.length === 0" class="at-empty">Aucune proposition.</div>

    <div v-else class="at-scroll">
      <table class="at-table">
        <thead>
          <tr>
            <th>Sujet</th>
            <th>Chaîne proposée</th>
            <th>Sources</th>
            <th>Raison</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="p in items" :key="p.id" class="cpp-row">
            <td data-label="Sujet" data-lead>
              <div class="cpp-subject">
                <template v-if="p.subject_kind === 'organizer'">
                  <span class="cpp-kind">Orga</span>
                  <span class="at-id">{{ p.org_name || p.subject_key }}</span>
                </template>
                <template v-else>
                  <span class="at-id">{{ p.artist_name || p.subject_key }}</span>
                  <span v-if="p.artist_id" class="cpp-row-id">#{{ p.artist_id }}</span>
                  <span v-if="p.tier" class="at-pill at-pill--neutral">T{{ p.tier }}</span>
                </template>
              </div>
            </td>
            <td data-label="Chaîne proposée" data-stack>
              <div class="cpp-channel">
                <!-- Remplacement : chaîne actuelle barrée → chaîne proposée. -->
                <div v-if="isReplace(p)" class="cpp-current">
                  <span class="cpp-current-name">{{ currentName(p) }}</span>
                  <AdminIcon name="arrow-right" :size="12" class="cpp-arrow" />
                </div>
                <a
                  class="cpp-yt-link"
                  :href="ytChannelUrl(p.proposed_external_id)"
                  target="_blank"
                  rel="noopener"
                  :aria-label="`Ouvrir ${proposedName(p)} sur YouTube`"
                >
                  <span class="at-id">{{ proposedName(p) }}</span>
                  <AdminIcon name="external" :size="12" />
                </a>
                <span v-if="subscribers(p) != null" class="cpp-meta">
                  {{ fmtInt(subscribers(p)) }} abonnés
                </span>
                <span v-if="orgMeta(p)" class="cpp-meta">{{ orgMeta(p) }}</span>
              </div>
            </td>
            <td data-label="Sources">
              <div class="cpp-badges">
                <span v-for="b in sourceBadges(p)" :key="b" class="at-source cpp-badge">{{
                  b
                }}</span>
                <span v-if="!sourceBadges(p).length" class="cpp-muted">—</span>
              </div>
            </td>
            <td data-label="Raison">
              <span class="cpp-reason">{{ channelProposalReasonFr(p.reason) }}</span>
              <span v-if="p.decision === 'auto'" class="at-pill cpp-pill-auto">Auto</span>
            </td>
            <td data-act>
              <div class="cpp-actions">
                <button class="btn btn--sm btn--accent" :disabled="busy[p.id]" @click="accept(p)">
                  {{ busy[p.id] ? '…' : 'Accepter' }}
                </button>
                <button class="btn btn--sm" :disabled="busy[p.id]" @click="acceptUnwatched(p)">
                  Accepter sans surveiller
                </button>
                <button class="btn btn--sm" :disabled="busy[p.id]" @click="reject(p)">
                  Refuser
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="totalPages > 1" class="at-pager">
      <button class="btn btn--sm" :disabled="page <= 1" @click="prevPage">Précédent</button>
      <span class="at-pager-count">{{ page }} / {{ totalPages }}</span>
      <button class="btn btn--sm" :disabled="page >= totalPages" @click="nextPage">Suivant</button>
    </div>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import api from '../../utils/api.js'
import { useToast } from '../../stores/toast.js'
import AdminIcon from './AdminIcon.vue'
import { channelProposalReasonFr } from './adminLabels.js'

const emit = defineEmits(['decided'])

const PER_PAGE = 50

// Trois vues disjointes : les organisateurs ne sont jamais en `auto`, et les deux
// premières ne montrent que les artistes.
const FILTERS = [
  { key: 'review', label: 'À valider', params: { decision: 'review', subject_kind: 'artist' } },
  { key: 'auto', label: 'Auto (shadow)', params: { decision: 'auto', subject_kind: 'artist' } },
  { key: 'organizer', label: 'Organisateurs', params: { subject_kind: 'organizer' } },
]

const items = ref([])
const total = ref(0)
const page = ref(1)
const loading = ref(false)
const error = ref(false)
const filter = ref('review')
// proposal.id → true pendant qu'une décision est en vol.
const busy = reactive({})

const totalPages = computed(() => Math.ceil(total.value / PER_PAGE))

async function fetchProposals() {
  loading.value = true
  error.value = false
  const f = FILTERS.find((x) => x.key === filter.value) || FILTERS[0]
  try {
    const { data } = await api.get('/api/admin/channels/proposals', {
      params: { state: 'pending', ...f.params, page: page.value, limit: PER_PAGE },
    })
    items.value = data?.items || []
    total.value = data?.total || 0
  } catch {
    error.value = true
    items.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

function setFilter(key) {
  if (filter.value === key) return
  filter.value = key
  page.value = 1
  fetchProposals()
}
function prevPage() {
  if (page.value <= 1) return
  page.value--
  fetchProposals()
}
function nextPage() {
  if (page.value >= totalPages.value) return
  page.value++
  fetchProposals()
}

// ── Formatage (défensif : `sources` peut être null, partiel ou d'une autre forme
// pour un organisateur). ──
function fmtInt(n) {
  return Number(n || 0).toLocaleString('fr-FR')
}
function ytChannelUrl(externalId) {
  return `https://www.youtube.com/channel/${encodeURIComponent(externalId)}`
}
function src(p) {
  return p?.sources && typeof p.sources === 'object' && !Array.isArray(p.sources) ? p.sources : {}
}
function channelInfo(p, externalId) {
  if (!externalId) return null
  const c = src(p).channels
  return (c && c[externalId]) || null
}
function proposedName(p) {
  return p.proposed_name || channelInfo(p, p.proposed_external_id)?.title || p.proposed_external_id
}
function subscribers(p) {
  const n = channelInfo(p, p.proposed_external_id)?.subscribers
  return typeof n === 'number' && Number.isFinite(n) ? n : null
}
function isReplace(p) {
  return p.proposal_kind === 'replace'
}
function currentName(p) {
  const cur = p.current_channel
  if (!cur) return 'Chaîne actuelle'
  return cur.name || channelInfo(p, cur.external_id)?.title || cur.external_id || 'Chaîne actuelle'
}
function orgMeta(p) {
  if (p.subject_kind !== 'organizer') return ''
  const s = src(p)
  const parts = []
  if (typeof s.n_artists === 'number') parts.push(`${fmtInt(s.n_artists)} artistes`)
  if (typeof s.n_videos === 'number') parts.push(`${fmtInt(s.n_videos)} vidéos`)
  return parts.join(' · ')
}
function listHas(list, id) {
  return Array.isArray(list) && list.includes(id)
}
// Badges des sources qui désignent la chaîne PROPOSÉE.
function sourceBadges(p) {
  const s = src(p)
  const id = p.proposed_external_id
  const out = []
  if (listHas(s.wikidata, id)) out.push('Wikidata')
  if (listHas(s.musicbrainz, id)) out.push('MusicBrainz')
  if (listHas(s.discogs, id)) out.push('Discogs')
  const sets = s.sets
  const inSets =
    sets &&
    (sets.exact === id ||
      sets.included === id ||
      (Array.isArray(sets.groups) && sets.groups.some((g) => g?.external_id === id)))
  if (inSets || p.subject_kind === 'organizer') out.push('Sets')
  return out
}

// ── Décisions : retrait optimiste, la ligne revient si l'appel échoue. ──
function errorMessage(e, fallback) {
  return e?.response?.data?.detail || fallback
}
// L'intercepteur api toaste déjà 429 / 5xx / réseau : on ne toaste que le reste
// (400 proposition déjà décidée ou chaîne en conflit, 404).
function shouldToast(e) {
  const status = e?.response?.status
  return status != null && status < 500 && status !== 429 && status !== 401
}

async function decide(p, url, body, fallback) {
  if (busy[p.id]) return
  busy[p.id] = true
  const index = items.value.findIndex((x) => x.id === p.id)
  if (index >= 0) items.value.splice(index, 1)
  total.value = Math.max(0, total.value - 1)
  try {
    await api.post(url, body)
    emit('decided', p)
  } catch (e) {
    const at = Math.min(Math.max(index, 0), items.value.length)
    items.value.splice(at, 0, p)
    total.value++
    if (shouldToast(e)) useToast().show(errorMessage(e, fallback))
  } finally {
    busy[p.id] = false
  }
}

function accept(p) {
  return decide(
    p,
    `/api/admin/channels/proposals/${p.id}/accept`,
    { watched: null },
    'Acceptation impossible',
  )
}
function acceptUnwatched(p) {
  return decide(
    p,
    `/api/admin/channels/proposals/${p.id}/accept`,
    { watched: false },
    'Acceptation impossible',
  )
}
function reject(p) {
  return decide(p, `/api/admin/channels/proposals/${p.id}/reject`, undefined, 'Refus impossible')
}

onMounted(fetchProposals)

defineExpose({ refresh: fetchProposals })
</script>

<style scoped>
.cpp-subject {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--space-05) var(--space-15);
  min-width: 0;
}
.cpp-kind {
  font: 600 var(--fs-nano)/1 var(--font-mono);
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink-3);
}
.cpp-row-id {
  font: 400 var(--fs-table-sm)/1 var(--font-mono);
  color: var(--ink-3);
}

.cpp-channel {
  display: flex;
  flex-direction: column;
  gap: var(--space-05);
  min-width: 0;
}
.cpp-current {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  color: var(--ink-3);
}
.cpp-current-name {
  font: 400 var(--fs-table-sm)/1.3 var(--font-ui);
  text-decoration: line-through;
}
.cpp-arrow {
  flex: none;
}
.cpp-yt-link {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  color: var(--ink);
  text-decoration: none;
}
.cpp-yt-link:hover {
  color: var(--accent-ink);
}
.cpp-meta {
  font: 400 var(--fs-table-sm)/1.3 var(--font-mono);
  color: var(--ink-3);
}

.cpp-badges {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1);
}
.cpp-muted {
  color: var(--ink-3);
  font-size: var(--fs-table-sm);
}

.cpp-reason {
  font: 400 var(--fs-table-sm)/1.4 var(--font-ui);
  color: var(--ink-2);
  text-wrap: pretty;
}
/* « Auto » : canal accent (signal du mode observation, comme les playlists). */
.cpp-pill-auto {
  margin-left: var(--space-1);
  background: var(--accent-soft);
  color: var(--accent-ink);
}

.cpp-actions {
  display: flex;
  align-items: center;
  gap: var(--space-15);
  flex-wrap: wrap;
  justify-content: flex-end;
}

.btn:disabled {
  opacity: 0.5;
  cursor: default;
}

/* ── Responsive — palier unique 859 px (cf. socle admin-table.css). La région
   .at-region est elle-même le conteneur de requête. ── */
@container (max-width: 859px) {
  .cpp-actions {
    flex-direction: column;
    align-items: stretch;
    justify-content: stretch;
  }
  .cpp-actions .btn {
    min-height: var(--touch-min);
    justify-content: center;
  }
}
</style>
