//! Owner regions (the live ledger's effective bands, specs/vm-mode.md §2.1) and breakdowns (§7.2) from the store to
//! `vmd`'s answer:
//! - owner regions on `g11` (`fixtures/iv/gen.py`: owners × classes): an owner selection counts a file by the innermost
//!   region holding it (its owner's whole, or under a release its own slices), the folder's totals as worked by hand;
//! - the fixtures `g2` (multi-owner directories, the `bk/m/twin` corner) and `g11` through `vmd`, every view of a case
//!   matrix (plain, each lens and owner pool with the case ledger's regions, class scopes, a pool with a class scope) over
//!   one pack, 3 logical and 3 physical shards, all equal, and every drawn node's bytes, objects, `owners`,
//!   `class_bytes` and (a class scope) `cl_objects`, and each `(other)`'s, those of the store's object rows read
//!   directly (`Rows`, with the objects a directory's row holds at its own path: `common::dir_objects`);
//! - breakdowns under a search (with and without a negative) and a staged scope, plain and in a pool, each drawn node's
//!   against the files they keep;
//! - diffs under each lens and pool with the regions (consecutive scans), both sides of every drawn node the rows';
//! - `g11`'s class-scoped series (`/v1/series` with `classes`, §4.5) at every scan, each layout, against the rows: a
//!   path's, and a filter's match roots' (`paths`), each root counted on its own; refused under `q` or with `roots`;
//! - owner-scoped series on both (`/v1/series` with `owners` and the regions, §4.5): each lens and pool, `g11`'s pool in a
//!   class scope, over a path, a filter's match roots and (a pool's) a name filter, one holding on its folder; the scope
//!   echoed, `owner_regions` without `owners` and an owner scope with `roots` refused.
//! The cases' answers (and the regions each was asked with) are pinned in
//! `site/functions/_lib/fixtures/vm-owners/answers.json`, which the site's `vmOwners.test.ts` holds the index reader and
//! the Worker's own ledger fold to: `VM_OWNERS_GOLDEN=write` rewrites it.

mod common;

use std::collections::{BTreeMap, HashMap};
use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use full_scan::brk;
use full_scan::classes::{self, ClassCols};
use full_scan::load::load;
use full_scan::merge::merge;
use full_scan::query::Query;
use full_scan::serve::{now, request_string, sign, Conf, Loaded, Server, TenantState};
use full_scan::shard::Floor;
use full_scan::slim::SlimIndex;
use full_scan::slim_scan::{compile, shard_pass};
use full_scan::store;
use full_scan::util::{ints, Strs};
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
use serde_json::{json, Value};

const KEY_ENV: &str = "VMD_KEY_OWNERS_TEST";

/// A fresh scratch dir under cargo's per-target tmp.
fn scratch(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join("owners").join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

fn fixtures() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/iv/interval-store")
}

fn golden_path() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/vm-owners/answers.json")
}

/// `gen`'s class columns (between `wb` and `us`), whatever the branch's fixtures call them: cloud's `c2`..`c4`, hf's
/// `private_bytes`, `git_bytes`.
fn class_names(gen: &Path) -> Vec<String> {
    let f = File::open(gen.join("served/path.parquet")).unwrap();
    let names: Vec<String> = ParquetRecordBatchReaderBuilder::try_new(f).unwrap().schema().fields().iter().map(|f| f.name().clone()).collect();
    classes::region(&names).unwrap()
}

/// `gen`'s class columns, numbered from 2.
fn fixture_classes(gen: &Path) -> ClassCols {
    class_names(gen).into_iter().enumerate().map(|(i, c)| (i as u8 + 2, c)).collect()
}

/// `gen`'s slim index, written to `out`.
fn pack(gen: &Path, out: &Path) -> SlimIndex {
    let idx = load(&store::open(gen).unwrap(), Some(fixture_classes(gen).as_slice())).unwrap();
    let ix = SlimIndex::from_index(&idx).unwrap();
    ix.write(out).unwrap();
    ix
}

/// A `vmd` serving `tenants`, and a signed caller of it: `(status, body)`.
fn server(dir: &Path, tenants: Vec<Value>) -> impl Fn(&str, &str, Value) -> (u16, Value) {
    let conf = dir.join("vmd.json");
    std::fs::write(&conf, json!({"threads": 2, "tenants": tenants}).to_string()).unwrap();
    std::env::set_var(KEY_ENV, "k");
    let srv = Server::new(conf.clone()).unwrap();
    for t in Conf::read(&conf).unwrap().tenants {
        let l = Loaded::open(&t, 2).unwrap();
        srv.tenants.write().unwrap().insert(t.name.clone(), TenantState { current: Some(Arc::new(l)), ..Default::default() });
    }
    move |tenant: &str, path: &str, body: Value| {
        let body = body.to_string().into_bytes();
        let ts = now().to_string();
        let sig = sign(b"k", &request_string("POST", path, tenant, &ts, &body));
        let (r, _) = srv.handle("POST", path, Some(tenant), Some(ts.as_str()), Some(sig.as_str()), &body);
        (r.status, r.body)
    }
}

/// `gen` packed whole, and as 3 physical shard packs; tenants `<gen>`, `<gen>-l3` (3 logical shards), `<gen>-p3`.
fn tenants(d: &Path, gen: &str) -> (SlimIndex, Vec<Value>) {
    let ix = pack(&fixtures().join(gen), &d.join(format!("{gen}.fsb")));
    let n = ix.n_o();
    let parts: Vec<PathBuf> = (0..3)
        .map(|i| {
            let f = d.join(format!("{gen}-{i}-of-3.fsb"));
            ix.slice(n * i / 3, n * (i + 1) / 3, i as u64, 3).unwrap().write(&f).unwrap();
            f
        })
        .collect();
    let t = vec![
        json!({"name": gen, "pack": d.join(format!("{gen}.fsb")), "key_env": KEY_ENV, "prefault": false}),
        json!({"name": format!("{gen}-l3"), "pack": d.join(format!("{gen}.fsb")), "shards": 3, "key_env": KEY_ENV, "prefault": false}),
        json!({"name": format!("{gen}-p3"), "packs": parts, "key_env": KEY_ENV, "prefault": false}),
    ];
    (ix, t)
}

/// An answer's deterministic part.
fn answer_of(b: &Value) -> Value {
    let mut a = json!({"cell": b["cell"], "total": b["total"], "nodes": b["nodes"], "tree": b["tree"]});
    if !b["capped"].is_null() {
        a["capped"] = b["capped"].clone();
    }
    a
}

/// The cases' ledgers, as the Worker folds them (`vmRegions.ts`; `vmOwners.test.ts` seeds the same assignments): each
/// assigned path's effective owner, the newest assignment on its ancestor-or-self chain (`None`: a release).
fn bands(gen: &str) -> Vec<(&'static str, Option<&'static str>)> {
    match gen {
        // bk/m (alice, 1) is repainted by bk (bob, 2); bk/nest released (3); bk/flat/f00016 an object (carol, 4); bk/s
        // newer than bk (alice, 5); bk/m/split newer than both (carol, 6); bk/w/d0003 released (7).
        "g2" => vec![("bk", Some("bob")), ("bk/flat/f00016", Some("carol")), ("bk/m", Some("bob")), ("bk/m/split", Some("carol")), ("bk/nest", None), ("bk/s", Some("alice")), ("bk/w/d0003", None)],
        // bk/a (bob, 1) with bk/a/x released (2); bk/c (erin, 3); bk/m/r an object (carol, 4); zz (alice, 5) over an older
        // zz/d (bob, 4); zz/g released (6); bk/b/k (dave, 8).
        "g11" => vec![("bk/a", Some("bob")), ("bk/a/x", None), ("bk/b/k", Some("dave")), ("bk/c", Some("erin")), ("bk/m/r", Some("carol")), ("zz", Some("alice")), ("zz/d", Some("alice")), ("zz/g", None)],
        _ => vec![],
    }
}

fn under(p: &str, q: &str) -> bool {
    q.is_empty() || p == q || p.starts_with(&format!("{q}/"))
}

/// The regions a view of `path` is asked with (`vmRegions.ts` `viewRegions`): the bands strictly under it and the
/// deepest at or above it, in path order (segment by segment), less each whose owner is its nearest kept enclosing
/// band's (none: a release's).
fn regions_for(bands: &[(&str, Option<&str>)], path: &str) -> Vec<Value> {
    let mut b: Vec<(&str, Option<&str>)> = bands.to_vec();
    b.sort_by(|x, y| x.0.split('/').cmp(y.0.split('/')));
    let cover = b.iter().filter(|(p, _)| under(path, p)).max_by_key(|(p, _)| p.split('/').count()).copied();
    let inside = b.iter().filter(|(p, _)| *p != path && under(p, path)).copied();
    let mut st: Vec<(&str, Option<&str>)> = Vec::new();
    let mut out = Vec::new();
    for (p, o) in cover.into_iter().chain(inside) {
        while st.last().is_some_and(|(q, _)| !under(p, q)) {
            st.pop();
        }
        let enclosing = st.last().and_then(|x| x.1);
        st.push((p, o));
        if o != enclosing {
            out.push(json!({"prefix": p, "owner": o}));
        }
    }
    out
}

/// A store's object rows, read directly: each version's `(path, vf, vt, size, us, [its bytes in each class column, in
/// `fixture_classes`' order; 0 past the store's last])`, each `(depth, path, vf)` once (its smallest `vt`).
struct Rows {
    rows: Vec<(String, i64, i64, u64, String, [u64; 3])>,
}

impl Rows {
    fn of(gen: &Path) -> Rows {
        let g = store::open(gen).unwrap();
        let mut by: HashMap<(i64, String, i64), (i64, u64, String, [u64; 3])> = HashMap::new();
        for f in &g.files {
            let r = ParquetRecordBatchReaderBuilder::try_new(File::open(f).unwrap()).unwrap();
            let names: Vec<String> = r.schema().fields().iter().map(|f| f.name().clone()).collect();
            let cols = classes::region(&names).unwrap();
            for b in r.build().unwrap() {
                let b = b.unwrap();
                let col = |n: &str| b.column(b.schema().index_of(n).unwrap()).clone();
                let (depth, vf, vt, size) = (ints(&col("depth")).unwrap(), ints(&col("vf")).unwrap(), ints(&col("vt")).unwrap(), ints(&col("size")).unwrap());
                let cs: Vec<Vec<i64>> = cols.iter().map(|c| ints(&col(c)).unwrap()).collect();
                let (path, kind, us) = (col("path"), col("kind"), col("us"));
                let (path, kind, us) = (Strs::of(&path).unwrap(), Strs::of(&kind).unwrap(), Strs::of(&us).unwrap());
                for i in 0..depth.len() {
                    if kind.get(i) != "file" {
                        continue;
                    }
                    let v = (vt[i], size[i].max(0) as u64, us.get(i).to_string(), [0, 1, 2].map(|k| cs.get(k).map_or(0, |c| c[i].max(0) as u64)));
                    by.entry((depth[i], path.get(i).to_string(), vf[i])).and_modify(|x| x.0 = x.0.min(vt[i])).or_insert(v);
                }
            }
        }
        let mut rows: Vec<_> = by.into_iter().map(|((_, p, vf), (vt, z, us, c))| (p, vf, vt, z, us, c)).collect();
        // And the objects the store keeps only in its directories' rows (`common::dir_objects`).
        rows.extend(common::dir_objects(gen).into_iter().map(|o| (o.path, o.vf, o.vt, o.size, o.us, o.cls)));
        Rows { rows }
    }
}

/// An owner key's sums: bytes, files, bytes in the scope's classes.
type Sl = (u64, u64, u64);

/// A path's sums under a view: what it counts (`[bytes, objects]`), per owner key, per class slot.
#[derive(Clone, Default, Debug)]
struct Agg {
    x: [u64; 2],
    own: BTreeMap<String, Sl>,
    slot: [u64; 4],
}

/// A view's scope: an owner selection (`in` / `not_in` names), the classes (ids 1–4), the owner regions, and which
/// files a search or a staged scope keeps (by path).
struct Scope<'a> {
    sel: Option<(bool, Vec<String>)>,
    cls: Option<Vec<u8>>,
    regions: &'a [Value],
    keep: Option<&'a dyn Fn(&str) -> bool>,
}

/// `classRow`'s count: an owner slice's files scaled by its bytes in the classes over its bytes, rounded half up.
fn apportion(s: &Sl) -> u64 {
    if s.0 == 0 {
        0
    } else {
        (s.1 as f64 * (s.2 as f64 / s.0 as f64)).round() as u64
    }
}

/// Every path's sums at stamp `ts` under `sc`, from the rows (each live file at its path and every prefix of it, the
/// root `""` too): the file's owner by the innermost region holding it, else its own slices (`us`: `''` none; a name, all
/// its bytes; JSON, each entry and the unnamed rest).
fn sums(rows: &Rows, ts: i64, sc: &Scope) -> HashMap<String, Agg> {
    let mut out: HashMap<String, Agg> = HashMap::new();
    let picked = |u: &str| sc.sel.as_ref().is_none_or(|(inside, names)| names.iter().any(|n| n == u) == *inside);
    let in_cls = |k: usize| sc.cls.as_ref().is_none_or(|v| v.contains(&(k as u8 + 1)));
    for (p, vf, vt, z, us, c) in &rows.rows {
        if !(*vf <= ts && ts < *vt) || sc.keep.is_some_and(|k| !k(p)) {
            continue;
        }
        // Class slots: 1..3 the store's columns where positive, 0 the rest (a file in none: class 1, 0 B).
        let mut slot = [0u64; 4];
        for k in 0..3 {
            slot[k + 1] = c[k];
        }
        let rest = z.saturating_sub(c.iter().sum());
        slot[0] = rest;
        let has: Vec<usize> = (0..4).filter(|&k| slot[k] > 0 || (k == 0 && c.iter().all(|&x| x == 0))).collect();
        let scoped: u64 = has.iter().filter(|&&k| in_cls(k)).map(|&k| slot[k]).sum();
        let holds = has.iter().any(|&k| in_cls(k));
        let region = sc.regions.iter().filter(|r| under(p, r["prefix"].as_str().unwrap())).max_by_key(|r| r["prefix"].as_str().unwrap().split('/').count());
        let slices: Vec<(String, u64)> = match region.map(|r| r["owner"].as_str()) {
            Some(Some(x)) => vec![(x.to_string(), *z)],
            _ if us.is_empty() => vec![(String::new(), *z)],
            _ if !us.starts_with('[') => vec![(us.clone(), *z)],
            _ => {
                let v: Vec<(String, i64)> = serde_json::from_str(us).unwrap();
                let named: u64 = v.iter().map(|e| e.1.max(0) as u64).sum();
                let mut s: Vec<(String, u64)> = v.into_iter().map(|(u, b)| (u, b.max(0) as u64)).collect();
                if *z > named {
                    s.push((String::new(), z - named));
                }
                s
            }
        };
        assert!(has.len() == 1 || slices.len() == 1, "{p}: several owner and class slices (no fixture has one)");
        let kept: Vec<(String, u64)> = slices.into_iter().filter(|(u, _)| picked(u)).collect();
        if kept.is_empty() {
            continue;
        }
        let kept_b: u64 = kept.iter().map(|s| s.1).sum();
        let count = holds || sc.cls.is_none();
        let mut prefixes = vec![String::new()];
        let segs: Vec<&str> = p.split('/').collect();
        for i in 1..=segs.len() {
            prefixes.push(segs[..i].join("/"));
        }
        for q in prefixes {
            let a = out.entry(q).or_default();
            for (u, b) in &kept {
                let cb = if has.len() == 1 { if in_cls(has[0]) { *b } else { 0 } } else { scoped };
                let e = a.own.entry(u.clone()).or_default();
                *e = (e.0 + b, e.1 + 1, e.2 + cb);
                a.x[0] += cb;
            }
            if count {
                a.x[1] += 1;
            }
            for &k in &has {
                a.slot[k] += if has.len() == 1 { kept_b } else { slot[k] };
            }
        }
    }
    out
}

/// A node's fields from its sums, as `vmd` should answer them (`other`: an `(other)`'s rule, positive bytes only).
fn fields(a: &Agg, cls: &Option<Vec<u8>>, other: bool) -> Value {
    let mut owners: Vec<(String, u64)> = a.own.iter().filter(|(u, s)| !u.is_empty() && if other { s.2 > 0 } else { s.1 > 0 }).map(|(u, s)| (u.clone(), s.2)).collect();
    owners.sort_by(|x, y| y.1.cmp(&x.1).then_with(|| x.0.cmp(&y.0)));
    let cb: BTreeMap<String, u64> = (1..4).filter(|&k| a.slot[k] > 0 && cls.as_ref().is_none_or(|v| v.contains(&(k as u8 + 1)))).map(|k| ((k + 1).to_string(), a.slot[k])).collect();
    json!({"owners": owners, "class_bytes": cb})
}

fn minus(a: &Agg, kids: &[&Agg]) -> Agg {
    let mut r = a.clone();
    for k in kids {
        for (u, s) in &k.own {
            let e = r.own.entry(u.clone()).or_default();
            *e = (e.0 - s.0, e.1 - s.1, e.2 - s.2);
        }
        for i in 0..4 {
            r.slot[i] -= k.slot[i];
        }
        r.x[0] -= k.x[0];
        r.x[1] -= k.x[1];
    }
    r
}

/// Each drawn node of `t` (the folder `path`'s) and each `(other)` checked against the rows' sums; returns the nodes
/// checked. `cl`: each path's objects as `classRow` counts them (the store root's: its top-level children's).
fn check(t: &Value, path: &str, s: &HashMap<String, Agg>, cls: &Option<Vec<u8>>, cl: &dyn Fn(&str) -> u64, what: &str) -> usize {
    let empty = Agg::default();
    let a = s.get(path).unwrap_or(&empty);
    let got = |n: &Value| json!({"owners": n.get("owners").cloned().unwrap_or(json!([])), "class_bytes": n.get("class_bytes").cloned().unwrap_or(json!({}))});
    assert_eq!((&t["bytes"], &t["objects"]), (&json!(a.x[0]), &json!(a.x[1])), "{what}: {path:?}'s sums");
    assert_eq!(got(t), fields(a, cls, false), "{what}: {path:?}'s breakdown");
    assert_eq!(t.get("cl_objects"), cls.as_ref().map(|_| json!(cl(path))).as_ref(), "{what}: {path:?}'s cl_objects");
    let mut n = 1;
    let kids: Vec<(String, &Value)> = t["children"].as_array().into_iter().flatten().filter(|c| c["name"] != "(other)").map(|c| (if path.is_empty() { c["name"].as_str().unwrap().to_string() } else { format!("{path}/{}", c["name"].as_str().unwrap()) }, c)).collect();
    for (p, c) in &kids {
        n += check(c, p, s, cls, cl, what);
    }
    if let Some(o) = t["children"].as_array().into_iter().flatten().find(|c| c["name"] == "(other)") {
        let ks: Vec<&Agg> = kids.iter().map(|(p, _)| s.get(p).unwrap_or(&empty)).collect();
        let rest = minus(a, &ks);
        assert_eq!(got(o), fields(&rest, cls, true), "{what}: {path:?}'s (other)");
        let want = cls.as_ref().map(|_| json!(cl(path).saturating_sub(kids.iter().map(|(p, _)| cl(p)).sum())));
        assert_eq!(o.get("cl_objects"), want.as_ref(), "{what}: {path:?}'s (other) cl_objects");
    }
    n
}

/// Each drawn node of a diff's `t` (the folder `path`'s): its two sides the rows' sums at the two scans. Returns the
/// nodes checked.
fn check_diff(t: &Value, path: &str, sa: &HashMap<String, Agg>, sb: &HashMap<String, Agg>, what: &str) -> usize {
    let empty = Agg::default();
    let (a, b) = (sa.get(path).unwrap_or(&empty), sb.get(path).unwrap_or(&empty));
    assert_eq!([&t["bytes"], &t["objects"], &t["bytes_to"], &t["objects_to"]], [&json!(a.x[0]), &json!(a.x[1]), &json!(b.x[0]), &json!(b.x[1])], "{what}: {path:?}");
    let mut n = 1;
    for c in t["children"].as_array().into_iter().flatten().filter(|c| c["name"] != "(other)") {
        let p = if path.is_empty() { c["name"].as_str().unwrap().to_string() } else { format!("{path}/{}", c["name"].as_str().unwrap()) };
        n += check_diff(c, &p, sa, sb, what);
    }
    n
}

#[test]
fn regions_by_hand() {
    // `g11`'s `bk/a` at its first scan: `f1` 400 KiB, `f2` 300 KiB, `f3` 100 KiB (alice's), `x/g1` 1 MiB, `x/g2` 50 KiB,
    // `x/g3` 0 B (carol's). Region `bk/a` → bob, `bk/a/x` a release: bob holds `f1`–`f3` whole, carol keeps `x`, alice
    // holds nothing.
    let d = scratch("by-hand");
    let (_, t) = tenants(&d, "g11");
    let call = server(&d, t);
    let regions = json!([{"prefix": "bk/a", "owner": "bob"}, {"prefix": "bk/a/x", "owner": null}]);
    let total = |owners: Value, regions: &Value| {
        let mut rq = json!({"pins": {}, "scan": "2026-10-04T0000", "path": "bk/a", "cell": {"share_log2": 2, "atten_log2": 1}, "owner_regions": regions});
        if !owners.is_null() {
            rq["owners"] = owners;
        }
        let (s, b) = call("g11", "/v1/view", rq);
        assert_eq!(s, 200, "{b}");
        (b["total"]["bytes"].as_u64().unwrap(), b["total"]["objects"].as_u64().unwrap())
    };
    let (kb, mb) = (1024u64, 1u64 << 20);
    assert_eq!(total(json!({"in": ["alice"]}), &regions), (0, 0));
    assert_eq!(total(json!({"in": ["bob"]}), &regions), (800 * kb, 3));
    assert_eq!(total(json!({"in": ["carol"]}), &regions), (mb + 50 * kb, 3));
    assert_eq!(total(json!({"not_in": [""]}), &regions), (800 * kb + mb + 50 * kb, 6));
    assert_eq!(total(json!({"in": [""]}), &regions), (0, 0));
    // Without regions, the scan's attribution: alice's three, carol's three.
    assert_eq!(total(json!({"in": ["alice"]}), &json!([])), (800 * kb, 3));
    // The innermost region wins whichever order they come in, and a region of an owner the pack never names is one.
    let flipped = json!([{"prefix": "bk/a/x", "owner": "zed"}, {"prefix": "bk/a", "owner": null}]);
    assert_eq!((total(json!({"in": ["zed"]}), &flipped), total(json!({"in": ["alice"]}), &flipped)), ((mb + 50 * kb, 3), (800 * kb, 3)));
    // An object's region (`bk/a/f2`, a file's own versions) inside a directory's.
    let obj = json!([{"prefix": "bk/a", "owner": "bob"}, {"prefix": "bk/a/f2", "owner": "dave"}, {"prefix": "bk/a/x", "owner": null}]);
    assert_eq!((total(json!({"in": ["dave"]}), &obj), total(json!({"in": ["bob"]}), &obj)), ((300 * kb, 1), (500 * kb, 2)));
    // A region on a path the pack doesn't hold changes nothing.
    assert_eq!(total(json!({"in": ["alice"]}), &json!([{"prefix": "bk/nonesuch", "owner": "bob"}])), (800 * kb, 3));
}

#[test]
fn plain_packs_need_no_pass() {
    // `g10` and `g7` name no owner and hold class 1 alone (`brk::plain`): their breakdowns are trivial (no owners, no
    // classes after 1, a class scope's objects its counted ones), exactly what the pass over their rows gives; `g2`
    // (owners) and `g11` (owners, classes) aren't plain.
    let d = scratch("plain");
    let pool = rayon::ThreadPoolBuilder::new().num_threads(2).build().unwrap();
    let mut packs = Vec::new();
    for gen in ["g2", "g7", "g10", "g11"] {
        let ix = pack(&fixtures().join(gen), &d.join(format!("{gen}.fsb")));
        packs.push((gen, brk::plain(&ix), ix));
    }
    assert_eq!(packs.iter().map(|p| (p.0, p.1)).collect::<Vec<_>>(), [("g2", false), ("g7", true), ("g10", true), ("g11", false)]);
    let mut views = 0;
    for (gen, _, ix) in packs.iter().filter(|p| p.1) {
        let paths: &[&str] = if *gen == "g7" { &["", "bk", "bk/m"] } else { &["", "ga", "ob"] };
        for scan in ix.scans.iter().map(|s| s.id.clone()) {
            for path in paths {
                for cls in [None, Some(vec![1u8]), Some(vec![2u8, 3])] {
                    let q: Query = serde_json::from_value(json!({"id": "", "scan": scan, "path": path, "cell": {"share_log2": 8, "atten_log2": 1}, "breakdown": true, "classes": cls})).unwrap();
                    let c = compile(ix, &q, 2).unwrap();
                    let (ga, gb) = (std::sync::atomic::AtomicU64::new(0), std::sync::atomic::AtomicU64::new(0));
                    let (a, _, _) = shard_pass(ix, &c, (0, ix.n_o()), Floor::Local, &pool, &ga, &gb).unwrap();
                    let mut read = merge(vec![a], &c.cut, &c.path, false);
                    let mut skipped = read.clone();
                    let part = |c| brk::Part { ix, c, hits: None };
                    assert!(brk::apply(&[part(&c)], &mut read, &pool, false).unwrap() > 0 || read.total[1] == 0);
                    assert_eq!(brk::apply(&[part(&c)], &mut skipped, &pool, true).unwrap(), 0);
                    assert_eq!(serde_json::to_value(&skipped.root).unwrap(), serde_json::to_value(&read.root).unwrap(), "{gen} {q:?}");
                    views += 1;
                }
            }
        }
    }
    assert_eq!(views, 54);
}

/// The cases' scopes per fixture: name, owner selection (`in` / `not_in`), classes; a lens or a pool is asked with the
/// ledger's regions.
fn scopes(gen: &str) -> Vec<(&'static str, Value, Option<Vec<u8>>)> {
    let mut v = vec![
        ("plain", Value::Null, None),
        ("lens:alice", json!({"in": ["alice"]}), None),
        ("lens:carol", json!({"in": ["carol"]}), None),
        ("owned", json!({"not_in": [""]}), None),
        ("unowned", json!({"in": [""]}), None),
        ("not:alice", json!({"not_in": ["", "alice"]}), None),
        ("cl:s", Value::Null, Some(vec![1])),
    ];
    if gen == "g11" {
        v.extend([
            ("lens:bob", json!({"in": ["bob"]}), None),
            ("lens:erin", json!({"in": ["erin"]}), None),
            ("cl:nc", Value::Null, Some(vec![2, 3])),
            ("cl:a", Value::Null, Some(vec![4])),
            ("owned+cl:nc", json!({"not_in": [""]}), Some(vec![2, 3])),
        ]);
    }
    v
}

#[test]
fn fixtures_through_vmd() {
    let d = scratch("fixtures");
    let cases: [(&str, &[&str]); 2] = [("g2", &["", "bk/m", "bk/w"]), ("g11", &["", "bk", "bk/a", "zz"])];
    let mut all = Vec::new();
    let mut gens = Vec::new();
    for (gen, paths) in cases {
        let (ix, t) = tenants(&d, gen);
        all.extend(t);
        let scans: Vec<(String, i64)> = ix.scans.iter().map(|s| (s.id.clone(), s.ts)).collect();
        gens.push((gen, paths, scans, Rows::of(&fixtures().join(gen))));
    }
    let call = server(&d, all);
    let mut golden = Vec::new();
    let mut checked = (0, 0);
    for (gen, paths, scans, rows) in &gens {
        for (date, ts) in scans {
            for path in paths.iter() {
                for (name, owners, cls) in scopes(gen) {
                    // A lens or a pool folds the ledger: the regions its view is asked with.
                    let regions: Vec<Value> = if owners.is_null() { Vec::new() } else { regions_for(&bands(gen), path) };
                    let sc = Scope { sel: owners.as_object().map(|o| o.iter().next().map(|(k, v)| (k == "in", v.as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect())).unwrap()), cls: cls.clone(), regions: &regions, keep: None };
                    let s = sums(rows, *ts, &sc);
                    let cl = |p: &str| -> u64 {
                        if p.is_empty() {
                            s.iter().filter(|(q, _)| !q.is_empty() && !q.contains('/')).map(|(_, a)| a.own.values().map(apportion).sum::<u64>()).sum()
                        } else {
                            s.get(p).map_or(0, |a| a.own.values().map(apportion).sum())
                        }
                    };
                    for share in [2u8, 8] {
                        let mut rq = json!({"pins": {}, "scan": date, "path": path, "cell": {"share_log2": share, "atten_log2": 1, "max_nodes": 4096}, "ages": true, "breakdown": true});
                        if !owners.is_null() {
                            rq["owners"] = owners.clone();
                            rq["owner_regions"] = json!(regions);
                        }
                        if let Some(c) = &cls {
                            rq["classes"] = json!(c);
                        }
                        let answers: Vec<Value> = [gen.to_string(), format!("{gen}-l3"), format!("{gen}-p3")]
                            .iter()
                            .map(|t| {
                                let (st, b) = call(t, "/v1/view", rq.clone());
                                assert_eq!(st, 200, "{t} {rq}: {b}");
                                answer_of(&b)
                            })
                            .collect();
                        assert_eq!([&answers[1], &answers[2]], [&answers[0], &answers[0]], "{gen} {rq}: the shard layouts differ");
                        let a = &answers[0];
                        if a["total"]["bytes"] == json!(0) {
                            continue;
                        }
                        checked.0 += 1;
                        checked.1 += check(&a["tree"], path, &s, &cls, &cl, &format!("{gen} {name} {rq}"));
                        golden.push(json!({"gen": gen, "scan": date, "path": path, "scope": name, "owners": owners, "classes": cls, "regions": regions, "answer": a}));
                    }
                }
            }
        }
    }
    // Breakdowns under a search (a term; a term less a negative) and a staged scope, plain and in a pool with the
    // regions: every drawn node's against the files they keep (`ShardAnswer::hits`: a search's roots less their excluded
    // paths; the staged spans).
    let mut filtered = (0, 0);
    let has = |p: &str, t: &str| p.split('/').any(|x| x.to_lowercase().contains(t));
    let staged = ["bk/a", "zz/d"];
    let filters: [(Value, &dyn Fn(&str) -> bool); 3] = [
        (json!({"q": {"alts": [[{"kind": "sub", "text": "f"}]], "neg": []}}), &|p: &str| has(p, "f")),
        (json!({"q": {"alts": [[{"kind": "sub", "text": "a"}]], "neg": [{"kind": "sub", "text": "x"}]}}), &|p: &str| has(p, "a") && !has(p, "x")),
        (json!({"staged": staged}), &|p: &str| staged.iter().any(|q| under(p, q))),
    ];
    for (gen, paths, scans, rows) in &gens {
        for (date, ts) in scans {
            for path in paths.iter() {
                for (extra, keep) in &filters {
                    for owners in [Value::Null, json!({"not_in": [""]})] {
                        let regions: Vec<Value> = if owners.is_null() { Vec::new() } else { regions_for(&bands(gen), path) };
                        let sel = owners.as_object().map(|_| (false, vec![String::new()]));
                        let sc = Scope { sel, cls: None, regions: &regions, keep: Some(*keep) };
                        let s = sums(rows, *ts, &sc);
                        let mut rq = json!({"pins": {}, "scan": date, "path": path, "cell": {"share_log2": 8, "atten_log2": 1, "max_nodes": 4096}, "breakdown": true});
                        for (k, v) in extra.as_object().unwrap() {
                            rq[k.as_str()] = v.clone();
                        }
                        if !owners.is_null() {
                            rq["owners"] = owners.clone();
                            rq["owner_regions"] = json!(regions);
                        }
                        let answers: Vec<Value> = [gen.to_string(), format!("{gen}-l3"), format!("{gen}-p3")]
                            .iter()
                            .map(|t| {
                                let (st, b) = call(t, "/v1/view", rq.clone());
                                assert_eq!(st, 200, "{t} {rq}: {b}");
                                answer_of(&b)
                            })
                            .collect();
                        assert_eq!([&answers[1], &answers[2]], [&answers[0], &answers[0]], "{gen} {rq}: the shard layouts differ");
                        let a = &answers[0];
                        if a["total"]["bytes"] == json!(0) {
                            continue;
                        }
                        filtered.0 += 1;
                        filtered.1 += check(&a["tree"], path, &s, &None, &|_| 0, &format!("{gen} {rq}"));
                    }
                }
            }
        }
    }
    // Diffs under each lens and pool (each pair of consecutive scans, the regions of the folder's view): both sides of
    // every drawn node the rows' sums.
    let mut diffs = Vec::new();
    let mut diff_nodes = 0;
    for (gen, _, scans, rows) in &gens {
        for w in scans.windows(2) {
            let ((from, tf), (to, tt)) = (&w[0], &w[1]);
            for path in ["", "bk"] {
                for (name, owners, _) in scopes(gen).into_iter().filter(|s| !s.1.is_null() && s.2.is_none()) {
                    let regions = regions_for(&bands(gen), path);
                    let sc = Scope { sel: owners.as_object().map(|o| o.iter().next().map(|(k, v)| (k == "in", v.as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect())).unwrap()), cls: None, regions: &regions, keep: None };
                    let (sa, sb) = (sums(rows, *tf, &sc), sums(rows, *tt, &sc));
                    let rq = json!({"pins": {}, "from": from, "to": to, "path": path, "cell": {"share_log2": 8, "atten_log2": 1, "max_nodes": 4096}, "owners": owners, "owner_regions": regions});
                    let answers: Vec<Value> = [gen.to_string(), format!("{gen}-l3"), format!("{gen}-p3")]
                        .iter()
                        .map(|t| {
                            let (st, b) = call(t, "/v1/view", rq.clone());
                            assert_eq!(st, 200, "{t} {rq}: {b}");
                            answer_of(&b)
                        })
                        .collect();
                    assert_eq!([&answers[1], &answers[2]], [&answers[0], &answers[0]], "{gen} {rq}: the shard layouts differ");
                    let a = &answers[0];
                    diff_nodes += check_diff(&a["tree"], path, &sa, &sb, &format!("{gen} {name} {rq}"));
                    diffs.push(json!({"gen": gen, "from": from, "to": to, "path": path, "scope": name, "owners": owners, "regions": regions, "answer": a}));
                }
            }
        }
    }
    // Class-scoped series over `g11`: every path below, every scan, each layout; points against the rows.
    let (_, _, scans, rows) = &gens[1];
    let mut series = Vec::new();
    for path in ["", "bk", "bk/a", "bk/a/f2", "bk/m", "zz", "zz/g", "nonesuch"] {
        for cls in [vec![1u8], vec![2, 3], vec![4], vec![1, 2, 3]] {
            let rq = json!({"pins": {}, "path": path, "scans": scans.iter().map(|s| &s.0).collect::<Vec<_>>(), "classes": cls});
            let answers: Vec<Value> = ["g11", "g11-l3", "g11-p3"]
                .iter()
                .map(|t| {
                    let (st, b) = call(t, "/v1/series", rq.clone());
                    assert_eq!(st, 200, "{t} {rq}: {b}");
                    json!({"scans": b["scans"], "bytes": b["bytes"], "objects": b["objects"], "cl_objects": b["cl_objects"], "live": b["live"]})
                })
                .collect();
            assert_eq!([&answers[1], &answers[2]], [&answers[0], &answers[0]], "series {rq}: the shard layouts differ");
            let sc = Scope { sel: None, cls: Some(cls.clone()), regions: &[], keep: None };
            let all_sc = Scope { sel: None, cls: None, regions: &[], keep: None };
            let mut want = json!({"scans": scans.iter().map(|s| &s.0).collect::<Vec<_>>(), "bytes": [], "objects": [], "cl_objects": [], "live": []});
            for (_, ts) in scans.iter() {
                let s = sums(rows, *ts, &sc);
                let live = sums(rows, *ts, &all_sc).get(path).map_or(0, |a| a.x[1]);
                let a = s.get(path).cloned().unwrap_or_default();
                let cl: u64 = if path.is_empty() {
                    s.iter().filter(|(q, _)| !q.is_empty() && !q.contains('/')).map(|(_, a)| a.own.values().map(apportion).sum::<u64>()).sum()
                } else {
                    a.own.values().map(apportion).sum()
                };
                for (k, v) in [("bytes", a.x[0]), ("objects", a.x[1]), ("cl_objects", cl), ("live", live)] {
                    want[k].as_array_mut().unwrap().push(json!(v));
                }
            }
            assert_eq!(answers[0], want, "series {rq}");
            series.push(json!({"gen": "g11", "path": path, "classes": cls, "answer": answers[0]}));
        }
    }
    // …and over a filter's match roots (`paths`, a root absent from some scans, one never present): each root counted on
    // its own and the roots added, as the index reader reads one row per root (`readRootAgg`), the scope echoed.
    let scan_ids: Vec<&String> = scans.iter().map(|s| &s.0).collect();
    for paths in [vec!["bk/a", "zz/d"], vec!["bk/a/x", "bk/m/r", "zz/g"], vec!["bk/c", "nonesuch"]] {
        for cls in [vec![1u8], vec![2, 3], vec![4], vec![1, 2, 3]] {
            let rq = json!({"pins": {}, "path": "", "paths": paths, "scans": scan_ids, "classes": cls});
            let answers: Vec<Value> = ["g11", "g11-l3", "g11-p3"]
                .iter()
                .map(|t| {
                    let (st, b) = call(t, "/v1/series", rq.clone());
                    assert_eq!((st, &b["paths"]), (200, &json!(paths)), "{t} {rq}: {b}");
                    json!({"scans": b["scans"], "bytes": b["bytes"], "objects": b["objects"], "cl_objects": b["cl_objects"], "live": b["live"]})
                })
                .collect();
            assert_eq!([&answers[1], &answers[2]], [&answers[0], &answers[0]], "series {rq}: the shard layouts differ");
            let sc = Scope { sel: None, cls: Some(cls.clone()), regions: &[], keep: None };
            let all_sc = Scope { sel: None, cls: None, regions: &[], keep: None };
            let mut want = json!({"scans": scan_ids, "bytes": [], "objects": [], "cl_objects": [], "live": []});
            for (_, ts) in scans.iter() {
                let (s, all) = (sums(rows, *ts, &sc), sums(rows, *ts, &all_sc));
                let mut x = [0u64; 4];
                for p in &paths {
                    let a = s.get(*p).cloned().unwrap_or_default();
                    x[0] += a.x[0];
                    x[1] += a.x[1];
                    x[2] += a.own.values().map(apportion).sum::<u64>();
                    x[3] += all.get(*p).map_or(0, |a| a.x[1]);
                }
                for (k, v) in ["bytes", "objects", "cl_objects", "live"].into_iter().zip(x) {
                    want[k].as_array_mut().unwrap().push(json!(v));
                }
            }
            assert_eq!(answers[0], want, "series {rq}");
            series.push(json!({"gen": "g11", "path": "", "paths": paths, "classes": cls, "answer": answers[0]}));
        }
    }
    // Owner-scoped series (each lens and pool, and `g11`'s pool in a class scope) on both fixtures under their ledgers'
    // regions (a path's: its view's, `regions_for`; a filter's match roots': the root's), every scan, each layout: a
    // path's, a filter's match roots', and a name filter's in each pool (one holding on its folder, so the folder's
    // objects come too): points against the rows.
    let mut owner_series = Vec::new();
    let mut owner_points = 0;
    for (gen, _, scans, rows) in &gens {
        let ids: Vec<&String> = scans.iter().map(|s| &s.0).collect();
        let (paths, root_sets): (&[&str], &[&[&str]]) = match *gen {
            "g2" => (&["", "bk", "bk/flat", "bk/m", "bk/m/twin", "bk/w", "bk/flat/f00016", "nonesuch"], &[&["bk/m/twin", "bk/s"], &["bk/nest", "bk/w/d0003", "nonesuch"]]),
            _ => (&["", "bk", "bk/a", "bk/a/f2", "bk/m", "zz", "zz/g", "nonesuch"], &[&["bk/a", "zz/d"], &["bk/a/x", "bk/m/r", "zz/g"]]),
        };
        let filters: [(&str, Value, &dyn Fn(&str) -> bool); 2] = match *gen {
            "g2" => [
                ("", json!({"alts": [[{"kind": "sub", "text": "f"}]], "neg": []}), &|p: &str| has(p, "f")),
                ("bk/flat", json!({"alts": [[{"kind": "sub", "text": "flat"}]], "neg": [{"kind": "sub", "text": "f0001"}]}), &|p: &str| has(p, "flat") && !has(p, "f0001")),
            ],
            _ => [
                ("", json!({"alts": [[{"kind": "sub", "text": "f"}]], "neg": []}), &|p: &str| has(p, "f")),
                ("zz", json!({"alts": [[{"kind": "sub", "text": "e"}]], "neg": []}), &|p: &str| has(p, "e")),
            ],
        };
        let sel_of = |o: &Value| o.as_object().map(|o| o.iter().next().map(|(k, v)| (k == "in", v.as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect())).unwrap());
        let mut cases: Vec<(String, Value, Option<Vec<u8>>, Value, Value)> = Vec::new();
        for (name, owners, cls) in scopes(gen).into_iter().filter(|s| !s.1.is_null()) {
            for path in paths {
                cases.push((name.to_string(), owners.clone(), cls.clone(), json!({"path": path}), json!(regions_for(&bands(gen), path))));
            }
            for roots in root_sets {
                cases.push((name.to_string(), owners.clone(), cls.clone(), json!({"path": "", "paths": roots}), json!(regions_for(&bands(gen), ""))));
            }
            if cls.is_none() && !name.starts_with("lens:") {
                for (path, q, _) in &filters {
                    cases.push((name.to_string(), owners.clone(), None, json!({"path": path, "q": q}), json!(regions_for(&bands(gen), path))));
                }
            }
        }
        for (name, owners, cls, at, regions) in cases {
            let mut rq = json!({"pins": {}, "scans": ids, "owners": owners, "owner_regions": regions});
            for (k, v) in at.as_object().unwrap() {
                rq[k.as_str()] = v.clone();
            }
            if let Some(c) = &cls {
                rq["classes"] = json!(c);
            }
            let keys = ["scans", "bytes", "objects", "cl_objects", "live", "folder_objects"];
            let answers: Vec<Value> = [gen.to_string(), format!("{gen}-l3"), format!("{gen}-p3")]
                .iter()
                .map(|t| {
                    let (st, b) = call(t, "/v1/series", rq.clone());
                    assert_eq!((st, &b["owners"]), (200, &owners), "{t} {rq}: {b}");
                    let mut a = json!({});
                    for k in keys.into_iter().filter(|k| !b[*k].is_null()) {
                        a[k] = b[k].clone();
                    }
                    a
                })
                .collect();
            assert_eq!([&answers[1], &answers[2]], [&answers[0], &answers[0]], "series {rq}: the shard layouts differ");
            let q = at.get("q");
            let keep = q.map(|q| filters.iter().find(|f| &f.1 == q).unwrap().2);
            let regions: Vec<Value> = regions.as_array().unwrap().clone();
            let sc = Scope { sel: sel_of(&owners), cls: cls.clone(), regions: &regions, keep };
            let live_sc = Scope { sel: None, cls: None, regions: &[], keep };
            let all_sc = Scope { sel: None, cls: None, regions: &[], keep: None };
            let path = at["path"].as_str().unwrap();
            let groups: Vec<&str> = at.get("paths").map_or(vec![path], |p| p.as_array().unwrap().iter().map(|x| x.as_str().unwrap()).collect());
            let mut want = json!({"scans": ids, "bytes": [], "objects": [], "live": []});
            if cls.is_some() {
                want["cl_objects"] = json!([]);
            }
            let folder = q.is_some() && keep.unwrap()(path);
            if folder {
                want["folder_objects"] = json!([]);
            }
            for (_, ts) in scans.iter() {
                let (s, live, all) = (sums(rows, *ts, &sc), sums(rows, *ts, &live_sc), sums(rows, *ts, &all_sc));
                let mut x = [0u64; 4];
                for g in &groups {
                    let a = s.get(*g).cloned().unwrap_or_default();
                    x[0] += a.x[0];
                    x[1] += a.x[1];
                    x[2] += if g.is_empty() {
                        s.iter().filter(|(p, _)| !p.is_empty() && !p.contains('/')).map(|(_, a)| a.own.values().map(apportion).sum::<u64>()).sum()
                    } else {
                        a.own.values().map(apportion).sum::<u64>()
                    };
                    x[3] += live.get(*g).map_or(0, |a| a.x[1]);
                }
                for (k, v) in [("bytes", x[0]), ("objects", x[1]), ("live", x[3])] {
                    want[k].as_array_mut().unwrap().push(json!(v));
                }
                if cls.is_some() {
                    want["cl_objects"].as_array_mut().unwrap().push(json!(x[2]));
                }
                if folder {
                    want["folder_objects"].as_array_mut().unwrap().push(json!(all.get(path).map_or(0, |a| a.x[1])));
                }
            }
            assert_eq!(answers[0], want, "series {rq}");
            owner_points += ids.len();
            let mut c = json!({"gen": gen, "scope": name, "owners": owners, "regions": regions, "classes": cls, "answer": answers[0]});
            for (k, v) in at.as_object().unwrap() {
                c[k.as_str()] = v.clone();
            }
            owner_series.push(c);
        }
    }
    // `owner_regions` without an owner scope, and an owner scope split by top-level child: refused.
    for rq in [json!({"pins": {}, "path": "", "owner_regions": [{"prefix": "bk", "owner": "bob"}]}), json!({"pins": {}, "path": "", "roots": true, "owners": {"not_in": [""]}})] {
        let (st, b) = call("g11", "/v1/series", rq.clone());
        assert_eq!((st, &b["error"]), (400, &json!("bad-request")), "{rq}: {b}");
    }
    // A class scope the index reader doesn't take: under a name filter (its class-scoped series is its match roots'), or
    // split by top-level child.
    for extra in [json!({"q": {"alts": [[{"kind": "sub", "text": "f"}]], "neg": []}}), json!({"roots": true})] {
        let mut rq = json!({"pins": {}, "path": "", "scans": scan_ids, "classes": [1]});
        for (k, v) in extra.as_object().unwrap() {
            rq[k] = v.clone();
        }
        let (st, b) = call("g11", "/v1/series", rq.clone());
        assert_eq!((st, &b["error"]), (400, &json!("bad-request")), "{rq}: {b}");
    }
    // The pins are of cloud's fixtures (class columns `c2`..`c4`). A branch whose fixtures carry its own classes (hf:
    // `private_bytes`, `git_bytes`) has every answer above held to its store's rows, and none to the pins.
    if let Some(gen) = cases.iter().map(|c| c.0).find(|g| class_names(&fixtures().join(g)) != ["c2", "c3", "c4"]) {
        eprintln!("{gen}: class columns {:?}, not cloud's (`c2`..`c4`): the pinned answers and counts are of cloud's, unchecked here", class_names(&fixtures().join(gen)));
        return;
    }
    let text = format!(
        "{{\"cases\": [\n{}\n],\n\"diffs\": [\n{}\n],\n\"series\": [\n{}\n],\n\"owner_series\": [\n{}\n]}}\n",
        golden.iter().map(|c| c.to_string()).collect::<Vec<_>>().join(",\n"),
        diffs.iter().map(|c| c.to_string()).collect::<Vec<_>>().join(",\n"),
        series.iter().map(|c| c.to_string()).collect::<Vec<_>>().join(",\n"),
        owner_series.iter().map(|c| c.to_string()).collect::<Vec<_>>().join(",\n")
    );
    if std::env::var("VM_OWNERS_GOLDEN").as_deref() == Ok("write") {
        std::fs::create_dir_all(golden_path().parent().unwrap()).unwrap();
        std::fs::write(golden_path(), &text).unwrap();
    }
    let pinned: Option<Value> = std::fs::read_to_string(golden_path()).ok().map(|t| serde_json::from_str(&t).unwrap());
    // The views holding bytes and the nodes checked in them (each folder and every drawn node; `(other)`s aside), the
    // filtered views and theirs, the diffs and theirs, the class-scoped series, the owner-scoped series and their points;
    // the pinned answers.
    assert_eq!(
        (checked, filtered, (diffs.len(), diff_nodes), series.len(), (owner_series.len(), owner_points)),
        ((314, 1743), (94, 568), (48, 423), 44, (142, 426))
    );
    assert_eq!(pinned, Some(json!({"cases": golden, "diffs": diffs, "series": series, "owner_series": owner_series})), "{}: this tree's:\n{text}", golden_path().display());
}
