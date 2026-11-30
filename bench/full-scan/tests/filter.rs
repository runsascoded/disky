//! A search's lists through `vmd`'s `/v1/view` (specs/vm-mode.md §4.2: `matched`, `match_count`, `matches_capped`,
//! `excluded`, and `matched: true` on each drawn node that is a match root):
//! - a hand-made generation, root for root (simple, anchored, path terms, AND, OR, NOT, negatives alone, a diff), over
//!   one pack, 3 logical shards and 3 physical shard packs, in chunks of 64K rows and of one row: every layout's answer
//!   equal;
//! - a deep match root (`deep_match_root_rebases`): the rebased rule inside it (specs/vm-mode.md §2.2), node for node,
//!   under every cell form, in a view, a diff and a capped view, over every layout and merged across HTTP;
//! - the repo's interval-store fixtures (`g2`, `g7`): every case over every layout equal, its roots and excluded paths
//!   (the flat answer's) equal to a brute force over the store's object rows (the query on each object's path prefixes),
//!   its drawn roots marked (a view of the folder also as a union member's read: its floor twin); and the cases' answers
//!   pinned in `site/functions/_lib/fixtures/vm-filter/answers.json`,
//!   which the site's `vmFilter.test.ts` holds the index reader's filtered bodies to. `VM_FILTER_GOLDEN=write` rewrites
//!   it; when it differs, each case's line is printed (`VM_FILTER_GOLDEN <line>`) before the test fails.

mod common;

use std::collections::{BTreeMap, HashSet};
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

const KEY_ENV: &str = "VMD_KEY_FILTER_TEST";

/// A fresh scratch dir under cargo's per-target tmp.
fn scratch(name: &str) -> PathBuf {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join("filter").join(name);
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

/// A generation of two scans (`s1` at 100, `s2` at 200) from object versions `(path, vf, vt, size)`, with a directory
/// row for every folder above them (the loader's structure; a slim pack's sums are its objects').
fn generation(dir: &Path, objects: &[(&str, i64, i64, i64)]) -> PathBuf {
    std::fs::create_dir_all(dir.join("served")).unwrap();
    std::fs::write(dir.join("scans.json"), r#"{"scans": [{"id": "s1", "ts": 100}, {"id": "s2", "ts": 200}]}"#).unwrap();
    let mut rows: Vec<(i32, String, i64, i64, &str, i64, i64)> = Vec::new();
    let mut dirs: HashSet<String> = HashSet::new();
    for &(p, vf, vt, size) in objects {
        let segs: Vec<&str> = p.split('/').collect();
        rows.push((segs.len() as i32, p.to_string(), vf, vt, "file", size, 1));
        for k in 1..segs.len() {
            let d = segs[..k].join("/");
            if dirs.insert(d.clone()) {
                rows.push((k as i32, d, 100, OPEN, "dir", 0, 0));
            }
        }
    }
    rows.sort_by(|x, y| (x.0, &x.1, x.2).cmp(&(y.0, &y.1, y.2)));
    let i64s = |f: &dyn Fn(&(i32, String, i64, i64, &str, i64, i64)) -> i64| -> ArrayRef { Arc::new(Int64Array::from(rows.iter().map(f).collect::<Vec<_>>())) };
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

/// `gen`'s class columns, numbered from 2 (as `delta.rs`'s: no case asks for a class).
fn fixture_classes(gen: &Path) -> ClassCols {
    let f = File::open(gen.join("served/path.parquet")).unwrap();
    let names: Vec<String> = ParquetRecordBatchReaderBuilder::try_new(f).unwrap().schema().fields().iter().map(|f| f.name().clone()).collect();
    classes::region(&names).unwrap().into_iter().enumerate().map(|(i, c)| (i as u8 + 2, c)).collect()
}

/// `gen` served three ways under `name`: one pack, 3 logical shards (`-l3`), 3 physical shard packs (`-p3`).
fn tenants(gen: &Path, d: &Path, name: &str) -> Vec<Value> {
    let idx = load(&store::open(gen).unwrap(), Some(fixture_classes(gen).as_slice())).unwrap();
    let ix = SlimIndex::from_index(&idx).unwrap();
    let whole = d.join(format!("{name}.fsb"));
    ix.write(&whole).unwrap();
    let n = ix.n_o();
    let parts: Vec<PathBuf> = (0..3)
        .map(|i| {
            let f = d.join(format!("{name}-{i}-of-3.fsb"));
            ix.slice(n * i / 3, n * (i + 1) / 3, i as u64, 3).unwrap().write(&f).unwrap();
            f
        })
        .collect();
    vec![
        json!({"name": name, "pack": whole, "key_env": KEY_ENV, "prefault": false}),
        json!({"name": format!("{name}-l3"), "pack": whole, "shards": 3, "key_env": KEY_ENV, "prefault": false}),
        json!({"name": format!("{name}-p3"), "packs": parts, "key_env": KEY_ENV, "prefault": false}),
    ]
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

/// The paths of a tree's nodes marked `matched` (the root's: `path`), sorted.
fn marked(t: &Value, path: &str) -> Vec<String> {
    let mut out = Vec::new();
    fn walk(n: &Value, p: &str, out: &mut Vec<String>) {
        if n["matched"] == json!(true) {
            out.push(p.to_string());
        }
        for c in n["children"].as_array().into_iter().flatten() {
            if c["folded"].is_null() {
                let name = c["name"].as_str().unwrap();
                walk(c, &if p.is_empty() { name.to_string() } else { format!("{p}/{name}") }, out);
            }
        }
    }
    walk(t, path, &mut out);
    out.sort();
    out
}

/// The paths of a tree's named nodes (not `(other)`s), the root's `path` among them.
fn drawn(t: &Value, path: &str) -> HashSet<String> {
    let mut out = HashSet::new();
    fn walk(n: &Value, p: &str, out: &mut HashSet<String>) {
        out.insert(p.to_string());
        for c in n["children"].as_array().into_iter().flatten() {
            if c["folded"].is_null() {
                let name = c["name"].as_str().unwrap();
                walk(c, &if p.is_empty() { name.to_string() } else { format!("{p}/{name}") }, out);
            }
        }
    }
    walk(t, path, &mut out);
    out
}

/// A search's lists from an answer, and the drawn nodes it marks.
fn lists(b: &Value, path: &str) -> Value {
    let mut v = json!({"matched": b["matched"], "match_count": b["match_count"], "marked": marked(&b["tree"], path)});
    for k in ["matches_capped", "excluded", "excluded_capped"] {
        if !b[k].is_null() {
            v[k] = b[k].clone();
        }
    }
    v
}

fn sub(text: &str) -> Value {
    json!({"kind": "sub", "text": text})
}

/// `(OR of ANDs) AND NOT (any of …)`, as the Worker's `QueryAst`.
fn ast(alts: Vec<Vec<Value>>, neg: Vec<Value>) -> Value {
    json!({"alts": alts, "neg": neg})
}

fn root(path: &str, bytes: u64, objects: u64) -> Value {
    json!({"path": path, "bytes": bytes, "objects": objects})
}

fn root2(path: &str, a: [u64; 2], b: [u64; 2], on: u8) -> Value {
    json!({"path": path, "bytes": a[0], "objects": a[1], "bytes_to": b[0], "objects_to": b[1], "on": on})
}

#[test]
fn hand_made() {
    let d = scratch("hand");
    let gen = generation(
        &d.join("gen"),
        &[
            ("bk/ckpt/a.bin", 100, OPEN, 100),
            ("bk/ckpt/tmp/x.bin", 100, OPEN, 50),
            ("bk/ckpt/tmp/y.bin", 100, 200, 30),
            ("bk/data/x.parquet", 100, OPEN, 1000),
            ("bk/old-ckpt/f", 100, 200, 60),
            ("bk/only/ckpt/tmp/k", 100, OPEN, 20),
            ("bk/runs/r1/ckpt-1.pt", 100, OPEN, 400),
            ("bk/runs/r1/ckpt-2.pt", 200, OPEN, 300),
            ("bk/runs/r1/log.txt", 100, OPEN, 10),
            ("bk/runs/r2/ckpt/z.bin", 100, OPEN, 200),
            ("bk/tmp/ckpt/q.bin", 100, OPEN, 70),
            ("bk/tmp/w.bin", 100, OPEN, 5),
        ],
    );
    let call = server(&d, tenants(&gen, &d, "t"));
    // Every node drawn: a share of 2^-16 of a few KB.
    let ask = |scans: Value, path: &str, q: Value| -> Value {
        let mut rq = json!({"pins": {}, "path": path, "q": q, "cell": {"share_log2": 16, "atten_log2": 1, "max_nodes": 4096}});
        for (k, v) in scans.as_object().unwrap() {
            rq[k.as_str()] = v.clone();
        }
        let mut got = Vec::new();
        for chunk in ["65536", "1"] {
            std::env::set_var("FSB_CHUNK_MIN", chunk);
            for t in ["t", "t-l3", "t-p3"] {
                let (s, b) = call(t, "/v1/view", rq.clone());
                assert_eq!(s, 200, "{t} {rq}: {b}");
                got.push(lists(&b, path));
            }
        }
        std::env::remove_var("FSB_CHUNK_MIN");
        for g in &got[1..] {
            assert_eq!(g, &got[0], "{rq}: the layouts differ");
        }
        got.swap_remove(0)
    };
    let s1 = json!({"scan": "s1"});
    // A name term: the outermost paths holding it in a segment (`ckpt-1.pt`, an object, is its own root; `ckpt-2.pt`
    // isn't live at `s1`), each at the bytes and objects under it; heaviest first.
    assert_eq!(
        ask(s1.clone(), "", ast(vec![vec![sub("ckpt")]], vec![])),
        json!({
            "matched": [
                root("bk/runs/r1/ckpt-1.pt", 400, 1), root("bk/runs/r2/ckpt", 200, 1), root("bk/ckpt", 180, 3),
                root("bk/tmp/ckpt", 70, 1), root("bk/old-ckpt", 60, 1), root("bk/only/ckpt", 20, 1),
            ],
            "match_count": {"count": 6, "bytes": 930, "objects": 8},
            "excluded": [],
            "marked": ["bk/ckpt", "bk/old-ckpt", "bk/only/ckpt", "bk/runs/r1/ckpt-1.pt", "bk/runs/r2/ckpt", "bk/tmp/ckpt"],
        })
    );
    // Anchored: a whole segment.
    let exact = json!({"kind": "sub", "text": "ckpt", "start": true, "end": true});
    assert_eq!(
        ask(s1.clone(), "", ast(vec![vec![exact]], vec![])),
        json!({
            "matched": [root("bk/runs/r2/ckpt", 200, 1), root("bk/ckpt", 180, 3), root("bk/tmp/ckpt", 70, 1), root("bk/only/ckpt", 20, 1)],
            "match_count": {"count": 4, "bytes": 470, "objects": 6},
            "excluded": [],
            "marked": ["bk/ckpt", "bk/only/ckpt", "bk/runs/r2/ckpt", "bk/tmp/ckpt"],
        })
    );
    // Path terms: a segment ending `r2` then one starting `ckpt`; `^tmp/ck`, a segment `tmp` then one starting `ck`.
    assert_eq!(
        ask(s1.clone(), "", ast(vec![vec![sub("r2/ckpt")]], vec![])),
        json!({"matched": [root("bk/runs/r2/ckpt", 200, 1)], "match_count": {"count": 1, "bytes": 200, "objects": 1}, "excluded": [], "marked": ["bk/runs/r2/ckpt"]})
    );
    assert_eq!(
        ask(s1.clone(), "", ast(vec![vec![json!({"kind": "sub", "text": "tmp/ck", "start": true})]], vec![])),
        json!({"matched": [root("bk/tmp/ckpt", 70, 1)], "match_count": {"count": 1, "bytes": 70, "objects": 1}, "excluded": [], "marked": ["bk/tmp/ckpt"]})
    );
    // AND: the outermost paths holding both, wherever each term is.
    assert_eq!(
        ask(s1.clone(), "", ast(vec![vec![sub("ckpt"), sub("tmp")]], vec![])),
        json!({
            "matched": [root("bk/ckpt/tmp", 80, 2), root("bk/tmp/ckpt", 70, 1), root("bk/only/ckpt/tmp", 20, 1)],
            "match_count": {"count": 3, "bytes": 170, "objects": 4},
            "excluded": [],
            "marked": ["bk/ckpt/tmp", "bk/only/ckpt/tmp", "bk/tmp/ckpt"],
        })
    );
    // OR.
    assert_eq!(
        ask(s1.clone(), "", ast(vec![vec![sub("data")], vec![sub("r1")]], vec![])),
        json!({
            "matched": [root("bk/data", 1000, 1), root("bk/runs/r1", 410, 2)],
            "match_count": {"count": 2, "bytes": 1410, "objects": 3},
            "excluded": [],
            "marked": ["bk/data", "bk/runs/r1"],
        })
    );
    // NOT: a root's totals less its excluded paths (the outermost ones under it a negative holds); `bk/only/ckpt`, whose
    // one object is excluded, is still a root, at 0; `bk/tmp/ckpt` is no root (its path holds `tmp`), nor excluded.
    assert_eq!(
        ask(s1.clone(), "", ast(vec![vec![sub("ckpt")]], vec![sub("tmp")])),
        json!({
            "matched": [
                root("bk/runs/r1/ckpt-1.pt", 400, 1), root("bk/runs/r2/ckpt", 200, 1), root("bk/ckpt", 100, 1),
                root("bk/old-ckpt", 60, 1), root("bk/only/ckpt", 0, 0),
            ],
            "match_count": {"count": 5, "bytes": 760, "objects": 4},
            "excluded": ["bk/ckpt/tmp", "bk/only/ckpt/tmp"],
            "marked": ["bk/ckpt", "bk/old-ckpt", "bk/runs/r1/ckpt-1.pt", "bk/runs/r2/ckpt"],
        })
    );
    // Negatives alone: the folder is the one root (the tree's own root marked).
    assert_eq!(
        ask(s1.clone(), "bk", ast(vec![vec![]], vec![sub("tmp")])),
        json!({
            "matched": [root("bk", 1770, 6)],
            "match_count": {"count": 1, "bytes": 1770, "objects": 6},
            "excluded": ["bk/ckpt/tmp", "bk/only/ckpt/tmp", "bk/tmp"],
            "marked": ["bk"],
        })
    );
    // A query the folder's path matches: the folder is the one root.
    assert_eq!(
        ask(s1.clone(), "bk/runs/r1", ast(vec![vec![sub("r1")]], vec![])),
        json!({"matched": [root("bk/runs/r1", 410, 2)], "match_count": {"count": 1, "bytes": 410, "objects": 2}, "excluded": [], "marked": ["bk/runs/r1"]})
    );
    // A diff: each root's sides, and where it holds a live object (`on`: 1 `from`, 2 `to`); listed and summed at its
    // `to` sums where it has them (`bk/old-ckpt` at its `from` ones), heaviest first. No excluded list.
    let diff = json!({"from": "s1", "to": "s2"});
    assert_eq!(
        ask(diff.clone(), "", ast(vec![vec![sub("ckpt")]], vec![])),
        json!({
            "matched": [
                root2("bk/runs/r1/ckpt-1.pt", [400, 1], [400, 1], 3), root2("bk/runs/r1/ckpt-2.pt", [0, 0], [300, 1], 2),
                root2("bk/runs/r2/ckpt", [200, 1], [200, 1], 3), root2("bk/ckpt", [180, 3], [150, 2], 3),
                root2("bk/tmp/ckpt", [70, 1], [70, 1], 3), root2("bk/old-ckpt", [60, 1], [0, 0], 1),
                root2("bk/only/ckpt", [20, 1], [20, 1], 3),
            ],
            "match_count": {"count": 7, "bytes": 1200, "objects": 8},
            "marked": ["bk/ckpt", "bk/old-ckpt", "bk/only/ckpt", "bk/runs/r1/ckpt-1.pt", "bk/runs/r1/ckpt-2.pt", "bk/runs/r2/ckpt", "bk/tmp/ckpt"],
        })
    );
    // …with a negative: `bk/only/ckpt` holds only excluded objects, on both sides.
    assert_eq!(
        ask(diff, "", ast(vec![vec![sub("ckpt")]], vec![sub("tmp")])),
        json!({
            "matched": [
                root2("bk/runs/r1/ckpt-1.pt", [400, 1], [400, 1], 3), root2("bk/runs/r1/ckpt-2.pt", [0, 0], [300, 1], 2),
                root2("bk/runs/r2/ckpt", [200, 1], [200, 1], 3), root2("bk/ckpt", [100, 1], [100, 1], 3),
                root2("bk/old-ckpt", [60, 1], [0, 0], 1), root2("bk/only/ckpt", [0, 0], [0, 0], 3),
            ],
            "match_count": {"count": 6, "bytes": 1060, "objects": 5},
            "marked": ["bk/ckpt", "bk/old-ckpt", "bk/runs/r1/ckpt-1.pt", "bk/runs/r1/ckpt-2.pt", "bk/runs/r2/ckpt"],
        })
    );
    // No search: no lists.
    let (s, b) = call("t", "/v1/view", json!({"pins": {}, "scan": "s1", "path": "", "cell": {"share_log2": 16, "atten_log2": 1}}));
    assert_eq!((s, b.get("matched"), b.get("match_count"), marked(&b["tree"], "")), (200, None, None, Vec::<String>::new()));
}

/// A tree's named nodes (the root's `path` among them), in path order.
fn drawn_sorted(t: &Value, path: &str) -> Vec<String> {
    let mut v: Vec<String> = drawn(t, path).into_iter().collect();
    v.sort();
    v
}

/// The rebased rule under a name filter (specs/vm-mode.md §2.2): inside a match root, a node is drawn against the
/// threshold attenuated from the root's depth, as the index reader draws a filtered view (`view.ts` `rebasedThreshold`),
/// and only under its drawn root; the roots and their ancestors keep the folder's. `bk/a/b/c/ckpt`, a root five levels
/// down (2,100 B of the 8,000 the query holds on), holds `x` (1,100 B) and `y/q/r/2.bin` (1,000 B, 1,200 B at `s2`):
/// under a share of 2^-6, halving per level, `x` needs 4,000 B attenuated from the folder and 125 B from its root, and
/// `2.bin`, nine levels down, is past the folder's plain window (seven levels) but four below its root. Every cell form
/// (`share_log2`, `share`, and `floor_bytes` with the window a union member's read sends), with a negative that holds
/// nowhere (every frame under the roots undecided), a diff, a capped view, over one pack, logical and physical shards, in
/// chunks of 64K rows and of one, and the physical shards merged across HTTP (`/v1/shard`, `/v1/merge`).
#[test]
fn deep_match_root_rebases() {
    let d = scratch("rebase");
    let gen = generation(
        &d.join("gen"),
        &[
            ("bk/a/b/c/ckpt/x/1.bin", 100, OPEN, 1000),
            ("bk/a/b/c/ckpt/x/small.bin", 100, OPEN, 100),
            ("bk/a/b/c/ckpt/y/q/r/2.bin", 100, 200, 1000),
            ("bk/a/b/c/ckpt/y/q/r/2.bin", 200, OPEN, 1200),
            ("bk/a/other.bin", 100, OPEN, 50),
            ("bk/ckpt/big.bin", 100, OPEN, 5900),
            ("bk/data/z.bin", 100, OPEN, 100_000),
        ],
    );
    let call = server(&d, tenants(&gen, &d, "t"));
    // Every layout's answer to `rq`, equal; and the physical shards' merged across HTTP, the same tree.
    let ask = |rq: Value| -> Value {
        let mut got: Vec<Value> = Vec::new();
        for chunk in ["65536", "1"] {
            std::env::set_var("FSB_CHUNK_MIN", chunk);
            for t in ["t", "t-l3", "t-p3"] {
                let (s, b) = call(t, "/v1/view", rq.clone());
                assert_eq!(s, 200, "{t} {rq}: {b}");
                got.push(b);
            }
            let answers: Vec<Value> = (0..3)
                .map(|i| {
                    let mut sh = rq.clone();
                    sh["shard"] = json!(i);
                    sh["floor"] = json!("local");
                    let (s, b) = call("t-p3", "/v1/shard", sh);
                    assert_eq!(s, 200, "shard {i} {rq}: {b}");
                    b["answer"].clone()
                })
                .collect();
            let m = json!({"answers": answers, "path": rq["path"], "cell": rq["cell"], "diff": rq.get("from").is_some(), "search": rq.get("q").is_some()});
            let (s, b) = call("t-p3", "/v1/merge", m);
            assert_eq!((s, &b["tree"], &b["nodes"]), (200, &got[0]["tree"], &got[0]["nodes"]), "{rq}: merged across HTTP");
        }
        std::env::remove_var("FSB_CHUNK_MIN");
        let strip = |b: &Value| json!({"tree": b["tree"], "nodes": b["nodes"], "total": b["total"], "cell": b["cell"], "capped": b["capped"], "q_rebased": b["q_rebased"]});
        for b in &got[1..] {
            assert_eq!(strip(b), strip(&got[0]), "{rq}: the layouts differ");
        }
        got.swap_remove(0)
    };
    let ckpt = ast(vec![vec![sub("ckpt")]], vec![]);
    let ckpt_not_tmp = ast(vec![vec![sub("ckpt")]], vec![sub("tmp")]);
    let rq = |scans: Value, path: &str, q: &Value, cell: Value| -> Value {
        let mut r = json!({"pins": {}, "path": path, "q": q, "cell": cell});
        for (k, v) in scans.as_object().unwrap() {
            r[k.as_str()] = v.clone();
        }
        r
    };
    let deep: Vec<String> = [
        "", "bk", "bk/a", "bk/a/b", "bk/a/b/c", "bk/a/b/c/ckpt", "bk/a/b/c/ckpt/x", "bk/a/b/c/ckpt/x/1.bin", "bk/a/b/c/ckpt/y",
        "bk/a/b/c/ckpt/y/q", "bk/a/b/c/ckpt/y/q/r", "bk/a/b/c/ckpt/y/q/r/2.bin", "bk/ckpt", "bk/ckpt/big.bin",
    ]
    .map(String::from)
    .to_vec();
    let cells = [
        json!({"share_log2": 6, "atten_log2": 1}),
        json!({"share": [1, 64], "atten_log2": 1}),
        // A union member's read: the composite's threshold as a floor, in the window the Worker sends with a name filter
        // (`vmRequest`: twice the plain one, `2 · (1 + ⌈6 / 1⌉)`).
        json!({"floor_bytes": 125, "atten_log2": 1, "depth": 14}),
    ];
    for q in [&ckpt, &ckpt_not_tmp] {
        for cell in &cells {
            for scans in [json!({"scan": "s1"}), json!({"from": "s1", "to": "s2"})] {
                let b = ask(rq(scans.clone(), "", q, cell.clone()));
                let total = if scans.get("scan").is_some() { json!({"bytes": 8000, "objects": 4}) } else { json!({"bytes": 8000, "objects": 4, "bytes_to": 8200, "objects_to": 4}) };
                assert_eq!(
                    (drawn_sorted(&b["tree"], ""), &b["nodes"], &b["total"], &b["q_rebased"]),
                    (deep.clone(), &json!(deep.len() - 1), &total, &json!(true)),
                    "{q} {cell} {scans}"
                );
            }
        }
    }
    // The folder its one match root: both rules are the folder's (2,100 B, so `x/small.bin` clears its 66 B too).
    let b = ask(rq(json!({"scan": "s1"}), "bk/a/b/c/ckpt", &ckpt, cells[0].clone()));
    assert_eq!(
        drawn_sorted(&b["tree"], "bk/a/b/c/ckpt"),
        ["", "/x", "/x/1.bin", "/x/small.bin", "/y", "/y/q", "/y/q/r", "/y/q/r/2.bin"].map(|p| format!("bk/a/b/c/ckpt{p}")).to_vec()
    );
    // Past `max_nodes` (13 drawn at 2^-6) the share doubles: at 2^-5 the root (2,100 B) is under its level's 4,000 B, and
    // nothing inside it is drawn.
    let b = ask(rq(json!({"scan": "s1"}), "", &ckpt, json!({"share_log2": 6, "atten_log2": 1, "max_nodes": 10})));
    assert_eq!(
        (drawn_sorted(&b["tree"], ""), &b["nodes"], &b["capped"], &b["cell"]),
        (
            ["", "bk", "bk/a", "bk/a/b", "bk/a/b/c", "bk/ckpt", "bk/ckpt/big.bin"].map(String::from).to_vec(),
            &json!(6),
            &json!(true),
            &json!({"share_log2": 5, "atten_log2": 1, "depth": 14, "max_nodes": 10})
        )
    );
    // No search: no marker, and the folder's rule over every object (108,050 B: `bk/ckpt/big.bin` is under its 6,753 B).
    let b = ask(json!({"pins": {}, "scan": "s1", "path": "", "cell": cells[0]}));
    assert_eq!(
        (drawn_sorted(&b["tree"], ""), b.get("q_rebased")),
        (["", "bk", "bk/ckpt", "bk/data", "bk/data/z.bin"].map(String::from).to_vec(), None)
    );
}

// --- the interval-store fixtures ----------------------------------------------------------------------------------

fn fixtures() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/iv/interval-store")
}

fn golden_path() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../site/functions/_lib/fixtures/vm-filter/answers.json")
}

/// A query as the search box takes it (the indexed-only `plain` syntax) and the `QueryAst` the Worker parses it into.
fn queries(gen: &str) -> Vec<(&'static str, Value)> {
    let m = |text: &str, start: bool, end: bool| {
        let mut v = sub(text);
        if start {
            v["start"] = json!(true);
        }
        if end {
            v["end"] = json!(true);
        }
        v
    };
    match gen {
        "g7" => vec![
            ("ckpt", ast(vec![vec![sub("ckpt")]], vec![])),
            ("tmp", ast(vec![vec![sub("tmp")]], vec![])),
            ("ttl", ast(vec![vec![sub("ttl")]], vec![])),
            ("key", ast(vec![vec![sub("key")]], vec![])),
            ("^ckpt$", ast(vec![vec![m("ckpt", true, true)]], vec![])),
            ("^step", ast(vec![vec![m("step", true, false)]], vec![])),
            (".bin$", ast(vec![vec![m(".bin", false, true)]], vec![])),
            ("run-a/ckpt", ast(vec![vec![sub("run-a/ckpt")]], vec![])),
            ("ckpt tmp", ast(vec![vec![sub("ckpt"), sub("tmp")]], vec![])),
            ("ckpt|safetensors", ast(vec![vec![sub("ckpt")], vec![sub("safetensors")]], vec![])),
            ("ckpt -tmp", ast(vec![vec![sub("ckpt")]], vec![sub("tmp")])),
            ("-tmp", ast(vec![vec![]], vec![sub("tmp")])),
            ("bin -ttl -final", ast(vec![vec![sub("bin")]], vec![sub("ttl"), sub("final")])),
        ],
        _ => vec![
            ("big", ast(vec![vec![sub("big")]], vec![])),
            ("deep|split", ast(vec![vec![sub("deep")], vec![sub("split")]], vec![])),
            ("f12 -f120", ast(vec![vec![sub("f12")]], vec![sub("f120")])),
            ("^s$", ast(vec![vec![m("s", true, true)]], vec![])),
            ("split -u0", ast(vec![vec![sub("split")]], vec![sub("u0")])),
        ],
    }
}

/// The scans and folders each fixture's cases ask: views, then diffs.
fn cases(gen: &str) -> (Vec<&'static str>, Vec<(&'static str, &'static str)>, Vec<&'static str>) {
    match gen {
        "g7" => (vec!["2026-09-30T0008"], vec![("2026-09-30T0007", "2026-09-30T0008"), ("2026-09-30T0008", "2026-09-30T0009")], vec!["", "bk", "bk/tmp", "bk/runs"]),
        _ => (vec!["2026-09-30T0007", "2026-09-30T0009"], vec![("2026-09-30T0007", "2026-09-30T0008")], vec!["", "bk", "bk/m"]),
    }
}

/// The shares the cases are drawn at (`share_log2`; `minArea / (w · h)` as an exact power of 2: 64 × 64 and 256 × 256
/// at 16 px²).
const SHARES: [u8; 2] = [8, 12];

/// A store's object versions `(path, vf, vt, size)` (its `path` sort's object rows, and the objects kept in its
/// directories' rows) and its scans' stamps.
fn objects(gen: &Path) -> (Vec<(String, i64, i64, u64)>, BTreeMap<String, i64>) {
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

/// Whether a matcher holds on a lowercase path: anywhere, or anchored to a segment's start / end.
fn holds(m: &Value, lp: &str) -> bool {
    let hay = format!("/{lp}/");
    let start = if m["start"] == json!(true) { "/" } else { "" };
    let end = if m["end"] == json!(true) { "/" } else { "" };
    hay.contains(&format!("{start}{}{end}", m["text"].as_str().unwrap().to_lowercase()))
}

/// A search's roots and excluded paths by brute force: per object live on a side, its path's prefixes from the folder
/// down; its root the first where the positive part and the query hold, counted there when the query holds on the
/// object, else excluded at the first prefix below the root where it doesn't. Rows as the flat answer's: roots
/// `[path, bytes, objects, bytes_to, objects_to, excluded, excluded_to]`, excluded `[path, bytes, objects, bytes_to,
/// objects_to]`, in path order.
fn brute(objs: &[(String, i64, i64, u64)], sides: &[i64], folder: &str, q: &Value) -> (Value, Value) {
    let pos = |lp: &str| q["alts"].as_array().unwrap().iter().any(|g| g.as_array().unwrap().iter().all(|m| holds(m, lp)));
    let neg = |lp: &str| q["neg"].as_array().unwrap().iter().any(|m| holds(m, lp));
    let expr = |lp: &str| pos(lp) && !neg(lp);
    let dp = if folder.is_empty() { 0 } else { folder.split('/').count() };
    let mut roots: BTreeMap<Vec<String>, [u64; 6]> = BTreeMap::new();
    let mut excl: BTreeMap<Vec<String>, [u64; 4]> = BTreeMap::new();
    for (p, vf, vt, size) in objs {
        if !folder.is_empty() && !p.starts_with(&format!("{folder}/")) {
            continue;
        }
        let segs: Vec<&str> = p.split('/').collect();
        let prefix = |k: usize| segs[..k].join("/").to_lowercase();
        let Some(rk) = (dp..=segs.len()).find(|&k| pos(&prefix(k)) && expr(&prefix(k))) else { continue };
        let rpath: Vec<String> = segs[..rk].iter().map(|s| s.to_string()).collect();
        for (side, &ts) in sides.iter().enumerate() {
            if !(*vf <= ts && ts < *vt) {
                continue;
            }
            let r = roots.entry(rpath.clone()).or_default();
            if expr(&prefix(segs.len())) {
                r[side * 2] += size;
                r[side * 2 + 1] += 1;
            } else {
                r[4 + side] += 1;
                let ek = (rk + 1..=segs.len()).find(|&k| !expr(&prefix(k))).unwrap();
                let e = excl.entry(segs[..ek].iter().map(|s| s.to_string()).collect()).or_default();
                e[side * 2] += size;
                e[side * 2 + 1] += 1;
            }
        }
    }
    let roots: Vec<Value> = roots.into_iter().map(|(p, v)| json!([p.join("/"), v[0], v[1], v[2], v[3], v[4], v[5]])).collect();
    let excl: Vec<Value> = excl.into_iter().map(|(p, v)| json!([p.join("/"), v[0], v[1], v[2], v[3]])).collect();
    (json!(roots), json!(excl))
}

/// An answer's deterministic part (no timing, tenant or echoes but `cell`).
fn answer_of(b: &Value) -> Value {
    let mut a = json!({"cell": b["cell"], "total": b["total"], "nodes": b["nodes"], "tree": b["tree"], "matched": b["matched"], "match_count": b["match_count"]});
    for k in ["capped", "matches_capped", "excluded", "excluded_capped"] {
        if !b[k].is_null() {
            a[k] = b[k].clone();
        }
    }
    a
}

#[test]
fn fixtures_through_vmd() {
    let d = scratch("fixtures");
    let gens = ["g2", "g7"];
    let mut all = Vec::new();
    for g in gens {
        all.extend(tenants(&fixtures().join(g), &d, g));
    }
    let call = server(&d, all);
    let mut golden: Vec<Value> = Vec::new();
    let mut checked = 0;
    let mut with_roots = 0;
    let mut with_excluded = 0;
    for chunk in ["65536", "16"] {
        std::env::set_var("FSB_CHUNK_MIN", chunk);
        for g in gens {
            let (objs, stamps) = objects(&fixtures().join(g));
            let (views, diffs, paths) = cases(g);
            let asks: Vec<(Value, Vec<i64>)> = views
                .iter()
                .map(|s| (json!({"scan": s}), vec![stamps[*s]]))
                .chain(diffs.iter().map(|(a, b)| (json!({"from": a, "to": b}), vec![stamps[*a], stamps[*b]])))
                .collect();
            for (scans, sides) in &asks {
                for path in &paths {
                    for (text, q) in queries(g) {
                        // Diffs at the coarser share only. A view of the folder at it has a floor twin after it.
                        let mut cells: Vec<Value> = SHARES
                            .iter()
                            .filter(|&&s| sides.len() == 1 || s == SHARES[0])
                            .map(|s| json!({"share_log2": s, "atten_log2": 1, "max_nodes": 4096}))
                            .collect();
                        let mut next = 0;
                        while next < cells.len() {
                            let cell = cells[next].clone();
                            next += 1;
                            let mut rq = json!({"pins": {}, "path": path, "q": q, "cell": cell, "flat": true});
                            for (k, v) in scans.as_object().unwrap() {
                                rq[k.as_str()] = v.clone();
                            }
                            let answers: Vec<Value> = [g.to_string(), format!("{g}-l3"), format!("{g}-p3")]
                                .iter()
                                .map(|t| {
                                    let (st, b) = call(t, "/v1/view", rq.clone());
                                    assert_eq!(st, 200, "{t} {rq}: {b}");
                                    b
                                })
                                .collect();
                            let ans: Vec<Value> = answers.iter().map(|b| json!([answer_of(b), b["answer"]])).collect();
                            assert_eq!([&ans[1], &ans[2]], [&ans[0], &ans[0]], "{g} {rq}: the shard layouts differ");
                            // Without the flat answer, each shard sends only the roots the lists may need (the rest
                            // counted): the same answer.
                            let mut lean = rq.clone();
                            lean.as_object_mut().unwrap().remove("flat");
                            for t in [g.to_string(), format!("{g}-l3"), format!("{g}-p3")] {
                                let (st, b) = call(&t, "/v1/view", lean.clone());
                                assert_eq!((st, answer_of(&b)), (200, answer_of(&answers[0])), "{t} {lean}: the listed roots differ from every root's lists");
                            }
                            let b = &answers[0];
                            // The roots and excluded paths: the brute force's.
                            let (roots, excl) = brute(&objs, sides, path, &q);
                            let flat = &b["answer"];
                            let got = (flat.get("roots").cloned().unwrap_or(json!([])), flat.get("excluded").cloned().unwrap_or(json!([])));
                            assert_eq!(got, (roots.clone(), excl.clone()), "{g} {rq}: against the brute force");
                            // The drawn nodes marked: exactly the drawn ones that are roots.
                            let root_paths: HashSet<String> = roots.as_array().unwrap().iter().map(|r| r[0].as_str().unwrap().to_string()).collect();
                            let mut want: Vec<String> = drawn(&b["tree"], path).intersection(&root_paths).cloned().collect();
                            want.sort();
                            assert_eq!(marked(&b["tree"], path), want, "{g} {rq}: marks");
                            checked += 1;
                            with_roots += !roots.as_array().unwrap().is_empty() as usize;
                            with_excluded += !excl.as_array().unwrap().is_empty() as usize;
                            if chunk == "65536" {
                                let mut c = json!({"gen": g, "path": path, "q": text, "ast": q, "answer": answer_of(b)});
                                for (k, v) in scans.as_object().unwrap() {
                                    c[k.as_str()] = v.clone();
                                }
                                golden.push(c);
                            }
                            // Its floor twin: a union member's read (a composite of twice its matched bytes, whose
                            // threshold is the member's floor), in the window the Worker sends with a name filter
                            // (`vmRequest`: twice the plain one, `2 · (1 + 8)`).
                            let bytes = b["total"]["bytes"].as_u64().unwrap();
                            if sides.len() == 1 && path.is_empty() && cell.get("share_log2") == Some(&json!(SHARES[0])) && bytes > 0 {
                                cells.push(json!({"floor_bytes": (2 * bytes).div_ceil(1u64 << SHARES[0]), "atten_log2": 1, "depth": 2 * (1 + SHARES[0]), "max_nodes": 4096}));
                            }
                        }
                    }
                }
            }
        }
    }
    std::env::remove_var("FSB_CHUNK_MIN");
    let text = format!("{{\"cases\": [\n{}\n]}}\n", golden.iter().map(|c| c.to_string()).collect::<Vec<_>>().join(",\n"));
    if std::env::var("VM_FILTER_GOLDEN").as_deref() == Ok("write") {
        std::fs::create_dir_all(golden_path().parent().unwrap()).unwrap();
        std::fs::write(golden_path(), &text).unwrap();
    }
    let pinned = std::fs::read_to_string(golden_path()).ok();
    let same = pinned.as_deref() == Some(text.as_str());
    if !same {
        for l in text.lines() {
            eprintln!("VM_FILTER_GOLDEN {l}");
        }
    }
    // Most cases find roots, some exclude paths; and the pinned answers are these (else each line is printed above,
    // `VM_FILTER_GOLDEN `-prefixed).
    assert_eq!((checked, with_roots > checked / 2, with_excluded > 0, same), (2 * golden.len(), true, true, true), "{}", golden_path().display());
}
