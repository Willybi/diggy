import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import SourceBadge from '../../components/SourceBadge.vue'

describe('SourceBadge', () => {
  it('renders the source upper-cased with its variant class', () => {
    const wrapper = mount(SourceBadge, { props: { source: 'deezer' } })
    expect(wrapper.text()).toBe('DEEZER')
    expect(wrapper.classes()).toContain('deezer')
  })

  it('has a beatport variant (no link, plain badge)', () => {
    const wrapper = mount(SourceBadge, { props: { source: 'beatport' } })
    expect(wrapper.text()).toBe('BEATPORT')
    expect(wrapper.classes()).toEqual(expect.arrayContaining(['src-badge', 'beatport']))
    expect(wrapper.element.tagName).toBe('SPAN')
    expect(wrapper.find('a').exists()).toBe(false)
  })
})
