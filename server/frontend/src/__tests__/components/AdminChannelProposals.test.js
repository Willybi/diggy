import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

// C14.d L8 : bloc « À valider » de Sources › Chaînes. Parle à
// GET /api/admin/channels/proposals + POST …/{id}/accept|reject (mockés). Le store
// toast est mocké : seules les erreurs 4xx y passent (l'intercepteur api toaste déjà
// les 5xx).
const { apiMock, toastShow } = vi.hoisted(() => ({
  apiMock: { get: vi.fn(), post: vi.fn() },
  toastShow: vi.fn(),
}))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))
vi.mock('../../stores/toast.js', () => ({ useToast: () => ({ show: toastShow }) }))

import AdminChannelProposals from '../../components/admin/AdminChannelProposals.vue'
import { channelProposalReasonFr } from '../../components/admin/adminLabels.js'

function artistProposal(over = {}) {
  return {
    id: 1,
    subject_kind: 'artist',
    subject_key: 'artist:42',
    artist_id: 42,
    artist_name: 'Peggy Gou',
    tier: 1,
    org_name: null,
    proposal_kind: 'link',
    platform: 'youtube',
    proposed_external_id: 'UCpeggy',
    proposed_name: 'Peggy Gou',
    current_channel_id: null,
    current_channel: null,
    decision: 'review',
    reason: 'sources_disagree',
    sources: {
      wikidata: ['UCpeggy'],
      musicbrainz: [],
      discogs: ['UCother'],
      sets: { exact: 'UCpeggy', included: null, guard: null, groups: [] },
      channels: { UCpeggy: { title: 'Peggy Gou', subscribers: 125000, video_count: 80 } },
    },
    state: 'pending',
    ...over,
  }
}

function organizerProposal(over = {}) {
  return {
    id: 2,
    subject_kind: 'organizer',
    subject_key: 'org:boiler room',
    artist_id: null,
    artist_name: null,
    tier: null,
    org_name: 'Boiler Room',
    proposal_kind: 'link',
    platform: 'youtube',
    proposed_external_id: 'UCboiler',
    proposed_name: 'Boiler Room',
    current_channel_id: null,
    current_channel: null,
    decision: 'review',
    reason: 'organizer',
    sources: { n_artists: 120, n_videos: 340, dominant_share: 0.9 },
    state: 'pending',
    ...over,
  }
}

function replaceProposal(over = {}) {
  return artistProposal({
    id: 3,
    artist_id: 77,
    artist_name: 'Ben UFO',
    tier: 2,
    proposal_kind: 'replace',
    proposed_external_id: 'UCbenufo',
    proposed_name: 'Ben UFO',
    current_channel_id: 9,
    current_channel: { id: 9, external_id: 'UCtopic', name: 'Ben UFO - Topic', watched: true },
    reason: 'existing_topic_vevo',
    sources: { wikidata: ['UCbenufo'], musicbrainz: ['UCbenufo'], discogs: [] },
    ...over,
  })
}

function primeGet(items = [artistProposal()]) {
  apiMock.get.mockResolvedValue({ data: { total: items.length, items } })
}

async function mountProposals() {
  const wrapper = mount(AdminChannelProposals)
  await flushPromises()
  return wrapper
}

const btnByText = (scope, text) => scope.findAll('button').find((b) => b.text() === text)

describe('AdminChannelProposals', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
    apiMock.post.mockReset()
    toastShow.mockReset()
  })

  it('fetches pending artist review proposals on mount (server pagination)', async () => {
    primeGet()
    await mountProposals()
    expect(apiMock.get).toHaveBeenCalledWith('/api/admin/channels/proposals', {
      params: { state: 'pending', decision: 'review', subject_kind: 'artist', page: 1, limit: 50 },
    })
  })

  it('renders an artist row: name, tier, proposed channel link, subscribers, badges, reason', async () => {
    primeGet()
    const wrapper = await mountProposals()
    const row = wrapper.find('.cpp-row')
    expect(row.text()).toContain('Peggy Gou')
    expect(row.text()).toContain('#42')
    expect(row.text()).toContain('T1')
    const link = row.find('a.cpp-yt-link')
    expect(link.attributes('href')).toBe('https://www.youtube.com/channel/UCpeggy')
    expect(link.attributes('target')).toBe('_blank')
    expect(row.find('.cpp-meta').text()).toMatch(/125\s000 abonnés/)
    // Seules les sources qui désignent la chaîne PROPOSÉE (Discogs pointe ailleurs).
    expect(row.findAll('.cpp-badge').map((b) => b.text())).toEqual(['Wikidata', 'Sets'])
    expect(row.find('.cpp-reason').text()).toBe(channelProposalReasonFr('sources_disagree'))
  })

  it('renders an organizer row with its set evidence', async () => {
    primeGet([organizerProposal()])
    const wrapper = await mountProposals()
    const row = wrapper.find('.cpp-row')
    expect(row.find('.cpp-kind').text()).toBe('Orga')
    expect(row.text()).toContain('Boiler Room')
    expect(row.text()).not.toContain('T1')
    expect(row.text()).toMatch(/120 artistes · 340 vidéos/)
    expect(row.findAll('.cpp-badge').map((b) => b.text())).toEqual(['Sets'])
    expect(row.find('.cpp-reason').text()).toBe(channelProposalReasonFr('organizer'))
  })

  it('renders a replacement as « current → proposed »', async () => {
    primeGet([replaceProposal()])
    const wrapper = await mountProposals()
    const row = wrapper.find('.cpp-row')
    expect(row.find('.cpp-current-name').text()).toBe('Ben UFO - Topic')
    expect(row.find('a.cpp-yt-link').attributes('href')).toBe(
      'https://www.youtube.com/channel/UCbenufo',
    )
    expect(row.findAll('.cpp-badge').map((b) => b.text())).toEqual(['Wikidata', 'MusicBrainz'])
    expect(row.find('.cpp-reason').text()).toBe('Chaîne actuelle « Topic » ou VEVO')
  })

  it('switches filters with a re-fetch (auto, organizers)', async () => {
    primeGet()
    const wrapper = await mountProposals()
    await btnByText(wrapper, 'Auto (shadow)').trigger('click')
    await flushPromises()
    expect(apiMock.get).toHaveBeenLastCalledWith('/api/admin/channels/proposals', {
      params: { state: 'pending', decision: 'auto', subject_kind: 'artist', page: 1, limit: 50 },
    })
    await btnByText(wrapper, 'Organisateurs').trigger('click')
    await flushPromises()
    expect(apiMock.get).toHaveBeenLastCalledWith('/api/admin/channels/proposals', {
      params: { state: 'pending', subject_kind: 'organizer', page: 1, limit: 50 },
    })
  })

  it.each([
    ['Accepter', '/api/admin/channels/proposals/1/accept', { watched: null }],
    ['Accepter sans surveiller', '/api/admin/channels/proposals/1/accept', { watched: false }],
    ['Refuser', '/api/admin/channels/proposals/1/reject', undefined],
  ])('« %s » posts to the right endpoint and drops the row', async (label, url, body) => {
    primeGet([artistProposal(), organizerProposal()])
    apiMock.post.mockResolvedValue({ data: {} })
    const wrapper = await mountProposals()
    await btnByText(wrapper.find('.cpp-row'), label).trigger('click')
    await flushPromises()
    expect(apiMock.post).toHaveBeenCalledWith(url, body)
    const rows = wrapper.findAll('.cpp-row')
    expect(rows).toHaveLength(1)
    expect(rows[0].text()).toContain('Boiler Room')
    expect(wrapper.emitted('decided')).toHaveLength(1)
    expect(toastShow).not.toHaveBeenCalled()
  })

  it('keeps the row and toasts the detail when the decision fails (4xx)', async () => {
    primeGet([artistProposal(), organizerProposal()])
    apiMock.post.mockRejectedValue({
      response: { status: 400, data: { detail: 'Proposition déjà décidée' } },
    })
    const wrapper = await mountProposals()
    await btnByText(wrapper.find('.cpp-row'), 'Accepter').trigger('click')
    await flushPromises()
    const rows = wrapper.findAll('.cpp-row')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('Peggy Gou')
    expect(toastShow).toHaveBeenCalledWith('Proposition déjà décidée')
    expect(wrapper.emitted('decided')).toBeUndefined()
  })

  it('does not double-toast a 5xx (already toasted by the api interceptor)', async () => {
    primeGet()
    apiMock.post.mockRejectedValue({ response: { status: 500, data: {} } })
    const wrapper = await mountProposals()
    await btnByText(wrapper.find('.cpp-row'), 'Refuser').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.cpp-row')).toHaveLength(1)
    expect(toastShow).not.toHaveBeenCalled()
  })

  it('shows the empty and error states', async () => {
    primeGet([])
    let wrapper = await mountProposals()
    expect(wrapper.find('.at-empty').text()).toBe('Aucune proposition.')
    apiMock.get.mockRejectedValue(new Error('boom'))
    wrapper = await mountProposals()
    expect(wrapper.find('.at-empty').text()).toBe('Erreur de chargement des propositions.')
  })
})

describe('channelProposalReasonFr', () => {
  it.each([
    'official',
    'sources_disagree',
    'discogs_only',
    'discogs_sets_agree',
    'sets_exact',
    'sets_exact_non_latin_title',
    'sets_exact_short_name',
    'sets_included',
    'existing_topic_vevo',
    'existing_disagrees',
  ])('has a French label for %s', (reason) => {
    const label = channelProposalReasonFr(reason)
    expect(label).not.toBe(reason)
    expect(label.length).toBeGreaterThan(0)
  })

  it('falls back to the raw key, and « — » when empty', () => {
    expect(channelProposalReasonFr('unknown_reason')).toBe('unknown_reason')
    expect(channelProposalReasonFr(null)).toBe('—')
  })
})
