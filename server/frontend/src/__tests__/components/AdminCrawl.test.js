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

  it('has no « Journaux » eyebrow nor top seam (own Système › Journaux sub-tab)', async () => {
    apiMock.get.mockResolvedValue(page([successLog]))
    const wrapper = mount(AdminCrawl)
    await flushPromises()
    expect(wrapper.find('.cr-seam').exists()).toBe(false)
    expect(wrapper.find('.cr-eyebrow').exists()).toBe(false)
    expect(wrapper.find('.cr-fresh').text()).toMatch(/^Rafraîchi à \d{2}:\d{2}$/)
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
    // A success run keeps its ok pill, now with its French label (D13-L4).
    expect(rows[1].find('.at-pill').classes()).toContain('at-pill--ok')
    expect(rows[1].find('.at-pill').text()).toBe('Réussi')
  })

  it('offers a Dégradé status filter that queries status=degraded', async () => {
    apiMock.get.mockResolvedValue(page([degradedLog]))
    const wrapper = mount(AdminCrawl)
    await flushPromises()

    const btn = wrapper.findAll('.at-seg-b').find((b) => b.text() === 'Dégradé')
    expect(btn).toBeTruthy()
    await btn.trigger('click')
    await flushPromises()

    const [url, opts] = apiMock.get.mock.calls.at(-1)
    expect(url).toBe('/api/admin/crawl-logs')
    expect(opts.params).toEqual({ page: 1, per_page: 20, status: 'degraded' })
    expect(btn.classes()).toContain('active')
  })

  // D13-L4 — status labels are French (display only); the API value is unchanged.
  it.each([
    ['Réussi', 'success'],
    ['Erreur', 'error'],
    ['Dégradé', 'degraded'],
    ['En cours', 'running'],
  ])('filter « %s » sends status=%s', async (label, value) => {
    apiMock.get.mockResolvedValue(page([]))
    const wrapper = mount(AdminCrawl)
    await flushPromises()

    const labels = wrapper.findAll('.at-seg-b').map((b) => b.text())
    expect(labels).toEqual(['Tous', 'Réussi', 'Erreur', 'Dégradé', 'En cours'])
    await wrapper
      .findAll('.at-seg-b')
      .find((b) => b.text() === label)
      .trigger('click')
    await flushPromises()
    expect(apiMock.get.mock.calls.at(-1)[1].params.status).toBe(value)
  })

  it('labels error and running pills in French', async () => {
    apiMock.get.mockResolvedValue(
      page([
        { ...successLog, id: 3, status: 'error' },
        { ...successLog, id: 4, status: 'running' },
      ]),
    )
    const wrapper = mount(AdminCrawl)
    await flushPromises()
    const pills = wrapper.findAll('.at-table .at-pill').map((p) => p.text())
    expect(pills).toEqual(['Erreur', 'En cours'])
  })

  // C16 L12 — les 2 tâches du genre canonique ont un libellé FR dans le filtre.
  it('lists the C16 genre tasks with French labels in the type filter', async () => {
    apiMock.get.mockResolvedValue(page([]))
    const wrapper = mount(AdminCrawl)
    await flushPromises()

    const options = wrapper.findAll('.cr-select option')
    const byValue = Object.fromEntries(options.map((o) => [o.attributes('value'), o.text()]))
    expect(byValue.classify_genres).toBe('Classement des genres')
    expect(byValue.genre_families).toBe('Familles de genres')

    await wrapper.find('.cr-select').setValue('classify_genres')
    await flushPromises()
    expect(apiMock.get.mock.calls.at(-1)[1].params.task_type).toBe('classify_genres')
  })

  it('falls back to the French task label when a log has no target', async () => {
    apiMock.get.mockResolvedValue(
      page([{ ...successLog, id: 5, task_type: 'genre_families', source: null }]),
    )
    const wrapper = mount(AdminCrawl)
    await flushPromises()
    expect(wrapper.find('.at-table .at-id').text()).toBe('Familles de genres')
  })
})
