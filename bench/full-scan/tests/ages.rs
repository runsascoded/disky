//! Ages (`mtime`, `last_read`: pack version 2, specs/vm-mode.md §6.1 and §7.2) from the store to `vmd`'s answer:
//! - a hand-made generation: the pack's age columns through a write and a read and into physical shards, a version-1
//!   pack refused, and `/v1/view` with `ages` node for node: a node's newest write the max over its live versions (a
//!   rewrite, a deletion, an unknown 0), its read day its own (a directory's, an object's), the root's its buckets' max,
//!   an `(other)` none; a view that doesn't ask, and a diff, none;
//! - the repo's fixtures `g10` (`fixtures/iv/gen.py`: writes rewritten, added, gone and back, read days on directories
//!   and on objects) and `g7` (one write time, no reads): every view (plain, staged, searched) over one pack, 3 logical
//!   and 3 physical shards, at 64K- and 16-row chunks, all equal, and every drawn node's ages those of the store's rows
//!   read directly (the newest `mtime` of the live object versions the view counts under the node; its own row's
//!   `last_read`; the root's, its depth-1 rows' max). `g10`'s plain views under shares 2^-2 and 2^-8 are pinned in
//!   `site/functions/_lib/fixtures/vm-ages/answers.json`, which the site's `vmAges.test.ts` holds the index reader to:
//!   `VM_AGES_GOLDEN=write` rewrites it.

use std::collections::HashMap;
use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use arrow_array::{ArrayRef, Int32Array, Int64Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema};
use full_scan::classes::{self, ClassCols};
use full_scan::load::load;
use full_scan::pack::{Pack, VERSION};
use full_scan::serve::{now, request_string, sign, Conf, Loaded, Server, TenantState};
use full_scan::slim::SlimIndex;
use full_scan::store::{self, OPEN};
use full_scan::util::{ints, Strs};
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
use parquet::arrow::ArrowWriter;
use serde_json::{json, Value};

const KEY_ENV: &str = "VMD_KEY_AGES_TEST";

/// A fresh scratch dir under cargo's per-target tmp.
fn scratch(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join("ages").join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

/// `(depth, path, vf, vt, kind, size, n_files, mtime, last_read)`.
type R = (i32, &'static str, i64, i64, &'static str, i64, i64, i64, i32);

/// A generation of two scans (`s1` at 100, `s2` at 200) from rows with ages.
fn generation(dir: &Path, rows: &[R]) -> PathBuf {
    std::fs::create_dir_all(dir.join("served")).unwrap();
    std::fs::write(dir.join("scans.json"), r#"{"scans": [{"id": "s1", "ts": 100}, {"id": "s2", "ts": 200}]}"#).unwrap();
    let mut rows = rows.to_vec();
    rows.sort_by(|x, y| (x.0, x.1, x.2).cmp(&(y.0, y.1, y.2)));
    let i64s = |f: &dyn Fn(&R) -> i64| -> ArrayRef { Arc::new(Int64Array::from(rows.iter().map(f).collect::<Vec<_>>())) };
    let fields = vec![
        Field::new("depth", DataType::Int32, false),
        Field::new("path", DataType::Utf8, false),
        Field::new("vf", DataType::Int64, false),
        Field::new("vt", DataType::Int64, false),
        Field::new("kind", DataType::Utf8, false),
        Field::new("size", DataType::Int64, false),
        Field::new("n_files", DataType::Int64, false),
        Field::new("mtime", DataType::Int64, false),
        Field::new("wb", DataType::Int64, false),
        Field::new("us", DataType::Utf8, false),
        Field::new("last_read", DataType::Int32, false),
    ];
    let cols: Vec<ArrayRef> = vec![
        Arc::new(Int32Array::from(rows.iter().map(|r| r.0).collect::<Vec<_>>())),
        Arc::new(StringArray::from(rows.iter().map(|r| r.1).collect::<Vec<_>>())),
        i64s(&|r| r.2),
        i64s(&|r| r.3),
        Arc::new(StringArray::from(rows.iter().map(|r| r.4).collect::<Vec<_>>())),
        i64s(&|r| r.5),
        i64s(&|r| r.6),
        i64s(&|r| r.7),
        i64s(&|_| 0),
        Arc::new(StringArray::from(vec![""; rows.len()])),
        Arc::new(Int32Array::from(rows.iter().map(|r| r.8).collect::<Vec<_>>())),
    ];
    let batch = RecordBatch::try_new(Arc::new(Schema::new(fields)), cols).unwrap();
    let mut w = ArrowWriter::try_new(File::create(dir.join("served/path.parquet")).unwrap(), batch.schema(), None).unwrap();
    w.write(&batch).unwrap();
    w.close().unwrap();
    dir.to_path_buf()
}

/// `bk` and `zz` over two scans. `bk/a/f1` rewritten at `s2` (`mtime` 1000 → 3000), `bk/b/g` gone at `s2`, `bk/b/h`
/// with no write time (0), `bk/c` an object read on day 7 then 8; directories' read days (`bk` 10 → 12, `bk/a` none →
/// 11, `bk/b` 9, `zz` 20 → none), `bk/d` two 1 B objects.
fn hand_rows() -> Vec<R> {
    vec![
        (1, "bk", 100, 200, "dir", 1002, 7, 6000, 10),
        (1, "bk", 200, OPEN, "dir", 602, 6, 6000, 12),
        (1, "zz", 100, 200, "dir", 100, 1, 7000, 20),
        (1, "zz", 200, OPEN, "dir", 100, 1, 7000, -1),
        (2, "bk/a", 100, 200, "dir", 150, 2, 2000, -1),
        (2, "bk/a", 200, OPEN, "dir", 150, 2, 3000, 11),
        (2, "bk/b", 100, 200, "dir", 700, 2, 5000, 9),
        (2, "bk/b", 200, OPEN, "dir", 300, 1, 0, 9),
        (2, "bk/c", 100, 200, "file", 150, 1, 1500, 7),
        (2, "bk/c", 200, OPEN, "file", 150, 1, 1500, 8),
        (2, "bk/d", 100, OPEN, "dir", 2, 2, 6000, -1),
        (2, "zz/f", 100, OPEN, "file", 100, 1, 7000, -1),
        (3, "bk/a/f1", 100, 200, "file", 100, 1, 1000, -1),
        (3, "bk/a/f1", 200, OPEN, "file", 100, 1, 3000, -1),
        (3, "bk/a/f2", 100, OPEN, "file", 50, 1, 2000, -1),
        (3, "bk/b/g", 100, 200, "file", 400, 1, 5000, -1),
        (3, "bk/b/h", 100, OPEN, "file", 300, 1, 0, -1),
        (3, "bk/d/t1", 100, OPEN, "file", 1, 1, 4000, -1),
        (3, "bk/d/t2", 100, OPEN, "file", 1, 1, 6000, -1),
    ]
}

/// `gen`'s class columns (between `wb` and `us`), numbered from 2 (`tests/delta.rs`'s).
fn fixture_classes(gen: &Path) -> ClassCols {
    let f = File::open(gen.join("served/path.parquet")).unwrap();
    let names: Vec<String> = ParquetRecordBatchReaderBuilder::try_new(f).unwrap().schema().fields().iter().map(|f| f.name().clone()).collect();
    classes::region(&names).unwrap().into_iter().enumerate().map(|(i, c)| (i as u8 + 2, c)).collect()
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

/// An answer's deterministic part.
fn answer_of(b: &Value) -> Value {
    let mut a = json!({"cell": b["cell"], "total": b["total"], "nodes": b["nodes"], "tree": b["tree"]});
    if !b["capped"].is_null() {
        a["capped"] = b["capped"].clone();
    }
    a
}

/// A view's node: its bytes and objects, its ages (`mtime` 0 and `last_read` None: absent), its children.
fn node(name: &str, kind: &str, x: [u64; 2], mtime: u32, last_read: Option<u32>, children: Vec<Value>) -> Value {
    let mut n = json!({"name": name, "kind": kind, "bytes": x[0], "objects": x[1]});
    if mtime > 0 {
        n["mtime"] = json!(mtime);
    }
    if let Some(d) = last_read {
        n["last_read"] = json!(d);
    }
    if !children.is_empty() {
        n["children"] = json!(children);
    }
    n
}

fn other(x: [u64; 2], folded: u64) -> Value {
    json!({"name": "(other)", "kind": "dir", "bytes": x[0], "objects": x[1], "folded": folded})
}

#[test]
fn pack_columns_round_trip() {
    let d = scratch("columns");
    let gen = generation(&d.join("gen"), &hand_rows());
    let ix = pack(&gen, &d.join("t.fsb"));
    let back = SlimIndex::read(&Pack::open(&d.join("t.fsb")).unwrap()).unwrap();
    // Object versions in path order: bk/a/f1 ×2, bk/a/f2, bk/b/g, bk/b/h, bk/c ×2, bk/d/t1, bk/d/t2, zz/f.
    let objs: Vec<String> = (0..ix.n_o()).map(|r| ix.obj_path(r)).collect();
    assert_eq!(objs, ["bk/a/f1", "bk/a/f1", "bk/a/f2", "bk/b/g", "bk/b/h", "bk/c", "bk/c", "bk/d/t1", "bk/d/t2", "zz/f"]);
    assert_eq!(ix.mtime.to_vec(), vec![1000, 3000, 2000, 5000, 0, 1500, 1500, 4000, 6000, 7000]);
    // `day + 1`; 0 never read.
    assert_eq!(ix.read.to_vec(), vec![0, 0, 0, 0, 0, 8, 9, 0, 0, 0]);
    // Directories (pre-order: bk, bk/a, bk/b, bk/d, zz), each one's read days as versions.
    let dirs: Vec<String> = (0..ix.n_d()).map(|j| ix.dir_path(j)).collect();
    assert_eq!(dirs, ["bk", "bk/a", "bk/b", "bk/d", "zz"]);
    assert_eq!(ix.drd_off.to_vec(), vec![0, 2, 3, 4, 4, 5]);
    assert_eq!((ix.drd_vf.to_vec(), ix.drd_vt.to_vec(), ix.drd_day.to_vec()), (vec![0, 1, 1, 0, 0], vec![1, 2, 2, 2, 1], vec![11, 13, 12, 10, 21]));
    let at = |ix: &SlimIndex, s: u16| -> Vec<u16> { (0..ix.n_d()).map(|j| ix.dir_read_at(j, s)).collect() };
    assert_eq!((at(&ix, 0), at(&ix, 1)), (vec![11, 0, 10, 0, 21], vec![13, 12, 10, 0, 0]));
    // Read back from the pack: the same columns.
    assert_eq!(
        (back.mtime.to_vec(), back.read.to_vec(), back.drd_off.to_vec(), back.drd_vf.to_vec(), back.drd_vt.to_vec(), back.drd_day.to_vec()),
        (ix.mtime.to_vec(), ix.read.to_vec(), ix.drd_off.to_vec(), ix.drd_vf.to_vec(), ix.drd_vt.to_vec(), ix.drd_day.to_vec())
    );
    // 4 B of `mtime` and 2 of `last_read` per object version, 4 + 6 per directory read version.
    let col = |ix: &SlimIndex, g: &str| ix.column_bytes()["groups"].as_array().unwrap().iter().find(|x| x["group"] == g).unwrap()["bytes"].clone();
    assert_eq!(
        [col(&back, "ages: mtime"), col(&back, "ages: last_read (objects)"), col(&back, "ages: last_read (directories)")],
        [json!(40), json!(20), json!(6 * 4 + 5 * 6)]
    );
    // Physical shards: each holds its rows' ages, and each of its directories' read days whole (an open one's too).
    for (lo, hi) in [(0, 4), (4, 7), (7, 10)] {
        let s = back.slice(lo, hi, 0, 3).unwrap();
        let f = d.join(format!("s{lo}.fsb"));
        s.write(&f).unwrap();
        let s = SlimIndex::read(&Pack::open(&f).unwrap()).unwrap();
        assert_eq!((s.mtime.to_vec(), s.read.to_vec()), (back.mtime[lo..hi].to_vec(), back.read[lo..hi].to_vec()), "[{lo}, {hi})");
        for j in 0..s.n_d() {
            let g = dirs.iter().position(|p| *p == s.dir_path(j)).unwrap();
            assert_eq!([s.dir_read_at(j, 0), s.dir_read_at(j, 1)], [back.dir_read_at(g, 0), back.dir_read_at(g, 1)], "[{lo}, {hi}) {}", dirs[g]);
        }
    }
}

#[test]
fn other_versions_refused() {
    let d = scratch("version");
    let gen = generation(&d.join("gen"), &hand_rows());
    pack(&gen, &d.join("t.fsb"));
    assert_eq!(VERSION, 2);
    // The same pack, its header saying version 1 (what a reader before the ages wrote): refused, never misread.
    let mut b = std::fs::read(d.join("t.fsb")).unwrap();
    let hl = u64::from_le_bytes(b[8..16].try_into().unwrap()) as usize;
    let h = String::from_utf8(b[16..16 + hl].to_vec()).unwrap();
    assert_eq!(h.matches(r#""version":2"#).count(), 1);
    b[16..16 + hl].copy_from_slice(h.replace(r#""version":2"#, r#""version":1"#).as_bytes());
    let old = d.join("v1.fsb");
    std::fs::write(&old, &b).unwrap();
    let e = Pack::open(&old).err().unwrap().to_string();
    assert_eq!(e, format!("{}: pack version 1, this reader reads 2", old.display()));
    // `vmd` keeps it out: the tenant doesn't load.
    let conf: full_scan::serve::TenantConf = serde_json::from_value(json!({"name": "t", "pack": old, "key_env": KEY_ENV, "prefault": false})).unwrap();
    assert_eq!(Loaded::open(&conf, 1).err().unwrap().to_string(), e);
}

#[test]
fn hand_made_views() {
    let d = scratch("hand");
    let gen = generation(&d.join("gen"), &hand_rows());
    let ix = pack(&gen, &d.join("t.fsb"));
    let n = ix.n_o();
    let parts: Vec<PathBuf> = (0..3)
        .map(|i| {
            let f = d.join(format!("t-{i}-of-3.fsb"));
            ix.slice(n * i / 3, n * (i + 1) / 3, i as u64, 3).unwrap().write(&f).unwrap();
            f
        })
        .collect();
    let call = server(
        &d,
        vec![
            json!({"name": "t", "pack": d.join("t.fsb"), "key_env": KEY_ENV, "prefault": false}),
            json!({"name": "t3", "pack": d.join("t.fsb"), "shards": 3, "key_env": KEY_ENV, "prefault": false}),
            json!({"name": "p3", "packs": parts, "key_env": KEY_ENV, "prefault": false}),
        ],
    );
    // Every layout, and chunks of 1 row (edges between every version): one answer.
    let view = |rq: Value| -> Value {
        let mut body = json!({"pins": {}, "ages": true, "cell": {"share_log2": 4, "atten_log2": 1, "depth": 2}});
        for (k, v) in rq.as_object().unwrap() {
            body[k.as_str()] = v.clone();
        }
        let mut out: Vec<Value> = Vec::new();
        for chunk in ["65536", "1"] {
            std::env::set_var("FSB_CHUNK_MIN", chunk);
            for t in ["t", "t3", "p3"] {
                let (s, b) = call(t, "/v1/view", body.clone());
                assert_eq!(s, 200, "{t} {rq}: {b}");
                out.push(answer_of(&b));
            }
        }
        std::env::set_var("FSB_CHUNK_MIN", "65536");
        for a in &out[1..] {
            assert_eq!(a, &out[0], "{rq}: the layouts differ");
        }
        out.swap_remove(0)
    };
    let cell = json!({"share_log2": 4, "atten_log2": 1, "depth": 2});
    // s1: 1102 B. Each node's newest write the max over its live versions (`bk/a`: `f1`'s 1000 and `f2`'s 2000; `bk/b`:
    // `g`'s 5000, `h` has none); read days their own (`bk/c`'s, an object's: day 7), the root's its buckets' max (20).
    assert_eq!(
        view(json!({"scan": "s1", "path": ""})),
        json!({"cell": cell, "total": {"bytes": 1102, "objects": 8}, "nodes": 5, "tree": node("", "dir", [1102, 8], 7000, Some(20), vec![
            node("bk", "dir", [1002, 7], 6000, Some(10), vec![
                node("b", "dir", [700, 2], 5000, Some(9), vec![]),
                node("a", "dir", [150, 2], 2000, None, vec![]),
                node("c", "file", [150, 1], 1500, Some(7), vec![]),
                other([2, 2], 1),
            ]),
            node("zz", "dir", [100, 1], 7000, Some(20), vec![other([100, 1], 1)]),
        ])})
    );
    // s2: `f1` rewritten (3000), `g` gone (`bk/b` has no write time left), `bk/c` read on day 8, `zz` no longer read.
    assert_eq!(
        view(json!({"scan": "s2", "path": ""})),
        json!({"cell": cell, "total": {"bytes": 702, "objects": 7}, "nodes": 6, "tree": node("", "dir", [702, 7], 7000, Some(12), vec![
            node("bk", "dir", [602, 6], 6000, Some(12), vec![
                node("b", "dir", [300, 1], 0, Some(9), vec![]),
                node("a", "dir", [150, 2], 3000, Some(11), vec![]),
                node("c", "file", [150, 1], 1500, Some(8), vec![]),
                other([2, 2], 1),
            ]),
            node("zz", "dir", [100, 1], 7000, None, vec![node("f", "file", [100, 1], 7000, None, vec![])]),
        ])})
    );
    // A folder: its own read day; a staged scope's newest write is its staged objects' (`bk/a`, `bk/d/t1`), read days
    // stay each node's own.
    let one = json!({"share_log2": 2, "atten_log2": 1, "depth": 1});
    assert_eq!(
        view(json!({"scan": "s2", "path": "bk", "cell": one})),
        json!({"cell": one, "total": {"bytes": 602, "objects": 6}, "nodes": 1, "tree": node("bk", "dir", [602, 6], 6000, Some(12), vec![
            node("b", "dir", [300, 1], 0, Some(9), vec![]),
            other([302, 5], 3),
        ])})
    );
    assert_eq!(
        view(json!({"scan": "s2", "path": "bk", "cell": one, "staged": ["bk/a", "bk/d/t1"]})),
        json!({"cell": one, "total": {"bytes": 151, "objects": 3}, "nodes": 1, "tree": node("bk", "dir", [151, 3], 4000, Some(12), vec![
            node("a", "dir", [150, 2], 3000, Some(11), vec![]),
            other([1, 1], 1),
        ])})
    );
    // Not asked, or a diff: no ages anywhere.
    let (_, plain) = call("t", "/v1/view", json!({"pins": {}, "scan": "s2", "path": "bk", "cell": one}));
    let (_, diff) = call("t", "/v1/view", json!({"pins": {}, "ages": true, "from": "s1", "to": "s2", "path": "bk", "cell": one}));
    let has_ages = |t: &Value| t.to_string().contains("\"mtime\"") || t.to_string().contains("\"last_read\"");
    assert_eq!((has_ages(&plain["tree"]), has_ages(&diff["tree"]), plain["tree"]["bytes"].clone(), diff["tree"]["bytes_to"].clone()), (false, false, json!(602), json!(602)));
}

/// Every node's `(path, mtime, last_read)` (the folder's first; `(other)`s left out), in path order.
fn ages_of(tree: &Value, path: &str) -> Vec<(String, u64, Option<u64>)> {
    let mut out = vec![(path.to_string(), tree["mtime"].as_u64().unwrap_or(0), tree["last_read"].as_u64())];
    for c in tree["children"].as_array().into_iter().flatten().filter(|c| c["name"] != "(other)") {
        let name = c["name"].as_str().unwrap();
        out.extend(ages_of(c, &if path.is_empty() { name.to_string() } else { format!("{path}/{name}") }));
    }
    out
}

#[test]
fn a_path_both_directory_and_object() {
    // `tw/x` is a directory at `s1` (read on day 7, holding `y`) and an object at `s2` (read on day 8): one directory in
    // the pack, its own versions leading its rows. Its read day at each scan is its path's then, whichever it is.
    let d = scratch("twin");
    let gen = generation(
        &d.join("gen"),
        &[
            (1, "tw", 100, 200, "dir", 15, 2, 500, 3),
            (1, "tw", 200, OPEN, "dir", 25, 2, 900, 4),
            (2, "tw/x", 100, 200, "dir", 10, 1, 500, 7),
            (2, "tw/x", 200, OPEN, "file", 20, 1, 900, 8),
            (2, "tw/z", 100, OPEN, "file", 5, 1, 100, -1),
            (3, "tw/x/y", 100, 200, "file", 10, 1, 500, -1),
        ],
    );
    let ix = pack(&gen, &d.join("t.fsb"));
    assert_eq!((ix.dself.to_vec(), (0..ix.n_d()).map(|j| ix.dir_path(j)).collect::<Vec<_>>()), (vec![1], vec!["tw".to_string(), "tw/x".to_string()]));
    let call = server(&d, vec![json!({"name": "t", "pack": d.join("t.fsb"), "key_env": KEY_ENV, "prefault": false})]);
    let view = |scan: &str| {
        let (s, b) = call("t", "/v1/view", json!({"pins": {}, "ages": true, "scan": scan, "path": "", "cell": {"share_log2": 4, "atten_log2": 1, "depth": 2}}));
        assert_eq!(s, 200, "{b}");
        ages_of(&b["tree"], "")
    };
    let n = |p: &str, m: u64, r: Option<u64>| (p.to_string(), m, r);
    assert_eq!(view("s1"), vec![n("", 500, Some(3)), n("tw", 500, Some(3)), n("tw/x", 500, Some(7)), n("tw/z", 100, None)]);
    assert_eq!(view("s2"), vec![n("", 900, Some(4)), n("tw", 900, Some(4)), n("tw/x", 900, Some(8)), n("tw/z", 100, None)]);
}

fn fixtures() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/iv/interval-store")
}

fn golden_path() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/vm-ages/answers.json")
}

/// A store's rows, read directly: per scan stamp, the live versions' `(path, depth, kind, mtime, last_read)`.
struct Rows {
    rows: Vec<(String, i64, bool, i64, i64, i64, i64)>,
}

impl Rows {
    /// The generation's base and runs' `path` sorts, each `(depth, path, vf)` once (its smallest `vt`).
    fn of(gen: &Path) -> Rows {
        let g = store::open(gen).unwrap();
        let mut by: HashMap<(i64, String, i64), (i64, bool, i64, i64)> = HashMap::new();
        for f in &g.files {
            for b in ParquetRecordBatchReaderBuilder::try_new(File::open(f).unwrap()).unwrap().build().unwrap() {
                let b = b.unwrap();
                let col = |n: &str| b.column(b.schema().index_of(n).unwrap()).clone();
                let (depth, vf, vt, mtime, read) = (ints(&col("depth")).unwrap(), ints(&col("vf")).unwrap(), ints(&col("vt")).unwrap(), ints(&col("mtime")).unwrap(), ints(&col("last_read")).unwrap());
                let (path, kind) = (col("path"), col("kind"));
                let (path, kind) = (Strs::of(&path).unwrap(), Strs::of(&kind).unwrap());
                for i in 0..depth.len() {
                    let v = (vt[i], kind.get(i) == "file", mtime[i], read[i]);
                    by.entry((depth[i], path.get(i).to_string(), vf[i])).and_modify(|x| x.0 = x.0.min(vt[i])).or_insert(v);
                }
            }
        }
        Rows { rows: by.into_iter().map(|((d, p, vf), (vt, file, m, r))| (p, d, file, vf, vt, m, r)).collect() }
    }

    /// Each drawn node's ages at stamp `ts` as the store's rows say them: `mtime` the newest of the live objects at or
    /// under it that `keep` counts (0: none), `last_read` its own live row's (the root's: its depth-1 rows' max).
    fn ages(&self, ts: i64, p: &str, keep: &dyn Fn(&str) -> bool) -> (u32, Option<u32>) {
        let live = || self.rows.iter().filter(|r| r.3 <= ts && ts < r.4);
        let under = |q: &str| p.is_empty() || q == p || q.starts_with(&format!("{p}/"));
        let m = live().filter(|r| r.2 && under(&r.0) && keep(&r.0)).map(|r| r.5.clamp(0, u32::MAX as i64) as u32).max().unwrap_or(0);
        let read = live().filter(|r| if p.is_empty() { r.1 == 1 } else { r.0 == p }).map(|r| r.6).max().filter(|&x| x >= 0).map(|x| x as u32);
        (m, read)
    }
}

/// Every node of `tree` (the folder `path`'s) checked against `rows` at `ts`: each drawn node's ages, an `(other)`'s
/// none. Returns the nodes checked.
fn check_tree(rows: &Rows, ts: i64, path: &str, tree: &Value, keep: &dyn Fn(&str) -> bool, what: &str) -> usize {
    let (m, r) = rows.ages(ts, path, keep);
    let got = (tree["mtime"].as_u64().unwrap_or(0) as u32, tree["last_read"].as_u64().map(|x| x as u32));
    assert_eq!(got, (m, r), "{what}: {path:?}");
    let mut n = 1;
    for c in tree["children"].as_array().into_iter().flatten() {
        if c["name"] == "(other)" {
            assert_eq!((c.get("mtime"), c.get("last_read")), (None, None), "{what}: {path:?}'s (other)");
            continue;
        }
        let name = c["name"].as_str().unwrap();
        n += check_tree(rows, ts, &if path.is_empty() { name.to_string() } else { format!("{path}/{name}") }, c, keep, what);
    }
    n
}

#[test]
fn fixtures_through_vmd() {
    let d = scratch("fixtures");
    let cases: [(&str, &[&str]); 2] = [
        ("g10", &["", "ga", "ga/data", "ga/data/sub", "ga/logs", "ga/many", "ob", "ob/a", "ob/b"]),
        ("g7", &["", "bk", "bk/flat", "bk/m", "bk/nest", "bk/s", "bk/small", "bk/w"]),
    ];
    let mut tenants = Vec::new();
    let mut gens = Vec::new();
    for (gen, paths) in cases {
        let g = fixtures().join(gen);
        let ix = pack(&g, &d.join(format!("{gen}.fsb")));
        let n = ix.n_o();
        let parts: Vec<PathBuf> = (0..3)
            .map(|i| {
                let f = d.join(format!("{gen}-{i}-of-3.fsb"));
                ix.slice(n * i / 3, n * (i + 1) / 3, i as u64, 3).unwrap().write(&f).unwrap();
                f
            })
            .collect();
        tenants.push(json!({"name": gen, "pack": d.join(format!("{gen}.fsb")), "key_env": KEY_ENV, "prefault": false}));
        tenants.push(json!({"name": format!("{gen}-l3"), "pack": d.join(format!("{gen}.fsb")), "shards": 3, "key_env": KEY_ENV, "prefault": false}));
        tenants.push(json!({"name": format!("{gen}-p3"), "packs": parts, "key_env": KEY_ENV, "prefault": false}));
        let scans: Vec<(String, i64)> = ix.scans.iter().map(|s| (s.id.clone(), s.ts)).collect();
        gens.push((gen, paths, scans, Rows::of(&g)));
    }
    // `g10`: what its pack holds of the ages.
    let ix = SlimIndex::read(&Pack::open(&d.join("g10.fsb")).unwrap()).unwrap();
    assert_eq!((ix.n_o(), ix.n_d(), ix.mtime.len(), ix.read.len(), ix.drd_day.len()), (35, 9, 35, 35, 19));
    let call = server(&d, tenants);
    let staged: &[&str] = &["ga/data/sub", "ob/a"];
    // Each request's filter as the rows read it: plain, staged, a search (`pq` in a segment).
    let filters: [(&str, Value, &dyn Fn(&str) -> bool); 3] = [
        ("plain", json!({}), &|_| true),
        ("staged", json!({"staged": staged}), &|p| staged.iter().any(|s| p == *s || p.starts_with(&format!("{s}/")))),
        ("search", json!({"q": {"alts": [[{"kind": "sub", "text": "pq"}]], "neg": []}}), &|p| p.split('/').any(|s| s.to_lowercase().contains("pq"))),
    ];
    let mut golden = Vec::new();
    let mut checked = (0, 0);
    for chunk in ["65536", "16"] {
        std::env::set_var("FSB_CHUNK_MIN", chunk);
        for (gen, paths, scans, rows) in &gens {
            for (date, ts) in scans {
                for path in paths.iter() {
                    for s in [2u8, 8, 12] {
                        for depth in [None, Some(1u8)] {
                            for (fname, extra, keep) in &filters {
                                let mut cell = json!({"share_log2": s, "atten_log2": 1, "max_nodes": 4096});
                                if let Some(k) = depth {
                                    cell["depth"] = json!(k);
                                }
                                let mut rq = json!({"pins": {}, "scan": date, "path": path, "cell": cell, "ages": true});
                                for (k, v) in extra.as_object().unwrap() {
                                    rq[k.as_str()] = v.clone();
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
                                if a["total"]["objects"] == json!(0) {
                                    continue;
                                }
                                checked.0 += 1;
                                checked.1 += check_tree(rows, *ts, path, &a["tree"], *keep, &format!("{gen} {rq}"));
                                if *gen == "g10" && *fname == "plain" && chunk == "65536" && s != 12 {
                                    golden.push(json!({"gen": gen, "scan": date, "path": path, "answer": a}));
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    std::env::set_var("FSB_CHUNK_MIN", "65536");
    let text = format!("{{\"cases\": [\n{}\n]}}\n", golden.iter().map(|c| c.to_string()).collect::<Vec<_>>().join(",\n"));
    if std::env::var("VM_AGES_GOLDEN").as_deref() == Ok("write") {
        std::fs::create_dir_all(golden_path().parent().unwrap()).unwrap();
        std::fs::write(golden_path(), &text).unwrap();
    }
    let pinned: Option<Value> = std::fs::read_to_string(golden_path()).ok().map(|t| serde_json::from_str(&t).unwrap());
    // The views holding objects, and the nodes checked in them (each folder, every drawn node; `(other)`s aside); the
    // pinned answers.
    assert_eq!((checked, pinned), ((828, 17760), Some(json!({"cases": golden}))), "{}: this tree's:\n{text}", golden_path().display());
}

#[test]
fn age_values() {
    use full_scan::index::{mtime_of, read_of, READ_MAX};
    // `mtime`: -1 and 0 are none; past 2106 clamped (and counted).
    assert_eq!(
        [mtime_of(-1), mtime_of(0), mtime_of(7), mtime_of(u32::MAX as i64), mtime_of(u32::MAX as i64 + 1)],
        [(0, false), (0, false), (7, false), (u32::MAX, false), (u32::MAX, true)]
    );
    // `last_read`: `day + 1`, -1 (never read) 0; day 0 is a day.
    assert_eq!(
        [read_of(-1), read_of(0), read_of(20_700), read_of(65_534), read_of(65_535)],
        [(0, false), (1, false), (20_701, false), (READ_MAX, false), (READ_MAX, true)]
    );
}
