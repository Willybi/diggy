<template>
  <div class="coverage-page">
    <div v-if="loading" class="state">Chargement de la couverture…</div>
    <div v-else-if="error" class="state cov-error" role="alert">
      Impossible de charger la couverture des données.
      <button class="btn btn--sm" @click="load">Réessayer</button>
    </div>

    <template v-else>
      <!-- Vide : aucun snapshot post-deploy ne porte encore les clés coverage /
           integrity (snapshots antérieurs, ou recalcul lourd pas encore passé). -->
      <div v-if="!coverage && !integrity" class="admin-section">
        <div class="section-header">
          <h2 class="section-title">Couverture des données</h2>
        </div>
        <div class="at-empty cov-empty">
          Aucune mesure de couverture disponible : le dernier instantané ne porte pas encore ces
          compteurs.
        </div>
      </div>

      <!-- ── Couverture des données : lue du dernier snapshot (clé coverage) ── -->
      <section v-if="coverage" class="admin-section">
        <div class="section-header">
          <h2 class="section-title">Couverture des données</h2>
        </div>
        <p class="mon-caption">
          Part du catalogue couverte par chaque dimension d'enrichissement (BPM et Key ventilés par
          source, abandonnés E1 distingués pour Deezer/Beatport), complétude globale sur les 8
          dimensions cœur, et combinaisons incomplètes les plus fréquentes.
        </p>
        <CoverageBars :coverage="coverage" />
      </section>

      <!-- ── Intégrité artiste (X4) : racine de la réponse statut ── -->
      <section v-if="integrity" class="admin-section">
        <div class="section-header">
          <h2 class="section-title">Intégrité artiste</h2>
        </div>
        <p class="mon-caption">
          Compteurs instantanés de non-régression (chantier X4) : liaisons artiste incohérentes ou
          manquantes dans le catalogue.
        </p>
        <div class="tiles">
          <StatTile
            label="Divergence artiste"
            :value="fmtInt(integrity.artist_divergence)"
            sublabel="artiste plat ≠ 1er lien"
            :tone="integrityTone(integrity.artist_divergence)"
          />
          <StatTile
            label="Sans lien artiste"
            :value="fmtInt(integrity.missing_m2m_link)"
            sublabel="artiste non cliquable"
            :tone="integrityTone(integrity.missing_m2m_link)"
          />
        </div>
      </section>
    </template>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import api from '../../utils/api.js'
import StatTile from '../charts/StatTile.vue'
import CoverageBars from '../charts/CoverageBars.vue'

// Même endpoint que la page Santé (GET /api/admin/monitoring, statut instantané) :
// `coverage` vit dans le payload du dernier snapshot (recalculé toutes les 6 h,
// AV14), `integrity` à la racine de la réponse. Les deux sont null tant qu'aucun
// snapshot ne les porte → lecture défensive.
const statusData = ref(null)
const loading = ref(true)
const error = ref(false)

async function load() {
  loading.value = true
  error.value = false
  try {
    const { data } = await api.get('/api/admin/monitoring')
    statusData.value = data
  } catch {
    error.value = true
  } finally {
    loading.value = false
  }
}
onMounted(load)

const coverage = computed(
  () => statusData.value?.status?.latest_snapshot?.payload?.coverage || null,
)
const integrity = computed(() => statusData.value?.integrity || null)

function integrityTone(n) {
  return Number(n) > 0 ? 'neg' : 'pos'
}
function fmtInt(n) {
  if (n == null) return '—'
  return Number(n).toLocaleString('fr-FR')
}
</script>

<style scoped>
.coverage-page {
  container-type: inline-size;
}

/* Bloc de section : même archétype que AdminMonitoring. */
.admin-section {
  display: flex;
  flex-direction: column;
  gap: var(--space-25);
  margin-bottom: var(--space-4);
  padding: var(--space-4);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-md);
}
.section-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.section-title {
  font: 600 var(--fs-title)/1.2 var(--font-ui);
  color: var(--ink);
  margin: 0;
}
.mon-caption {
  max-width: 96ch;
  margin: 0;
  font: 400 var(--fs-sm)/1.5 var(--font-ui);
  color: var(--ink-2);
  text-wrap: pretty;
}

.tiles {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(196px, 1fr));
  gap: var(--space-25);
}

/* Loading / error utility (compact admin-panel variant). */
.state {
  font-size: var(--fs-sm);
  padding: var(--space-3) 0;
}
.cov-error {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
}

@container (max-width: 859px) {
  .admin-section {
    padding: var(--space-3);
  }
  .tiles {
    grid-template-columns: 1fr;
  }
}
</style>
