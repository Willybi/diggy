import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const { apiMock, pollOpts } = vi.hoisted(() => ({
  apiMock: { post: vi.fn() },
  pollOpts: { value: null },
}))

vi.mock('../../utils/api.js', () => ({ default: apiMock }))
vi.mock('../../composables/useTaskPoll.js', () => ({
  useTaskPoll: (_urlFn, opts) => {
    pollOpts.value = opts
    return { start: vi.fn() }
  },
}))

import AdminMaintenance from '../../components/admin/AdminMaintenance.vue'

// Successor of AdminEnrichmentActions (D13-L2): backfill multi-artistes kept,
// Beatport reset removed, « Artworks playlists » moved in from AdminArtists.
function jobButton(wrapper, label) {
  return wrapper.findAll('.aj-action .btn').find((b) => b.text() === label)
}

describe('AdminMaintenance', () => {
  beforeEach(() => {
    apiMock.post.mockReset()
    pollOpts.value = null
  })

  it('lists exactly 2 jobs inside a jobs panel with a derived count', () => {
    const wrapper = mount(AdminMaintenance)
    expect(wrapper.find('details.ajp').exists()).toBe(true)
    const titles = wrapper.findAll('.aj-job-title').map((t) => t.text())
    expect(titles).toEqual(['Backfill multi-artistes', 'Artworks playlists'])
    expect(wrapper.find('.ajp-count').text()).toBe('2')
  })

  it('no longer offers the Beatport reset', () => {
    const wrapper = mount(AdminMaintenance)
    expect(wrapper.find('.btn--danger').exists()).toBe(false)
    expect(wrapper.find('.aj-confirm').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Réinitialiser')
  })

  it('starts the backfill job on click and renders its result', async () => {
    apiMock.post.mockResolvedValue({ data: { task_id: 'xyz' } })
    const wrapper = mount(AdminMaintenance)

    await jobButton(wrapper, 'Lancer le backfill').trigger('click')
    await flushPromises()
    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/artists/backfill-multi-artists')

    pollOpts.value.onData(
      { status: 'done', result: { enriched: 3, errors: 0, total: 10 } },
      { stop: vi.fn() },
    )
    await flushPromises()
    const result = wrapper.find('.aj-result')
    expect(result.text()).toContain('3')
    expect(result.text()).toContain('enrichis')
  })

  it('runs the synchronous playlist artworks job and renders its result', async () => {
    apiMock.post.mockResolvedValue({ data: { fetched: 4, total: 5, failed: 1 } })
    const wrapper = mount(AdminMaintenance)

    await jobButton(wrapper, 'Fetch artworks playlists').trigger('click')
    await flushPromises()

    expect(apiMock.post).toHaveBeenCalledWith('/api/admin/playlists/fetch-artworks')
    const result = wrapper.find('.aj-result')
    expect(result.text()).toContain('importés')
    expect(result.text()).toContain('échoués')
  })

  // D13-L6 : seul contenu du sous-onglet Système › Maintenance → ouvert au montage
  // (remplace « ouvert seulement pendant un job » : le bouton de lancement est dans
  // le panneau, un job ne démarre donc que panneau ouvert).
  it('is open at mount and stays collapsible by the user', async () => {
    const wrapper = mount(AdminMaintenance)
    const details = wrapper.find('details')
    expect(details.element.open).toBe(true)

    details.element.open = false
    await details.trigger('toggle')
    expect(wrapper.find('details').element.open).toBe(false)
  })
})
