/** The words the page and the Slack post share for a run. */
import { describe, expect, it } from 'vitest'
import { fmtAge, runWords, triggerWords } from './words'

describe('words', () => {
  it('a run\'s outcome: a finished one says so, then what is still open; a failed one says where', () => {
    const w = (status: string, failed_at: string | null = null, open_issues: string[] = []) => runWords({ status, failed_at, open_issues })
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
