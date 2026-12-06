<template>
  <section class="apl-wrap">
    <!-- Lancer la découverte (job + poller) : dispatche la tâche Celery
         discover_playlists et suit son avancement via /admin/tasks/{id}, puis
         rafraîchit les trois blocs. -->
    <div class="apl-toolbar">
      <div class="apl-toolbar-body">
        <h2 class="apl-toolbar-title">Découverte des playlists</h2>
        <p class="apl-toolbar-desc">
          Parcourt les playlists éditoriales Deezer et Tidal, mesure leur fraîcheur et leur
          pertinence, puis propose les meilleures ici. La découverte tourne aussi chaque semaine.
        </p>
        <p v-if="discovering" class="apl-running">
          <AdminIcon name="arc" :size="13" /> Découverte en cours…
        </p>
        <span v-else-if="discoverSkipped" class="apl-skip">
          <AdminIcon name="arc" :size="13" /> Déjà en cours
        </span>
        <div v-else-if="discoverPairs.length || discoverError" class="apl-result">
          <span v-for="(p, i) in discoverPairs" :key="i" class="apl-pair">
            <span class="apl-num">{{ fmtInt(p.value) }}</span>
            <span class="apl-lbl">{{ p.label }}</span>
          </span>
          <span v-if="discoverError" class="apl-fail">
            <AdminIcon name="alert-triangle" :size="13" />
            <span class="apl-fail-word">Échec</span>
            <span class="apl-fail-msg">{{ discoverError }}</span>
          </span>
        </div>
      </div>
      <div class="apl-toolbar-action">
        <button class="btn btn--sm btn--accent" :disabled="discovering" @click="runDiscover">
          {{ discovering ? 'En cours…' : 'Lancer la découverte' }}
        </button>
      </div>
    </div>

    <!-- Candidates : playlists découvertes en attente de décision, meilleur score
         d'abord (l'API renvoie déjà l'ordre). -->
    <div class="at-region apl-region">
      <div class="at-head">
        <h2 class="at-title">
          Candidates
          <span v-if="totalCand" class="at-count">{{ fmtInt(totalCand) }}</span>
        </h2>
      </div>

      <div v-if="loadingCand" class="at-empty">Chargement…</div>
      <div v-else-if="errorCand" class="at-empty">Erreur de chargement des candidates.</div>
      <div v-else-if="candidates.length === 0" class="at-empty">Aucune candidate.</div>

      <div v-else class="at-scroll">
        <table class="at-table">
          <thead>
            <tr>
              <th>Playlist</th>
              <th>Fans</th>
              <th>Titres</th>
              <th>Score</th>
              <th>Fraîcheur</th>
              <th>Pertinence</th>
              <th>Ajouts 30 j</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="c in visibleCandidates" :key="c.id" class="apl-cand-row">
              <td data-label="Playlist" data-lead>
                <div class="apl-title-cell">
                  <span class="at-source">{{ sourceLabel(c.source) }}</span>
                  <span class="at-id">{{ c.title || c.external_id }}</span>
                  <span v-if="c.owner" class="apl-owner">{{ c.owner }}</span>
                  <span v-if="signal(c, 'would_auto')" class="at-pill apl-pill-auto">
                    Aurait été suivie
                  </span>
                </div>
              </td>
              <td data-label="Fans">
                <span class="at-tech">{{ fmtCount(c.fans) }}</span>
              </td>
              <td data-label="Titres">
                <span class="at-tech">{{ fmtCount(c.track_count) }}</span>
              </td>
              <td data-label="Score">
                <span class="at-tech">{{ fmtScore(c.score) }}</span>
              </td>
              <td data-label="Fraîcheur">
                <span class="at-tech">{{ fmtPct(signal(c, 'freshness')) }}</span>
              </td>
              <td data-label="Pertinence">
                <span class="at-tech">{{ fmtPct(signal(c, 'relevance')) }}</span>
              </td>
              <td data-label="Ajouts 30 j">
                <span class="at-tech">{{ fmtCount(signal(c, 'adds_window')) }}</span>
              </td>
              <td data-act>
                <div class="apl-actions">
                  <button
                    class="btn btn--sm btn--accent"
                    :disabled="busy[candKey(c)]"
                    @click="acceptCandidate(c)"
                  >
                    {{ busy[candKey(c)] ? '…' : 'Suivre' }}
                  </button>
                  <button
                    class="btn btn--sm"
                    :disabled="busy[candKey(c)]"
                    @click="dismissCandidate(c)"
                  >
                    Écarter
                  </button>
                </div>
                <p v-if="rowError[candKey(c)]" class="apl-err">
                  <AdminIcon name="alert-triangle" :size="13" /> {{ rowError[candKey(c)] }}
                </p>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="candidates.length > COLLAPSED_ROWS" class="at-pager">
        <button class="btn btn--sm apl-show-more" @click="toggleExpandedCand">
          <AdminIcon
            name="chevron"
            :size="13"
            class="apl-show-more-chev"
            :class="{ open: expandedCand }"
          />
          {{ expandedCand ? 'Voir moins' : 'Voir plus' }}
        </button>
      </div>
      <div v-if="expandedCand && totalCandPages > 1" class="at-pager">
        <button class="btn btn--sm" :disabled="candPage <= 1" @click="prevCandPage">
          Précédent
        </button>
        <span class="at-pager-count">{{ candPage }} / {{ totalCandPages }}</span>
        <button class="btn btn--sm" :disabled="candPage >= totalCandPages" @click="nextCandPage">
          Suivant
        </button>
      </div>
    </div>

    <!-- Suivies automatiquement : playlists que la découverte suit d'office
         (origin='auto', encore surveillées), avec leur série de semaines basses. -->
    <div class="at-region apl-region">
      <div class="at-head">
        <h2 class="at-title">
          Suivies automatiquement
          <span v-if="totalAuto" class="at-count">{{ fmtInt(totalAuto) }}</span>
        </h2>
      </div>

      <div v-if="loadingAuto" class="at-empty">Chargement…</div>
      <div v-else-if="errorAuto" class="at-empty">Erreur de chargement des playlists suivies.</div>
      <div v-else-if="autoItems.length === 0" class="at-empty">
        Aucune playlist suivie d'office.
      </div>

      <div v-else class="at-scroll">
        <table class="at-table">
          <thead>
            <tr>
              <th>Playlist</th>
              <th>Fraîcheur</th>
              <th>Série basse</th>
              <th>Dernier crawl</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="p in visibleAuto" :key="p.id" class="apl-auto-row">
              <td data-label="Playlist" data-lead>
                <div class="apl-title-cell">
                  <span class="at-source">{{ sourceLabel(p.source) }}</span>
                  <span class="at-id">{{ p.title || p.external_id }}</span>
                  <span v-if="p.owner" class="apl-owner">{{ p.owner }}</span>
                </div>
              </td>
              <td data-label="Fraîcheur">
                <span class="at-tech">{{ fmtPct(signal(p, 'freshness')) }}</span>
              </td>
              <td data-label="Série basse">
                <span
                  v-if="signal(p, 'low_streak') != null"
                  class="at-pill"
                  :class="lowStreakClass(p)"
                >
                  {{ signal(p, 'low_streak') }}/{{ RETIRE_AFTER_LOW_WEEKS }}
                </span>
                <span v-else class="apl-muted">—</span>
              </td>
              <td data-label="Dernier crawl">
                <span class="at-tech">{{ fmtDate(p.last_crawled_at) || '—' }}</span>
              </td>
              <td data-act>
                <div class="apl-actions">
                  <button class="btn btn--sm" :disabled="busy[plKey(p)]" @click="retirePlaylist(p)">
                    {{ busy[plKey(p)] ? 'Retrait…' : 'Retirer' }}
                  </button>
                </div>
                <p v-if="rowError[plKey(p)]" class="apl-err">
                  <AdminIcon name="alert-triangle" :size="13" /> {{ rowError[plKey(p)] }}
                </p>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="autoItems.length > COLLAPSED_ROWS" class="at-pager">
        <button class="btn btn--sm apl-show-more" @click="toggleExpandedAuto">
          <AdminIcon
            name="chevron"
            :size="13"
            class="apl-show-more-chev"
            :class="{ open: expandedAuto }"
          />
          {{ expandedAuto ? 'Voir moins' : 'Voir plus' }}
        </button>
      </div>
      <div v-if="expandedAuto && totalAutoPages > 1" class="at-pager">
        <button class="btn btn--sm" :disabled="autoPage <= 1" @click="prevAutoPage">
          Précédent
        </button>
        <span class="at-pager-count">{{ autoPage }} / {{ totalAutoPages }}</span>
        <button class="btn btn--sm" :disabled="autoPage >= totalAutoPages" @click="nextAutoPage">
          Suivant
        </button>
      </div>
    </div>

    <!-- Écartées : candidates écartées + playlists retirées (toutes origines),
         chacune réintégrable via l'endpoint de son type. -->
    <div class="at-region apl-region">
      <div class="at-head">
        <h2 class="at-title">
          Écartées
          <span v-if="dismissedRows.length" class="at-count">{{
            fmtInt(dismissedRows.length)
          }}</span>
        </h2>
      </div>

      <div v-if="loadingDismissed" class="at-empty">Chargement…</div>
      <div v-else-if="errorDismissed" class="at-empty">Erreur de chargement des écartées.</div>
      <div v-else-if="dismissedRows.length === 0" class="at-empty">Aucune playlist écartée.</div>

      <div v-else class="at-scroll">
        <table class="at-table">
          <thead>
            <tr>
              <th>Playlist</th>
              <th>Écart</th>
              <th>Date</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="d in visibleDismissed" :key="d.key" class="apl-dismissed-row">
              <td data-label="Playlist" data-lead>
                <div class="apl-title-cell">
                  <span class="at-source">{{ sourceLabel(d.item.source) }}</span>
                  <span class="at-id">{{ d.item.title || d.item.external_id }}</span>
                  <span v-if="d.item.owner" class="apl-owner">{{ d.item.owner }}</span>
                </div>
              </td>
              <td data-label="Écart">
                <span class="at-pill at-pill--neutral">{{
                  d.kind === 'candidate' ? 'Candidate écartée' : 'Retirée'
                }}</span>
              </td>
              <td data-label="Date">
                <span class="at-tech">{{ fmtDate(d.date) || '—' }}</span>
              </td>
              <td data-act>
                <div class="apl-actions">
                  <button class="btn btn--sm" :disabled="busy[d.key]" @click="reinstate(d)">
                    {{ busy[d.key] ? 'Réintégration…' : 'Réintégrer' }}
                  </button>
                </div>
                <p v-if="rowError[d.key]" class="apl-err">
                  <AdminIcon name="alert-triangle" :size="13" /> {{ rowError[d.key] }}
                </p>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="dismissedRows.length > COLLAPSED_ROWS" class="at-pager">
        <button class="btn btn--sm apl-show-more" @click="toggleExpandedDismissed">
          <AdminIcon
            name="chevron"
            :size="13"
            class="apl-show-more-chev"
            :class="{ open: expandedDismissed }"
          />
          {{ expandedDismissed ? 'Voir moins' : 'Voir plus' }}
        </button>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import api from '../../utils/api.js'
import { useTaskPoll } from '../../composables/useTaskPoll.js'
import AdminIcon from './AdminIcon.vue'

const PER_PAGE = 50
// Nombre de lignes affichées quand un bloc est replié (bouton « Voir plus »).
const COLLAPSED_ROWS = 5
// Miroir du défaut back `RETIRE_AFTER_LOW_WEEKS` (workers/playlist_scoring.py) :
// une playlist auto est retirée après 4 semaines basses consécutives.
const RETIRE_AFTER_LOW_WEEKS = 4

const SOURCE_LABELS = { deezer: 'Deezer', tidal: 'Tidal', beatport: 'Beatport' }

// ── Formatage (défensif : toute valeur absente → « — ») ──
function fmtInt(n) {
  return Number(n || 0).toLocaleString('fr-FR')
}
function isNum(v) {
  return typeof v === 'number' && Number.isFinite(v)
}
function fmtCount(v) {
  return isNum(v) ? v.toLocaleString('fr-FR') : '—'
}
function fmtPct(v) {
  return isNum(v) ? `${Math.round(v * 100)} %` : '—'
}
function fmtScore(v) {
  return isNum(v)
    ? v.toLocaleString('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : '—'
}
function fmtDate(iso) {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleDateString('fr-FR', { day: '2-digit', month: 'short', year: 'numeric' })
}
function sourceLabel(source) {
  return SOURCE_LABELS[source] || source || '—'
}
// `signals` peut être null ou partiel : une clé absente renvoie null.
function signal(row, key) {
  const s = row?.signals
  if (!s || typeof s !== 'object') return null
  return s[key] ?? null
}
function lowStreakClass(p) {
  const n = Number(signal(p, 'low_streak')) || 0
  if (n >= RETIRE_AFTER_LOW_WEEKS - 1) return 'at-pill--err'
  if (n > 0) return 'at-pill--warn'
  return 'at-pill--neutral'
}

// État par ligne (action en vol / erreur inline), clé préfixée par le type pour
// ne jamais confondre un id candidate avec un id playlist.
const busy = reactive({})
const rowError = reactive({})
function candKey(c) {
  return `cand:${c.id}`
}
function plKey(p) {
  return `pl:${p.id}`
}

// ── Candidates (paginées) ──
const candidates = ref([])
const totalCand = ref(0)
const candPage = ref(1)
const loadingCand = ref(false)
const errorCand = ref(false)
const expandedCand = ref(false)
const totalCandPages = computed(() => Math.ceil(totalCand.value / PER_PAGE))
const visibleCandidates = computed(() =>
  expandedCand.value ? candidates.value : candidates.value.slice(0, COLLAPSED_ROWS),
)

async function fetchCandidates() {
  loadingCand.value = true
  errorCand.value = false
  try {
    const { data } = await api.get('/api/admin/playlists/candidates', {
      params: { limit: PER_PAGE, offset: (candPage.value - 1) * PER_PAGE },
    })
    candidates.value = data.items || []
    totalCand.value = data.total || 0
  } catch {
    errorCand.value = true
    candidates.value = []
    totalCand.value = 0
  } finally {
    loadingCand.value = false
  }
}
function toggleExpandedCand() {
  expandedCand.value = !expandedCand.value
}
function prevCandPage() {
  if (candPage.value <= 1) return
  candPage.value--
  fetchCandidates()
}
function nextCandPage() {
  if (candPage.value >= totalCandPages.value) return
  candPage.value++
  fetchCandidates()
}

// ── Suivies automatiquement (paginées) ──
const autoItems = ref([])
const totalAuto = ref(0)
const autoPage = ref(1)
const loadingAuto = ref(false)
const errorAuto = ref(false)
const expandedAuto = ref(false)
const totalAutoPages = computed(() => Math.ceil(totalAuto.value / PER_PAGE))
const visibleAuto = computed(() =>
  expandedAuto.value ? autoItems.value : autoItems.value.slice(0, COLLAPSED_ROWS),
)

async function fetchAuto() {
  loadingAuto.value = true
  errorAuto.value = false
  try {
    const { data } = await api.get('/api/admin/playlists/auto', {
      params: { limit: PER_PAGE, offset: (autoPage.value - 1) * PER_PAGE },
    })
    autoItems.value = data.items || []
    totalAuto.value = data.total || 0
  } catch {
    errorAuto.value = true
    autoItems.value = []
    totalAuto.value = 0
  } finally {
    loadingAuto.value = false
  }
}
function toggleExpandedAuto() {
  expandedAuto.value = !expandedAuto.value
}
function prevAutoPage() {
  if (autoPage.value <= 1) return
  autoPage.value--
  fetchAuto()
}
function nextAutoPage() {
  if (autoPage.value >= totalAutoPages.value) return
  autoPage.value++
  fetchAuto()
}

// ── Écartées : candidates écartées + playlists retirées, unifiées en lignes
// { kind, key, item, date } (date = decided_at / signals.retired_at). ──
const dismissedCandidates = ref([])
const retired = ref([])
const loadingDismissed = ref(false)
const errorDismissed = ref(false)
const expandedDismissed = ref(false)
const dismissedRows = computed(() => [
  ...dismissedCandidates.value.map((c) => ({
    kind: 'candidate',
    key: candKey(c),
    item: c,
    date: c.decided_at,
  })),
  ...retired.value.map((p) => ({
    kind: 'playlist',
    key: plKey(p),
    item: p,
    date: signal(p, 'retired_at'),
  })),
])
const visibleDismissed = computed(() =>
  expandedDismissed.value ? dismissedRows.value : dismissedRows.value.slice(0, COLLAPSED_ROWS),
)

async function fetchDismissed() {
  loadingDismissed.value = true
  errorDismissed.value = false
  try {
    const { data } = await api.get('/api/admin/playlists/dismissed')
    dismissedCandidates.value = data.candidates || []
    retired.value = data.retired || []
  } catch {
    errorDismissed.value = true
    dismissedCandidates.value = []
    retired.value = []
  } finally {
    loadingDismissed.value = false
  }
}
function toggleExpandedDismissed() {
  expandedDismissed.value = !expandedDismissed.value
}

// ── Actions de ligne : POST puis rafraîchissement des blocs concernés. ──
async function runRowAction(key, url, fallbackMsg, refreshers) {
  if (busy[key]) return
  busy[key] = true
  rowError[key] = ''
  try {
    await api.post(url)
    await Promise.all(refreshers.map((fn) => fn()))
  } catch (e) {
    rowError[key] = e.response?.data?.detail || fallbackMsg
  } finally {
    busy[key] = false
  }
}

function acceptCandidate(c) {
  return runRowAction(
    candKey(c),
    `/api/admin/playlists/candidates/${c.id}/accept`,
    'Suivi impossible',
    [fetchCandidates],
  )
}
function dismissCandidate(c) {
  return runRowAction(
    candKey(c),
    `/api/admin/playlists/candidates/${c.id}/dismiss`,
    'Écart impossible',
    [fetchCandidates, fetchDismissed],
  )
}
function retirePlaylist(p) {
  return runRowAction(plKey(p), `/api/admin/playlists/${p.id}/retire`, 'Retrait impossible', [
    fetchAuto,
    fetchDismissed,
  ])
}
function reinstate(d) {
  if (d.kind === 'candidate') {
    return runRowAction(
      d.key,
      `/api/admin/playlists/candidates/${d.item.id}/reinstate`,
      'Réintégration impossible',
      [fetchCandidates, fetchDismissed],
    )
  }
  return runRowAction(
    d.key,
    `/api/admin/playlists/${d.item.id}/reinstate`,
    'Réintégration impossible',
    [fetchAuto, fetchDismissed],
  )
}

function refreshAll() {
  return Promise.all([fetchCandidates(), fetchAuto(), fetchDismissed()])
}

// ── Lancer la découverte (dispatch + poll) ──
const discovering = ref(false)
const discoverResult = ref(null)
const discoverSkipped = ref(false)
const discoverError = ref('')

const discoverPairs = computed(() => {
  const r = discoverResult.value
  if (!r) return []
  return [
    { value: r.evaluated, label: 'évaluées' },
    { value: r.candidates_new, label: 'nouvelles candidates' },
    { value: r.auto_created, label: 'suivies d’office' },
    { value: r.would_auto, label: 'auraient été suivies' },
    { value: r.retired, label: 'retirées' },
    { value: r.errors, label: 'erreurs' },
  ].filter((d) => d.value != null)
})

const discoverPoll = useTaskPoll((taskId) => `/api/admin/tasks/${taskId}`, {
  intervalMs: 5000,
  maxAttempts: 400,
  onData(st, { stop }) {
    if (st.status === 'done') {
      const result = st.result || {}
      if (result.skipped) {
        discoverSkipped.value = true
      } else {
        discoverResult.value = result
      }
      discovering.value = false
      stop()
      refreshAll()
    } else if (st.status === 'error') {
      discoverError.value = st.error || 'Erreur'
      discovering.value = false
      stop()
    }
  },
  onError(err) {
    discoverError.value = 'Erreur polling: ' + (err.message || 'inconnue')
    discovering.value = false
  },
  onMaxAttempts() {
    discoverError.value = 'Timeout'
    discovering.value = false
  },
})

async function runDiscover() {
  discovering.value = true
  discoverResult.value = null
  discoverSkipped.value = false
  discoverError.value = ''
  try {
    const { data } = await api.post('/api/admin/playlists/discover')
    discoverPoll.start(data.task_id)
  } catch (e) {
    discoverError.value = e.response?.data?.detail || 'Erreur'
    discovering.value = false
  }
}

onMounted(refreshAll)
</script>

<style scoped>
/* Le wrap est le conteneur de requête du toolbar ; les régions .at-* ont leur
   propre contexte de conteneur. */
.apl-wrap {
  container-type: inline-size;
  margin-bottom: var(--space-8);
}

/* ── Barre « Lancer la découverte » : carte à bordure, déclencheur à droite. ── */
.apl-toolbar {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-5);
  margin-bottom: var(--space-5);
  padding: var(--space-4);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-md);
}
.apl-toolbar-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}
.apl-toolbar-action {
  flex: none;
}
.apl-toolbar-title {
  font: 600 var(--fs-title)/1.2 var(--font-ui);
  color: var(--ink);
}
.apl-toolbar-desc {
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
  color: var(--ink-2);
  text-wrap: pretty;
  max-width: 76ch;
}
.apl-running {
  display: flex;
  align-items: center;
  gap: var(--space-15);
  margin-top: var(--space-1);
  font: 400 var(--fs-xs)/1 var(--font-mono);
  color: var(--accent-ink);
}
.apl-skip {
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
.apl-result {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-3);
  margin-top: var(--space-2);
}
.apl-pair {
  display: inline-flex;
  align-items: baseline;
  gap: var(--space-1);
}
.apl-num {
  font: 600 var(--fs-xs)/1 var(--font-mono);
  color: var(--ink);
}
.apl-lbl {
  font: 400 var(--fs-xs)/1 var(--font-ui);
  color: var(--ink-3);
}
.apl-fail {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  color: var(--neg-ink);
}
.apl-fail-word {
  font: 600 var(--fs-xs)/1 var(--font-ui);
}
.apl-fail-msg {
  font: 400 var(--fs-xs)/1.3 var(--font-mono);
  color: var(--ink-2);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  max-width: 340px;
}

/* ── Espacement entre régions. ── */
.apl-region {
  margin-top: var(--space-5);
}

/* ── Cellule titre : source en eyebrow + titre + créateur + badge. ── */
.apl-title-cell {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--space-05) var(--space-15);
  min-width: 0;
}
.apl-owner {
  font: 400 var(--fs-table-sm)/1.3 var(--font-ui);
  color: var(--ink-3);
}
/* « Aurait été suivie » : canal accent (signal du mode observation). */
.apl-pill-auto {
  background: var(--accent-soft);
  color: var(--accent-ink);
}
.apl-muted {
  color: var(--ink-3);
  font-size: var(--fs-table-sm);
}

/* ── Actions de ligne. ── */
.apl-actions {
  display: flex;
  align-items: center;
  gap: var(--space-15);
  flex-wrap: wrap;
  justify-content: flex-end;
}
.apl-err {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  margin-top: var(--space-1);
  font: 400 var(--fs-xs)/1.3 var(--font-mono);
  color: var(--neg-ink);
}

/* ── Voir plus / voir moins. ── */
.apl-show-more {
  color: var(--ink-2);
}
.apl-show-more-chev {
  transition: transform 0.15s;
}
.apl-show-more-chev.open {
  transform: rotate(180deg);
}

.btn:disabled {
  opacity: 0.5;
  cursor: default;
}

/* ── Responsive — palier unique 859 px (cf. socle admin-table.css). ── */
@container (max-width: 859px) {
  .apl-toolbar {
    flex-direction: column;
    align-items: stretch;
  }
  .apl-toolbar-action {
    width: 100%;
  }
  .apl-toolbar-action .btn {
    width: 100%;
    min-height: var(--touch-min);
    justify-content: center;
  }
  .apl-fail-msg {
    max-width: none;
  }
  .apl-actions {
    flex-direction: column;
    align-items: stretch;
    justify-content: stretch;
  }
}
</style>
