/** The words the page and the Slack post share for a run. */
import { describe, expect, it } from 'vitest'
import type { Acceptance } from './fleetTypes'
import { acceptedGroups, day, fmtAge, runWords, triggerWords } from './words'

const t = (iso: string) => Date.parse(iso) / 1000
/** An acceptance of `phase` since `since` (an ISO day), cw's stopgap key the cause unless `why` says otherwise. */
const acc = (id: number, phase: string, since: string, why = 'the stopgap key can\'t list buckets', by: string | null = 'ada'): Acceptance =>
  ({ id, phase, since: t(`${since}T00:00Z`), why, ref: 'specs/cw-key-per-run.md', by })

describe('words', () => {
  it('a run\'s outcome: a finished one says so, then what is still open; a failed one says where', () => {
    const w = (status: string, failed_at: string | null = null, open_issues: string[] = []) => runWords({ status, failed_at, open_issues, known_issues: [] })
    expect([
      w('succeeded'),
      w('succeeded', null, ['non-live', 'access-jobs', 'egress']),
      w('failed', 'index'),
      w('failed', 'after probe'),
      w('failed'),
      w('cancelled'),
      w('running'),
    ]).toEqual([
      'finished',
      'finished · 3 open: non-live, access-jobs, egress',
      'failed at index',
      'failed after probe',
      'failed',
      'cancelled',
      'running',
    ])
  })

  it('a run whose only issues are accepted ones is known since the earliest gap\'s start; one with open ones too reads them, then how many are known; a failed or running one says only that', () => {
    const known = [acc(2, 'bucket-check', '2026-12-09'), acc(3, 'lifecycle', '2026-12-11'), acc(4, 'soft-delete', '2026-12-10')]
    const phases = known.map(a => a.phase)
    expect([
      runWords({ status: 'succeeded', failed_at: null, open_issues: [], known_issues: phases, known }),
      runWords({ status: 'succeeded', failed_at: null, open_issues: ['warm-cache'], known_issues: phases, known }),
      runWords({ status: 'succeeded', failed_at: null, open_issues: [], known_issues: ['lifecycle'], known: [known[1]] }),
      // the acceptances aren't at hand: how many, no date
      runWords({ status: 'succeeded', failed_at: null, open_issues: [], known_issues: phases }),
      runWords({ status: 'failed', failed_at: 'index', open_issues: [], known_issues: phases, known }),
      runWords({ status: 'running', failed_at: null, open_issues: [], known_issues: phases, known }),
    ]).toEqual([
      'finished · 3 known since 12-09',
      'finished · 1 open: warm-cache · 3 known',
      'finished · 1 known since 12-11',
      'finished · 3 known',
      'failed at index',
      'running',
    ])
  })

  it('acceptances that say the same are one line, their phases joined in the order first seen; a different cause, start or person is its own', () => {
    const a = acc(2, 'bucket-check', '2026-12-09')
    const b = acc(3, 'lifecycle', '2026-12-09')
    const c = acc(5, 'probe', '2026-12-09', 'a flaky probe')
    const d = acc(6, 'dups', '2026-12-09', a.why, 'bob')
    // a family's two issues under one acceptance (`list b1`, `list b2`) and a repeated phase each name it once
    const l1 = acc(7, 'list b1', '2026-12-01')
    const l2 = { ...l1, phase: 'list b2' }
    expect(acceptedGroups([a, c, b, d, l1, l2, { ...b }])).toEqual([
      { phases: ['bucket-check', 'lifecycle'], a },
      { phases: ['probe'], a: c },
      { phases: ['dups'], a: d },
      { phases: ['list b1', 'list b2'], a: l1 },
    ])
  })

  it('a day, as the fleet writes one', () => {
    expect([day(t('2026-12-09T00:00Z')), day(t('2026-12-09T23:59Z')), day(t('2027-01-01T05:00Z'))]).toEqual(['12-09', '12-09', '01-01'])
  })

  it('what started it', () => {
    expect([
      triggerWords({ trigger: 'schedule' }),
      triggerWords({ trigger: 'manual', trigger_emoji: ':ada:' }),
      triggerWords({ trigger: 'manual' }),
      triggerWords({ trigger: null }),
    ]).toEqual(['scheduled', 'started by hand by :ada:', 'started by hand', null])
  })

  it('a short age: minutes under an hour, hours under two days, then days', () => {
    expect([90, 3599, 3600, 31.4 * 3600, 47 * 3600, 48 * 3600, 5.6 * 86400].map(fmtAge)).toEqual(['2m', '60m', '1h', '31h', '47h', '2d', '6d'])
  })
})
