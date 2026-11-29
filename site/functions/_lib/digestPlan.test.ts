/** A re-apply's dry run in a Worker (`digestPlan.ts`): what each edit is planned to, an unchanged image kept at its live
 * URL, and the dry run's text. */
import { describe, expect, it } from 'vitest'
import type { RewritePlan } from '@open-athena/thrds'
import { dryRunText, editDesired, keepLiveImages, planSummary } from './digestPlan'
import { dayRange } from './slackJobs'

const PLOT = 'https://r2.oa.dev/a/ab12.png'

describe('a re-apply dry run in the site', () => {
  it('plans a body as a converge edits it: text alone, or sections and its image', () => {
    expect(editDesired('C1', '**Dec**: 1 T')).toEqual({ text: '*Dec*: 1 T' })
    expect(editDesired('C1', `**Dec**: 1 T\n\n![plot](${PLOT}){bust}`, '7')).toEqual({
      text: '*Dec*: 1 T',
      blocks: [{ type: 'section', text: { type: 'mrkdwn', text: '*Dec*: 1 T' } }, { type: 'image', image_url: `${PLOT}?thrds_bust=7`, alt_text: 'plot' }],
    })
  })

  it('keeps the live URL of an image the message already shows', () => {
    const want = editDesired('C1', `x\n\n![plot](${PLOT}){bust}\n![other](https://r2.oa.dev/a/cd34.png)`, '7')
    const live = [{ type: 'image', image_url: `${PLOT}?thrds_bust=3`, image_width: 800 }, { type: 'section', text: { type: 'mrkdwn', text: 'x' } }]
    expect(keepLiveImages(want, live).blocks).toEqual([
      { type: 'section', text: { type: 'mrkdwn', text: 'x' } },
      { type: 'image', image_url: `${PLOT}?thrds_bust=3`, alt_text: 'plot' },
      { type: 'image', image_url: 'https://r2.oa.dev/a/cd34.png', alt_text: 'other' },
    ])
    expect([keepLiveImages(want, null), keepLiveImages({ text: 'x' }, live)]).toEqual([want, { text: 'x' }])
  })

  it('prints the run, each change and the plan’s summary', () => {
    const p = { thrds_rewrite_plan: 1, actions: [{ kind: 'edit' }, { kind: 'noop' }, { kind: 'edit' }] } as unknown as RewritePlan
    expect(planSummary(p)).toEqual('edit 2, noop 1')
    expect(dryRunText('2026-12', 'C1', 'weekly', [{ what: 'op', ts: '1.1', body: 'a\nb' }, { what: 'wk-2026-11-30', ts: '1.2', body: 'c' }], p).split('\n')).toEqual([
      'digest 2026-12 in C1 (weekly): 2 to edit; dry-run, nothing edited',
      '  OP  ts=1.1',
      '    a',
      '    b',
      '  wk-2026-11-30  ts=1.2',
      '    c',
      'plan: edit 2, noop 1',
    ])
  })

  it('reads a day or a range of days', () => {
    expect([dayRange('2026-11-30'), dayRange('2026-11-30..2026-12-02')]).toEqual([['2026-11-30'], ['2026-11-30', '2026-12-01', '2026-12-02']])
  })
})
