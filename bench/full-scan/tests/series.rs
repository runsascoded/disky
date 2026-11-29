//! `vmd`'s size-over-time series (`POST /v1/series`, specs/vm-mode.md §4.5) end to end: a store written as a
//! generation's `path` sort, loaded, packed, served whole, at 4 logical shards and cut into physical shard packs at every
//! row and at three places, every answer signed and checked against the sums over the store's object rows.

use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use arrow_array::{ArrayRef, Int32Array, Int64Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema};
use full_scan::load::load;
use full_scan::serve::{now, request_string, sign, Conf, Loaded, Server, TenantState};
use full_scan::slim::SlimIndex;
use full_scan::store::{self, OPEN};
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
