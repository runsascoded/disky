import { describe, expect, it } from 'vitest'
import { planDigest, realRun, type RunRow } from '../functions/_lib/plans'
import {
  attemptOnly, itemsDigest, reusableDryRun, totalsLowerBound,
  commonBucketPrefix, deletedBuckets, type DeletionRun, EXEC_CAPS, elapsed, elapsedDetails, type ExecJob, fmtDur, expectedOf, joinRuns, localStamp, loggedOf, plannedOf, runControls,
  progressEstimate, type ProgressFile, progressFromSamples, runDirHref, runFileHref, runFilesRel, runIdTime, runJobId, runLabel, SETTLE_S, sumProgress, undoStatus, verifyRun, viewActive, viewBuckets, viewSettling, viewState, viewUnsettled, viewLive, runErrors,
} from './runs'

const GCS_JOB = 'gcs-sweep-real-20260928-120000z'
const GCS_RUN = '2026-09-27-p3/20260928T121500Z'
const run = (o: Partial<DeletionRun> = {}): DeletionRun => ({
  run_id: GCS_RUN, plan_id: 3, mode: 'real', scan: '2026-09-27', actor: 'ann', started_ts: 1000, finished_ts: 5000,
  deleted_bytes: 600, deleted_objects: 6, skipped_gone: 2, skipped_overwritten: 1, drift_dirs: 0, ledger_drift_dirs: 0,
  undo_deadline: 9000, undo_state: 'none', purge_state: 'none', log_dir: `gs://data/sweep/runs/${GCS_JOB}`, buckets: 'b1', ...o,
})
const job = (o: Partial<ExecJob> & { job_id: string }): ExecJob => ({ op: 'sweep', state: 'SUCCEEDED', created: '2026-09-28T12:00:00Z', ...o })

it('laptop runs distinguish queued, acknowledged, legacy pending and completed with path issues', () => {
  const states = [
    run({ log_dir: 'laptop', finished_ts: null, selected_items_json: '["file:///a"]' }),
    run({ log_dir: 'laptop', finished_ts: null, executor_started_ts: 1100 }),
    run({ log_dir: 'laptop', finished_ts: null }),
    run({ log_dir: 'laptop', execution_errors_json: '[["file:///a","access denied"]]' }),
    run({ log_dir: 'laptop', execution_errors_json: '[]' }),
  ].map(run => ({ key: run.run_id, run, ops: [] }))
  expect(states.map(viewState)).toEqual(['QUEUED', 'RUNNING', 'PENDING', 'COMPLETED_WITH_ERRORS', 'DONE'])
  expect(states.map(viewLive)).toEqual([true, true, true, false, false])
  expect(runErrors(states[3].run)).toEqual([['file:///a', 'access denied']])
})

describe('runJobId — the Batch job behind a run', () => {
  it('gcs: the log dir\'s job; cw: the run id itself; a CLI run: its run id', () => {
    expect([
      runJobId(run()),
      runJobId({ run_id: 'cw-sweep-dry-20260928-120000z', log_dir: 'gs://data/sweep/cw/runs/cw-sweep-dry-20260928-120000z' }),
      runJobId({ run_id: GCS_RUN, log_dir: 'gs://data/sweep/2026-09-27-p3/' }),
      runJobId({ run_id: GCS_RUN }),
    ]).toEqual([GCS_JOB, 'cw-sweep-dry-20260928-120000z', GCS_RUN, GCS_RUN])
  })
})

describe('viewSettling — an ended job whose run row has no totals yet', () => {
  // the job ended at 12:00:00Z + 2,700 s; its run row is the page's copy, read before the jobs route recorded the totals
  const end = Date.parse('2026-09-28T12:00:00Z') / 1000 + 2700
  const view = (r: Partial<DeletionRun>, j: Partial<ExecJob> | null) => ({
    key: GCS_RUN, run: run(r), ...(j ? { job: job({ job_id: GCS_JOB, run_secs: 2700, ...j }) } : {}), ops: [],
  })
  it('settles after its job ends until its totals arrive, for SETTLE_S; a live, recorded or jobless run doesn\'t', () => {
    const cases = [
      view({ finished_ts: null, deleted_objects: 0 }, {}),
      view({ finished_ts: null, deleted_objects: 0 }, { state: 'FAILED' }),
      view({ finished_ts: 5000 }, {}),
      view({ finished_ts: null }, { state: 'RUNNING' }),
      view({ finished_ts: null }, null),
      view({ finished_ts: null }, { created: undefined }),
    ]
    // `viewUnsettled` (first): the same with no clock, what has the page re-read the rows after a fresh jobs list
    expect(cases.map(v => [viewUnsettled(v), viewSettling(v, end + 30), viewSettling(v, end + SETTLE_S), viewActive(v, end + SETTLE_S)])).toEqual([
      [true, true, false, false],
      [true, true, false, false],
      [false, false, false, false],
      [false, false, false, true],
      [false, false, false, false],
      [true, false, false, false],
    ])
  })
})

describe('expectedOf — the selection total a live run shows until its manifest says', () => {
  const expected = { bytes: 137_000, objects: 754 }
  it('a live job has it; a finished one, or one dispatched without a total, has none', () => {
    expect([
      expectedOf({ key: 'a', job: job({ job_id: 'a', state: 'RUNNING', expected }), ops: [] }),
      expectedOf({ key: 'b', job: job({ job_id: 'b', state: 'QUEUED', expected }), ops: [] }),
      expectedOf({ key: 'c', job: job({ job_id: 'c', state: 'FAILED', expected }), ops: [] }),
      expectedOf({ key: 'd', job: job({ job_id: 'd', state: 'RUNNING' }), ops: [] }),
      expectedOf({ key: 'e', run: run(), ops: [] }),
    ]).toEqual([expected, expected, null, null, null])
  })
})

describe('joinRuns — one row per run (+ its job and ops), then every unrecorded run job', () => {
  it('joins by job id, attaches undo ops, then the unrecorded run jobs (any plan, or none), newest first', () => {
    const older = run({ run_id: '2026-09-26-p3/20260926T000000Z', started_ts: 500, log_dir: 'gs://data/sweep/runs/gcs-sweep-dry-20260926-000000z', mode: 'dry' })
    const jobs = [
      job({ job_id: GCS_JOB, state: 'SUCCEEDED', plan_id: 3 }),
      job({ job_id: 'gcs-undo-20260929-000000z', op: 'undo', target: GCS_RUN, state: 'RUNNING' }),
      job({ job_id: 'gcs-sweep-dry-20260930-000000z', state: 'QUEUED', plan_id: 3, created: '2026-09-30T00:00:00Z' }),
      job({ job_id: 'gcs-sweep-dry-20260930-010000z', state: 'QUEUED', plan_id: 4, created: '2026-09-30T01:00:00Z' }),
      job({ job_id: 'gcs-sweep-dry-20250101-000000z', state: 'SUCCEEDED', plan_id: null, created: '2025-01-01T00:00:00Z' }),
    ]
    const views = joinRuns([older, run()], jobs)
    expect(views.map(v => [v.key, v.job?.job_id ?? null, v.ops.map(o => o.job_id)])).toEqual([
      ['gcs-sweep-dry-20260930-010000z', 'gcs-sweep-dry-20260930-010000z', []],
      ['gcs-sweep-dry-20260930-000000z', 'gcs-sweep-dry-20260930-000000z', []],
      ['gcs-sweep-dry-20250101-000000z', 'gcs-sweep-dry-20250101-000000z', []],
      [GCS_RUN, GCS_JOB, ['gcs-undo-20260929-000000z']],
      ['2026-09-26-p3/20260926T000000Z', null, []],
    ])
    expect(views.map(viewState)).toEqual(['QUEUED', 'QUEUED', 'SUCCEEDED', 'SUCCEEDED', 'DONE'])
  })
})

describe('elapsed / fmtDur / buckets / paths', () => {
  it('elapsed tooltips distinguish recorded executor times from Batch running time', () => {
    expect(elapsedDetails({ key: 'a', run: run(), job: job({ job_id: GCS_JOB, created: '1970-01-01T00:10:00Z', run_secs: 61 }), ops: [] }, 'UTC')).toEqual([
      'Dispatched: Jan 1, 1970, 12:10:00 AM UTC (00:10:00Z)',
      'Executor started: Jan 1, 1970, 12:16:40 AM UTC (00:16:40Z)',
      'Executor finished: Jan 1, 1970, 1:23:20 AM UTC (01:23:20Z)',
      'Elapsed is Batch running time, excluding queueing; executor timestamps cover its recorded work.',
    ])
    expect(elapsedDetails({ key: 'a', run: run({ finished_ts: null }), job: job({ job_id: GCS_JOB, state: 'RUNNING', created: undefined }), ops: [] }, 'UTC')).toEqual([
      'Executor started: Jan 1, 1970, 12:16:40 AM UTC (00:16:40Z)',
      'Executor still running',
    ])
    expect(elapsedDetails({ key: 'a', job: job({ job_id: GCS_JOB, created: undefined }), ops: [] })).toEqual(['Executor start/end not recorded'])
  })
  it('elapsed: Batch\'s run time, else the recorded span, else (live) since start', () => {
    expect([
      elapsed({ key: 'a', run: run(), job: job({ job_id: GCS_JOB, run_secs: 61 }), ops: [] }, 9999),
      elapsed({ key: 'a', run: run(), ops: [] }, 9999),
      elapsed({ key: 'a', run: run({ finished_ts: null }), job: job({ job_id: GCS_JOB, state: 'RUNNING' }), ops: [] }, 1600),
      elapsed({ key: 'a', run: run({ finished_ts: null }), ops: [] }, 1600),
    ]).toEqual([61, 4000, 600, null])
  })
  it('fmtDur', () => {
    expect([fmtDur(59), fmtDur(125), fmtDur(3 * 3600 + 5 * 60), fmtDur(50 * 3600)]).toEqual(['0m', '2m', '3h 05m', '2d 2h'])
  })
  it('localStamp: the viewer\'s time, labelled, then UTC (with its date when that differs)', () => {
    expect([
      localStamp(1795536484, 'America/New_York'),
      localStamp(1795575600, 'America/New_York'),
    ]).toEqual([
      'Nov 24, 2026, 11:08:04 AM EST (16:08:04Z)',
      'Nov 24, 2026, 10:00:00 PM EST (2026-11-25 03:00:00Z)',
    ])
  })
  it('runIdTime: the UTC time either run-id family names, else null', () => {
    expect([
      runIdTime('cw-sweep-real-20261124-160803z'),
      runIdTime('2026-10-03-p1/20261004T034042Z'),
      runIdTime('cw-sweep-real-custom'),
    ]).toEqual([Date.UTC(2026, 10, 24, 16, 8, 3) / 1000, Date.UTC(2026, 9, 4, 3, 40, 42) / 1000, null])
  })
  it('runLabel: both run-id families at minute precision, else a readable fallback', () => {
    expect([
      runLabel('2026-10-03-p1/20261004T034042Z'),
      runLabel('gcs-sweep-dry-20261004-020914z'),
      runLabel('cw-sweep-real-custom'),
    ]).toEqual(['2026-10-04 03:40Z', '2026-10-04 02:09Z', 'custom'])
  })
  it('viewBuckets: the recorded cut, else the job\'s', () => {
    expect([
      viewBuckets({ key: 'a', run: run({ buckets: 'b2,b1' }), ops: [] }),
      viewBuckets({ key: 'a', run: run({ buckets: null }), job: job({ job_id: GCS_JOB, buckets: ['b3'] }), ops: [] }),
      viewBuckets({ key: 'a', run: run({ buckets: null }), ops: [] }),
    ]).toEqual([['b2', 'b1'], ['b3'], []])
  })
  it('commonBucketPrefix: a shared `<word>-` only', () => {
    expect([
      commonBucketPrefix(['fleet-us-east1', 'fleet-eu-west4', 'fleet-us-central2']),
      commonBucketPrefix(['fleet-us-east1', 'fleet-us-east5']),
      commonBucketPrefix(['alpha', 'beta']),
      commonBucketPrefix(['only-one']),
    ]).toEqual(['fleet-', 'fleet-us-', '', ''])
  })
  it('runFilesRel: the run dir below its bucket, slash-terminated', () => {
    expect([runFilesRel(`gs://data/sweep/runs/${GCS_JOB}`), runFilesRel('gs://data/sweep/x/')]).toEqual([`sweep/runs/${GCS_JOB}/`, 'sweep/x/'])
  })
  it('run artifact links use the files proxy, not the retired SPA route', () => {
    expect([
      runFileHref('sweep/runs/a b/plan.json'),
      runDirHref('sweep/runs/a b/would-delete/'),
    ]).toEqual([
      '/v1/files/get?path=sweep%2Fruns%2Fa%20b%2Fplan.json',
      '/v1/files/list?prefix=sweep%2Fruns%2Fa%20b%2Fwould-delete%2F',
    ])
  })
})

describe('run-dir files: planned, progress, logged', () => {
  it('rough ETA counts decisions, excludes finished bucket rates and rejects stale/empty samples', () => {
    const ps: ProgressFile[] = [
      { roots: 2, roots_done: 2, decisions: { delete: 100, skipped_gone: 20 }, delete_bytes: 1000, started: '2026-09-28T12:00:00Z', updated: '2026-09-28T12:00:10Z', done: true },
      { roots: 10, roots_done: 0, decisions: { delete: 40, skipped_overwritten: 10 }, delete_bytes: 500, started: '2026-09-28T12:01:00Z', updated: '2026-09-28T12:01:10Z', done: false },
    ]
    const now = Date.parse('2026-09-28T12:01:10Z') / 1000
    expect([
      progressEstimate(ps, 1000, now),
      progressEstimate(ps, 1000, now + 91),
      progressEstimate(ps, undefined, now),
      progressEstimate([], 1000, now),
      progressEstimate(ps, 100, now),
    ]).toEqual([
      { decided: 170, percent: 17, secondsLeft: 166, stale: false },
      { decided: 170, percent: 17, secondsLeft: null, stale: true },
      { decided: 170, percent: null, secondsLeft: null, stale: false },
      { decided: 0, percent: 0, secondsLeft: null, stale: false },
      { decided: 170, percent: 100, secondsLeft: null, stale: false },
    ])
  })

  it('a sampled run (no run dir to read) takes each bucket\'s newest sample, started at its first; a later threshold keeps it fresh', () => {
    const s = (bucket: string, ts: number, deletes: number, done = 0) => ({ bucket, ts, deletes, bytes: deletes * 10, gone: 3, overwritten: 1, failed: 0, done, bytes_exact: 1 })
    const T = Date.parse('2026-11-24T17:00:00Z') / 1000
    const ps = progressFromSamples([s('b', T + 120, 900), s('a', T + 60, 50, 1), s('b', T, 0), s('b', T + 60, 400), s('a', T, 10)])
    expect(ps).toEqual([
      { roots: 0, roots_done: 0, decisions: { delete: 50, skipped_gone: 3, skipped_overwritten: 1, delete_failed: 0 }, delete_bytes: 500, started: '2026-11-24T17:00:00.000Z', updated: '2026-11-24T17:01:00.000Z', done: true },
      { roots: 0, roots_done: 0, decisions: { delete: 900, skipped_gone: 3, skipped_overwritten: 1, delete_failed: 0 }, delete_bytes: 9000, started: '2026-11-24T17:00:00.000Z', updated: '2026-11-24T17:02:00.000Z', done: false },
    ])
    expect([progressFromSamples([]), progressEstimate(ps, 10000, T + 120 + 150), progressEstimate(ps, 10000, T + 120 + 150, 180)]).toEqual([
      [],
      { decided: 958, percent: 9.58, secondsLeft: null, stale: true },
      { decided: 958, percent: 9.58, secondsLeft: 1201, stale: false },
    ])
  })
  it('plannedOf: the total, else the buckets\' sum', () => {
    expect([
      plannedOf({ buckets: {}, total: { eligible: { bytes: 10, objects: 2 } } }),
      plannedOf({ buckets: { b1: { eligible: { bytes: 10, objects: 2 } }, b2: { eligible: { bytes: 5, objects: 1 } }, b3: {} } }),
    ]).toEqual([{ bytes: 10, objects: 2 }, { bytes: 15, objects: 3 }])
  })
  it('sumProgress: totals over buckets; the rate counts only buckets still running', () => {
    expect(sumProgress([
      { roots: 4, roots_done: 4, decisions: { delete: 100, skipped_gone: 3 }, delete_bytes: 1000, started: '2026-09-28T12:00:00Z', updated: '2026-09-28T12:00:10Z', done: true },
      { roots: 10, roots_done: 2, decisions: { delete: 50 }, delete_bytes: 500, started: '2026-09-28T12:01:00Z', updated: '2026-09-28T12:01:10Z', done: false },
    ])).toEqual({ deletes: 150, gone: 3, bytes: 1500, roots: 14, roots_done: 6, rate: 5 })
  })
  it('loggedOf: decisions, bytes, drifted / failed dirs and stopped roots over buckets', () => {
    expect(loggedOf({ for_real: true, buckets: {
      b1: { decisions: { delete: 4, skipped_gone: 1 }, delete_bytes: 400, drift_dirs: [{}], failed_dirs: [], soft_delete_days: 7 },
      b2: { decisions: { delete: 2, skipped_overwritten: 1 }, delete_bytes: 200, interrupted: { roots_skipped: 3, roots: 9 } },
    } })).toEqual({ decisions: { delete: 6, skipped_gone: 1, skipped_overwritten: 1 }, bytes: 600, driftDirs: 1, failedDirs: 0, rootsSkipped: 3 })
  })
})

describe('verifyRun — log against D1, planned against decided', () => {
  const logged = { decisions: { delete: 6, skipped_gone: 2, skipped_overwritten: 1 }, bytes: 600, driftDirs: 0, failedDirs: 0, rootsSkipped: 0 }
  it('all agree', () => {
    expect(verifyRun(run(), { bytes: 900, objects: 9 }, logged).map(c => [c.label, c.ok])).toEqual([
      ['deleted objects: log = D1', true],
      ['deleted bytes: log = D1', true],
      ['gone: log = D1', true],
      ['overwritten: log = D1', true],
      ['drifted dirs: log = D1', true],
      ['planned objects = decided', true],
    ])
  })
  it('a lost record and a drift gap show their numbers; no log = no checks', () => {
    expect(verifyRun(run({ deleted_objects: 5 }), { bytes: 900, objects: 12 }, logged).filter(c => !c.ok)).toEqual([
      { label: 'deleted objects: log = D1', expected: 6, actual: 5, ok: false },
      { label: 'planned objects = decided', expected: 12, actual: 9, ok: false },
    ])
    expect(verifyRun(run(), { bytes: 900, objects: 9 }, null)).toEqual([])
  })
})

describe('totalsLowerBound — a real run closed with no final summary in its run dir', () => {
  const killed = run({ mode: 'real', finished_ts: 2000, plan_digest: '' })
  it('only once the file is known to be absent, on a finished real run that reviewed nothing', () => {
    expect([
      totalsLowerBound(killed, null),
      totalsLowerBound(killed, undefined),
      totalsLowerBound(killed, { for_real: true, buckets: {} }),
      totalsLowerBound({ ...killed, mode: 'dry' }, null),
      totalsLowerBound({ ...killed, finished_ts: null }, null),
      totalsLowerBound({ ...killed, plan_digest: 'D' }, null),
    ]).toEqual([true, false, false, false, false, false])
  })
})

describe('runControls — per executor capabilities', () => {
  const view = (r: DeletionRun, j?: Partial<ExecJob>, ops: ExecJob[] = []) => ({ key: r.run_id, run: r, ...(j ? { job: job({ job_id: GCS_JOB, ...j }) } : {}), ops })
  const gcs = EXEC_CAPS.sweep
  const cw = EXEC_CAPS['plan-sweep']
  it('a run with soft delete off offers no undo, on gcs or to an admin', () => {
    const off = run({ mode: 'real', finished_ts: 2000, undo_deadline: null, undo_state: 'none', soft_delete_days: 0 })
    expect(runControls(view(off), gcs, true, 2500)).toEqual({ stop: false, undo: false, purge: false, undoing: false, undoOff: 'No undo: a bucket in this run had soft delete off, so what it deleted there is gone for good.' })
  })
  it('a run closed from what it wrote offers undo: its window is set', () => {
    const killed = run({ mode: 'real', finished_ts: 2000, plan_digest: '', undo_deadline: 3000, undo_state: 'none' })
    expect(runControls(view(killed, { state: 'FAILED' }), gcs, true, 2500)).toEqual({ stop: false, undo: true, purge: false, undoing: false, undoOff: null })
  })
  it('a live run: stop (admins only)', () => {
    expect([
      runControls(view(run({ finished_ts: null }), { state: 'RUNNING' }), gcs, true, 2000),
      runControls(view(run({ finished_ts: null }), { state: 'RUNNING' }), gcs, false, 2000),
    ]).toEqual([
      { stop: true, undo: false, purge: false, undoing: false, undoOff: null },
      { stop: false, undo: false, purge: false, undoing: false, undoOff: null },
    ])
  })
  it('undo inside the window; not once it closed, once undone, while an undo runs, or for a dry run', () => {
    const undoJob = job({ job_id: 'gcs-undo-x', op: 'undo', target: GCS_RUN, state: 'RUNNING' })
    expect([
      runControls(view(run()), gcs, true, 8999).undo,
      runControls(view(run()), gcs, true, 9000).undo,
      runControls(view(run({ undo_state: 'full' })), gcs, true, 2000).undo,
      runControls(view(run(), undefined, [undoJob]), gcs, true, 2000),
      runControls(view(run({ mode: 'dry' })), gcs, true, 2000).undo,
    ]).toEqual([true, false, false, { stop: false, undo: false, purge: false, undoing: true, undoOff: 'An undo of this run is in progress.' }, false])
  })
  it('no recorded window: cw offers undo, gcs doesn\'t; purge only where the executor has it, after the window', () => {
    expect([
      runControls(view(run({ undo_deadline: null })), cw, true, 2000).undo,
      runControls(view(run({ undo_deadline: null })), gcs, true, 2000).undo,
      runControls(view(run({ purge_state: 'pending' })), cw, true, 9000).purge,
      runControls(view(run({ purge_state: 'pending' })), cw, true, 8999).purge,
      runControls(view(run({ purge_state: 'pending' })), gcs, true, 9000).purge,
    ]).toEqual([true, false, true, false, false])
  })
  it('a real run that recorded no deletes shows undo disabled, on either executor, windowed or not', () => {
    const nothing = (o: Partial<DeletionRun>) => runControls(view(run({ deleted_objects: 0, deleted_bytes: 0, ...o })), cw, true, 2000)
    const off = { stop: false, undo: false, purge: false, undoing: false, undoOff: 'Nothing to undo: this run recorded no deletes.' }
    expect([
      nothing({ undo_deadline: null }),
      nothing({}),
      runControls(view(run({ deleted_objects: 0, deleted_bytes: 0 })), gcs, true, 2000),
    ]).toEqual([off, off, off])
  })
})

describe('attemptOnly — runs whose deleted count means attempted', () => {
  it('both generation executors on XML; a JSON one and a listing run keep their counts', () => {
    expect([
      attemptOnly({ contract: 'manifest-delete-generations', backend: 'xml' }),
      attemptOnly({ contract: 'reviewed-delete-generations' }),
      attemptOnly({ contract: 'reviewed-delete-generations', backend: 'json' }),
      attemptOnly({}),
      attemptOnly(null),
    ]).toEqual([true, true, false, false, false])
  })
})

describe('reusableDryRun — which path the confirm names', () => {
  const dryDir = (stamp: string) => `gs://data/sweep/runs/gcs-sweep-dry-${stamp}z`
  const dry = (o: Partial<DeletionRun>): DeletionRun => run({ mode: 'dry', plan_digest: 'D', log_dir: dryDir('20260928-120000'), ...o })
  const a = dry({ run_id: 'a', started_ts: 100 })
  const b = dry({ run_id: 'b', started_ts: 200, log_dir: dryDir('20260928-130000') })
  it('the newest dry run of exactly these items at this scan, on this plan', () => {
    const scan = '2026-09-27'
    expect(reusableDryRun([a, b], 3, 'D', scan)?.run_id).toBe('b')
    expect([
      reusableDryRun([a], 3, 'other digest', scan),
      reusableDryRun([a], 3, 'D', 'another scan'),
      reusableDryRun([a], 4, 'D', scan),
      reusableDryRun([{ ...a, mode: 'real' }], 3, 'D', scan),
      reusableDryRun([{ ...a, plan_digest: '' }], 3, 'D', scan),
      reusableDryRun([], 3, 'D', scan),
    ]).toEqual([null, null, null, null, null, null])
  })
  it('a newest dry run whose dir dispatch wouldn\'t reuse means a fresh manifest, not an older one', () => {
    expect(reusableDryRun([a, { ...b, log_dir: 'gs://data/elsewhere' }], 3, 'D', '2026-09-27')).toBe(null)
  })
  it('picks what dispatch\'s `realRun` picks', () => {
    const runs = [a, b, dry({ run_id: 'c', started_ts: 300, scan: 'another scan' }), dry({ run_id: 'd', started_ts: 400, plan_digest: 'E' })]
    const server = realRun(runs as unknown as RunRow[], 'D', 1, '2026-09-27')
    expect([server.ok && server.reviewed?.run_id, reusableDryRun(runs, 3, 'D', '2026-09-27')?.run_id]).toEqual(['b', 'b'])
  })
  it('digests the items as `planDigest` does', async () => {
    const lines = ['gs://b/z/', '=gs://b/a.bin', 'gs://b/a/']
    expect(await itemsDigest(lines)).toBe(await planDigest(lines))
  })
})

describe('an undo a run recorded, where soft delete is off now', () => {
  const view = (r: DeletionRun, j?: Partial<ExecJob>) => ({ key: r.run_id, run: r, ...(j ? { job: job({ job_id: GCS_JOB, ...j }) } : {}), ops: [] })
  const off = { buckets: ['b1'], asOf: '2026-11-05' }
  it('the undo control is not offered; with the buckets on, or no snapshot, it is', () => {
    expect([
      runControls(view(run()), EXEC_CAPS.sweep, true, 2000, off),
      runControls(view(run()), EXEC_CAPS.sweep, true, 2000, null),
      runControls(view(run()), EXEC_CAPS.sweep, true, 2000),
    ]).toEqual([
      { stop: false, undo: false, purge: false, undoing: false, undoOff: 'Undo unavailable: soft delete is off on b1 (as of 2026-11-05). Undo restores from what the bucket keeps after a delete, so its soft delete (versioning, on S3) has to be on.' },
      { stop: false, undo: true, purge: false, undoing: false, undoOff: null },
      { stop: false, undo: true, purge: false, undoing: false, undoOff: null },
    ])
  })
  it('every unavailable undo behaves one way: the control stays, disabled, with its reason; no control where none is expected', () => {
    const why = (r: DeletionRun, caps = EXEC_CAPS.sweep, admin = true, now = 2000, ops: ExecJob[] = []) => {
      const c = runControls({ ...view(r), ops }, caps, admin, now, null)
      return [c.undo, c.undoOff]
    }
    expect([
      why(run(), EXEC_CAPS.sweep, true, 9000),
      why(run({ undo_state: 'full' })),
      why(run({ undo_deadline: null, soft_delete_days: 0 })),
      why(run({ undo_deadline: null, soft_delete_days: null, min_soft_delete_days: 0 })),
      why(run({ undo_deadline: null })),
      why(run(), EXEC_CAPS.sweep, true, 2000, [job({ job_id: 'gcs-undo-x', op: 'undo', target: GCS_RUN, state: 'RUNNING' })]),
      why(run({ undo_state: 'partial' })),
      // cw: no recorded window is still an undo; a closed one isn't
      why(run({ undo_deadline: null }), EXEC_CAPS['plan-sweep']),
      why(run(), EXEC_CAPS['plan-sweep'], true, 9000),
      // not expected at all: a dry run, a run still going, a viewer
      why(run({ mode: 'dry' })),
      why(run({ finished_ts: null })),
      why(run(), EXEC_CAPS.sweep, false),
    ]).toEqual([
      [false, 'Undo window closed 1970-01-01 02:30 UTC.'],
      [false, 'Already undone.'],
      [false, 'No undo: a bucket in this run had soft delete off, so what it deleted there is gone for good.'],
      [false, 'No undo promised: this run required no soft delete and recorded no retention, so treat its deletes as permanent.'],
      [false, 'This run recorded no undo window.'],
      [false, 'An undo of this run is in progress.'],
      [true, null],
      [true, null],
      [false, 'Undo window closed 1970-01-01 02:30 UTC.'],
      [false, null],
      [false, null],
      [false, null],
    ])
  })
  it('only the `sweep` executor restores from soft delete: `plan-sweep` reads no snapshot', () => {
    expect([EXEC_CAPS.sweep.softDelete, EXEC_CAPS['plan-sweep'].softDelete]).toEqual([true, true])
  })
  it('undoStatus: what a run\'s row says of its undo', () => {
    expect([
      undoStatus(run(), 2000, off),
      undoStatus(run(), 2000, null),
      undoStatus(run(), 9000, off),
      undoStatus(run({ undo_deadline: null, soft_delete_days: 0 }), 2000, off),
      undoStatus(run({ undo_deadline: null, soft_delete_days: null, min_soft_delete_days: 0 }), 2000, null),
      undoStatus(run({ undo_deadline: null }), 2000, off),
      undoStatus(run({ mode: 'dry', undo_deadline: null }), 2000, null),
      undoStatus(undefined, 2000, null),
      undoStatus(run(), 2000, null, { unseen: ['b1'] }),
      undoStatus(run(), 2000, off, { unseen: ['b2'] }),
      undoStatus(run(), 9000, null, { unseen: ['b1'] }),
    ]).toEqual([
      { kind: 'unavailable', unavailable: off, deadline: 9000 },
      { kind: 'open', deadline: 9000 },
      { kind: 'closed', deadline: 9000 },
      { kind: 'none', why: 'No undo: a bucket in this run had soft delete off, so what it deleted there is gone for good.' },
      { kind: 'none', why: 'No undo promised: this run required no soft delete and recorded no retention, so treat its deletes as permanent.' },
      { kind: 'unrecorded' },
      { kind: 'unrecorded' },
      { kind: 'unrecorded' },
      { kind: 'open', deadline: 9000, unseen: { unseen: ['b1'] } },
      { kind: 'unavailable', unavailable: off, deadline: 9000 },
      { kind: 'closed', deadline: 9000 },
    ])
  })
  it('deletedBuckets: the run\'s recorded cut, else its job\'s, else what the caller knows (its bands, its plan summary)', () => {
    expect([
      deletedBuckets(view(run({ buckets: 'b2, b1' })), ['x']),
      deletedBuckets(view(run({ buckets: null }), { buckets: ['b3'] }), ['x']),
      deletedBuckets(view(run({ buckets: null })), ['x', 'y']),
      deletedBuckets(view(run({ buckets: null }))),
    ]).toEqual([['b2', 'b1'], ['b3'], ['x', 'y'], []])
  })
})
