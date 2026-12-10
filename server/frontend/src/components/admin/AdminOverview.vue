<template>
  <div class="overview">
    <!-- ── Ligne de synthèse ── -->
    <div class="oc-summary">
      <div class="oc-summary-text">
        <p v-if="backlog" class="oc-summary-line">{{ summaryLine }}</p>
        <span v-else-if="!error" class="sk sk-summary"></span>
        <span class="oc-snapshot">Snapshot {{ backlog ? snapshotLabel : '—' }}</span>
      </div>
      <button class="btn btn--sm oc-refresh" :disabled="loading" @click="refreshAll">
        <AdminIcon name="refresh" :size="14" :class="{ spinning: loading }" />
        Actualiser
      </button>
    </div>

    <!-- ── À revoir : files qui attendent une décision humaine (aucun job ici) ── -->
    <section class="oc-section">
      <h2 class="oc-section-title">À revoir</h2>

      <!-- Erreur de chargement du backlog : bandeau, grille NON rendue. N'affecte
           pas la section Santé, chargée indépendamment. -->
      <div v-if="error" class="oc-error" role="alert">
        <span class="oc-error-badge">
          <AdminIcon name="alert-triangle" :size="16" />
        </span>
        <div class="oc-error-body">
          <p class="oc-error-title">Backlog indisponible</p>
          <p class="oc-error-text">
            L'appel à <span class="mono">/api/admin/backlog</span> a échoué. Les onglets restent
            utilisables ; les compteurs à revoir sont masqués tant que le backlog n'est pas chargé.
          </p>
          <button class="btn btn--sm" @click="emit('refresh')">Réessayer</button>
        </div>
      </div>

      <div v-else class="oc-grid">
        <!-- Squelette 1er affichage : forme de grille connue, aucun saut de layout -->
        <template v-if="!backlog">
          <div v-for="n in CARDS.length" :key="`sk-${n}`" class="oc-card oc-card--skel">
            <span class="sk sk-eyebrow"></span>
            <span class="sk sk-title"></span>
            <span class="sk sk-counter"></span>
            <span class="sk sk-action"></span>
          </div>
        </template>

        <template v-else>
          <article
            v-for="card in resolvedCards"
            :key="card.id"
            class="oc-card"
            :class="`oc-card--${card.regime}`"
          >
            <span class="oc-eyebrow">{{ card.eyebrow }}</span>
            <h3 class="oc-title">{{ card.title }}</h3>

            <div class="oc-counter">
              <template v-if="card.regime === 'backlog'">
                <span class="oc-value">{{ fmtInt(card.counter) }}</span>
                <span class="oc-unit">{{ card.unit }}</span>
              </template>
              <template v-else-if="card.regime === 'ok'">
                <span class="oc-check">
                  <AdminIcon name="check" :size="14" />
                </span>
                <span class="oc-uptodate">À jour</span>
              </template>
              <template v-else>
                <span class="oc-unknown">—</span>
              </template>
            </div>

            <p v-if="card.contextText" class="oc-context">{{ card.contextText }}</p>

            <div class="oc-actions">
              <button class="btn btn--sm" @click="emit('navigate', card.target)">
                {{ card.navLabel }}
              </button>
            </div>
          </article>
        </template>
      </div>
    </section>

    <!-- ── Santé : alertes calculées depuis /api/admin/monitoring (fetch propre) ── -->
    <section class="oc-section">
      <h2 class="oc-section-title">Santé</h2>

      <div v-if="healthLoading && !monitoring" class="oh-list">
        <span class="sk sk-alert"></span>
      </div>

      <div v-else-if="healthError" class="oh-unavailable" role="alert">
        <span>Santé indisponible : l'appel à</span>
        <span class="mono">/api/admin/monitoring</span>
        <span>a échoué.</span>
        <button class="oc-link" @click="loadMonitoring">Réessayer</button>
      </div>

      <div v-else-if="!healthAlerts.length" class="oh-nominal">
        <span class="oc-check">
          <AdminIcon name="check" :size="14" />
        </span>
        <span class="oh-nominal-text">Tout est nominal</span>
      </div>

      <ul v-else class="oh-list">
        <li
          v-for="alert in healthAlerts"
          :key="alert.id"
          class="oh-alert"
          :class="`oh-alert--${alert.tone}`"
        >
          <span class="oh-alert-icon">
            <AdminIcon name="alert-triangle" :size="15" />
          </span>
          <div class="oh-alert-body">
            <p class="oh-alert-title">{{ alert.title }}</p>
            <p class="oh-alert-detail">{{ alert.detail }}</p>
          </div>
          <button class="btn btn--sm oh-alert-action" @click="emit('navigate', alert.target)">
            {{ alert.navLabel }}
          </button>
        </li>
      </ul>
    </section>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import api from '../../utils/api.js'
import AdminIcon from './AdminIcon.vue'

const props = defineProps({
  backlog: { type: Object, default: null },
  loading: { type: Boolean, default: false },
  error: { type: Boolean, default: false },
})
const emit = defineEmits(['refresh', 'navigate'])

// ── « À revoir » : uniquement les files qui attendent une DÉCISION HUMAINE.
// Les backlogs qui se drainent seuls (Beatport, Deezer, BPM, artistes à lier,
// pochettes, recrawl, titres sans genre, playlists dues) vivent dans
// Système > Santé (AdminMonitoring), plus ici.
// `group`/`field` pointent dans la réponse de /api/admin/backlog ; `target` est
// le chemin `tab/sub` émis via navigate (routé par la coque admin, lot L6).
const CARDS = [
  {
    id: 'artist-flags',
    eyebrow: 'Artistes',
    title: 'Flags en attente',
    group: 'artist_flags',
    field: 'pending',
    unit: 'flags',
    context: () => "noms d'artistes à découper ou garder",
    navLabel: 'Ouvrir la revue',
    target: 'artists/flags',
  },
  {
    id: 'sets-flags',
    eyebrow: 'Sets',
    title: 'Set-flags en attente',
    group: 'sets',
    field: 'flags_pending',
    unit: 'paires',
    context: () => 'doublons à trancher',
    navLabel: 'Ouvrir la revue',
    target: 'sets',
  },
  {
    id: 'playlists-candidates',
    eyebrow: 'Sources',
    title: 'Playlists candidates',
    group: 'playlists',
    field: 'candidates_pending',
    unit: 'playlists',
    context: () => 'à accepter ou écarter',
    navLabel: 'Voir les candidates',
    target: 'sources/playlists',
  },
  {
    id: 'channels-proposals',
    eyebrow: 'Sources',
    title: 'Chaînes à valider',
    group: 'channels',
    field: 'proposals_pending',
    unit: 'propositions',
    context: () => 'liaisons chaîne YouTube ↔ artiste ou organisateur',
    navLabel: 'Voir les propositions',
    target: 'sources/channels',
  },
  {
    id: 'genres-mappings',
    eyebrow: 'Genres',
    title: 'Mappings non mappés',
    group: 'genres',
    field: 'mappings_unmapped',
    unit: 'mappings',
    context: () => 'nom brut sans node',
    navLabel: 'Voir les mappings',
    target: 'genres',
  },
  {
    id: 'crawl-dlq',
    eyebrow: 'Système',
    title: "File d'échec (DLQ)",
    group: 'crawl',
    field: 'dlq',
    unit: 'entrées',
    context: (b) => (b.crawl?.dlq == null ? 'Redis injoignable' : 'tâches Celery en échec'),
    navLabel: 'Voir la DLQ',
    target: 'system/dlq',
  },
]

// Chaque carte a 3 régimes selon SON compteur :
//   'backlog' → compteur > 0 (décision en attente)
//   'ok'      → compteur === 0 (« À jour ✓ », le zéro n'est jamais écrit)
//   'unknown' → compteur == null (seul cas : DLQ quand Redis est injoignable —
//               un faux « à jour » serait trompeur ; ce n'est PAS « en attente »)
function counterOf(card) {
  const g = props.backlog?.[card.group]
  return g ? g[card.field] : null
}
function regimeOf(card) {
  const c = counterOf(card)
  if (c == null) return 'unknown'
  return c > 0 ? 'backlog' : 'ok'
}

const resolvedCards = computed(() =>
  CARDS.map((card) => ({
    ...card,
    counter: counterOf(card),
    regime: regimeOf(card),
    contextText: card.context && props.backlog ? card.context(props.backlog) : null,
  })),
)

// Synthèse : nombre d'éléments à revoir (somme des compteurs > 0, unknown exclu)
// et nombre de files concernées.
const pendingCards = computed(() => resolvedCards.value.filter((c) => c.regime === 'backlog'))
const summaryLine = computed(() => {
  const files = pendingCards.value.length
  if (files === 0) return 'Rien à revoir.'
  const items = pendingCards.value.reduce((s, c) => s + Number(c.counter), 0)
  const itemsLabel = items === 1 ? '1 élément à revoir' : `${fmtInt(items)} éléments à revoir`
  return `${itemsLabel} dans ${files} file${files > 1 ? 's' : ''}.`
})

const snapshotLabel = computed(() => {
  const iso = props.backlog?.captured_at
  if (!iso) return '—'
  const d = new Date(iso)
  const p = (v) => String(v).padStart(2, '0')
  return `${p(d.getDate())}/${p(d.getMonth() + 1)} · ${p(d.getHours())}:${p(d.getMinutes())}`
})

// ── Santé : l'Aperçu charge lui-même GET /api/admin/monitoring, indépendamment
// du backlog (son échec n'affecte jamais « À revoir », et inversement). ──
const monitoring = ref(null)
const healthLoading = ref(false)
const healthError = ref(false)

async function loadMonitoring() {
  healthLoading.value = true
  healthError.value = false
  try {
    const { data } = await api.get('/api/admin/monitoring')
    monitoring.value = data
  } catch {
    healthError.value = true
  } finally {
    healthLoading.value = false
  }
}
onMounted(loadMonitoring)

// « Actualiser » : le backlog est porté par le parent (emit), la santé par l'Aperçu.
function refreshAll() {
  emit('refresh')
  loadMonitoring()
}

const TASK_LABELS = {
  enrich_catalog: 'Enrich Deezer',
  enrich_beatport: 'Enrich Beatport',
  crawl_radar: 'Crawl playlists',
  crawl_single_playlist: 'Crawl playlist',
  crawl_trackid_latest: 'Crawl TrackID',
  backfill_trackid_sets: 'Backfill sets',
  recrawl_incomplete_sets: 'Recrawl sets',
  compute_trends: 'Tendances',
  check_followed_artists: 'Artistes suivis',
  link_set_artists: 'Artistes sets',
  recompute_artist_cohort: 'Cohorte artistes',
}
function taskLabel(t) {
  return TASK_LABELS[t] || t
}

// Règles des alertes de santé (champs réels de MonitoringResponse /
// BacklogResponse, cf. server/api/schemas/admin.py) :
//
// 1. Beatport (→ system/health) — seulement si `beatport_health` est présent
//    (clé absente = ancien back / lecture KO → pas d'alerte, état inconnu) :
//    - authentification non OK = `auth` null (état illisible), OU circuit ouvert
//      (`auth.circuit_open_until` dans le futur — le back le vide à expiration,
//      la garde de date protège d'une valeur périmée), OU
//      `auth.consecutive_failures` > 0 ;
//    - OU `last_24h.degraded_runs` > 0 (runs du drain enregistrés « degraded »).
//    `last_24h.aborted_runs` n'est PAS une alerte : il compte aussi le plafond
//    quotidien atteint (`daily_cap`), arrêt attendu. Les runs Beatport au statut
//    `error` ne sont pas comptés dans `last_24h` : ils remontent par la règle 2.
//    Ton : `neg` si circuit ouvert ou auth illisible, sinon `warn`.
// 2. Runs en échec / dégradés (→ system/logs) — `status.last_runs` (dernier run
//    par tâche/source) au statut `error` ou `degraded`. Une seule alerte qui les
//    liste. Ton : `neg` s'il y a au moins un `error`, sinon `warn`.
// 3. DLQ (→ system/dlq) — `backlog.crawl.dlq` > 0 (null = Redis injoignable →
//    pas d'alerte : le régime inconnu est déjà montré dans « À revoir »). Ton `warn`.
// 4. Échantillonneur horaire arrêté (→ system/health) — `status.snapshot_stale`
//    === true (calculé par le back : aucun snapshot, ou le dernier plus vieux que
//    SNAPSHOT_STALE_AFTER = 2 h). Absent ou false → pas d'alerte. L'âge vient de
//    `status.snapshot_age_seconds` (null quand aucun snapshot n'existe). Ton `warn`.
const healthAlerts = computed(() => {
  const out = []
  const m = monitoring.value

  const bh = m?.beatport_health
  if (bh) {
    const auth = bh.auth
    const reasons = []
    let tone = 'warn'
    if (!auth) {
      reasons.push("état d'authentification illisible")
      tone = 'neg'
    } else {
      const until = auth.circuit_open_until ? new Date(auth.circuit_open_until).getTime() : NaN
      if (Number.isFinite(until) && until > Date.now()) {
        reasons.push('circuit ouvert, appels suspendus')
        tone = 'neg'
      }
      const failures = Number(auth.consecutive_failures)
      if (Number.isFinite(failures) && failures > 0) {
        reasons.push(
          `${failures} échec${failures > 1 ? 's' : ''} d'authentification consécutif${failures > 1 ? 's' : ''}`,
        )
      }
    }
    const degraded = Number(bh.last_24h?.degraded_runs)
    if (Number.isFinite(degraded) && degraded > 0) {
      reasons.push(
        `${degraded} run${degraded > 1 ? 's' : ''} dégradé${degraded > 1 ? 's' : ''} sur 24 h`,
      )
    }
    if (reasons.length) {
      out.push({
        id: 'beatport',
        tone,
        title: 'Beatport en difficulté',
        detail: capitalize(reasons.join(' · ')),
        navLabel: 'Voir la santé',
        target: 'system/health',
      })
    }
  }

  const failing = (m?.status?.last_runs || []).filter(
    (r) => r.status === 'error' || r.status === 'degraded',
  )
  if (failing.length) {
    const n = failing.length
    const hasError = failing.some((r) => r.status === 'error')
    out.push({
      id: 'runs',
      tone: hasError ? 'neg' : 'warn',
      title: `${n} tâche${n > 1 ? 's' : ''} en échec ou dégradée${n > 1 ? 's' : ''}`,
      detail: failing
        .map((r) => `${taskLabel(r.task_type)} (${r.status === 'error' ? 'erreur' : 'dégradé'})`)
        .join(' · '),
      navLabel: 'Voir les logs',
      target: 'system/logs',
    })
  }

  const dlq = props.backlog?.crawl?.dlq
  if (dlq != null && dlq > 0) {
    out.push({
      id: 'dlq',
      tone: 'warn',
      title: `${fmtInt(dlq)} entrée${dlq > 1 ? 's' : ''} en file d'échec`,
      detail: 'Tâches Celery tombées en DLQ, à inspecter',
      navLabel: 'Voir la DLQ',
      target: 'system/dlq',
    })
  }

  if (m?.status?.snapshot_stale === true) {
    const rawAge = m.status.snapshot_age_seconds
    const age = rawAge == null ? NaN : Number(rawAge) // Number(null) vaudrait 0
    const ageText = Number.isFinite(age)
      ? `Dernier instantané ${fmtAgeSeconds(age)}`
      : 'Aucun instantané enregistré'
    out.push({
      id: 'snapshot-stale',
      tone: 'warn',
      title: 'Échantillonneur horaire arrêté',
      detail: `${ageText} : les compteurs de l'Aperçu peuvent être périmés`,
      navLabel: 'Voir la santé',
      target: 'system/health',
    })
  }

  return out
})

// Âge en secondes → « il y a 3 h » (même grain que fmtAge de AdminMonitoring).
function fmtAgeSeconds(sec) {
  const s = Math.max(0, Math.round(sec))
  if (s < 60) return `il y a ${s} s`
  const m = Math.floor(s / 60)
  if (m < 60) return `il y a ${m} min`
  const h = Math.floor(m / 60)
  if (h < 24) return `il y a ${h} h`
  return `il y a ${Math.floor(h / 24)} j`
}

function capitalize(s) {
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : s
}
function fmtInt(n) {
  if (n == null) return '—'
  return Number(n).toLocaleString('fr-FR')
}
</script>

<style scoped>
.overview {
  container-type: inline-size;
}

/* ── Ligne de synthèse ── */
.oc-summary {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-4);
  flex-wrap: wrap;
  margin-bottom: var(--space-5);
}
.oc-summary-text {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
}
.oc-summary-line {
  font: 600 var(--fs-title)/1.2 var(--font-ui);
  color: var(--ink);
}
.oc-snapshot {
  font: 400 var(--fs-sm)/1 var(--font-mono);
  color: var(--ink-3);
}
.oc-refresh {
  flex: none;
}
.oc-refresh .spinning {
  animation: spin 0.9s linear infinite;
}

/* ── Sections (À revoir / Santé) ── */
.oc-section {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  margin-bottom: var(--space-6);
}
.oc-section-title {
  font: 600 var(--fs-nano)/1 var(--font-mono);
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink-3);
  margin: 0;
}

/* ── Grille (A12 : 252 ≥860 · 220 [640-859] · 1 col <640) ── */
.oc-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(252px, 1fr));
  gap: var(--space-3);
}
@container (max-width: 859px) {
  .oc-grid {
    grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  }
}
@container (max-width: 639px) {
  .oc-grid {
    grid-template-columns: 1fr;
  }
}

/* ── Carte à revoir ── */
.oc-card {
  display: flex;
  flex-direction: column;
  gap: var(--space-25);
  padding: var(--space-4);
  border-radius: var(--r-md);
  border: 1px solid var(--line);
}
/* En attente : posée (surface + ombre). À jour : enfoncée (bg, sans ombre).
   Inconnu (compteur null, ex. DLQ Redis down) : neutre, bordure un cran plus nette. */
.oc-card--backlog {
  background: var(--surface);
  box-shadow: var(--shadow-sm);
}
.oc-card--ok {
  background: var(--bg);
  box-shadow: none;
}
.oc-card--unknown {
  background: var(--bg);
  border-color: var(--line-2);
}
.oc-card--ok .oc-eyebrow,
.oc-card--ok .oc-title {
  color: var(--ink-3);
}

.oc-eyebrow {
  font: 600 var(--fs-nano)/1 var(--font-mono);
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink-3);
}
.oc-title {
  font: 600 var(--fs-title)/1.25 var(--font-ui);
  color: var(--ink);
  text-wrap: pretty;
}

/* Slot de compteur : hauteur constante 42px dans les trois régimes (D20 iii). */
.oc-counter {
  display: flex;
  align-items: center;
  gap: var(--space-15);
  min-height: 42px;
}
.oc-value {
  font: 600 var(--fs-display)/1 var(--font-mono);
  letter-spacing: -0.02em;
  color: var(--ink);
}
.oc-unit {
  font: 400 var(--fs-xs)/1 var(--font-mono);
  color: var(--ink-3);
}
.oc-unknown {
  font: 600 var(--fs-display)/1 var(--font-mono);
  color: var(--ink-3);
}
.oc-check {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  background: var(--pos-soft);
  color: var(--pos-ink);
  flex: none;
}
.oc-uptodate {
  font: 600 var(--fs-title)/1 var(--font-ui);
  color: var(--pos-ink);
}

.oc-context {
  font: 400 var(--fs-xs)/1.4 var(--font-ui);
  color: var(--ink-3);
  text-wrap: pretty;
}

/* ── Actions : alignées en pied de carte entre voisines ── */
.oc-actions {
  margin-top: auto;
  padding-top: var(--space-2);
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.oc-link {
  border: none;
  background: none;
  padding: 0;
  font: 500 var(--fs-sm)/1 var(--font-ui);
  color: var(--ink-3);
  cursor: pointer;
}
.oc-link:hover {
  color: var(--ink);
}

/* ── Santé ── */
.oh-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  margin: 0;
  padding: 0;
  list-style: none;
}
.oh-alert {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-3) var(--space-4);
  border-radius: var(--r-md);
  border: 1px solid var(--line);
  background: var(--surface);
}
.oh-alert--warn {
  border-color: var(--warn);
}
.oh-alert--neg {
  border-color: var(--neg);
}
.oh-alert-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border-radius: 50%;
  flex: none;
}
.oh-alert--warn .oh-alert-icon {
  background: var(--warn-soft);
  color: var(--warn-ink);
}
.oh-alert--neg .oh-alert-icon {
  background: var(--neg-soft);
  color: var(--neg-ink);
}
.oh-alert-body {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  flex: 1;
  min-width: 0;
}
.oh-alert-title {
  font: 600 var(--fs-md)/1.2 var(--font-ui);
  color: var(--ink);
}
.oh-alert-detail {
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
  color: var(--ink-2);
  text-wrap: pretty;
}
.oh-alert-action {
  flex: none;
}
@container (max-width: 639px) {
  .oh-alert {
    flex-wrap: wrap;
  }
  .oh-alert-action {
    width: 100%;
    min-height: var(--touch-min);
  }
}
.oh-nominal {
  display: flex;
  align-items: center;
  gap: var(--space-15);
  padding: var(--space-3) var(--space-4);
  border-radius: var(--r-md);
  border: 1px solid var(--line);
  background: var(--bg);
}
.oh-nominal-text {
  font: 600 var(--fs-title)/1 var(--font-ui);
  color: var(--pos-ink);
}
.oh-unavailable {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: var(--space-1);
  padding: var(--space-3) var(--space-4);
  border-radius: var(--r-md);
  border: 1px solid var(--line-2);
  background: var(--bg);
  font: 400 var(--fs-sm)/1.5 var(--font-ui);
  color: var(--ink-2);
}
.oh-unavailable .oc-link {
  margin-left: var(--space-2);
}

/* ── Squelettes ── */
.oc-card--skel {
  background: var(--surface);
  gap: var(--space-3);
}
.sk {
  display: block;
  border-radius: var(--r-xs);
  background: var(--surface-3);
  animation: oc-pulse 1.4s ease-in-out infinite;
}
.sk-eyebrow {
  width: 64px;
  height: 9px;
}
.sk-title {
  width: 70%;
  height: 13px;
}
.sk-counter {
  width: 96px;
  height: 32px;
}
.sk-action {
  width: 100%;
  height: 34px;
  margin-top: auto;
}
.sk-summary {
  width: 240px;
  height: 15px;
  border-radius: var(--r-xs);
}
.sk-alert {
  width: 100%;
  height: 56px;
  border-radius: var(--r-md);
}
@keyframes oc-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.5;
  }
}

/* ── Erreur de chargement du backlog ── */
.oc-error {
  display: flex;
  align-items: flex-start;
  gap: var(--space-3);
  padding: var(--space-4) var(--space-5);
  background: var(--surface);
  border: 1px solid var(--neg);
  border-radius: var(--r-md);
}
.oc-error-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border-radius: 50%;
  background: var(--neg-soft);
  color: var(--neg-ink);
  flex: none;
}
.oc-error-body {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}
.oc-error-title {
  font: 600 var(--fs-md)/1.2 var(--font-ui);
  color: var(--ink);
}
.oc-error-text {
  font: 400 var(--fs-sm)/1.5 var(--font-ui);
  color: var(--ink-2);
}
.oc-error .btn--sm {
  align-self: flex-start;
}
.mono {
  font-family: var(--font-mono);
}
</style>
