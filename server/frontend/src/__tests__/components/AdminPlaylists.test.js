import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// AdminPlaylists (C15.0, D13-L5) talks to /api/admin/playlists/{candidates,manual,auto,
// dismissed}, POST /api/watchlist/ (add a manual playlist by URL),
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
  manual = [],
  manualTotal = manual.length,
  auto = [autoPlaylist()],
  autoTotal = auto.length,
  dismissedCandidates = [],
  retired = [],
  task = null,
} = {}) {
  apiMock.get.mockImplementation((url) => {
    if (url === '/api/admin/playlists/candidates')
      return Promise.resolve({ data: { total: candTotal, items: candidates } })
    if (url === '/api/admin/playlists/manual')
      return Promise.resolve({ data: { total: manualTotal, items: manual } })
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

// The .at-region whose title starts with `title` (count badge excluded).
function regionByTitle(wrapper, title) {
  return wrapper.findAll('.at-region').find(
    (r) =>
      r
        .find('.at-title')
        .text()
        .replace(/\s*\d[\d\s]*$/, '')
        .trim() === title,
  )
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

  it('renders the four blocks with their rows', async () => {
    primeGet({
      dismissedCandidates: [
        candidate({ id: 12, title: 'Old Candidate', decided_at: '2026-11-20T10:00:00Z' }),
      ],
      retired: [autoPlaylist({ id: 22, title: 'Retired One', watched: false, signals: null })],
    })
    const wrapper = await mountIt()

    const titles = wrapper.findAll('.at-title').map((t) => t.text())
    expect(titles.some((t) => t.startsWith('Candidates'))).toBe(true)
    expect(titles.some((t) => t.startsWith('Suivies manuellement'))).toBe(true)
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

  it('Retirer posts retire then refreshes manual, auto and dismissed', async () => {
    primeGet()
    const wrapper = await mountIt()

    const btn = wrapper
      .find('.apl-auto-row')
      .findAll('button')
      .find((b) => b.text() === 'Retirer')
    await btn.trigger('click')
    await flushPromises()

    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/21/retire')
    expect(getCalls('/api/admin/playlists/manual')).toBe(2)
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
    expect(getCalls('/api/admin/playlists/manual')).toBe(2)
    expect(getCalls('/api/admin/playlists/auto')).toBe(2)
    expect(getCalls('/api/admin/playlists/dismissed')).toBe(2)
  })

  // D13-L5 : plus de repli « Voir plus » — la page serveur entière est rendue et le
  // pager est visible d'emblée (remplace l'ancienne version qui dépliait d'abord).
  it('paginates the candidates with limit/offset, without any « Voir plus »', async () => {
    const many = Array.from({ length: 6 }, (_, i) => candidate({ id: 100 + i }))
    primeGet({ candidates: many, candTotal: 120 })
    const wrapper = await mountIt()

    expect(wrapper.findAll('.apl-cand-row')).toHaveLength(6)
    expect(wrapper.text()).not.toContain('Voir plus')
    expect(wrapper.text()).not.toContain('Voir moins')

    const next = regionByTitle(wrapper, 'Candidates')
      .findAll('button')
      .find((b) => b.text() === 'Suivant')
    await next.trigger('click')
    await flushPromises()
    const last = apiMock.get.mock.calls.filter((c) => c[0] === '/api/admin/playlists/candidates')
    expect(last[last.length - 1][1]).toEqual({ params: { limit: 50, offset: 50 } })
  })

  it('orders the sections: Candidates → Suivies manuellement → automatiquement → Écartées', async () => {
    primeGet()
    const wrapper = await mountIt()
    const titles = wrapper.findAll('.at-region .at-title').map((t) =>
      t
        .text()
        .replace(/\s*\d[\d\s]*$/, '')
        .trim(),
    )
    expect(titles).toEqual([
      'Candidates',
      'Suivies manuellement',
      'Suivies automatiquement',
      'Écartées',
    ])
  })

  describe('Suivies manuellement', () => {
    function addInput(wrapper) {
      return wrapper.find('.apl-manual input')
    }
    function addButton(wrapper) {
      return wrapper
        .find('.apl-manual')
        .findAll('button')
        .find((b) => b.text() === 'Ajouter une playlist')
    }

    it('lists the manual playlists paginated server-side, sources without URL not clickable', async () => {
      const many = Array.from({ length: 3 }, (_, i) =>
        autoPlaylist({ id: 300 + i, origin: 'manual', title: `Manual ${i}`, signals: null }),
      )
      many[0].source = 'beatport'
      primeGet({ manual: many, manualTotal: 75 })
      const wrapper = await mountIt()

      const rows = wrapper.findAll('.apl-manual-row')
      expect(rows).toHaveLength(3)
      expect(rows[0].find('.at-source').text()).toBe('Beatport')
      expect(rows[0].find('a').exists()).toBe(false)
      expect(rows[1].text()).toContain('Manual 1')
      // Colonnes : Titres (track_count) + Dernier crawl, plus de Fraîcheur ni Série basse.
      const region = regionByTitle(wrapper, 'Suivies manuellement')
      expect(region.findAll('thead th').map((th) => th.text())).toEqual([
        'Playlist',
        'Titres',
        'Dernier crawl',
        '',
      ])
      const labels = rows[1].findAll('td').map((c) => c.attributes('data-label'))
      expect(labels).not.toContain('Fraîcheur')
      expect(labels).not.toContain('Série basse')
      const tracks = rows[1].findAll('td').find((c) => c.attributes('data-label') === 'Titres')
      expect(tracks.text()).toBe('50')

      expect(region.find('.at-pager-count').text()).toBe('1 / 2')
      await region
        .findAll('button')
        .find((b) => b.text() === 'Suivant')
        .trigger('click')
      await flushPromises()
      const calls = apiMock.get.mock.calls.filter((c) => c[0] === '/api/admin/playlists/manual')
      expect(calls[0][1]).toEqual({ params: { limit: 50, offset: 0 } })
      expect(calls[calls.length - 1][1]).toEqual({ params: { limit: 50, offset: 50 } })
    })

    it('shows « — » for a manual playlist without track_count', async () => {
      primeGet({
        manual: [autoPlaylist({ id: 40, origin: 'manual', track_count: null, signals: null })],
      })
      const wrapper = await mountIt()
      const cell = wrapper
        .find('.apl-manual-row')
        .findAll('td')
        .find((c) => c.attributes('data-label') === 'Titres')
      expect(cell.text()).toBe('—')
    })

    it('Retirer on a manual playlist posts retire then refreshes manual, auto and dismissed', async () => {
      primeGet({ manual: [autoPlaylist({ id: 31, origin: 'manual', title: 'Mine' })] })
      const wrapper = await mountIt()

      await wrapper
        .find('.apl-manual-row')
        .findAll('button')
        .find((b) => b.text() === 'Retirer')
        .trigger('click')
      await flushPromises()

      expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/31/retire')
      expect(getCalls('/api/admin/playlists/manual')).toBe(2)
      expect(getCalls('/api/admin/playlists/auto')).toBe(2)
      expect(getCalls('/api/admin/playlists/dismissed')).toBe(2)
    })

    it('adds a playlist by URL — POST /api/watchlist/ {external_id, source} then reloads', async () => {
      primeGet()
      const wrapper = await mountIt()

      await addInput(wrapper).setValue('https://www.deezer.com/fr/playlist/1234567')
      await addButton(wrapper).trigger('click')
      await flushPromises()

      expect(apiMock.post).toHaveBeenCalledWith('/api/watchlist/', {
        external_id: '1234567',
        source: 'deezer',
      })
      expect(getCalls('/api/admin/playlists/manual')).toBe(2)
      expect(addInput(wrapper).element.value).toBe('')
      expect(wrapper.find('.apl-add-err').exists()).toBe(false)
    })

    it('parses a Tidal URL', async () => {
      primeGet()
      const wrapper = await mountIt()
      await addInput(wrapper).setValue(
        'https://tidal.com/browse/playlist/0a1b2c3d-1111-2222-3333-444455556666',
      )
      await addButton(wrapper).trigger('click')
      await flushPromises()
      expect(apiMock.post).toHaveBeenCalledWith('/api/watchlist/', {
        external_id: '0a1b2c3d-1111-2222-3333-444455556666',
        source: 'tidal',
      })
    })

    it('shows « Playlist déjà suivie » on a 409', async () => {
      primeGet()
      apiMock.post.mockRejectedValueOnce({
        response: { status: 409, data: { detail: 'Playlist already watched' } },
      })
      const wrapper = await mountIt()

      await addInput(wrapper).setValue('https://www.deezer.com/playlist/42')
      await addButton(wrapper).trigger('click')
      await flushPromises()

      expect(wrapper.find('.apl-add-err').text()).toContain('Playlist déjà suivie')
      expect(getCalls('/api/admin/playlists/manual')).toBe(1)
      expect(addInput(wrapper).element.value).toBe('https://www.deezer.com/playlist/42')
    })

    it('shows the API detail on any other error', async () => {
      primeGet()
      apiMock.post.mockRejectedValueOnce({
        response: { status: 422, data: { detail: 'source invalide' } },
      })
      const wrapper = await mountIt()

      await addInput(wrapper).setValue('https://www.deezer.com/playlist/42')
      await addButton(wrapper).trigger('click')
      await flushPromises()

      expect(wrapper.find('.apl-add-err').text()).toContain('source invalide')
    })

    it('rejects an unrecognised URL without calling the API', async () => {
      primeGet()
      const wrapper = await mountIt()

      await addInput(wrapper).setValue('https://example.com/whatever')
      await addButton(wrapper).trigger('click')
      await flushPromises()

      expect(apiMock.post).not.toHaveBeenCalled()
      expect(wrapper.find('.apl-add-err').text()).toContain('URL non reconnue')
    })
  })

  it('paginates the Écartées client-side (10 per page, no extra API call)', async () => {
    const dismissedCandidates = Array.from({ length: 7 }, (_, i) =>
      candidate({ id: 500 + i, title: `Cand ${i}` }),
    )
    const retired = Array.from({ length: 6 }, (_, i) =>
      autoPlaylist({ id: 600 + i, title: `Ret ${i}`, watched: false }),
    )
    primeGet({ dismissedCandidates, retired })
    const wrapper = await mountIt()

    const region = regionByTitle(wrapper, 'Écartées')
    expect(region.findAll('.apl-dismissed-row')).toHaveLength(10)
    expect(region.find('.at-pager-count').text()).toBe('1 / 2')

    apiMock.get.mockClear()
    await region
      .findAll('button')
      .find((b) => b.text() === 'Suivant')
      .trigger('click')
    await flushPromises()

    expect(region.findAll('.apl-dismissed-row')).toHaveLength(3)
    expect(region.text()).toContain('Ret 5')
    expect(region.find('.at-pager-count').text()).toBe('2 / 2')
    expect(apiMock.get).not.toHaveBeenCalled()
  })

  it('puts the discovery in the « Jobs manuels » panel, closed by default and opened while running', async () => {
    primeGet()
    apiMock.post.mockResolvedValueOnce({ data: { status: 'queued', task_id: 'task-1' } })
    const wrapper = await mountIt()

    const panel = wrapper.find('details.ajp')
    expect(panel.exists()).toBe(true)
    expect(panel.find('.ajp-title').text()).toContain('Jobs manuels')
    // Un seul job → pas de badge de compteur.
    expect(panel.find('.ajp-count').exists()).toBe(false)
    expect(panel.text()).toContain('Découverte des playlists')
    expect(panel.element.open).toBe(false)
    // Le panneau est le dernier bloc du composant (après les régions).
    expect(wrapper.find('.apl-wrap').element.lastElementChild).toBe(panel.element)

    await panel
      .findAll('button')
      .find((b) => b.text() === 'Lancer la découverte')
      .trigger('click')
    await flushPromises()

    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/discover')
    expect(panel.element.open).toBe(true)
  })
})
