import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// D13-L3 : l'Aperçu devient une boîte de réception — 6 cartes « À revoir » (C14.d +1) (renvois
// seuls, AUCUN job) + une section « Santé » alimentée par son propre fetch de
// /api/admin/monitoring. Ce fichier remplace LÉGITIMEMENT l'ancien test 12 cartes /
// jobs POST : ces cartes et runJob ont été retirés par la consigne.
const { apiMock } = vi.hoisted(() => ({ apiMock: { post: vi.fn(), get: vi.fn() } }))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))

import AdminOverview from '../../components/admin/AdminOverview.vue'

// 3 files en attente (sets 158 · playlists 12 · mappings 4), 3 à jour (flags, chaînes, DLQ).
function backlogFixture() {
  return {
    captured_at: '2026-08-06T11:30:00Z',
    beatport: { pending: 2607, total_missing: 65722, abandoned: 14 },
    deezer: { pending: 0, total_missing: 29403, abandoned: 78 },
    artists: { to_link: 5, no_artwork: 2990 },
    sets: { recrawl: 501, flags_pending: 158 },
    artist_flags: { pending: 0 },
    genres: { unclassified: 42031, mappings_unmapped: 4 },
    catalog: { bpm_missing: 1234 },
    crawl: { playlists_due: 56, dlq: 0 },
    playlists: { candidates_pending: 12 },
    channels: { proposals_pending: 0 },
  }
}

// Monitoring nominal : auth Beatport saine, aucun run en échec.
function monitoringFixture() {
  return {
    status: {
      last_runs: [
        { task_type: 'enrich_catalog', source: 'deezer', status: 'success' },
        { task_type: 'enrich_beatport', source: 'beatport', status: 'running' },
      ],
      latest_snapshot: null,
      snapshot_stale: false,
    },
    integrity: null,
    beatport_health: {
      auth: {
        last_login_at: '2026-08-06T09:00:00Z',
        last_refresh_at: '2026-08-06T11:00:00Z',
        last_error: null,
        last_error_at: null,
        consecutive_failures: 0,
        circuit_open_until: null,
        token_expires_at: null,
      },
      calls_today: 100,
      daily_cap: 37000,
      last_24h: {
        runs: 18,
        total: 9000,
        enriched: 4000,
        not_found: 5000,
        errors: 0,
        // Plafond quotidien atteint = arrêt attendu → jamais une alerte.
        aborted_runs: 2,
        degraded_runs: 0,
      },
      match_rate_7d: 0.42,
    },
  }
}

const norm = (s) => s.replace(/\s/g, '')

async function mountOverview(props = {}, monitoring = monitoringFixture()) {
  if (monitoring instanceof Error) apiMock.get.mockRejectedValue(monitoring)
  else apiMock.get.mockResolvedValue({ data: monitoring })
  const wrapper = mount(AdminOverview, {
    props: { backlog: backlogFixture(), loading: false, error: false, ...props },
  })
  await flushPromises()
  return wrapper
}

const cardByTitle = (w, title) => w.findAll('.oc-card').find((c) => c.text().includes(title))
const alertById = (w, text) => w.findAll('.oh-alert').find((a) => a.text().includes(text))

describe('AdminOverview', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
    apiMock.post.mockReset()
  })

  it('renders only the 6 « À revoir » cards, no auto-draining backlog', async () => {
    const wrapper = await mountOverview()
    expect(wrapper.findAll('.oc-card')).toHaveLength(6)
    const text = wrapper.text()
    for (const title of [
      'Flags en attente',
      'Set-flags en attente',
      'Playlists candidates',
      'Chaînes à valider',
      'Mappings non mappés',
      "File d'échec (DLQ)",
    ]) {
      expect(text).toContain(title)
    }
    // Les backlogs qui se vident tout seuls ne sont plus ici.
    expect(text).not.toContain('Tracks à enrichir')
    expect(text).not.toContain('À analyser (BPM)')
    expect(text).not.toContain('Sans pochette')
    expect(text).not.toContain('À recrawler')
    expect(text).not.toContain('Tracks non classées')
    expect(text).not.toContain('Playlists dues')
    // Aucune carte étiquetée Beatport.
    expect(wrapper.findAll('.oc-eyebrow').map((e) => e.text())).not.toContain('Beatport')
  })

  it('splits cards by their own counter and writes the synthesis line', async () => {
    const wrapper = await mountOverview()
    expect(wrapper.findAll('.oc-card--backlog')).toHaveLength(3)
    expect(wrapper.findAll('.oc-card--ok')).toHaveLength(3)
    expect(norm(cardByTitle(wrapper, 'Playlists candidates').find('.oc-value').text())).toBe('12')
    // 158 + 12 + 4 = 174 éléments dans 3 files.
    expect(wrapper.find('.oc-summary-line').text()).toBe('174 éléments à revoir dans 3 files.')
    expect(wrapper.find('.oc-snapshot').text()).toMatch(/Snapshot \d{2}\/\d{2} · \d{2}:\d{2}/)
  })

  it('labels the artist-flags card in flags, not merge pairs', async () => {
    const backlog = backlogFixture()
    backlog.artist_flags.pending = 7
    const wrapper = await mountOverview({ backlog })
    const card = cardByTitle(wrapper, 'Flags en attente')
    expect(card.find('.oc-unit').text()).toBe('flags')
    expect(card.find('.oc-context').text()).toBe("noms d'artistes à découper ou garder")
    expect(card.text()).not.toContain('fusions à valider')
  })

  it('reads « Rien à revoir. » when every queue is empty', async () => {
    const clean = backlogFixture()
    clean.sets.flags_pending = 0
    clean.genres.mappings_unmapped = 0
    clean.playlists.candidates_pending = 0
    const wrapper = await mountOverview({ backlog: clean })
    expect(wrapper.findAll('.oc-card--ok')).toHaveLength(6)
    expect(wrapper.find('.oc-summary-line').text()).toBe('Rien à revoir.')
  })

  it.each([
    ['Flags en attente', 'artists/flags'],
    ['Set-flags en attente', 'sets'],
    ['Playlists candidates', 'sources/playlists'],
    ['Chaînes à valider', 'sources/channels'],
    ['Mappings non mappés', 'genres'],
    ["File d'échec (DLQ)", 'system/dlq'],
  ])('card « %s » navigates to %s', async (title, target) => {
    const wrapper = await mountOverview()
    await cardByTitle(wrapper, title).find('button').trigger('click')
    expect(wrapper.emitted('navigate').at(-1)).toEqual([target])
  })

  it('counts the channel proposals awaiting a decision (C14.d)', async () => {
    const backlog = backlogFixture()
    backlog.channels.proposals_pending = 9
    const wrapper = await mountOverview({ backlog })
    const card = cardByTitle(wrapper, 'Chaînes à valider')
    expect(card.classes()).toContain('oc-card--backlog')
    expect(norm(card.find('.oc-value').text())).toBe('9')
    expect(card.find('.oc-unit').text()).toBe('propositions')
    // 158 + 12 + 9 + 4 = 183 éléments dans 4 files.
    expect(wrapper.find('.oc-summary-line').text()).toBe('183 éléments à revoir dans 4 files.')
  })

  it('renders the unknown regime for a null DLQ (Redis down), excluded from the count', async () => {
    const b = backlogFixture()
    b.crawl.dlq = null
    const wrapper = await mountOverview({ backlog: b })
    const dlq = cardByTitle(wrapper, "File d'échec")
    expect(dlq.classes()).toContain('oc-card--unknown')
    expect(dlq.find('.oc-unknown').text()).toBe('—')
    expect(dlq.find('.oc-check').exists()).toBe(false)
    expect(dlq.text()).toContain('Redis injoignable')
    expect(wrapper.find('.oc-summary-line').text()).toBe('174 éléments à revoir dans 3 files.')
    // Pas d'alerte DLQ sur un compteur inconnu.
    expect(alertById(wrapper, "file d'échec")).toBeUndefined()
  })

  it('never offers a job: no POST on any click', async () => {
    const b = backlogFixture()
    b.crawl.dlq = 3
    const wrapper = await mountOverview({ backlog: b })
    for (const btn of wrapper.findAll('button')) await btn.trigger('click')
    await flushPromises()
    expect(apiMock.post).not.toHaveBeenCalled()
    expect(wrapper.find('.oc-job').exists()).toBe(false)
  })

  it('loads /api/admin/monitoring itself and shows « Tout est nominal » with no alert', async () => {
    const wrapper = await mountOverview()
    expect(apiMock.get).toHaveBeenCalledWith('/api/admin/monitoring')
    expect(wrapper.findAll('.oh-alert')).toHaveLength(0)
    expect(wrapper.find('.oh-nominal').text()).toContain('Tout est nominal')
  })

  it('raises a Beatport alert on an open circuit → system/health', async () => {
    const m = monitoringFixture()
    m.beatport_health.auth.circuit_open_until = new Date(Date.now() + 3600e3).toISOString()
    const wrapper = await mountOverview({}, m)
    const alert = alertById(wrapper, 'Beatport')
    expect(alert.classes()).toContain('oh-alert--neg')
    expect(alert.text()).toContain('Circuit ouvert')
    await alert.find('button').trigger('click')
    expect(wrapper.emitted('navigate').at(-1)).toEqual(['system/health'])
  })

  it('raises a Beatport alert on consecutive auth failures, unreadable auth, or degraded runs', async () => {
    const failures = monitoringFixture()
    failures.beatport_health.auth.consecutive_failures = 2
    let wrapper = await mountOverview({}, failures)
    expect(alertById(wrapper, 'Beatport').text()).toContain("2 échecs d'authentification")
    expect(alertById(wrapper, 'Beatport').classes()).toContain('oh-alert--warn')

    const unreadable = monitoringFixture()
    unreadable.beatport_health.auth = null
    wrapper = await mountOverview({}, unreadable)
    expect(alertById(wrapper, 'Beatport').text()).toContain("État d'authentification illisible")

    const degraded = monitoringFixture()
    degraded.beatport_health.last_24h.degraded_runs = 3
    wrapper = await mountOverview({}, degraded)
    expect(alertById(wrapper, 'Beatport').text()).toContain('3 runs dégradés sur 24 h')
  })

  it('does not raise a Beatport alert when beatport_health is absent', async () => {
    const m = monitoringFixture()
    delete m.beatport_health
    const wrapper = await mountOverview({}, m)
    expect(alertById(wrapper, 'Beatport')).toBeUndefined()
    expect(wrapper.find('.oh-nominal').exists()).toBe(true)
  })

  it('raises a failing-runs alert listing error/degraded last runs → system/logs', async () => {
    const m = monitoringFixture()
    m.status.last_runs.push(
      { task_type: 'compute_trends', source: null, status: 'error' },
      { task_type: 'crawl_radar', source: null, status: 'degraded' },
    )
    const wrapper = await mountOverview({}, m)
    const alert = alertById(wrapper, 'tâches en échec')
    expect(alert.classes()).toContain('oh-alert--neg')
    expect(alert.text()).toContain('Tendances (erreur)')
    expect(alert.text()).toContain('Crawl playlists (dégradé)')
    await alert.find('button').trigger('click')
    expect(wrapper.emitted('navigate').at(-1)).toEqual(['system/logs'])
  })

  it('raises a DLQ alert when the dead-letter queue is not empty → system/dlq', async () => {
    const b = backlogFixture()
    b.crawl.dlq = 7
    const wrapper = await mountOverview({ backlog: b })
    const alert = alertById(wrapper, "file d'échec")
    expect(alert.text()).toContain("7 entrées en file d'échec")
    await alert.find('button').trigger('click')
    expect(wrapper.emitted('navigate').at(-1)).toEqual(['system/dlq'])
    expect(wrapper.find('.oh-nominal').exists()).toBe(false)
  })

  it('raises a stale-sampler alert only when status.snapshot_stale is true → system/health', async () => {
    const stale = monitoringFixture()
    stale.status.snapshot_stale = true
    stale.status.snapshot_age_seconds = 3 * 3600 + 120
    let wrapper = await mountOverview({}, stale)
    const alert = alertById(wrapper, 'Échantillonneur horaire arrêté')
    expect(alert.classes()).toContain('oh-alert--warn')
    expect(alert.text()).toContain('Dernier instantané il y a 3 h')
    expect(alert.text()).toContain("les compteurs de l'Aperçu peuvent être périmés")
    await alert.find('button').trigger('click')
    expect(wrapper.emitted('navigate').at(-1)).toEqual(['system/health'])

    // Aucun snapshot du tout : âge null → libellé dédié.
    const none = monitoringFixture()
    none.status.snapshot_stale = true
    none.status.snapshot_age_seconds = null
    wrapper = await mountOverview({}, none)
    expect(alertById(wrapper, 'Échantillonneur').text()).toContain('Aucun instantané enregistré')

    // false → rien.
    wrapper = await mountOverview()
    expect(alertById(wrapper, 'Échantillonneur')).toBeUndefined()
    expect(wrapper.find('.oh-nominal').exists()).toBe(true)

    // Champ absent → rien.
    const absent = monitoringFixture()
    delete absent.status.snapshot_stale
    wrapper = await mountOverview({}, absent)
    expect(alertById(wrapper, 'Échantillonneur')).toBeUndefined()
    expect(wrapper.find('.oh-nominal').exists()).toBe(true)
  })

  it('keeps « À revoir » intact when the monitoring fetch fails', async () => {
    const wrapper = await mountOverview({}, new Error('boom'))
    expect(wrapper.find('.oh-unavailable').exists()).toBe(true)
    expect(wrapper.find('.oh-nominal').exists()).toBe(false)
    expect(wrapper.findAll('.oc-card')).toHaveLength(6)
    expect(wrapper.find('.oc-summary-line').text()).toBe('174 éléments à revoir dans 3 files.')
    // Réessayer relance le seul fetch santé.
    apiMock.get.mockResolvedValue({ data: monitoringFixture() })
    await wrapper.find('.oh-unavailable .oc-link').trigger('click')
    await flushPromises()
    expect(wrapper.find('.oh-nominal').exists()).toBe(true)
  })

  it('keeps the Santé section when the backlog fails', async () => {
    const wrapper = await mountOverview({ backlog: null, error: true })
    expect(wrapper.find('.oc-error').exists()).toBe(true)
    expect(wrapper.find('.oc-grid').exists()).toBe(false)
    expect(wrapper.find('.oh-nominal').exists()).toBe(true)
    wrapper.find('.oc-error .btn').trigger('click')
    expect(wrapper.emitted('refresh')).toHaveLength(1)
  })

  it('Actualiser emits refresh and reloads the health status', async () => {
    const wrapper = await mountOverview()
    expect(apiMock.get).toHaveBeenCalledTimes(1)
    await wrapper.find('.oc-refresh').trigger('click')
    await flushPromises()
    expect(wrapper.emitted('refresh')).toHaveLength(1)
    expect(apiMock.get).toHaveBeenCalledTimes(2)
  })

  it('shows 6 skeleton cards on first load (no backlog yet)', async () => {
    const wrapper = await mountOverview({ backlog: null, loading: true })
    expect(wrapper.findAll('.oc-card--skel')).toHaveLength(6)
    expect(wrapper.find('.oc-value').exists()).toBe(false)
  })
})
