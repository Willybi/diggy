<template>
  <section class="apl-wrap">
    <!-- Gabarit D13 : À revoir (Candidates) → Gérer (Suivies manuellement, Suivies
         automatiquement, Écartées) → Jobs manuels repliés (Découverte). -->

    <!-- Candidates : playlists découvertes en attente de décision, meilleur score
         d'abord (l'API renvoie déjà l'ordre). Pagination serveur. -->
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
            <tr v-for="c in candidates" :key="c.id" class="apl-cand-row">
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

      <div v-if="totalCandPages > 1" class="at-pager">
        <button class="btn btn--sm" :disabled="candPage <= 1" @click="prevCandPage">
          Précédent
        </button>
        <span class="at-pager-count">{{ candPage }} / {{ totalCandPages }}</span>
        <button class="btn btn--sm" :disabled="candPage >= totalCandPages" @click="nextCandPage">
          Suivant
        </button>
      </div>
    </div>

    <!-- Suivies manuellement : playlists ajoutées à la main (origin='manual', encore
         surveillées). Ajout par URL → POST /api/watchlist/ (jusqu'ici curl only).
         Pagination serveur. -->
    <div class="at-region apl-region apl-manual">
      <div class="at-head">
        <h2 class="at-title">
          Suivies manuellement
          <span v-if="totalManual" class="at-count">{{ fmtInt(totalManual) }}</span>
        </h2>
      </div>

      <div class="apl-add">
        <div class="apl-add-form">
          <input
            v-model="addUrl"
            class="apl-input"
            type="text"
            placeholder="https://www.deezer.com/playlist/…"
            aria-label="URL de la playlist à suivre"
            @input="addError = ''"
            @keyup.enter="addPlaylist"
          />
          <button
            class="btn btn--sm btn--accent"
            :disabled="adding || !addUrl.trim()"
            @click="addPlaylist"
          >
            {{ adding ? 'Ajout…' : 'Ajouter une playlist' }}
          </button>
        </div>
        <p v-if="addError" class="apl-err apl-add-err">
          <AdminIcon name="alert-triangle" :size="13" /> {{ addError }}
        </p>
      </div>

      <div v-if="loadingManual" class="at-empty">Chargement…</div>
      <div v-else-if="errorManual" class="at-empty">
        Erreur de chargement des playlists suivies manuellement.
      </div>
      <div v-else-if="manualItems.length === 0" class="at-empty">
        Aucune playlist suivie manuellement.
      </div>

      <div v-else class="at-scroll">
        <table class="at-table">
          <thead>
            <tr>
              <th>Playlist</th>
              <th>Titres</th>
              <th>Dernier crawl</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="p in manualItems" :key="p.id" class="apl-manual-row">
              <td data-label="Playlist" data-lead>
                <div class="apl-title-cell">
                  <span class="at-source">{{ sourceLabel(p.source) }}</span>
                  <span class="at-id">{{ p.title || p.external_id }}</span>
                  <span v-if="p.owner" class="apl-owner">{{ p.owner }}</span>
                </div>
              </td>
              <td data-label="Titres">
                <span class="at-tech">{{ fmtCount(p.track_count) }}</span>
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

      <div v-if="totalManualPages > 1" class="at-pager">
        <button class="btn btn--sm" :disabled="manualPage <= 1" @click="prevManualPage">
          Précédent
        </button>
        <span class="at-pager-count">{{ manualPage }} / {{ totalManualPages }}</span>
        <button
          class="btn btn--sm"
          :disabled="manualPage >= totalManualPages"
          @click="nextManualPage"
        >
          Suivant
        </button>
      </div>
    </div>

    <!-- Suivies automatiquement : playlists que la découverte suit d'office
         (origin='auto', encore surveillées), avec leur série de semaines basses.
         Pagination serveur. -->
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
            <tr v-for="p in autoItems" :key="p.id" class="apl-auto-row">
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

      <div v-if="totalAutoPages > 1" class="at-pager">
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
         chacune réintégrable via l'endpoint de son type. L'API renvoie TOUT →
         pagination côté client (aucun nouvel appel). -->
    <div class="at-region apl-region apl-dismissed">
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
            <tr v-for="d in dismissedPager.items.value" :key="d.key" class="apl-dismissed-row">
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

      <div v-if="dismissedPager.totalPages.value > 1" class="at-pager">
        <button
          class="btn btn--sm"
          :disabled="dismissedPager.page.value <= 1"
          @click="dismissedPager.prev"
        >
          Précédent
        </button>
        <span class="at-pager-count"
          >{{ dismissedPager.page.value }} / {{ dismissedPager.totalPages.value }}</span
        >
        <button
          class="btn btn--sm"
          :disabled="dismissedPager.page.value >= dismissedPager.totalPages.value"
          @click="dismissedPager.next"
        >
          Suivant
        </button>
      </div>
    </div>

    <!-- Lancer la découverte (job + poller) dans le panneau « Jobs manuels » (D13),
         en bas : ouvert d'office pendant un run. Dispatche la tâche Celery
         discover_playlists, suit son avancement via /admin/tasks/{id}, puis
         rafraîchit les blocs. -->
    <AdminJobsPanel :open="discovering">
      <div class="apl-toolbar">
        <div class="apl-toolbar-body">
          <h3 class="apl-toolbar-title">Découverte des playlists</h3>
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
    </AdminJobsPanel>
  </section>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import api from '../../utils/api.js'
import { useTaskPoll } from '../../composables/useTaskPoll.js'
import AdminIcon from './AdminIcon.vue'
import AdminJobsPanel from './AdminJobsPanel.vue'
import { useClientPager } from './clientPager.js'

const PER_PAGE = 50
// Miroir du défaut back `RETIRE_AFTER_LOW_WEEKS` (workers/playlist_scoring.py) :
// une playlist auto est retirée après 4 semaines basses consécutives.
const RETIRE_AFTER_LOW_WEEKS = 4

const SOURCE_LABELS = {
  deezer: 'Deezer',
  tidal: 'Tidal',
  beatport: 'Beatport',
  spotify: 'Spotify',
}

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

// ── Candidates (paginées côté serveur) ──
const candidates = ref([])
const totalCand = ref(0)
const candPage = ref(1)
const loadingCand = ref(false)
const errorCand = ref(false)
const totalCandPages = computed(() => Math.ceil(totalCand.value / PER_PAGE))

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

// ── Suivies manuellement (paginées côté serveur) ──
const manualItems = ref([])
const totalManual = ref(0)
const manualPage = ref(1)
const loadingManual = ref(false)
const errorManual = ref(false)
const totalManualPages = computed(() => Math.ceil(totalManual.value / PER_PAGE))

async function fetchManual() {
  loadingManual.value = true
  errorManual.value = false
  try {
    const { data } = await api.get('/api/admin/playlists/manual', {
      params: { limit: PER_PAGE, offset: (manualPage.value - 1) * PER_PAGE },
    })
    manualItems.value = data.items || []
    totalManual.value = data.total || 0
  } catch {
    errorManual.value = true
    manualItems.value = []
    totalManual.value = 0
  } finally {
    loadingManual.value = false
  }
}
function prevManualPage() {
  if (manualPage.value <= 1) return
  manualPage.value--
  fetchManual()
}
function nextManualPage() {
  if (manualPage.value >= totalManualPages.value) return
  manualPage.value++
  fetchManual()
}

// ── Ajout d'une playlist par URL → POST /api/watchlist/ {external_id, source}
// (WatchedEntityIn). Parseur calqué sur celui de WatchlistView (mêmes sources et
// formats reconnus). ──
const addUrl = ref('')
const adding = ref(false)
const addError = ref('')

function parsePlaylistInput(input) {
  const s = input.trim()
  let match = s.match(/deezer\.com\/.*playlist\/(\d+)/)
  if (match) return { external_id: match[1], source: 'deezer' }
  match = s.match(/tidal\.com\/(?:browse\/)?playlist\/([a-f0-9-]+)/i)
  if (match) return { external_id: match[1], source: 'tidal' }
  match = s.match(/open\.spotify\.com\/playlist\/([a-zA-Z0-9]+)/)
  if (match) return { external_id: match[1], source: 'spotify' }
  if (/^\d+$/.test(s)) return { external_id: s, source: 'deezer' }
  if (/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(s))
    return { external_id: s, source: 'tidal' }
  return null
}

async function addPlaylist() {
  if (adding.value || !addUrl.value.trim()) return
  addError.value = ''
  const parsed = parsePlaylistInput(addUrl.value)
  if (!parsed) {
    addError.value = 'URL non reconnue — colle un lien de playlist Deezer, Tidal ou Spotify.'
    return
  }
  adding.value = true
  try {
    await api.post('/api/watchlist/', parsed)
    addUrl.value = ''
    manualPage.value = 1
    await fetchManual()
  } catch (e) {
    // 4xx affiché inline : l'intercepteur api ne toaste que les 5xx.
    if (e.response?.status === 409) addError.value = 'Playlist déjà suivie'
    else addError.value = e.response?.data?.detail || 'Ajout impossible'
  } finally {
    adding.value = false
  }
}

// ── Suivies automatiquement (paginées côté serveur) ──
const autoItems = ref([])
const totalAuto = ref(0)
const autoPage = ref(1)
const loadingAuto = ref(false)
const errorAuto = ref(false)
const totalAutoPages = computed(() => Math.ceil(totalAuto.value / PER_PAGE))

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
// { kind, key, item, date } (date = decided_at / signals.retired_at). L'API renvoie
// tout → pagination côté client. ──
const dismissedCandidates = ref([])
const retired = ref([])
const loadingDismissed = ref(false)
const errorDismissed = ref(false)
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
const dismissedPager = useClientPager(dismissedRows)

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
  // Une candidate acceptée devient une playlist suivie manuellement.
  return runRowAction(
    candKey(c),
    `/api/admin/playlists/candidates/${c.id}/accept`,
    'Suivi impossible',
    [fetchCandidates, fetchManual],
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
// Retirer vaut pour toute origine (manuelle ou auto) : on recharge les deux listes
// de suivies et les écartées.
function retirePlaylist(p) {
  return runRowAction(plKey(p), `/api/admin/playlists/${p.id}/retire`, 'Retrait impossible', [
    fetchManual,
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
  // Une playlist retirée peut être manuelle ou auto : les deux listes sont rechargées.
  return runRowAction(
    d.key,
    `/api/admin/playlists/${d.item.id}/reinstate`,
    'Réintégration impossible',
    [fetchManual, fetchAuto, fetchDismissed],
  )
}

function refreshAll() {
  return Promise.all([fetchCandidates(), fetchManual(), fetchAuto(), fetchDismissed()])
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
/* Conteneurs de requête : la rangée de découverte se résout sur le corps
   d'AdminJobsPanel, les régions .at-* sur elles-mêmes. Le wrap reste un conteneur
   de repli. La marge basse finale est portée par AdminJobsPanel. */
.apl-wrap {
  container-type: inline-size;
}
.apl-wrap > .at-region {
  margin-bottom: var(--space-5);
}

/* ── Rangée « Découverte des playlists » (archétype A) : le cadre de carte vient
   d'AdminJobsPanel, déclencheur à droite. ── */
.apl-toolbar {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-5);
  padding: var(--space-4);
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

/* ── Ajout d'une playlist (Suivies manuellement) : formulaire sous l'en-tête. ── */
.apl-add {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding: var(--space-3) var(--space-4);
  border-bottom: 1px solid var(--line);
}
.apl-add-form {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
}
/* Champ de saisie calqué sur .chn-input d'AdminChannels. */
.apl-input {
  flex: 1;
  min-width: 220px;
  height: 38px;
  padding: 0 var(--space-2);
  background: var(--surface-2);
  border: 1px solid var(--line-2);
  border-radius: var(--r-sm);
  color: var(--ink);
  font: 400 var(--fs-input)/1 var(--font-mono);
}
.apl-input:focus {
  outline: 2px solid var(--accent);
  outline-offset: -1px;
}
.apl-add-err {
  margin-top: 0;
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
  .apl-add-form {
    flex-direction: column;
    align-items: stretch;
  }
  .apl-input {
    width: 100%;
    min-width: 0;
  }
  .apl-add-form .btn {
    min-height: var(--touch-min);
    justify-content: center;
  }
  .apl-actions {
    flex-direction: column;
    align-items: stretch;
    justify-content: stretch;
  }
}
</style>
