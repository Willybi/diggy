import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const { apiMock } = vi.hoisted(() => ({ apiMock: { get: vi.fn(), post: vi.fn() } }))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))

import AdminFlags from '../../components/admin/AdminFlags.vue'

// D13-L4 — the flag status filter and pills are labelled in French (display only):
// the value sent to the API stays pending / validated / skipped.

const flag = (over = {}) => ({
  id: 7,
  raw_artist_string: 'Foo & Bar',
  reason: 'separator',
  tokens: [],
  status: 'pending',
  ...over,
})

const flagsResponse = (items) => ({ data: { items, total: items.length } })

describe('AdminFlags — French status labels', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
    apiMock.post.mockReset()
    apiMock.get.mockResolvedValue(flagsResponse([flag()]))
  })

  it('labels the filter buttons in French', async () => {
    const wrapper = mount(AdminFlags, { global: { stubs: { ArtistSegmentSplitter: true } } })
    await flushPromises()

    const labels = wrapper.findAll('.at-seg-b').map((b) => b.text())
    expect(labels).toEqual(['En attente', 'Validés', 'Ignorés'])
  })

  it.each([
    ['Validés', 'validated'],
    ['Ignorés', 'skipped'],
  ])('filter « %s » still sends status=%s', async (label, value) => {
    const wrapper = mount(AdminFlags, { global: { stubs: { ArtistSegmentSplitter: true } } })
    await flushPromises()

    await wrapper
      .findAll('.at-seg-b')
      .find((b) => b.text() === label)
      .trigger('click')
    await flushPromises()

    const [url, opts] = apiMock.get.mock.calls.at(-1)
    expect(url).toBe('/api/admin/artists/flags')
    expect(opts.params.status).toBe(value)
  })

  it('labels a row pill in the singular', async () => {
    apiMock.get.mockResolvedValue(flagsResponse([flag({ status: 'validated' })]))
    const wrapper = mount(AdminFlags, { global: { stubs: { ArtistSegmentSplitter: true } } })
    await flushPromises()

    const pill = wrapper.findAll('.at-table .at-pill').at(-1)
    expect(pill.text()).toBe('Validé')
    expect(pill.classes()).toContain('at-pill--ok')
  })

  it('words the empty state in French', async () => {
    apiMock.get.mockResolvedValue(flagsResponse([]))
    const wrapper = mount(AdminFlags, { global: { stubs: { ArtistSegmentSplitter: true } } })
    await flushPromises()

    await wrapper
      .findAll('.at-seg-b')
      .find((b) => b.text() === 'Ignorés')
      .trigger('click')
    await flushPromises()
    expect(wrapper.find('.at-empty').text()).toBe('Aucun flag ignoré.')
  })
})
