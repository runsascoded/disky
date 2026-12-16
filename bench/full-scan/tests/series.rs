//! `vmd`'s size-over-time series (`POST /v1/series`, specs/vm-mode.md §4.5) end to end: a store written as a
//! generation's `path` sort, loaded, packed, served whole, at 4 logical shards and cut into physical shard packs at every
//! row and at three places, every answer signed and checked against the sums over the store's object rows.
//!
//! Under a name filter (`q`) and for a filter's match roots (`paths`): a hand-made store (anchors, path terms, AND, OR,
//! NOT, negatives alone, a `$` that is a character, a path that is an object then a directory) over the same layouts,
//! each answer the brute force's (the query on every object's full path); and the repo's interval-store fixtures `g2`
//! and `g7` (`vmFilter.test.ts`'s queries, the folders it asks, and the name summary's literals at the root by bucket)
//! over one pack, 3 logical and 3 physical shards, equal and the brute force's, pinned in
//! `site/functions/_lib/fixtures/vm-series/answers.json`, which the site's `vmSeries.test.ts` holds the index reader's
//! filtered series and name summary to. `VM_SERIES_GOLDEN=write` rewrites it; when it differs, each case's line is
//! printed (`VM_SERIES_GOLDEN <line>`) before the test fails.

mod common;

use std::collections::BTreeMap;
use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use arrow_array::{ArrayRef, Int32Array, Int64Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema};
use full_scan::classes::{self, ClassCols};
use full_scan::load::load;
use full_scan::serve::{now, request_string, sign, Conf, Loaded, Server, TenantState};
use full_scan::slim::SlimIndex;
use full_scan::store::{self, OPEN};
use full_scan::util::{ints, Strs};
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
use parquet::arrow::ArrowWriter;
use serde_json::{json, Value};

/// A fresh scratch dir under cargo's per-target tmp.
fn scratch(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join("series").join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

const SCANS: [(&str, i64); 3] = [("s1", 100), ("s2", 200), ("s3", 300)];

struct Row {
    depth: i32,
    path: &'static str,
    vf: i64,
    vt: i64,
    kind: &'static str,
    size: i64,
    n_files: i64,
}

/// Three scans. `a/y` changes size at `s2`, `a/z` lives at `s2` only, `b` (with `b/w`) arrives at `s3`, `c` is a
/// top-level object, and `e` is an object at `s1`, then a directory holding `e/f`.
fn rows() -> Vec<Row> {
    let r = |depth, path, vf, vt, kind, size, n_files| Row { depth, path, vf, vt, kind, size, n_files };
    vec![
        r(1, "a", 100, 200, "dir", 151, 3),
        r(1, "a", 200, 300, "dir", 181, 4),
        r(1, "a", 300, OPEN, "dir", 171, 3),
        r(1, "b", 300, OPEN, "dir", 20, 1),
        r(1, "c", 100, OPEN, "file", 5, 1),
        r(1, "e", 100, 200, "file", 7, 1),
        r(1, "e", 200, OPEN, "dir", 3, 1),
        r(2, "a/d", 100, OPEN, "dir", 1, 1),
        r(2, "a/x", 100, OPEN, "file", 100, 1),
        r(2, "a/y", 100, 200, "file", 50, 1),
        r(2, "a/y", 200, OPEN, "file", 70, 1),
        r(2, "a/z", 200, 300, "file", 10, 1),
        r(2, "b/w", 300, OPEN, "file", 20, 1),
        r(2, "e/f", 200, OPEN, "file", 3, 1),
        r(3, "a/d/q", 100, OPEN, "file", 1, 1),
    ]
}

/// A generation dir: `scans.json` and its base `served/path.parquet` (no class columns).
fn generation(dir: &Path) -> PathBuf {
    std::fs::create_dir_all(dir.join("served")).unwrap();
    let scans: Vec<Value> = SCANS.iter().map(|(id, ts)| json!({"id": id, "ts": ts})).collect();
    std::fs::write(dir.join("scans.json"), json!({ "scans": scans }).to_string()).unwrap();
    let rows = rows();
    let i64s = |f: &dyn Fn(&Row) -> i64| -> ArrayRef { Arc::new(Int64Array::from(rows.iter().map(f).collect::<Vec<_>>())) };
    let fields = vec![
        Field::new("depth", DataType::Int32, false),
        Field::new("path", DataType::Utf8, false),
        Field::new("vf", DataType::Int64, false),
        Field::new("vt", DataType::Int64, false),
        Field::new("kind", DataType::Utf8, false),
        Field::new("size", DataType::Int64, false),
        Field::new("n_files", DataType::Int64, false),
        Field::new("wb", DataType::Int64, false),
        Field::new("us", DataType::Utf8, false),
    ];
    let cols: Vec<ArrayRef> = vec![
        Arc::new(Int32Array::from(rows.iter().map(|r| r.depth).collect::<Vec<_>>())),
        Arc::new(StringArray::from(rows.iter().map(|r| r.path).collect::<Vec<_>>())),
        i64s(&|r: &Row| r.vf),
        i64s(&|r: &Row| r.vt),
        Arc::new(StringArray::from(rows.iter().map(|r| r.kind).collect::<Vec<_>>())),
        i64s(&|r: &Row| r.size),
        i64s(&|r: &Row| r.n_files),
        i64s(&|_: &Row| 0),
        Arc::new(StringArray::from(vec![""; rows.len()])),
    ];
    let batch = RecordBatch::try_new(Arc::new(Schema::new(fields)), cols).unwrap();
    let mut w = ArrowWriter::try_new(File::create(dir.join("served/path.parquet")).unwrap(), batch.schema(), None).unwrap();
    w.write(&batch).unwrap();
    w.close().unwrap();
    dir.to_path_buf()
}

/// The oracle: `path`'s bytes and objects at scan `ts`, summed over the store's object rows at or under it.
fn oracle(path: &str, ts: i64) -> (u64, u64) {
    let under = |p: &str| path.is_empty() || p == path || p.strip_prefix(path).is_some_and(|r| r.starts_with('/'));
    let live: Vec<Row> = rows().into_iter().filter(|r| r.kind == "file" && under(r.path) && r.vf <= ts && ts < r.vt).collect();
    (live.iter().map(|r| r.size as u64).sum(), live.len() as u64)
}

#[test]
fn vmd_series() {
    let d = scratch("vmd");
    let gen = generation(&d.join("gen"));
    let ix = SlimIndex::from_index(&load(&store::open(&gen).unwrap(), None).unwrap()).unwrap();
    let whole = d.join("whole.fsb");
    ix.write(&whole).unwrap();
    // Physical shard packs: cut at every row (each path's versions, `e`'s own version and its subtree, split somewhere),
    // and in three.
    let n = ix.n_o();
    assert_eq!(n, 9);
    let mut cuts: Vec<Vec<usize>> = (1..n).map(|k| vec![0, k, n]).collect();
    cuts.push(vec![0, 3, 7, n]);
    let mut tenants = vec![
        json!({"name": "whole", "pack": whole, "key_env": "VMD_KEY_SERIES_TEST", "prefault": false}),
        json!({"name": "logical", "pack": whole, "shards": 4, "key_env": "VMD_KEY_SERIES_TEST", "prefault": false}),
    ];
    for (c, cut) in cuts.iter().enumerate() {
        let of = cut.len() as u64 - 1;
        let packs: Vec<PathBuf> = cut
            .windows(2)
            .enumerate()
            .map(|(i, w)| {
                let p = d.join(format!("cut{c}-{i}.fsb"));
                ix.slice(w[0], w[1], i as u64, of).unwrap().write(&p).unwrap();
                p
            })
            .collect();
        tenants.push(json!({"name": format!("cut{c}"), "packs": packs, "key_env": "VMD_KEY_SERIES_TEST", "prefault": false}));
    }
    let conf = d.join("vmd.json");
    std::fs::write(&conf, json!({"threads": 2, "tenants": tenants}).to_string()).unwrap();
    std::env::set_var("VMD_KEY_SERIES_TEST", "k");
    let srv = Server::new(conf.clone()).unwrap();
    let names: Vec<String> = Conf::read(&conf).unwrap().tenants.iter().map(|t| t.name.clone()).collect();
    for t in Conf::read(&conf).unwrap().tenants {
        let l = Loaded::open(&t, 2).unwrap();
        srv.tenants.write().unwrap().insert(t.name.clone(), TenantState { current: Some(Arc::new(l)), ..Default::default() });
    }
    let call = |tenant: &str, body: Value| -> (u16, Value) {
        let body = body.to_string().into_bytes();
        let ts = now().to_string();
        let sig = sign(b"k", &request_string("POST", "/v1/series", tenant, &ts, &body));
        let (r, key) = srv.handle("POST", "/v1/series", Some(tenant), Some(ts.as_str()), Some(sig.as_str()), &body);
        assert_eq!(key, Some(b"k".to_vec()), "the reply is signed with the tenant's key");
        (r.status, r.body)
    };
    // Every tenant's answer, the same with its tenant and timing set aside: that one.
    let ask = |body: Value| -> (u16, Value) {
        let all: Vec<(u16, Value)> = names
            .iter()
            .map(|t| {
                let (s, mut b) = call(t.as_str(), body.clone());
                if s == 200 {
                    assert_eq!(b["tenant"], json!(t));
                    let o = b.as_object_mut().unwrap();
                    o.remove("tenant");
                    o.remove("timing");
                }
                (s, b)
            })
            .collect();
        for (t, a) in names.iter().zip(&all) {
            assert_eq!(a, &all[0], "tenant {t}, {body}");
        }
        all[0].clone()
    };
    let pins = json!({"gen": "", "manifest": ""});
    let ok = |path: &str, scans: &[&str], bytes: &[u64], objects: &[u64]| {
        (200u16, json!({"v": 1, "pins": pins, "path": path, "scans": scans, "bytes": bytes, "objects": objects}))
    };
    let all = ["s1", "s2", "s3"];

    // Each path's series is the oracle's sums, at every scan.
    for path in ["", "a", "a/d", "a/d/q", "a/x", "a/y", "a/z", "b", "b/w", "c", "e", "e/f", "nope", "a/nope", "a/x/nope"] {
        let (bytes, objects): (Vec<u64>, Vec<u64>) = SCANS.iter().map(|&(_, ts)| oracle(path, ts)).unzip();
        assert_eq!(ask(json!({"pins": {}, "path": path})), ok(path, &all, &bytes, &objects), "{path:?}");
    }
    // The same, spelled out: `a/y`'s two versions, `a/z` at `s2` only, `b` from `s3`, `e` an object then a directory.
    assert_eq!(ask(json!({"pins": {}, "path": "a/y"})), ok("a/y", &all, &[50, 70, 70], &[1, 1, 1]));
    assert_eq!(ask(json!({"pins": {}, "path": "a/z"})), ok("a/z", &all, &[0, 10, 0], &[0, 1, 0]));
    assert_eq!(ask(json!({"pins": {}, "path": "b"})), ok("b", &all, &[0, 0, 20], &[0, 0, 1]));
    assert_eq!(ask(json!({"pins": {}, "path": "e"})), ok("e", &all, &[7, 3, 3], &[1, 1, 1]));
    // The asked scans, in the asked order; a trailing `/` is the path's.
    assert_eq!(ask(json!({"pins": {}, "path": "a/", "scans": ["s3", "s1"]})), ok("a", &["s3", "s1"], &[171, 151], &[3, 3]));
    assert_eq!(ask(json!({"pins": {}, "path": "", "scans": []})), ok("", &[], &[], &[]));

    // `roots`: each top-level child's series beside the root's, by name; a child with no object at any asked scan
    // (`b`, at `s1`) is left out.
    let root = |name: &str, bytes: &[u64], objects: &[u64]| json!({"name": name, "bytes": bytes, "objects": objects});
    let (s, b) = ok("", &all, &[163, 189, 199], &[5, 6, 6]);
    let mut want = b.clone();
    want["roots"] = json!([root("a", &[151, 181, 171], &[3, 4, 3]), root("b", &[0, 0, 20], &[0, 0, 1]), root("c", &[5, 5, 5], &[1, 1, 1]), root("e", &[7, 3, 3], &[1, 1, 1])]);
    assert_eq!(ask(json!({"pins": {}, "path": "", "roots": true})), (s, want));
    let (s, mut want) = ok("", &["s1"], &[163], &[5]);
    want["roots"] = json!([root("a", &[151], &[3]), root("c", &[5], &[1]), root("e", &[7], &[1])]);
    assert_eq!(ask(json!({"pins": {}, "path": "", "roots": true, "scans": ["s1"]})), (s, want));

    // What the pass read and how the tenant is split.
    let timing = |tenant: &str| {
        let (_, b) = call(tenant, json!({"pins": {}, "path": "a", "roots": false}));
        (b["timing"]["rows"].clone(), b["timing"]["shards"].clone())
    };
    assert_eq!([timing("whole"), timing("logical"), timing("cut8")], [(json!(5), json!(1)), (json!(5), json!(4)), (json!(5), json!(3))]);

    // Refusals: `roots` below the root, an unknown scan, other pins (naming the loaded ones), a passed deadline.
    let bad = |m: &str| (400u16, json!({"error": "bad-request", "message": m}));
    assert_eq!(ask(json!({"pins": {}, "path": "a", "roots": true})), bad("`roots` is the store root's (`path` \"\"), not \"a\"'s"));
    assert_eq!(ask(json!({"pins": {}, "path": "a", "scans": ["s1", "s9"]})), bad("no scan s9"));
    assert_eq!(
        ask(json!({"pins": {"gen": "g2", "manifest": "m.json"}, "path": "a"})),
        (409, json!({"error": "pins", "message": "the loaded pack's pins differ", "have": pins}))
    );
    let (s, b) = call("whole", json!({"pins": {}, "path": "", "deadline_ms": 0}));
    assert_eq!((s, b["error"].clone()), (504, json!("deadline")));
}

// --- under a name filter (`q`) and for a filter's match roots (`paths`) ---------------------------------------------

const KEY_ENV: &str = "VMD_KEY_SERIES_TEST";

/// A generation of `scans` from object versions `(path, vf, vt, size)`, with a directory row for every folder above them
/// spanning its objects' versions (the loader's structure; a slim pack's sums are its objects').
fn generation_of(dir: &Path, scans: &[(&str, i64)], objects: &[(&str, i64, i64, i64)]) -> PathBuf {
    std::fs::create_dir_all(dir.join("served")).unwrap();
    let ss: Vec<Value> = scans.iter().map(|(id, ts)| json!({"id": id, "ts": ts})).collect();
    std::fs::write(dir.join("scans.json"), json!({ "scans": ss }).to_string()).unwrap();
    type R<'a> = (i32, String, i64, i64, &'a str, i64, i64);
    let mut rows: Vec<R> = Vec::new();
    let mut dirs: BTreeMap<String, (i64, i64)> = BTreeMap::new();
    for &(p, vf, vt, size) in objects {
        let segs: Vec<&str> = p.split('/').collect();
        rows.push((segs.len() as i32, p.to_string(), vf, vt, "file", size, 1));
        for k in 1..segs.len() {
            let d = dirs.entry(segs[..k].join("/")).or_insert((vf, vt));
            *d = (d.0.min(vf), d.1.max(vt));
        }
    }
    for (d, (vf, vt)) in dirs {
        rows.push((d.split('/').count() as i32, d, vf, vt, "dir", 0, 0));
    }
    rows.sort_by(|x, y| (x.0, &x.1, x.2).cmp(&(y.0, &y.1, y.2)));
    let i64s = |f: &dyn Fn(&R) -> i64| -> ArrayRef { Arc::new(Int64Array::from(rows.iter().map(f).collect::<Vec<_>>())) };
    let fields = vec![
        Field::new("depth", DataType::Int32, false),
        Field::new("path", DataType::Utf8, false),
        Field::new("vf", DataType::Int64, false),
        Field::new("vt", DataType::Int64, false),
        Field::new("kind", DataType::Utf8, false),
        Field::new("size", DataType::Int64, false),
        Field::new("n_files", DataType::Int64, false),
        Field::new("wb", DataType::Int64, false),
        Field::new("us", DataType::Utf8, false),
    ];
    let cols: Vec<ArrayRef> = vec![
        Arc::new(Int32Array::from(rows.iter().map(|r| r.0).collect::<Vec<_>>())),
        Arc::new(StringArray::from(rows.iter().map(|r| r.1.as_str()).collect::<Vec<_>>())),
        i64s(&|r| r.2),
        i64s(&|r| r.3),
        Arc::new(StringArray::from(rows.iter().map(|r| r.4).collect::<Vec<_>>())),
        i64s(&|r| r.5),
        i64s(&|r| r.6),
        i64s(&|_| 0),
        Arc::new(StringArray::from(vec![""; rows.len()])),
    ];
    let batch = RecordBatch::try_new(Arc::new(Schema::new(fields)), cols).unwrap();
    let mut w = ArrowWriter::try_new(File::create(dir.join("served/path.parquet")).unwrap(), batch.schema(), None).unwrap();
    w.write(&batch).unwrap();
    w.close().unwrap();
    dir.to_path_buf()
}

/// `gen`'s class columns, numbered from 2 (as `filter.rs`'s: no case asks for a class).
fn fixture_classes(gen: &Path) -> ClassCols {
    let f = File::open(gen.join("served/path.parquet")).unwrap();
    let names: Vec<String> = ParquetRecordBatchReaderBuilder::try_new(f).unwrap().schema().fields().iter().map(|f| f.name().clone()).collect();
    classes::region(&names).unwrap().into_iter().enumerate().map(|(i, c)| (i as u8 + 2, c)).collect()
}

/// `gen` served under `name`: one pack, 3 logical shards (`-l3`), and physical shard packs cut at each of `cuts(rows)`
/// (each a list of row bounds; `-c<i>`).
fn tenants(gen: &Path, d: &Path, name: &str, cuts: &dyn Fn(usize) -> Vec<Vec<usize>>) -> Vec<Value> {
    let idx = load(&store::open(gen).unwrap(), Some(fixture_classes(gen).as_slice())).unwrap();
    let ix = SlimIndex::from_index(&idx).unwrap();
    let whole = d.join(format!("{name}.fsb"));
    ix.write(&whole).unwrap();
    let mut out = vec![
        json!({"name": name, "pack": whole, "key_env": KEY_ENV, "prefault": false}),
        json!({"name": format!("{name}-l3"), "pack": whole, "shards": 3, "key_env": KEY_ENV, "prefault": false}),
    ];
    for (c, cut) in cuts(ix.n_o()).iter().enumerate() {
        let of = cut.len() as u64 - 1;
        let packs: Vec<PathBuf> = cut
            .windows(2)
            .enumerate()
            .map(|(i, w)| {
                let p = d.join(format!("{name}-c{c}-{i}.fsb"));
                ix.slice(w[0], w[1], i as u64, of).unwrap().write(&p).unwrap();
                p
            })
            .collect();
        out.push(json!({"name": format!("{name}-c{c}"), "packs": packs, "key_env": KEY_ENV, "prefault": false}));
    }
    out
}

/// A `vmd` serving `tenants`, and an asker of every tenant named `prefix` or `prefix-…` (each layout of one store): the
/// answer (status, body without its tenant and timing), the same from each.
fn server(dir: &Path, tenants: Vec<Value>) -> impl Fn(&str, Value) -> (u16, Value) {
    let conf = dir.join("vmd.json");
    std::fs::write(&conf, json!({"threads": 2, "tenants": tenants}).to_string()).unwrap();
    std::env::set_var(KEY_ENV, "k");
    let srv = Server::new(conf.clone()).unwrap();
    let names: Vec<String> = Conf::read(&conf).unwrap().tenants.iter().map(|t| t.name.clone()).collect();
    for t in Conf::read(&conf).unwrap().tenants {
        let l = Loaded::open(&t, 2).unwrap();
        srv.tenants.write().unwrap().insert(t.name.clone(), TenantState { current: Some(Arc::new(l)), ..Default::default() });
    }
    move |prefix: &str, body: Value| {
        let all: Vec<(String, u16, Value)> = names
            .iter()
            .filter(|t| t.as_str() == prefix || t.starts_with(&format!("{prefix}-")))
            .map(|t| {
                let b = body.to_string().into_bytes();
                let ts = now().to_string();
                let sig = sign(b"k", &request_string("POST", "/v1/series", t, &ts, &b));
                let (r, _) = srv.handle("POST", "/v1/series", Some(t.as_str()), Some(ts.as_str()), Some(sig.as_str()), &b);
                let mut v = r.body;
                if r.status == 200 {
                    let o = v.as_object_mut().unwrap();
                    o.remove("tenant");
                    o.remove("timing");
                }
                (t.clone(), r.status, v)
            })
            .collect();
        assert!(all.len() > 1, "{prefix}: one tenant");
        for (t, s, v) in &all {
            assert_eq!((s, v), (&all[0].1, &all[0].2), "tenant {t} against {}, {body}", all[0].0);
        }
        (all[0].1, all[0].2.clone())
    }
}

fn sub(text: &str) -> Value {
    json!({"kind": "sub", "text": text})
}

/// A matcher anchored to a segment's start / end.
fn anchored(text: &str, start: bool, end: bool) -> Value {
    let mut v = sub(text);
    if start {
        v["start"] = json!(true);
    }
    if end {
        v["end"] = json!(true);
    }
    v
}

/// `(OR of ANDs) AND NOT (any of …)`, as the Worker's `QueryAst`.
fn ast(alts: Vec<Vec<Value>>, neg: Vec<Value>) -> Value {
    json!({"alts": alts, "neg": neg})
}

/// Whether a matcher holds on a lowercase path: anywhere (a `/` in it spanning segments), or anchored to a segment's
/// start / end; a `^` or `$` in its text is the character. The root (`""`) has no segment.
fn holds(m: &Value, lp: &str) -> bool {
    let hay = format!("/{lp}/");
    let start = if m["start"] == json!(true) { "/" } else { "" };
    let end = if m["end"] == json!(true) { "/" } else { "" };
    !lp.is_empty() && hay.contains(&format!("{start}{}{end}", m["text"].as_str().unwrap().to_lowercase()))
}

/// The query's positive part and the whole query on a lowercase path.
fn query_on(q: &Value, lp: &str) -> (bool, bool) {
    let pos = q["alts"].as_array().unwrap().iter().any(|g| g.as_array().unwrap().iter().all(|m| holds(m, lp)));
    let neg = q["neg"].as_array().unwrap().iter().any(|m| holds(m, lp));
    (pos, pos && !neg)
}

type Objs = [(String, i64, i64, u64)];

/// The brute force's series: per stamp, the bytes and objects of the object versions under `path` (or under each of
/// `paths`, counted per path) live then, those `q` holds on (on its full path) where given; and where `q` holds on the
/// folder itself, its objects whatever `q` (`folder_objects`).
fn brute(objs: &Objs, stamps: &[i64], path: &str, q: Option<&Value>, paths: Option<&[&str]>) -> Value {
    let under = |p: &str, f: &str| f.is_empty() || p == f || p.starts_with(&format!("{f}/"));
    let folders: Vec<&str> = paths.map_or(vec![path], |ps| ps.to_vec());
    let at = |keep: &dyn Fn(&str) -> bool| -> (Vec<u64>, Vec<u64>) {
        stamps
            .iter()
            .map(|&ts| {
                let mut s = (0u64, 0u64);
                for f in &folders {
                    for (p, vf, vt, size) in objs {
                        if *vf <= ts && ts < *vt && under(p, f) && keep(p) {
                            s = (s.0 + size, s.1 + 1);
                        }
                    }
                }
                s
            })
            .unzip()
    };
    let (bytes, objects) = at(&|p| q.is_none_or(|q| query_on(q, &p.to_lowercase()).1));
    let mut v = json!({"bytes": bytes, "objects": objects});
    if let Some(q) = q {
        if query_on(q, &path.to_lowercase()) == (true, true) {
            v["folder_objects"] = json!(at(&|_| true).1);
        }
    }
    v
}

/// The brute force's roots under `q`: each top-level name holding a version `q` holds on at any stamp, its series.
fn brute_roots(objs: &Objs, stamps: &[i64], q: &Value) -> Value {
    let mut names: Vec<&str> = objs.iter().map(|o| o.0.split('/').next().unwrap()).collect();
    names.sort();
    names.dedup();
    let roots: Vec<Value> = names
        .into_iter()
        .filter_map(|n| {
            let b = brute(objs, stamps, n, Some(q), None);
            b["objects"].as_array().unwrap().iter().any(|x| x.as_u64() != Some(0)).then(|| json!({"name": n, "bytes": b["bytes"], "objects": b["objects"]}))
        })
        .collect();
    json!(roots)
}

#[test]
fn filtered_series() {
    let d = scratch("filtered");
    let objects: Vec<(&str, i64, i64, i64)> = vec![
        ("bk/ckpt/a.bin", 100, OPEN, 100),
        ("bk/ckpt/tmp/x.bin", 100, OPEN, 50),
        ("bk/ckpt/tmp/y.bin", 100, 200, 30),
        ("bk/cost$/a$", 200, OPEN, 9),
        ("bk/data/x.parquet", 100, OPEN, 1000),
        ("bk/e", 100, 200, 7),
        ("bk/e/f", 200, OPEN, 3),
        ("bk/old-ckpt/f", 100, 200, 60),
        ("bk/only/ckpt/tmp/k", 100, OPEN, 20),
        ("bk/runs/r1/ckpt-1.pt", 100, OPEN, 400),
        ("bk/runs/r1/ckpt-2.pt", 200, OPEN, 300),
        ("bk/runs/r1/log.txt", 100, OPEN, 10),
        ("bk/runs/r2/ckpt/z.bin", 100, 300, 200),
        ("bk/tmp/ckpt/q.bin", 100, OPEN, 70),
        ("bk/tmp/w.bin", 100, OPEN, 5),
        ("bk2/ckpt", 100, OPEN, 3),
        ("bk2/x$y/z", 100, 200, 4),
    ];
    let gen = generation_of(&d.join("gen"), &SCANS, &objects);
    // Physical shard packs cut at every row (a path's versions, `bk/e`'s own version and its subtree, split everywhere),
    // and in three.
    let cuts = |n: usize| -> Vec<Vec<usize>> {
        let mut c: Vec<Vec<usize>> = (1..n).map(|k| vec![0, k, n]).collect();
        c.push(vec![0, n / 3, 2 * n / 3, n]);
        c
    };
    let ask = server(&d, tenants(&gen, &d, "t", &cuts));
    let objs: Vec<(String, i64, i64, u64)> = objects.iter().map(|&(p, vf, vt, s)| (p.to_string(), vf, vt, s as u64)).collect();
    let stamps: Vec<i64> = SCANS.iter().map(|s| s.1).collect();
    // The answer to request `rq` (its path, and its `q` or `paths` echoed) with the sums `b`.
    let want = |rq: &Value, b: Value| {
        let mut v = json!({"v": 1, "pins": {"gen": "", "manifest": ""}, "path": rq["path"], "scans": ["s1", "s2", "s3"]});
        for k in ["q", "paths"] {
            if !rq[k].is_null() {
                v[k] = rq[k].clone();
            }
        }
        for (k, x) in b.as_object().unwrap() {
            v[k.as_str()] = x.clone();
        }
        (200u16, v)
    };
    let queries: Vec<(&str, Value)> = vec![
        ("ckpt", ast(vec![vec![sub("ckpt")]], vec![])),
        ("^ckpt$", ast(vec![vec![anchored("ckpt", true, true)]], vec![])),
        (".pt$", ast(vec![vec![anchored(".pt", false, true)]], vec![])),
        ("r2/ckpt", ast(vec![vec![sub("r2/ckpt")]], vec![])),
        ("^tmp/ck", ast(vec![vec![anchored("tmp/ck", true, false)]], vec![])),
        ("ckpt tmp", ast(vec![vec![sub("ckpt"), sub("tmp")]], vec![])),
        ("data|r1", ast(vec![vec![sub("data")], vec![sub("r1")]], vec![])),
        ("ckpt -tmp", ast(vec![vec![sub("ckpt")]], vec![sub("tmp")])),
        ("-tmp", ast(vec![vec![]], vec![sub("tmp")])),
        ("$", ast(vec![vec![sub("$")]], vec![])),
        ("\"a$\"", ast(vec![vec![sub("a$")]], vec![])),
        ("e", ast(vec![vec![sub("e")]], vec![])),
    ];
    let paths = ["", "bk", "bk/ckpt", "bk/runs/r1", "bk/runs/r1/ckpt-1.pt", "bk/tmp", "bk/e", "bk2", "nope"];
    let mut folder_roots = 0;
    for (text, q) in &queries {
        for path in paths {
            let b = brute(&objs, &stamps, path, Some(q), None);
            folder_roots += b.get("folder_objects").is_some() as usize;
            assert_eq!(ask("t", json!({"pins": {}, "path": path, "q": q})), want(&json!({"path": path, "q": q}), b), "{text} at {path:?}");
        }
        // Each bucket's, beside the root's.
        let mut b = brute(&objs, &stamps, "", Some(q), None);
        b["roots"] = brute_roots(&objs, &stamps, q);
        assert_eq!(ask("t", json!({"pins": {}, "path": "", "q": q, "roots": true})), want(&json!({"path": "", "q": q}), b), "{text} by bucket");
    }
    // Queries holding on their folder: `ckpt`, `^ckpt$`, `.pt$`, `data|r1`, `ckpt -tmp`, `e` (`bk/e`, `nope`) at the
    // folders they name, and `-tmp` at every folder but `bk/tmp`.
    assert_eq!(folder_roots, 18);
    // Spelled out: `$` is the character (`bk2/x$y` at `s1`, `bk/cost$` from `s2`), never "every name"; `"a$"` the name
    // `a$`; `ckpt -tmp` drops `bk/ckpt/tmp`'s objects and all of `bk/only`'s and `bk/tmp`'s.
    let s = |b: &[u64], o: &[u64]| json!({"bytes": b, "objects": o});
    assert_eq!(ask("t", json!({"pins": {}, "path": "", "q": queries[9].1})), want(&json!({"path": "", "q": queries[9].1}), s(&[4, 9, 9], &[1, 1, 1])));
    assert_eq!(ask("t", json!({"pins": {}, "path": "bk", "q": queries[10].1})), want(&json!({"path": "bk", "q": queries[10].1}), s(&[0, 9, 9], &[0, 1, 1])));
    assert_eq!(ask("t", json!({"pins": {}, "path": "bk", "q": queries[7].1})), want(&json!({"path": "bk", "q": queries[7].1}), s(&[760, 1000, 800], &[4, 4, 3])));
    // A query its folder's path holds: the folder's own objects beside the sums, its negatives' left out of these.
    let mut w = s(&[1777, 2022, 1822], &[7, 8, 7]);
    w["folder_objects"] = json!([12, 12, 11]);
    assert_eq!(ask("t", json!({"pins": {}, "path": "bk", "q": queries[8].1})), want(&json!({"path": "bk", "q": queries[8].1}), w));

    // A filter's match roots: each whole, summed per path (a path absent counts nothing).
    for ps in [vec!["bk/ckpt", "bk/runs/r2/ckpt", "bk/tmp/ckpt"], vec!["bk/runs/r1/ckpt-1.pt", "bk/e", "nope"], vec!["bk2"], vec![]] {
        let b = brute(&objs, &stamps, "", None, Some(&ps));
        assert_eq!(ask("t", json!({"pins": {}, "path": "bk", "paths": ps})), want(&json!({"path": "bk", "paths": ps}), b), "{ps:?}");
    }

    // Refusals: `q` and `paths` together, `roots` with `paths` or below the root, a regex.
    let bad = |m: &str| (400u16, json!({"error": "bad-request", "message": m}));
    assert_eq!(ask("t", json!({"pins": {}, "path": "", "q": queries[0].1, "paths": ["bk"]})), bad("give `q` or `paths`, not both"));
    assert_eq!(ask("t", json!({"pins": {}, "path": "", "paths": ["bk"], "roots": true})), bad("`roots` is the store root's children's, not a filter's match roots' (`paths`)"));
    assert_eq!(ask("t", json!({"pins": {}, "path": "bk", "q": queries[0].1, "roots": true})), bad("`roots` is the store root's (`path` \"\"), not \"bk\"'s"));
    let (st, b) = ask("t", json!({"pins": {}, "path": "", "q": {"alts": [[{"kind": "regex", "source": "x"}]], "neg": []}}));
    assert_eq!((st, b["error"].clone()), (422, json!("unsupported")));
}

// --- the interval-store fixtures, pinned for the site --------------------------------------------------------------

fn fixtures() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/iv/interval-store")
}

fn golden_path() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/vm-series/answers.json")
}

/// A store's object versions `(path, vf, vt, size)` (its `path` sort's object rows, and the objects kept in its
/// directories' rows) and its scans' stamps, in order.
fn objects(gen: &Path) -> (Vec<(String, i64, i64, u64)>, Vec<(String, i64)>) {
    let f = File::open(gen.join("served/path.parquet")).unwrap();
    let mut out = Vec::new();
    for b in ParquetRecordBatchReaderBuilder::try_new(f).unwrap().build().unwrap() {
        let b = b.unwrap();
        let col = |n: &str| b.column(b.schema().index_of(n).unwrap()).clone();
        let (path, kind) = (col("path"), col("kind"));
        let (path, kind) = (Strs::of(&path).unwrap(), Strs::of(&kind).unwrap());
        let (vf, vt, size) = (ints(&col("vf")).unwrap(), ints(&col("vt")).unwrap(), ints(&col("size")).unwrap());
        for i in 0..b.num_rows() {
            if kind.get(i) == "file" {
                out.push((path.get(i).to_string(), vf[i], vt[i], size[i] as u64));
            }
        }
    }
    // And the objects the store keeps only in its directories' rows (`common::dir_objects`).
    out.extend(common::dir_objects(gen).into_iter().map(|o| (o.path, o.vf, o.vt, o.size)));
    let scans: Value = serde_json::from_str(&std::fs::read_to_string(gen.join("scans.json")).unwrap()).unwrap();
    let stamps = scans["scans"].as_array().unwrap().iter().map(|s| (s["id"].as_str().unwrap().to_string(), s["ts"].as_i64().unwrap())).collect();
    (out, stamps)
}

/// Each fixture's queries as the search box takes them (the indexed-only `plain` syntax) and as the Worker parses them
/// (`vmFilter.test.ts`'s, `filter.rs`'s), the folders their series are asked at, and the name summary's literals.
fn fixture_cases(gen: &str) -> (Vec<(&'static str, Value)>, Vec<&'static str>, Vec<&'static str>) {
    match gen {
        "g7" => (
            vec![
                ("ckpt", ast(vec![vec![sub("ckpt")]], vec![])),
                ("tmp", ast(vec![vec![sub("tmp")]], vec![])),
                ("ttl", ast(vec![vec![sub("ttl")]], vec![])),
                ("key", ast(vec![vec![sub("key")]], vec![])),
                ("^ckpt$", ast(vec![vec![anchored("ckpt", true, true)]], vec![])),
                ("^step", ast(vec![vec![anchored("step", true, false)]], vec![])),
                (".bin$", ast(vec![vec![anchored(".bin", false, true)]], vec![])),
                ("run-a/ckpt", ast(vec![vec![sub("run-a/ckpt")]], vec![])),
                ("ckpt tmp", ast(vec![vec![sub("ckpt"), sub("tmp")]], vec![])),
                ("ckpt|safetensors", ast(vec![vec![sub("ckpt")], vec![sub("safetensors")]], vec![])),
                ("ckpt -tmp", ast(vec![vec![sub("ckpt")]], vec![sub("tmp")])),
                ("-tmp", ast(vec![vec![]], vec![sub("tmp")])),
                ("bin -ttl -final", ast(vec![vec![sub("bin")]], vec![sub("ttl"), sub("final")])),
                // The character `$` (the box's bare `$`), held by no name here: never "every name".
                ("$", ast(vec![vec![sub("$")]], vec![])),
            ],
            vec!["", "bk", "bk/tmp", "bk/runs"],
            vec!["ckpt", "tmp", "ttl", "key", "bin", "run", "zzz", "$"],
        ),
        _ => (
            vec![
                ("big", ast(vec![vec![sub("big")]], vec![])),
                ("deep|split", ast(vec![vec![sub("deep")], vec![sub("split")]], vec![])),
                ("f12 -f120", ast(vec![vec![sub("f12")]], vec![sub("f120")])),
                ("^s$", ast(vec![vec![anchored("s", true, true)]], vec![])),
                ("split -u0", ast(vec![vec![sub("split")]], vec![sub("u0")])),
            ],
            vec!["", "bk", "bk/m"],
            vec!["big", "f12", "split", "deep", "s", "zzz"],
        ),
    }
}

#[test]
fn fixtures_through_vmd() {
    let d = scratch("fixtures");
    let gens = ["g2", "g7"];
    let thirds = |n: usize| vec![vec![0, n / 3, 2 * n / 3, n]];
    let mut all = Vec::new();
    for g in gens {
        all.extend(tenants(&fixtures().join(g), &d, g, &thirds));
    }
    let ask = server(&d, all);
    let mut golden: Vec<Value> = Vec::new();
    let (mut nonzero, mut folder) = (0, 0);
    for g in gens {
        let (objs, scans) = objects(&fixtures().join(g));
        let stamps: Vec<i64> = scans.iter().map(|s| s.1).collect();
        let ids: Vec<&str> = scans.iter().map(|s| s.0.as_str()).collect();
        let (queries, folders, literals) = fixture_cases(g);
        let mut check = |case: Value, b: Value| {
            let mut rq = json!({"pins": {}});
            for k in ["path", "paths", "roots"] {
                if !case[k].is_null() {
                    rq[k] = case[k].clone();
                }
            }
            if !case["ast"].is_null() {
                rq["q"] = case["ast"].clone();
            }
            let (st, got) = ask(g, rq.clone());
            let mut want = json!({"v": 1, "pins": {"gen": "", "manifest": ""}, "path": case["path"], "scans": ids});
            for (k, x) in [("q", &rq["q"]), ("paths", &rq["paths"])] {
                if !x.is_null() {
                    want[k] = x.clone();
                }
            }
            for (k, x) in b.as_object().unwrap() {
                want[k.as_str()] = x.clone();
            }
            assert_eq!((st, &got), (200, &want), "{g} {rq}: against the brute force");
            nonzero += got["objects"].as_array().unwrap().iter().any(|x| x.as_u64() != Some(0)) as usize;
            folder += got.get("folder_objects").is_some() as usize;
            let mut c = case;
            c["gen"] = json!(g);
            c["answer"] = json!({"scans": got["scans"], "bytes": got["bytes"], "objects": got["objects"]});
            for k in ["folder_objects", "roots"] {
                if let Some(x) = got.get(k) {
                    c["answer"][k] = x.clone();
                }
            }
            golden.push(c);
        };
        // Each folder's plain series (what the Worker asks for a query its folder's path holds, with no negative), and
        // its filtered series.
        for path in &folders {
            check(json!({"path": path}), brute(&objs, &stamps, path, None, None));
            for (text, q) in &queries {
                check(json!({"path": path, "q": text, "ast": q}), brute(&objs, &stamps, path, Some(q), None));
            }
        }
        // A filter's match roots (`paths=`): the store's depth-2 folders, the first three together and each alone.
        let mut twos: Vec<String> = objs.iter().filter_map(|o| o.0.split('/').nth(2).map(|_| o.0.split('/').take(2).collect::<Vec<_>>().join("/"))).collect();
        twos.sort();
        twos.dedup();
        let mut sets: Vec<Vec<&str>> = vec![twos.iter().take(3).map(|s| s.as_str()).collect()];
        sets.extend(twos.iter().take(3).map(|s| vec![s.as_str()]));
        for ps in sets {
            check(json!({"path": "", "paths": ps}), brute(&objs, &stamps, "", None, Some(&ps)));
        }
        // The name summary's: a literal at the root, by bucket.
        for lit in &literals {
            let q = ast(vec![vec![sub(lit)]], vec![]);
            let mut b = brute(&objs, &stamps, "", Some(&q), None);
            b["roots"] = brute_roots(&objs, &stamps, &q);
            check(json!({"path": "", "q": lit, "ast": q, "roots": true}), b);
        }
    }
    let text = format!("{{\"cases\": [\n{}\n]}}\n", golden.iter().map(|c| c.to_string()).collect::<Vec<_>>().join(",\n"));
    if std::env::var("VM_SERIES_GOLDEN").as_deref() == Ok("write") {
        std::fs::create_dir_all(golden_path().parent().unwrap()).unwrap();
        std::fs::write(golden_path(), &text).unwrap();
    }
    let same = std::fs::read_to_string(golden_path()).ok().as_deref() == Some(text.as_str());
    if !same {
        for l in text.lines() {
            eprintln!("VM_SERIES_GOLDEN {l}");
        }
    }
    // Most cases hold an object at some scan, some hold on their folder; and the pinned answers are these (else each
    // line is printed above, `VM_SERIES_GOLDEN `-prefixed).
    assert_eq!((nonzero > golden.len() / 2, folder > 0, same), (true, true, true), "{}", golden_path().display());
}
