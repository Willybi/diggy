<template>
  <div class="admin-view">
    <header class="view-header">
      <h1 class="view-title">Admin</h1>
      <div ref="tabBar" class="tab-bar">
        <button
          v-for="tab in tabs"
          :key="tab.id"
          class="tab-btn"
          :class="{ active: activeTab === tab.id }"
          @click="selectTab(tab.id)"
        >
          {{ tab.label }}
          <span v-if="badgeFor(tab.id) > 0" class="tab-badge">{{
            fmtBadge(badgeFor(tab.id))
          }}</span>
        </button>
      </div>
    </header>

    <!-- Rendu groupé par onglet (D10 : IA à 6 onglets). Un onglet peut empiler
         plusieurs composants — on ne fusionne PAS leurs templates. -->
    <AdminOverview
      v-if="activeTab === 'overview'"
      :backlog="backlog"
      :loading="loadingBacklog"
      :error="errorBacklog && !backlog"
      @refresh="loadBacklog"
      @navigate="navigateTo"
    />

    <template v-else-if="activeTab === 'artists'">
      <AdminArtists />
      <AdminFlags />
    </template>

    <AdminCohort v-else-if="activeTab === 'cohorte'" />

    <AdminChannels v-else-if="activeTab === 'channels'" />

    <AdminPlaylists v-else-if="activeTab === 'playlists'" />

    <AdminSets v-else-if="activeTab === 'sets'" />
    <AdminGenres v-else-if="activeTab === 'genres'" />

    <template v-else-if="activeTab === 'enrichment'">
      <AdminBeatport />
      <AdminEnrichmentActions />
    </template>

    <template v-else-if="activeTab === 'observability'">
      <AdminMonitoring />
      <AdminCrawl />
      <AdminAuditLog />
    </template>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import api from '../utils/api.js'
import AdminOverview from '../components/admin/AdminOverview.vue'
import AdminArtists from '../components/admin/AdminArtists.vue'
import AdminFlags from '../components/admin/AdminFlags.vue'
import AdminCohort from '../components/admin/AdminCohort.vue'
import AdminChannels from '../components/admin/AdminChannels.vue'
import AdminPlaylists from '../components/admin/AdminPlaylists.vue'
import AdminSets from '../components/admin/AdminSets.vue'
import AdminGenres from '../components/admin/AdminGenres.vue'
import AdminBeatport from '../components/admin/AdminBeatport.vue'
import AdminEnrichmentActions from '../components/admin/AdminEnrichmentActions.vue'
import AdminMonitoring from '../components/admin/AdminMonitoring.vue'
import AdminCrawl from '../components/admin/AdminCrawl.vue'
import AdminAuditLog from '../components/admin/AdminAuditLog.vue'

// IA à 9 onglets (D10 + C14.a + C14.b + C15.0). Chaque onglet monte un ou plusieurs composants (cf. template) :
//   overview       → AdminOverview
//   artists        → AdminArtists + AdminFlags (l'ancien onglet Flags est absorbé ici)
//   cohorte        → AdminCohort (C14.a : cohorte d'artistes dérivée — veille Deezer)
//   channels       → AdminChannels (C14.b : chaînes YouTube surveillées — veille de sets)
//   playlists      → AdminPlaylists (C15.0 : playlists éditoriales découvertes — curation)
//   sets           → AdminSets
//   genres         → AdminGenres
//   enrichment     → AdminBeatport + AdminEnrichmentActions (ancien onglet Beatport absorbé)
//   observability  → AdminMonitoring + AdminCrawl + AdminAuditLog
const tabs = [
  { id: 'overview', label: 'Aperçu' },
  { id: 'artists', label: 'Artistes' },
  { id: 'cohorte', label: 'Cohorte' },
  { id: 'channels', label: 'Chaînes' },
  { id: 'playlists', label: 'Playlists' },
  { id: 'sets', label: 'Sets' },
  { id: 'genres', label: 'Genres' },
  { id: 'enrichment', label: 'Enrichissement' },
  { id: 'observability', label: 'Observabilité' },
]
const TAB_IDS = tabs.map((t) => t.id)

const route = useRoute()
const router = useRouter()
const tabBar = ref(null)

// L'onglet actif est piloté par l'URL (`/admin/:tab`). Une valeur absente ou
// inconnue retombe sur « overview » (aucune 404 sur un tab périmé/bookmarké).
const activeTab = computed(() => {
  const t = route.params.tab
  return TAB_IDS.includes(t) ? t : 'overview'
})

// Clic direct sur un onglet : on pousse l'URL, l'onglet actif suit la route.
function selectTab(id) {
  if (id === activeTab.value) return
  router.push('/admin/' + id)
}

// Navigation PROGRAMMATIQUE (clic sur une carte de renvoi de l'Aperçu) : l'onglet
// cible peut être hors-écran en mobile → on l'amène dans la vue de la barre après
// que la route (donc la classe .active) soit résolue.
async function navigateTo(id) {
  await router.push('/admin/' + id)
  await nextTick()
  const bar = tabBar.value
  if (!bar || typeof bar.scrollBy !== 'function') return
  const active = bar.querySelector('.tab-btn.active')
  if (!active) return
  const delta = active.getBoundingClientRect().left - bar.getBoundingClientRect().left - 16
  bar.scrollBy({ left: delta, behavior: 'smooth' })
}

// ── Backlog (A8) : un seul fetch alimente ET les badges d'onglets ET l'Aperçu. ──
const backlog = ref(null)
const loadingBacklog = ref(false)
const errorBacklog = ref(false)

async function loadBacklog() {
  loadingBacklog.value = true
  errorBacklog.value = false
  try {
    const { data } = await api.get('/api/admin/backlog')
    backlog.value = data
  } catch {
    errorBacklog.value = true
  } finally {
    loadingBacklog.value = false
  }
}
onMounted(loadBacklog)

// Badge d'onglet = files d'ACTION HUMAINE portées par l'onglet, rien d'autre. Les
// backlogs qui se drainent AUTOMATIQUEMENT la nuit (Beatport, Deezer, genres,
// artistes à lier/sans pochette, recrawl sets, playlists dues) ne sont PAS badgés :
// un badge dessus serait du bruit permanent. On ne compte que ce qui demande une
// revue/décision réellement visible dans l'onglet. Aperçu n'en porte jamais.
// Masqué à 0 et tant que le backlog n'est pas chargé (backlog null → tout à 0).
//   artists        = artist_flags.pending  (flags artistes à valider)
//   sets           = sets.flags_pending    (set-flags de dédup à revoir)
//   observability  = crawl.dlq             (entrées DLQ à inspecter ; dlq null si Redis down → 0)
//   genres / enrichment / overview → aucun badge (backlogs auto uniquement).
const badges = computed(() => {
  const b = backlog.value
  if (!b) return {}
  return {
    artists: b.artist_flags?.pending || 0,
    sets: b.sets?.flags_pending || 0,
    observability: b.crawl?.dlq || 0,
  }
})
function badgeFor(id) {
  return badges.value[id] || 0
}
// Repère, pas donnée : abrégé au-delà de 9 999 (42 031 → « 42,0 k »).
function fmtBadge(n) {
  if (n > 9999) {
    return `${(n / 1000).toLocaleString('fr-FR', { minimumFractionDigits: 1, maximumFractionDigits: 1 })} k`
  }
  return n.toLocaleString('fr-FR')
}
</script>

<style scoped>
.admin-view {
  padding: var(--pad) calc(var(--pad) * 1.5);
  max-width: 1100px;
  margin: 0 auto;
}
.view-header {
  margin-bottom: var(--space-6);
}
.view-title {
  font: 600 var(--fs-lg)/1.1 var(--font-ui);
  letter-spacing: -0.02em;
  color: var(--ink);
  margin-bottom: var(--space-4);
}
/* Barre scrollable (A10) : jamais de wrap — la ligne de rupture bougerait avec
   la largeur des badges et ferait sauter la page à chaque backlog frais. */
.tab-bar {
  display: flex;
  gap: var(--space-1);
  border-bottom: 1px solid var(--line);
  padding-bottom: 0;
  overflow-x: auto;
  flex-wrap: nowrap;
  scroll-snap-type: x proximity;
  scrollbar-width: none;
}
.tab-bar::-webkit-scrollbar {
  display: none;
}
.tab-btn {
  display: inline-flex;
  align-items: center;
  gap: var(--space-15);
  flex: none;
  white-space: nowrap;
  scroll-snap-align: start;
  min-height: var(--touch-min);
  padding: var(--space-2) var(--space-4);
  border: none;
  background: none;
  color: var(--ink-3);
  font: 500 var(--fs-sm)/1 var(--font-ui);
  cursor: pointer;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
  transition:
    color 0.12s,
    border-color 0.12s;
}
.tab-btn:hover {
  color: var(--ink);
}
.tab-btn.active {
  color: var(--accent-ink);
  border-bottom-color: var(--accent);
}
/* Badge (A9) : pastille mono nano, silencieuse au repos, accent sur l'onglet actif. */
.tab-badge {
  min-width: 20px;
  height: 18px;
  padding: 0 5px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--r-pill);
  background: var(--surface-3);
  color: var(--ink-2);
  font: 500 var(--fs-nano)/1 var(--font-mono);
}
.tab-btn.active .tab-badge {
  background: var(--accent-soft);
  color: var(--accent-ink);
}
</style>
