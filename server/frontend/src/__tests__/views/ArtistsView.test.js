import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { reactive } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

// Mutable holders shared with the hoisted mocks below.
const { apiMock, authStore, routeState, routerReplace } = vi.hoisted(() => ({
  apiMock: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
  // Minimal auth store stand-in: only `user` is read by the view (admin gate on
  // the « Sans Deezer » toggle). Mutate authStore.user BEFORE mounting a scenario.
  authStore: { user: null },
  routeState: {},
  routerReplace: vi.fn(),
}))

vi.mock('../../utils/api.js', () => ({ default: apiMock }))
vi.mock('../../stores/auth.js', () => ({ useAuthStore: () => authStore }))
vi.mock('vue-router', () => ({
  useRoute: () => routeState.route,
  useRouter: () => ({ push: vi.fn(), replace: routerReplace }),
  onBeforeRouteLeave: vi.fn(),
}))

// The child ArtistCard pulls in vue-router + stores; the view itself does not.
// Stub it so this suite only exercises the view's head, filters and empty states.
const STUBS = {
  ArtistCard: {
    props: { artist: Object, showFamily: Boolean },
    template: '<div class="ac-stub" :data-show-family="showFamily">{{ artist.name }}</div>',
  },
}

let opinionsResponse
let listResponse

function installApiMock() {
  apiMock.get.mockImplementation((url) => {
    if (url === '/api/opinions/') return Promise.resolve({ data: opinionsResponse })
    if (url === '/api/artists/') return Promise.resolve({ data: listResponse })
    return Promise.resolve({ data: {} })
  })
}

// Only the list endpoint, in call order — opinions hits a different URL. The head
// base-count call (C16, limit 1, only when landing filtered) is filtered out.
function artistsCalls() {
  return apiMock.get.mock.calls.filter(
    ([url, cfg]) => url === '/api/artists/' && cfg?.params?.limit !== 1,
  )
}
function lastArtistsParams() {
  const calls = artistsCalls()
  return calls[calls.length - 1][1].params
}

function clickSeg(wrapper, label) {
  const btn = wrapper.findAll('.filterseg button').find((b) => b.text() === label)
  return btn.trigger('click')
}

async function mountView(query = {}) {
  routeState.route.query = query
  const { default: ArtistsView } = await import('../../views/ArtistsView.vue')
  const wrapper = mount(ArtistsView, {
    global: {
      plugins: [createPinia()],
      components: { RouterLink: RouterLinkStub },
      stubs: STUBS,
    },
  })
  await flushPromises()
  return wrapper
}

describe('ArtistsView', () => {
  beforeEach(() => {
    // useInfiniteScroll (via usePaginatedList) instantiates an IntersectionObserver
    // in onMounted — jsdom has none, so provide an inert stub.
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    )
    apiMock.get.mockReset()
    apiMock.post.mockReset()
    routerReplace.mockReset()
    routeState.route = reactive({ path: '/artists', query: {} })
    setActivePinia(createPinia())
    authStore.user = null // default: non-admin viewer (toggle hidden)
    opinionsResponse = { artist: {} }
    listResponse = {
      total: 3,
      items: [
        { id: 1, name: 'Amelie Lens', nb_catalog: 190, nb_lib: 0, following: false, genres: [] },
      ],
      pillarCounts: { techno: 3 },
    }
    installApiMock()
  })

  it('fetches the paginated list on mount with the default catalog sort', async () => {
    await mountView()
    const p = lastArtistsParams()
    expect(p.sort).toBe('catalog')
    expect(p.limit).toBe(24)
    expect(p.offset).toBe(0)
    expect(p.followed).toBeUndefined()
    expect(p.no_deezer).toBeUndefined()
  })

  it('offers a « Suivis » segment and no « Rating » segment', async () => {
    const wrapper = await mountView()
    const labels = wrapper.findAll('.filterseg button').map((b) => b.text())
    expect(labels).toContain('Suivis')
    expect(labels).not.toContain('Rating')
  })

  it('sends followed=true with a valid default sort when « Suivis » is selected', async () => {
    const wrapper = await mountView()
    await clickSeg(wrapper, 'Suivis')
    await flushPromises()
    const p = lastArtistsParams()
    expect(p.followed).toBe(true)
    expect(p.sort).toBe('catalog') // « followed » is a filter, not a backend sort
  })

  it('shows the dedicated « Suivis » empty state (icon + invite + reset button) when nobody is followed', async () => {
    const wrapper = await mountView()
    listResponse = { total: 0, items: [], pillarCounts: { techno: 3 } }
    await clickSeg(wrapper, 'Suivis')
    await flushPromises()

    const empty = wrapper.find('.empty-follow')
    expect(empty.exists()).toBe(true)
    expect(empty.text()).toContain("Tu ne suis aucun artiste pour l'instant.")
    expect(empty.find('.ef-icon').exists()).toBe(true)
    // The generic search/filter empty state must NOT be the one rendered here.
    expect(wrapper.find('.empty-search').exists()).toBe(false)
  })

  it('« Voir tout le catalogue » returns to the catalog segment without the followed filter', async () => {
    const wrapper = await mountView()
    listResponse = { total: 0, items: [], pillarCounts: { techno: 3 } }
    await clickSeg(wrapper, 'Suivis')
    await flushPromises()

    listResponse = {
      total: 3,
      items: [{ id: 1, name: 'Amelie Lens', nb_catalog: 190, nb_lib: 0, genres: [] }],
      pillarCounts: { techno: 3 },
    }
    await wrapper.find('.empty-follow .btn').trigger('click')
    await flushPromises()

    const p = lastArtistsParams()
    expect(p.sort).toBe('catalog')
    expect(p.followed).toBeUndefined()
    expect(wrapper.find('.empty-follow').exists()).toBe(false)
  })

  it('adds no_deezer=true for the current sort when the « Sans Deezer » toggle is on', async () => {
    authStore.user = { is_admin: true } // toggle is admin-only, so admin-mount it
    const wrapper = await mountView()
    const toggle = wrapper.find('.no-dz')
    expect(toggle.attributes('aria-checked')).toBe('false')
    await toggle.trigger('click')
    await flushPromises()

    expect(toggle.attributes('aria-checked')).toBe('true')
    const p = lastArtistsParams()
    expect(p.no_deezer).toBe(true)
    expect(p.sort).toBe('catalog')
  })

  it('hides the « Sans Deezer » toggle for a non-admin viewer but keeps the family filter', async () => {
    authStore.user = null
    const wrapper = await mountView()
    expect(wrapper.find('.no-dz').exists()).toBe(false)
    // C16: the family filter (ex-FamilyChips) stays visible for everyone — only
    // the toggle is admin-gated.
    expect(wrapper.find('.gff').exists()).toBe(true)
  })

  it('shows the « Sans Deezer » toggle for an admin viewer', async () => {
    authStore.user = { is_admin: true }
    const wrapper = await mountView()
    expect(wrapper.find('.no-dz').exists()).toBe(true)
  })

  describe('C16 family filter (replaces the pillar chips)', () => {
    function familyInput(wrapper, key) {
      return wrapper.find(`.tools-row input[data-family="${key}"]`)
    }

    it('renders the families-only filter instead of FamilyChips', async () => {
      const wrapper = await mountView()
      expect(wrapper.find('.fam-chips').exists()).toBe(false)
      expect(wrapper.find('.tools-row .gff--families').exists()).toBe(true)
      expect(familyInput(wrapper, 'other').element.checked).toBe(false)
    })

    it('sends no genre_family / include_other / legacy family by default', async () => {
      await mountView()
      const p = lastArtistsParams()
      expect(p.genre_family).toBeUndefined()
      expect(p.include_other).toBeUndefined()
      expect(p.family).toBeUndefined()
    })

    it('sends genre_family (never the pillar `family`) and writes fam to the URL', async () => {
      const wrapper = await mountView()
      await familyInput(wrapper, 'techno').setValue(true)
      await flushPromises()
      const p = lastArtistsParams()
      expect(p.genre_family).toBe('techno')
      expect(p.family).toBeUndefined()
      expect(p.include_other).toBeUndefined()
      expect(routerReplace).toHaveBeenLastCalledWith({ query: { fam: 'techno' } })
    })

    it('« Autre » checked → include_other=true + other=1 in the URL', async () => {
      const wrapper = await mountView()
      await familyInput(wrapper, 'other').setValue(true)
      await flushPromises()
      expect(lastArtistsParams().include_other).toBe(true)
      expect(lastArtistsParams().genre_family).toBeUndefined()
      expect(routerReplace).toHaveBeenLastCalledWith({ query: { other: '1' } })
    })

    it('hydrates from the URL (stale pillar keys dropped) and resets on uncheck', async () => {
      const wrapper = await mountView({ fam: 'house,autres', other: '1' })
      expect(lastArtistsParams()).toMatchObject({
        genre_family: 'house,other',
        include_other: true,
      })
      expect(familyInput(wrapper, 'house').element.checked).toBe(true)
      await familyInput(wrapper, 'house').setValue(false)
      await familyInput(wrapper, 'other').setValue(false)
      await flushPromises()
      const p = lastArtistsParams()
      expect(p.genre_family).toBeUndefined()
      expect(p.include_other).toBeUndefined()
      expect(routerReplace).toHaveBeenLastCalledWith({ query: {} })
    })

    it('carries the family filter into the liked one-shot', async () => {
      opinionsResponse = { artist: { 1: 'liked' } }
      const wrapper = await mountView({ fam: 'trance' })
      await clickSeg(wrapper, 'Liked')
      await flushPromises()
      const p = lastArtistsParams()
      expect(p.ids).toBe('1')
      expect(p.genre_family).toBe('trance')
    })

    it('fetches the base count once, « Autre » included (filtered or not)', async () => {
      for (const query of [{}, { fam: 'house' }]) {
        apiMock.get.mockClear()
        await mountView(query)
        const base = apiMock.get.mock.calls.filter(
          ([url, cfg]) => url === '/api/artists/' && cfg?.params?.limit === 1,
        )
        expect(base).toHaveLength(1)
        expect(base[0][1].params).toEqual({ limit: 1, include_other: true })
      }
    })

    it('« N / base »: the base counts « Autre », so it never drops under the list total', async () => {
      // Server truth: 32 artists without « Autre », 33 with it.
      const impl = apiMock.get.getMockImplementation()
      apiMock.get.mockImplementation((url, cfg) => {
        if (url === '/api/artists/' && cfg?.params?.limit === 1)
          return Promise.resolve({ data: { total: cfg.params.include_other ? 33 : 32, items: [] } })
        return impl(url, cfg)
      })
      listResponse = { ...listResponse, total: 33 }
      const wrapper = await mountView({ other: '1' })
      expect(wrapper.find('.sub').text()).toBe('33 / 33 artistes')
    })

    it('shows « N / base » once a family narrows the list', async () => {
      const wrapper = await mountView()
      expect(wrapper.find('.sub').text()).toBe('3 artistes')
      listResponse = { ...listResponse, total: 1 }
      await familyInput(wrapper, 'techno').setValue(true)
      await flushPromises()
      expect(wrapper.find('.sub').text()).toBe('1 / 3 artistes')
    })

    it('asks the cards for the dominant-family badge', async () => {
      const wrapper = await mountView()
      expect(wrapper.find('.ac-stub').attributes('data-show-family')).toBe('true')
    })
  })
})
