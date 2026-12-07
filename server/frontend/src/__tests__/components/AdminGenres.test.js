import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const { apiGet, apiPost, pollOpts, pollStart } = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  pollOpts: { value: null },
  pollStart: vi.fn(),
}))

vi.mock('../../utils/api.js', () => ({
  default: { get: apiGet, post: apiPost },
}))
vi.mock('../../composables/useTaskPoll.js', () => ({
  useTaskPoll: (urlFn, opts) => {
    pollOpts.value = { ...opts, urlFn }
    return { start: pollStart }
  },
}))

// Default filter mounts in "unmapped" mode (mappingShowUnmapped = true).
// Main fetch (limit 200, unmapped) → 12 unmapped rows out of 40 total.
function mappingsResponder(url, config) {
  if (url !== '/api/taxonomy/mappings') return Promise.resolve({ data: {} })
  const p = config?.params || {}
  if (p.unmapped && p.limit === 200) {
    return Promise.resolve({ data: { items: [{ id: 1 }], total: 12 } })
  }
  if (p.limit === 1 && !p.unmapped) {
    return Promise.resolve({ data: { total: 40 } }) // grand-total complement
  }
  if (p.limit === 1 && p.unmapped) {
    return Promise.resolve({ data: { total: 12 } })
  }
  return Promise.resolve({ data: { items: [], total: 0 } })
}

describe('AdminGenres mapping stats', () => {
  beforeEach(() => {
    apiGet.mockReset()
    apiGet.mockImplementation(mappingsResponder)
  })

  it('issues only 2 mappings calls on mount (main fetch derives one stat)', async () => {
    const { default: AdminGenres } = await import('../../components/admin/AdminGenres.vue')
    mount(AdminGenres)
    await flushPromises()

    const mappingCalls = apiGet.mock.calls.filter(([url]) => url === '/api/taxonomy/mappings')
    expect(mappingCalls.length).toBe(2)
  })

  it('still renders the correct unmapped / total badge', async () => {
    const { default: AdminGenres } = await import('../../components/admin/AdminGenres.vue')
    const wrapper = mount(AdminGenres)
    await flushPromises()

    // D11 reskin: the mappings badge moved to the shared archétype-B socle class
    // `.at-count` (was the ad-hoc `.flag-count`). Same content, renamed class.
    expect(wrapper.find('.at-count').text()).toContain('12 / 40')
  })
})

// D13-L2: the « Reclassifier tous les genres » job is gone; a jobs panel at the
// end of the tab hosts « Classer les titres sans genre » (auto-classify + poll).
describe('AdminGenres auto-classify job', () => {
  let unclassified

  beforeEach(() => {
    unclassified = 42
    apiGet.mockReset()
    apiPost.mockReset()
    pollStart.mockReset()
    pollOpts.value = null
    apiGet.mockImplementation((url, config) => {
      if (url === '/api/admin/genres/unclassified-count') {
        return Promise.resolve({ data: { count: unclassified } })
      }
      return mappingsResponder(url, config)
    })
  })

  async function mountGenres() {
    const { default: AdminGenres } = await import('../../components/admin/AdminGenres.vue')
    const wrapper = mount(AdminGenres)
    await flushPromises()
    return wrapper
  }

  function countCalls() {
    return apiGet.mock.calls.filter(([url]) => url === '/api/admin/genres/unclassified-count')
  }

  it('no longer renders the reclassify job', async () => {
    const wrapper = await mountGenres()
    expect(wrapper.text()).not.toContain('Reclassifier')
    expect(wrapper.text()).not.toContain('Planifier')
    expect(wrapper.find('input[type="datetime-local"]').exists()).toBe(false)
  })

  it('renders the mappings first and the jobs panel last', async () => {
    const wrapper = await mountGenres()
    const html = wrapper.html()
    expect(html.indexOf('Mappings genres')).toBeLessThan(html.indexOf('ajp'))
    expect(wrapper.find('details.ajp').element.open).toBe(false)
  })

  it('shows the number of tracks without a genre', async () => {
    const wrapper = await mountGenres()
    expect(countCalls()).toHaveLength(1)
    expect(wrapper.find('.aj-job-desc').text()).toContain('42')
    expect(wrapper.find('.aj-job-desc').text()).toContain('titres sans genre')
  })

  it('launches auto-classify, polls the task, renders the result and reloads the count', async () => {
    apiPost.mockResolvedValue({ data: { status: 'queued', task_id: 'abc' } })
    const wrapper = await mountGenres()

    await wrapper.find('.aj-action .btn').trigger('click')
    await flushPromises()

    expect(apiPost).toHaveBeenCalledWith('/api/admin/genres/auto-classify')
    expect(pollStart).toHaveBeenCalledWith('abc')
    expect(pollOpts.value.urlFn('abc')).toBe('/api/admin/tasks/abc')
    expect(wrapper.find('.aj-running').exists()).toBe(true)
    expect(wrapper.find('details.ajp').element.open).toBe(true)

    unclassified = 30
    pollOpts.value.onData(
      {
        status: 'done',
        result: { enriched: 12, not_found: 5, errors: 0, merged: 0, total: 17, skipped: 0 },
      },
      { stop: vi.fn() },
    )
    await flushPromises()

    expect(wrapper.find('.aj-running').exists()).toBe(false)
    const result = wrapper.find('.aj-result')
    expect(result.text()).toContain('12')
    expect(result.text()).toContain('enrichis')
    expect(countCalls()).toHaveLength(2)
    expect(wrapper.find('.aj-job-desc').text()).toContain('30')
  })

  it('shows « Déjà en cours » when the drain skipped (lock held)', async () => {
    apiPost.mockResolvedValue({ data: { status: 'queued', task_id: 'abc' } })
    const wrapper = await mountGenres()
    await wrapper.find('.aj-action .btn').trigger('click')
    await flushPromises()

    pollOpts.value.onData(
      { status: 'done', result: { skipped: 'already_running', holder: 'x' } },
      { stop: vi.fn() },
    )
    await flushPromises()
    expect(wrapper.find('.aj-skip').exists()).toBe(true)
  })

  it('renders a failure when the task errors', async () => {
    apiPost.mockResolvedValue({ data: { status: 'queued', task_id: 'abc' } })
    const wrapper = await mountGenres()
    await wrapper.find('.aj-action .btn').trigger('click')
    await flushPromises()

    pollOpts.value.onData({ status: 'error', error: 'boom' }, { stop: vi.fn() })
    await flushPromises()
    expect(wrapper.find('.aj-fail').text()).toContain('boom')
  })
})
