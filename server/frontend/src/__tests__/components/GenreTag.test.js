import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import GenreTag from '../../components/GenreTag.vue'
import { canonicalGenre } from '../../utils/genreFamilies.js'

describe('canonicalGenre / GenreTag (C16)', () => {
  it('shows the sub-genre name when known, the genre in the hover title', () => {
    const track = {
      genre_family: 'house',
      genre: { id: 12, name: 'Tech House' },
      sub_genre: { id: 13, name: 'Minimal Tech' },
    }
    const w = mount(GenreTag, { props: { track } })
    expect(w.find('.lbl').text()).toBe('Minimal Tech')
    expect(w.attributes('data-gfam')).toBe('house')
    expect(w.attributes('title')).toBe('Tech House › Minimal Tech')
  })

  it('shows the genre name when no sub-genre', () => {
    const w = mount(GenreTag, {
      props: { track: { genre_family: 'techno', genre: { id: 20, name: 'Techno (Raw)' } } },
    })
    expect(w.find('.lbl').text()).toBe('Techno (Raw)')
    expect(w.attributes('data-kind')).toBe('genre')
  })

  it('shows the family label alone when the fine genre is unknown', () => {
    const w = mount(GenreTag, { props: { track: { genre_family: 'electronica' } } })
    expect(w.find('.lbl').text()).toBe('Electronica / Chill')
    expect(w.attributes('data-kind')).toBe('family')
  })

  it('shows a grey « Autre » badge, followed by genre_detail when present', () => {
    const w = mount(GenreTag, {
      props: { track: { genre_family: 'other', genre_detail: 'Jazz' } },
    })
    expect(w.find('.lbl').text()).toBe('Autre · Jazz')
    expect(w.classes()).toContain('genre-tag--other')
    expect(w.attributes('data-gfam')).toBe('other')

    const bare = mount(GenreTag, { props: { track: { genre_family: 'other' } } })
    expect(bare.find('.lbl').text()).toBe('Autre')
  })

  it('renders nothing for an unclassified track', () => {
    const w = mount(GenreTag, { props: { track: { genres: [{ name: 'House' }] } } })
    expect(w.find('.genre-tag').exists()).toBe(false)
    expect(canonicalGenre({})).toBeNull()
    expect(canonicalGenre(null)).toBeNull()
  })

  it('is never a link', () => {
    const w = mount(GenreTag, {
      props: { track: { genre_family: 'house', genre: { id: 11, name: 'Deep House' } } },
    })
    expect(w.find('a').exists()).toBe(false)
    expect(w.element.tagName).toBe('SPAN')
  })

  it('shows the full « genre › sous-genre » path with the `full` prop (Track Detail)', () => {
    const track = {
      genre_family: 'house',
      genre: { id: 12, name: 'Tech House' },
      sub_genre: { id: 13, name: 'Minimal Tech' },
    }
    const w = mount(GenreTag, { props: { track, full: true } })
    expect(w.find('.lbl').text()).toBe('Tech House › Minimal Tech')
    const famOnly = mount(GenreTag, { props: { track: { genre_family: 'bass' }, full: true } })
    expect(famOnly.find('.lbl').text()).toBe('Bass')
  })
})
