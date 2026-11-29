//! The Δ map (`cell.measure: delta`, specs/vm-mode.md §2.3) through `vmd`'s `/v1/view`:
//! - a hand-made generation, node for node (the same tree the site's `vmServe.test.ts` draws rows from);
//! - the repo's interval-store fixtures the index reader's descent is tested on (`g2`, `g5`, `g7`): every case answered
//!   over one pack, 3 logical shards and 3 physical shard packs, all equal, and equal to the merge of every node's
//!   exact sums (a pass that drops nothing), so the totals round, the bound the draw round cuts against and its pruning
//!   change nothing. The cases under shares 2^-2 and 2^-8 are pinned in `site/functions/_lib/fixtures/vm-delta/
//!   answers.json`, which the site's `vmDelta.test.ts` holds the descent to: `VM_DELTA_GOLDEN=write` rewrites it.

use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicU64;
use std::sync::Arc;

use arrow_array::{ArrayRef, Int32Array, Int64Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema};
use full_scan::cell::{Cell, Measure};
use full_scan::classes::{self, ClassCols};
use full_scan::load::load;
use full_scan::merge::merge;
use full_scan::query::Query;
use full_scan::serve::{now, request_string, sign, Conf, Loaded, Server, TenantState};
use full_scan::shard::Floor;
use full_scan::slim::SlimIndex;
use full_scan::slim_scan::{compile, shard_pass};
use full_scan::store::{self, OPEN};
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;
use parquet::arrow::ArrowWriter;
use serde_json::{json, Value};

const KEY_ENV: &str = "VMD_KEY_DELTA_TEST";

/// A fresh scratch dir under cargo's per-target tmp.
fn scratch(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join("delta").join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

/// A generation of two scans (`s1` at 100, `s2` at 200) from `(depth, path, vf, vt, kind, size, n_files)` rows.
fn generation(dir: &Path, rows: &[(i32, &str, i64, i64, &str, i64, i64)]) -> PathBuf {
    std::fs::create_dir_all(dir.join("served")).unwrap();
    std::fs::write(dir.join("scans.json"), r#"{"scans": [{"id": "s1", "ts": 100}, {"id": "s2", "ts": 200}]}"#).unwrap();
    let mut rows = rows.to_vec();
    rows.sort_by(|x, y| (x.0, x.1, x.2).cmp(&(y.0, y.1, y.2)));
    let i64s = |f: &dyn Fn(&(i32, &str, i64, i64, &str, i64, i64)) -> i64| -> ArrayRef { Arc::new(Int64Array::from(rows.iter().map(f).collect::<Vec<_>>())) };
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
        Arc::new(StringArray::from(rows.iter().map(|r| r.1).collect::<Vec<_>>())),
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

/// `gen`'s class columns (between `wb` and `us`, whatever the branch's fixtures call them: cloud's `c2`..`c4`, hf's
/// `private_bytes`, `git_bytes`), numbered from 2 as a `-C` would name them. Nothing here asks for a class, so which
/// id a column gets doesn't change an answer; on cloud's fixtures it is `2=c2,3=c3,4=c4`, what the load reads unnamed.
fn fixture_classes(gen: &Path) -> ClassCols {
    let f = File::open(gen.join("served/path.parquet")).unwrap();
    let names: Vec<String> = ParquetRecordBatchReaderBuilder::try_new(f).unwrap().schema().fields().iter().map(|f| f.name().clone()).collect();
    classes::region(&names).unwrap().into_iter().enumerate().map(|(i, c)| (i as u8 + 2, c)).collect()
}

/// `gen`'s slim pack at `out` (and `ix`, the index it holds).
fn pack(gen: &Path, out: &Path) -> SlimIndex {
    let idx = load(&store::open(gen).unwrap(), Some(fixture_classes(gen).as_slice())).unwrap();
    let ix = SlimIndex::from_index(&idx).unwrap();
    ix.write(out).unwrap();
    ix
}

/// A `vmd` serving `tenants` (JSON tenant configs, keyed `KEY_ENV`), and a signed caller of it: `(status, body)`.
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

/// An answer's deterministic part (no timing, tenant or echoes).
fn answer_of(b: &Value) -> Value {
    let mut a = json!({"cell": b["cell"], "total": b["total"], "nodes": b["nodes"], "tree": b["tree"]});
    for k in ["capped", "delta_total"] {
        if !b[k].is_null() {
            a[k] = b[k].clone();
        }
    }
    a
}

fn node(name: &str, kind: &str, a: [u64; 2], b: [u64; 2], open: bool, children: Vec<Value>) -> Value {
    let mut n = json!({"name": name, "kind": kind, "bytes": a[0], "objects": a[1], "bytes_to": b[0], "objects_to": b[1]});
    if open {
        n["open"] = json!(true);
    }
    if !children.is_empty() {
        n["children"] = json!(children);
    }
    n
}

fn other(a: [u64; 2], b: [u64; 2], folded: u64) -> Value {
    json!({"name": "(other)", "kind": "dir", "bytes": a[0], "objects": a[1], "bytes_to": b[0], "objects_to": b[1], "folded": folded})
}

#[test]
fn hand_made() {
    let d = scratch("hand");
    // `bk` 1000 B → 1300 B: `g` grew 400 (its `a` 300, by `a/x`, added; its file `c` added, 100), `s` lost one of five
    // 100 B files, `u` and `g/b` didn't change.
    let r = |depth, path, vf, vt, kind, size, n| (depth, path, vf, vt, kind, size, n);
    let gen = generation(
        &d.join("gen"),
        &[
            r(1, "bk", 100, 200, "dir", 1000, 10),
            r(1, "bk", 200, OPEN, "dir", 1300, 12),
            r(2, "bk/g", 100, 200, "dir", 400, 4),
            r(2, "bk/g", 200, OPEN, "dir", 800, 7),
            r(2, "bk/s", 100, 200, "dir", 500, 5),
            r(2, "bk/s", 200, OPEN, "dir", 400, 4),
            r(2, "bk/u", 100, OPEN, "dir", 100, 1),
            r(3, "bk/g/a", 100, 200, "dir", 100, 2),
            r(3, "bk/g/a", 200, OPEN, "dir", 400, 4),
            r(3, "bk/g/b", 100, OPEN, "dir", 300, 2),
            r(3, "bk/g/c", 200, OPEN, "file", 100, 1),
            r(3, "bk/s/f1", 100, OPEN, "file", 100, 1),
            r(3, "bk/s/f2", 100, OPEN, "file", 100, 1),
            r(3, "bk/s/f3", 100, OPEN, "file", 100, 1),
            r(3, "bk/s/f4", 100, OPEN, "file", 100, 1),
            r(3, "bk/s/f5", 100, 200, "file", 100, 1),
            r(3, "bk/u/f", 100, OPEN, "file", 100, 1),
            r(4, "bk/g/a/x", 200, OPEN, "dir", 300, 2),
            r(4, "bk/g/a/y", 100, OPEN, "dir", 100, 2),
            r(4, "bk/g/b/p1", 100, OPEN, "file", 150, 1),
            r(4, "bk/g/b/p2", 100, OPEN, "file", 150, 1),
            r(5, "bk/g/a/x/1", 200, OPEN, "file", 150, 1),
            r(5, "bk/g/a/x/2", 200, OPEN, "file", 150, 1),
            r(5, "bk/g/a/y/1", 100, OPEN, "file", 50, 1),
            r(5, "bk/g/a/y/2", 100, OPEN, "file", 50, 1),
        ],
    );
    pack(&gen, &d.join("t.fsb"));
    let call = server(&d, vec![json!({"name": "t", "pack": d.join("t.fsb"), "key_env": KEY_ENV, "prefault": false})]);
    let view = |path: &str, cell: Value| {
        let (s, b) = call("t", "/v1/view", json!({"pins": {}, "from": "s1", "to": "s2", "path": path, "cell": cell}));
        assert_eq!(s, 200, "{b}");
        answer_of(&b)
    };
    let cell = |extra: Value| {
        let mut c = json!({"share_log2": 3, "atten_log2": 1, "max_nodes": 4096, "measure": "delta"});
        for (k, v) in extra.as_object().unwrap() {
            c[k.as_str()] = v.clone();
        }
        c
    };
    let total = json!({"bytes": 1000, "objects": 10, "bytes_to": 1300, "objects_to": 12});
    // |Δ bk| = 300 draws its children of at least 300 / 2^3 B: all three. `G` = |Δ g| + |Δ s| = 500, so below them a
    // node needs 500 · 2^(r−1) / 2^3 (125 B at depth 2, 250 at 3) and its parent must open: changed, |Δ| at least its
    // children's level (`g`: 400 ≥ 125; `g/a`: 300 ≥ 250; not `s`: 100, nor `g/a/x`: 300 < 500).
    let g = |children: Vec<Value>, open: bool| node("g", "dir", [400, 4], [800, 7], open, children);
    let s = node("s", "dir", [500, 5], [400, 4], false, vec![]);
    let u = node("u", "dir", [100, 1], [100, 1], false, vec![]);
    let a = node("a", "dir", [100, 2], [400, 4], true, vec![node("x", "dir", [0, 0], [300, 2], false, vec![]), other([100, 2], [100, 2], 1)]);
    let b = node("b", "dir", [300, 2], [300, 2], false, vec![]);
    assert_eq!(
        view("bk", cell(json!({}))),
        json!({
            "cell": cell(json!({})), "total": total, "delta_total": 500, "nodes": 6,
            "tree": node("bk", "dir", [1000, 10], [1300, 12], true, vec![g(vec![a.clone(), b.clone(), other([0, 0], [100, 1], 1)], true), s.clone(), u.clone()]),
        })
    );
    // At most 3 nodes: under 2^-1 (2^-2 still draws 5), `g` and `s` (≥ 150 B), `u` into the folder's `(other)`, and
    // nothing opens (`g`: 400 < 500). `G` stays the requested rule's.
    assert_eq!(
        view("bk", cell(json!({"max_nodes": 3}))),
        json!({
            "cell": {"share_log2": 1, "atten_log2": 1, "depth": 6, "max_nodes": 3, "measure": "delta"}, "capped": true, "total": total, "delta_total": 500, "nodes": 2,
            "tree": node("bk", "dir", [1000, 10], [1300, 12], true, vec![g(vec![], false), s.clone(), other([100, 1], [100, 1], 1)]),
        })
    );
    // One level: `g` still opens (its children's level is past the window), with nothing listed under it.
    assert_eq!(
        view("bk", cell(json!({"depth": 1}))),
        json!({
            "cell": cell(json!({"depth": 1})), "total": total, "delta_total": 500, "nodes": 3,
            "tree": node("bk", "dir", [1000, 10], [1300, 12], true, vec![g(vec![], true), s.clone(), u.clone()]),
        })
    );
    // A floor alone (a union member's): 125 B, doubling per level, whatever the change; no `G` to report.
    assert_eq!(
        view("bk", json!({"floor_bytes": 125, "atten_log2": 1, "measure": "delta"})),
        json!({
            "cell": {"floor_bytes": 125, "atten_log2": 1, "measure": "delta"}, "total": total, "nodes": 4,
            "tree": node("bk", "dir", [1000, 10], [1300, 12], true, vec![
                g(vec![node("a", "dir", [100, 2], [400, 4], false, vec![]), b.clone(), other([0, 0], [100, 1], 1)], true),
                s.clone(),
                other([100, 1], [100, 1], 1),
            ]),
        })
    );
    // An unchanged folder draws nothing.
    assert_eq!(
        view("bk/u", cell(json!({}))),
        json!({"cell": cell(json!({})), "total": {"bytes": 100, "objects": 1, "bytes_to": 100, "objects_to": 1}, "delta_total": 0, "nodes": 0, "tree": node("u", "dir", [100, 1], [100, 1], false, vec![])})
    );
    // The same view as a plain diff (no `measure`), two levels: every node by its larger side against 1300 B (depth 2
    // ≥ 162.5 B, depth 3 ≥ 325) under any drawn parent; no `open`, an `(other)` under every drawn node above the
    // window's last level, `s`'s holding all of it.
    assert_eq!(
        view("bk", json!({"share_log2": 3, "atten_log2": 1, "depth": 2})),
        json!({
            "cell": {"share_log2": 3, "atten_log2": 1, "depth": 2}, "total": total, "nodes": 3,
            "tree": node("bk", "dir", [1000, 10], [1300, 12], false, vec![
                node("g", "dir", [400, 4], [800, 7], false, vec![node("a", "dir", [100, 2], [400, 4], false, vec![]), other([300, 2], [400, 3], 2)]),
                node("s", "dir", [500, 5], [400, 4], false, vec![other([500, 5], [400, 4], 5)]),
                other([100, 1], [100, 1], 1),
            ]),
        })
    );
}

fn fixtures() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/iv/interval-store")
}

fn golden_path() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/vm-delta/answers.json")
}

const GENS: [&str; 3] = ["g2", "g5", "g7"];
const DATES: [&str; 3] = ["2026-09-30T0007", "2026-09-30T0008", "2026-09-30T0009"];
const PATHS: [&str; 8] = ["", "bk", "bk/flat", "bk/m", "bk/nest", "bk/s", "bk/small", "bk/w"];
/// The shares the cases are drawn at; the golden file holds the first two's (2^-12's trees run to ~1,500 nodes).
const SHARES: [u8; 3] = [2, 8, 12];
const PINNED: [u8; 2] = [2, 8];

/// The case's answer from every node's exact sums: a plain pass that drops nothing (no share, no floor, every level,
/// `Floor::All`), merged under the Δ map's cut.
fn every_node(ix: &SlimIndex, from: &str, to: &str, path: &str, cell: &Cell) -> Value {
    let q = |cell: Cell| -> Query {
        serde_json::from_value(json!({"id": "", "from": from, "to": to, "path": path, "cell": cell})).unwrap()
    };
    let pool = rayon::ThreadPoolBuilder::new().num_threads(2).build().unwrap();
    let c = compile(ix, &q(Cell { depth: Some(64), ..Cell::default() }), 2).unwrap();
    let (ga, gb) = (AtomicU64::new(0), AtomicU64::new(0));
    let (a, _, _) = shard_pass(ix, &c, (0, ix.n_o()), Floor::All, &pool, &ga, &gb).unwrap();
    let tree = merge(vec![a], &cell.cut(c.dp).unwrap(), &c.path, true);
    assert_eq!(tree.capped, None, "{from} {to} {path:?} {cell:?}: past max_nodes");
    let mut v = json!({"total": {"bytes": tree.total[0], "objects": tree.total[1], "bytes_to": tree.total[2], "objects_to": tree.total[3]}, "nodes": tree.nodes, "tree": tree.root});
    if let Some(g) = tree.delta_total {
        v["delta_total"] = json!(g);
    }
    v
}

#[test]
fn fixtures_through_vmd() {
    let d = scratch("fixtures");
    let mut tenants = Vec::new();
    let mut ixs = Vec::new();
    for gen in GENS {
        let ix = pack(&fixtures().join(gen), &d.join(format!("{gen}.fsb")));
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
        ixs.push(ix);
    }
    let call = server(&d, tenants);
    let mut golden = Vec::new();
    let mut checked = 0;
    // Chunks of 64K rows (each fixture's pass one chunk), then of 16 (chunk edges everywhere: nodes split across them,
    // decided only once summed).
    for chunk in ["65536", "16"] {
        std::env::set_var("FSB_CHUNK_MIN", chunk);
        for (gen, ix) in GENS.iter().zip(&ixs) {
            for (i, from) in DATES.iter().enumerate() {
                for to in &DATES[i + 1..] {
                    for path in PATHS {
                        for s in SHARES {
                            for depth in [None, Some(1u8)] {
                                let cell = Cell { share_log2: Some(s), depth, max_nodes: Some(4096), measure: Measure::Delta, ..Cell::default() };
                                let rq = json!({"pins": {}, "from": from, "to": to, "path": path, "cell": cell});
                                let answers: Vec<Value> = [gen.to_string(), format!("{gen}-l3"), format!("{gen}-p3")]
                                    .iter()
                                    .map(|t| {
                                        let (st, b) = call(t, "/v1/view", rq.clone());
                                        assert_eq!(st, 200, "{t} {rq}: {b}");
                                        answer_of(&b)
                                    })
                                    .collect();
                                assert_eq!([&answers[1], &answers[2]], [&answers[0], &answers[0]], "{gen} {rq}: the shard layouts differ");
                                let mut want = every_node(ix, from, to, path, &cell);
                                want["cell"] = serde_json::to_value(cell).unwrap();
                                assert_eq!(answers[0], want, "{gen} {rq}: vmd against every node's sums");
                                checked += 1;
                                let t = &answers[0]["total"];
                                let absent = ["bytes", "objects", "bytes_to", "objects_to"].iter().all(|k| t[k] == json!(0));
                                if chunk == "65536" && PINNED.contains(&s) && !absent {
                                    golden.push(json!({"gen": gen, "from": from, "to": to, "path": path, "answer": answers[0]}));
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    assert_eq!(checked, 2 * GENS.len() * 3 * PATHS.len() * SHARES.len() * 2);
    let text = format!("{{\"cases\": [\n{}\n]}}\n", golden.iter().map(|c| c.to_string()).collect::<Vec<_>>().join(",\n"));
    if std::env::var("VM_DELTA_GOLDEN").as_deref() == Ok("write") {
        std::fs::create_dir_all(golden_path().parent().unwrap()).unwrap();
        std::fs::write(golden_path(), &text).unwrap();
    }
    let pinned: Value = serde_json::from_str(&std::fs::read_to_string(golden_path()).unwrap()).unwrap();
    assert_eq!(pinned, json!({"cases": golden}), "vmd's answers differ from {}", golden_path().display());
}
