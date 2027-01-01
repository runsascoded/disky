import { describe, expect, it, vi } from 'vitest'
import type { Env } from './auth'
import { requireViewer } from './auth'
import { cacheKeyFor } from './edgeCache'
import { indexDir, openIndex, pathScans, storeTarget, storeCreds } from './index'
import { overTimeDataset } from './overTime'
import { REQ, Req, reqOf, snapshotsPrefix } from './shared'
import { LENS_PRIMARY_ONLY, primaryOnly, secondaryStores, storeEnv, storeGroups, storeKey, storePaths, withStore } from './stores'
import { sqliteD1 } from './testD1'
import { onRequestGet as owners } from '../api/owners'
import { onRequestGet as subtree } from '../api/subtree'

// The multi-store seam (specs/done/multi-store.md phase 1): no `store=` is the
// primary exactly as before; `store=<key>` reads only that store's config,
// D1 rows and cache keys.

const META = {
  scope: 'admin',
  vars: { ROOT_LABEL: 'our storage', SNAPSHOTS_SUBDIR: 'meta', STORE_PREFIXES: 'meta-l2/,snapshots/meta/', STORE_BUCKET: 'meta-data' },
  secrets: { STORE_ACCESS_KEY_ID: 'STORE_META_ACCESS_KEY_ID', STORE_SECRET_ACCESS_KEY: 'STORE_META_SECRET_ACCESS_KEY' },
}
const STORES_JSON = JSON.stringify({ meta: META })

// The primary's single-store vars, plus the meta store's secrets by name.
const PRIMARY: Env = {
  BASE_SCOPE: 'cw',
  ROOT_LABEL: 'marin CoreWeave',
  SNAPSHOTS_SUBDIR: 'cw',
  STORE_PREFIXES: 'cw-l2/,snapshots/',
  STORE_BUCKET: 'my-data',
  GCS_HMAC_KEY_ID: 'gcs-id',
  GCS_HMAC_SECRET: 'gcs-secret',
  STORES_JSON,
  STORE_META_ACCESS_KEY_ID: 'meta-id',
  STORE_META_SECRET_ACCESS_KEY: 'meta-secret',
} as Env

const req = (qs: string) => new Request(`https://cw-s3.example.test/api/subtree?${qs}`)

describe('secondaryStores', () => {
  it('parses STORES_JSON; unset = none', () => {
    expect(secondaryStores(PRIMARY)).toEqual({ meta: META })
    expect(secondaryStores({} as Env)).toEqual({})
  })
  it('refuses a bad key, an unknown field, an unknown var', () => {
    const err = (json: unknown) => {
      try { secondaryStores({ STORES_JSON: JSON.stringify(json) } as Env) } catch (e) { return (e as Error).message }
      return null
    }
    expect(err({ primary: { vars: {} } })).toBe('STORES_JSON.primary: unknown field(s) vars (the primary store takes groups alone)')
    expect(err({ Meta: {} })).toBe("STORES_JSON: bad store key 'Meta'")
    expect(err({ meta: { bucket: 'x' } })).toBe('STORES_JSON.meta: unknown field(s) bucket')
    expect(err({ meta: { vars: { BASE_SCOPE: 'admin' } } })).toBe("STORES_JSON.meta.vars: unknown var 'BASE_SCOPE'")
    expect(err([])).toBe('STORES_JSON: want an object of store configs')
  })
  it('`series_scope`: a scope name beside the store\'s `scope`, set on its overlay as `STORE_SERIES_SCOPE`', () => {
    const err = (json: unknown) => {
      try { secondaryStores({ STORES_JSON: JSON.stringify(json) } as Env) } catch (e) { return (e as Error).message }
      return null
    }
    const bad = 'STORES_JSON.logs.series_scope: want a scope name (not admin)'
    expect(['', 'Totals', 'a b', 'admin', '*', 7].map(series_scope => err({ logs: { scope: 'admin', series_scope } })))
      .toEqual([bad, bad, bad, bad, bad, bad])
    expect(err({ logs: { series_scope: 'totals' } })).toBe('STORES_JSON.logs.series_scope: only meaningful beside a scope (without one every viewer reads the store)')
    const cfg = { scope: 'admin', series_scope: 'totals' }
    const env = { STORES_JSON: JSON.stringify({ logs: cfg }) } as Env
    const overlay = storeEnv(env, 'logs', secondaryStores(env).logs)
    expect([overlay.STORE_SCOPE, overlay.STORE_SERIES_SCOPE, storeEnv(env, 'logs', { scope: 'admin' }).STORE_SERIES_SCOPE]).toEqual(['admin', 'totals', undefined])
  })
  it('`VM_TENANT`: a store names its own vmd tenant, or has none (never the primary\'s)', () => {
    const env = { VM_TENANT: 'oa-r2', VMD_URL: 'https://vmd.example', STORES_JSON: JSON.stringify({ meta: { vars: { VM_TENANT: 'oa-r2-meta' } }, logs: {} }) } as Env
    const s = secondaryStores(env)
    const [meta, logs] = [storeEnv(env, 'meta', s.meta), storeEnv(env, 'logs', s.logs)]
    expect([meta.VM_TENANT, logs.VM_TENANT, meta.VMD_URL, logs.VMD_URL]).toEqual(['oa-r2-meta', undefined, 'https://vmd.example', 'https://vmd.example'])
  })
  it('`path`: the store\'s page path, a trailing `/` dropped; stores without one have no page path', () => {
    const env = { STORES_JSON: JSON.stringify({ meta: { ...META, path: '/meta/' }, nas: { path: '/nas/tv', vars: { STORE_ROOT: 'mnt/user' } }, scratch: {} }) } as Env
    expect([secondaryStores(env), storePaths(env)]).toEqual([
      { meta: { ...META, path: '/meta' }, nas: { path: '/nas/tv', vars: { STORE_ROOT: 'mnt/user' } }, scratch: {} },
      [{ key: 'meta', path: '/meta' }, { key: 'nas', path: '/nas/tv' }],
    ])
  })
  it('refuses a bad or shared `path`, and a `path` on a union view (its pages are the primary\'s)', () => {
    const err = (json: unknown) => {
      try { secondaryStores({ STORES_JSON: JSON.stringify(json) } as Env) } catch (e) { return (e as Error).message }
      return null
    }
    const bad = "STORES_JSON.meta.path: want a page path like '/meta' (not '/')"
    expect(['/', '', 'meta', '/meta//x', '/a/../b', '/a/./b', '/me ta', 7].map(path => err({ meta: { path } })))
      .toEqual([bad, bad, bad, bad, bad, bad, bad, bad])
    expect(err({ meta: { path: '/m' }, nas: { path: '/m/' } })).toBe("STORES_JSON.nas.path: '/m' is also 'meta's")
    expect(err({ meta: {}, all: { union: ['primary', 'meta'], path: '/all' } }))
      .toBe('STORES_JSON.all: unknown field(s) path (a union view takes union, main, sources)')
  })
})

describe('storeGroups', () => {
  const err = (json: unknown, env: Partial<Env> = {}) => {
    try { storeGroups({ STORES_JSON: JSON.stringify(json), ...env } as Env) } catch (e) { return (e as Error).message }
    return null
  }
  const POOL = { label: 'pool A', buckets: ['alpha', 'beta'] }

  it('the primary\'s under the reserved key `primary`, a secondary store\'s on its own entry, each its store\'s alone; none = {}', () => {
    const json = JSON.stringify({ primary: { groups: { 'pool-a': POOL } }, meta: { ...META, groups: { solo: { label: 'solo', buckets: ['gamma'] } } } })
    const primary = { STORES_JSON: json } as Env
    expect(storeGroups(primary)).toEqual({ 'pool-a': { name: 'pool-a', label: 'pool A', buckets: ['alpha', 'beta'] } })
    expect(storeGroups(storeEnv(primary, 'meta', secondaryStores(primary).meta))).toEqual({ solo: { name: 'solo', label: 'solo', buckets: ['gamma'] } })
    expect(storeGroups(PRIMARY)).toEqual({})
    expect(storeGroups({} as Env)).toEqual({})
    // The reserved key is no store: `store=primary` is still the primary, and no secondary store is named `primary`.
    expect(Object.keys(secondaryStores(primary))).toEqual(['meta'])
  })

  it('refuses a malformed group: a bad name, an empty or duplicate member, an empty group, a shared label, an unknown field', () => {
    const at = (g: unknown) => err({ primary: { groups: g } })
    expect([
      at([]),
      at({ 'Pool A': POOL }),
      at({ p: 'x' }),
      at({ p: { label: '', buckets: ['a'] } }),
      at({ p: { label: 'p', buckets: [] } }),
      at({ p: { label: 'p' } }),
      at({ p: { label: 'p', buckets: ['a', 'a'] } }),
      at({ p: { label: 'p', buckets: ['a/b'] } }),
      at({ p: { label: 'p', buckets: [''] } }),
      at({ p: POOL, q: POOL }),
      at({ p: { ...POOL, zone: 'x' } }),
    ]).toEqual([
      'STORES_JSON.primary.groups: want an object of name → {label, buckets}',
      "STORES_JSON.primary.groups: bad group name 'Pool A' (want ^[a-z0-9][a-z0-9-]*$)",
      'STORES_JSON.primary.groups.p: want an object',
      'STORES_JSON.primary.groups.p.label: want a nonempty string',
      'STORES_JSON.primary.groups.p.buckets: want a nonempty list of bucket names',
      'STORES_JSON.primary.groups.p.buckets: want a nonempty list of bucket names',
      "STORES_JSON.primary.groups.p.buckets: 'a' is named twice",
      'STORES_JSON.primary.groups.p.buckets: want bucket names (nonempty, no \'/\'), got "a/b"',
      'STORES_JSON.primary.groups.p.buckets: want bucket names (nonempty, no \'/\'), got ""',
      "STORES_JSON.primary.groups.q.label: 'pool A' is also group 'p's",
      'STORES_JSON.primary.groups.p: unknown field(s) zone (want label, buckets)',
    ])
    expect(err({ meta: { groups: { p: { label: 'p', buckets: [] } } } })).toBe('STORES_JSON.meta.groups.p.buckets: want a nonempty list of bucket names')
  })

  it('a member outside the store\'s `STORE_BUCKETS` (where it sets them) is unknown', () => {
    const json = { primary: { groups: { 'pool-a': POOL } } }
    expect(err(json, { STORE_BUCKETS: 'alpha, beta,delta' })).toBe(null)
    expect(err(json, { STORE_BUCKETS: 'alpha,delta' })).toBe('STORES_JSON.primary.groups.pool-a.buckets: not the store\'s (STORE_BUCKETS): beta')
    expect(err(json)).toBe(null)
  })
})

describe('storeEnv', () => {
  it('clears primary history locations and permits explicitly independent secondary stores', () => {
    const env = { ...PRIMARY, PATH_STORE: 'intervals', INTERVAL_STORE_GEN: 'primary', INTERVAL_STORE_PREFIX: 'history/primary', AGE_STORE_PREFIX: 'history/primary-age' } as Env
    const own = { ...META, vars: { ...META.vars, PATH_STORE: 'intervals', INTERVAL_STORE_PREFIX: 'history/meta/interval-store', AGE_STORE_PREFIX: 'history/meta-age' } }
    const keys = ['PATH_STORE', 'INTERVAL_STORE_GEN', 'INTERVAL_STORE_PREFIX', 'AGE_STORE_PREFIX'] as const
    expect([META, own].map(config => keys.map(k => storeEnv(env, 'meta', config)[k]))).toEqual([
      [undefined, undefined, undefined, undefined],
      ['intervals', undefined, 'history/meta/interval-store', 'history/meta-age'],
    ])
  })
  it('clears every per-store var (and the GCS fallback creds), then applies the config and resolves secrets by name', () => {
    expect(storeEnv(PRIMARY, 'meta', META)).toEqual({
      BASE_SCOPE: 'cw',
      STORES_JSON,
      STORE_META_ACCESS_KEY_ID: 'meta-id',
      STORE_META_SECRET_ACCESS_KEY: 'meta-secret',
      ROOT_LABEL: 'our storage',
      SNAPSHOTS_SUBDIR: 'meta',
      STORE_PREFIXES: 'meta-l2/,snapshots/meta/',
      STORE_BUCKET: 'meta-data',
      STORE_ACCESS_KEY_ID: 'meta-id',
      STORE_SECRET_ACCESS_KEY: 'meta-secret',
      STORE_KEY: 'meta',
      STORE_SCOPE: 'admin',
    })
  })
  it('the static name index is per store: its generation and knobs cleared, the filter policy inherited; a store config sets its own', () => {
    const KEYS = ['FILTER_STATIC', 'FILTER_INDEXED_ONLY', 'STATIC_GEN', 'FILTER_STATIC_HEAVY', 'FILTER_STATIC_ANCHORS', 'NAME_SUMMARY_STATIC', 'STATIC_MAX_ROWS'] as const
    const env = { ...PRIMARY, FILTER_STATIC: '1', FILTER_INDEXED_ONLY: '1', STATIC_GEN: 'g1', FILTER_STATIC_HEAVY: '1', FILTER_STATIC_ANCHORS: '0', NAME_SUMMARY_STATIC: '1', STATIC_MAX_ROWS: '9' } as Env
    const pick = (e: Env) => Object.fromEntries(KEYS.flatMap(k => (e as unknown as Record<string, string | undefined>)[k] === undefined ? [] : [[k, (e as unknown as Record<string, string>)[k]]]))
    const own = { ...META, vars: { ...META.vars, STATIC_GEN: 'g-meta', FILTER_STATIC_ANCHORS: '0', FILTER_INDEXED_ONLY: '0' } }
    expect([pick(storeEnv(env, 'meta', META)), pick(storeEnv(env, 'meta', own))]).toEqual([
      { FILTER_STATIC: '1', FILTER_INDEXED_ONLY: '1' },
      { FILTER_STATIC: '1', FILTER_INDEXED_ONLY: '0', STATIC_GEN: 'g-meta', FILTER_STATIC_ANCHORS: '0' },
    ])
    expect(secondaryStores({ STORES_JSON: JSON.stringify({ meta: own }) } as Env)).toEqual({ meta: own })
  })
  it('the card vars are per store: the primary\'s mount and card colour cleared, a store config sets its own', () => {
    const env = { ...PRIMARY, STORE_ROOT: 'open-athena', OG_DEFAULT_COLOR: 'user' } as Env
    const pick = (e: Env) => { const r = e as unknown as Record<string, string | undefined>; return [r.STORE_ROOT, r.OG_DEFAULT_COLOR] }
    const nas = { vars: { STORE_ROOT: 'mnt/user', OG_DEFAULT_COLOR: 'w' } }
    expect([pick(env), pick(storeEnv(env, 'meta', META)), pick(storeEnv(env, 'nas', nas))]).toEqual([
      ['open-athena', 'user'],
      [undefined, undefined],
      ['mnt/user', 'w'],
    ])
  })
  it('the overlay drives the existing seams: snapshots dir, store target, creds, store key', () => {
    const env = storeEnv(PRIMARY, 'meta', META)
    expect([snapshotsPrefix(env), storeTarget(env), storeCreds(env), storeKey(env)]).toEqual([
      'snapshots/meta/',
      { endpoint: 'https://storage.googleapis.com', bucket: 'meta-data', region: 'us-east1' },
      { accessKeyId: 'meta-id', secretAccessKey: 'meta-secret' },
      'meta',
    ])
    expect([snapshotsPrefix(PRIMARY), storeCreds(PRIMARY), storeKey(PRIMARY)]).toEqual([
      'snapshots/cw/',
      { accessKeyId: 'gcs-id', secretAccessKey: 'gcs-secret' },
      'primary',
    ])
  })
})

describe('withStore', () => {
  /** `ctx`'s env split into its request (`REQ`) and the rest. */
  const split = (ctx: { env: Env }) => {
    const { [REQ]: r, ...env } = ctx.env as Env & { [REQ]?: Req }
    return { r, env }
  }
  it('no `store=` (or `store=primary`, or empty) is the context, its env carrying the request', () => {
    for (const qs of ['date=2026-09-01', 'store=primary', 'store=']) {
      const request = req(qs)
      const out = withStore({ request, env: PRIMARY }) as { request: Request; env: Env }
      const { r, env } = split(out)
      expect([out.request === request, env, r instanceof Req, Object.keys(out).sort()]).toEqual([true, PRIMARY, true, ['env', 'request']])
    }
  })
  it('`store=meta` swaps in the overlay and keeps the request', () => {
    const request = req('store=meta')
    const out = withStore({ request, env: PRIMARY }) as { request: Request; env: Env }
    const { r, env } = split(out)
    expect([out.request === request, env, r instanceof Req]).toEqual([true, storeEnv(PRIMARY, 'meta', META), true])
  })
  it('the request\'s cancel kills its `Req` (its shared reads are evicted)', () => {
    const ctl = new AbortController()
    const out = withStore({ request: new Request(req('').url, { signal: ctl.signal }), env: PRIMARY }) as { env: Env }
    const r = reqOf(out.env)!
    const before = r.dead
    ctl.abort()
    expect([before, r.dead]).toEqual([false, true])
  })
  it('unknown / malformed / misconfigured stores are JSON errors', async () => {
    const res = async (qs: string, env: Env = PRIMARY) => {
      const r = withStore({ request: req(qs), env }) as Response
      return [r.status, await r.text()]
    }
    expect(await res('store=nope')).toEqual([404, '{"error":"unknown store \'nope\'"}\n'])
    expect(await res('store=Me%2Fta')).toEqual([400, '{"error":"bad store"}\n'])
    // an inherited property of the parsed object is no store
    expect(await res('store=constructor')).toEqual([404, '{"error":"unknown store \'constructor\'"}\n'])
    // Before the gate: a config that doesn't parse says so and no more (JSON.parse's message quotes a fragment of the config).
    const log = vi.spyOn(console, 'error').mockImplementation(() => {})
    const SECRETISH = '{"meta": {"vars": {"STORE_BUCKET": "a-private-bucket-name"'
    expect(await res('store=meta', { STORES_JSON: SECRETISH } as Env)).toEqual([500, '{"error":"store configuration error"}\n'])
    expect(log.mock.calls).toEqual([[`STORES_JSON: ${(() => { try { JSON.parse(SECRETISH) } catch (e) { return (e as Error).message } })()}`]])
    log.mockRestore()
  })
  it('primaryOnly: null for the primary, a 404 for another store', async () => {
    expect(primaryOnly({ request: req('date=2026-09-01') })).toBe(null)
    const r = primaryOnly({ request: req('store=meta') })!
    expect([r.status, await r.text()]).toEqual([404, '{"error":"store \'meta\' has no ownership ledger (primary store only)"}\n'])
  })
})

describe('cache keys', () => {
  it('the primary’s are unchanged; a secondary store’s get an `@<store>/` segment', () => {
    expect(cacheKeyFor('series', '', 'a%2Fb?P=').url).toBe('https://series.cache/v14/a%2Fb?P=')
    expect(cacheKeyFor('series', '', 'a%2Fb?P=', 'primary').url).toBe('https://series.cache/v14/a%2Fb?P=')
    expect(cacheKeyFor('series', '', 'a%2Fb?P=', 'meta').url).toBe('https://series.cache/v14/@meta/a%2Fb?P=')
  })
  it('over-time manifest datasets: `over-time` for the primary, `<store>:over-time` else', () => {
    expect([overTimeDataset(PRIMARY), overTimeDataset(storeEnv(PRIMARY, 'meta', META))]).toEqual(['over-time', 'meta:over-time'])
  })
})

// Rows as the writers leave them (`disky_cloud.index_footer.sync_d1`): the
// primary's with no `store` column named (its SQL predates stores), a
// secondary store's with `store` set and its variant namespaced. Each case
// uses its own scan ids: `openIndex` memoizes handles per isolate.
const PRIMARY_ROWS = (d: string) => `
  INSERT INTO index_schema (date, variant, version, schema_json, gen, dir) VALUES
    ('${d}', 'path', 1, '[{"name":"schema"}]', 'g1', 'cw-l2/${d}/index/g1');
  INSERT INTO index_row_groups (date, variant, gen, rg, d_min, d_max, p_min, p_max, b_max, row_start, row_end, rg_json) VALUES
    ('${d}', 'path', 'g1', 0, 0, 1, 'a', 'b', 1, 0, 1, '[1,"ZSTD",[]]');
`
const META_ROWS = (d: string, d2: string) => `
  INSERT INTO index_schema (store, date, variant, version, schema_json, gen, dir) VALUES
    ('meta', '${d}', 'meta:path', 2, '[{"name":"schema"}]', 'g1', 'meta-l2/${d}/index/g1'),
    ('meta', '${d2}', 'meta:path', 2, '[{"name":"schema"}]', 'g8', 'meta-l2/${d2}/index/g8');
  INSERT INTO index_row_groups (store, date, variant, gen, rg, d_min, d_max, p_min, p_max, b_max, row_start, row_end, rg_json) VALUES
    ('meta', '${d}', 'meta:path', 'g1', 0, 0, 1, 'a', 'b', 1, 0, 1, '[1,"ZSTD",[]]');
`
const envs = (db: Env['DB']) => ({ primary: { ...PRIMARY, DB: db } as Env, meta: storeEnv({ ...PRIMARY, DB: db } as Env, 'meta', META) })
const d = '2026-07-01', d2 = '2026-07-02'

describe('D1', () => {
  it('one scan id (and gen) in both stores; each env reads only its own pointer, rows and scans', async () => {
    const { db, raw } = await sqliteD1()
    raw.exec(PRIMARY_ROWS(`${d}T0001`) + META_ROWS(`${d}T0001`, `${d2}T0001`))
    const { primary, meta } = envs(db)
    expect(await Promise.all([indexDir(primary, `${d}T0001`), indexDir(meta, `${d}T0001`), indexDir(primary, `${d2}T0001`), indexDir(meta, `${d2}T0001`)])).toEqual([
      `cw-l2/${d}T0001/index/g1`,
      `meta-l2/${d}T0001/index/g1`,
      null,
      `meta-l2/${d2}T0001/index/g8`,
    ])
    expect([(await pathScans(primary, true)).results, (await pathScans(meta, true)).results]).toEqual([
      [{ date: `${d}T0001` }],
      [{ date: `${d}T0001` }, { date: `${d2}T0001` }],
    ])
    const [a, b] = await Promise.all([openIndex(primary, `${d}T0001`), openIndex(meta, `${d}T0001`)])
    expect([a.mode, a.gen, a.version, b.mode, b.gen, b.version]).toEqual(['d1', 'g1', 1, 'd1', 'g1', 2])
    expect(raw.prepare('SELECT store, variant FROM index_row_groups ORDER BY store').all()).toEqual([
      { store: 'meta', variant: 'meta:path' },
      { store: 'primary', variant: 'path' },
    ])
  })
})

describe('handlers', () => {
  it('the ownership endpoints refuse a secondary store before any work', async () => {
    const r = await owners({ request: new Request('https://cw-s3.example.test/api/owners?date=2026-09-01&store=meta'), env: PRIMARY })
    expect([r.status, await r.text()]).toEqual([404, '{"error":"store \'meta\' has no ownership ledger (primary store only)"}\n'])
  })
  it('a data endpoint 404s an unknown store, and refuses the user lens on a secondary one', async () => {
    const get = async (qs: string) => {
      const r = await subtree({ request: req(qs), env: PRIMARY })
      return [r.status, await r.text()]
    }
    expect(await get('date=2026-09-01&store=nope')).toEqual([404, '{"error":"unknown store \'nope\'"}\n'])
    expect(await get('date=2026-09-01&store=meta&lens=user:ann')).toEqual([400, LENS_PRIMARY_ONLY])
  })
  it('a secondary store’s `scope` gates its viewers on top of the deployment’s', async () => {
    // A public deploy: anonymous viewers hold the base scope only.
    const pub = { ...PRIMARY, PUBLIC_READ: '1' } as Env
    const primaryId = await requireViewer({ request: req(''), env: pub })
    expect(primaryId).toEqual({ email: null, name: null, scopes: ['cw'], admin: false, via: 'public', subject: null })
    const r = await requireViewer({ request: req('store=meta'), env: storeEnv(pub, 'meta', META) }) as Response
    expect([r.status, await r.text()]).toEqual([401, '{"error":"unauthenticated"}\n'])
    // Localhost dev holds every scope, `admin` included.
    const dev = await requireViewer({ request: new Request('http://localhost/api/subtree?store=meta'), env: storeEnv(PRIMARY, 'meta', META) })
    expect(dev).toEqual({ email: 'dev@example.test', name: null, scopes: ['gcs', 'cw', 'admin', 'cw:assign'], admin: true, via: 'session', subject: null })
  })
})
