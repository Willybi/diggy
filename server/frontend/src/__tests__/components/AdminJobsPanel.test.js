import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import AdminJobsPanel from '../../components/admin/AdminJobsPanel.vue'

function mountPanel(props = {}) {
  return mount(AdminJobsPanel, {
    props,
    slots: { default: '<div class="job-slot">Mon job</div>' },
  })
}

describe('AdminJobsPanel', () => {
  it('is closed by default with the default title', () => {
    const wrapper = mountPanel()
    const details = wrapper.find('details')
    expect(details.exists()).toBe(true)
    expect(details.element.open).toBe(false)
    expect(wrapper.find('summary').text()).toContain('Jobs manuels')
  })

  it('keeps the slot content mounted while closed (a running job keeps polling)', () => {
    const wrapper = mountPanel()
    expect(wrapper.find('details').element.open).toBe(false)
    expect(wrapper.find('.job-slot').exists()).toBe(true)
    expect(wrapper.find('.job-slot').text()).toBe('Mon job')
  })

  it('renders a custom title and the optional count badge', () => {
    const wrapper = mountPanel({ title: 'Maintenance', count: 2 })
    expect(wrapper.find('summary').text()).toContain('Maintenance')
    expect(wrapper.find('.ajp-count').text()).toBe('2')
  })

  it('hides the count badge for a single job', () => {
    const wrapper = mountPanel({ count: 1 })
    expect(wrapper.find('.ajp-count').exists()).toBe(false)
  })

  it('hides the count badge when no count is given', () => {
    const wrapper = mountPanel()
    expect(wrapper.find('.ajp-count').exists()).toBe(false)
  })

  it('opens when the open prop is true at mount', () => {
    const wrapper = mountPanel({ open: true })
    expect(wrapper.find('details').element.open).toBe(true)
  })

  it('opens when the open prop flips to true, and stays open when it goes back', async () => {
    const wrapper = mountPanel()
    expect(wrapper.find('details').element.open).toBe(false)

    await wrapper.setProps({ open: true })
    expect(wrapper.find('details').element.open).toBe(true)

    // Closing stays a user gesture: the prop going false does not collapse it.
    await wrapper.setProps({ open: false })
    expect(wrapper.find('details').element.open).toBe(true)
  })

  it('emits toggle with the new state on a user toggle', async () => {
    const wrapper = mountPanel()
    const details = wrapper.find('details')
    details.element.open = true
    await details.trigger('toggle')
    expect(wrapper.emitted('toggle')).toEqual([[true]])
  })
})
