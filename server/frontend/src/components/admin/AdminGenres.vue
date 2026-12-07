<template>
  <!-- Archétype B (D1) : mappings genres au socle .at-* + recherche de node inline (D9). -->
  <section class="gm-wrap">
    <div class="at-region">
      <div class="at-head">
        <h2 class="at-title">
          Mappings genres
          <span v-if="mappingStats" class="at-count"
            >{{ mappingStats.unmapped }} / {{ mappingStats.total }} non mappés</span
          >
        </h2>
        <div class="at-seg">
          <button
            class="at-seg-b"
            :class="{ active: !mappingShowUnmapped }"
            @click="showAllMappings()"
          >
            Tous
          </button>
          <button
            class="at-seg-b"
            :class="{ active: mappingShowUnmapped }"
            @click="showUnmappedOnly()"
          >
            Non mappés
          </button>
        </div>
      </div>
      <p class="gm-caption">
        Associe les noms de genres bruts (Beatport/Deezer) aux nœuds de la taxonomie Wikidata.
      </p>

      <div v-if="loadingMappings" class="at-empty">Chargement…</div>
      <div v-else-if="mappings.length === 0" class="at-empty">Aucun mapping.</div>

      <div v-else class="at-scroll">
        <table class="at-table">
          <thead>
            <tr>
              <th>Nom brut</th>
              <th>Nœud taxonomie</th>
              <th>Statut</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="m in mappings" :key="m.id">
              <td data-label="Nom brut" data-lead>
                <span class="at-id">{{ m.rawName }}</span>
              </td>
              <td data-label="Nœud taxonomie" data-stack>
                <div class="gm-node">
                  <span v-if="m.nodeLabel" class="gm-node-label">{{ m.nodeLabel }}</span>
                  <span v-else class="gm-node-empty">—</span>
                  <span v-if="m.nodeWikidataId" class="gm-node-qid">{{ m.nodeWikidataId }}</span>
                </div>
              </td>
              <td data-label="Statut">
                <span class="at-pill" :class="m.nodeLabel ? 'at-pill--ok' : 'at-pill--neutral'">{{
                  m.nodeLabel ? 'Mappé' : 'Non mappé'
                }}</span>
              </td>
              <td data-act>
                <button
                  class="btn btn--sm gm-search-btn"
                  :class="{ 'is-open': activeSearchId === m.id }"
                  @click="toggleSearch(m)"
                >
                  <AdminIcon name="search" :size="15" />
                  Chercher un node
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- Recherche de node inline (D9) : dépliée sous la table, --surface-2 + filet haut. -->
      <div v-if="activeMapping" class="gm-search">
        <span class="gm-search-eyebrow">
          Chercher un node · <span class="gm-search-raw">{{ activeMapping.rawName }}</span>
        </span>
        <input
          v-model="mappingSearch[activeMapping.id]"
          class="gm-search-input"
          placeholder="Chercher un node…"
          @input="onMappingSearch(activeMapping.id)"
        />
        <div v-if="mappingResults[activeMapping.id]?.length" class="gm-hits">
          <button
            v-for="n in mappingResults[activeMapping.id]"
            :key="n.id"
            type="button"
            class="gm-hit"
            :class="{ selected: mappingSelected[activeMapping.id] === n.id }"
            @click="selectMappingOption(activeMapping, n)"
          >
            <span class="gm-hit-label">{{ n.label }}</span>
            <span class="gm-hit-qid">{{ n.wikidataId }}</span>
          </button>
        </div>
        <div class="gm-search-actions">
          <button class="btn btn--sm" @click="closeSearch">Annuler</button>
          <button
            class="btn btn--sm btn--accent"
            :disabled="!mappingSelected[activeMapping.id] || savingMapping[activeMapping.id]"
            @click="saveMapping(activeMapping)"
          >
            {{ savingMapping[activeMapping.id] ? '…' : 'Associer' }}
          </button>
        </div>
      </div>
    </div>
  </section>

  <!-- Jobs manuels (D13) : panneau repliable partagé, en fin d'onglet — rangée archétype A (D4). -->
  <AdminJobsPanel :open="classifying">
    <div class="aj-row">
      <div class="aj-body">
        <h3 class="aj-job-title">Classer les titres sans genre</h3>
        <p class="aj-job-desc">
          Lance un enrichissement Beatport ciblé sur les titres sans genre attribué.
          <template v-if="unclassifiedCount != null">
            <span class="aj-num">{{ fmtInt(unclassifiedCount) }}</span>
            {{ unclassifiedCount > 1 ? 'titres' : 'titre' }} sans genre.
          </template>
        </p>
        <p v-if="classifying" class="aj-running">
          <AdminIcon name="arc" :size="13" /> Job en cours…
        </p>
        <span v-else-if="classifySkipped" class="aj-skip">
          <AdminIcon name="arc" :size="13" /> Déjà en cours
        </span>
        <div v-else-if="classifyPairs.length || classifyError" class="aj-result">
          <span
            v-for="(p, i) in classifyPairs"
            :key="i"
            class="aj-pair"
            :class="`aj-pair--${p.channel}`"
          >
            <AdminIcon :name="channelIcon(p.channel)" :size="13" />
            <span class="aj-num">{{ fmtInt(p.value) }}</span>
            <span class="aj-lbl">{{ p.label }}</span>
          </span>
          <span v-if="classifyError" class="aj-fail">
            <AdminIcon name="alert-triangle" :size="13" />
            <span class="aj-fail-word">Échec</span>
            <span class="aj-fail-msg">{{ classifyError }}</span>
          </span>
        </div>
      </div>
      <div class="aj-action">
        <button class="btn btn--sm btn--accent" :disabled="classifying" @click="runClassify">
          {{ classifying ? 'En cours…' : 'Lancer le classement' }}
        </button>
      </div>
    </div>
  </AdminJobsPanel>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import api from '../../utils/api.js'
import { useTaskPoll } from '../../composables/useTaskPoll.js'
import AdminIcon from './AdminIcon.vue'
import AdminJobsPanel from './AdminJobsPanel.vue'

const mappings = ref([])
const loadingMappings = ref(false)
const mappingShowUnmapped = ref(true)
const mappingStats = ref(null)
const mappingSearch = reactive({})
const mappingResults = reactive({})
const mappingSelected = reactive({})
const savingMapping = reactive({})
let mappingTimers = {}

// Recherche de node inline (D9) : un seul panneau sous la table, rattaché à la
// rangée dont l'action « Chercher un node » est ouverte.
const activeSearchId = ref(null)
const activeMapping = computed(
  () => mappings.value.find((m) => m.id === activeSearchId.value) || null,
)

// ── Ligne de résultat de job (D3) : paires icône/nombre/label, 3 canaux ──
const CHANNEL_ICON = { success: 'check', neutral: 'skip', error: 'alert-triangle' }
function channelIcon(ch) {
  return CHANNEL_ICON[ch]
}
function fmtInt(n) {
  return Number(n).toLocaleString('fr-FR')
}

// ── Job « Classer les titres sans genre » (auto-classify, suivi par poll) ──
const unclassifiedCount = ref(null)
const classifying = ref(false)
const classifyResult = ref(null)
const classifySkipped = ref(false)
const classifyError = ref('')

const classifyPairs = computed(() => {
  const r = classifyResult.value
  if (!r) return []
  return [
    { value: r.enriched, label: 'enrichis', channel: 'success' },
    { value: r.not_found, label: 'introuvables', channel: 'neutral' },
    { value: r.errors, label: 'erreurs', channel: 'error' },
    { value: r.total, label: 'traités', channel: 'neutral' },
  ].filter((d) => d.value != null && d.value !== 0)
})

async function fetchUnclassifiedCount() {
  try {
    const { data } = await api.get('/api/admin/genres/unclassified-count')
    unclassifiedCount.value = data.count
  } catch {
    // silent — the count is informative, the job stays launchable
  }
}

const classifyPoll = useTaskPoll((taskId) => `/api/admin/tasks/${taskId}`, {
  intervalMs: 5000,
  maxAttempts: 300,
  onData(st, { stop }) {
    if (st.status === 'done') {
      const result = st.result || {}
      // The drain reports a numeric `skipped` counter on a normal run; only a
      // STRING `skipped` (already_running / no_credentials) means "did not run".
      if (typeof result.skipped === 'string' || result.total == null) {
        classifySkipped.value = true
      } else {
        classifyResult.value = result
      }
      classifying.value = false
      stop()
      fetchUnclassifiedCount()
    } else if (st.status === 'error') {
      classifyError.value = st.error || 'Erreur'
      classifying.value = false
      stop()
      fetchUnclassifiedCount()
    }
  },
  onError(err) {
    classifyError.value = 'Erreur polling: ' + (err.message || 'inconnue')
    classifying.value = false
  },
  onMaxAttempts() {
    classifyError.value = 'Timeout'
    classifying.value = false
  },
})

async function runClassify() {
  classifying.value = true
  classifyResult.value = null
  classifySkipped.value = false
  classifyError.value = ''
  try {
    const { data } = await api.post('/api/admin/genres/auto-classify')
    classifyPoll.start(data.task_id)
  } catch (e) {
    classifyError.value = e.response?.data?.detail || 'Erreur'
    classifying.value = false
  }
}

function showAllMappings() {
  mappingShowUnmapped.value = false
  activeSearchId.value = null
  fetchMappings()
}

function showUnmappedOnly() {
  mappingShowUnmapped.value = true
  activeSearchId.value = null
  fetchMappings()
}

function toggleSearch(m) {
  activeSearchId.value = activeSearchId.value === m.id ? null : m.id
}

function closeSearch() {
  activeSearchId.value = null
}

function selectMappingOption(m, n) {
  mappingSelected[m.id] = n.id
  mappingSearch[m.id] = n.label
  mappingResults[m.id] = []
}

async function fetchMappings() {
  loadingMappings.value = true
  try {
    const params = { limit: 200 }
    if (mappingShowUnmapped.value) params.unmapped = true
    const { data } = await api.get('/api/taxonomy/mappings', { params })
    mappings.value = data.items
    for (const m of data.items) {
      if (!(m.id in mappingSearch)) mappingSearch[m.id] = ''
      if (!(m.id in mappingResults)) mappingResults[m.id] = []
      if (!(m.id in mappingSelected)) mappingSelected[m.id] = null
      if (!(m.id in savingMapping)) savingMapping[m.id] = false
    }
    // `data.total` is the full matching count (independent of the page limit):
    // the unmapped total in "unmapped" mode, the grand total otherwise.
    return data.total
  } finally {
    loadingMappings.value = false
  }
}

// Badge counts. When `known` supplies one side (derived from the main mappings
// fetch), only the missing side is queried — 1 call instead of 2.
async function fetchMappingStats(known = null) {
  try {
    if (known && 'total' in known) {
      const unmapped = await api.get('/api/taxonomy/mappings', {
        params: { unmapped: true, limit: 1 },
      })
      mappingStats.value = { total: known.total, unmapped: unmapped.data.total }
    } else if (known && 'unmapped' in known) {
      const all = await api.get('/api/taxonomy/mappings', { params: { limit: 1 } })
      mappingStats.value = { total: all.data.total, unmapped: known.unmapped }
    } else {
      const [all, unmapped] = await Promise.all([
        api.get('/api/taxonomy/mappings', { params: { limit: 1 } }),
        api.get('/api/taxonomy/mappings', { params: { unmapped: true, limit: 1 } }),
      ])
      mappingStats.value = { total: all.data.total, unmapped: unmapped.data.total }
    }
  } catch {
    // silent — the badge is non-critical
  }
}

function onMappingSearch(mappingId) {
  clearTimeout(mappingTimers[mappingId])
  mappingSelected[mappingId] = null
  const q = (mappingSearch[mappingId] || '').trim()
  if (!q) {
    mappingResults[mappingId] = []
    return
  }
  mappingTimers[mappingId] = setTimeout(async () => {
    const { data } = await api.get('/api/taxonomy/nodes', { params: { q, limit: 8 } })
    mappingResults[mappingId] = data.items
  }, 250)
}

async function saveMapping(m) {
  const nodeId = mappingSelected[m.id]
  if (!nodeId) return
  savingMapping[m.id] = true
  try {
    await api.put(`/api/taxonomy/mappings/${encodeURIComponent(m.rawName)}`, null, {
      params: { node_id: nodeId },
    })
    const node = mappingResults[m.id]?.find((n) => n.id === nodeId)
    m.nodeId = nodeId
    m.nodeLabel = node?.label || mappingSearch[m.id]
    m.nodeWikidataId = node?.wikidataId
    mappingSearch[m.id] = ''
    mappingResults[m.id] = []
    mappingSelected[m.id] = null
    activeSearchId.value = null
    if (mappingShowUnmapped.value) {
      mappings.value = mappings.value.filter((x) => x.id !== m.id)
    }
    await fetchMappingStats()
  } finally {
    savingMapping[m.id] = false
  }
}

onMounted(async () => {
  fetchUnclassifiedCount()
  const total = await fetchMappings()
  if (typeof total === 'number') {
    await fetchMappingStats(mappingShowUnmapped.value ? { unmapped: total } : { total })
  } else {
    await fetchMappingStats()
  }
})
</script>

<style scoped>
.gm-wrap {
  container-type: inline-size;
}

/* ── Rangée de job — archétype A (D4). Le cadre vient d'AdminJobsPanel ; le
   contenu du slot garde le scope de CE composant, d'où les règles ici. ── */
.aj-row {
  display: flex;
  align-items: flex-start;
  gap: var(--space-5);
  padding: var(--space-4);
}
.aj-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}
.aj-job-title {
  font: 600 var(--fs-title)/1.2 var(--font-ui);
  color: var(--ink);
}
.aj-job-desc {
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
  color: var(--ink-2);
  text-wrap: pretty;
  max-width: 76ch;
}
.aj-job-desc .aj-num {
  font-weight: 400;
  font-size: inherit;
  color: var(--ink);
}
.aj-action {
  flex: none;
}

/* Job en cours (A7) : arc en rotation, mono --accent-ink — seul mouvement. */
.aj-running {
  display: flex;
  align-items: center;
  gap: var(--space-15);
  margin-top: var(--space-2);
  font: 400 var(--fs-xs)/1 var(--font-mono);
  color: var(--accent-ink);
}

/* Cas already_running : pill neutre --surface-2 / --ink-3 + arc. */
.aj-skip {
  display: inline-flex;
  align-items: center;
  gap: var(--space-15);
  margin-top: var(--space-2);
  align-self: flex-start;
  padding: var(--space-1) var(--space-25);
  border-radius: var(--r-pill);
  background: var(--surface-2);
  color: var(--ink-3);
  font: 400 var(--fs-xs)/1 var(--font-mono);
}

/* Ligne de résultat (D3) : paires icône + nombre mono + label. */
.aj-result {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-3);
  margin-top: var(--space-2);
}
.aj-pair {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
}
.aj-pair--success {
  color: var(--pos-ink);
}
.aj-pair--neutral {
  color: var(--ink-2);
}
.aj-pair--error {
  color: var(--neg-ink);
}
.aj-num {
  font: 600 var(--fs-xs)/1 var(--font-mono);
}
.aj-lbl {
  font: 400 var(--fs-xs)/1 var(--font-ui);
  color: var(--ink-3);
}
.aj-fail {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  color: var(--neg-ink);
}
.aj-fail-word {
  font: 600 var(--fs-xs)/1 var(--font-ui);
}
.aj-fail-msg {
  font: 400 var(--fs-xs)/1.3 var(--font-mono);
  color: var(--ink-2);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  max-width: 340px;
}

.btn:disabled {
  opacity: 0.5;
  cursor: default;
}

/* ── Archétype B — mappings genres (socle .at-*). ── */
.gm-wrap {
  margin-bottom: var(--space-8);
}
/* Intro de la région : sous l'en-tête, au-dessus de la table. */
.gm-caption {
  padding: var(--space-2) var(--space-4);
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
  color: var(--ink-2);
}

/* Cellule node : label + wikidataId empilés (colonne [data-stack]). */
.gm-node {
  display: flex;
  flex-direction: column;
  gap: var(--space-05);
  min-width: 0;
}
.gm-node-label {
  font: 500 var(--fs-table-sm)/1.35 var(--font-ui);
  color: var(--ink);
}
.gm-node-empty {
  font: 400 var(--fs-table-sm)/1.35 var(--font-ui);
  color: var(--ink-3);
}
.gm-node-qid {
  font: 400 var(--fs-nano)/1.3 var(--font-mono);
  color: var(--ink-3);
}

/* Bouton d'action de rangée : neutre, icône + libellé. */
.gm-search-btn {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  white-space: nowrap;
}

/* Recherche de node inline (D9) : bloc --surface-2 + filet haut sous la table. */
.gm-search {
  padding: var(--space-3) var(--space-4);
  background: var(--surface-2);
  border-top: 1px solid var(--line);
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}
.gm-search-eyebrow {
  font: 600 var(--fs-nano)/1.3 var(--font-mono);
  letter-spacing: 0.07em;
  text-transform: uppercase;
  color: var(--ink-3);
}
.gm-search-raw {
  color: var(--ink);
  text-transform: none;
}
.gm-search-input {
  width: 100%;
  max-width: 420px;
  height: 38px;
  padding: 0 var(--space-3);
  background: var(--surface);
  border: 1px solid var(--line-2);
  border-radius: var(--r-sm);
  color: var(--ink);
  font: 400 var(--fs-input)/1 var(--font-ui);
}
.gm-search-input:focus {
  outline: 2px solid var(--accent);
  outline-offset: -1px;
}
.gm-hits {
  display: flex;
  flex-direction: column;
  max-width: 420px;
  border: 1px solid var(--line);
  border-radius: var(--r-sm);
  background: var(--surface);
  overflow: hidden;
}
.gm-hit {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-15) var(--space-25);
  border: none;
  background: transparent;
  cursor: pointer;
  text-align: left;
  transition: background 0.1s;
}
.gm-hit + .gm-hit {
  border-top: 1px solid var(--line);
}
.gm-hit:hover {
  background: var(--surface-2);
}
.gm-hit.selected {
  background: var(--accent-soft);
}
.gm-hit-label {
  font: 500 var(--fs-base)/1.3 var(--font-ui);
  color: var(--ink);
}
.gm-hit-qid {
  font: 400 var(--fs-xs)/1 var(--font-mono);
  color: var(--ink-3);
  flex: none;
}
.gm-search-actions {
  display: flex;
  gap: var(--space-2);
}

/* ── Responsive — palier unique 859 px (D14/D18). ── */
@container (max-width: 859px) {
  .aj-row {
    flex-direction: column;
    gap: var(--space-3);
  }
  .aj-action {
    width: 100%;
  }
  .aj-action .btn {
    width: 100%;
    min-height: var(--touch-min);
    justify-content: center;
  }
  .aj-fail-msg {
    max-width: none;
  }

  .gm-search-input {
    height: var(--touch-min);
    max-width: none;
  }
  .gm-hits {
    max-width: none;
  }
  .gm-hit {
    min-height: var(--touch-min);
  }
  .gm-search-actions .btn {
    flex: 1;
    min-height: var(--touch-min);
    justify-content: center;
  }
}
</style>
