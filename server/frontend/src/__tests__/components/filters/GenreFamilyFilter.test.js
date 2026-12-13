import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const { apiMock } = vi.hoisted(() => ({ apiMock: { get: vi.fn() } }))
vi.mock('../../../utils/api.js', () => ({ default: apiMock }))

import GenreFamilyFilter from '../../../components/filters/GenreFamilyFilter.vue'
import { resetGenreTaxonomy } from '../../../composables/useGenreTaxonomy.js'
import { defaultGenreFilter } from '../../../components/filters/genreFamily.js'

const TAXONOMY = {
  families: [
    { key: 'house', label: 'House', genre_count: 2 },
    { key: 'techno', label: 'Techno', genre_count: 1 },
    { key: 'other', label: 'Autre', genre_count: 0 },
  ],
  genres: [
    { id: 11, name: 'Deep House', family: 'house', sub_genres: [] },
    {
      id: 12,
      name: 'Tech House',
      family: 'house',
      sub_genres: [{ id: 13, name: 'Minimal Tech' }],
    },
    { id: 20, name: 'Techno (Peak Time)', family: 'techno', sub_genres: [] },
  ],
}

async function mountFilter(modelValue = defaultGenreFilter(), props = {}) {
  const wrapper = mount(GenreFamilyFilter, { props: { modelValue, ...props } })
  await flushPromises()
  return wrapper
}

function lastEmitted(wrapper) {
  const events = wrapper.emitted('update:modelValue')
  return events[events.length - 1][0]
}

function familyBox(wrapper, key) {
  return wrapper.find(`input[data-family="${key}"]`)
}

describe('GenreFamilyFilter', () => {
  beforeEach(() => {
    resetGenreTaxonomy()
    apiMock.get.mockReset()
    apiMock.get.mockResolvedValue({ data: TAXONOMY })
  })

  it('renders one real checkbox per family in taxonomy order, « Autre » last and unchecked', async () => {
    const wrapper = await mountFilter()
    const keys = wrapper.findAll('input[data-family]').map((i) => i.attributes('data-family'))
    expect(keys).toEqual(['house', 'techno', 'other'])
    expect(familyBox(wrapper, 'other').element.checked).toBe(false)
    expect(wrapper.find('.gff-fam--other').attributes('data-gfam')).toBe('other')
    expect(wrapper.find('.gff-fam--other').text()).toContain('Autre')
    // Every box is unchecked by default.
    for (const input of wrapper.findAll('input[data-family]')) {
      expect(input.element.checked).toBe(false)
    }
  })

  it('shows the classified-track count of each family (compact, « 0 » dimmed)', async () => {
    apiMock.get.mockResolvedValue({
      data: {
        ...TAXONOMY,
        families: [
          { key: 'house', label: 'House', genre_count: 2, track_count: 120400 },
          { key: 'techno', label: 'Techno', genre_count: 1, track_count: 0 },
          { key: 'other', label: 'Autre', genre_count: 0, track_count: 950 },
        ],
      },
    })
    const wrapper = await mountFilter()
    const count = (key) => wrapper.find(`[data-gfam="${key}"] .gff-count`)
    expect(count('house').text()).toMatch(/^120,4\s?k$/)
    expect(count('techno').text()).toBe('0')
    expect(count('techno').classes()).toContain('gff-count--zero')
    expect(count('other').text()).toBe('950')
  })

  it('hides the counts when the API gives none', async () => {
    const wrapper = await mountFilter()
    expect(wrapper.find('.gff-count').exists()).toBe(false)
  })

  it('loads the taxonomy once per session', async () => {
    await mountFilter()
    await mountFilter()
    const calls = apiMock.get.mock.calls.filter(([url]) => url === '/api/genres/taxonomy')
    expect(calls).toHaveLength(1)
  })

  it('checks / unchecks a whole family', async () => {
    const wrapper = await mountFilter()
    await familyBox(wrapper, 'house').setValue(true)
    expect(lastEmitted(wrapper)).toEqual({ families: ['house'], genreIds: [], includeOther: false })

    await wrapper.setProps({
      modelValue: { families: ['house'], genreIds: [], includeOther: false },
    })
    await familyBox(wrapper, 'house').setValue(false)
    expect(lastEmitted(wrapper)).toEqual({ families: [], genreIds: [], includeOther: false })
  })

  it('toggles « Autre » into includeOther', async () => {
    const wrapper = await mountFilter()
    await familyBox(wrapper, 'other').setValue(true)
    expect(lastEmitted(wrapper)).toEqual({ families: [], genreIds: [], includeOther: true })
  })

  it('expands a family on its genres and picks one (partial family)', async () => {
    const wrapper = await mountFilter()
    expect(wrapper.find('input[data-genre="11"]').exists()).toBe(false)
    const expand = wrapper.findAll('.gff-expand')[0]
    expect(expand.attributes('aria-expanded')).toBe('false')
    await expand.trigger('click')
    expect(expand.attributes('aria-expanded')).toBe('true')

    await wrapper.find('input[data-genre="11"]').setValue(true)
    expect(lastEmitted(wrapper)).toEqual({ families: [], genreIds: [11], includeOther: false })

    // Partial selection → family box indeterminate, not checked.
    await wrapper.setProps({ modelValue: { families: [], genreIds: [11], includeOther: false } })
    expect(familyBox(wrapper, 'house').element.indeterminate).toBe(true)
    expect(familyBox(wrapper, 'house').element.checked).toBe(false)
  })

  it('folds every picked genre back into the whole family', async () => {
    const wrapper = await mountFilter({ families: [], genreIds: [11, 13], includeOther: false })
    // Partial from the start → the family opens on its genres.
    await wrapper.find('input[data-genre="12"]').setValue(true)
    expect(lastEmitted(wrapper)).toEqual({ families: ['house'], genreIds: [], includeOther: false })
  })

  it('unchecking one genre of a whole family keeps its other genres', async () => {
    const wrapper = await mountFilter({ families: ['house'], genreIds: [], includeOther: false })
    await wrapper.findAll('.gff-expand')[0].trigger('click')
    // Genres of a whole family read as checked; sub-genres covered (disabled).
    expect(wrapper.find('input[data-genre="11"]').element.checked).toBe(true)
    expect(wrapper.find('input[data-genre="13"]').element.disabled).toBe(true)

    await wrapper.find('input[data-genre="11"]').setValue(false)
    expect(lastEmitted(wrapper)).toEqual({ families: [], genreIds: [12], includeOther: false })
  })

  it('picks a sub-genre on its own', async () => {
    const wrapper = await mountFilter()
    await wrapper.findAll('.gff-expand')[0].trigger('click')
    await wrapper.find('input[data-genre="13"]').setValue(true)
    expect(lastEmitted(wrapper)).toEqual({ families: [], genreIds: [13], includeOther: false })
  })

  it('stays usable on the static families when the taxonomy fails to load', async () => {
    apiMock.get.mockRejectedValue(new Error('network'))
    const wrapper = await mountFilter()
    const keys = wrapper.findAll('input[data-family]').map((i) => i.attributes('data-family'))
    expect(keys).toEqual([
      'house',
      'techno',
      'trance',
      'bass',
      'hard',
      'mainstage',
      'electronica',
      'dj_tools',
      'other',
    ])
    // No genre detail → no disclosure buttons, a quiet note instead.
    expect(wrapper.findAll('.gff-expand')).toHaveLength(0)
    expect(wrapper.find('.gff-note').exists()).toBe(true)
    await familyBox(wrapper, 'bass').setValue(true)
    expect(lastEmitted(wrapper)).toEqual({ families: ['bass'], genreIds: [], includeOther: false })
  })

  it('uses the drawer variant class', async () => {
    const wrapper = await mountFilter(defaultGenreFilter(), { variant: 'drawer' })
    expect(wrapper.find('.gff--drawer').exists()).toBe(true)
  })

  describe('families-only mode (Sets / Artistes)', () => {
    it('shows the family boxes + « Autre », no genre disclosure, no taxonomy fetch', async () => {
      const wrapper = await mountFilter(defaultGenreFilter(), { familiesOnly: true })
      const keys = wrapper.findAll('input[data-family]').map((i) => i.attributes('data-family'))
      // Static family mirror (no taxonomy call) — every electronic family + « Autre » last.
      expect(keys[0]).toBe('house')
      expect(keys[keys.length - 1]).toBe('other')
      expect(keys).toHaveLength(9)
      expect(wrapper.find('.gff-expand').exists()).toBe(false)
      expect(wrapper.find('input[data-genre]').exists()).toBe(false)
      expect(wrapper.find('.gff--families').exists()).toBe(true)
      expect(apiMock.get).not.toHaveBeenCalled()
      // Same default: « Autre » greyed and unchecked.
      expect(familyBox(wrapper, 'other').element.checked).toBe(false)
      expect(wrapper.find('.gff-fam--other .gff-hint').text()).toBe('masqué par défaut')
    })

    it('emits the same value model, genreIds always empty', async () => {
      const wrapper = await mountFilter(defaultGenreFilter(), { familiesOnly: true })
      await familyBox(wrapper, 'techno').setValue(true)
      expect(lastEmitted(wrapper)).toEqual({
        families: ['techno'],
        genreIds: [],
        includeOther: false,
      })
      await wrapper.setProps({
        modelValue: { families: ['techno'], genreIds: [], includeOther: false },
      })
      await familyBox(wrapper, 'other').setValue(true)
      expect(lastEmitted(wrapper)).toEqual({
        families: ['techno'],
        genreIds: [],
        includeOther: true,
      })
    })

    it('never shows the « genre detail unavailable » note', async () => {
      apiMock.get.mockRejectedValue(new Error('down'))
      await mountFilter() // a full-mode host failed to load the shared taxonomy
      const wrapper = await mountFilter(defaultGenreFilter(), { familiesOnly: true })
      expect(wrapper.find('.gff-note').exists()).toBe(false)
    })
  })

  describe('« Autre »-only mode (Playlists)', () => {
    it('renders the « Autre » box alone and toggles includeOther', async () => {
      const wrapper = await mountFilter(defaultGenreFilter(), { otherOnly: true })
      const keys = wrapper.findAll('input[data-family]').map((i) => i.attributes('data-family'))
      expect(keys).toEqual(['other'])
      expect(apiMock.get).not.toHaveBeenCalled()
      await familyBox(wrapper, 'other').setValue(true)
      expect(lastEmitted(wrapper)).toEqual({ families: [], genreIds: [], includeOther: true })
    })
  })
})
