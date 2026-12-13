import { describe, it, expect, beforeAll, beforeEach, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { reactive } from 'vue'

// Mutable holders shared with the hoisted mocks below. `routeState` is a plain
// container whose `.route`/`.replace` are (re)assigned per test in beforeEach:
// `.route` is a REACTIVE object (so watch(() => route.query) actually fires) and
// `.replace` writes the new query into it — the browser round-trip that lets a
// post-mount filter change drive the refetch watch. Read at useRoute()/replace()
// call time (during mount), never at hoist time, so vue's reactive is available.
const { apiMock, routerPush, routeState, playerMock } = vi.hoisted(() => ({
  apiMock: {
    get: vi.fn(),
    patch: vi.fn(),
  },
  routerPush: vi.fn(),
  routeState: {},
  playerMock: {
    isCurrent: () => false,
    playing: false,
    play: vi.fn(),
    syncAvis: vi.fn(),
  },
}))

vi.mock('../../utils/api.js', () => ({ default: apiMock }))

import { resetGenreTaxonomy } from '../../composables/useGenreTaxonomy.js'

vi.mock('../../stores/auth.js', () => ({ useAuthStore: () => ({ isAuthenticated: false }) }))

vi.mock('../../stores/audioPlayer', () => ({
  useAudioPlayer: () => playerMock,
}))

vi.mock('vue-router', () => ({
  useRoute: () => routeState.route,
  useRouter: () => ({ push: routerPush, replace: routeState.replace }),
  onBeforeRouteLeave: vi.fn(),
}))

function makeItems() {
  return [
    {
      id: 1,
      title: 'Alpha',
      artist: 'Kaskade',
      artist_id: 10,
      artists: [{ id: 10, name: 'Kaskade' }],
      genres: [
        { name: 'House', pillar: 'house', depth: 0 },
        { name: 'Tech House', pillar: 'house', depth: 1 },
        { name: 'Deep House', pillar: 'house', depth: 1 },
      ],
      style: null,
      bpm: 128.4,
      key: '5A',
      duration_ms: 245000,
      has_artwork: false,
      has_preview: true,
      in_lib: true,
      avis: null,
      trend_rank: 14,
    },
    {
      id: 2,
      title: 'Beta',
      artist: 'Unknown',
      artist_id: null,
      artists: [],
      genres: [],
      style: null,
      bpm: null,
      key: null,
      duration_ms: null,
      has_artwork: false,
      has_preview: false,
      in_lib: false,
      avis: null,
      trend_rank: 120,
    },
  ]
}

// The main list fetch uses URLSearchParams (repeated params); the two head
// counter fetches use plain objects — that difference routes the mock.
let listResponse

// C16 taxonomy fixture (GET /api/genres/taxonomy): House has 2 genres (one with
// a sub-genre), Techno 2 genres.
const TAXONOMY = {
  families: [
    { key: 'house', label: 'House', genre_count: 2 },
    { key: 'techno', label: 'Techno', genre_count: 2 },
    { key: 'other', label: 'Autre', genre_count: 0 },
  ],
  genres: [
    { id: 11, name: 'Deep House', family: 'house', sub_genres: [] },
    { id: 12, name: 'Tech House', family: 'house', sub_genres: [{ id: 13, name: 'Minimal Tech' }] },
    { id: 20, name: 'Techno (Peak Time)', family: 'techno', sub_genres: [] },
    { id: 21, name: 'Techno (Raw)', family: 'techno', sub_genres: [] },
  ],
}
let taxonomyFails = false

function installApiMock() {
  apiMock.get.mockImplementation((url, cfg = {}) => {
    if (url === '/api/catalog/genres') {
      return Promise.resolve({
        data: [{ name: 'House', count: 100, pillar: 'house', depth: 0 }],
      })
    }
    if (url === '/api/genres/taxonomy') {
      return taxonomyFails
        ? Promise.reject(new Error('network'))
        : Promise.resolve({ data: TAXONOMY })
    }
    if (url === '/api/artists/') {
      return Promise.resolve({ data: { items: [{ id: 7, name: 'Kaskade', has_artwork: false }] } })
    }
    if (url === '/api/catalog/') {
      const params = cfg.params
      if (params instanceof URLSearchParams) {
        return Promise.resolve({ data: listResponse })
      }
      if (params?.in_lib === true) return Promise.resolve({ data: { total: 56, items: [] } })
      return Promise.resolve({ data: { total: 500, items: [] } })
    }
    return Promise.resolve({ data: {} })
  })
}

function mainListCalls() {
  return apiMock.get.mock.calls.filter(
    ([url, cfg]) => url === '/api/catalog/' && cfg?.params instanceof URLSearchParams,
  )
}

function lastMainParams() {
  const calls = mainListCalls()
  return calls[calls.length - 1][1].params
}

async function mountView(query = {}) {
  routeState.route.path = '/explorer'
  routeState.route.query = query
  const { default: ExplorerView } = await import('../../views/ExplorerView.vue')
  const wrapper = mount(ExplorerView, {
    global: {
      components: { RouterLink: RouterLinkStub },
      stubs: { ImportRekordboxModal: true, ExternalImportModal: true },
    },
  })
  await flushPromises()
  return wrapper
}

// A4-01: the table markup moved into the shared <TrackTable> component, so the
// row/cell selectors are now prefixed `tt-` (was `xp-`). The view still owns the
// head counter (`.xp-sub`) and the filter chrome, which keep their `xp-` classes.
describe('ExplorerView', () => {
  // Warm the view's module graph once: the first test otherwise pays the cold
  // dynamic import and can cross the 5 s timeout under full-suite load.
  beforeAll(async () => {
    await import('../../views/ExplorerView.vue')
  }, 30000)

  beforeEach(() => {
    apiMock.get.mockReset()
    apiMock.patch.mockReset()
    apiMock.patch.mockResolvedValue({ data: {} })
    routerPush.mockReset()
    // Fresh REACTIVE route per test (isolates instances that are never unmounted);
    // router.replace writes the query back into it so the URL→refetch watch fires.
    routeState.route = reactive({ path: '/explorer', query: {} })
    routeState.replace = vi.fn((loc) => {
      routeState.route.query = { ...(loc.query || {}) }
    })
    listResponse = { total: 2, items: makeItems() }
    taxonomyFails = false
    resetGenreTaxonomy()
    installApiMock()
  })

  it('initializes state from a filtered URL and fetches with the exact API params', async () => {
    await mountView({
      q: 'daft',
      bpm: '100-140',
      key: ['5A', '6A'],
      fam: 'house,techno',
      other: '1',
      artist_id: '7',
      lib: 'in',
      dur: '3-5',
      preview: '1',
      avis: 'liked',
      year: '1990-2005',
      label: 'defected',
      sort: 'bpm',
      order: 'desc',
    })

    const p = lastMainParams()
    expect(p.get('skip')).toBe('0')
    expect(p.get('limit')).toBe('100')
    expect(p.get('search')).toBe('daft')
    expect(p.get('bpm_min')).toBe('100')
    expect(p.get('bpm_max')).toBe('140')
    expect(p.getAll('key')).toEqual(['5A', '6A'])
    // C16: the family filter replaced the raw « Style » one — whole families
    // (+ other when « Autre » is checked) + include_other, no raw genre param.
    expect(p.has('genre')).toBe(false)
    expect(p.get('family')).toBe('house,techno,other')
    expect(p.get('include_other')).toBe('true')
    expect(p.has('genre_id')).toBe(false)
    expect(p.getAll('artist_id')).toEqual(['7'])
    expect(p.get('in_lib')).toBe('true')
    expect(p.get('duration_min')).toBe('180000')
    expect(p.get('duration_max')).toBe('300000')
    expect(p.get('has_preview')).toBe('true')
    expect(p.get('avis')).toBe('liked')
    expect(p.get('year_min')).toBe('1990')
    expect(p.get('year_max')).toBe('2005')
    expect(p.get('label')).toBe('defected')
    expect(p.get('sort')).toBe('bpm')
    expect(p.get('order')).toBe('desc')
  })

  it('hydrates artist chips from the URL via GET /api/artists/?ids=', async () => {
    const wrapper = await mountView({ artist_id: '7' })
    expect(apiMock.get).toHaveBeenCalledWith('/api/artists/', {
      params: { ids: '7', limit: 100 },
    })
    // The chip shows the hydrated name, not the #id placeholder.
    expect(wrapper.text()).toContain('Kaskade')
  })

  it('maps open-ended duration presets to a single API bound', async () => {
    await mountView({ dur: 'lt3' })
    let p = lastMainParams()
    expect(p.get('duration_max')).toBe('180000')
    expect(p.has('duration_min')).toBe(false)

    await mountView({ dur: 'gt8' })
    p = lastMainParams()
    expect(p.get('duration_min')).toBe('480000')
    expect(p.has('duration_max')).toBe(false)
  })

  it('sends no sort/order params for the default sort (created_at desc backend-side)', async () => {
    await mountView({})
    const p = lastMainParams()
    expect(p.has('sort')).toBe(false)
    expect(p.has('order')).toBe(false)
  })

  it('renders rows: title, #rank badge only when ≤ 50, « +N » styles, — for nulls', async () => {
    const wrapper = await mountView({})
    const rows = wrapper.findAll('.tt-row:not(.tt-row--skel)')
    expect(rows).toHaveLength(2)

    const first = rows[0]
    expect(first.text()).toContain('Alpha')
    expect(first.find('.tt-rank').text()).toBe('#14')
    expect(first.find('.tt-more').text()).toBe('+2')
    expect(first.find('.tt-bpm').text()).toBe('128')
    expect(first.find('.tt-key').text()).toBe('5A')

    const second = rows[1]
    expect(second.find('.tt-rank').exists()).toBe(false)
    // genres empty + style null → em dash, bpm/key null → em dash.
    expect(second.findAll('.tt-null').length).toBeGreaterThanOrEqual(3)
    // No preview → no play button at all.
    expect(second.find('.tt-pbtn').exists()).toBe(false)
  })

  it('patches the avis optimistically and colors the row', async () => {
    const wrapper = await mountView({})
    const firstRow = wrapper.findAll('.tt-row:not(.tt-row--skel)')[0]
    await firstRow.find('.ld-btn.like').trigger('click')
    expect(apiMock.patch).toHaveBeenCalledWith('/api/catalog/1/avis', { avis: 'liked' })
    await flushPromises()
    expect(wrapper.findAll('.tt-row:not(.tt-row--skel)')[0].classes()).toContain('liked')
  })

  it('shows the actionable empty state with removable chips', async () => {
    listResponse = { total: 0, items: [] }
    const wrapper = await mountView({ fam: 'house' })

    const empty = wrapper.find('.tt-empty')
    expect(empty.exists()).toBe(true)
    expect(empty.text()).toContain('Aucun résultat avec ces filtres')
    expect(empty.text()).toContain('Réinitialiser tous les filtres')

    const chip = empty.find('.fchip--empty')
    expect(chip.exists()).toBe(true)
    expect(chip.text()).toContain('House')

    // Removing the chip clears the criterion from the state (chips disappear).
    await chip.trigger('click')
    expect(wrapper.find('.tt-empty .fchip--empty').exists()).toBe(false)
  })

  it('renders the head counter from the base and in-lib totals (fr-FR)', async () => {
    const wrapper = await mountView({})
    expect(wrapper.find('.xp-sub').text()).toBe('500 tracks · 56 dans ma bibliothèque')
  })

  it('head counters ask include_other=true (« Autre » counts in the catalogue size)', async () => {
    // Server truth: 10 tracks without « Autre », 14 with it — the list shows 14.
    apiMock.get.mockImplementation((url, cfg = {}) => {
      if (url === '/api/catalog/' && !(cfg.params instanceof URLSearchParams)) {
        const p = cfg.params || {}
        if (p.in_lib) return Promise.resolve({ data: { total: 4, items: [] } })
        return Promise.resolve({ data: { total: p.include_other ? 14 : 10, items: [] } })
      }
      if (url === '/api/catalog/') return Promise.resolve({ data: { ...listResponse, total: 14 } })
      return Promise.resolve({ data: {} })
    })
    const wrapper = await mountView({ other: '1' })
    const counts = apiMock.get.mock.calls.filter(
      ([url, cfg]) => url === '/api/catalog/' && !(cfg?.params instanceof URLSearchParams),
    )
    expect(counts.map(([, cfg]) => cfg.params)).toEqual([
      { limit: 1, include_other: true },
      { in_lib: true, limit: 1, include_other: true },
    ])
    expect(wrapper.find('.xp-sub').text()).toBe('14 tracks · 4 dans ma bibliothèque')
  })

  it('refetches with the new params when a filter changes after mount (URL round-trip)', async () => {
    const wrapper = await mountView({})
    const before = mainListCalls().length

    // Click the BPM header → onHeaderSort sets state.sort/order → useFilterState
    // writes the URL via router.replace → the reactive route.query change drives
    // the refetch watch. This whole chain was inert with the old non-reactive mock.
    await wrapper.find('.tt-th--btn.col-bpm').trigger('click')
    await flushPromises()

    expect(mainListCalls().length).toBe(before + 1)
    const p = lastMainParams()
    expect(p.get('sort')).toBe('bpm')
    expect(p.get('order')).toBe('asc')
  })
  // ── C16 family → genre filter ──────────────────────────────────────────────

  it('sends no genre params by default (« Autre » hidden backend-side)', async () => {
    await mountView({})
    const p = lastMainParams()
    expect(p.has('family')).toBe(false)
    expect(p.has('genre_id')).toBe(false)
    expect(p.has('include_other')).toBe(false)
    expect(p.has('genre')).toBe(false)
  })

  it('sends family AND genre_id (backend union) for a whole family + a picked genre', async () => {
    await mountView({ fam: 'techno', g: '11' })
    const p = lastMainParams()
    expect(p.get('family')).toBe('techno')
    expect(p.get('genre_id')).toBe('11')
    expect(p.has('include_other')).toBe(false)
  })

  it('sends family=other + genre_id when « Autre » is checked with a picked genre', async () => {
    await mountView({ g: '11', other: '1' })
    const p = lastMainParams()
    expect(p.get('family')).toBe('other')
    expect(p.get('genre_id')).toBe('11')
    expect(p.get('include_other')).toBe('true')
  })

  it('writes fam to the URL and refetches when a family box is checked', async () => {
    const wrapper = await mountView({})
    await wrapper.find('.fbar-toggle').trigger('click')
    await flushPromises()
    const before = mainListCalls().length
    await wrapper.find('input[data-family="house"]').setValue(true)
    await flushPromises()
    expect(routeState.route.query.fam).toBe('house')
    expect(routeState.route.query.other).toBeUndefined()
    expect(mainListCalls().length).toBe(before + 1)
    expect(lastMainParams().get('family')).toBe('house')
  })

  it('checking « Autre » alone sends include_other=true and other=1 in the URL', async () => {
    const wrapper = await mountView({})
    await wrapper.find('.fbar-toggle').trigger('click')
    await flushPromises()
    await wrapper.find('input[data-family="other"]').setValue(true)
    await flushPromises()
    expect(routeState.route.query.other).toBe('1')
    const p = lastMainParams()
    expect(p.get('include_other')).toBe('true')
    expect(p.has('family')).toBe(false)
  })

  it('shows one summary chip for the genre filter with taxonomy names', async () => {
    const wrapper = await mountView({ g: '12', other: '1' })
    const chips = wrapper.findAll('.fbar-chips .fchip')
    const genreChip = chips.find((c) => c.text().includes('Tech House'))
    expect(genreChip).toBeTruthy()
    expect(genreChip.text()).toContain('Autre')
  })

  it('keeps the page working when the taxonomy fails to load', async () => {
    taxonomyFails = true
    const wrapper = await mountView({ fam: 'house' })
    expect(lastMainParams().get('family')).toBe('house')
    expect(wrapper.findAll('.tt-row:not(.tt-row--skel)').length).toBeGreaterThan(0)
  })
})
