import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'

// D13-L6 : l'IA admin passe de 9 onglets plats à 6 onglets dont 3 portent des
// sous-onglets, adressés par `/admin/:tab/:sub?`. Ce fichier remplace LÉGITIMEMENT
// l'ancien test 9-onglets — l'IA a volontairement changé (Cohorte → Artistes,
// Chaînes + Playlists → Sources, Enrichissement + Observabilité → Système, un seul
// composant de contenu monté à la fois).
//
// AdminView lit onglet/sous-onglet dans la route, pousse au clic d'onglet ou sur
// l'événement `navigate` de l'Aperçu, et `replace` vers le premier sous-onglet quand
// il manque → on mocke vue-router (useRoute/useRouter, pattern LoginCallbackView).
// vue-router étant mocké, <RouterLink> ne se résout pas : RouterLinkStub est
// enregistré via `global.components` (cf. pitfall Vitest de CLAUDE.md). On mocke
// aussi l'API (fetch backlog du montage) et on stub les panneaux.
const { apiMock } = vi.hoisted(() => ({ apiMock: { get: vi.fn() } }))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))

const { routeState, pushMock, replaceMock } = vi.hoisted(() => ({
  routeState: { value: { params: {} } },
  pushMock: vi.fn(),
  replaceMock: vi.fn(),
}))
vi.mock('vue-router', () => ({
  useRoute: () => routeState.value,
  useRouter: () => ({ push: pushMock, replace: replaceMock }),
}))

import AdminView from '../../views/AdminView.vue'
import AdminOverview from '../../components/admin/AdminOverview.vue'

function backlogFixture() {
  return {
    captured_at: '2026-08-06T11:30:00Z',
    beatport: { pending: 2607, total_missing: 65722, abandoned: 14 },
    deezer: { pending: 0, total_missing: 29403, abandoned: 78 },
    artists: { to_link: 5, no_artwork: 2990 },
    sets: { recrawl: 501, flags_pending: 158 },
    artist_flags: { pending: 0 },
    genres: { unclassified: 42031, mappings_unmapped: 0 },
    crawl: { playlists_due: 56, dlq: 0 },
    playlists: { candidates_pending: 0 },
  }
}

// Chaque panneau est stubbé par un div identifiable.
const STUBS = {
  AdminOverview: { template: '<div class="stub-overview"></div>' },
  AdminArtists: { template: '<div class="stub-artists"></div>' },
  AdminFlags: { template: '<div class="stub-flags"></div>' },
  AdminCohort: { template: '<div class="stub-cohort"></div>' },
  AdminChannels: { template: '<div class="stub-channels"></div>' },
  AdminPlaylists: { template: '<div class="stub-playlists"></div>' },
  AdminSets: { template: '<div class="stub-sets"></div>' },
  AdminGenres: { template: '<div class="stub-genres"></div>' },
  AdminMaintenance: { template: '<div class="stub-maintenance"></div>' },
  AdminMonitoring: { template: '<div class="stub-monitoring"></div>' },
  AdminCoverage: { template: '<div class="stub-coverage"></div>' },
  AdminCrawl: { template: '<div class="stub-crawl"></div>' },
  AdminDlq: { template: '<div class="stub-dlq"></div>' },
  AdminAuditLog: { template: '<div class="stub-audit"></div>' },
}
const ALL_STUB_CLASSES = Object.values(STUBS).map((s) => s.template.match(/stub-[a-z]+/)[0])

const norm = (s) => s.replace(/\s/g, '')
const tabByLabel = (wrapper, label) =>
  wrapper.findAll('.tab-btn').find((b) => b.text().includes(label))
const subByLabel = (wrapper, label) =>
  wrapper.findAll('.subtab-btn').find((b) => b.text().includes(label))

// `tab` non défini → route sans param → activeTab retombe sur « overview ».
async function mountView(tab, sub) {
  if (tab !== undefined) {
    routeState.value = { params: sub === undefined ? { tab } : { tab, sub } }
  }
  const wrapper = mount(AdminView, {
    global: { stubs: STUBS, components: { RouterLink: RouterLinkStub } },
  })
  await flushPromises()
  return wrapper
}

async function mountWithBacklog(mutate) {
  const b = backlogFixture()
  mutate(b)
  apiMock.get.mockReset()
  apiMock.get.mockResolvedValue({ data: b })
  return mountView()
}

describe('AdminView', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
    apiMock.get.mockResolvedValue({ data: backlogFixture() })
    pushMock.mockReset()
    replaceMock.mockReset()
    routeState.value = { params: {} }
  })

  it('fetches the backlog once on mount', async () => {
    await mountView()
    expect(apiMock.get).toHaveBeenCalledWith('/api/admin/backlog')
    expect(apiMock.get).toHaveBeenCalledTimes(1)
  })

  it('renders the 6 tabs of the IA in order', async () => {
    const wrapper = await mountView()
    // Le badge (Sets = 158 dans le fixture) est retiré du libellé comparé.
    const texts = wrapper.findAll('.tab-btn').map((b) => b.text().replace(/\s*\d+$/, ''))
    expect(texts).toEqual(['Aperçu', 'Artistes', 'Sets', 'Sources', 'Genres', 'Système'])
  })

  it('lands on the Aperçu tab by default (no tab param), without a sub-tab bar', async () => {
    const wrapper = await mountView()
    expect(wrapper.find('.stub-overview').exists()).toBe(true)
    expect(wrapper.findAll('.tab-btn')[0].classes()).toContain('active')
    expect(wrapper.find('.subtab-bar').exists()).toBe(false)
    expect(replaceMock).not.toHaveBeenCalled()
  })

  it('falls back to Aperçu for an unknown tab param', async () => {
    const wrapper = await mountView('does-not-exist')
    expect(wrapper.find('.stub-overview').exists()).toBe(true)
    expect(wrapper.findAll('.tab-btn')[0].classes()).toContain('active')
    expect(replaceMock).not.toHaveBeenCalled()
  })

  // Chaque (onglet, sous-onglet) monte EXACTEMENT un composant de contenu.
  it.each([
    ['overview', undefined, 'stub-overview'],
    ['artists', 'flags', 'stub-flags'],
    ['artists', 'deezer', 'stub-artists'],
    ['artists', 'cohort', 'stub-cohort'],
    ['sets', undefined, 'stub-sets'],
    ['sources', 'playlists', 'stub-playlists'],
    ['sources', 'channels', 'stub-channels'],
    ['genres', undefined, 'stub-genres'],
    ['system', 'health', 'stub-monitoring'],
    ['system', 'coverage', 'stub-coverage'],
    ['system', 'logs', 'stub-crawl'],
    ['system', 'dlq', 'stub-dlq'],
    ['system', 'audit', 'stub-audit'],
    ['system', 'maintenance', 'stub-maintenance'],
  ])('/admin/%s/%s mounts only %s', async (tab, sub, stub) => {
    const wrapper = await mountView(tab, sub)
    const mounted = ALL_STUB_CLASSES.filter((c) => wrapper.find(`.${c}`).exists())
    expect(mounted).toEqual([stub])
    expect(wrapper.find('.tab-btn.active').exists()).toBe(true)
    expect(replaceMock).not.toHaveBeenCalled()
  })

  it('renders the sub-tab bar of the active tab with real links', async () => {
    const wrapper = await mountView('system', 'dlq')
    const subs = wrapper.findAll('.subtab-btn')
    expect(subs.map((s) => s.text())).toEqual([
      'Santé',
      'Couverture',
      'Journaux',
      'DLQ',
      'Audit',
      'Maintenance',
    ])
    const links = wrapper.findAllComponents(RouterLinkStub)
    expect(links.map((l) => l.props('to'))).toEqual([
      '/admin/system/health',
      '/admin/system/coverage',
      '/admin/system/logs',
      '/admin/system/dlq',
      '/admin/system/audit',
      '/admin/system/maintenance',
    ])
    expect(subByLabel(wrapper, 'DLQ').classes()).toContain('active')
    expect(subByLabel(wrapper, 'DLQ').attributes('aria-current')).toBe('page')
    expect(subByLabel(wrapper, 'Santé').classes()).not.toContain('active')
  })

  it.each([
    ['artists', ['Flags', 'Liaison Deezer', 'Cohorte']],
    ['sources', ['Playlists', 'Chaînes YouTube']],
  ])('lists the sub-tabs of %s', async (tab, labels) => {
    const wrapper = await mountView(tab, undefined)
    expect(wrapper.findAll('.subtab-btn').map((s) => s.text())).toEqual(labels)
  })

  it('replaces to the first sub-tab when the sub is missing (and renders it)', async () => {
    const wrapper = await mountView('system')
    expect(replaceMock).toHaveBeenCalledWith('/admin/system/health')
    expect(wrapper.find('.stub-monitoring').exists()).toBe(true)
  })

  it('replaces to the first sub-tab when the sub is unknown', async () => {
    const wrapper = await mountView('artists', 'nope')
    expect(replaceMock).toHaveBeenCalledWith('/admin/artists/flags')
    expect(wrapper.find('.stub-flags').exists()).toBe(true)
  })

  it('ignores a sub given on a tab without sub-tabs', async () => {
    const wrapper = await mountView('genres', 'whatever')
    expect(wrapper.find('.stub-genres').exists()).toBe(true)
    expect(wrapper.find('.subtab-bar').exists()).toBe(false)
    expect(replaceMock).not.toHaveBeenCalled()
  })

  it('pushes the first sub-tab path when a tab with sub-tabs is clicked', async () => {
    const wrapper = await mountView()
    await tabByLabel(wrapper, 'Système').trigger('click')
    expect(pushMock).toHaveBeenCalledWith('/admin/system/health')
  })

  it('pushes /admin/:tab when a tab without sub-tabs is clicked', async () => {
    const wrapper = await mountView()
    await tabByLabel(wrapper, 'Sets').trigger('click')
    expect(pushMock).toHaveBeenCalledWith('/admin/sets')
  })

  it('does not re-push when the already-active tab is clicked', async () => {
    const wrapper = await mountView()
    await tabByLabel(wrapper, 'Aperçu').trigger('click')
    expect(pushMock).not.toHaveBeenCalled()
  })

  // Nav PROGRAMMATIQUE (une carte de renvoi de l'Aperçu émet `navigate` avec un
  // chemin 'tab' ou 'tab/sub'). Le smooth-scroll a besoin du layout → non asserté.
  it('pushes a tab/sub path on a programmatic navigate', async () => {
    const wrapper = await mountView()
    wrapper.findComponent(AdminOverview).vm.$emit('navigate', 'system/dlq')
    await flushPromises()
    expect(pushMock).toHaveBeenCalledWith('/admin/system/dlq')
  })

  it('pushes a bare tab path on a programmatic navigate', async () => {
    const wrapper = await mountView()
    wrapper.findComponent(AdminOverview).vm.$emit('navigate', 'sets')
    await flushPromises()
    expect(pushMock).toHaveBeenCalledWith('/admin/sets')
  })

  // Un badge ne compte QUE les files d'action humaine (flags artistes, set-flags de
  // dédup, playlists candidates, DLQ). Le fixture a seulement sets.flags_pending=158.
  it('badges only the human-action queues', async () => {
    const wrapper = await mountView()
    expect(norm(tabByLabel(wrapper, 'Sets').find('.tab-badge').text())).toBe('158')
    expect(wrapper.findAll('.tab-badge')).toHaveLength(1)
    for (const label of ['Aperçu', 'Artistes', 'Sources', 'Genres', 'Système']) {
      expect(tabByLabel(wrapper, label).find('.tab-badge').exists()).toBe(false)
    }
  })

  it('badges Artistes and its Flags sub-tab with artist_flags.pending', async () => {
    const b = backlogFixture()
    b.artist_flags.pending = 12
    apiMock.get.mockReset()
    apiMock.get.mockResolvedValue({ data: b })
    const wrapper = await mountView('artists', 'cohort')
    expect(norm(tabByLabel(wrapper, 'Artistes').find('.tab-badge').text())).toBe('12')
    expect(norm(subByLabel(wrapper, 'Flags').find('.tab-badge').text())).toBe('12')
    expect(subByLabel(wrapper, 'Cohorte').find('.tab-badge').exists()).toBe(false)
    expect(subByLabel(wrapper, 'Liaison Deezer').find('.tab-badge').exists()).toBe(false)
  })

  it('badges Sources and its Playlists sub-tab with playlists.candidates_pending', async () => {
    const b = backlogFixture()
    b.playlists.candidates_pending = 49
    apiMock.get.mockReset()
    apiMock.get.mockResolvedValue({ data: b })
    const wrapper = await mountView('sources', 'channels')
    expect(norm(tabByLabel(wrapper, 'Sources').find('.tab-badge').text())).toBe('49')
    expect(norm(subByLabel(wrapper, 'Playlists').find('.tab-badge').text())).toBe('49')
    // Clé channels absente du backlog → aucun badge sur le sous-onglet Chaînes.
    expect(subByLabel(wrapper, 'Chaînes YouTube').find('.tab-badge').exists()).toBe(false)
  })

  // C14.d : la clé channels absente du fixture ci-dessus = aucun badge Chaînes.
  it('badges Sources with candidates + channel proposals, Chaînes YouTube with proposals', async () => {
    const b = backlogFixture()
    b.playlists.candidates_pending = 49
    b.channels = { proposals_pending: 8 }
    apiMock.get.mockReset()
    apiMock.get.mockResolvedValue({ data: b })
    const wrapper = await mountView('sources', 'playlists')
    expect(norm(tabByLabel(wrapper, 'Sources').find('.tab-badge').text())).toBe('57')
    expect(norm(subByLabel(wrapper, 'Playlists').find('.tab-badge').text())).toBe('49')
    expect(norm(subByLabel(wrapper, 'Chaînes YouTube').find('.tab-badge').text())).toBe('8')
  })

  it('badges Sources with channel proposals alone when no playlist candidate waits', async () => {
    const b = backlogFixture()
    b.playlists.candidates_pending = 0
    b.channels = { proposals_pending: 3 }
    apiMock.get.mockReset()
    apiMock.get.mockResolvedValue({ data: b })
    const wrapper = await mountView('sources', 'channels')
    expect(norm(tabByLabel(wrapper, 'Sources').find('.tab-badge').text())).toBe('3')
    expect(subByLabel(wrapper, 'Playlists').find('.tab-badge').exists()).toBe(false)
    expect(norm(subByLabel(wrapper, 'Chaînes YouTube').find('.tab-badge').text())).toBe('3')
  })

  it('badges Système and its DLQ sub-tab with the DLQ count', async () => {
    const b = backlogFixture()
    b.crawl.dlq = 7
    apiMock.get.mockReset()
    apiMock.get.mockResolvedValue({ data: b })
    const wrapper = await mountView('system', 'health')
    expect(norm(tabByLabel(wrapper, 'Système').find('.tab-badge').text())).toBe('7')
    expect(norm(subByLabel(wrapper, 'DLQ').find('.tab-badge').text())).toBe('7')
    expect(subByLabel(wrapper, 'Santé').find('.tab-badge').exists()).toBe(false)
  })

  it('abbreviates a large action-queue badge above 9 999', async () => {
    const wrapper = await mountWithBacklog((b) => {
      b.sets.flags_pending = 42031
    })
    expect(tabByLabel(wrapper, 'Sets').find('.tab-badge').text()).toBe('42,0 k')
  })

  it('hides a badge whose count is 0', async () => {
    const wrapper = await mountWithBacklog((b) => {
      b.sets.flags_pending = 0
    })
    expect(tabByLabel(wrapper, 'Sets').find('.tab-badge').exists()).toBe(false)
  })

  it('treats a null DLQ (Redis down) as 0 on Système and DLQ', async () => {
    const b = backlogFixture()
    b.crawl.dlq = null
    apiMock.get.mockReset()
    apiMock.get.mockResolvedValue({ data: b })
    const wrapper = await mountView('system', 'dlq')
    expect(tabByLabel(wrapper, 'Système').find('.tab-badge').exists()).toBe(false)
    expect(subByLabel(wrapper, 'DLQ').find('.tab-badge').exists()).toBe(false)
  })

  it('shows no badges (tabs nor sub-tabs) while the backlog is not loaded', async () => {
    apiMock.get.mockReset()
    apiMock.get.mockRejectedValue(new Error('boom'))
    const wrapper = await mountView('system', 'dlq')
    expect(wrapper.findAll('.tab-badge')).toHaveLength(0)
  })
})
