import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// C16 L12 — admin canonical-genre tools of Track Detail (D3 / D8).
const { apiMock } = vi.hoisted(() => ({
  apiMock: { get: vi.fn(), patch: vi.fn(), delete: vi.fn(), post: vi.fn() },
}))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))

import TrackGenreAdmin from '../../components/TrackGenreAdmin.vue'
import { resetGenreTaxonomy } from '../../composables/useGenreTaxonomy.js'

const TAXONOMY = {
  families: [
    { key: 'house', label: 'House', genre_count: 1 },
    { key: 'techno', label: 'Techno', genre_count: 1 },
    { key: 'other', label: 'Autre', genre_count: 0 },
  ],
  genres: [
    {
      id: 12,
      name: 'Tech House',
      family: 'house',
      sub_genres: [{ id: 13, name: 'Minimal Tech' }],
    },
    { id: 20, name: 'Techno (Raw)', family: 'techno', sub_genres: [] },
  ],
}

function makeTrack(overrides = {}) {
  return {
    id: 1,
    genre: null,
    sub_genre: null,
    genre_family: null,
    genre_detail: null,
    genre_source: null,
    genre_confidence: null,
    genre_forced: false,
    ai_flagged_at: null,
    ...overrides,
  }
}

function block(overrides = {}) {
  return {
    catalog_id: 1,
    genre: null,
    sub_genre: null,
    genre_family: null,
    genre_detail: null,
    genre_source: null,
    genre_confidence: null,
    genre_forced: false,
    ai_flagged_at: null,
    ...overrides,
  }
}

async function mountEditor(track, { taxonomyFails = false } = {}) {
  apiMock.get.mockImplementation((url) => {
    if (url === '/api/genres/taxonomy') {
      return taxonomyFails ? Promise.reject(new Error('down')) : Promise.resolve({ data: TAXONOMY })
    }
    return Promise.resolve({ data: {} })
  })
  const wrapper = mount(TrackGenreAdmin, { props: { track } })
  await flushPromises()
  return wrapper
}

function httpError(status, detail) {
  const e = new Error(`HTTP ${status}`)
  e.response = { status, data: { detail } }
  return e
}

describe('TrackGenreAdmin', () => {
  beforeEach(() => {
    resetGenreTaxonomy()
    apiMock.get.mockReset()
    apiMock.patch.mockReset()
    apiMock.delete.mockReset()
    apiMock.post.mockReset()
  })

  it('reads source, model confidence, forced and AI-flag state', async () => {
    const w = await mountEditor(
      makeTrack({
        genre_family: 'house',
        genre: { id: 12, name: 'Tech House' },
        genre_source: 'model',
        genre_confidence: 0.87,
        genre_forced: true,
        ai_flagged_at: '2026-12-10T10:00:00Z',
      }),
    )
    const read = w.find('.tga-read').text()
    expect(read).toContain('Modèle (estimé)')
    expect(read).toContain('confiance 0,87')
    expect(w.find('[data-test="genre-forced"]').exists()).toBe(true)
    expect(w.find('[data-test="ai-flag-state"]').text()).toBe('Signalé IA le 10/12/2026')
    expect(w.find('[data-test="ai-flag"]').text()).toBe('Retirer le signalement')
  })

  it('prefills the editor from the current genre', async () => {
    const w = await mountEditor(
      makeTrack({
        genre_family: 'house',
        genre: { id: 12, name: 'Tech House' },
        sub_genre: { id: 13, name: 'Minimal Tech' },
        genre_source: 'admin',
      }),
    )
    expect(w.find('[data-test="family-select"]').element.value).toBe('house')
    expect(w.find('[data-test="genre-select"]').element.value).toBe('12')
    expect(w.find('[data-test="sub-genre-select"]').element.value).toBe('13')
  })

  it('sends genre + sub-genre without force, then emits the fresh block', async () => {
    const fresh = block({
      genre_family: 'house',
      genre: { id: 12, name: 'Tech House' },
      sub_genre: { id: 13, name: 'Minimal Tech' },
      genre_source: 'admin',
    })
    apiMock.patch.mockResolvedValue({ data: fresh })
    const w = await mountEditor(makeTrack())

    expect(w.find('[data-test="genre-save"]').attributes('disabled')).toBeDefined()
    await w.find('[data-test="family-select"]').setValue('house')
    await w.find('[data-test="genre-select"]').setValue(12)
    await w.find('[data-test="sub-genre-select"]').setValue(13)
    await w.find('[data-test="genre-save"]').trigger('click')
    await flushPromises()

    expect(apiMock.patch).toHaveBeenCalledWith('/api/admin/catalog/1/genre', {
      genre_id: 12,
      sub_genre_id: 13,
    })
    expect(w.emitted('updated')[0][0]).toEqual(fresh)
    expect(w.find('[data-test="genre-result"]').text()).toBe('Genre enregistré')
  })

  it('sends « Autre » + free detail (no genre select shown)', async () => {
    apiMock.patch.mockResolvedValue({ data: block({ genre_family: 'other' }) })
    const w = await mountEditor(makeTrack())

    await w.find('[data-test="family-select"]').setValue('other')
    expect(w.find('[data-test="genre-select"]').exists()).toBe(false)
    await w.find('[data-test="detail-input"]').setValue('  Jazz ')
    await w.find('[data-test="genre-save"]').trigger('click')
    await flushPromises()

    expect(apiMock.patch).toHaveBeenCalledWith('/api/admin/catalog/1/genre', {
      family: 'other',
      detail: 'Jazz',
    })
  })

  it('shows « forcer » only on a Beatport genre', async () => {
    for (const source of [null, 'model', 'admin']) {
      resetGenreTaxonomy()
      const w = await mountEditor(makeTrack({ genre_source: source }))
      expect(w.find('[data-test="force-checkbox"]').exists()).toBe(false)
    }
    resetGenreTaxonomy()
    const w = await mountEditor(
      makeTrack({ genre_source: 'beatport', genre_family: 'techno', genre: { id: 20, name: 'x' } }),
    )
    expect(w.find('[data-test="force-checkbox"]').exists()).toBe(true)
  })

  it('sends force only when the box is checked', async () => {
    apiMock.patch.mockResolvedValue({ data: block() })
    const w = await mountEditor(
      makeTrack({ genre_source: 'beatport', genre_family: 'techno', genre: { id: 20, name: 'x' } }),
    )
    await w.find('[data-test="family-select"]').setValue('house')
    await w.find('[data-test="genre-select"]').setValue(12)

    await w.find('[data-test="genre-save"]').trigger('click')
    await flushPromises()
    expect(apiMock.patch.mock.calls.at(-1)[1]).toEqual({ genre_id: 12, sub_genre_id: null })

    await w.find('[data-test="force-checkbox"]').setValue(true)
    await w.find('[data-test="genre-save"]').trigger('click')
    await flushPromises()
    expect(apiMock.patch.mock.calls.at(-1)[1]).toEqual({
      genre_id: 12,
      sub_genre_id: null,
      force: true,
    })
  })

  it('shows the 409 conflict in plain French and emits nothing', async () => {
    apiMock.patch.mockRejectedValue(
      httpError(409, 'Ce titre a un genre Beatport : cochez « forcer » pour le remplacer'),
    )
    const w = await mountEditor(
      makeTrack({ genre_source: 'beatport', genre_family: 'techno', genre: { id: 20, name: 'x' } }),
    )
    await w.find('[data-test="genre-save"]').trigger('click')
    await flushPromises()

    const res = w.find('[data-test="genre-result"]')
    expect(res.text()).toContain('cochez « forcer »')
    expect(res.classes()).toContain('err')
    expect(w.emitted('updated')).toBeUndefined()
  })

  it('shows a 400 with the API message, or a French fallback', async () => {
    apiMock.patch.mockRejectedValueOnce(
      httpError(400, "Ce sous-genre n'appartient pas au genre choisi"),
    )
    const w = await mountEditor(makeTrack({ genre_family: 'house', genre: { id: 12, name: 'x' } }))
    await w.find('[data-test="genre-save"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="genre-result"]').text()).toBe(
      "Ce sous-genre n'appartient pas au genre choisi",
    )

    apiMock.patch.mockRejectedValueOnce(httpError(400, [{ msg: 'x' }]))
    await w.find('[data-test="genre-save"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-test="genre-result"]').text()).toBe('Choix de genre invalide.')
  })

  it('« Annuler ma correction » only on an admin genre, sends DELETE', async () => {
    const plain = await mountEditor(makeTrack({ genre_source: 'model', genre_family: 'house' }))
    expect(plain.find('[data-test="genre-clear"]').exists()).toBe(false)

    resetGenreTaxonomy()
    const fresh = block({ genre_source: null })
    apiMock.delete.mockResolvedValue({ data: fresh })
    const w = await mountEditor(
      makeTrack({ genre_source: 'admin', genre_family: 'house', genre: { id: 12, name: 'x' } }),
    )
    await w.find('[data-test="genre-clear"]').trigger('click')
    await flushPromises()
    expect(apiMock.delete).toHaveBeenCalledWith('/api/admin/catalog/1/genre')
    expect(w.emitted('updated')[0][0]).toEqual(fresh)
  })

  it('AI flag round-trip: flag then unflag', async () => {
    const flaggedAt = '2026-12-12T09:00:00Z'
    apiMock.post.mockResolvedValueOnce({ data: block({ ai_flagged_at: flaggedAt }) })
    const w = await mountEditor(makeTrack())
    expect(w.find('[data-test="ai-flag"]').text()).toBe('Signaler IA')

    await w.find('[data-test="ai-flag"]').trigger('click')
    await flushPromises()
    expect(apiMock.post).toHaveBeenLastCalledWith('/api/admin/catalog/1/ai-flag', {
      flagged: true,
    })
    const sent = w.emitted('updated')[0][0]
    expect(sent.ai_flagged_at).toBe(flaggedAt)

    // The parent merges the block into the track → re-render with the new state.
    await w.setProps({ track: makeTrack({ ai_flagged_at: flaggedAt }) })
    expect(w.find('[data-test="ai-flag"]').text()).toBe('Retirer le signalement')
    expect(w.find('[data-test="ai-flag-state"]').text()).toBe('Signalé IA le 12/12/2026')

    apiMock.post.mockResolvedValueOnce({ data: block({ ai_flagged_at: null }) })
    await w.find('[data-test="ai-flag"]').trigger('click')
    await flushPromises()
    expect(apiMock.post).toHaveBeenLastCalledWith('/api/admin/catalog/1/ai-flag', {
      flagged: false,
    })
    expect(w.emitted('updated')[1][0].ai_flagged_at).toBeNull()
  })

  it('falls back to « Autre » only when the taxonomy is unavailable', async () => {
    const w = await mountEditor(makeTrack(), { taxonomyFails: true })
    expect(w.find('.tga-note').exists()).toBe(true)
    await w.find('[data-test="family-select"]').setValue('house')
    expect(w.findAll('[data-test="genre-select"] option')).toHaveLength(1)
    expect(w.find('[data-test="genre-save"]').attributes('disabled')).toBeDefined()
  })
})
