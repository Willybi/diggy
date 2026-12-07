<template>
  <section class="dq-wrap">
    <div class="at-region">
      <div class="at-head">
        <h2 class="at-title">
          Tâches en échec
          <span v-if="total" class="at-count">{{ total.toLocaleString('fr-FR') }}</span>
        </h2>
        <button
          v-if="total > 0 && !confirming"
          class="btn btn--sm btn--danger dq-danger"
          :disabled="clearing"
          @click="askClear"
        >
          <AdminIcon name="trash" :size="13" />
          Vider la DLQ…
        </button>
      </div>

      <!-- Confirmation inline (D6) : dépliée sous l'en-tête, pas de modale. -->
      <div v-if="confirming" class="dq-confirm">
        <span class="dq-confirm-mark">
          <AdminIcon name="alert-triangle" :size="15" />
        </span>
        <div class="dq-confirm-body">
          <p class="dq-confirm-q">Vider la file des tâches en échec&nbsp;?</p>
          <p class="dq-confirm-consequence">
            Les <span class="dq-mono">{{ total.toLocaleString('fr-FR') }}</span> entrées (tâche,
            arguments, exception) sont supprimées définitivement. Les tâches ne sont pas relancées.
          </p>
          <div class="dq-confirm-actions">
            <button class="btn btn--sm" :disabled="clearing" @click="cancelClear">Annuler</button>
            <button class="btn btn--sm btn--danger dq-danger" :disabled="clearing" @click="doClear">
              {{ clearing ? 'Suppression…' : 'Confirmer la suppression' }}
            </button>
          </div>
        </div>
      </div>

      <!-- Résultat NEUTRE (D6) : la purge a réussi, rien d'alarmant à peindre. -->
      <div v-if="clearedCount != null || clearError" class="dq-result">
        <span v-if="clearedCount != null" class="dq-pair">
          <AdminIcon name="skip" :size="13" />
          <span class="dq-num">{{ clearedCount.toLocaleString('fr-FR') }}</span>
          <span class="dq-lbl">{{
            clearedCount > 1 ? 'entrées supprimées' : 'entrée supprimée'
          }}</span>
        </span>
        <span v-if="clearError" class="dq-fail">
          <AdminIcon name="alert-triangle" :size="13" />
          <span class="dq-fail-word">Échec</span>
          <span class="dq-fail-msg">{{ clearError }}</span>
        </span>
      </div>

      <div v-if="loading" class="at-empty">Chargement…</div>
      <div v-else-if="error" class="at-empty dq-error">{{ error }}</div>
      <div v-else-if="!available" class="at-empty dq-error">
        File des tâches en échec indisponible : Redis injoignable.
      </div>
      <div v-else-if="items.length === 0" class="at-empty">Aucune tâche en échec.</div>

      <div v-else class="at-scroll">
        <table class="at-table">
          <thead>
            <tr>
              <th>Tâche</th>
              <th>Date</th>
              <th>Exception</th>
              <th>Détails</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(entry, i) in items" :key="entry.task_id || `raw-${page}-${i}`">
              <template v-if="isRaw(entry)">
                <td data-label="Tâche" data-lead>
                  <span class="at-pill at-pill--neutral">Entrée illisible</span>
                </td>
                <td class="at-tech" data-label="Date">—</td>
                <td data-label="Exception" data-stack>
                  <span class="dq-raw">{{ entry.raw }}</span>
                </td>
                <td data-label="Détails"><span class="dq-dash">—</span></td>
              </template>
              <template v-else>
                <td data-label="Tâche" data-lead>
                  <span class="at-id">{{ entry.task_name || '—' }}</span>
                </td>
                <td class="at-tech" data-label="Date">{{ formatDate(entry.failed_at) }}</td>
                <td data-label="Exception" data-stack>
                  <span v-if="entry.exception" class="at-err-msg" :title="entry.exception">
                    {{ entry.exception }}
                  </span>
                  <span v-else class="dq-dash">—</span>
                </td>
                <td data-label="Détails" data-stack>
                  <details class="at-details">
                    <summary>
                      <AdminIcon name="chevron" :size="11" class="at-details-chev" />
                      Voir le payload
                    </summary>
                    <div class="at-kv">
                      <span class="at-kv-k">task_id</span>
                      <span class="at-kv-v">{{ entry.task_id || '—' }}</span>
                      <span class="at-kv-k">args</span>
                      <span class="at-kv-v dq-json">{{ formatJson(entry.args) }}</span>
                      <span class="at-kv-k">kwargs</span>
                      <span class="at-kv-v dq-json">{{ formatJson(entry.kwargs) }}</span>
                    </div>
                  </details>
                </td>
              </template>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="available && totalPages > 1" class="at-pager">
        <button class="btn btn--sm" :disabled="page <= 1" @click="prevPage()">Précédent</button>
        <span class="at-pager-count">{{ page }} / {{ totalPages }}</span>
        <button class="btn btn--sm" :disabled="page >= totalPages" @click="nextPage()">
          Suivant
        </button>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import api from '../../utils/api.js'
import AdminIcon from './AdminIcon.vue'

const PER_PAGE = 50

const items = ref([])
const total = ref(0)
const available = ref(true)
const page = ref(1)
const loading = ref(false)
const error = ref('')

const totalPages = computed(() => Math.ceil(total.value / PER_PAGE))

// GET /admin/dlq est fail-open : Redis injoignable → { available: false, total: null }.
async function fetchPage() {
  loading.value = true
  error.value = ''
  try {
    const { data } = await api.get('/api/admin/dlq', {
      params: { page: page.value, page_size: PER_PAGE },
    })
    available.value = data.available
    items.value = data.items || []
    total.value = data.total ?? 0
  } catch (e) {
    error.value = e.response?.data?.detail || 'Erreur de chargement de la file'
    items.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

function prevPage() {
  if (page.value <= 1) return
  page.value--
  fetchPage()
}

function nextPage() {
  if (page.value >= totalPages.value) return
  page.value++
  fetchPage()
}

// Un élément non parsable côté back ne porte que `raw` (la chaîne stockée).
function isRaw(entry) {
  return entry.raw != null && entry.task_name == null && entry.task_id == null
}

function formatJson(v) {
  if (v == null) return '—'
  return JSON.stringify(v)
}

function formatDate(iso) {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (n) => String(n).padStart(2, '0')
  return `${pad(d.getDate())}/${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

// ── Purge (destructif, confirmation inline) ──
const confirming = ref(false)
const clearing = ref(false)
const clearedCount = ref(null)
const clearError = ref('')

function askClear() {
  clearedCount.value = null
  clearError.value = ''
  confirming.value = true
}

function cancelClear() {
  confirming.value = false
}

async function doClear() {
  clearing.value = true
  clearError.value = ''
  try {
    const { data } = await api.delete('/api/admin/dlq')
    clearedCount.value = data.cleared
    confirming.value = false
    page.value = 1
    await fetchPage()
  } catch (e) {
    clearError.value = e.response?.data?.detail || 'Erreur'
  } finally {
    clearing.value = false
  }
}

onMounted(() => {
  fetchPage()
})
</script>

<style scoped>
.dq-wrap {
  margin-bottom: var(--space-8);
}

/* Erreur / Redis injoignable : même ligne que l'état vide, teinte négative. */
.dq-error {
  color: var(--neg-ink);
}

.dq-dash {
  font: 400 var(--fs-xs)/1 var(--font-mono);
  color: var(--ink-3);
}

/* Entrée illisible : chaîne brute affichée telle quelle, bornée par la cellule. */
.dq-raw {
  display: block;
  max-width: 480px;
  font: 400 var(--fs-xs)/1.4 var(--font-mono);
  color: var(--ink-2);
  word-break: break-all;
}

/* args / kwargs : JSON compact, retour à la ligne forcé (pas de débordement). */
.dq-json {
  word-break: break-all;
}

/* buttons.css ne colore `.btn--danger` qu'au :hover → état de repos de CONTOUR
   (même correctif que l'ancien reset Beatport), sans toucher buttons.css. */
.dq-danger {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  color: var(--neg-ink);
  border-color: var(--neg);
}

/* Confirmation inline danger (D6) : --neg cantonné (filet, pastille, bouton). */
.dq-confirm {
  display: flex;
  align-items: flex-start;
  gap: var(--space-3);
  margin: var(--space-3) var(--space-4);
  padding: var(--space-3) var(--space-4);
  background: var(--surface-2);
  border: 1px solid var(--neg);
  border-radius: var(--r-sm);
}
.dq-confirm-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  flex: none;
  border-radius: var(--r-pill);
  background: var(--neg-soft);
  color: var(--neg-ink);
}
.dq-confirm-body {
  flex: 1;
  min-width: 0;
}
.dq-confirm-q {
  font: 600 var(--fs-base)/1.3 var(--font-ui);
  color: var(--ink);
}
.dq-confirm-consequence {
  margin-top: var(--space-1);
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
  color: var(--ink-2);
  text-wrap: pretty;
}
.dq-mono {
  font-family: var(--font-mono);
  color: var(--ink);
}
.dq-confirm-actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
  margin-top: var(--space-25);
}

/* Ligne de résultat (D3) : paire icône + nombre mono + label, canal neutre. */
.dq-result {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-3);
  margin: var(--space-3) var(--space-4);
}
.dq-pair {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  color: var(--ink-2);
}
.dq-num {
  font: 600 var(--fs-xs)/1 var(--font-mono);
}
.dq-lbl {
  font: 400 var(--fs-xs)/1 var(--font-ui);
  color: var(--ink-3);
}
.dq-fail {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  color: var(--neg-ink);
}
.dq-fail-word {
  font: 600 var(--fs-xs)/1 var(--font-ui);
}
.dq-fail-msg {
  font: 400 var(--fs-xs)/1.3 var(--font-mono);
  color: var(--ink-2);
}

.btn:disabled {
  opacity: 0.5;
  cursor: default;
}

/* ── Responsive — palier unique 859 px (D18) : cibles 44 px. ── */
@container (max-width: 859px) {
  .at-head .dq-danger {
    width: 100%;
    min-height: var(--touch-min);
    justify-content: center;
  }
  .dq-confirm-actions .btn {
    flex: 1;
    min-height: var(--touch-min);
    justify-content: center;
  }
  .dq-raw {
    max-width: none;
  }
}
</style>
