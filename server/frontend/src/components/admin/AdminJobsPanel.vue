<template>
  <!-- Panneau « Jobs manuels » (D13) : région repliable partagée, FERMÉE par défaut.
       Bâti sur <details> + le socle .at-details (chevron, marqueur masqué). Le contenu
       du slot reste MONTÉ panneau fermé : un job en cours continue son poll. -->
  <details class="ajp at-details" :open="isOpen" @toggle="onToggle">
    <summary class="ajp-summary">
      <h2 class="ajp-title">
        {{ title }}
        <span v-if="showCount" class="ajp-count">{{ count }}</span>
      </h2>
      <AdminIcon name="chevron" :size="14" class="at-details-chev ajp-chev" />
    </summary>
    <div class="ajp-body">
      <slot />
    </div>
  </details>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import AdminIcon from './AdminIcon.vue'

const props = defineProps({
  title: { type: String, default: 'Jobs manuels' },
  // Optional badge next to the title: the number of jobs. Shown only from 2 jobs up
  // (a single-job panel carries no badge, uniform across tabs).
  count: { type: [Number, String], default: null },
  // Forces the panel open while true (e.g. a job is running). Going back to false
  // does NOT close it: closing stays a user gesture.
  open: { type: Boolean, default: false },
})

const emit = defineEmits(['toggle'])

const showCount = computed(() => props.count != null && Number(props.count) >= 2)

const isOpen = ref(props.open)

watch(
  () => props.open,
  (v) => {
    if (v) isOpen.value = true
  },
)

function onToggle(e) {
  isOpen.value = e.target.open
  emit('toggle', isOpen.value)
}
</script>

<style scoped>
/* Carte à bordure de l'archétype A (D4), sans ombre. */
.ajp {
  margin-bottom: var(--space-8);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-md);
  overflow: hidden;
}
/* Résumé = en-tête de région : surcharge la typo mono de `.at-details summary`. */
.ajp-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-3) var(--space-4);
  color: var(--ink-3);
}
.ajp-summary:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: -2px;
}
.ajp[open] .ajp-summary {
  border-bottom: 1px solid var(--line);
}
.ajp-title {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font: 600 var(--fs-title)/1.2 var(--font-ui);
  color: var(--ink);
}
.ajp-count {
  display: inline-flex;
  align-items: center;
  padding: 2px var(--space-2);
  border-radius: var(--r-pill);
  background: var(--surface-3);
  color: var(--ink-2);
  font: 600 var(--fs-nano)/1 var(--font-mono);
  letter-spacing: 0.04em;
}
/* Conteneur des rangées de jobs : les @container (max-width: 859px) des
   composants hôtes (pile des .aj-row) se résolvent sur ce corps. */
.ajp-body {
  container-type: inline-size;
}
</style>
