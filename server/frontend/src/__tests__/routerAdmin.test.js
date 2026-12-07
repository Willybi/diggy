import { describe, it, expect, vi } from 'vitest'

// D13-L6 : routage admin réel (router.js non mocké). Les vues sont stubbées pour ne
// charger aucun chunk réel ; le store auth est mocké (connecté) pour passer la garde.
vi.mock('../views/HubView.vue', () => ({ default: { template: '<div />' } }))
vi.mock('../views/AdminView.vue', () => ({
  default: { name: 'AdminViewStub', template: '<div />' },
}))
vi.mock('../stores/auth', () => ({
  useAuthStore: () => ({ isAuthenticated: true }),
}))

import router, { lazyLoaderByPath } from '../router.js'

describe('admin routing (D13)', () => {
  it('redirects /admin to /admin/overview', async () => {
    await router.push('/admin')
    expect(router.currentRoute.value.fullPath).toBe('/admin/overview')
  })

  it.each([
    ['/admin/cohorte', '/admin/artists/cohort'],
    ['/admin/channels', '/admin/sources/channels'],
    ['/admin/playlists', '/admin/sources/playlists'],
    ['/admin/enrichment', '/admin/system/maintenance'],
    ['/admin/observability', '/admin/system/health'],
  ])('redirects the legacy tab %s to %s', async (from, to) => {
    await router.push(from)
    expect(router.currentRoute.value.fullPath).toBe(to)
  })

  it('routes /admin/:tab/:sub? to AdminView with both params', async () => {
    await router.push('/admin/system/dlq')
    const r = router.currentRoute.value
    expect(r.params).toEqual({ tab: 'system', sub: 'dlq' })
    await router.push('/admin/sets')
    expect(router.currentRoute.value.params.tab).toBe('sets')
    expect(router.currentRoute.value.params.sub ?? '').toBe('')
  })

  it('still resolves the /admin nav prefetch to the AdminView loader', async () => {
    const loader = lazyLoaderByPath.get('/admin')
    expect(typeof loader).toBe('function')
    expect(loader).toBe(lazyLoaderByPath.get('/admin/:tab/:sub?'))
    const mod = await loader()
    expect(mod.default.name).toBe('AdminViewStub')
  })
})
