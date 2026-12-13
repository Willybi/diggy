import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// D13-L3 : « Couverture des données » + « Intégrité artiste » sorties de
// AdminMonitoring vers AdminCoverage (futur Système > Couverture). Même endpoint
// (GET /api/admin/monitoring), aucun changement backend.
const { apiMock } = vi.hoisted(() => ({ apiMock: { get: vi.fn() } }))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))

import AdminCoverage from '../../components/admin/AdminCoverage.vue'
import CoverageBars from '../../components/charts/CoverageBars.vue'
import StatTile from '../../components/charts/StatTile.vue'

const sampleCoverage = () => ({
  total: 200,
  deezer: { linked: 120, abandoned: 10 },
  beatport: { linked: 80, abandoned: 5 },
  bpm: { beatport: 60, rekordbox: 30, analysis: 10 },
  key: { beatport: 50, rekordbox: 20 },
  preview: { covered: 150 },
  artwork: { covered: 180 },
  genres: { covered: 170 },
  embedding: { covered: 120 },
  artist_link: { covered: 190 },
  album: { covered: 80 },
  completeness: { 0: 2, 1: 3, 2: 5, 3: 5, 4: 5, 5: 10, 6: 20, 7: 50, 8: 100 },
  top_combos: [],
})

function statusResponse() {
  return {
    status: {
      last_runs: [],
      latest_snapshot: {
        captured_at: '2026-07-22T05:00:00Z',
        payload: { coverage: sampleCoverage() },
      },
    },
    integrity: { artist_divergence: 0, missing_m2m_link: 29101 },
  }
}

describe('AdminCoverage', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
  })

  it('renders coverage bars and integrity tiles from the monitoring status', async () => {
    apiMock.get.mockResolvedValue({ data: statusResponse() })
    const wrapper = mount(AdminCoverage)
    await flushPromises()

    expect(apiMock.get).toHaveBeenCalledWith('/api/admin/monitoring')
    expect(wrapper.text()).toContain('Couverture des données')
    const cov = wrapper.findComponent(CoverageBars)
    expect(cov.exists()).toBe(true)
    expect(cov.props('coverage').total).toBe(200)

    expect(wrapper.text()).toContain('Intégrité artiste')
    const tiles = wrapper.findAllComponents(StatTile)
    const div = tiles.find((t) => t.props('label') === 'Divergence artiste')
    const miss = tiles.find((t) => t.props('label') === 'Sans lien artiste')
    expect(div.props('tone')).toBe('pos')
    expect(miss.props('tone')).toBe('neg')
    expect(wrapper.find('.cov-empty').exists()).toBe(false)
  })

  it('shows an empty state when the snapshot carries neither coverage nor integrity', async () => {
    const r = statusResponse()
    delete r.status.latest_snapshot.payload.coverage
    r.integrity = null
    apiMock.get.mockResolvedValue({ data: r })
    const wrapper = mount(AdminCoverage)
    await flushPromises()

    expect(wrapper.find('.cov-empty').exists()).toBe(true)
    expect(wrapper.findComponent(CoverageBars).exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Intégrité artiste')
  })

  it('renders only the section that is present (integrity without coverage)', async () => {
    const r = statusResponse()
    r.status.latest_snapshot = null
    apiMock.get.mockResolvedValue({ data: r })
    const wrapper = mount(AdminCoverage)
    await flushPromises()

    expect(wrapper.findComponent(CoverageBars).exists()).toBe(false)
    expect(wrapper.text()).toContain('Intégrité artiste')
    expect(wrapper.find('.cov-empty').exists()).toBe(false)
  })

  it('shows a loading state, then an error state with a retry', async () => {
    let reject
    apiMock.get.mockReturnValue(new Promise((_, r) => (reject = r)))
    const wrapper = mount(AdminCoverage)
    expect(wrapper.text()).toContain('Chargement de la couverture…')

    reject(new Error('boom'))
    await flushPromises()
    expect(wrapper.find('.cov-error').exists()).toBe(true)
    expect(wrapper.text()).toContain('Impossible de charger la couverture des données.')

    apiMock.get.mockResolvedValue({ data: statusResponse() })
    await wrapper.find('.cov-error button').trigger('click')
    await flushPromises()
    expect(wrapper.findComponent(CoverageBars).exists()).toBe(true)
  })

  // C16 L12 — section « Genres » lue du bloc `genres` du dernier snapshot.
  it('renders the Genres section (source tiles + dominant families) when the block is present', async () => {
    const r = statusResponse()
    r.status.latest_snapshot.payload.genres = {
      beatport: 800,
      admin: 3,
      model_electronic: 120,
      model_other: 40,
      unclassified_evaluated: 25,
      never_evaluated: 12,
      set_families: { techno: 50, house: 70, none: 5 },
      artist_families: { trance: 9, none: 0 },
    }
    apiMock.get.mockResolvedValue({ data: r })
    const wrapper = mount(AdminCoverage)
    await flushPromises()

    const section = wrapper.find('[data-test="genres"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Genres')
    const tiles = section.findAllComponents(StatTile)
    const byLabel = Object.fromEntries(tiles.map((t) => [t.props('label'), t.props('value')]))
    expect(byLabel['Beatport']).toBe('800')
    expect(byLabel['Modèle · électro']).toBe('120')
    expect(byLabel['Modèle · Autre']).toBe('40')
    expect(byLabel['Non classés']).toBe('25')
    expect(byLabel['Jamais évalués']).toBe('12')

    const blocks = section.findAll('.fam-block')
    expect(blocks).toHaveLength(2)
    // Sets sorted by volume, « none » labelled, zero rows dropped.
    expect(blocks[0].findAll('.fam-label').map((l) => l.text())).toEqual([
      'House',
      'Techno',
      'Sans famille dominante',
    ])
    expect(blocks[0].find('.fam-row').attributes('data-gfam')).toBe('house')
    expect(blocks[1].findAll('.fam-label').map((l) => l.text())).toEqual(['Trance'])
    expect(section.find('[data-test="genres-empty"]').exists()).toBe(false)
  })

  it('shows « pas encore mesuré » when the snapshot has no genres block', async () => {
    apiMock.get.mockResolvedValue({ data: statusResponse() })
    const wrapper = mount(AdminCoverage)
    await flushPromises()

    const section = wrapper.find('[data-test="genres"]')
    expect(section.exists()).toBe(true)
    expect(section.find('[data-test="genres-empty"]').text()).toContain('Pas encore mesuré')
    expect(section.findAllComponents(StatTile)).toHaveLength(0)
  })

  it('reads a partial genres block defensively (missing counters → —)', async () => {
    const r = statusResponse()
    r.status.latest_snapshot.payload.genres = { beatport: 10 }
    apiMock.get.mockResolvedValue({ data: r })
    const wrapper = mount(AdminCoverage)
    await flushPromises()

    const tiles = wrapper.find('[data-test="genres"]').findAllComponents(StatTile)
    const admin = tiles.find((t) => t.props('label') === 'Admin')
    expect(admin.props('value')).toBe('—')
    expect(wrapper.findAll('.fam-empty')).toHaveLength(2)
  })
})
