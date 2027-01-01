import { afterEach, describe, expect, it, vi } from 'vitest'
import type { RunOutcome } from '../../src/runs.js'
import { closedParent, closedSummary, countedItems, itemsEvent, PLAN_SENDER, QUEUE_EMPTIED, queueWasEmpty, queuedOf, fmtBytes, personSender, renderParent, runEvent, runUrl, sendParent, shortPath, sizeOf, stageReply, stagedCardUrl, threadDeleted, topFolders, type RunRow } from './stagedSlack.js'
import { RUN_DIR, sqliteD1 } from './testD1.js'
import type { PrefixStat } from './prefixes.js'

const run = (o: Partial<RunRow>): RunRow => ({
  run_id: 'cw-sweep-dry-1', mode: 'dry', scan: '2026-09-28T1201', actor: 'ann@staff.example.test', started_ts: 100,
  finished_ts: 200, deleted_bytes: 2 * 1024 ** 4, deleted_objects: 1234, skipped_gone: 0, skipped_overwritten: 0,
  plan_digest: 'D1', undo_deadline: null, ...o,
})

const types = (blocks: unknown[]): string[] => blocks.map(b => (b as { type: string }).type)

describe('renderParent', () => {
  const base = { planId: 7, siteUrl: 'https://cw-s3.oa.dev', items: 3, batches: 2, stagers: ['ann@staff.example.test', 'bo@viewer.example.test'], digest: 'D1', closed: false }

  it('has no buttons, whatever the plan is up to: its title links to /staged', () => {
    const views: Partial<Parameters<typeof renderParent>[0]>[] = [
      { runs: [run({})] }, { runs: [] }, { runs: [run({ finished_ts: null })] }, { runs: [run({})], closed: true }, { runs: [], items: 0 },
    ]
    expect(views.map(v => renderParent({ ...base, runs: [], ...v })).map(m => [types(m.blocks), (m.blocks[0] as { text: { text: string } }).text.text.split('\n')[0]])).toEqual([
      [['section', 'section'], '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by ann, bo'],
      [['section'], '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by ann, bo'],
      [['section', 'section'], '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by ann, bo'],
      [['section', 'section'], '*<https://cw-s3.oa.dev/staged|Staged plan #7>* (closed) · staged by ann, bo'],
      [['section'], '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by ann, bo'],
    ])
  })

  it('says only what bears on the current set: no stale dry-run, no real run past its undo window', () => {
    const txt = (runs: RunRow[], now = 1000): string | null => (renderParent({ ...base, runs, now }).blocks.filter(b => (b as { type: string }).type === 'section')[1] as { text: { text: string } } | undefined)?.text.text ?? null
    const real = run({ mode: 'real', run_id: 'r', plan_digest: 'OLD', undo_deadline: 2000, started_ts: 50 })
    expect([
      txt([]),
      txt([run({})]),
      txt([run({ plan_digest: 'OLD' })]),
      txt([run({ plan_digest: '', deleted_bytes: 0, deleted_objects: 0 })]),
      txt([run({ finished_ts: null })]),
      txt([run({}), real]),
      txt([run({}), real], 3000),
      txt([run({}), { ...real, undo_deadline: null }]),
      txt([run({}), { ...real, finished_ts: null }]),
    ]).toEqual([
      null,
      'Latest dry-run would delete *2.0 TiB* / 1,234 objects (scan 2026-09-28T1201) — matches the current plan.',
      null,
      'Latest dry-run (`cw-sweep-dry-1`) ended without a result.',
      'Dry-run running (ann, scan 2026-09-28T1201).',
      'Latest dry-run would delete *2.0 TiB* / 1,234 objects (scan 2026-09-28T1201) — matches the current plan.\nLast real run deleted 2.0 TiB / 1,234 objects, undoable until 1970-01-01 00:33Z.',
      'Latest dry-run would delete *2.0 TiB* / 1,234 objects (scan 2026-09-28T1201) — matches the current plan.',
      'Latest dry-run would delete *2.0 TiB* / 1,234 objects (scan 2026-09-28T1201) — matches the current plan.',
      'Latest dry-run would delete *2.0 TiB* / 1,234 objects (scan 2026-09-28T1201) — matches the current plan.\nReal run in progress (ann).',
    ])
  })

  it('titles by what is still queued (deleted items drop out)', () => {
    const head = (v: Partial<Parameters<typeof renderParent>[0]>): string => (renderParent({ ...base, runs: [], ...v }).blocks[0] as { text: { text: string } }).text.text
    expect([
      head({}),
      head({ queued: { items: 1, batches: 1, stagers: ['bo@viewer.example.test'] } }),
    ]).toEqual([
      '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by ann, bo\n*3 prefixes*',
      '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by bo\n*1 prefix*',
    ])
  })
})

describe('sendParent', () => {
  const IMG = 'https://site.example.org/og/staged.png?v=abc&sig=x'
  const parent = renderParent({ planId: 7, siteUrl: 'https://site.example.org', items: 3, batches: 1, stagers: [], digest: 'D1', closed: false, runs: [], image: IMG })
  /** Slack refusing any message with an image block until the card has been fetched; every call in order. */
  function slack({ cardOk = true } = {}): string[] {
    const calls: string[] = []
    let rendered = false
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
      if (input === IMG) {
        calls.push('fetch card')
        rendered = cardOk
        return new Response('png', { status: cardOk ? 200 : 503 })
      }
      const body = JSON.parse(String(init!.body)) as { ts?: string; blocks: { type: string }[] }
      const image = body.blocks.some(b => b.type === 'image')
      const refused = image && !rendered
      calls.push(`${input.split('/').pop()} ${body.ts ?? 'new'} ${image ? 'card' : 'bare'} ${refused ? 'refused' : 'ok'}`)
      return new Response(JSON.stringify(refused ? { ok: false, error: 'invalid_blocks', response_metadata: { messages: ['[ERROR] downloading image failed'] } } : { ok: true, ts: '200.000001' }))
    }))
    return calls
  }
  const env = { SLACK_BOT_TOKEN: 'xoxb' }
  afterEach(() => { vi.unstubAllGlobals() })

  it('a refused card: the text lands without it, then the card is rendered and put back', async () => {
    const calls = slack()
    const got = await sendParent(env, 'C', '1.000001', parent)
    expect([got.ok, calls]).toEqual([true, ['chat.update 1.000001 card refused', 'chat.update 1.000001 bare ok', 'fetch card', 'chat.update 1.000001 card ok']])
  })
  it('a card that won\'t render: the text stays, no second try', async () => {
    const calls = slack({ cardOk: false })
    await sendParent(env, 'C', '1.000001', parent)
    expect(calls).toEqual(['chat.update 1.000001 card refused', 'chat.update 1.000001 bare ok', 'fetch card'])
  })
  it('a first post, refused: posted bare, then updated with the card at the new ts', async () => {
    const calls = slack()
    const got = await sendParent(env, 'C', null, parent)
    expect([got.ts, calls]).toEqual(['200.000001', ['chat.postMessage new card refused', 'chat.postMessage new bare ok', 'fetch card', 'chat.update 200.000001 card ok']])
  })
  it('any other failure is returned as it is: dropping the card wouldn\'t help', async () => {
    const calls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      calls.push(input)
      return new Response(JSON.stringify({ ok: false, error: 'message_not_found' }))
    }))
    expect([(await sendParent(env, 'C', '1.000001', parent)).error, calls]).toEqual(['message_not_found', ['https://slack.com/api/chat.update']])
  })
})

describe('run events', () => {
  it('reads as a sentence per phase', () => {
    const site = 'https://cw-s3.oa.dev'
    const link = '<https://cw-s3.oa.dev/staged?run=cw-sweep-dry-1|cw-sweep-dry-1>'
    expect(runEvent(run({ finished_ts: null }), 'dispatched', { via: 'Slack' })).toBe(':test_tube: Dry-run dispatched by ann via Slack on scan 2026-09-28T1201 (`cw-sweep-dry-1`)')
    expect(runEvent(run({ finished_ts: null }), 'dispatched', { via: 'www', names: { 'ann@staff.example.test': 'Ann Example' }, siteUrl: site }))
      .toBe(`:test_tube: Dry-run dispatched by Ann Example via www on scan 2026-09-28T1201 (${link})`)
    expect(runEvent(run({ skipped_gone: 2 }), 'finished', { siteUrl: site })).toBe(`:test_tube: Dry-run ${link} finished: would delete *2.0 TiB* / 1,234 objects (gone since scan: 2, overwritten: 0).`)
    expect(runEvent(run({ mode: 'real', run_id: 'cw-sweep-real-1', undo_deadline: 1_790_604_800 }), 'finished')).toBe(':white_check_mark: Real deletion `cw-sweep-real-1` finished: deleted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www).')
    expect(runEvent(run({ plan_digest: '' }), 'failed', { reason: 'b1: `x` <y> & z' })).toBe(":x: Dry-run `cw-sweep-dry-1` ended without a result: `b1: 'x' &lt;y&gt; &amp; z`")
    expect(runEvent(run({ plan_digest: '' }), 'failed', { siteUrl: site })).toBe(`:x: Dry-run ${link} ended without a result (its Batch job stopped before the run summary); check its logs in www.`)
    expect(runUrl(site, '2026-09-28-p1/20260928T120000Z')).toBe('https://cw-s3.oa.dev/staged?run=2026-09-28-p1%2F20260928T120000Z')
    expect([fmtBytes(0), fmtBytes(1536), fmtBytes(3 * 1024 ** 3)]).toEqual(['0 B', '1.5 KiB', '3.0 GiB'])
  })

  describe('the plan card\'s last real run, by what its run dir says', () => {
    const base = { planId: 7, siteUrl: 'https://s', items: 1, batches: 1, stagers: [], digest: 'D1', closed: false }
    const real = run({ mode: 'real', run_id: 'r1', undo_deadline: 1_790_604_800 })
    const line = (lastOutcome?: RunOutcome | null, r: RunRow = real) => (renderParent({ ...base, runs: [r], lastOutcome, now: 1_790_000_000 }).blocks as { text?: { text?: string } }[])
      .flatMap(b => (b.text?.text ?? '').split('\n')).find(l => /^(Last real run|Real run)/.test(l))
    const SKIPPED = { bytes: 3 * 1024 ** 3, objects: 5678 }
    it('a listing run, or one with no file: deleted', () => {
      expect(line()).toBe('Last real run deleted 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z.')
      expect(line(null)).toBe('Last real run deleted 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z.')
    })
    it('a generation run: attempted', () => {
      expect(line({ attempted: true, skipped: null, notSwept: [] })).toBe('Last real run attempted 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z.')
    })
    it('its skips', () => {
      expect(line({ attempted: true, skipped: SKIPPED, notSwept: ['b1'] })).toBe('Last real run attempted 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z. Skipped, no generation: *3.0 GiB* / 5,678 objects left in place. *Not swept:* `b1` (no object in them had a generation; their prefixes stay staged).')
    })
    it('unread: only what D1 recorded', () => {
      expect(line({ attempted: false, skipped: null, notSwept: [], unread: true })).toBe('Last real run recorded 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z.')
    })
    it('closed with no final summary: at least', () => {
      expect(line({ attempted: true, skipped: null, notSwept: [], totals: 'lower-bound' })).toBe('Last real run attempted at least 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z.')
    })
    it('still running: no outcome to say', () => {
      expect(line({ attempted: true, skipped: null, notSwept: [] }, { ...real, finished_ts: null })).toBe('Real run in progress (ann).')
    })
  })

  describe('a real run with no undo never promises one', () => {
    const noUndo = run({ mode: 'real', run_id: 'r1', undo_deadline: null, soft_delete_days: 0 })
    it('its finish says so', () => {
      expect(runEvent(noUndo, 'finished')).toBe(':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; no undo (soft delete off).')
      expect(runEvent(noUndo, 'finished', { outcome: { attempted: false, skipped: null, notSwept: [], unread: true } })).toBe(':warning: Real deletion `r1` finished, totals unread: recorded *2.0 TiB* / 1,234 objects; no undo (soft delete off).')
    })
    it('a killed one says so, and no word of what undo restores', () => {
      expect(runEvent(noUndo, 'failed', { outcome: { attempted: true, skipped: null, notSwept: [], totals: 'exact' } })).toBe(':warning: *Real deletion* `r1` ended unsuccessfully: attempted *2.0 TiB* / 1,234 objects; no undo (soft delete off).')
      expect(runEvent(noUndo, 'failed', { outcome: { attempted: true, skipped: null, notSwept: [], totals: 'lower-bound' } })).toBe(':warning: *Real deletion* `r1` ended before recording its end: attempted at least *2.0 TiB* / 1,234 objects, from its progress files, which can lag what it did; no undo (soft delete off).')
    })
    it('a window or nothing recorded: as before', () => {
      expect(runEvent({ ...noUndo, soft_delete_days: 7, undo_deadline: 1_790_604_800 }, 'finished')).toBe(':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www).')
      expect(runEvent({ ...noUndo, soft_delete_days: null }, 'finished')).toBe(':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects.')
    })
    it('a run that required nothing and measured nothing promises no undo, and doesn\'t claim soft delete was off', () => {
      // A killed `sweep execute --for-real -s 0`: no end record, so what its buckets retain was never written.
      const unmeasured = run({ mode: 'real', run_id: 'r1', undo_deadline: null, soft_delete_days: null, min_soft_delete_days: 0 })
      expect(runEvent(unmeasured, 'failed', { outcome: { attempted: true, skipped: null, notSwept: [], totals: 'lower-bound' } })).toBe(':warning: *Real deletion* `r1` ended before recording its end: attempted at least *2.0 TiB* / 1,234 objects, from its progress files, which can lag what it did; no undo promised (no soft-delete minimum).')
    })
    it('the parent has no "undoable" line for it', () => {
      const status = (renderParent({ planId: 7, siteUrl: 'https://x', items: 3, batches: 1, stagers: [], digest: 'D1', closed: false, runs: [noUndo], now: 1000 }).blocks as { text?: { text: string } }[]).map(b => b.text?.text ?? '')
      expect(status.filter(t => /undoable/.test(t))).toEqual([])
    })
  })

  describe('a finished run, by what its `plan-summary.json` says', () => {
    const real = run({ mode: 'real', run_id: 'r1', undo_deadline: 1_790_604_800 })
    const finished = (outcome?: RunOutcome, r: RunRow = real) => runEvent(r, 'finished', { outcome })
    const SKIPPED = { bytes: 3 * 1024 ** 3, objects: 5678 }
    it('a generation run attempted; no outcome (an older run, cw\'s, a failed read) keeps "deleted"', () => {
      expect(finished({ attempted: true, skipped: null, notSwept: [] })).toBe(':white_check_mark: Real deletion `r1` finished: attempted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www).')
      expect(finished(undefined)).toBe(':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www).')
      expect(finished({ attempted: false, skipped: null, notSwept: [], unread: true })).toBe(':warning: Real deletion `r1` finished, totals unread: recorded *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www).')
    })
    it('skips are said, and it no longer reads as a clean success', () => {
      expect(finished({ attempted: true, skipped: SKIPPED, notSwept: [] })).toBe(':warning: Real deletion `r1` finished: attempted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www). Skipped, no generation: *3.0 GiB* / 5,678 objects left in place.')
    })
    it('what it held back (changed since staging) is said, and it no longer reads as a clean success', () => {
      // cw-sweep-real-20261216-163840z: every reviewed version was NULL, so it deleted nothing and held 1,990,354 objects back
      expect(finished(undefined, { ...real, deleted_bytes: 0, deleted_objects: 0, undo_deadline: null, drift_dirs: 1_990_354 }))
        .toBe(':warning: Real deletion `r1` finished: deleted *0 B* / 0 objects; nothing to undo. Held back: *1,990,354* objects changed since staging, left in place.')
      expect(finished({ attempted: true, skipped: SKIPPED, notSwept: [] }, { ...real, skipped_overwritten: 2, ledger_drift_dirs: 1 }))
        .toBe(':warning: Real deletion `r1` finished: attempted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www). Held back: *3* objects changed since staging, left in place. Skipped, no generation: *3.0 GiB* / 5,678 objects left in place.')
      expect(runEvent({ ...real, plan_digest: '', drift_dirs: 4 }, 'failed', { outcome: { attempted: false, skipped: null, notSwept: [], totals: 'exact' } }))
        .toBe(':warning: *Real deletion* `r1` ended unsuccessfully: deleted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www). Held back: *4* objects changed since staging, left in place.')
    })
    it('names the buckets not swept', () => {
      expect(finished({ attempted: true, skipped: SKIPPED, notSwept: ['b1', 'b2'] })).toBe(':warning: Real deletion `r1` finished: attempted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www). Skipped, no generation: *3.0 GiB* / 5,678 objects left in place. *Not swept:* `b1`, `b2` (no object in them had a generation; their prefixes stay staged).')
    })
    it('a run with no undo deadline ends its totals with the same stop', () => {
      expect(finished({ attempted: true, skipped: SKIPPED, notSwept: [] }, { ...real, undo_deadline: null })).toBe(':warning: Real deletion `r1` finished: attempted *2.0 TiB* / 1,234 objects. Skipped, no generation: *3.0 GiB* / 5,678 objects left in place.')
    })
    it('a dry run keeps its wording, with its skips', () => {
      expect(finished({ attempted: true, skipped: SKIPPED, notSwept: [] }, run({}))).toBe(':test_tube: Dry-run `cw-sweep-dry-1` finished: would delete *2.0 TiB* / 1,234 objects (gone since scan: 0, overwritten: 0). Skipped, no generation: *3.0 GiB* / 5,678 objects left in place.')
    })
    describe('a real run closed from what it wrote', () => {
      const killed = { ...real, plan_digest: '' }
      const closed = (totals: RunOutcome['totals'], attempted = true, reason?: string) =>
        runEvent(killed, 'failed', { reason, outcome: { attempted, skipped: null, notSwept: [], totals } })
      it('its progress files: at least, and undo restores only what its log names', () => {
        expect(closed('lower-bound')).toBe(':warning: *Real deletion* `r1` ended before recording its end: attempted at least *2.0 TiB* / 1,234 objects, from its progress files, which can lag what it did; undoable until 2026-09-28 14:13Z (www). Undo restores only what its log names.')
        expect(closed('lower-bound', false, 'exit `137`')).toBe(":warning: *Real deletion* `r1` ended before recording its end (`exit '137'`): deleted at least *2.0 TiB* / 1,234 objects, from its progress files, which can lag what it did; undoable until 2026-09-28 14:13Z (www). Undo restores only what its log names.")
      })
      it('its summary: the totals as they are', () => {
        expect(closed('exact')).toBe(':warning: *Real deletion* `r1` ended unsuccessfully: attempted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www).')
      })
      it('nothing readable: says so, and doesn\'t say none', () => {
        expect(closed('unread')).toBe(":warning: *Real deletion* `r1` ended before recording its end, and what it wrote couldn't be read, so it may have deleted more than its recorded *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www). Undo restores only what its log names.")
      })
    })
    it('a failed run says nothing of an outcome', () => {
      expect(runEvent({ ...real, plan_digest: '' }, 'failed', { outcome: { attempted: true, skipped: SKIPPED, notSwept: ['b1'] } })).toBe(':x: *Real deletion* `r1` ended without a result (its Batch job stopped before the run summary); check its logs in www.')
    })
  })
})

describe('names and sizes (plain text, never a mention)', () => {
  const base = { planId: 7, siteUrl: 'https://cw-s3.oa.dev', items: 3, batches: 2, stagers: [] as string[], digest: 'D1', closed: false, runs: [] as RunRow[] }
  const size = { scan: '2026-10-02', b: 51 * 2 ** 40, o: 179327698, empty: 5, owners: [{ label: 'Grace Hopper', b: 16 * 2 ** 40 }, { label: 'hedy-lamarr', b: 6 * 2 ** 40 }] }
  it('the first line states the total; owners only when they hold most of it; stagers by Slack name (else the local part)', () => {
    const v = { ...base, stagers: ['A.B@example.org', 'c.d@example.org'], names: { 'a.b@example.org': 'Ann Bee' } }
    const lines = (z: typeof size) => (renderParent({ ...v, size: z }).blocks[0] as { text: { text: string } }).text.text.split('\n')
    expect([lines(size), lines({ ...size, empty: 0, o: 999, b: 40 * 2 ** 40 })]).toEqual([
      [
        '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by Ann Bee, c.d',
        '*3 prefixes · 51.0 TiB · 179.3M objects* at scan 2026-10-02',
        '+5 staged prefixes empty at scan, not counted',
      ],
      [
        '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by Ann Bee, c.d',
        '*3 prefixes · 40.0 TiB · 999 objects* at scan 2026-10-02',
        'owners: Grace Hopper 16.0 TiB, hedy-lamarr 6.0 TiB',
      ],
    ])
  })
  it('once a real run in the thread deleted some of it: what it deleted (its runs, by whom), then what is left; every stager of the thread', () => {
    const v = { ...base, stagers: ['c.d@example.org'], names: { 'a.b@example.org': 'Ann Bee' }, queued: { items: 3, batches: 1, stagers: ['c.d@example.org'] } }
    const done = { prefixes: 26, b: 61 * 2 ** 40, o: 235715, runs: 1, actors: ['a.b@example.org'] }
    const lines = (o: Partial<Parameters<typeof renderParent>[0]>) => (renderParent({ ...v, ...o }).blocks[0] as { text: { text: string } }).text.text.split('\n')
    expect([lines({ size, done, stagedBy: ['a.b@example.org', 'c.d@example.org'] }), lines({ done, stagedBy: ['a.b@example.org'] }), lines({ size, stagedBy: ['a.b@example.org'] })]).toEqual([
      [
        '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by Ann Bee, c.d',
        ':white_check_mark: deleted *61.0 TiB* · 26 prefixes · 235,715 objects (1 real run: Ann Bee)',
        'left: *3 prefixes · 51.0 TiB · 179.3M objects* at scan 2026-10-02',
        '+5 staged prefixes empty at scan, not counted',
      ],
      [
        '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by Ann Bee',
        ':white_check_mark: deleted *61.0 TiB* · 26 prefixes · 235,715 objects (1 real run: Ann Bee)',
        'left: *3 prefixes*',
      ],
      // Nothing deleted: the queue's total, and the queue's stagers.
      [
        '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by c.d',
        '*3 prefixes · 51.0 TiB · 179.3M objects* at scan 2026-10-02',
        '+5 staged prefixes empty at scan, not counted',
      ],
    ])
  })
  it('all of it deleted: one line saying so; faces before names; the paths it staged, deleted ones sized by what was deleted', () => {
    const T = 2 ** 40
    const done = { prefixes: 3, b: 30 * T, o: 191670, runs: 1, actors: ['a.b@example.org'] }
    const paths = { prefixes: ['s3://b/grug/hero-1/ckpt/a/', 's3://b/grug/hero-1/ckpt/b/', 's3://b/grug/hero-2/ckpt/'], stats: {
      's3://b/grug/hero-1/ckpt/a/': { bytes: 10 * T, objects: 1 }, 's3://b/grug/hero-1/ckpt/b/': { bytes: 8 * T, objects: 1 }, 's3://b/grug/hero-2/ckpt/': { bytes: 12 * T, objects: 1 },
    } as Record<string, PrefixStat> }
    const v = { ...base, items: 1, names: { 'a.b@example.org': 'Ann Bee' }, faces: { 'a.b@example.org': ':ann:' }, done, stagedBy: ['a.b@example.org'], queued: { items: 0, batches: 0, stagers: [] }, paths, size: { ...size, b: 0, o: 0, empty: 1, owners: [] } }
    const m = renderParent(v)
    expect([(m.blocks[0] as { text: { text: string } }).text.text.split('\n'), (m.blocks as { type: string }[]).map(b => b.type)]).toEqual([[
      '*<https://cw-s3.oa.dev/staged|Staged for deletion>* · plan #7 · staged by :ann: Ann Bee',
      ':white_check_mark: *all deleted*: *30.0 TiB* · 3 prefixes · 191,670 objects (1 real run: :ann: Ann Bee)',
      'in `b/grug/`: `hero-2/ckpt/` 12.0 TiB, `hero-1/ckpt/a/` 10.0 TiB, `hero-1/ckpt/b/` 8.0 TiB',
      '+1 staged prefix empty at scan, not counted',
    ], ['section']])
    // the card stays once everything is deleted: it maps what the thread staged
    expect(types(renderParent({ ...v, items: 0, image: 'https://s/og/staged.png' }).blocks)).toEqual(['section', 'image'])
  })
  it('closedSummary: a closing thread\'s lines, as its parent showed them under the title (who staged, then the counts)', () => {
    const done = { prefixes: 2, b: 2 * 2 ** 40, o: 10, runs: 2, actors: ['a.b@example.org', 'c.d@example.org'] }
    expect([closedSummary(0, ['a.b@example.org'], { done, size: { ...size, b: 0, o: 0, empty: 1, owners: [] }, names: { 'a.b@example.org': 'Ann Bee' } }), closedSummary(1, [], {})]).toEqual([
      [
        'staged by Ann Bee',
        ':white_check_mark: *all deleted*: *2.0 TiB* · 2 prefixes · 10 objects (2 real runs: Ann Bee, c.d)',
        '+1 staged prefix empty at scan, not counted',
      ],
      ['nothing staged', '*1 prefix*'],
    ])
  })
  it('a thread whose runs held objects back (changed since staging): never "all deleted", under a warning', () => {
    const names = { 'a.b@example.org': 'Ann Bee' }
    const heldOnly = { prefixes: 0, b: 0, o: 0, held: 1_990_354, runs: 1, actors: ['a.b@example.org'] }
    const some = { prefixes: 2, b: 2 * 2 ** 40, o: 10, held: 7, runs: 2, actors: ['a.b@example.org', 'c.d@example.org'] }
    expect([closedSummary(0, ['a.b@example.org'], { done: heldOnly, names }), closedSummary(0, [], { done: some, names }), closedSummary(1, [], { done: some, names })]).toEqual([
      ['staged by Ann Bee', ':warning: *reviewed*: deleted *0 B* · 0 prefixes · 0 objects (1 real run: Ann Bee) · *2.0M held back* (changed since staging)'],
      ['nothing staged', ':warning: *reviewed*: deleted *2.0 TiB* · 2 prefixes · 10 objects (2 real runs: Ann Bee, c.d) · *7 held back* (changed since staging)'],
      ['nothing staged', ':warning: deleted *2.0 TiB* · 2 prefixes · 10 objects (2 real runs: Ann Bee, c.d) · *7 held back* (changed since staging)', 'left: *1 prefix*'],
    ])
  })
  it('sizeOf: totals over every prefix, absent or no bytes and no objects = empty (zero-byte objects are not), owners by attributed bytes', () => {
    const at = { scan: 'S', stats: { 'gs://b/a/': { bytes: 5, objects: 2, owners: [['u1', 3], ['u2', 2]] as [string, number][] }, 'gs://b/c/': { bytes: 4, objects: 1, owners: [['u2', 4]] as [string, number][] }, 'gs://b/z/': { bytes: 0, objects: 0 }, 'gs://b/zb/': { bytes: 0, objects: 3 } } }
    expect(sizeOf(at, ['gs://b/a/', 'gs://b/c/', 'gs://b/z/', 'gs://b/zb/', 'gs://b/gone/'], u => u.toUpperCase(), 1)).toEqual({ scan: 'S', b: 9, o: 6, empty: 2, owners: [{ label: 'U2', b: 6 }] })
  })
  it('queuedOf: the title counts prefixes, batches and stagers over what is neither deleted nor empty at the scan (`countedItems`)', () => {
    const live = [
      { prefix: 'gs://b/a/', added_by: 'ann', batch_id: 1 },
      { prefix: 'gs://b/e1/', added_by: 'ann', batch_id: 1 },
      { prefix: 'gs://b/e2/', added_by: 'bo', batch_id: 2 },
      { prefix: 'gs://b/legacy/', added_by: 'cy', batch_id: null },
    ]
    const stats = { 'gs://b/a/': { bytes: 1, objects: 1 }, 'gs://b/legacy/': { bytes: 1, objects: 1 } }
    expect([queuedOf(countedItems(live, new Set(), null)), queuedOf(countedItems(live, new Set(), stats)), queuedOf(countedItems(live, new Set(['gs://b/legacy/']), stats))]).toEqual([
      { items: 4, batches: 2, stagers: ['ann', 'bo', 'cy'] },
      { items: 2, batches: 1, stagers: ['ann', 'cy'] },
      { items: 1, batches: 1, stagers: ['ann'] },
    ])
  })
})

describe('stage replies: what was staged, by name', () => {
  const T = 2 ** 40
  const at = (tib: number) => ({ bytes: tib * T, objects: tib * 10 })
  const stats = (sizes: Record<string, number>) => Object.fromEntries(Object.entries(sizes).map(([p, tib]) => [p, at(tib)]))
  const lost = (prefix: string, tib: number | null, batch = 1) => ({ prefix, band: tib == null ? null : at(tib), batch })
  // Every prefix in batch 1 unless `batchOf` says otherwise.
  const reply = (o: Partial<Parameters<typeof stageReply>[0]>) => stageReply({ by: 'Ann Bee', batchIds: [1], prefixes: [], stats: null, note: null, siteUrl: 'https://s', ...o, batchOf: { ...Object.fromEntries((o.prefixes ?? []).map(p => [p, 1])), ...o.batchOf } })
  const lines = (m: { blocks: unknown[] }) => (m.blocks[0] as { text: { text: string } }).text.text.split('\n')
  const said = (o: Parameters<typeof reply>[0]) => { const m = reply(o); expect(types(m.blocks)).toEqual(['section']); return [m.text, lines(m)] }

  it('one path: named in the sentence, linked to its batch', () => {
    expect([
      said({ prefixes: ['gs://b/x/'], stats: stats({ 'gs://b/x/': 1 }) }),
      said({ prefixes: ['gs://b/x/'] }),
      said({ prefixes: ['gs://b/x/'], stats: {} }),
    ]).toEqual([
      ['Ann Bee staged b/x/ · 1.0 TiB', [':wastebasket: *Ann Bee* <https://s/staged#batch-1|staged> `b/x/` · *1.0 TiB* · 10 objects']],
      ['Ann Bee staged b/x/', [':wastebasket: *Ann Bee* <https://s/staged#batch-1|staged> `b/x/`']],
      ['Ann Bee staged b/x/ · empty at scan', [':wastebasket: *Ann Bee* <https://s/staged#batch-1|staged> `b/x/` · empty at scan']],
    ])
  })
  it('a few: a line each, by size; then the latest note, on one line', () => {
    const ps = ['gs://b/x/', 'gs://b/y/']
    expect([
      said({ prefixes: ps, stats: stats({ 'gs://b/x/': 1, 'gs://b/y/': 3 }), note: 'old\nruns' }),
      said({ prefixes: ps, stats: {} }),
    ]).toEqual([
      ['Ann Bee staged 2 paths · 4.0 TiB', [
        ':wastebasket: *Ann Bee* staged <https://s/staged#batch-1|2 paths> · *4.0 TiB* · 40 objects',
        '• `b/y/` 3.0 TiB',
        '• `b/x/` 1.0 TiB',
        '> old runs',
      ]],
      ['Ann Bee staged 2 paths · all empty at scan', [':wastebasket: *Ann Bee* staged <https://s/staged#batch-1|2 paths> · all empty at scan', '• `b/x/`', '• `b/y/`']],
    ])
  })
  it('many (over 5): the 3 largest folders and how many more; unsized, by count; linked to the newest batch', () => {
    const ps = [...['a', 'b', 'c'].map(s => `gs://b/r1/${s}/`), ...['a', 'b'].map(s => `gs://b/r2/${s}/`), 'gs://b/r3/a/', 'gs://b/r4/a/']
    expect(said({ prefixes: ps, batchIds: [1, 2, 3, 4], batchOf: Object.fromEntries(ps.map((p, i) => [p, 1 + (i % 4)])) })).toEqual([
      'Ann Bee staged 7 paths in 4 batches',
      [':wastebasket: *Ann Bee* staged <https://s/staged#batch-4|7 paths> in 4 batches', '`b/r1/` (3), `b/r2/` (2), `b/r3/a/`, +1 more'],
    ])
  })
  it('counts the batches holding what it shows: an absorbed or all-empty one drops out', () => {
    // Batches 1–3 covered: 1 holds a sized path, 2 one empty at the scan, 3 nothing (absorbed by a later stage).
    expect(said({ prefixes: ['gs://b/x/', 'gs://b/y/'], batchIds: [1, 2, 3], batchOf: { 'gs://b/x/': 1, 'gs://b/y/': 2 }, stats: stats({ 'gs://b/x/': 1 }) })).toEqual([
      'Ann Bee staged b/x/ · 1.0 TiB (+1 empty at scan)',
      [':wastebasket: *Ann Bee* <https://s/staged#batch-1|staged> `b/x/` · *1.0 TiB* · 10 objects (+1 empty at scan)'],
    ])
  })
  it('nothing left staged: its batches, the newest linked', () => {
    expect(said({ batchIds: [1, 2] })).toEqual([
      'Ann Bee staged 2 batches: nothing left staged',
      [':wastebasket: *Ann Bee* staged <https://s/staged#batch-2|2 batches> · nothing left staged'],
    ])
  })
  describe('once a real run deleted some of it', () => {
    it('all of it: still named, sized by what was deleted', () => {
      const many = ['a', 'b', 'c', 'd', 'e', 'f'].map((s, i) => lost(`gs://b/r${i % 2}/${s}/`, 1))
      expect([
        said({ deleted: [lost('gs://b/x/', 2)], stats: {} }),
        said({ deleted: [lost('gs://b/x/', 2), lost('gs://b/y/', 3, 2)], batchIds: [1, 2], stats: {} }),
        said({ deleted: many, stats: {} }),
        said({ deleted: [lost('gs://b/x/', null)] }),
      ]).toEqual([
        ['Ann Bee staged b/x/ · 2.0 TiB: deleted', [':white_check_mark: *Ann Bee* <https://s/staged#batch-1|staged> `b/x/` · *2.0 TiB* · 20 objects · *deleted*']],
        ['Ann Bee staged 2 paths in 2 batches · 5.0 TiB: all deleted', [
          ':white_check_mark: *Ann Bee* staged <https://s/staged#batch-2|2 paths> in 2 batches · *5.0 TiB* · 50 objects · *all deleted*',
          '• `b/y/` 3.0 TiB · deleted',
          '• `b/x/` 2.0 TiB · deleted',
        ]],
        ['Ann Bee staged 6 paths · 6.0 TiB: all deleted', [
          ':white_check_mark: *Ann Bee* staged <https://s/staged#batch-1|6 paths> · *6.0 TiB* · 60 objects · *all deleted*',
          '`b/r0/` (3) 3.0 TiB, `b/r1/` (3) 3.0 TiB',
        ]],
        ['Ann Bee staged b/x/: deleted', [':white_check_mark: *Ann Bee* <https://s/staged#batch-1|staged> `b/x/` · *deleted*']],
      ])
    })
    it('what its real runs held back (changed since staging): never "all deleted"', () => {
      const kept = (prefix: string, held: number, batch = 1) => ({ prefix, band: { bytes: 0, objects: 0 }, held, batch })
      // plan #2's 12-15 thread: a real run reviewed 19 paths in 3 batches, deleted nothing and held 1,990,354 objects back
      const nineteen = Array.from({ length: 19 }, (_, i) => kept(`gs://b/run-${String(i).padStart(2, '0')}/`, i ? 100_000 : 190_354, 1 + (i % 3)))
      expect([
        said({ deleted: nineteen, batchIds: [1, 2, 3], stats: {} }),
        said({ deleted: [kept('gs://b/x/', 5), { ...lost('gs://b/y/', 3), held: 2 }], stats: {} }),
        said({ prefixes: ['gs://b/x/'], stats: stats({ 'gs://b/x/': 1 }), deleted: [{ ...lost('gs://b/y/', 3), held: 7 }] }),
      ]).toEqual([
        ['Ann Bee staged 19 paths in 3 batches: reviewed · deleted 0 B · 2.0M held back', [
          ':warning: *Ann Bee* staged <https://s/staged#batch-3|19 paths> in 3 batches · reviewed · deleted *0 B* · 0 objects · *2.0M held back* (changed since staging)',
          '`b/` (19) 0 B',
        ]],
        ['Ann Bee staged 2 paths: reviewed · deleted 3.0 TiB · 7 held back', [
          ':warning: *Ann Bee* staged <https://s/staged#batch-1|2 paths> · reviewed · deleted *3.0 TiB* · 30 objects · *7 held back* (changed since staging)',
          '• `b/y/` 3.0 TiB · deleted, 2 held back',
          '• `b/x/` 0 B · 5 held back',
        ]],
        ['Ann Bee staged 2 paths: deleted 1 · 3.0 TiB · 30 objects (7 held back), left 1 · 1.0 TiB · 10 objects', [
          ':wastebasket: *Ann Bee* staged <https://s/staged#batch-1|2 paths> · *4.0 TiB* · 40 objects',
          'deleted 1 · 3.0 TiB · 30 objects (7 held back) · *left 1 · 1.0 TiB · 10 objects*',
          '• `b/x/` 1.0 TiB',
          '• `b/y/` 3.0 TiB · deleted, 7 held back',
        ]],
      ])
    })
    it('some of it: what went and what is left, the paths left first', () => {
      const left = ['gs://b/l1/', 'gs://b/l2/', 'gs://b/l3/', 'gs://b/l4/']
      expect([
        said({ prefixes: ['gs://b/x/'], stats: stats({ 'gs://b/x/': 1 }), deleted: [lost('gs://b/y/', 3)] }),
        said({ prefixes: left, stats: stats(Object.fromEntries(left.map((p, i) => [p, i + 1]))), deleted: [lost('gs://b/y/', 3), lost('gs://b/z/', 3)] }),
        said({ prefixes: ['gs://b/empty/'], stats: {}, deleted: [lost('gs://b/y/', 3)] }),
      ]).toEqual([
        ['Ann Bee staged 2 paths: deleted 1 · 3.0 TiB · 30 objects, left 1 · 1.0 TiB · 10 objects', [
          ':wastebasket: *Ann Bee* staged <https://s/staged#batch-1|2 paths> · *4.0 TiB* · 40 objects',
          'deleted 1 · 3.0 TiB · 30 objects · *left 1 · 1.0 TiB · 10 objects*',
          '• `b/x/` 1.0 TiB',
          '• `b/y/` 3.0 TiB · deleted',
        ]],
        ['Ann Bee staged 6 paths: deleted 2 · 6.0 TiB · 60 objects, left 4 · 10.0 TiB · 100 objects', [
          ':wastebasket: *Ann Bee* staged <https://s/staged#batch-1|6 paths> · *16.0 TiB* · 160 objects',
          'deleted 2 · 6.0 TiB · 60 objects · *left 4 · 10.0 TiB · 100 objects*',
          '`b/` (4) 10.0 TiB',
        ]],
        ['Ann Bee staged b/y/: deleted 1 · 3.0 TiB · 30 objects, left 0 · 0 B · 0 objects (+1 empty at scan)', [
          ':wastebasket: *Ann Bee* <https://s/staged#batch-1|staged> `b/y/` · *3.0 TiB* · 30 objects',
          'deleted 1 · 3.0 TiB · 30 objects · *left 0 · 0 B · 0 objects (+1 empty at scan)*',
        ]],
      ])
    })
  })
  it('a path or note is text, never markup: no mention, link or code span of its own', () => {
    expect(said({ prefixes: ['s3://b/a`<!channel>&c/'], note: '<!here> <https://evil.test|ok>' })).toEqual([
      "Ann Bee staged b/a`&lt;!channel&gt;&amp;c/",
      [":wastebasket: *Ann Bee* <https://s/staged#batch-1|staged> `b/a'&lt;!channel&gt;&amp;c/`", '> &lt;!here&gt; &lt;https://evil.test|ok&gt;'],
    ])
  })
  it('a long path wraps whole; only past 160 characters is it cut', () => {
    const p = `s3://marin-us-east-02a/${'grug-moe-mix-d2048-L21-'.repeat(5)}/checkpoints/step-12000/`
    const cut = `s3://marin-us-east-02a/${'grug-moe-mix-d2048-L21-'.repeat(7)}/checkpoints/step-12000/`
    expect([p, cut].map(x => lines(reply({ prefixes: [x] }))[0])).toEqual([
      `:wastebasket: *Ann Bee* <https://s/staged#batch-1|staged> \`${p.slice(5)}\``,
      ':wastebasket: *Ann Bee* <https://s/staged#batch-1|staged> `marin-us-east-02a/…/checkpoints/step-12000/`',
    ])
  })
  it('an unstage (or an admin\'s add) names its paths the same way', () => {
    const many = ['a', 'b', 'c', 'd', 'e', 'f'].map((s, i) => `gs://b/r${i % 2}/${s}/`)
    expect([
      itemsEvent('Ann Bee', 'unstaged', ['gs://b/x/'], 'https://s'),
      itemsEvent('Ann Bee', 'added', ['gs://b/y/', 'gs://b/x/'], 'https://s'),
      itemsEvent('Ann Bee', 'unstaged', many, 'https://s'),
    ]).toEqual([
      ':leftwards_arrow_with_hook: Ann Bee <https://s/staged|unstaged> `b/x/`',
      ':leftwards_arrow_with_hook: Ann Bee added <https://s/staged|2 paths>\n• `b/x/`\n• `b/y/`',
      ':leftwards_arrow_with_hook: Ann Bee unstaged <https://s/staged|6 paths>\n`b/r0/` (3), `b/r1/` (3)',
    ])
  })
  it('long paths keep the bucket and the last two folders', () => {
    expect([shortPath('gs://marin-us-central2/checkpoints/some-team/llama-8b-tootsie-run-42/step-12000/'), shortPath('gs://b/short/path/')])
      .toEqual(['marin-us-central2/…/llama-8b-tootsie-run-42/step-12000/', 'b/short/path/'])
    expect(topFolders(['gs://b/x/'], { 'gs://b/x/': { bytes: 0, objects: 0 } })).toBe('`b/x/` 0 B')
  })
  it('sibling paths under a shared folder: the folder once, then each from there, so long run names still tell them apart', () => {
    const iso = 'gs://marin-us-central2/checkpoints/isoflop'
    const r1 = `${iso}/isoflop-9e+19-d2048-L21-B32-nemo-wider-depth-adapt/checkpoints`
    const r2 = `${iso}/isoflop-3e+19-d1792-L18-B16-nemo-wider-depth-adapt/checkpoints`
    const st = { [`${r1}/step-10000/`]: { bytes: 2 ** 40, objects: 1 }, [`${r2}/step-10000/`]: { bytes: 2 ** 41, objects: 1 } }
    expect(topFolders([`${r1}/step-10000/`, `${r2}/step-10000/`], st)).toBe(
      'in `marin-us-central2/checkpoints/isoflop/`: `isoflop-3e+19-d1792-L18-…er-depth-adapt/…/step-10000/` 2.0 TiB, `isoflop-9e+19-d2048-L21-…er-depth-adapt/…/step-10000/` 1.0 TiB')
  })
  it('the old parent, once the plan moved on, keeps what its thread staged, deleted and left', () => {
    const m = closedParent(4, 'https://s', 'https://ws.slack.com/archives/C/p1')
    const kept = closedParent(4, 'https://s', null, ['deleted: 2 prefixes · 2.0 TiB · 10 objects (1 real run: ann)', 'staged by ann'])
    expect([m.text, lines(m), lines(kept)]).toEqual([
      'Staged plan #4: continued in a new thread',
      ['*<https://s/staged|Staged plan #4>* · this thread is done; continued in <https://ws.slack.com/archives/C/p1|a new thread>.'],
      ['*<https://s/staged|Staged plan #4>* · this thread is done; continued in a new thread.', 'deleted: 2 prefixes · 2.0 TiB · 10 objects (1 real run: ann)', 'staged by ann'],
    ])
    // with its card (that thread's window): an image block after the text
    expect(types(closedParent(4, 'https://s', null, [], 'https://s/og/staged.png?th=1-2').blocks)).toEqual(['section', 'image'])
  })
})

describe('senders', () => {
  it('an event posts as the person (their Slack avatar), else their local part with a generic icon; each carries the face to badge with what they did', () => {
    const ANN = { name: 'Ann Bee', image: 'https://img/a.png' }
    expect([
      personSender('a.b@example.org', ANN, 'staged'),
      personSender('c.d@example.org', undefined, 'staged'),
      personSender('a.b@example.org', ANN, 'dispatched', 'dry'),
      personSender('a.b@example.org', ANN, 'finished', 'real'),
      personSender('a.b@example.org', ANN, 'rejected'),
      personSender('a.b@example.org', ANN, 'noted'),
      PLAN_SENDER,
    ]).toEqual([
      { username: 'Ann Bee · staged', icon_url: 'https://img/a.png', face: { email: 'a.b@example.org', image: 'https://img/a.png', badge: 'staged' } },
      { username: 'c.d · staged', icon_emoji: ':bust_in_silhouette:', face: { email: 'c.d@example.org', image: null, badge: 'staged' } },
      { username: 'Ann Bee · dry run', icon_url: 'https://img/a.png', face: { email: 'a.b@example.org', image: 'https://img/a.png', badge: 'dry' } },
      { username: 'Ann Bee · finished', icon_url: 'https://img/a.png', face: { email: 'a.b@example.org', image: 'https://img/a.png', badge: 'finished' } },
      { username: 'Ann Bee · rejected', icon_url: 'https://img/a.png', face: { email: 'a.b@example.org', image: 'https://img/a.png', badge: 'undone' } },
      { username: 'Ann Bee · noted', icon_url: 'https://img/a.png' },
      { username: 'Staged deletions', icon_emoji: ':wastebasket:' },
    ])
  })
})

describe('D1', () => {
  describe('the plan card', () => {
    const base = { planId: 7, siteUrl: 'https://site.example.org', items: 3, batches: 2, stagers: [] as string[], digest: 'D1', closed: false, runs: [] as RunRow[] }
    it('an image block last, only with an image and items (or something the thread deleted)', () => {
      const v = { ...base, image: 'https://site.example.org/og/staged.png?v=abc&sig=x' }
      expect([types(renderParent(v).blocks), renderParent(v).blocks[1], types(renderParent({ ...v, items: 0 }).blocks), types(renderParent(base).blocks)]).toEqual([
        ['section', 'image'],
        { type: 'image', image_url: 'https://site.example.org/og/staged.png?v=abc&sig=x', alt_text: 'Plan #7: what its thread staged, as a treemap' },
        ['section'],
        ['section'],
      ])
    })
    it('no card without cards on, nor for a non-https origin (Slack fetches it); with them, a full card backed by a fresh `og_tokens` row (cw `0010`)', async () => {
      const { db, raw } = await sqliteD1()
      const off = await stagedCardUrl({ SESSION_SECRET: 's3cret' }, db, 'https://site.example.org', 'abcdef0123456789', 1790000000)
      const local = await stagedCardUrl({ OG_CARDS: '1', SESSION_SECRET: 's3cret' }, db, 'http://localhost:3254', 'abcdef0123456789', 1790000000)
      const on = await stagedCardUrl({ OG_CARDS: '1', SESSION_SECRET: 's3cret' }, db, 'https://site.example.org', 'abcdef0123456789', 1790000000)
      const rows = raw.prepare('SELECT token, kind, view, page, minted_by, minted_ts, exp_day FROM og_tokens').all() as { token: string }[]
      expect([off, local, on?.replace(/t=[a-z0-9]{12}&/, 't=<token>&').replace(/sig=\w+$/, 'sig=<sig>'), rows.map(r => ({ ...r, token: r.token.length }))]).toEqual([
        null,
        null,
        'https://site.example.org/og/staged.png?t=<token>&v=abcdef01c3&sig=<sig>',
        [{ token: 12, kind: 'staged', view: '', page: '/staged', minted_by: 'slack:staged', minted_ts: 1790000000, exp_day: 293 }],
      ])
      expect(on).toContain(`t=${rows[0].token}&`)
    })
  })

  it('an emptied queue claims no deletions: XML replies can\'t prove them, and neither can a run with skips', () => {
    expect(QUEUE_EMPTIED).toBe(':checkered_flag: Queue emptied: nothing staged here is left to delete (each prefix had a real run recorded, or was empty at the scan).')
  })
  describe('queueWasEmpty: a stage into an emptied queue starts a new thread', () => {
    const items = ['gs://b/a/', 'gs://b/c/', 'gs://b/new/']
    const fresh = new Set(['gs://b/new/'])
    it('every older item deleted by a real run, or empty (or absent) at the scan → empty', () => {
      expect([
        queueWasEmpty(items, fresh, new Set(['gs://b/a/', 'gs://b/c/']), null),
        queueWasEmpty(items, fresh, new Set(['gs://b/a/']), { 'gs://b/c/': 0 }),
        queueWasEmpty(['gs://b/new/'], fresh, new Set(), null),
        queueWasEmpty(items, fresh, new Set(['gs://b/a/']), {}),
      ]).toEqual([true, true, true, true])
    })
    it('any older item still holding bytes, or unsized and not deleted → not empty', () => {
      expect([
        queueWasEmpty(items, fresh, new Set(['gs://b/a/']), { 'gs://b/c/': 5 }),
        queueWasEmpty(items, fresh, new Set(['gs://b/a/']), null),
      ]).toEqual([false, false])
    })
  })
})

describe('an undo a run recorded, where soft delete is off now', () => {
  const base = { planId: 7, siteUrl: 'https://s', items: 1, batches: 1, stagers: [], digest: 'D1', closed: false }
  const real = run({ mode: 'real', run_id: 'r1', undo_deadline: 1_790_604_800 })
  const off = { buckets: ['b1'], asOf: '2026-11-05' }
  const ATTEMPTED: RunOutcome = { attempted: true, skipped: null, notSwept: [] }
  const line = (undoUnavailable?: { buckets: string[]; asOf: string } | null, lastOutcome: RunOutcome | null = ATTEMPTED, now = 1_790_000_000, undoUnseen?: boolean) =>
    (renderParent({ ...base, runs: [real], lastOutcome, undoUnavailable, undoUnseen, now }).blocks as { text?: { text?: string } }[])
      .flatMap(b => (b.text?.text ?? '').split('\n')).find(l => /^(Last real run|Real run)/.test(l))

  it('the parent\'s last-real-run line says so, with the bucket and the snapshot\'s date, in place of a deadline', () => {
    expect(line(off)).toBe('Last real run attempted 2.0 TiB / 1,234 objects; undo unavailable: soft delete is off on b1 (as of 2026-11-05).')
  })
  it('mixed buckets: the ones that are off', () => {
    expect(line({ buckets: ['b1', 'b3'], asOf: '2026-11-05' })).toBe('Last real run attempted 2.0 TiB / 1,234 objects; undo unavailable: soft delete is off on b1, b3 (as of 2026-11-05).')
  })
  it('nothing says whether its buckets\' soft delete is still on: the deadline, as depending on it; never "unavailable"', () => {
    expect([line(null, ATTEMPTED, 1_790_000_000, true), line(off, ATTEMPTED, 1_790_000_000, true)]).toEqual([
      "Last real run attempted 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z if the buckets' soft delete is still on (this site can't see it).",
      'Last real run attempted 2.0 TiB / 1,234 objects; undo unavailable: soft delete is off on b1 (as of 2026-11-05).',
    ])
  })
  it('its buckets on as of the reading, or another executor (nothing passed): the deadline, as recorded', () => {
    expect([line(null), line(undefined)]).toEqual([
      'Last real run attempted 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z.',
      'Last real run attempted 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z.',
    ])
  })
  it('keeps what else the line says: a lower bound, the skips', () => {
    expect(line(off, { attempted: true, skipped: { bytes: 3 * 1024 ** 3, objects: 5678 }, notSwept: [], totals: 'lower-bound' }))
      .toBe('Last real run attempted at least 2.0 TiB / 1,234 objects; undo unavailable: soft delete is off on b1 (as of 2026-11-05). Skipped, no generation: *3.0 GiB* / 5,678 objects left in place.')
  })
  it('a run past its recorded window is history either way', () => {
    expect(line(off, ATTEMPTED, 1_790_604_800)).toBeUndefined()
  })
  it('a run\'s finish says so too, and a killed one drops the word on what undo restores', () => {
    expect([
      runEvent(real, 'finished', { undoUnavailable: off }),
      runEvent(real, 'finished', { outcome: { attempted: false, skipped: null, notSwept: [], unread: true }, undoUnavailable: off }),
      runEvent({ ...real, plan_digest: '' }, 'failed', { outcome: { ...ATTEMPTED, totals: 'exact' }, undoUnavailable: off }),
      runEvent({ ...real, plan_digest: '' }, 'failed', { outcome: { ...ATTEMPTED, totals: 'lower-bound' }, undoUnavailable: off }),
      runEvent(real, 'finished', { undoUnavailable: null }),
    ]).toEqual([
      ':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; undo unavailable: soft delete is off on b1 (as of 2026-11-05).',
      ':warning: Real deletion `r1` finished, totals unread: recorded *2.0 TiB* / 1,234 objects; undo unavailable: soft delete is off on b1 (as of 2026-11-05).',
      ':warning: *Real deletion* `r1` ended unsuccessfully: attempted *2.0 TiB* / 1,234 objects; undo unavailable: soft delete is off on b1 (as of 2026-11-05).',
      ':warning: *Real deletion* `r1` ended before recording its end: attempted at least *2.0 TiB* / 1,234 objects, from its progress files, which can lag what it did; undo unavailable: soft delete is off on b1 (as of 2026-11-05).',
      ':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www).',
    ])
  })
  it('a run that recorded no window keeps its own reason', () => {
    expect(runEvent({ ...real, undo_deadline: null, soft_delete_days: 0 }, 'finished', { undoUnavailable: off }))
      .toBe(':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; no undo (soft delete off).')
  })
})

describe('a last real run that was undone', () => {
  const base = { planId: 7, siteUrl: 'https://s', items: 1, batches: 1, stagers: [], digest: 'D1', closed: false }
  const real = run({ mode: 'real', run_id: 'r1', undo_deadline: 1_790_604_800 })
  const off = { buckets: ['b1'], asOf: '2026-11-05' }
  const line = (undo_state: string, o: { undoUnavailable?: typeof off | null; undoUnseen?: boolean; now?: number } = {}) =>
    (renderParent({ ...base, runs: [{ ...real, undo_state }], now: 1_790_000_000, ...o }).blocks as { text?: { text?: string } }[])
      .flatMap(b => (b.text?.text ?? '').split('\n')).find(l => /^(Last real run|Real run)/.test(l))

  it('the parent says it was undone, not that it is undoable', () => {
    expect(line('full')).toBe('Last real run deleted 2.0 TiB / 1,234 objects, since undone.')
  })
  it('an undone run has no undo left to qualify: no deadline, no "unavailable", no "if soft delete is still on"', () => {
    expect([line('full', { undoUnavailable: off }), line('full', { undoUnseen: true })]).toEqual([
      'Last real run deleted 2.0 TiB / 1,234 objects, since undone.',
      'Last real run deleted 2.0 TiB / 1,234 objects, since undone.',
    ])
  })
  it('a partly undone run says so, and what the rest has: its deadline, that it depends on soft delete, or that it is unavailable', () => {
    expect([line('partial'), line('partial', { undoUnseen: true }), line('partial', { undoUnavailable: off })]).toEqual([
      'Last real run deleted 2.0 TiB / 1,234 objects, since partly undone; the rest undoable until 2026-09-28 14:13Z.',
      "Last real run deleted 2.0 TiB / 1,234 objects, since partly undone; the rest undoable until 2026-09-28 14:13Z if the buckets' soft delete is still on (this site can't see it).",
      'Last real run deleted 2.0 TiB / 1,234 objects, since partly undone; undo unavailable: soft delete is off on b1 (as of 2026-11-05).',
    ])
  })
  it('nothing undone: the deadline, as before', () => {
    expect(line('none')).toBe('Last real run deleted 2.0 TiB / 1,234 objects, undoable until 2026-09-28 14:13Z.')
  })
  it('past its recorded window it is history, undone or not', () => {
    expect([line('full', { now: 1_790_604_800 }), line('partial', { now: 1_790_604_800 })]).toEqual([undefined, undefined])
  })
  it('a run\'s own event, rendered from a row an undo already reached, says the same', () => {
    expect([
      runEvent({ ...real, undo_state: 'full' }, 'finished'),
      runEvent({ ...real, undo_state: 'full' }, 'finished', { undoUnavailable: off }),
      runEvent({ ...real, undo_state: 'partial' }, 'finished'),
      runEvent({ ...real, undo_state: 'partial' }, 'finished', { undoUnavailable: off }),
      runEvent({ ...real, undo_state: 'none' }, 'finished'),
      runEvent({ ...real, undo_state: 'full', plan_digest: '' }, 'failed', { outcome: { attempted: true, skipped: null, notSwept: [], totals: 'exact' } }),
    ]).toEqual([
      ':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; since undone.',
      ':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; since undone.',
      ':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; since partly undone, the rest undoable until 2026-09-28 14:13Z (www).',
      ':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; since partly undone; undo unavailable: soft delete is off on b1 (as of 2026-11-05).',
      ':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; undoable until 2026-09-28 14:13Z (www).',
      ':warning: *Real deletion* `r1` ended unsuccessfully: attempted *2.0 TiB* / 1,234 objects; since undone.',
    ])
  })
  it('an undone run that recorded no window (an executor whose undo needs none) says undone, not nothing', () => {
    expect(runEvent({ ...real, undo_deadline: null, undo_state: 'full' }, 'finished')).toBe(':white_check_mark: Real deletion `r1` finished: deleted *2.0 TiB* / 1,234 objects; since undone.')
  })
})

it('explains an empty completed review without claiming soft delete is off', () => {
  expect(runEvent(run({ run_id: 'empty', mode: 'real', deleted_bytes: 0, deleted_objects: 0, undo_deadline: null, soft_delete_days: 0 }), 'finished', {
    outcome: { attempted: true, skipped: null, notSwept: [], preserved: { bytes: 12, objects: 3 } },
  })).toBe(':warning: Real deletion `empty` finished: attempted *0 B* / 0 objects; nothing to undo (no objects processed). Preserved since staging: *12 B* / 3 newer or changed objects.')
})

describe('threadDeleted', () => {
  it('sums the bands of real runs started in the thread and finished, none undone or empty; prefixes once; null when none', async () => {
    const { db, raw } = await sqliteD1()
    raw.exec("INSERT INTO plans (id, name, state, created_by, created_ts) VALUES (1, 'Staged', 'open', 'ann', 1)")
    const run = raw.prepare(`INSERT INTO deletion_runs (run_id, ${RUN_DIR}, scan, head, exec_head, actor, mode, started_ts, finished_ts, plan_digest, log_dir, plan_id) VALUES (?, 'p', 'S', 0, 0, ?, ?, ?, ?, 'D', 'd', 1)`)
    const band = raw.prepare('INSERT INTO deletion_bands (run_id, prefix, bytes, objects, undone_objects) VALUES (?, ?, ?, ?, ?)')
    run.run('before', 'cy', 'real', 50, 60); band.run('before', 'gs://b/old/', 7, 1, 0)
    run.run('r1', 'bo', 'real', 100, 200); band.run('r1', 'gs://b/a/', 50, 5, 0); band.run('r1', 'gs://b/u/', 9, 3, 1); band.run('r1', 'gs://b/z/', 0, 0, 0)
    run.run('r2', 'ann', 'real', 300, 400); band.run('r2', 'gs://b/a/', 20, 2, 0); band.run('r2', 'gs://b/c/', 30, 3, 0)
    run.run('dry', 'cy', 'dry', 300, 400); band.run('dry', 'gs://b/d/', 99, 9, 0)
    run.run('running', 'cy', 'real', 500, null); band.run('running', 'gs://b/e/', 99, 9, 0)
    expect([await threadDeleted(db, 1, 100), await threadDeleted(db, 1, 1000)]).toEqual([
      { prefixes: 2, b: 100, o: 10, runs: 2, actors: ['ann', 'bo'] },
      null,
    ])
  })
  it('counts what bands held back (outside review + overwritten), and a run that only held back by its run and actor, not its prefix', async () => {
    const { db, raw } = await sqliteD1()
    raw.exec("INSERT INTO plans (id, name, state, created_by, created_ts) VALUES (1, 'Staged', 'open', 'ann', 1)")
    const run = raw.prepare(`INSERT INTO deletion_runs (run_id, ${RUN_DIR}, scan, head, exec_head, actor, mode, started_ts, finished_ts, plan_digest, log_dir, plan_id) VALUES (?, 'p', 'S', 0, 0, ?, 'real', ?, ?, 'D', 'd', 1)`)
    const band = raw.prepare('INSERT INTO deletion_bands (run_id, prefix, bytes, objects, drift_new_objects, overwritten, undone_objects) VALUES (?, ?, ?, ?, ?, ?, 0)')
    run.run('r1', 'bo', 100, 200); band.run('r1', 'gs://b/a/', 50, 5, 2, 1)
    run.run('r2', 'lu', 300, 400); band.run('r2', 'gs://b/k/', 0, 0, 1_990_354, 0)
    run.run('r3', 'cy', 500, 600); band.run('r3', 'gs://b/z/', 0, 0, 0, 0)
    expect([await threadDeleted(db, 1, 100), await threadDeleted(db, 1, 300), await threadDeleted(db, 1, 500)]).toEqual([
      { prefixes: 1, b: 50, o: 5, held: 1_990_357, runs: 2, actors: ['bo', 'lu'] },
      { prefixes: 0, b: 0, o: 0, held: 1_990_354, runs: 1, actors: ['lu'] },
      null,
    ])
  })
})
