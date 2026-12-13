import { describe, it, expect, beforeAll, beforeEach, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { reactive } from 'vue'

// Mutable holders shared with the hoisted mocks below. `routeState.route` is a
// REACTIVE object (so watch(() => route.query) fires) and `.replace` writes the
// new query into it — the URL round-trip that lets a post-mount sort change
// drive the refetch watch. Read at useRoute()/replace() call time (during
// mount), never at hoist time, so vue's reactive is available.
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
      ],
      style: null,
      bpm: 128.4,
      key: '5A',
      has_artwork: false,
      has_preview: true,
      in_lib: true,
      avis: null,
      trend_rank: 14,
      trend_score_10: 9,
      reco_score_10: 7,
      velocity: 2.4,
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
      has_artwork: false,
      has_preview: false,
      in_lib: false,
      avis: null,
      trend_rank: 120,
      trend_score_10: 5,
      reco_score_10: null,
      velocity: null,
    },
  ]
}

// The feed is fetched once per page load (URLSearchParams, repeated params); the
// head counters (trend_count/reco_count) ride along on that SAME response via
// useWindowedList's onData hook — no separate feed?limit=1 call anymore.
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
  apiMock.get.mockImplementation((url) => {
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
    if (url === '/api/radar/feed') {
      return Promise.resolve({ data: listResponse })
    }
    return Promise.resolve({ data: {} })
  })
}

function mainListCalls() {
  return apiMock.get.mock.calls.filter(
    ([url, cfg]) => url === '/api/radar/feed' && cfg?.params instanceof URLSearchParams,
  )
}

function lastMainParams() {
  const calls = mainListCalls()
  return calls[calls.length - 1][1].params
}

// toLocaleString('fr-FR') separates thousands with a NARROW NO-BREAK SPACE
// (U+202F), not a plain space — match the real output.
const NNBSP = ' '

async function mountView(query = {}) {
  routeState.route.path = '/radar'
  routeState.route.query = query
  const { default: RadarView } = await import('../../views/RadarView.vue')
  const wrapper = mount(RadarView, {
    global: {
      components: { RouterLink: RouterLinkStub },
    },
  })
  await flushPromises()
  return wrapper
}

// A4-01: the table markup moved into the shared <TrackTable> component, so the
// row/cell selectors are now prefixed `tt-` (was `rd-`). The two bi-score columns
// (Tendance / Pour toi) are injected via slots and stay in this view's scope, so
// their selectors keep their `rd-` classes (`.rd-th--score`, `.col-trend`,
// `.col-reco`, `.rd-velo`, `.rd-dash`, `.is-active-col`), as do the head counter
// (`.rd-sub`), cold-start (`.rd-cold`) and sort chrome (`.rd-sort`).
describe('RadarView', () => {
  // Warm the view's module graph once: the first test otherwise pays the cold
  // dynamic import and can cross the 5 s timeout under full-suite load.
  beforeAll(async () => {
    await import('../../views/RadarView.vue')
  }, 30000)

  beforeEach(() => {
    apiMock.get.mockReset()
    apiMock.patch.mockReset()
    apiMock.patch.mockResolvedValue({ data: {} })
    routerPush.mockReset()
    // Fresh REACTIVE route per test; router.replace writes the query back into
    // it so the URL→refetch watch fires.
    routeState.route = reactive({ path: '/radar', query: {} })
    routeState.replace = vi.fn((loc) => {
      routeState.route.query = { ...(loc.query || {}) }
    })
    listResponse = { total: 2, trend_count: 1240, reco_count: 100, items: makeItems() }
    taxonomyFails = false
    resetGenreTaxonomy()
    installApiMock()
  })

  it('fetches the feed with the exact API params from a filtered URL', async () => {
    await mountView({
      q: 'daft',
      bpm: '100-140',
      key: ['5A', '6A'],
      fam: 'house,techno',
      other: '1',
      lib: 'in',
      avis: 'liked',
      year: '1990-2005',
      label: 'defected',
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
    expect(p.get('in_lib')).toBe('true')
    expect(p.get('avis')).toBe('liked')
    expect(p.get('year_min')).toBe('1990')
    expect(p.get('year_max')).toBe('2005')
    expect(p.get('label')).toBe('defected')
    // Default sort is `tendance` → no sort/order params (back applies its default).
    expect(p.has('sort')).toBe(false)
    expect(p.has('order')).toBe(false)
  })

  it('renders bi-score rows: title, #rank, bpm/key, both score rings + velocity ▲', async () => {
    const wrapper = await mountView({})
    const rows = wrapper.findAll('.tt-row:not(.tt-row--skel)')
    expect(rows).toHaveLength(2)

    const first = rows[0]
    expect(first.text()).toContain('Alpha')
    expect(first.find('.tt-rank').text()).toBe('#14')
    expect(first.find('.tt-bpm').text()).toBe('128')
    expect(first.find('.tt-key').text()).toBe('5A')
    // Both score cells carry a ring; the Tendance note is round(9) = 9.
    expect(first.find('.col-trend .score-ring').exists()).toBe(true)
    expect(first.find('.col-reco .score-ring').exists()).toBe(true)
    expect(first.find('.col-trend .sr-note').text()).toBe('9')
    expect(first.find('.col-reco .sr-note').text()).toBe('7')
    // velocity 2.4 ≥ 1.5 → rising ▲ on the Tendance ring only.
    expect(first.find('.col-trend .rd-velo').exists()).toBe(true)
  })

  it('shows a muted « — » where a score is null (mono-score row), no ring', async () => {
    const wrapper = await mountView({})
    const rows = wrapper.findAll('.tt-row:not(.tt-row--skel)')
    const second = rows[1]

    // Beta has a Tendance score but no Pour toi score.
    expect(second.find('.col-trend .score-ring').exists()).toBe(true)
    expect(second.find('.col-reco .score-ring').exists()).toBe(false)
    const dash = second.find('.col-reco .rd-dash')
    expect(dash.exists()).toBe(true)
    expect(dash.text()).toBe('—')
    expect(dash.attributes('aria-label')).toBe('Pas de score Pour toi')
    // No velocity marker when the row is not rising.
    expect(second.find('.rd-velo').exists()).toBe(false)
  })

  it('highlights the active sort column and toggles order on header clicks', async () => {
    const wrapper = await mountView({})
    // Default: Tendance is the resolved sort → its header/cells are active.
    expect(wrapper.find('.rd-th--score.col-trend').classes()).toContain('is-sorted')
    expect(wrapper.find('.tt-row:not(.tt-row--skel) .col-trend').classes()).toContain(
      'is-active-col',
    )
    expect(wrapper.find('.rd-th--score.col-reco').classes()).not.toContain('is-sorted')

    const before = mainListCalls().length
    // Click « Pour toi » header → sort switches to pour_toi (desc default).
    await wrapper.find('.rd-th--score.col-reco').trigger('click')
    await flushPromises()

    expect(mainListCalls().length).toBe(before + 1)
    let p = lastMainParams()
    expect(p.get('sort')).toBe('pour_toi')
    expect(p.get('order')).toBe('desc')
    // The band moved to the Pour toi column.
    expect(wrapper.find('.rd-th--score.col-reco').classes()).toContain('is-sorted')
    expect(wrapper.find('.tt-row:not(.tt-row--skel) .col-reco').classes()).toContain(
      'is-active-col',
    )

    // Clicking the same header again toggles the order asc.
    await wrapper.find('.rd-th--score.col-reco').trigger('click')
    await flushPromises()
    p = lastMainParams()
    expect(p.get('sort')).toBe('pour_toi')
    expect(p.get('order')).toBe('asc')
  })

  it('renders the bi-score head counter (union bounds, fr-FR)', async () => {
    const wrapper = await mountView({})
    expect(wrapper.find('.rd-sub').text()).toBe(`1${NNBSP}240 tendances · 100 pour toi`)
  })

  it('shows the cold-start invite and « en attente » counter when reco_count is 0', async () => {
    listResponse = {
      total: 2,
      trend_count: 1240,
      reco_count: 0,
      items: makeItems().map((e) => ({ ...e, reco_score_10: null })),
    }
    const wrapper = await mountView({})

    const cold = wrapper.find('.rd-cold')
    expect(cold.exists()).toBe(true)
    expect(cold.text()).toContain('Débloque Pour toi')
    expect(wrapper.find('.rd-sub').text()).toBe(
      `1${NNBSP}240 tendances · Pour toi en attente de tes likes`,
    )

    // The Pour toi column is entirely « — » (no ring anywhere).
    expect(wrapper.findAll('.col-reco .score-ring')).toHaveLength(0)

    // Dismiss hides the banner.
    await wrapper.find('.rd-cold-x').trigger('click')
    expect(wrapper.find('.rd-cold').exists()).toBe(false)
  })

  it('does not show the cold-start invite when the user has recos', async () => {
    const wrapper = await mountView({})
    expect(wrapper.find('.rd-cold').exists()).toBe(false)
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
    listResponse = { total: 0, trend_count: 1240, reco_count: 100, items: [] }
    const wrapper = await mountView({ fam: 'house' })

    const empty = wrapper.find('.tt-empty')
    expect(empty.exists()).toBe(true)
    expect(empty.text()).toContain('Aucun résultat avec ces filtres')

    const chip = empty.find('.fchip--empty')
    expect(chip.exists()).toBe(true)
    expect(chip.text()).toContain('House')

    // Removing the chip clears the criterion from the state (chips disappear).
    await chip.trigger('click')
    expect(wrapper.find('.tt-empty .fchip--empty').exists()).toBe(false)
  })

  it('maps the Récent sort option to sort=recent (not the default)', async () => {
    const wrapper = await mountView({})
    const before = mainListCalls().length
    // Drive the select through the SortSelect <select>.
    await wrapper.find('.rd-sort select').setValue('recent')
    await flushPromises()
    expect(mainListCalls().length).toBe(before + 1)
    const p = lastMainParams()
    expect(p.get('sort')).toBe('recent')
    expect(p.get('order')).toBe('desc')
    // No score column highlighted when sorting by a non-score field.
    expect(wrapper.find('.rd-th--score.col-trend').classes()).not.toContain('is-sorted')
    expect(wrapper.find('.rd-th--score.col-reco').classes()).not.toContain('is-sorted')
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
