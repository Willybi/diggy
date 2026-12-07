import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const { apiMock } = vi.hoisted(() => ({
  apiMock: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
}))

vi.mock('../../utils/api.js', () => ({ default: apiMock }))
vi.mock('../../composables/useTaskPoll.js', () => ({
  useTaskPoll: () => ({ start: vi.fn() }),
}))

import AdminArtists from '../../components/admin/AdminArtists.vue'

// D13-L2: « Sync artistes » removed (endpoint gone in L1) and « Artworks
// playlists » moved to AdminMaintenance; the 2 remaining jobs live in a folded
// AdminJobsPanel placed AFTER the « Lier un artiste à Deezer » section.
describe('AdminArtists jobs panel', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
    apiMock.post.mockReset()
    apiMock.get.mockResolvedValue({
      data: { items: [], total: 0, active_count: 0, dormant_count: 0 },
    })
  })

  async function mountArtists() {
    const wrapper = mount(AdminArtists, {
      global: { stubs: { ArtistSegmentSplitter: true } },
    })
    await flushPromises()
    return wrapper
  }

  it('keeps only the Deezer link and artist artworks jobs', async () => {
    const wrapper = await mountArtists()
    const titles = wrapper.findAll('.aj-job-title').map((t) => t.text())
    expect(titles).toEqual(['Liaison Deezer (artistes)', 'Artworks artistes'])
    expect(wrapper.text()).not.toContain('Sync artistes')
    expect(wrapper.text()).not.toContain('Artworks playlists')
  })

  it('derives the panel count from the jobs and starts folded', async () => {
    const wrapper = await mountArtists()
    expect(wrapper.find('.ajp-count').text()).toBe('2')
    expect(wrapper.find('details.ajp').element.open).toBe(false)
  })

  it('places the jobs panel after the manual Deezer link section', async () => {
    const wrapper = await mountArtists()
    const html = wrapper.html()
    expect(html.indexOf('Lier un artiste à Deezer')).toBeLessThan(html.indexOf('class="ajp'))
  })

  it('never calls the removed sync / playlist artworks endpoints', async () => {
    const wrapper = await mountArtists()
    for (const btn of wrapper.findAll('.aj-action .btn')) {
      await btn.trigger('click')
    }
    await flushPromises()
    const urls = apiMock.post.mock.calls.map(([url]) => url)
    expect(urls).toEqual(['/api/admin/artists/link-deezer', '/api/admin/artists/fetch-artworks'])
  })
})
