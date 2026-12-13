import { describe, it, expect } from 'vitest'
import {
  defaultGenreFilter,
  isGenreFilterActive,
  serializeGenreFilter,
  deserializeGenreFilter,
  summarizeGenreFilter,
  genreFamilyCriterion,
  appendGenreParams,
  familyParams,
} from '../../../components/filters/genreFamily.js'
import { buildChips, countActive, defaultValue } from '../../../components/filters/criteria.js'

describe('genreFamily (C16 filter value model)', () => {
  it('default = nothing checked, « Autre » off, inactive', () => {
    expect(defaultGenreFilter()).toEqual({ families: [], genreIds: [], includeOther: false })
    expect(isGenreFilterActive(defaultGenreFilter())).toBe(false)
    expect(isGenreFilterActive({ families: [], genreIds: [], includeOther: true })).toBe(true)
  })

  it('serializes to short params, default absent', () => {
    expect(serializeGenreFilter(defaultGenreFilter())).toEqual({
      fam: undefined,
      g: undefined,
      other: undefined,
    })
    expect(
      serializeGenreFilter({
        families: ['house', 'techno'],
        genreIds: [12, 20],
        includeOther: true,
      }),
    ).toEqual({ fam: 'house,techno', g: '12,20', other: '1' })
  })

  it('deserializes defensively (unknown family / other / junk ids dropped)', () => {
    expect(
      deserializeGenreFilter({ fam: 'house,zzz,other,house', g: '12,abc,-3,12', other: '1' }),
    ).toEqual({ families: ['house'], genreIds: [12], includeOther: true })
    expect(deserializeGenreFilter({})).toEqual(defaultGenreFilter())
  })

  it('summarizes the selection for the chip', () => {
    const byId = new Map([[12, { name: 'Tech House' }]])
    expect(
      summarizeGenreFilter({ families: ['house'], genreIds: [12], includeOther: true }, byId),
    ).toBe('House, Tech House · Autre')
    expect(summarizeGenreFilter({ families: [], genreIds: [], includeOther: true }, byId)).toBe(
      'Autre inclus',
    )
    expect(
      summarizeGenreFilter(
        { families: ['house', 'techno', 'trance', 'bass'], genreIds: [], includeOther: false },
        byId,
      ),
    ).toBe('House, Techno, Trance +1')
    expect(summarizeGenreFilter({ families: [], genreIds: [99], includeOther: false }, null)).toBe(
      '#99',
    )
  })

  it('plugs into the criteria contract as ONE summary chip (custom type)', () => {
    const criterion = genreFamilyCriterion()
    expect(defaultValue(criterion)).toEqual(defaultGenreFilter())
    const state = { genres: { families: ['house', 'techno'], genreIds: [], includeOther: false } }
    const chips = buildChips([criterion], state)
    expect(chips).toEqual([{ id: 'genres', key: 'genres', label: 'Genre', value: 'House, Techno' }])
    expect(countActive([criterion], state)).toBe(1)
    expect(buildChips([criterion], { genres: defaultGenreFilter() })).toEqual([])
  })

  it('maps to API params: families → family, « Autre » → include_other', () => {
    const p = new URLSearchParams()
    appendGenreParams(p, { families: ['house'], genreIds: [], includeOther: true })
    expect(p.get('family')).toBe('house,other')
    expect(p.get('include_other')).toBe('true')
    expect(p.has('genre_id')).toBe(false)
  })

  it('whole family + genre of another family → family AND genre_id (backend union)', () => {
    const p = new URLSearchParams()
    appendGenreParams(p, { families: ['techno'], genreIds: [11], includeOther: false })
    expect(p.get('family')).toBe('techno')
    expect(p.get('genre_id')).toBe('11')
    expect(p.has('include_other')).toBe(false)
  })

  it('« Autre » + a picked genre → family=other joins the union', () => {
    const p = new URLSearchParams()
    appendGenreParams(p, { families: [], genreIds: [11, 12], includeOther: true })
    expect(p.get('family')).toBe('other')
    expect(p.get('genre_id')).toBe('11,12')
    expect(p.get('include_other')).toBe('true')
  })

  it('partial family only → genre_id alone, no family', () => {
    const p = new URLSearchParams()
    appendGenreParams(p, { families: [], genreIds: [11], includeOther: false })
    expect(p.get('genre_id')).toBe('11')
    expect(p.has('family')).toBe(false)
    expect(p.has('include_other')).toBe(false)
  })

  it('« Autre » alone → include_other only (family=other would restrict)', () => {
    const p = new URLSearchParams()
    appendGenreParams(p, { families: [], genreIds: [], includeOther: true })
    expect(p.has('family')).toBe(false)
    expect(p.get('include_other')).toBe('true')
  })

  it('sends nothing for the default value', () => {
    const p = new URLSearchParams()
    appendGenreParams(p, defaultGenreFilter())
    expect(p.toString()).toBe('')
  })

  describe('families-only mode', () => {
    it('familyParams: default → nothing', () => {
      expect(familyParams(defaultGenreFilter())).toEqual({})
      expect(familyParams(null, 'genre_family')).toEqual({})
    })

    it('familyParams: families under the caller param name, never genre ids', () => {
      const v = { families: ['house', 'techno'], genreIds: [12], includeOther: false }
      expect(familyParams(v, 'family')).toEqual({ family: 'house,techno' })
      expect(familyParams(v, 'genre_family')).toEqual({ genre_family: 'house,techno' })
    })

    it('familyParams: « Autre » joins a family selection, alone it is include_other only', () => {
      expect(
        familyParams({ families: ['bass'], genreIds: [], includeOther: true }, 'family'),
      ).toEqual({ family: 'bass,other', include_other: true })
      expect(
        familyParams({ families: [], genreIds: [], includeOther: true }, 'genre_family'),
      ).toEqual({ include_other: true })
    })

    it('criterion: URL fam / other only, a stray g= is dropped', () => {
      const c = genreFamilyCriterion({ familiesOnly: true })
      expect(c.params).toEqual(['fam', 'other'])
      expect(c.serialize({ families: ['house'], genreIds: [12], includeOther: true })).toEqual({
        fam: 'house',
        other: '1',
      })
      expect(c.deserialize({ fam: 'house', g: '12', other: '1' })).toEqual({
        families: ['house'],
        genreIds: [],
        includeOther: true,
      })
    })
  })
})
