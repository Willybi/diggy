import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const { apiMock } = vi.hoisted(() => ({ apiMock: { get: vi.fn() } }))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))

import AdminCrawl from '../../components/admin/AdminCrawl.vue'

// E3 L4 — a run can now finish « degraded » (finished without an exception but
// mostly failing): warn pill, « Dégradé » label, its reason shown like an error.

const page = (items) => ({ data: { items, total: items.length, page: 1, per_page: 20 } })

const degradedLog = {
  id: 2,
  task_type: 'enrich_beatport',
  target_label: null,
  source: 'beatport',
  status: 'degraded',
  started_at: '2026-12-03T06:00:00Z',
  duration_ms: 3000000,
  stats: { total: 550, enriched: 0, errors: 550 },
  error_message: '550/550 entries failed',
}
const successLog = {
  id: 1,
  task_type: 'enrich_catalog',
  target_label: null,
  source: 'deezer',
  status: 'success',
  started_at: '2026-12-03T05:00:00Z',
  duration_ms: 4000,
  stats: { total: 10, enriched: 8 },
  error_message: null,
}

describe('AdminCrawl', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
  })

  it('renders a degraded run with a warn pill, a French label and its reason', async () => {
    apiMock.get.mockResolvedValue(page([degradedLog, successLog]))
    const wrapper = mount(AdminCrawl)
    await flushPromises()

    const rows = wrapper.findAll('.at-table tbody tr')
    expect(rows).toHaveLength(2)
    const pill = rows[0].find('.at-pill')
    expect(pill.classes()).toContain('at-pill--warn')
    expect(pill.text()).toBe('Dégradé')
    expect(rows[0].find('.at-err-msg').text()).toBe('550/550 entries failed')
    // A success run keeps its ok pill and raw label.
    expect(rows[1].find('.at-pill').classes()).toContain('at-pill--ok')
    expect(rows[1].find('.at-pill').text()).toBe('success')
  })

  it('offers a Degraded status filter that queries status=degraded', async () => {
    apiMock.get.mockResolvedValue(page([degradedLog]))
    const wrapper = mount(AdminCrawl)
    await flushPromises()

    const btn = wrapper.findAll('.at-seg-b').find((b) => b.text() === 'Degraded')
    expect(btn).toBeTruthy()
    await btn.trigger('click')
    await flushPromises()

    const [url, opts] = apiMock.get.mock.calls.at(-1)
    expect(url).toBe('/api/admin/crawl-logs')
    expect(opts.params).toEqual({ page: 1, per_page: 20, status: 'degraded' })
    expect(btn.classes()).toContain('active')
  })
})
