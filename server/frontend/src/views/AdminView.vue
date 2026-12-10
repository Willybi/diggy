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
      <!-- Barre de sous-onglets (D13) : subordonnée à la barre principale, présente
           seulement sur un onglet qui en a. Vrais liens (ctrl+clic natif). -->
      <nav v-if="activeSubs.length" ref="subBar" class="subtab-bar" aria-label="Sous-onglets">
        <RouterLink
          v-for="sub in activeSubs"
          :key="sub.id"
          :to="`/admin/${activeTab}/${sub.id}`"
          class="subtab-btn"
          :class="{ active: activeSub === sub.id }"
          :aria-current="activeSub === sub.id ? 'page' : undefined"
        >
          {{ sub.label }}
          <span v-if="badgeFor(`${activeTab}/${sub.id}`) > 0" class="tab-badge">{{
            fmtBadge(badgeFor(`${activeTab}/${sub.id}`))
          }}</span>
        </RouterLink>
      </nav>
    </header>

    <!-- Un seul composant de contenu monté à la fois, choisi par (onglet, sous-onglet). -->
    <AdminOverview
      v-if="activeKey === 'overview'"
      :backlog="backlog"
      :loading="loadingBacklog"
      :error="errorBacklog && !backlog"
      @refresh="loadBacklog"
      @navigate="navigateTo"
    />

    <AdminFlags v-else-if="activeKey === 'artists/flags'" />
    <AdminArtists v-else-if="activeKey === 'artists/deezer'" />
    <AdminCohort v-else-if="activeKey === 'artists/cohort'" />

    <AdminSets v-else-if="activeKey === 'sets'" />

    <AdminPlaylists v-else-if="activeKey === 'sources/playlists'" />
    <AdminChannels v-else-if="activeKey === 'sources/channels'" />

    <AdminGenres v-else-if="activeKey === 'genres'" />

    <AdminMonitoring v-else-if="activeKey === 'system/health'" />
    <AdminCoverage v-else-if="activeKey === 'system/coverage'" />
    <AdminCrawl v-else-if="activeKey === 'system/logs'" />
    <AdminDlq v-else-if="activeKey === 'system/dlq'" />
    <AdminAuditLog v-else-if="activeKey === 'system/audit'" />
    <AdminMaintenance v-else-if="activeKey === 'system/maintenance'" />
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, nextTick } from 'vue'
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
import AdminMaintenance from '../components/admin/AdminMaintenance.vue'
import AdminMonitoring from '../components/admin/AdminMonitoring.vue'
import AdminCoverage from '../components/admin/AdminCoverage.vue'
import AdminCrawl from '../components/admin/AdminCrawl.vue'
import AdminDlq from '../components/admin/AdminDlq.vue'
import AdminAuditLog from '../components/admin/AdminAuditLog.vue'

// IA à 6 onglets + sous-onglets (D13), adressée par l'URL `/admin/:tab/:sub?`.
// Un seul composant de contenu monté à la fois (cf. template) :
//   overview                → AdminOverview
//   artists  / flags        → AdminFlags
//            / deezer       → AdminArtists (liaison Deezer)
//            / cohort       → AdminCohort (C14.a : cohorte dérivée — veille Deezer)
//   sets                    → AdminSets
//   sources  / playlists    → AdminPlaylists (C15.0 : playlists éditoriales découvertes)
//            / channels     → AdminChannels (C14.b : chaînes YouTube surveillées)
//   genres                  → AdminGenres
//   system   / health       → AdminMonitoring
//            / coverage     → AdminCoverage
//            / logs         → AdminCrawl
//            / dlq          → AdminDlq
//            / audit        → AdminAuditLog
//            / maintenance  → AdminMaintenance
// Les anciens onglets (cohorte, channels, playlists, enrichment, observability) sont
// redirigés par router.js vers leur nouvel emplacement.
const tabs = [
  { id: 'overview', label: 'Aperçu' },
  {
    id: 'artists',
    label: 'Artistes',
    subs: [
      { id: 'flags', label: 'Flags' },
      { id: 'deezer', label: 'Liaison Deezer' },
      { id: 'cohort', label: 'Cohorte' },
    ],
  },
  { id: 'sets', label: 'Sets' },
  {
    id: 'sources',
    label: 'Sources',
    subs: [
      { id: 'playlists', label: 'Playlists' },
      { id: 'channels', label: 'Chaînes YouTube' },
    ],
  },
  { id: 'genres', label: 'Genres' },
  {
    id: 'system',
    label: 'Système',
    subs: [
      { id: 'health', label: 'Santé' },
      { id: 'coverage', label: 'Couverture' },
      { id: 'logs', label: 'Journaux' },
      { id: 'dlq', label: 'DLQ' },
      { id: 'audit', label: 'Audit' },
      { id: 'maintenance', label: 'Maintenance' },
    ],
  },
]
const TAB_BY_ID = Object.fromEntries(tabs.map((t) => [t.id, t]))

const route = useRoute()
const router = useRouter()
const tabBar = ref(null)
const subBar = ref(null)

// L'onglet actif est piloté par l'URL. Une valeur absente ou inconnue retombe sur
// « overview » (aucune 404 sur un tab périmé/bookmarké).
const activeTab = computed(() => {
  const t = route.params.tab
  return TAB_BY_ID[t] ? t : 'overview'
})
const activeSubs = computed(() => TAB_BY_ID[activeTab.value].subs || [])

// Sous-onglet actif : valide pour l'onglet, sinon le premier (rendu immédiat, le
// watcher ci-dessous corrige l'URL). Un `sub` sur un onglet sans sous-onglet est ignoré.
const activeSub = computed(() => {
  const subs = activeSubs.value
  if (!subs.length) return null
  const s = route.params.sub
  return subs.some((x) => x.id === s) ? s : subs[0].id
})
const activeKey = computed(() =>
  activeSub.value ? `${activeTab.value}/${activeSub.value}` : activeTab.value,
)

// Onglet à sous-onglets sans `sub` (ou `sub` inconnu) → on remplace l'URL par celle
// de son premier sous-onglet (replace : pas d'entrée d'historique fantôme).
watch(
  () => [activeTab.value, route.params.sub],
  ([tab, sub]) => {
    if (!activeSubs.value.length || sub === activeSub.value) return
    router.replace(`/admin/${tab}/${activeSub.value}`)
  },
  { immediate: true },
)

// Chemin d'un onglet : directement son premier sous-onglet s'il en a.
function tabPath(id) {
  const subs = TAB_BY_ID[id].subs
  return subs ? `/admin/${id}/${subs[0].id}` : `/admin/${id}`
}

// Clic direct sur un onglet : on pousse l'URL, l'onglet actif suit la route.
function selectTab(id) {
  if (id === activeTab.value) return
  router.push(tabPath(id))
}

// Amène l'élément actif d'une barre scrollable dans la vue (mobile).
function scrollActiveIntoBar(bar, selector) {
  if (!bar || typeof bar.scrollBy !== 'function') return
  const active = bar.querySelector(selector)
  if (!active) return
  const delta = active.getBoundingClientRect().left - bar.getBoundingClientRect().left - 16
  bar.scrollBy({ left: delta, behavior: 'smooth' })
}

// Navigation PROGRAMMATIQUE (carte de renvoi de l'Aperçu) : `path` = 'tab' ou
// 'tab/sub' (ex. 'system/dlq'). L'onglet cible peut être hors-écran en mobile → on
// l'amène dans la vue de la barre une fois la route (donc la classe .active) résolue.
async function navigateTo(path) {
  await router.push('/admin/' + path)
  await nextTick()
  scrollActiveIntoBar(tabBar.value, '.tab-btn.active')
  scrollActiveIntoBar(subBar.value, '.subtab-btn.active')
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

// Badge = files d'ACTION HUMAINE portées par l'onglet, rien d'autre. Les backlogs
// qui se drainent AUTOMATIQUEMENT (Beatport, Deezer, genres, artistes à lier/sans
// pochette, recrawl sets, playlists dues) ne sont PAS badgés : ce serait du bruit
// permanent. Masqué à 0 et tant que le backlog n'est pas chargé (null → tout à 0).
// Clé = id d'onglet, ou 'tab/sub' pour le sous-onglet qui porte la file :
//   artists, artists/flags        = artist_flags.pending        (flags artistes à valider)
//   sets                          = sets.flags_pending          (set-flags de dédup à revoir)
//   sources                       = playlists.candidates_pending + channels.proposals_pending
//   sources/playlists             = playlists.candidates_pending (playlists découvertes à trier)
//   sources/channels              = channels.proposals_pending   (liaisons chaîne YouTube à valider, C14.d)
//   system, system/dlq            = crawl.dlq                   (DLQ ; null si Redis down → 0)
//   overview / genres → aucun badge.
const badges = computed(() => {
  const b = backlog.value
  if (!b) return {}
  const artistFlags = b.artist_flags?.pending || 0
  const candidates = b.playlists?.candidates_pending || 0
  const channelProposals = b.channels?.proposals_pending || 0
  const dlq = b.crawl?.dlq || 0
  return {
    artists: artistFlags,
    'artists/flags': artistFlags,
    sets: b.sets?.flags_pending || 0,
    sources: candidates + channelProposals,
    'sources/playlists': candidates,
    'sources/channels': channelProposals,
    system: dlq,
    'system/dlq': dlq,
  }
})
function badgeFor(key) {
  return badges.value[key] || 0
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

/* Sous-onglets (D13) : subordonnés à la barre principale — plus petits, pilule
   neutre sur l'actif, AUCUN accent. Même règle de défilement que .tab-bar. */
.subtab-bar {
  display: flex;
  gap: var(--space-1);
  margin-top: var(--space-3);
  overflow-x: auto;
  flex-wrap: nowrap;
  scroll-snap-type: x proximity;
  scrollbar-width: none;
}
.subtab-bar::-webkit-scrollbar {
  display: none;
}
.subtab-btn {
  display: inline-flex;
  align-items: center;
  gap: var(--space-15);
  flex: none;
  white-space: nowrap;
  scroll-snap-align: start;
  padding: var(--space-15) var(--space-3);
  border-radius: var(--r-pill);
  color: var(--ink-3);
  font: 500 var(--fs-xs)/1 var(--font-ui);
  text-decoration: none;
  transition:
    color 0.12s,
    background-color 0.12s;
}
.subtab-btn:hover {
  color: var(--ink);
}
.subtab-btn:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 1px;
}
.subtab-btn.active {
  background: var(--surface-2);
  color: var(--ink);
}
/* Mobile : cible tactile 44 px (la pilule garde son padding visuel). */
@container (max-width: 639px) {
  .subtab-btn {
    min-height: var(--touch-min);
  }
}
</style>
