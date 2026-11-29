/** A re-apply's dry run in a Worker (`digestPlan.ts`): what each edit is planned to, an unchanged image kept at its live
 * URL, and the dry run's text. */
import { describe, expect, it } from 'vitest'
import type { RewritePlan } from '@open-athena/thrds'
import { dryRunText, editDesired, formatSwitchPlan, keepLiveImages, planSummary, pyRepr } from './digestPlan'
import type { SwitchPlan } from './digestConverge'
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

  it('prints a switch’s plan as the CLI does', () => {
    const p: SwitchPlan = {
      digest_switch: 1, month: '2026-12', channel: 'C1', from: 'sender', to: 'weekly', at: '2026-12-03T08:00:00+00:00',
      edit: [{ key: '2026-12-01', ts: '1.2', to: 'wk-2026-11-30', scan: '2026-12-02T0702', was: '12/1', headline: "wk's +0.4 T" }],
      post: [{ key: 'wk-2026-12-07', scan: '2026-12-08T0702', headline: '+1.0 T' }],
      delete: [{ key: '2026-12-02', ts: '1.3', reactions: [{ name: 'eyes', count: 2 }], replies: 1, files: 0, links: [{ channel: 'general', author: 'ana', permalink: 'p' }] }],
      reorder: [{ ts: '1.25', user: 'U1' }], thread_read: true, links_checked: false, notes: ['a note'],
    }
    expect(formatSwitchPlan(p).split('\n')).toEqual([
      'digest 2026-12 in C1: switch sender -> weekly; dry-run, nothing posted, edited or deleted',
      '  note: a note',
      '  replies to edit in place: 1',
      `    2026-12-01  ts=1.2  '12/1' -> wk-2026-11-30 "wk's +0.4 T"`,
      '  replies to post (weekly): 1',
      "    wk-2026-12-07  2026-12-08T0702  '+1.0 T'",
      '  replies to delete (sender): 1',
      '    2026-12-02  ts=1.3  (:eyes: 2; 1 replies of its own; linked from #general by ana)',
      '  links not checked (no SLACK_SEARCH_TOKEN): a link elsewhere to a deleted reply would break',
      "  held unless reorder is allowed: 1 people's replies would end up above the new replies",
      '    ts=1.25 by U1',
    ])
    expect([pyRepr('a'), pyRepr("it's"), pyRepr(`it's "x"`), pyRepr('a\\b\nc')]).toEqual(["'a'", `"it's"`, `'it\\'s "x"'`, "'a\\\\b\\nc'"])
  })

  it('reads a day or a range of days', () => {
    expect([dayRange('2026-11-30'), dayRange('2026-11-30..2026-12-02')]).toEqual([['2026-11-30'], ['2026-11-30', '2026-12-01', '2026-12-02']])
  })
})
