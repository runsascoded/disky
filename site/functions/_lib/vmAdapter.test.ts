import { describe, expect, it } from 'vitest'
import { attenLog2, checkResponse, diffBody, exactShare, pinsMatch, seriesPoints, shareLog2, signRequest, subtreeBody, type VmAnswer, vmDiffMatches, vmOwners, vmRequest, type VmSeries, vmSeriesRequest, vmThreshold } from './vmAdapter.js'

const pins = { gen: '2026-10-09b.g3.c001', manifest: '2026-11-13T1734.m001.json' }

describe('vmRequest', () => {
  it('derives the cell rule from the viewport and maps the scopes', () => {
    expect([shareLog2(390, 844, 8), shareLog2(2560, 1440, 8), shareLog2(1280, 768, 12)]).toEqual([16, 19, 17])
    // The share a request carries is exact: the index reader's `minArea / (w · h)`, a fractional `minArea` in thousandths.
    expect([exactShare(1280, 768, 12), exactShare(390, 844, 8), exactShare(1280, 768, 12.5)]).toEqual([[12, 983_040], [8, 329_160], [12_500, 983_040_000]])
    expect([1, 2, 4].map(attenLog2)).toEqual([0, 1, 2])
    expect(() => attenLog2(3)).toThrow('atten 3: VM mode takes a power of 2')
    expect([vmOwners({ owner: 'owned' }), vmOwners({ owner: 'unowned' }), vmOwners({ owner: { not: ['a', 'b'] } }), vmOwners({ lens: 'u1' }), vmOwners({})]).toEqual([
      { not_in: [''] }, { in: [''] }, { not_in: ['', 'a', 'b'] }, { in: ['u1'] }, undefined,
    ])
    const q = { alts: [[{ kind: 'sub' as const, text: 'ckpt' }]], neg: [] }
    expect(vmRequest({ pins, date: '2026-11-13T1734', path: 'b1/', query: q, owner: 'owned', classes: new Set(['3', '2']), w: 1280, h: 768, minArea: 12, atten: 2, deadlineMs: 5000 })).toEqual({
      pins, scan: '2026-11-13T1734', path: 'b1', q, owners: { not_in: [''] }, classes: [2, 3], cell: { share: [12, 983_040], atten_log2: 1 }, deadline_ms: 5000, ages: true, breakdown: true,
    })
    expect(vmRequest({ pins, from: 'a', to: 'b', path: '', w: 256, h: 256, minArea: 16, atten: 1, maxDepth: 3 })).toEqual({
      pins, from: 'a', to: 'b', path: '', cell: { share: [16, 65_536], atten_log2: 0, depth: 3 },
    })
    // No `atten`: the Worker's own halving (`ATTEN_DEFAULT` = 2), named in the request. A view asks for its nodes' ages; a
    // diff (above) doesn't.
    expect(vmRequest({ pins, date: 'a', path: '', w: 390, h: 844, minArea: 8 })).toEqual({
      pins, scan: 'a', path: '', cell: { share: [8, 329_160], atten_log2: 1 }, ages: true, breakdown: true,
    })
    // The node cap rides in the cell, under a share or a floor.
    expect([
      vmRequest({ pins, date: 'a', path: '', w: 390, h: 844, minArea: 8, maxNodes: 4096 }),
      vmRequest({ pins, date: 'a', path: '', w: 1280, h: 768, minArea: 12, floorBytes: 999.5, maxNodes: 4096 }),
    ]).toEqual([
      { pins, scan: 'a', path: '', cell: { share: [8, 329_160], atten_log2: 1, max_nodes: 4096 }, ages: true, breakdown: true },
      { pins, scan: 'a', path: '', cell: { atten_log2: 1, floor_bytes: 1000, depth: 18, max_nodes: 4096 }, ages: true, breakdown: true },
    ])
  })

  it('a union member\'s read under a name filter has twice the plain window: a match root\'s insides get their own', () => {
    // 2^-16.3 halving per level: 18 levels from the folder, and as many again below a match root as deep as that
    // (specs/vm-mode.md §2.2); a request's own cap is kept, and a share's window is `vmd`'s to find.
    const q = { alts: [[{ kind: 'sub' as const, text: 'ckpt' }]], neg: [] }
    const member = { pins, date: 'a', path: '', w: 1280, h: 768, minArea: 12, floorBytes: 999.5, query: q }
    expect([vmRequest(member).cell, vmRequest({ ...member, maxDepth: 2 }).cell, vmRequest({ ...member, floorBytes: undefined }).cell]).toEqual([
      { atten_log2: 1, floor_bytes: 1000, depth: 36 },
      { atten_log2: 1, floor_bytes: 1000, depth: 2 },
      { share: [12, 983_040], atten_log2: 1 },
    ])
  })

  it('a Δ map names its measure; its window is vmd\'s to find unless the request caps it', () => {
    const d = { pins, from: 'a', to: 'b', path: 'bk', w: 1280, h: 768, minArea: 12, maxNodes: 4096, delta: true }
    expect([
      vmRequest(d),
      vmRequest({ ...d, floorBytes: 999.5 }),
      vmRequest({ ...d, maxDepth: 1 }),
    ]).toEqual([
      { pins, from: 'a', to: 'b', path: 'bk', cell: { share: [12, 983_040], atten_log2: 1, max_nodes: 4096, measure: 'delta' } },
      { pins, from: 'a', to: 'b', path: 'bk', cell: { atten_log2: 1, floor_bytes: 1000, max_nodes: 4096, measure: 'delta' } },
      { pins, from: 'a', to: 'b', path: 'bk', cell: { share: [12, 983_040], atten_log2: 1, depth: 1, max_nodes: 4096, measure: 'delta' } },
    ])
  })
})

const answer = (diff: boolean): VmAnswer => ({
  v: 1, tenant: 'gcs', pins, path: '', cell: { share_log2: 4, atten_log2: 1 },
  ...(diff ? { from: 'a', to: 'b' } : { scan: 'a' }),
  total: { bytes: 160, objects: 6, ...(diff ? { bytes_to: 100, objects_to: 4 } : {}) },
  nodes: 2,
  tree: {
    name: '', kind: 'dir', bytes: 160, objects: 6, ...(diff ? { bytes_to: 100, objects_to: 4 } : {}),
    children: [
      { name: 'b1', kind: 'dir', bytes: 150, objects: 4, ...(diff ? { bytes_to: 90, objects_to: 3 } : {}), matched: true,
        children: [{ name: 'x', kind: 'file', bytes: 150, objects: 4, ...(diff ? { bytes_to: 0, objects_to: 0 } : {}) }, { name: '(other)', kind: 'dir', bytes: 0, objects: 0, ...(diff ? { bytes_to: 90, objects_to: 3 } : {}), folded: 2 }] },
      { name: '(other)', kind: 'dir', bytes: 10, objects: 2, ...(diff ? { bytes_to: 10, objects_to: 1 } : {}), folded: 1 },
    ],
  },
  timing: { pass_ms: 1, merge_ms: 0, total_ms: 1, rows: 6, dirs: 1, shards: 1 },
})

describe('answers as the API bodies', () => {
  it('subtree: the root label, the threshold, the tree', () => {
    expect(subtreeBody(answer(false), { date: 'a', w: 1280, h: 800, minArea: 12, atten: 2, rootLabel: 'all buckets' })).toEqual({
      date: 'a', path: '', w: 1280, h: 800, minArea: 12, atten: 2, tier: 'vm', index: `vm:${pins.gen}/${pins.manifest}`,
      threshold: 10, nodes: 2, truncated: false,
      tree: {
        name: 'all buckets', kind: 'dir', bytes: 160, objects: 6,
        children: [
          { name: 'b1', kind: 'dir', bytes: 150, objects: 4, matched: true, children: [{ name: 'x', kind: 'file', bytes: 150, objects: 4 }, { name: '(other)', kind: 'dir', bytes: 0, objects: 0, folded: 2 }] },
          { name: '(other)', kind: 'dir', bytes: 10, objects: 2, folded: 1 },
        ],
      },
    })
  })

  it('subtree: a frontier folder whose children all folded is a leaf, as the index reader draws it; the view\'s folder keeps its lone `(other)`', () => {
    const a: VmAnswer = {
      ...answer(false),
      tree: {
        name: '', kind: 'dir', bytes: 160, objects: 6,
        children: [
          { name: 'train', kind: 'dir', bytes: 150, objects: 4, mtime: 1_781_000_000, children: [{ name: '(other)', kind: 'dir', bytes: 150, objects: 4, folded: 4 }] },
          { name: '(other)', kind: 'dir', bytes: 10, objects: 2, folded: 1 },
        ],
      },
    }
    // `train`'s lone rest is the whole folder: dropped. The root keeps its rest beside a drawn child.
    expect(subtreeBody(a, { date: 'a', w: 1280, h: 800, minArea: 12, atten: 2, rootLabel: 'all buckets' }).tree).toEqual({
      name: 'all buckets', kind: 'dir', bytes: 160, objects: 6,
      children: [
        { name: 'train', kind: 'dir', bytes: 150, objects: 4, mtime: 1_781_000_000 },
        { name: '(other)', kind: 'dir', bytes: 10, objects: 2, folded: 1 },
      ],
    })
    // The view's own folder, every child folded: one `(other)`, as the index reader draws a flat folder.
    const flat: VmAnswer = { ...answer(false), tree: { name: '', kind: 'dir', bytes: 160, objects: 6, children: [{ name: '(other)', kind: 'dir', bytes: 160, objects: 6, folded: 6 }] } }
    expect(subtreeBody(flat, { date: 'a', w: 1280, h: 800, minArea: 12, atten: 2, rootLabel: 'all buckets' }).tree).toEqual({
      name: 'all buckets', kind: 'dir', bytes: 160, objects: 6, children: [{ name: '(other)', kind: 'dir', bytes: 160, objects: 6, folded: 6 }],
    })
  })

  it('subtree: each node\'s ages as the index reader names them; an `(other)` its parent\'s', () => {
    // `vmd`'s ages: `mtime` epoch seconds (absent: none), `last_read` epoch days (absent: never read; day 0 is a day).
    const a: VmAnswer = {
      ...answer(false),
      tree: {
        name: '', kind: 'dir', bytes: 160, objects: 6, mtime: 1_790_000_000, last_read: 20_700,
        children: [
          { name: 'b1', kind: 'dir', bytes: 150, objects: 4, last_read: 0,
            children: [{ name: 'x', kind: 'file', bytes: 150, objects: 4, mtime: 1_789_000_000 }, { name: '(other)', kind: 'dir', bytes: 0, objects: 0, folded: 2 }] },
          { name: '(other)', kind: 'dir', bytes: 10, objects: 2, folded: 1 },
        ],
      },
    }
    expect(subtreeBody(a, { date: 'a', w: 1280, h: 800, minArea: 12, atten: 2, rootLabel: 'all buckets' }).tree).toEqual({
      name: 'all buckets', kind: 'dir', bytes: 160, objects: 6, mtime: 1_790_000_000, last_read: 20_700,
      children: [
        // `b1` was never written (no `mtime`), read on day 0; its `(other)` the same.
        { name: 'b1', kind: 'dir', bytes: 150, objects: 4, last_read: 0,
          children: [{ name: 'x', kind: 'file', bytes: 150, objects: 4, mtime: 1_789_000_000 }, { name: '(other)', kind: 'dir', bytes: 0, objects: 0, last_read: 0, folded: 2 }] },
        { name: '(other)', kind: 'dir', bytes: 10, objects: 2, mtime: 1_790_000_000, last_read: 20_700, folded: 1 },
      ],
    })
  })

  it('a view\'s breakdowns: owners and classes as the index reader names them, a class scope\'s objects as it counts them', () => {
    // `vmd`'s breakdowns (specs/vm-mode.md §7.2): `owners` largest first, `class_bytes` by class id, and under a class
    // scope `cl_objects`, which the node's `objects` becomes (an `(other)`'s too); none listed, none given.
    const a: VmAnswer = {
      ...answer(false),
      tree: {
        name: '', kind: 'dir', bytes: 160, objects: 6, cl_objects: 4, owners: [['bob', 100], ['ann', 0]], class_bytes: { 2: 60 },
        children: [
          { name: 'b1', kind: 'dir', bytes: 150, objects: 4, cl_objects: 3, owners: [['bob', 100]], class_bytes: { 2: 50, 4: 100 }, children: [] },
          { name: '(other)', kind: 'dir', bytes: 10, objects: 2, cl_objects: 1, owners: [], class_bytes: {}, folded: 1 },
        ],
      },
    }
    expect(subtreeBody(a, { date: 'a', w: 1280, h: 800, minArea: 12, atten: 2, rootLabel: 'all buckets' }).tree).toEqual({
      name: 'all buckets', kind: 'dir', bytes: 160, objects: 4, owners: [['bob', 100], ['ann', 0]], class_bytes: { 2: 60 },
      children: [
        { name: 'b1', kind: 'dir', bytes: 150, objects: 3, owners: [['bob', 100]], class_bytes: { 2: 50, 4: 100 } },
        { name: '(other)', kind: 'dir', bytes: 10, objects: 1, folded: 1 },
      ],
    })
  })

  it('a capped answer\'s threshold is the rule it was drawn under, not the request\'s', () => {
    const o = { date: 'a', w: 1280, h: 800, minArea: 12, atten: 2, rootLabel: 'all buckets' }
    const share: VmAnswer = { ...answer(false), cell: { share_log2: 3, atten_log2: 1, depth: 5, max_nodes: 2 }, capped: true }
    const floor: VmAnswer = { ...answer(false), cell: { atten_log2: 1, floor_bytes: 64, depth: 3, max_nodes: 2 }, capped: true }
    // An exact share (`[3, 48]` of 160 B) and its capped form, doubled twice by `vmd`.
    const exact: VmAnswer = { ...answer(false), cell: { share: [3, 48], atten_log2: 1 } }
    const exactCapped: VmAnswer = { ...answer(false), cell: { share: [12, 48], atten_log2: 1, max_nodes: 2 }, capped: true }
    expect([vmThreshold(answer(false)), vmThreshold(share), vmThreshold(floor), vmThreshold(exact), vmThreshold(exactCapped)]).toEqual([10, 20, 64, 10, 40])
    expect(subtreeBody(share, o)).toEqual({ ...subtreeBody(answer(false), o), threshold: 20 })
  })

  it('a Δ map\'s threshold is its share of the map\'s total `G`, not of the view\'s; a floor is itself', () => {
    const delta: VmAnswer = { ...answer(true), cell: { share_log2: 4, atten_log2: 1, measure: 'delta' }, delta_total: 72 }
    const capped: VmAnswer = { ...delta, cell: { ...delta.cell, share_log2: 2, depth: 9 }, capped: true }
    const floor: VmAnswer = { ...answer(true), cell: { atten_log2: 1, floor_bytes: 64, measure: 'delta' } }
    expect([vmThreshold(answer(true)), vmThreshold(delta), vmThreshold(capped), vmThreshold(floor)]).toEqual([10, 4.5, 18, 64])
  })

  it('diff: rows in pre-order with both sides and a status', () => {
    const row = (path: string, depth: number, kind: 'file' | 'dir', status: string, bb: number, ba: number, ob: number, oa: number, expanded = false) =>
      ({ path, depth, kind, status, bytes_before: bb, bytes_after: ba, objects_before: ob, objects_after: oa, ...(expanded ? { expanded: true } : {}) })
    expect(diffBody(answer(true))).toEqual({
      rows: [
        row('b1', 1, 'dir', 'changed', 150, 90, 4, 3, true),
        row('b1/x', 2, 'file', 'removed', 150, 0, 4, 0),
        row('b1/(other)', 2, 'dir', 'added', 0, 90, 0, 3),
        row('(other)', 1, 'dir', 'changed', 10, 10, 2, 1),
      ],
      bytes_before: 160, bytes_after: 100, objects_before: 6, objects_after: 4,
    })
  })

  it('diff: a subtree with no change in it is its top node alone (filler), an unchanged node above a change is expanded', () => {
    const node = (name: string, kind: 'file' | 'dir', b: number, bt: number, children?: VmAnswer['tree'][]): VmAnswer['tree'] =>
      ({ name, kind, bytes: b, objects: 1, bytes_to: bt, objects_to: 1, ...(children ? { children } : {}) })
    const a: VmAnswer = {
      ...answer(true),
      total: { bytes: 30, objects: 3, bytes_to: 30, objects_to: 3 },
      tree: node('', 'dir', 30, 30, [
        node('u', 'dir', 10, 10, [node('y', 'file', 10, 10)]),
        node('c', 'dir', 20, 20, [node('p', 'file', 15, 5), node('q', 'file', 5, 15), node('r', 'dir', 0, 0, [node('z', 'file', 0, 0)])]),
      ]),
    }
    const row = (path: string, depth: number, kind: 'file' | 'dir', status: string, bb: number, ba: number, expanded = false) =>
      ({ path, depth, kind, status, bytes_before: bb, bytes_after: ba, objects_before: 1, objects_after: 1, ...(expanded ? { expanded: true } : {}) })
    expect(diffBody(a).rows).toEqual([
      row('u', 1, 'dir', 'unchanged', 10, 10),
      row('c', 1, 'dir', 'unchanged', 20, 20, true),
      row('c/p', 2, 'file', 'changed', 15, 5),
      row('c/q', 2, 'file', 'changed', 5, 15),
      row('c/r', 2, 'dir', 'unchanged', 0, 0),
    ])
  })
})

describe('a name filter\'s fields, as the index reader\'s', () => {
  const ast = (neg = false) => ({ alts: [[{ kind: 'sub' as const, text: 'b' }]], neg: neg ? [{ kind: 'sub' as const, text: 'tmp' }] : [] })
  const filtered = (o: Partial<VmAnswer> = {}): VmAnswer => ({
    ...answer(false), total: { bytes: 150, objects: 4 },
    tree: { name: '', kind: 'dir', bytes: 150, objects: 4, children: [{ name: 'b1', kind: 'dir', bytes: 150, objects: 4, matched: true, children: [{ name: 'x', kind: 'file', bytes: 150, objects: 4, children: [{ name: '(other)', kind: 'dir', bytes: 150, objects: 4, folded: 0 }] }] }] },
    matched: [{ path: 'b2', bytes: 0, objects: 0 }, { path: 'b1', bytes: 150, objects: 4 }], match_count: { count: 2, bytes: 150, objects: 4 }, excluded: ['b2/tmp', 'b1/tmp'],
    ...o,
  })
  const o = { date: 'a', w: 1280, h: 800, minArea: 12, atten: 2, rootLabel: 'all buckets' }

  it('subtree: `matchLists` over vmd\'s roots, `excluded` sorted; an object\'s own `(other)` dropped', () => {
    const b = subtreeBody(filtered(), { ...o, query: { q: 'b -tmp', ast: ast(true) } })
    expect([b.q, b.matches, b.matched, b.matchCount, b.matchesCapped, b.excluded, b.tree]).toEqual([
      'b -tmp', ['b1', 'b2'], [{ path: 'b1', bytes: 150, objects: 4 }, { path: 'b2', bytes: 0, objects: 0 }], { count: 2, bytes: 150, objects: 4 }, undefined, ['b1/tmp', 'b2/tmp'],
      { name: 'all buckets', kind: 'dir', bytes: 150, objects: 4, children: [{ name: 'b1', kind: 'dir', bytes: 150, objects: 4, matched: true, children: [{ name: 'x', kind: 'file', bytes: 150, objects: 4 }] }] },
    ])
  })

  it('subtree: past the list cap, the drawn roots and the heaviest others; matches holding no byte, the empty view; the folder as the one root of a query with no negatives, the folder alone', () => {
    const many = Array.from({ length: 203 }, (_, i) => ({ path: `r${String(i).padStart(3, '0')}`, bytes: i, objects: 1 }))
    const capped = subtreeBody(filtered({ matched: many, match_count: { count: 250, bytes: 30000, objects: 250 }, matches_capped: true, excluded: [] }), { ...o, query: { q: 'b', ast: ast() } })
    // `b1` (drawn) wasn't sent: listed are the 200 heaviest of what was, and nothing drawn among them.
    expect([capped.matched?.length, capped.matched?.[0], capped.matched?.at(-1), capped.matchCount, capped.matchesCapped, capped.excluded]).toEqual([
      200, { path: 'r202', bytes: 202, objects: 1 }, { path: 'r003', bytes: 3, objects: 1 }, { count: 250, bytes: 30000, objects: 250 }, true, undefined,
    ])
    const zero = subtreeBody(filtered({ total: { bytes: 0, objects: 3 }, matched: [{ path: 'b1', bytes: 0, objects: 3 }], match_count: { count: 1, bytes: 0, objects: 3 } }), { ...o, query: { q: 'b', ast: ast() } })
    expect([zero.matches, zero.matched, zero.matchCount, zero.threshold, zero.nodes, zero.tree]).toEqual([[], [], undefined, 0, 0, { name: 'all buckets', kind: 'dir', bytes: 0, objects: 0 }])
    const folder = (neg: boolean) => subtreeBody({ ...filtered({ matched: [{ path: 'b1', bytes: 150, objects: 4 }], match_count: { count: 1, bytes: 150, objects: 4 }, excluded: [] }), path: 'b1' }, { ...o, query: { q: 'b', ast: ast(neg) } })
    expect([folder(false).matches, folder(false).matched, folder(false).matchCount, folder(true).matches, folder(true).matched, folder(true).matchCount]).toEqual([
      ['b1'], [], undefined, ['b1'], [{ path: 'b1', bytes: 150, objects: 4 }], { count: 1, bytes: 150, objects: 4 },
    ])
  })

  it('diff: each root at its `to` sums where it holds an object there, by path; a side whose matches hold no byte lists none, and only a single literal still counts its roots', () => {
    const d = (o: Partial<VmAnswer>) => ({ ...answer(true), ...o })
    const roots = [
      { path: 'b2', bytes: 40, objects: 1, bytes_to: 0, objects_to: 0, on: 1 },
      { path: 'b1', bytes: 150, objects: 4, bytes_to: 90, objects_to: 3, on: 3 },
      { path: 'b3', bytes: 0, objects: 0, bytes_to: 10, objects_to: 1, on: 2 },
    ]
    expect(vmDiffMatches(d({ matched: roots, match_count: { count: 3, bytes: 140, objects: 5 } }), ast())).toEqual({
      matched: [{ path: 'b1', bytes: 90, objects: 3 }, { path: 'b2', bytes: 40, objects: 1 }, { path: 'b3', bytes: 10, objects: 1 }],
      matchCount: { count: 3, bytes: 140, objects: 5 },
    })
    // Nothing matched at `from` holds a byte: `b2` isn't listed; a compound query's count is the list's, a single literal's
    // vmd's (both scans' roots).
    const noFrom = d({ total: { bytes: 0, objects: 1, bytes_to: 100, objects_to: 4 }, matched: roots, match_count: { count: 3, bytes: 140, objects: 5 } })
    expect([vmDiffMatches(noFrom, ast(true)), vmDiffMatches(noFrom, ast()).matchCount]).toEqual([
      { matched: [{ path: 'b1', bytes: 90, objects: 3 }, { path: 'b3', bytes: 10, objects: 1 }], matchCount: { count: 2, bytes: 100, objects: 4 } },
      { count: 3, bytes: 140, objects: 5 },
    ])
    expect(vmDiffMatches(d({ total: { bytes: 0, objects: 0, bytes_to: 0, objects_to: 2 }, matched: [] }), ast())).toEqual({ matched: [] })
  })
})

describe('series', () => {
  const sp = { gen: 'g', manifest: 'm.json' }
  it('the request: the path without a trailing `/`, the scans as asked, `roots` only when asked, an owner scope with its regions', () => {
    const regions = [{ prefix: 'bk/a', owner: 'bob' }]
    expect([
      vmSeriesRequest({ pins: sp, path: 'bk/a/', scans: ['s2', 's1'], deadlineMs: 6000 }),
      vmSeriesRequest({ pins: sp, path: '', scans: [], roots: true }),
      vmSeriesRequest({ pins: sp, path: 'bk', scans: ['s1'], classes: new Set(['4', '2']) }),
      vmSeriesRequest({ pins: sp, path: 'bk', scans: ['s1'], owners: { in: ['bob'] }, regions }),
      vmSeriesRequest({ pins: sp, path: 'bk', scans: ['s1'], owners: { not_in: [''] }, regions: [] }),
    ]).toEqual([
      { pins: sp, path: 'bk/a', scans: ['s2', 's1'], deadline_ms: 6000 },
      { pins: sp, path: '', scans: [], roots: true },
      { pins: sp, path: 'bk', scans: ['s1'], classes: [2, 4] },
      { pins: sp, path: 'bk', scans: ['s1'], owners: { in: ['bob'] }, owner_regions: regions },
      { pins: sp, path: 'bk', scans: ['s1'], owners: { not_in: [''] } },
    ])
  })

  // Three scans: the path holds nothing at `s1` (no point), 0 B in one object at `s3` (a point); root `y` arrives at `s2`.
  const a: VmSeries = {
    v: 1, tenant: 't', pins: sp, path: '', scans: ['s1', 's2', 's3'], bytes: [0, 30, 0], objects: [0, 3, 1],
    roots: [{ name: 'x', bytes: [0, 10, 0], objects: [0, 1, 1] }, { name: 'y', bytes: [0, 20, 0], objects: [0, 2, 0] }],
    timing: { pass_ms: 1, total_ms: 1, rows: 4, shards: 1 },
  }
  it('a scan where the path holds no object has no point', () => {
    expect(seriesPoints(a, false)).toEqual({ points: [{ date: 's2', b: 30, o: 3 }, { date: 's3', b: 0, o: 1 }], roots: new Map() })
  })
  it('a class scope\'s: a point wherever the path holds a file of any class, its objects as the index reader counts them', () => {
    // `s1`: nothing there; `s2`: 30 B in the classes over 3 files holding one, 2 as the index reader counts them; `s3`: a
    // file there, none in the classes (a point of 0, not a gap).
    const cl: VmSeries = { ...a, roots: undefined, bytes: [0, 30, 0], objects: [0, 3, 0], cl_objects: [0, 2, 0], live: [0, 4, 1] }
    expect(seriesPoints(cl, false)).toEqual({ points: [{ date: 's2', b: 30, o: 2 }, { date: 's3', b: 0, o: 0 }], roots: new Map() })
  })
  it('an owner scope\'s: a pool\'s point wherever the path holds a file of any owner; a lens\'s at every scan', () => {
    // `s1`: nothing there; `s2`: 30 B the pool keeps of 4 files; `s3`: a file there, none the pool's (a point of 0).
    const o: VmSeries = { ...a, roots: undefined, bytes: [0, 30, 0], objects: [0, 3, 0], owners: { not_in: [''] }, live: [0, 4, 1] }
    expect(seriesPoints(o, false)).toEqual({ points: [{ date: 's2', b: 30, o: 3 }, { date: 's3', b: 0, o: 0 }], roots: new Map() })
    expect(seriesPoints({ ...o, owners: { in: ['bob'] } }, false, false, true).points).toEqual([{ date: 's1', b: 0, o: 0 }, { date: 's2', b: 30, o: 3 }, { date: 's3', b: 0, o: 0 }])
    // Under a name filter (a pool's): a point at every scan, as a filter's, whatever its files of any owner.
    expect(seriesPoints(o, false, true).points).toEqual([{ date: 's1', b: 0, o: 0 }, { date: 's2', b: 30, o: 3 }, { date: 's3', b: 0, o: 0 }])
  })
  it('`split`: every scan a point, its roots those holding an object then', () => {
    expect(seriesPoints(a, true)).toEqual({
      points: [{ date: 's1', b: 0, o: 0 }, { date: 's2', b: 30, o: 3 }, { date: 's3', b: 0, o: 1 }],
      roots: new Map([['s1', []], ['s2', [{ path: 'x', b: 10, o: 1 }, { path: 'y', b: 20, o: 2 }]], ['s3', [{ path: 'x', b: 0, o: 1 }]]]),
    })
  })
})

describe('signatures', () => {
  // The vectors `vmd` (`serve.rs`) and `vmd_client.py` compute for the same strings.
  it('signs a request and checks a reply as vmd does', async () => {
    expect(await signRequest('k', 'gcs', 'POST', '/v1/view', '{}', 1700000000)).toEqual({
      'x-disky-tenant': 'gcs', 'x-disky-ts': '1700000000', 'x-disky-sig': '9db88e722608723dc50a0d0aaf32bca0123cd6738402f555777db155a9032988',
    })
    const sig = 'b9e05c824a1a6e5bc3df4b28f9d36f5667304f1d8cf0b125492e74a56ccca4fe'
    expect(await Promise.all([
      checkResponse('k', 'gcs', '1700000000', '{"v":1}', sig),
      checkResponse('k', 'gcs', '1700000001', '{"v":1}', sig),
      checkResponse('k2', 'gcs', '1700000000', '{"v":1}', sig),
      checkResponse('k', 'gcs', '1700000000', '{"v":1}', null),
    ])).toEqual([true, false, false, false])
    expect([pinsMatch(pins, { ...pins }), pinsMatch(pins, { ...pins, manifest: 'x' })]).toEqual([true, false])
  })
})
