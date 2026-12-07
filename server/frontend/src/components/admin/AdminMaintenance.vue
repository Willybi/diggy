<template>
  <!-- Jobs de maintenance (D13) : panneau repliable partagé, rangées archétype A (D4).
       Seul contenu du sous-onglet Système › Maintenance → OUVERT au montage (repliable
       par l'utilisateur). Les boutons de lancement vivent dans le panneau : un job ne
       peut démarrer que panneau ouvert, d'où un `open` statique. -->
  <AdminJobsPanel title="Maintenance" :count="jobs.length" open>
    <div v-for="job in jobs" :key="job.key" class="aj-row">
      <div class="aj-body">
        <h3 class="aj-job-title">{{ job.title }}</h3>
        <p class="aj-job-desc">{{ job.desc }}</p>
        <p v-if="job.running" class="aj-running">
          <AdminIcon name="arc" :size="13" /> Job en cours…
        </p>
        <span v-else-if="job.skipped" class="aj-skip">
          <AdminIcon name="arc" :size="13" /> Déjà en cours
        </span>
        <div v-else-if="job.pairs.length || job.error" class="aj-result">
          <span
            v-for="(p, i) in job.pairs"
            :key="i"
            class="aj-pair"
            :class="`aj-pair--${p.channel}`"
          >
            <AdminIcon :name="channelIcon(p.channel)" :size="13" />
            <span class="aj-num">{{ fmtInt(p.value) }}</span>
            <span class="aj-lbl">{{ p.label }}</span>
          </span>
          <span v-if="job.error" class="aj-fail">
            <AdminIcon name="alert-triangle" :size="13" />
            <span class="aj-fail-word">Échec</span>
            <span class="aj-fail-msg">{{ job.error }}</span>
          </span>
        </div>
      </div>
      <div class="aj-action">
        <button class="btn btn--sm btn--accent" :disabled="job.running" @click="job.run()">
          {{ job.running ? 'En cours…' : job.label }}
        </button>
      </div>
    </div>
  </AdminJobsPanel>
</template>

<script setup>
import { ref, computed } from 'vue'
import api from '../../utils/api.js'
import { useTaskPoll } from '../../composables/useTaskPoll.js'
import AdminIcon from './AdminIcon.vue'
import AdminJobsPanel from './AdminJobsPanel.vue'

// ── Ligne de résultat de job (D3) : paires icône/nombre/label, 3 canaux ──
const CHANNEL_ICON = { success: 'check', neutral: 'skip', error: 'alert-triangle' }
function channelIcon(ch) {
  return CHANNEL_ICON[ch]
}
function fmtInt(n) {
  return Number(n).toLocaleString('fr-FR')
}
function buildPairs(defs) {
  return defs.filter((d) => d.value != null && d.value !== 0)
}

// ── Backfill multi-artistes (job Celery, suivi par poll) ──
const backfilling = ref(false)
const backfillResult = ref(null)
const backfillSkipped = ref(false)
const backfillError = ref('')

const backfillPoll = useTaskPoll((taskId) => `/api/admin/tasks/${taskId}`, {
  intervalMs: 5000,
  maxAttempts: 300,
  onData(st, { stop }) {
    if (st.status === 'done') {
      const result = st.result || {}
      if (result.skipped || result.total == null) {
        backfillSkipped.value = true
      } else {
        backfillResult.value = result
      }
      backfilling.value = false
      stop()
    } else if (st.status === 'error') {
      backfillError.value = st.error || 'Erreur'
      backfilling.value = false
      stop()
    }
  },
  onError(err) {
    backfillError.value = 'Erreur polling: ' + (err.message || 'inconnue')
    backfilling.value = false
  },
  onMaxAttempts() {
    backfillError.value = 'Timeout'
    backfilling.value = false
  },
})

async function runBackfill() {
  backfilling.value = true
  backfillResult.value = null
  backfillSkipped.value = false
  backfillError.value = ''
  try {
    const { data } = await api.post('/api/admin/artists/backfill-multi-artists')
    backfillPoll.start(data.task_id)
  } catch (e) {
    backfillError.value = e.response?.data?.detail || 'Erreur'
    backfilling.value = false
  }
}

// ── Artworks playlists (réponse synchrone, ~1 s/playlist) ──
const fetchingPlArtworks = ref(false)
const plArtworksResult = ref(null)
const plArtworksError = ref('')

async function runFetchPlArtworks() {
  fetchingPlArtworks.value = true
  plArtworksResult.value = null
  plArtworksError.value = ''
  try {
    const { data } = await api.post('/api/admin/playlists/fetch-artworks')
    plArtworksResult.value = data
  } catch (e) {
    plArtworksError.value = e.response?.data?.detail || 'Erreur'
  } finally {
    fetchingPlArtworks.value = false
  }
}

// Descripteur des jobs : projection d'affichage, le compteur du panneau en dérive.
const jobs = computed(() => [
  {
    key: 'backfill',
    title: 'Backfill multi-artistes',
    desc: 'Re-interroge Deezer pour les titres à un seul artiste afin de découvrir les contributeurs manquants. Sans effet destructif.',
    running: backfilling.value,
    skipped: backfillSkipped.value,
    label: 'Lancer le backfill',
    error: backfillError.value,
    run: runBackfill,
    pairs: backfillResult.value
      ? buildPairs([
          { value: backfillResult.value.enriched, label: 'enrichis', channel: 'success' },
          { value: backfillResult.value.errors, label: 'erreurs', channel: 'error' },
          { value: backfillResult.value.total, label: 'traités', channel: 'neutral' },
        ])
      : [],
  },
  {
    key: 'pl-artworks',
    title: 'Artworks playlists',
    desc: 'Fetche les images Deezer pour toutes les playlists sans artwork. Synchrone (~1s/playlist).',
    running: fetchingPlArtworks.value,
    skipped: false,
    label: 'Fetch artworks playlists',
    error: plArtworksError.value,
    run: runFetchPlArtworks,
    pairs: plArtworksResult.value
      ? buildPairs([
          { value: plArtworksResult.value.fetched, label: 'importés', channel: 'success' },
          { value: plArtworksResult.value.total, label: 'sans artwork', channel: 'neutral' },
          { value: plArtworksResult.value.failed, label: 'échoués', channel: 'error' },
        ])
      : [],
  },
])
</script>

<style scoped>
/* ── Rangées de jobs — archétype A (D4). Le cadre de région vient d'AdminJobsPanel. ── */
.aj-row {
  display: flex;
  align-items: flex-start;
  gap: var(--space-5);
  padding: var(--space-4);
}
.aj-row + .aj-row {
  border-top: 1px solid var(--line);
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

/* ── Responsive — palier unique 859 px (D18) : rangée en pile, cibles 44 px. ── */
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
}
</style>
