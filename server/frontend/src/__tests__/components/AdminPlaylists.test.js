import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// AdminPlaylists (C15.0) talks to /api/admin/playlists/{candidates,auto,dismissed},
// the row actions (accept/dismiss/retire/reinstate), POST /discover and the generic
// task poller /api/admin/tasks/{id} — all through the mocked api module (pattern:
// AdminChannels.test.js / AdminCohort.test.js).
const { apiMock } = vi.hoisted(() => ({
  apiMock: { get: vi.fn(), post: vi.fn() },
}))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))

import AdminPlaylists from '../../components/admin/AdminPlaylists.vue'

function candidate(over = {}) {
  return {
    id: 11,
    source: 'deezer',
    external_id: '908622995',
    title: 'Electro Hits',
    owner: 'Deezer Electro',
    track_count: 60,
    fans: 12345,
    state: 'candidate',
    score: 0.734,
    signals: { freshness: 0.42, relevance: 0.18, adds_window: 7, would_auto: false },
    decided_at: null,
    ...over,
  }
}

function autoPlaylist(over = {}) {
  return {
    id: 21,
    source: 'tidal',
    external_id: 'abc-def',
    title: 'Techno Now',
    owner: 'TIDAL',
    track_count: 50,
    origin: 'auto',
    watched: true,
    signals: { freshness: 0.6, low_streak: 1 },
    last_crawled_at: '2026-12-01T03:00:00Z',
    ...over,
  }
}

function primeGet({
  candidates = [candidate()],
  candTotal = candidates.length,
  auto = [autoPlaylist()],
  autoTotal = auto.length,
  dismissedCandidates = [],
  retired = [],
  task = null,
} = {}) {
  apiMock.get.mockImplementation((url) => {
    if (url === '/api/admin/playlists/candidates')
      return Promise.resolve({ data: { total: candTotal, items: candidates } })
    if (url === '/api/admin/playlists/auto')
      return Promise.resolve({ data: { total: autoTotal, items: auto } })
    if (url === '/api/admin/playlists/dismissed')
      return Promise.resolve({ data: { candidates: dismissedCandidates, retired } })
    if (url.startsWith('/api/admin/tasks/')) return Promise.resolve({ data: task })
    return Promise.reject(new Error(`unexpected GET ${url}`))
  })
}

async function mountIt() {
  const wrapper = mount(AdminPlaylists)
  await flushPromises()
  return wrapper
}

const getCalls = (url) => apiMock.get.mock.calls.filter((c) => c[0] === url).length

describe('AdminPlaylists', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
    apiMock.post.mockReset()
    apiMock.post.mockResolvedValue({ data: {} })
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('renders the three blocks with their rows', async () => {
    primeGet({
      dismissedCandidates: [
        candidate({ id: 12, title: 'Old Candidate', decided_at: '2026-11-20T10:00:00Z' }),
      ],
      retired: [autoPlaylist({ id: 22, title: 'Retired One', watched: false, signals: null })],
    })
    const wrapper = await mountIt()

    const titles = wrapper.findAll('.at-title').map((t) => t.text())
    expect(titles.some((t) => t.startsWith('Candidates'))).toBe(true)
    expect(titles.some((t) => t.startsWith('Suivies automatiquement'))).toBe(true)
    expect(titles.some((t) => t.startsWith('Écartées'))).toBe(true)

    const cand = wrapper.find('.apl-cand-row')
    expect(cand.text()).toContain('Electro Hits')
    expect(cand.text()).toContain('Deezer')
    expect(cand.text()).toContain('Deezer Electro')
    expect(cand.text()).toContain('42 %')
    expect(cand.text()).toContain('18 %')
    expect(cand.text()).toContain('0,73')

    const auto = wrapper.find('.apl-auto-row')
    expect(auto.text()).toContain('Techno Now')
    expect(auto.text()).toContain('Tidal')
    expect(auto.text()).toContain('1/4')

    const dismissed = wrapper.findAll('.apl-dismissed-row')
    expect(dismissed).toHaveLength(2)
    expect(dismissed[0].text()).toContain('Old Candidate')
    expect(dismissed[0].text()).toContain('Candidate écartée')
    expect(dismissed[1].text()).toContain('Retired One')
    expect(dismissed[1].text()).toContain('Retirée')
  })

  it('labels beatport candidates and auto playlists « Beatport », without any link', async () => {
    primeGet({
      candidates: [candidate({ source: 'beatport', title: 'Best New Dubstep: December 2026' })],
      auto: [autoPlaylist({ source: 'beatport', title: 'Hype Techno' })],
    })
    const wrapper = await mountIt()
    expect(wrapper.find('.apl-cand-row .at-source').text()).toBe('Beatport')
    expect(wrapper.find('.apl-auto-row .at-source').text()).toBe('Beatport')
    expect(wrapper.html()).not.toContain('beatport.com')
  })

  it('shows « — » when signals are null or partial', async () => {
    primeGet({
      candidates: [candidate({ signals: null, score: null, fans: null })],
      auto: [autoPlaylist({ signals: { freshness: 0.5 } })],
    })
    const wrapper = await mountIt()

    const cells = wrapper.find('.apl-cand-row').findAll('td')
    // Fans, Score, Fraîcheur, Pertinence, Ajouts 30 j → tous « — ».
    for (const label of ['Fans', 'Score', 'Fraîcheur', 'Pertinence', 'Ajouts 30 j']) {
      const cell = cells.find((c) => c.attributes('data-label') === label)
      expect(cell.text()).toBe('—')
    }
    expect(wrapper.find('.apl-cand-row').text()).not.toContain('Aurait été suivie')

    const streak = wrapper
      .find('.apl-auto-row')
      .findAll('td')
      .find((c) => c.attributes('data-label') === 'Série basse')
    expect(streak.text()).toBe('—')
  })

  it('shows the « aurait été suivie » badge when signals.would_auto', async () => {
    primeGet({ candidates: [candidate({ signals: { would_auto: true } })] })
    const wrapper = await mountIt()
    expect(wrapper.find('.apl-pill-auto').exists()).toBe(true)
    expect(wrapper.find('.apl-pill-auto').text()).toBe('Aurait été suivie')
  })

  it('Suivre posts accept then refreshes the candidates', async () => {
    primeGet()
    const wrapper = await mountIt()
    expect(getCalls('/api/admin/playlists/candidates')).toBe(1)

    const btn = wrapper
      .find('.apl-cand-row')
      .findAll('button')
      .find((b) => b.text() === 'Suivre')
    await btn.trigger('click')
    await flushPromises()

    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/candidates/11/accept')
    expect(getCalls('/api/admin/playlists/candidates')).toBe(2)
  })

  it('Écarter posts dismiss then refreshes candidates and dismissed', async () => {
    primeGet()
    const wrapper = await mountIt()

    const btn = wrapper
      .find('.apl-cand-row')
      .findAll('button')
      .find((b) => b.text() === 'Écarter')
    await btn.trigger('click')
    await flushPromises()

    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/candidates/11/dismiss')
    expect(getCalls('/api/admin/playlists/candidates')).toBe(2)
    expect(getCalls('/api/admin/playlists/dismissed')).toBe(2)
  })

  it('Retirer posts retire then refreshes auto and dismissed', async () => {
    primeGet()
    const wrapper = await mountIt()

    const btn = wrapper
      .find('.apl-auto-row')
      .findAll('button')
      .find((b) => b.text() === 'Retirer')
    await btn.trigger('click')
    await flushPromises()

    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/21/retire')
    expect(getCalls('/api/admin/playlists/auto')).toBe(2)
    expect(getCalls('/api/admin/playlists/dismissed')).toBe(2)
  })

  it('Réintégrer targets the candidate or the playlist endpoint by type', async () => {
    primeGet({
      dismissedCandidates: [candidate({ id: 12, title: 'Old Candidate' })],
      retired: [autoPlaylist({ id: 22, title: 'Retired One', watched: false })],
    })
    const wrapper = await mountIt()

    const rows = wrapper.findAll('.apl-dismissed-row')
    await rows[0].find('button').trigger('click')
    await flushPromises()
    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/candidates/12/reinstate')
    expect(getCalls('/api/admin/playlists/candidates')).toBe(2)

    await wrapper.findAll('.apl-dismissed-row')[1].find('button').trigger('click')
    await flushPromises()
    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/22/reinstate')
    expect(getCalls('/api/admin/playlists/auto')).toBe(2)
    expect(getCalls('/api/admin/playlists/dismissed')).toBe(3)
  })

  it('shows the API error inline when an action fails', async () => {
    primeGet()
    apiMock.post.mockRejectedValueOnce({ response: { data: { detail: 'Déjà acceptée' } } })
    const wrapper = await mountIt()

    const btn = wrapper
      .find('.apl-cand-row')
      .findAll('button')
      .find((b) => b.text() === 'Suivre')
    await btn.trigger('click')
    await flushPromises()

    expect(wrapper.find('.apl-cand-row .apl-err').text()).toContain('Déjà acceptée')
  })

  it('Lancer la découverte starts the task poll then refreshes the lists', async () => {
    vi.useFakeTimers()
    primeGet({ task: { status: 'done', result: { evaluated: 30, candidates_new: 4 } } })
    apiMock.post.mockResolvedValueOnce({ data: { status: 'queued', task_id: 'task-xyz' } })
    const wrapper = await mountIt()

    const btn = wrapper.findAll('button').find((b) => b.text() === 'Lancer la découverte')
    await btn.trigger('click')
    await flushPromises()

    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/discover')
    expect(wrapper.find('.apl-running').exists()).toBe(true)

    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()

    expect(apiMock.get).toHaveBeenCalledWith('/api/admin/tasks/task-xyz')
    expect(wrapper.find('.apl-running').exists()).toBe(false)
    expect(wrapper.find('.apl-result').text()).toContain('30')
    expect(getCalls('/api/admin/playlists/candidates')).toBe(2)
    expect(getCalls('/api/admin/playlists/auto')).toBe(2)
    expect(getCalls('/api/admin/playlists/dismissed')).toBe(2)
  })

  it('paginates the candidates with limit/offset', async () => {
    const many = Array.from({ length: 6 }, (_, i) => candidate({ id: 100 + i }))
    primeGet({ candidates: many, candTotal: 120 })
    const wrapper = await mountIt()

    // Repli : 5 lignes ; « Voir plus » déplie et expose le pager.
    expect(wrapper.findAll('.apl-cand-row')).toHaveLength(5)
    const more = wrapper.findAll('button').find((b) => b.text().includes('Voir plus'))
    await more.trigger('click')
    expect(wrapper.findAll('.apl-cand-row')).toHaveLength(6)

    const next = wrapper.findAll('button').find((b) => b.text() === 'Suivant')
    await next.trigger('click')
    await flushPromises()
    const last = apiMock.get.mock.calls.filter((c) => c[0] === '/api/admin/playlists/candidates')
    expect(last[last.length - 1][1]).toEqual({ params: { limit: 50, offset: 50 } })
  })
})
