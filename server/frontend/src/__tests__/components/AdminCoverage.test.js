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
})
