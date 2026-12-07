import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const { apiMock } = vi.hoisted(() => ({ apiMock: { get: vi.fn(), delete: vi.fn() } }))
vi.mock('../../utils/api.js', () => ({ default: apiMock }))

import AdminDlq from '../../components/admin/AdminDlq.vue'

// D13-L4 — paginated read of the Celery dead-letter queue (GET /admin/dlq, fail-open
// on Redis) + an inline-confirmed purge (DELETE /admin/dlq, 503 when Redis is down).

const entry = (over = {}) => ({
  task_id: 'abc-123',
  task_name: 'workers.tasks.enrich_catalog_beatport',
  args: [550],
  kwargs: { genre_only: false },
  exception: 'OperationalError: deadlock detected',
  failed_at: '2026-12-06T10:15:00+00:00',
  raw: null,
  ...over,
})

const dlq = (items, total = items.length, available = true) => ({
  data: { available, total, items },
})

const clearButton = (w) => w.findAll('button').find((b) => b.text().includes('Vider la DLQ'))
const btnByText = (w, text) => w.findAll('button').find((b) => b.text() === text)

describe('AdminDlq', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
    apiMock.delete.mockReset()
  })

  it('fetches the first page and renders an entry with its payload', async () => {
    apiMock.get.mockResolvedValue(dlq([entry()]))
    const wrapper = mount(AdminDlq)
    await flushPromises()

    expect(apiMock.get).toHaveBeenCalledWith('/api/admin/dlq', {
      params: { page: 1, page_size: 50 },
    })
    const rows = wrapper.findAll('.at-table tbody tr')
    expect(rows).toHaveLength(1)
    expect(rows[0].text()).toContain('workers.tasks.enrich_catalog_beatport')
    const exc = rows[0].find('.at-err-msg')
    expect(exc.text()).toBe('OperationalError: deadlock detected')
    expect(exc.attributes('title')).toBe('OperationalError: deadlock detected')
    // args / kwargs / task_id live in the collapsible payload.
    const details = rows[0].find('details.at-details')
    expect(details.text()).toContain('abc-123')
    expect(details.text()).toContain('[550]')
    expect(details.text()).toContain('{"genre_only":false}')
    expect(wrapper.find('.at-count').text()).toBe('1')
  })

  it('shows an unparsable entry raw, as is', async () => {
    const raw = { task_id: null, task_name: null, args: null, kwargs: null, raw: 'not-json{' }
    apiMock.get.mockResolvedValue(dlq([raw]))
    const wrapper = mount(AdminDlq)
    await flushPromises()

    const row = wrapper.find('.at-table tbody tr')
    expect(row.find('.dq-raw').text()).toBe('not-json{')
    expect(row.text()).toContain('Entrée illisible')
    expect(row.find('details').exists()).toBe(false)
  })

  it('shows the Redis-unreachable state and no purge button', async () => {
    apiMock.get.mockResolvedValue(dlq([], null, false))
    const wrapper = mount(AdminDlq)
    await flushPromises()

    expect(wrapper.find('.at-empty').text()).toContain('Redis injoignable')
    expect(clearButton(wrapper)).toBeUndefined()
    expect(wrapper.find('.at-table').exists()).toBe(false)
  })

  it('shows the empty state and hides the purge button when the queue is empty', async () => {
    apiMock.get.mockResolvedValue(dlq([], 0))
    const wrapper = mount(AdminDlq)
    await flushPromises()

    expect(wrapper.find('.at-empty').text()).toBe('Aucune tâche en échec.')
    expect(clearButton(wrapper)).toBeUndefined()
  })

  it('shows a load error', async () => {
    apiMock.get.mockRejectedValue(new Error('boom'))
    const wrapper = mount(AdminDlq)
    await flushPromises()

    expect(wrapper.find('.at-empty').text()).toContain('Erreur de chargement')
  })

  it('asks for an inline confirmation, then DELETEs, reloads and reports the count', async () => {
    apiMock.get.mockResolvedValue(dlq([entry(), entry({ task_id: 'def' })], 2))
    const wrapper = mount(AdminDlq)
    await flushPromises()

    await clearButton(wrapper).trigger('click')
    expect(apiMock.delete).not.toHaveBeenCalled()
    expect(wrapper.find('.dq-confirm').exists()).toBe(true)

    apiMock.delete.mockResolvedValue({ data: { cleared: 2 } })
    apiMock.get.mockClear()
    apiMock.get.mockResolvedValue(dlq([], 0))
    await btnByText(wrapper, 'Confirmer la suppression').trigger('click')
    await flushPromises()

    expect(apiMock.delete).toHaveBeenCalledWith('/api/admin/dlq')
    expect(apiMock.get).toHaveBeenCalledWith('/api/admin/dlq', {
      params: { page: 1, page_size: 50 },
    })
    expect(wrapper.find('.dq-confirm').exists()).toBe(false)
    expect(wrapper.find('.dq-result').text()).toContain('2')
    expect(wrapper.find('.dq-result').text()).toContain('entrées supprimées')
    expect(wrapper.find('.at-empty').text()).toBe('Aucune tâche en échec.')
  })

  it('cancelling the confirmation sends nothing', async () => {
    apiMock.get.mockResolvedValue(dlq([entry()]))
    const wrapper = mount(AdminDlq)
    await flushPromises()

    await clearButton(wrapper).trigger('click')
    await btnByText(wrapper, 'Annuler').trigger('click')

    expect(wrapper.find('.dq-confirm').exists()).toBe(false)
    expect(apiMock.delete).not.toHaveBeenCalled()
    expect(clearButton(wrapper)).toBeTruthy()
  })

  it('shows the 503 message when Redis is unreachable on purge', async () => {
    apiMock.get.mockResolvedValue(dlq([entry()]))
    const wrapper = mount(AdminDlq)
    await flushPromises()

    await clearButton(wrapper).trigger('click')
    apiMock.delete.mockRejectedValue({
      response: {
        status: 503,
        data: { detail: 'File des tâches en échec indisponible : Redis injoignable' },
      },
    })
    await btnByText(wrapper, 'Confirmer la suppression').trigger('click')
    await flushPromises()

    expect(wrapper.find('.dq-fail').text()).toContain('Redis injoignable')
    // The confirmation stays open so the admin can retry or cancel.
    expect(wrapper.find('.dq-confirm').exists()).toBe(true)
  })
})
