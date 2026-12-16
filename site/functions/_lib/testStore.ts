/**
 * Test-only: the index store over local fixture files, and the D1 rows that
 * point at them — so `openIndex` / `readRects` / `buildView` run end to end
 * over a real parquet generation in vitest. A test mocks the S3 store module
 * with `S3Store` from here:
 *
 *   vi.mock('@rdub/file-tree/stores/s3', async () => ({ S3Store: (await import('./testStore')).S3Store }))
 *
 * and registers each key the reader will ask for (`<dir>/path-index.parquet`,
 * its `.groups.json`, …) in `FILES`, or seeds a whole generation with
 * `seedGeneration`. Range reads slice the file; an unregistered key throws,
 * as a missing object would. Node-only modules are imported dynamically so
 * the Workers-typed `tsc -p functions` never resolves them; nothing outside
 * `*.test.ts` imports this file.
 */
import type { Sqlite } from './testD1.js'

/** Store key → local file. */
export const FILES = new Map<string, string>()
/** Every `get` the store served, in order — what a test asserts a read's I/O by. */
export const GETS: { key: string; offset?: number; length?: number }[] = []

type Als = { run<T>(keys: string[], f: () => T): T; getStore(): string[] | undefined }
let als: Als | undefined

/** `f`'s value and the store keys `f` itself fetched (`AsyncLocalStorage`): never a get of a read still in flight from
 *  before it (a diff that threw on one side leaves the other side's reads running into the next call). */
export async function getsOf<T>(f: () => Promise<T>): Promise<[T, string[]]> {
  als ??= new (await load<{ AsyncLocalStorage: new () => Als }>('node:async_hooks')).AsyncLocalStorage()
  const keys: string[] = []
  const v = await als.run(keys, f)
  return [v, [...new Set(keys)]]
}

/** A view's bytes per storage class in `iv/expected.json`, by tile (`''`: the root, `/d.json`: a child). Each deployment's
 *  fixture holds its own classes (`CLASS_COLS` / `IV_CLASS_COLS`, `iv/gen.py`), so a test expecting them reads them here. */
export async function ivClassBytes(date: string, path: string, w: number): Promise<Record<string, Record<string, number>>> {
  const views = await readJson<{ date: string; path: string; w: number; depth: number | null; tiles: Record<string, { class_bytes: Record<string, number> }> }[]>('iv/expected.json')
  const view = views.find(v => v.date === date && v.path === path && v.w === w && v.depth === null)
  if (!view) throw new Error(`iv/expected.json: no view ${date} ${path} w=${w}`)
  return Object.fromEntries(Object.entries(view.tiles).map(([tile, t]) => [tile, t.class_bytes]))
}

/** What the real store throws for an absent key (`@rdub/file-tree`'s `NotFoundError`). */
class NotFoundError extends Error {
  constructor(key: string) {
    super(`no such key: ${key}`)
    this.name = 'NotFoundError'
  }
}

interface NodeFs {
  readFileSync(path: string): Uint8Array
  statSync(path: string): { size: number }
}
const load = async <T>(mod: string): Promise<T> => (await import(/* @vite-ignore */ mod)) as T

/** A `Store` (the parts the reader uses) over `FILES`: `get`, and `list` — a prefix's immediate entries (one
 * page; a key below the next `/` is a dir entry). */
export function S3Store(_opts: unknown): {
  get(key: string, range?: { offset: number; length: number }): Promise<{ bytes: Uint8Array; totalSize: number }>
  list(prefix: string, opts?: { cursor?: string }): Promise<{ entries: { key: string; isDir: boolean }[]; cursor?: string }>
} {
  return {
    async list(prefix) {
      const entries = new Map<string, boolean>()
      for (const k of FILES.keys()) {
        if (!k.startsWith(prefix)) continue
        const slash = k.indexOf('/', prefix.length)
        entries.set(slash < 0 ? k : k.slice(0, slash + 1), slash >= 0)
      }
      return { entries: [...entries].sort().map(([key, isDir]) => ({ key, isDir })) }
    },
    async get(key, range) {
      const path = FILES.get(key)
      if (!path) throw new NotFoundError(key)
      GETS.push({ key, ...range })
      als?.getStore()?.push(key)
      const fs = await load<NodeFs>('node:fs')
      const all = fs.readFileSync(path)
      const totalSize = all.byteLength
      const bytes = range ? all.slice(range.offset, range.offset + range.length) : all
      return { bytes, totalSize }
    },
  }
}

/** A fixture path, relative to this directory. */
export const fixture = (rel: string): string => new URL(`./fixtures/${rel}`, (import.meta as ImportMeta & { url: string }).url).pathname

/** A fixture file's size in bytes. */
export async function fixtureSize(rel: string): Promise<number> {
  const fs = await load<NodeFs>('node:fs')
  return fs.statSync(fixture(rel)).size
}

/** `INDEX_R2` over a fixture dir (`dir`/`<key>`; `iv` holds the interval store's generations): `get` (whole or a range),
 *  `head`, and `list` of a prefix (one page). */
export function fixtureR2(dir: string): R2Bucket {
  type Fs = { readFileSync(p: string): Uint8Array; existsSync(p: string): boolean; readdirSync(p: string, o: { recursive: true }): string[]; statSync(p: string): { isFile(): boolean } }
  const fs = () => load<Fs>('node:fs')
  const get = async (key: string, o?: { range?: { offset: number; length: number } }) => {
    const f = await fs()
    const file = fixture(`${dir}/${key}`)
    if (!f.existsSync(file)) return null
    const buf = f.readFileSync(file)
    const { offset = 0, length = buf.byteLength - offset } = o?.range ?? {}
    const part = buf.slice(offset, offset + length)
    return {
      size: buf.byteLength,
      arrayBuffer: async () => part.buffer.slice(part.byteOffset, part.byteOffset + part.byteLength),
      json: async () => JSON.parse(new TextDecoder().decode(part)),
    }
  }
  const head = async (key: string) => ((await fs()).existsSync(fixture(`${dir}/${key}`)) ? { key } : null)
  const list = async ({ prefix, cursor }: { prefix: string; cursor?: string }) => {
    const f = await fs()
    const at = prefix.slice(0, prefix.lastIndexOf('/') + 1)
    const root = fixture(`${dir}/${at}`)
    const keys = f.existsSync(root) ? f.readdirSync(root, { recursive: true }).map(k => `${at}${k}`).filter(k => k.startsWith(prefix) && f.statSync(fixture(`${dir}/${k}`)).isFile()).sort() : []
    return { objects: keys.map(key => ({ key })), truncated: false, cursor }
  }
  return { get, head, list } as unknown as R2Bucket
}

/** `base` with a scan attribution sidecar (`listing/<date>/attr.tsv`, `lines` in one block keyed by its first prefix, and
 *  its block index) beside each of `dates`' listings: what `extras.ts` `extrasFor` reads for provenance. */
export function withAttribution(base: R2Bucket, dates: readonly string[], lines: readonly string[]): R2Bucket {
  const enc = (t: string) => new TextEncoder().encode(t)
  const body = lines.map(l => `${l}\n`).join('')
  const files = new Map<string, Uint8Array>()
  for (const d of dates) {
    files.set(`listing/${d}/attr.tsv`, enc(body))
    files.set(`listing/${d}/attr.tsv.idx.json`, enc(JSON.stringify({ v: 1, n: lines.length, size: enc(body).byteLength, keys: [lines[0].split('\t')[0]], offsets: [0] })))
  }
  const b = base as unknown as { get: (k: string, o?: { range?: { offset: number; length: number } }) => Promise<unknown>; head: (k: string) => Promise<unknown>; list: (o: unknown) => Promise<unknown> }
  return {
    get: async (k: string, o?: { range?: { offset: number; length: number } }) => {
      const all = files.get(k)
      if (!all) return b.get(k, o)
      const { offset = 0, length = all.byteLength - offset } = o?.range ?? {}
      const part = all.slice(offset, offset + length)
      return { size: all.byteLength, arrayBuffer: async () => part.buffer.slice(part.byteOffset, part.byteOffset + part.byteLength), json: async () => JSON.parse(new TextDecoder().decode(part)) }
    },
    head: async (k: string) => (files.has(k) ? { key: k } : b.head(k)),
    list: (o: unknown) => b.list(o),
  } as unknown as R2Bucket
}

/** Parse a JSON fixture. */
export async function readJson<T>(rel: string): Promise<T> {
  const fs = await load<NodeFs>('node:fs')
  return JSON.parse(new TextDecoder().decode(fs.readFileSync(fixture(rel)))) as T
}

/** One variant's D1 rows as `index_footer.extract` produces them (the
 * `*.d1.json` fixtures): the schema pointer and every group's stats. */
export interface D1Variant {
  schema: { version: number; schema: unknown[]; floor_bytes?: number | null }
  rows: { rg: number; d_min: number; d_max: number; p_min: string; p_max: string; b_max: number; u_min: string | null; u_max: string | null; row_start: number; row_end: number; rg_json: string; b_min: number }[]
}

const q = (v: unknown): string => (v == null ? 'NULL' : `'${String(v).replace(/'/g, "''")}'`)

/** Publish a generation into a test D1 the way `index-sync` does: every
 * variant's group rows (unless `retired` names it — a retired tier
 * keeps its pointer and serves from its `.groups.parquet`, else the blob)
 * and the pointer row, as the primary store (no `store` column named) or a
 * secondary one (scoped rows, namespaced variant). Registers each variant's
 * parquet, `.groups.json` and (when given) `.groups.parquet` under `dir` in
 * `FILES`. */
export function seedGeneration(raw: Sqlite, o: {
  date: string
  gen: string
  dir: string
  variants: Record<string, D1Variant>
  /** Local fixture files per variant: `{ parquet, groups, footer? }` (relative
   * to `fixtures/`); `footer`, the `.groups.parquet`, is registered only when
   * given, so a retired variant without it is served from the blob. */
  files: Record<string, { parquet: string; groups: string; footer?: string }>
  store?: string
  /** Variants whose row groups are NOT written (blob-served). */
  retired?: string[]
}): void {
  const sec = o.store && o.store !== 'primary'
  const storeCol = sec ? 'store, ' : ''
  const storeVal = sec ? `${q(o.store)}, ` : ''
  for (const [variant, v] of Object.entries(o.variants)) {
    const d1v = sec ? `${o.store}:${variant}` : variant
    if (!(o.retired ?? []).includes(variant)) {
      for (const r of v.rows) {
        raw.exec(`INSERT INTO index_row_groups (${storeCol}date, variant, gen, rg, d_min, d_max, p_min, p_max, b_max, u_min, u_max, row_start, row_end, rg_json) VALUES (${storeVal}${q(o.date)}, ${q(d1v)}, ${q(o.gen)}, ${r.rg}, ${r.d_min}, ${r.d_max}, ${q(r.p_min)}, ${q(r.p_max)}, ${r.b_max}, ${q(r.u_min)}, ${q(r.u_max)}, ${r.row_start}, ${r.row_end}, ${q(r.rg_json)})`)
      }
    }
    raw.exec(`INSERT INTO index_schema (${storeCol}date, variant, version, schema_json, floor_bytes, gen, dir) VALUES (${storeVal}${q(o.date)}, ${q(d1v)}, ${v.schema.version}, ${q(JSON.stringify(v.schema.schema))}, ${v.schema.floor_bytes == null ? 'NULL' : v.schema.floor_bytes}, ${q(o.gen)}, ${q(o.dir)})`)
    const f = o.files[variant]
    // Where the reader looks for it — `index.ts` `indexKey`'s names, spelled
    // out: importing `./index` here would cycle through the mocked S3 module
    // (whose factory imports this file) and hang the test file at load.
    const tier = variant.endsWith('-user') ? variant.slice(0, -'-user'.length) : variant
    const sort = variant === 'user' || variant.endsWith('-user') ? '-by-user' : ''
    const key = variant.startsWith('age-pyramid-') ? `${o.dir}/${variant}.parquet` : `${o.dir}/path-index${tier === 'path' || tier === 'user' ? '' : `-${tier}`}${sort}.parquet`
    FILES.set(key, fixture(f.parquet))
    FILES.set(key.replace(/\.parquet$/, '.groups.json'), fixture(f.groups))
    if (f.footer) FILES.set(key.replace(/\.parquet$/, '.groups.parquet'), fixture(f.footer))
  }
}
