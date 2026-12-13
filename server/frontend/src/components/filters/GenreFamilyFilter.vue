<template>
  <div
    class="gff"
    :class="{
      'gff--drawer': variant === 'drawer',
      'gff--families': familiesOnly || otherOnly,
    }"
  >
    <ul class="gff-list">
      <li v-for="fam in shownFamilies" :key="fam.key" class="gff-fam" :data-gfam="fam.key">
        <div class="gff-row">
          <label class="gff-check">
            <input
              type="checkbox"
              class="gff-input"
              :checked="isFamilyOn(fam)"
              :indeterminate.prop="isFamilyPartial(fam)"
              :data-family="fam.key"
              @change="toggleFamily(fam)"
            />
            <span class="gff-dot" aria-hidden="true"></span>
            <span class="gff-name">{{ fam.label }}</span>
            <span
              v-if="showCounts && fam.trackCount != null"
              class="gff-count"
              :class="{ 'gff-count--zero': !fam.trackCount }"
              :title="`${fmtNum(fam.trackCount)} titres classés`"
              >{{ fmtCount(fam.trackCount) }}</span
            >
          </label>
          <button
            v-if="!familiesOnly && fam.genres.length"
            type="button"
            class="gff-expand"
            :class="{ open: isOpen(fam.key) }"
            :aria-expanded="isOpen(fam.key)"
            :aria-label="`Genres ${fam.label}`"
            @click="toggleOpen(fam.key)"
          >
            <svg
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M9 6l6 6-6 6" />
            </svg>
          </button>
        </div>
        <ul v-if="!familiesOnly && isOpen(fam.key) && fam.genres.length" class="gff-genres">
          <li v-for="g in fam.genres" :key="g.id" class="gff-genre">
            <label class="gff-check gff-check--genre">
              <input
                type="checkbox"
                class="gff-input"
                :checked="isGenreOn(fam, g)"
                :data-genre="g.id"
                @change="toggleGenre(fam, g)"
              />
              <span class="gff-name">{{ g.name }}</span>
            </label>
            <ul v-if="g.subGenres.length" class="gff-subs">
              <li v-for="s in g.subGenres" :key="s.id">
                <label class="gff-check gff-check--sub">
                  <input
                    type="checkbox"
                    class="gff-input"
                    :checked="isSubOn(fam, g, s)"
                    :disabled="isGenreOn(fam, g)"
                    :data-genre="s.id"
                    @change="toggleSub(s)"
                  />
                  <span class="gff-name">{{ s.name }}</span>
                </label>
              </li>
            </ul>
          </li>
        </ul>
      </li>
      <li class="gff-fam gff-fam--other" data-gfam="other">
        <div class="gff-row">
          <label class="gff-check">
            <input
              type="checkbox"
              class="gff-input"
              :checked="modelValue.includeOther"
              data-family="other"
              @change="toggleOther"
            />
            <span class="gff-dot" aria-hidden="true"></span>
            <span class="gff-name">{{ otherLabel }}</span>
            <span class="gff-hint">masqué par défaut</span>
            <span
              v-if="showCounts && otherCount != null"
              class="gff-count"
              :class="{ 'gff-count--zero': !otherCount }"
              :title="`${fmtNum(otherCount)} titres classés`"
              >{{ fmtCount(otherCount) }}</span
            >
          </label>
        </div>
      </li>
    </ul>
    <p v-if="failed && !familiesOnly && !otherOnly" class="gff-note">
      Détail des genres indisponible pour le moment.
    </p>
  </div>
</template>

<script setup>
// C16 family → genre filter (panel + drawer variants, like its siblings).
// v-model = { families, genreIds, includeOther } — see genreFamily.js for the
// value model, URL contract and API mapping. Real checkboxes (keyboard + a11y).
//   - family box: checked = whole family, indeterminate = some of its genres;
//     a click on an unchecked/partial family selects it whole (its picked genres
//     fold into it), a click on a whole family clears it.
//   - genre box inside a whole family: unchecking it splits the family into its
//     other genres; picking every genre of a family folds them back into it.
//   - sub-genres are covered (checked, disabled) while their genre is selected.
//   - « Autre »: ONE greyed box, unchecked by default (Autre hidden).
// `familiesOnly` (Sets / Artistes — APIs filtering on the item's DOMINANT
// family): family boxes + « Autre », no genre disclosure, genreIds stays [].
// `otherOnly` (Playlists — the browse API only knows include_other): the
// « Autre » box alone, so no family box can pretend to filter.
// Neither mode fetches the taxonomy: the static family mirror is enough.
import { computed, onMounted, ref } from 'vue'
import { useGenreTaxonomy } from '../../composables/useGenreTaxonomy.js'
import { OTHER_FAMILY, FAMILY_LABELS } from '../../utils/genreFamilies.js'
import { defaultGenreFilter } from './genreFamily.js'
import { fmtNum } from '../../utils/format.js'
import '../../assets/genre-family.css'

const props = defineProps({
  modelValue: { type: Object, default: defaultGenreFilter },
  variant: { type: String, default: 'panel' }, // 'panel' | 'drawer'
  familiesOnly: { type: Boolean, default: false },
  otherOnly: { type: Boolean, default: false },
})
const emit = defineEmits(['update:modelValue'])

const { families, failed, load } = useGenreTaxonomy()

const electronicFamilies = computed(() => families.value.filter((f) => f.key !== OTHER_FAMILY))
const shownFamilies = computed(() => (props.otherOnly ? [] : electronicFamilies.value))
const otherCount = computed(
  () => families.value.find((f) => f.key === OTHER_FAMILY)?.trackCount ?? null,
)
// Classified-track counts per family, from the taxonomy: shown only in the full
// (track) mode — Sets / Artistes filter on the item's dominant family, so a
// track count there would mislead.
const showCounts = computed(() => !props.familiesOnly && !props.otherOnly)
const compact = new Intl.NumberFormat('fr-FR', { notation: 'compact', maximumFractionDigits: 1 })
function fmtCount(n) {
  return compact.format(n)
}

const otherLabel = computed(
  () => families.value.find((f) => f.key === OTHER_FAMILY)?.label || FAMILY_LABELS[OTHER_FAMILY],
)

function current() {
  const v = props.modelValue || defaultGenreFilter()
  return {
    families: [...(v.families || [])],
    genreIds: [...(v.genreIds || [])],
    includeOther: !!v.includeOther,
  }
}

function familyIds(fam) {
  const ids = []
  for (const g of fam.genres) {
    ids.push(g.id)
    for (const s of g.subGenres) ids.push(s.id)
  }
  return ids
}

// ── State reads ──────────────────────────────────────────────────────────────

function isFamilyOn(fam) {
  return (props.modelValue?.families || []).includes(fam.key)
}

function isFamilyPartial(fam) {
  if (isFamilyOn(fam)) return false
  const picked = new Set(props.modelValue?.genreIds || [])
  return familyIds(fam).some((id) => picked.has(id))
}

function isGenreOn(fam, g) {
  return isFamilyOn(fam) || (props.modelValue?.genreIds || []).includes(g.id)
}

function isSubOn(fam, g, s) {
  return isGenreOn(fam, g) || (props.modelValue?.genreIds || []).includes(s.id)
}

// ── Mutations (always emit a fresh value) ────────────────────────────────────

function toggleFamily(fam) {
  const v = current()
  const own = new Set(familyIds(fam))
  v.genreIds = v.genreIds.filter((id) => !own.has(id))
  if (v.families.includes(fam.key)) {
    v.families = v.families.filter((f) => f !== fam.key)
  } else {
    v.families.push(fam.key)
  }
  emit('update:modelValue', v)
}

function toggleGenre(fam, g) {
  const v = current()
  if (v.families.includes(fam.key)) {
    // Uncheck one genre of a whole family → keep its other genres.
    v.families = v.families.filter((f) => f !== fam.key)
    for (const other of fam.genres) {
      if (other.id !== g.id && !v.genreIds.includes(other.id)) v.genreIds.push(other.id)
    }
  } else if (v.genreIds.includes(g.id)) {
    v.genreIds = v.genreIds.filter((id) => id !== g.id)
  } else {
    const subs = new Set(g.subGenres.map((s) => s.id))
    v.genreIds = v.genreIds.filter((id) => !subs.has(id))
    v.genreIds.push(g.id)
    // Every genre picked → fold back into the whole family.
    if (fam.genres.every((x) => v.genreIds.includes(x.id))) {
      const own = new Set(familyIds(fam))
      v.genreIds = v.genreIds.filter((id) => !own.has(id))
      v.families.push(fam.key)
    }
  }
  emit('update:modelValue', v)
}

function toggleSub(s) {
  const v = current()
  v.genreIds = v.genreIds.includes(s.id)
    ? v.genreIds.filter((id) => id !== s.id)
    : [...v.genreIds, s.id]
  emit('update:modelValue', v)
}

function toggleOther() {
  const v = current()
  v.includeOther = !v.includeOther
  emit('update:modelValue', v)
}

// ── Disclosure ───────────────────────────────────────────────────────────────

const open = ref(new Set())

function isOpen(key) {
  return open.value.has(key)
}

function toggleOpen(key) {
  const next = new Set(open.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  open.value = next
}

onMounted(async () => {
  if (props.familiesOnly || props.otherOnly) return
  await load()
  // A family with a partial selection (e.g. from the URL) opens on its genres.
  const next = new Set(open.value)
  for (const fam of electronicFamilies.value) if (isFamilyPartial(fam)) next.add(fam.key)
  open.value = next
})
</script>

<style scoped>
.gff {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}
.gff-list,
.gff-genres,
.gff-subs {
  list-style: none;
  margin: 0;
  padding: 0;
}
.gff-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
  gap: var(--space-1) var(--space-3);
}
.gff-fam {
  min-width: 0;
}
.gff-row {
  display: flex;
  align-items: center;
  gap: var(--space-1);
  min-height: 28px;
}
.gff--drawer .gff-row {
  min-height: 36px;
}
.gff-check {
  display: inline-flex;
  align-items: center;
  gap: var(--space-15);
  min-width: 0;
  flex: 1 1 auto;
  font: 500 var(--fs-sm) var(--font-ui);
  color: var(--ink);
  cursor: pointer;
}
/* Token-drawn box (appearance:none): a native checkbox ignores the theme and
   renders a bright white square in dark mode. Still a real <input> (a11y). */
.gff-input {
  flex: none;
  appearance: none;
  -webkit-appearance: none;
  display: inline-grid;
  place-items: center;
  width: 15px;
  height: 15px;
  margin: 0;
  border: 1.5px solid var(--line-2);
  border-radius: var(--r-xs);
  background: var(--surface-2);
  cursor: pointer;
  transition:
    background 0.12s,
    border-color 0.12s;
}
.gff--drawer .gff-input {
  width: 18px;
  height: 18px;
}
.gff-input:hover:not(:disabled) {
  border-color: var(--ink-3);
}
.gff-input::after {
  content: '';
  width: 45%;
  height: 25%;
  margin-top: -12%;
  border: solid var(--on-accent);
  border-width: 0 0 2px 2px;
  transform: rotate(-45deg);
  opacity: 0;
}
.gff-input:checked,
.gff-input:indeterminate {
  border-color: var(--accent);
  background: var(--accent);
}
.gff-input:checked::after {
  opacity: 1;
}
.gff-input:indeterminate::after {
  width: 50%;
  height: 0;
  margin-top: 0;
  border-width: 0 0 2px;
  transform: none;
  opacity: 1;
}
.gff-input:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
.gff-input:disabled {
  cursor: default;
  opacity: 0.55;
}
.gff-dot {
  width: 8px;
  height: 8px;
  flex: none;
  border-radius: 50%;
  background: oklch(var(--tag-dot-l) calc(var(--tag-dot-c) * var(--gf-c)) var(--th));
}
.gff-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.gff-expand {
  flex: none;
  display: grid;
  place-items: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border: 0;
  border-radius: var(--r-xs);
  background: transparent;
  color: var(--ink-3);
  cursor: pointer;
}
.gff--drawer .gff-expand {
  width: 32px;
  height: 32px;
}
.gff-expand:hover {
  background: var(--surface-2);
  color: var(--ink);
}
.gff-expand:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 1px;
}
.gff-expand svg {
  width: 14px;
  height: 14px;
  transition: transform 0.12s;
}
.gff-expand.open svg {
  transform: rotate(90deg);
}

.gff-genres {
  display: flex;
  flex-direction: column;
  gap: var(--space-05);
  margin: var(--space-05) 0 var(--space-2) var(--space-5);
}
.gff-check--genre,
.gff-check--sub {
  font-size: var(--fs-xs);
  color: var(--ink-2);
  min-height: 22px;
}
.gff--drawer .gff-check--genre,
.gff--drawer .gff-check--sub {
  min-height: 32px;
}
.gff-subs {
  display: flex;
  flex-direction: column;
  gap: var(--space-05);
  margin-left: var(--space-5);
}
.gff-check--sub {
  color: var(--ink-3);
}

/* Families-only / Autre-only: one compact wrapping row of boxes (inline in the
   tools row of the card-grid views, no disclosure column to align). */
.gff--families .gff-list {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1) var(--space-3);
}
.gff--families .gff-check {
  flex: none;
}

/* « Autre » — explicitly greyed (hidden by default). */
.gff-fam--other .gff-check {
  color: var(--ink-3);
}
.gff-hint {
  flex: none;
  font: 500 var(--fs-nano) var(--font-mono);
  color: var(--ink-3);
  opacity: 0.8;
}
.gff-count {
  flex: none;
  margin-left: auto;
  font: 500 var(--fs-nano) var(--font-mono);
  color: var(--ink-3);
  font-variant-numeric: tabular-nums;
}
.gff-count--zero {
  opacity: 0.6;
}
.gff-note {
  margin: 0;
  font: 400 var(--fs-xs) var(--font-ui);
  color: var(--ink-3);
}
</style>
