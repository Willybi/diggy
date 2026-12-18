import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// Mock the API client so the split onMounted fetches resolve to fixtures.
const { apiMock } = vi.hoisted(() => ({ apiMock: { get: vi.fn() } }))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))

import AdminMonitoring from '../../components/admin/AdminMonitoring.vue'
import TimeSeriesChart from '../../components/charts/TimeSeriesChart.vue'
import StatTile from '../../components/charts/StatTile.vue'

// L4 split: GET /admin/monitoring returns the instant status (+integrity at
// the root), GET /admin/monitoring/series returns the two time-series.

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
  top_combos: [
    {
      dims: {
        deezer: true,
        beatport: false,
        bpm: false,
        key: false,
        genres: true,
        artwork: true,
        embedding: false,
        artist_link: true,
      },
      count: 40,
    },
    {
      dims: {
        deezer: true,
        beatport: true,
        bpm: true,
        key: true,
        genres: true,
        artwork: true,
        embedding: false,
        artist_link: true,
      },
      count: 20,
    },
  ],
})

function sampleStatusResponse() {
  return {
    status: {
      last_runs: [
        {
          task_type: 'enrich_catalog',
          source: 'deezer',
          status: 'success',
          started_at: '2026-07-22T05:00:00Z',
          finished_at: '2026-07-22T05:00:05Z',
          duration_ms: 4200,
        },
        {
          task_type: 'enrich_beatport',
          source: 'beatport',
          status: 'running',
          started_at: '2026-07-22T06:00:00Z',
          finished_at: null,
          duration_ms: null,
        },
      ],
      latest_snapshot: {
        captured_at: '2026-07-22T05:00:00Z',
        payload: {
          enrich: {
            deezer: {
              never_tried: 30,
              due_retry: 2,
              cooldown: 1,
              abandoned: 0,
              total_missing: 33,
              total_linked: 100,
            },
            beatport: {
              never_tried: 150,
              due_retry: 5,
              cooldown: 3,
              abandoned: 1,
              total_missing: 159,
              total_linked: 60,
            },
          },
          artists: { backlog_link: 4, backlog_artwork: 7 },
          sets: { recrawl_backlog: 2, unreliable: 42 },
          catalog: { total: 6120, bpm_missing: 800 },
          albums: { missing_cover: 120, missing_meta: 80, total: 500 },
          embeddings: { covered: 600, eligible: 1000, missing: 400 },
          community_tracklists: {
            youtube_sets: 5000,
            never_read: 3000,
            with_tracklist: 500,
            lines: 9000,
            lines_linked: 900,
            lines_to_link: 7777,
          },
          coverage: sampleCoverage(),
        },
      },
    },
    integrity: {
      artist_divergence: 2,
      missing_m2m_link: 29101,
    },
  }
}

// 3 hourly snapshots (full enrich buckets) + throughput across 2 days × 2 sources.
function sampleSeriesResponse() {
  const snap = (iso, dz, bp, cat, bpm, embCovered) => ({
    captured_at: iso,
    payload: {
      enrich: {
        deezer: {
          never_tried: dz,
          due_retry: 2,
          cooldown: 1,
          abandoned: 0,
          total_missing: dz + 3,
          total_linked: 100,
        },
        beatport: {
          never_tried: bp,
          due_retry: 5,
          cooldown: 3,
          abandoned: 1,
          total_missing: bp + 9,
          total_linked: 60,
        },
      },
      artists: { backlog_link: 4, backlog_artwork: 7 },
      sets: { recrawl_backlog: 2, unreliable: 42 },
      catalog: { total: cat, bpm_missing: bpm },
      albums: { missing_cover: 120, missing_meta: 80, total: 500 },
      embeddings: { covered: embCovered, eligible: 1000, missing: 1000 - embCovered },
      community_tracklists: { never_read: 3000, lines_to_link: 7000 },
    },
  })
  return {
    backlog_series: [
      snap('2026-07-20T05:00:00Z', 50, 200, 6000, 900, 200),
      snap('2026-07-21T05:00:00Z', 40, 180, 6050, 850, 400),
      snap('2026-07-22T05:00:00Z', 30, 150, 6120, 800, 600),
    ],
    throughput_series: [
      {
        day: '2026-07-21',
        task_type: 'enrich_catalog',
        source: 'deezer',
        runs: 2,
        errors: 0,
        enriched: 8,
        not_found: 2,
        merged: 1,
        hit_rate: 0.8,
        duration_ms_avg: 4000,
        duration_ms_max: 5000,
      },
      {
        day: '2026-07-21',
        task_type: 'enrich_beatport',
        source: 'beatport',
        runs: 1,
        errors: 1,
        enriched: 3,
        not_found: 7,
        merged: 0,
        hit_rate: 0.3,
        duration_ms_avg: 9000,
        duration_ms_max: 12000,
      },
      {
        day: '2026-07-22',
        task_type: 'enrich_catalog',
        source: 'deezer',
        runs: 1,
        errors: 0,
        enriched: 6,
        not_found: 4,
        merged: 0,
        hit_rate: 0.6,
        duration_ms_avg: 3500,
        duration_ms_max: 4200,
      },
    ],
  }
}

const emptyStatusResponse = () => ({
  status: { last_runs: [], latest_snapshot: null },
  integrity: null,
})
const emptySeriesResponse = () => ({ backlog_series: [], throughput_series: [] })

// Route the mocked GET by URL (split endpoints).
function mockBoth(statusResp, seriesResp) {
  apiMock.get.mockImplementation((url) => {
    if (url === '/api/admin/monitoring') return Promise.resolve({ data: statusResp })
    if (url === '/api/admin/monitoring/series') return Promise.resolve({ data: seriesResp })
    return Promise.reject(new Error(`unexpected url ${url}`))
  })
}
const callsTo = (url) => apiMock.get.mock.calls.filter(([u]) => u === url)

describe('AdminMonitoring', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
  })

  it('renders KPI tiles and the five time-series charts from the two split payloads', async () => {
    mockBoth(sampleStatusResponse(), sampleSeriesResponse())
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    // One fetch per endpoint on mount: status without params, series with days.
    expect(apiMock.get).toHaveBeenCalledWith('/api/admin/monitoring')
    expect(apiMock.get).toHaveBeenCalledWith('/api/admin/monitoring/series', {
      params: { days: 30 },
    })

    // Stat tiles present (2 sources + artists + sets + catalog + errors/durations…).
    const tiles = wrapper.findAllComponents(StatTile)
    expect(tiles.length).toBeGreaterThanOrEqual(6)

    // Five charts: 3 themed burn-downs (platform / content / residual) + débit
    // + hit-rate.
    const charts = wrapper.findAllComponents(TimeSeriesChart)
    expect(charts).toHaveLength(5)
    const labelsOf = (i) => charts[i].props('series').map((s) => s.label)
    const platformLabels = labelsOf(0)
    const contentLabels = labelsOf(1)
    const residualLabels = labelsOf(2)

    // Deezer backlog total_missing (33) surfaced in a tile.
    expect(wrapper.text()).toContain('33')
    // Beatport source label present.
    expect(wrapper.text()).toContain('Beatport')
    // A running enrich → lock indicator.
    expect(wrapper.find('.lock-chip').exists()).toBe(true)

    // Charts actually drew lines (not the empty state).
    expect(wrapper.findAll('.tsc-line').length).toBeGreaterThan(0)
    // D21: the "Dernier passage par tâche" list is now the shared .at-* table.
    expect(wrapper.find('.at-table').exists()).toBe(true)
    expect(wrapper.findAll('.at-table tbody tr').length).toBe(2)

    // A · Platform chart carries the 2-tone Deezer/Beatport band, NOT the
    // content/residual series.
    expect(platformLabels).toContain('Deezer · total')
    expect(platformLabels).toContain('Beatport · à traiter')
    expect(platformLabels).not.toContain('BPM · à analyser')

    // B · Content chart: C9 embeddings + E2.c BPM + C7 album metadata.
    expect(contentLabels).toContain('Embeddings · à vectoriser')
    expect(contentLabels).toContain('BPM · à analyser')
    expect(contentLabels).toContain('Albums · métadonnées')
    // C14.c: community tracklists (lines to link + unread YouTube videos).
    expect(contentLabels).toContain('Tracklists · lignes à rattacher')
    expect(contentLabels).toContain('YouTube · vidéos à lire')

    // C · Residual chart: album covers (C7/L8) + unreliable sets (C8).
    expect(residualLabels).toContain('Albums · covers manquantes')
    expect(residualLabels).toContain('Sets · non fiables')

    // C9.a: embeddings backlog surfaced as a tile (missing 400 + coverage %).
    expect(wrapper.text()).toContain('Embeddings à vectoriser')
    expect(wrapper.text()).toContain('60 % couverts')

    // C14.c: community tracklist tiles (500 of 2000 read sets = 25 %, 900/9000 linked).
    expect(wrapper.text()).toContain('Vidéos YouTube à lire')
    expect(wrapper.text()).toContain('25 % des lues')
    expect(wrapper.text()).toContain('Lignes de tracklist à rattacher')
    expect(wrapper.text()).toContain('(10 %)')

    // C8: unreliable-sets count surfaced as a tile (42).
    expect(wrapper.text()).toContain('Sets non fiables')
    expect(wrapper.text()).toContain('42')

    // C7/L8: album backlog surfaced as tiles (missing_cover 120).
    expect(wrapper.text()).toContain('Covers albums manquantes')
    expect(wrapper.text()).toContain('Métadonnées albums')
    expect(wrapper.text()).toContain('120')

    // D13-L3: Couverture des données + Intégrité artiste moved out to
    // AdminCoverage — never rendered here even when the payload carries them.
    expect(wrapper.text()).not.toContain('Intégrité artiste')
    expect(wrapper.text()).not.toContain('Couverture des données')
  })

  it('keeps the enrichment backlog tiles and drops the per-task last-run tiles (D13-L3)', async () => {
    mockBoth(sampleStatusResponse(), sampleSeriesResponse())
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    const labels = wrapper.findAllComponents(StatTile).map((t) => t.props('label'))
    // Backlog tiles preserved.
    for (const l of [
      'Deezer',
      'Beatport',
      'Artistes à lier',
      'Sets à recrawler',
      'BPM à analyser',
      'Embeddings à vectoriser',
    ]) {
      expect(labels).toContain(l)
    }
    // Errors (period) + max duration kept…
    expect(labels).toContain('Erreurs (période)')
    expect(labels).toContain('Durée max observée')
    // …but no last-run tile per enrich task (the runs table covers them).
    expect(labels).not.toContain('Enrich Deezer')
    expect(labels).not.toContain('Enrich Beatport')
    expect(wrapper.findAll('.at-table tbody tr').length).toBe(2)
  })

  it('renders the status zone while the series are still loading (chart skeletons, no crash)', async () => {
    // Status resolves immediately; the series promise stays pending.
    apiMock.get.mockImplementation((url) => {
      if (url === '/api/admin/monitoring') {
        return Promise.resolve({ data: sampleStatusResponse() })
      }
      return new Promise(() => {})
    })
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    // The status-driven zone is already rendered (tiles, runs table).
    expect(wrapper.findAllComponents(StatTile).length).toBeGreaterThan(0)
    expect(wrapper.find('.at-table').exists()).toBe(true)

    // The chart sections show their own loading state — no chart mounted yet.
    expect(wrapper.findAllComponents(TimeSeriesChart)).toHaveLength(0)
    expect(wrapper.findAll('.state--chart').length).toBeGreaterThan(0)
    expect(wrapper.text()).toContain('Chargement des courbes…')

    // Series-derived tiles degrade to a placeholder instead of a bogus 0.
    expect(wrapper.text()).toContain('Erreurs (période)')
    expect(wrapper.text()).not.toContain('sur 0 runs')
  })

  it('changing the window refetches only the series; Rafraîchir refetches both', async () => {
    mockBoth(sampleStatusResponse(), sampleSeriesResponse())
    const wrapper = mount(AdminMonitoring)
    await flushPromises()
    expect(callsTo('/api/admin/monitoring')).toHaveLength(1)
    expect(callsTo('/api/admin/monitoring/series')).toHaveLength(1)

    await wrapper.find('select.mon-select').setValue(7)
    await flushPromises()
    expect(callsTo('/api/admin/monitoring')).toHaveLength(1)
    expect(callsTo('/api/admin/monitoring/series')).toHaveLength(2)
    expect(callsTo('/api/admin/monitoring/series')[1][1]).toEqual({ params: { days: 7 } })

    await wrapper.find('.mon-refresh').trigger('click')
    await flushPromises()
    expect(callsTo('/api/admin/monitoring')).toHaveLength(2)
    expect(callsTo('/api/admin/monitoring/series')).toHaveLength(3)
  })

  it('renders without error and shows empty states when every series is empty', async () => {
    mockBoth(emptyStatusResponse(), emptySeriesResponse())
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    // No crash; still shows the five charts, each in their empty state.
    expect(wrapper.findAllComponents(TimeSeriesChart)).toHaveLength(5)
    expect(wrapper.text()).toContain('Aucune donnée sur la période.')
    // No lock chip, no run rows (empty state instead of the .at-* table body).
    expect(wrapper.find('.lock-chip').exists()).toBe(false)
    expect(wrapper.find('.at-table').exists()).toBe(false)
    expect(wrapper.find('.at-empty').exists()).toBe(true)
    // Tiles still render with an em-dash placeholder for missing values.
    expect(wrapper.findAllComponents(StatTile).length).toBeGreaterThan(0)
  })

  // ── E3 L4 — Santé Beatport + statut « degraded » ──
  const healthyBeatport = () => ({
    auth: {
      last_login_at: new Date(Date.now() - 2 * 3600 * 1000).toISOString(),
      last_refresh_at: new Date(Date.now() - 10 * 60 * 1000).toISOString(),
      last_error: null,
      last_error_at: null,
      consecutive_failures: 0,
      circuit_open_until: null,
      token_expires_at: new Date(Date.now() + 3600 * 1000).toISOString(),
    },
    calls_today: 1234,
    daily_cap: 5000,
    last_24h: {
      runs: 18,
      total: 9900,
      enriched: 4000,
      not_found: 5800,
      errors: 100,
      aborted_runs: 1,
      degraded_runs: 2,
    },
    match_rate_7d: 0.4123,
  })
  const healthSection = (w) => w.find('.bp-health')
  // fr-FR grouping uses (narrow) no-break spaces — normalise for assertions.
  const norm = (t) => t.replace(/\s/g, ' ')

  it('renders the Santé Beatport section from beatport_health (nominal)', async () => {
    const status = sampleStatusResponse()
    status.beatport_health = healthyBeatport()
    mockBoth(status, sampleSeriesResponse())
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    const sec = healthSection(wrapper)
    expect(sec.exists()).toBe(true)
    const text = norm(sec.text())
    expect(text).toContain('Santé Beatport')
    expect(text).toContain('il y a 2 h') // last login
    expect(text).toContain('refresh il y a 10 min')
    expect(text).toContain('1 234 / 5 000')
    expect(text).toContain('25 % du plafond')
    expect(text).toContain('18') // runs 24 h
    expect(text).toContain('1 interrompus · 2 dégradés')
    expect(text).toContain('4 000 enrichis · 5 800 introuvables · 100 erreurs')
    expect(text).toContain('41,2 %')
    // No recent error tile, no circuit banner, no unknown state.
    expect(text).not.toContain('Dernière erreur')
    expect(sec.find('.bp-circuit').exists()).toBe(false)
    expect(sec.find('.bp-unknown').exists()).toBe(false)
  })

  it('shows an unknown state when beatport_health is absent', async () => {
    mockBoth(sampleStatusResponse(), sampleSeriesResponse())
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    const sec = healthSection(wrapper)
    expect(sec.find('.bp-unknown').exists()).toBe(true)
    expect(sec.text()).toContain('État inconnu')
    // The rest of the page is untouched.
    expect(wrapper.findAllComponents(TimeSeriesChart)).toHaveLength(5)
  })

  it('degrades cleanly when auth is null and the Redis counters are missing', async () => {
    const status = sampleStatusResponse()
    status.beatport_health = {
      ...healthyBeatport(),
      auth: null,
      calls_today: null,
      match_rate_7d: null,
    }
    mockBoth(status, sampleSeriesResponse())
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    const text = norm(healthSection(wrapper).text())
    expect(text).toContain('Inconnue')
    expect(text).toContain('état d’authentification illisible')
    expect(text).toContain('compteur indisponible')
    expect(text).toContain('aucune donnée')
    expect(healthSection(wrapper).find('.bp-circuit').exists()).toBe(false)
  })

  it('highlights an open circuit with its reopening time and the recent error', async () => {
    const reopen = new Date(Date.now() + 30 * 60 * 1000)
    const status = sampleStatusResponse()
    const bh = healthyBeatport()
    bh.auth = {
      ...bh.auth,
      last_error: 'login failed: 403 Just a moment',
      last_error_at: new Date(Date.now() - 5 * 60 * 1000).toISOString(),
      consecutive_failures: 3,
      circuit_open_until: reopen.toISOString(),
    }
    status.beatport_health = bh
    mockBoth(status, sampleSeriesResponse())
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    const sec = healthSection(wrapper)
    const banner = sec.find('.bp-circuit')
    expect(banner.exists()).toBe(true)
    expect(banner.attributes('role')).toBe('alert')
    const p = (n) => String(n).padStart(2, '0')
    expect(banner.text()).toContain(`${p(reopen.getHours())}:${p(reopen.getMinutes())}`)
    expect(sec.text()).toContain('Dernière erreur')
    expect(sec.text()).toContain('login failed: 403 Just a moment · 3 échecs consécutifs')
  })

  it('renders a degraded last run with a warn pill, and counts degraded runs', async () => {
    const status = sampleStatusResponse()
    status.status.last_runs[1] = {
      task_type: 'enrich_beatport',
      source: 'beatport',
      status: 'degraded',
      started_at: '2026-07-22T06:00:00Z',
      finished_at: '2026-07-22T06:50:00Z',
      duration_ms: 3000000,
    }
    const series = sampleSeriesResponse()
    series.throughput_series[1].degraded = 1
    mockBoth(status, series)
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    const pill = wrapper.find('.at-table .at-pill--warn')
    expect(pill.exists()).toBe(true)
    expect(pill.text()).toContain('Dégradé')
    expect(wrapper.text()).toContain('· 1 dégradés')
  })

  it('shows an error state when the status fetch fails', async () => {
    apiMock.get.mockRejectedValue(new Error('boom'))
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    expect(wrapper.text()).toContain('Impossible de charger le monitoring.')
    expect(wrapper.findComponent(TimeSeriesChart).exists()).toBe(false)
  })

  it('keeps the status zone and shows a per-section error when only the series fetch fails', async () => {
    apiMock.get.mockImplementation((url) => {
      if (url === '/api/admin/monitoring') {
        return Promise.resolve({ data: sampleStatusResponse() })
      }
      return Promise.reject(new Error('series boom'))
    })
    const wrapper = mount(AdminMonitoring)
    await flushPromises()

    // The zone renders from the status; the chart sections carry the error.
    expect(wrapper.findAllComponents(StatTile).length).toBeGreaterThan(0)
    expect(wrapper.findAllComponents(TimeSeriesChart)).toHaveLength(0)
    expect(wrapper.text()).toContain('Impossible de charger les courbes.')
    expect(wrapper.text()).not.toContain('Impossible de charger le monitoring.')
  })
})
