import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { Explain } from './Help'
import { ExplainTip, Toggle } from './Toggle'

/** Each tag's attributes, by name. */
const attrs = (tag: string) => Object.fromEntries([...tag.matchAll(/([\w-]+)="([^"]*)"/g)].map(m => [m[1], m[2]]))

describe('ExplainTip', () => {
  it("describes each option's radio, which a screen reader announces, not the help wrapper", () => {
    const html = renderToStaticMarkup(createElement(Toggle<'a' | 'b'>, {
      look: 'pills', 'aria-label': 'Pick', Tip: ExplainTip, value: 'a', onChange: () => {},
      options: [{ value: 'a', label: 'A', tip: 'about A' }, { value: 'b', label: 'B', tip: 'about B' }],
    }))
    const notes = Object.fromEntries([...html.matchAll(/<span id="([^"]+)" class="sr-only">([^<]*)<\/span>/g)].map(m => [m[1], m[2]]))
    const radios = [...html.matchAll(/<input [^>]*\/>/g)].map(m => attrs(m[0]))
    expect(radios.map(r => ({ value: r.value, describedBy: notes[r['aria-describedby']] }))).toEqual([
      { value: 'a', describedBy: 'about A' },
      { value: 'b', describedBy: 'about B' },
    ])
    expect([...html.matchAll(/<span class="has-help[^>]*>/g)].map(m => m[0])).toEqual(['<span class="has-help">', '<span class="has-help">'])
  })
})

describe('Explain', () => {
  it('describes its own wrapper by default', () => {
    const html = renderToStaticMarkup(createElement(Explain, { text: 'what it does', children: createElement('button', null, 'go') }))
    const id = attrs(html.match(/<span [^>]*>/)![0])['aria-describedby']
    expect(html.replaceAll(id, '<id>')).toBe(
      '<span class="has-help" aria-describedby="<id>"><span class="help-tgt"><button>go</button></span><span id="<id>" class="sr-only">what it does</span></span>',
    )
  })
})
