<template>
  <span
    v-if="info"
    class="genre-tag"
    :class="{ 'genre-tag--other': info.kind === 'other', 'genre-tag--compact': compact }"
    :data-gfam="info.family || 'none'"
    :data-kind="info.kind"
    :title="info.title"
  >
    <span class="dot"></span><span class="lbl">{{ full ? info.title : info.label }}</span>
  </span>
</template>

<script setup>
// C16 canonical genre tag (Beatport reference). Renders NOTHING for an
// unclassified track (canonicalGenre → null): the host keeps its own fallback.
// Never a link — no canonical genre page exists yet.
import { computed } from 'vue'
import { canonicalGenre } from '../utils/genreFamilies.js'
import '../assets/genre-family.css'

const props = defineProps({
  // CatalogEntryOut-like: { genre, sub_genre, genre_family, genre_detail }
  track: { type: Object, required: true },
  // Smaller variant for dense rows (TrackCard).
  compact: { type: Boolean, default: false },
  // Roomy surfaces (Track Detail hero): the full « genre › sous-genre » path
  // instead of the finest name only.
  full: { type: Boolean, default: false },
})

const info = computed(() => canonicalGenre(props.track))
</script>

<style scoped>
.genre-tag {
  display: inline-flex;
  align-items: center;
  gap: var(--space-15);
  max-width: 100%;
  min-width: 0;
  background: oklch(var(--tag-bg-l) calc(var(--tag-bg-c) * var(--gf-c)) var(--th));
  color: oklch(var(--tag-fg-l) calc(var(--tag-fg-c) * var(--gf-c)) var(--th));
  font: 500 var(--fs-sm) var(--font-ui);
  white-space: nowrap;
  padding: var(--space-1) var(--space-25) var(--space-1) var(--space-2);
  border-radius: var(--r-pill);
}
/* « Autre » — explicitly withdrawn: grey, muted text. */
.genre-tag--other {
  color: var(--ink-3);
}
.genre-tag--compact {
  font-size: var(--fs-xs);
  padding: 0 var(--space-2) 0 var(--space-15);
  gap: var(--space-1);
}
.lbl {
  overflow: hidden;
  text-overflow: ellipsis;
}
.dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
  background: oklch(var(--tag-dot-l) calc(var(--tag-dot-c) * var(--gf-c)) var(--th));
}
.genre-tag--compact .dot {
  width: 5px;
  height: 5px;
}
</style>
