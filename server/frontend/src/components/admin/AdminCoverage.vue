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
      <div v-if="!coverage && !integrity && !genres" class="admin-section">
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

      <!-- ── Genres canoniques (C16) : bloc `genres` du dernier snapshot,
           recalculé avec coverage/integrity (toutes les 6 h). ── -->
      <section v-if="genres || coverage || integrity" class="admin-section" data-test="genres">
        <div class="section-header">
          <h2 class="section-title">Genres</h2>
        </div>
        <template v-if="genres">
          <p class="mon-caption">
            Genre canonique du catalogue visible par source (Beatport &gt; admin &gt; modèle),
            titres que le modèle a évalués sans décider, et titres jamais évalués (file du
            classement nocturne). Puis familles dominantes des sets et des artistes.
          </p>
          <div class="tiles">
            <StatTile
              v-for="t in genreTiles"
              :key="t.key"
              :label="t.label"
              :value="fmtInt(t.value)"
              :sublabel="t.sublabel"
            />
          </div>
          <div class="fam-grid">
            <div v-for="block in familyBlocks" :key="block.key" class="fam-block">
              <div class="fam-title">{{ block.title }}</div>
              <div v-if="!block.rows.length" class="fam-empty">Aucune donnée.</div>
              <div
                v-for="row in block.rows"
                :key="row.key"
                class="fam-row"
                :data-gfam="row.key === 'none' ? 'other' : row.key"
              >
                <span class="fam-label">{{ row.label }}</span>
                <div class="fam-track">
                  <span class="fam-fill" :style="{ width: row.pct + '%' }" />
                </div>
                <span class="fam-val">{{ fmtInt(row.count) }}</span>
              </div>
            </div>
          </div>
        </template>
        <div v-else class="at-empty" data-test="genres-empty">
          Pas encore mesuré : le dernier instantané ne porte pas le bloc genres.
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
import { FAMILY_ORDER, familyLabel } from '../../utils/genreFamilies.js'
import '../../assets/genre-family.css'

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

// C16 — bloc `genres` du payload (absent des snapshots antérieurs au L7) :
// lecture défensive, un compteur manquant s'affiche « — ».
const genres = computed(() => {
  const g = statusData.value?.status?.latest_snapshot?.payload?.genres
  return g && typeof g === 'object' ? g : null
})

const GENRE_TILES = [
  { key: 'beatport', label: 'Beatport', sublabel: 'genre Beatport' },
  { key: 'admin', label: 'Admin', sublabel: 'correction manuelle' },
  { key: 'model_electronic', label: 'Modèle · électro', sublabel: 'estimé, famille électro' },
  { key: 'model_other', label: 'Modèle · Autre', sublabel: 'estimé « Autre »' },
  { key: 'unclassified_evaluated', label: 'Non classés', sublabel: 'évalués sans décision' },
  { key: 'never_evaluated', label: 'Jamais évalués', sublabel: 'en attente du modèle' },
]
const genreTiles = computed(() =>
  GENRE_TILES.map((t) => ({ ...t, value: finiteOrNull(genres.value?.[t.key]) })),
)

// Familles dominantes (sets racines fiables / artistes visibles), triées par
// volume ; « none » = pas de famille dominante.
function familyRows(counts) {
  if (!counts || typeof counts !== 'object') return []
  const rows = Object.entries(counts)
    .map(([key, n]) => ({ key, count: finiteOrNull(n) ?? 0 }))
    .filter((r) => r.count > 0)
  const max = rows.reduce((m, r) => Math.max(m, r.count), 0)
  const rank = (k) => (k === 'none' ? FAMILY_ORDER.length + 1 : FAMILY_ORDER.indexOf(k))
  return rows
    .sort((a, b) => b.count - a.count || rank(a.key) - rank(b.key))
    .map((r) => ({
      ...r,
      label: r.key === 'none' ? 'Sans famille dominante' : familyLabel(r.key),
      pct: max ? (r.count / max) * 100 : 0,
    }))
}
const familyBlocks = computed(() => [
  { key: 'sets', title: 'Sets', rows: familyRows(genres.value?.set_families) },
  { key: 'artists', title: 'Artistes', rows: familyRows(genres.value?.artist_families) },
])

function finiteOrNull(n) {
  const v = Number(n)
  return n != null && Number.isFinite(v) ? v : null
}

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

/* Familles dominantes (C16) : barres proportionnelles teintées par famille
   (genre-family.css → --th / --gf-c), « Sans famille » en gris. */
.fam-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: var(--space-4);
}
.fam-block {
  display: flex;
  flex-direction: column;
  gap: var(--space-15);
  min-width: 0;
}
.fam-title {
  font: 600 var(--fs-nano)/1 var(--font-mono);
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink-3);
}
.fam-empty {
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
  color: var(--ink-3);
}
.fam-row {
  display: grid;
  grid-template-columns: minmax(0, 150px) minmax(0, 1fr) auto;
  align-items: center;
  gap: var(--space-25);
}
.fam-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
  color: var(--ink-2);
}
.fam-track {
  height: 8px;
  border-radius: var(--r-pill);
  background: var(--surface-2);
  overflow: hidden;
}
.fam-fill {
  display: block;
  height: 100%;
  border-radius: var(--r-pill);
  background: oklch(var(--tag-dot-l) calc(var(--tag-dot-c) * var(--gf-c)) var(--th));
}
.fam-val {
  font: 500 var(--fs-sm)/1 var(--font-mono);
  color: var(--ink-2);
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
