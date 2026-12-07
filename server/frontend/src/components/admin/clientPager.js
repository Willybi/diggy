import { ref, computed, watch, toValue } from 'vue'

// Pagination CÔTÉ CLIENT des listes admin que l'API renvoie en entier (D13-L5) :
// écartés/écartées, candidats orgas de Chaînes. Même pied visuel que la pagination
// serveur (.at-pager : Précédent · n / N · Suivant), sans aucun nouvel appel API.
export const CLIENT_PAGE_SIZE = 10

export function useClientPager(source, pageSize = CLIENT_PAGE_SIZE) {
  const page = ref(1)
  const totalPages = computed(() => Math.max(1, Math.ceil(toValue(source).length / pageSize)))
  const items = computed(() => {
    const start = (page.value - 1) * pageSize
    return toValue(source).slice(start, start + pageSize)
  })

  // La liste peut rétrécir (ligne réintégrée/retirée, rechargement) : on ramène la
  // page courante dans les bornes au lieu d'afficher une page vide.
  watch(totalPages, (n) => {
    if (page.value > n) page.value = n
  })

  function prev() {
    if (page.value > 1) page.value--
  }
  function next() {
    if (page.value < totalPages.value) page.value++
  }

  return { page, totalPages, items, prev, next }
}
