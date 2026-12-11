import { describe, it, expect } from 'vitest'
import { setCoverage } from '../../utils/setCoverage.js'

describe('setCoverage', () => {
  it('uses the time coverage when known', () => {
    const c = setCoverage({ coverage: 0.5, total_tracks: 12, identified_tracks: 12 })
    expect(c.ratio).toBe(0.5)
    expect(c.pct).toBe(50)
    expect(c.label).toBe('50 % de la durée identifiée')
  })

  it('falls back on the recognised-lines ratio (community tracklist)', () => {
    const c = setCoverage({ coverage: null, total_tracks: 4, identified_tracks: 3 })
    expect(c.pct).toBe(75)
    expect(c.label).toBe('3 / 4 tracks reconnues')
  })

  it('returns null when nothing is known', () => {
    expect(setCoverage({ coverage: null, total_tracks: 0, identified_tracks: 0 })).toBeNull()
    expect(setCoverage(null)).toBeNull()
  })
})
