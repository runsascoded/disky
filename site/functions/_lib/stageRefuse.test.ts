import { describe, expect, it } from 'vitest'
import { parseStageRefuse, refusalOf } from './stageRefuse'

describe('STAGE_REFUSE', () => {
  const rules = parseStageRefuse(JSON.stringify([
    { re: '^(models|datasets|spaces)/[^/]+/$', why: 'a whole repo' },
    { re: '/@history/@unlisted(/|$)', why: 'unlisted history' },
  ]))
  it('names the first matching rule, null for the rest', () => {
    expect(['models/m/', 'models/m/@history/@unlisted/', 'models/m/@history/step-1/', 'models/m/w.bin', 'models/'].map(k => refusalOf(rules, k)))
      .toEqual(['a whole repo', 'unlisted history', null, null, null])
  })
  it('unset is no rules', () => {
    expect([parseStageRefuse(undefined), parseStageRefuse('')]).toEqual([[], []])
  })
  it('refuses a malformed value', () => {
    expect(() => parseStageRefuse('{}')).toThrow('STAGE_REFUSE: a JSON array of {"re", "why"}')
    expect(() => parseStageRefuse('[{"re": "x"}]')).toThrow('STAGE_REFUSE[0]: {"re", "why"}, both strings')
  })
})
