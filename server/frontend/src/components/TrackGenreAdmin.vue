<template>
  <div class="tga">
    <!-- Lecture : source, confiance (modèle), forcé, signalement IA -->
    <div class="tga-read">
      <span class="tga-key">Genre canonique</span>
      <span class="tga-val" data-test="genre-source">{{ sourceLabel }}</span>
      <span v-if="track.genre_source === 'model' && confidenceLabel" class="tga-val">
        · confiance {{ confidenceLabel }}
      </span>
      <span v-if="track.genre_forced" class="tga-flag" data-test="genre-forced">forcé</span>
      <span v-if="track.ai_flagged_at" class="tga-flag tga-flag--ai" data-test="ai-flag-state">
        Signalé IA le {{ fmtDate(track.ai_flagged_at) }}
      </span>
    </div>

    <!-- Éditeur : famille → genre → sous-genre, ou « Autre » + détail libre -->
    <div class="tga-row">
      <select
        v-model="family"
        class="tga-select"
        aria-label="Famille"
        data-test="family-select"
        @change="onFamilyChange"
      >
        <option value="">Famille…</option>
        <option v-for="f in families" :key="f.key" :value="f.key">{{ f.label }}</option>
      </select>

      <template v-if="family && !isOther">
        <select
          v-model="genreId"
          class="tga-select"
          aria-label="Genre"
          data-test="genre-select"
          @change="onGenreChange"
        >
          <option :value="null">Genre…</option>
          <option v-for="g in familyGenres" :key="g.id" :value="g.id">{{ g.name }}</option>
        </select>
        <select
          v-if="subGenres.length"
          v-model="subGenreId"
          class="tga-select"
          aria-label="Sous-genre"
          data-test="sub-genre-select"
        >
          <option :value="null">Sans sous-genre</option>
          <option v-for="s in subGenres" :key="s.id" :value="s.id">{{ s.name }}</option>
        </select>
      </template>

      <input
        v-if="isOther"
        v-model="detail"
        class="tga-input"
        type="text"
        maxlength="100"
        placeholder="Détail (ex. Jazz)"
        aria-label="Détail du genre « Autre »"
        data-test="detail-input"
      />
    </div>

    <p v-if="taxonomyFailed" class="tga-note">
      Référentiel des genres indisponible : seule la famille « Autre » peut être choisie.
    </p>

    <div class="tga-row">
      <label v-if="track.genre_source === 'beatport'" class="tga-check" data-test="force-label">
        <input v-model="force" type="checkbox" data-test="force-checkbox" />
        Forcer (remplace le genre Beatport)
      </label>
      <button class="btn-sync" :disabled="!canSave || !!busy" data-test="genre-save" @click="save">
        {{ busy === 'save' ? 'Enregistrement…' : 'Enregistrer le genre' }}
      </button>
      <button
        v-if="track.genre_source === 'admin'"
        class="btn-sync"
        :disabled="!!busy"
        data-test="genre-clear"
        @click="clearCorrection"
      >
        {{ busy === 'clear' ? '…' : 'Annuler ma correction' }}
      </button>
      <button class="btn-sync" :disabled="!!busy" data-test="ai-flag" @click="toggleAiFlag">
        {{ busy === 'ai' ? '…' : track.ai_flagged_at ? 'Retirer le signalement' : 'Signaler IA' }}
      </button>
      <span v-if="result" class="enrich-result" :class="result.cls" data-test="genre-result">{{
        result.text
      }}</span>
    </div>
  </div>
</template>

<script setup>
// C16 L12 — admin canonical-genre tools on Track Detail (D3 / D8), rendered
// inside the page's AdminCard (which gates on is_admin). Writes go through the
// admin API; every response is the track's fresh genre block, emitted as
// `updated` so the page refreshes its hero display.
import { ref, computed, watch, onMounted } from 'vue'
import api from '../utils/api.js'
import { useGenreTaxonomy } from '../composables/useGenreTaxonomy.js'
import { OTHER_FAMILY } from '../utils/genreFamilies.js'
import { fmtDate } from '../utils/format'

const props = defineProps({
  // CatalogDetailOut (admin viewer): canonical genre fields + admin extras.
  track: { type: Object, required: true },
})
const emit = defineEmits(['updated'])

const SOURCE_LABELS = {
  beatport: 'Beatport',
  admin: 'Admin',
  model: 'Modèle (estimé)',
}

const { families, failed: taxonomyFailed, load } = useGenreTaxonomy()

const family = ref('')
const genreId = ref(null)
const subGenreId = ref(null)
const detail = ref('')
const force = ref(false)
const busy = ref('')
const result = ref(null)

const isOther = computed(() => family.value === OTHER_FAMILY)
const familyGenres = computed(
  () => families.value.find((f) => f.key === family.value)?.genres || [],
)
const subGenres = computed(
  () => familyGenres.value.find((g) => g.id === genreId.value)?.subGenres || [],
)
const canSave = computed(() => isOther.value || genreId.value != null)

const sourceLabel = computed(() =>
  props.track.genre_source
    ? SOURCE_LABELS[props.track.genre_source] || props.track.genre_source
    : 'Non classé',
)
const confidenceLabel = computed(() => {
  const c = props.track.genre_confidence
  if (c == null || !Number.isFinite(Number(c))) return ''
  return Number(c).toLocaleString('fr-FR', { maximumFractionDigits: 2 })
})

// Prefill the editor with the track's current canonical genre.
function syncFromTrack() {
  const t = props.track
  family.value = t.genre_family || ''
  genreId.value = t.genre?.id ?? null
  subGenreId.value = t.sub_genre?.id ?? null
  detail.value = t.genre_detail || ''
  force.value = false
}

function onFamilyChange() {
  genreId.value = null
  subGenreId.value = null
}
function onGenreChange() {
  subGenreId.value = null
}

function buildBody() {
  const body = isOther.value
    ? { family: OTHER_FAMILY, detail: detail.value.trim() || null }
    : { genre_id: genreId.value, sub_genre_id: subGenreId.value }
  if (force.value && props.track.genre_source === 'beatport') body.force = true
  return body
}

function errorText(e) {
  const status = e?.response?.status
  const raw = e?.response?.data?.detail
  const detailText = typeof raw === 'string' ? raw : ''
  if (status === 409) {
    return detailText || 'Ce titre a un genre Beatport : cochez « forcer » pour le remplacer.'
  }
  if (status === 400 || status === 422) {
    return detailText || 'Choix de genre invalide.'
  }
  if (status === 404) return 'Titre introuvable.'
  return detailText || 'Erreur'
}

function applyBlock(data) {
  if (data) emit('updated', data)
}

async function save() {
  if (!canSave.value || busy.value) return
  busy.value = 'save'
  result.value = null
  try {
    const { data } = await api.patch(`/api/admin/catalog/${props.track.id}/genre`, buildBody())
    applyBlock(data)
    result.value = { text: 'Genre enregistré', cls: 'ok' }
  } catch (e) {
    result.value = { text: errorText(e), cls: 'err' }
  } finally {
    busy.value = ''
  }
}

async function clearCorrection() {
  if (busy.value) return
  busy.value = 'clear'
  result.value = null
  try {
    const { data } = await api.delete(`/api/admin/catalog/${props.track.id}/genre`)
    applyBlock(data)
    result.value = { text: 'Correction annulée', cls: 'muted' }
  } catch (e) {
    result.value = { text: errorText(e), cls: 'err' }
  } finally {
    busy.value = ''
  }
}

async function toggleAiFlag() {
  if (busy.value) return
  busy.value = 'ai'
  result.value = null
  try {
    const flagged = !props.track.ai_flagged_at
    const { data } = await api.post(`/api/admin/catalog/${props.track.id}/ai-flag`, { flagged })
    applyBlock(data)
    result.value = {
      text: flagged ? 'Signalé comme musique IA' : 'Signalement retiré',
      cls: flagged ? 'warn' : 'muted',
    }
  } catch (e) {
    result.value = { text: errorText(e), cls: 'err' }
  } finally {
    busy.value = ''
  }
}

// A write response (or a navigation to another track) re-syncs the editor.
watch(
  () => [
    props.track.id,
    props.track.genre_family,
    props.track.genre?.id,
    props.track.sub_genre?.id,
    props.track.genre_detail,
    props.track.genre_source,
  ],
  syncFromTrack,
  { immediate: true },
)
onMounted(load)
</script>

<style scoped>
.tga {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  margin-top: var(--space-2);
  padding-top: var(--space-25);
  border-top: 1px dashed var(--line-2);
}
.tga-read {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-15);
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
  color: var(--ink-2);
}
.tga-key {
  font: 600 var(--fs-nano)/1 var(--font-mono);
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--ink-3);
}
.tga-val {
  font-family: var(--font-mono);
}
.tga-flag {
  padding: 0 var(--space-2);
  border-radius: var(--r-pill);
  background: var(--surface-2);
  border: 1px solid var(--line-2);
  font: 500 var(--fs-xs)/1.6 var(--font-ui);
  color: var(--ink-2);
}
.tga-flag--ai {
  border-color: var(--warn-ink);
  color: var(--warn-ink);
}
.tga-row {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.tga-select,
.tga-input {
  min-width: 0;
  max-width: 100%;
  padding: var(--space-15) var(--space-25);
  border: 1px solid var(--line-2);
  border-radius: var(--r-sm);
  background: var(--surface);
  color: var(--ink);
  font: 400 var(--fs-sm)/1 var(--font-ui);
}
.tga-input {
  width: 220px;
}
.tga-check {
  display: inline-flex;
  align-items: center;
  gap: var(--space-15);
  font: 400 var(--fs-sm)/1 var(--font-ui);
  color: var(--ink-2);
  cursor: pointer;
}
.tga-note {
  margin: 0;
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
  color: var(--warn-ink);
}

/* Same button / result styles as the page's admin block (TrackDetailView). */
.btn-sync {
  padding: var(--space-15) var(--space-4);
  border-radius: var(--r-sm);
  border: 1px solid var(--accent);
  background: var(--accent-soft);
  color: var(--accent-ink);
  font: 500 var(--fs-sm)/1 var(--font-ui);
  cursor: pointer;
  transition: opacity 0.12s;
}
.btn-sync:disabled {
  opacity: 0.5;
  cursor: default;
}
.enrich-result {
  font: 400 var(--fs-sm)/1.4 var(--font-ui);
}
.enrich-result.ok {
  color: var(--pos-ink);
}
.enrich-result.warn {
  color: var(--warn-ink);
}
.enrich-result.err {
  color: var(--neg-ink);
}
.enrich-result.muted {
  color: var(--ink-3);
}
</style>
