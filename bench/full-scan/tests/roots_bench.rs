//! A search with millions of match roots through `vmd`'s `/v1/view` (dev.r2's `marin-na` under `q=parquet`: 3.28M roots
//! overran the Worker's 8 s view timeout): a synthetic generation of `$VM_ROOTS_BENCH` objects (default 3M) named
//! `*.parquet`, each its own match root, under 1,000-object folders that don't match, served as one pack and as 4 logical
//! shards on 16 threads; each view's `timing` (pass, merge, total) and its time per million roots, over a few runs.
//!
//!     VM_ROOTS_BENCH=3000000 cargo test --release --test roots_bench -- --ignored --nocapture
//!
//! Ignored by default (it writes and packs millions of rows); its lists are checked (the count, the cap) so a run is a
//! correctness check too. `listed_roots_are_the_full_lists` (not ignored) holds what a shard sends of its roots (those
//! the answer may list, the rest counted: `slim_scan` `listable`) to the lists from every root (the flat answer's), over
//! one pack, logical shards and physical shard packs, with ties at the list's cut.

use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Instant;

use arrow_array::{ArrayRef, Int32Array, Int64Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema};
use full_scan::load::load;
use full_scan::serve::{now, request_string, sign, Conf, Loaded, Server, TenantState};
use full_scan::slim::SlimIndex;
use full_scan::store::{self, OPEN};
use parquet::arrow::ArrowWriter;
use serde_json::{json, Value};

const KEY_ENV: &str = "VMD_KEY_ROOTS_BENCH";

/// A generation of one scan: `n` objects `bk/d<k>/f<i>.parquet` (1,000 a folder; sizes 1..=997 B, many tied), with a
/// directory row for every folder.
fn generation(dir: &Path, n: usize) -> PathBuf {
    std::fs::create_dir_all(dir.join("served")).unwrap();
    std::fs::write(dir.join("scans.json"), r#"{"scans": [{"id": "s1", "ts": 100}]}"#).unwrap();
    let folders = n.div_ceil(1000);
    let schema = Arc::new(Schema::new(vec![
        Field::new("depth", DataType::Int32, false),
        Field::new("path", DataType::Utf8, false),
        Field::new("vf", DataType::Int64, false),
        Field::new("vt", DataType::Int64, false),
        Field::new("kind", DataType::Utf8, false),
        Field::new("size", DataType::Int64, false),
        Field::new("n_files", DataType::Int64, false),
        Field::new("wb", DataType::Int64, false),
        Field::new("us", DataType::Utf8, false),
    ]));
    let mut w = ArrowWriter::try_new(File::create(dir.join("served/path.parquet")).unwrap(), schema.clone(), None).unwrap();
    let mut write = |rows: Vec<(i32, String, &str, i64, i64)>| {
        let k = rows.len();
        let cols: Vec<ArrayRef> = vec![
            Arc::new(Int32Array::from(rows.iter().map(|r| r.0).collect::<Vec<_>>())),
            Arc::new(StringArray::from(rows.iter().map(|r| r.1.as_str()).collect::<Vec<_>>())),
            Arc::new(Int64Array::from(vec![100; k])),
            Arc::new(Int64Array::from(vec![OPEN; k])),
            Arc::new(StringArray::from(rows.iter().map(|r| r.2).collect::<Vec<_>>())),
            Arc::new(Int64Array::from(rows.iter().map(|r| r.3).collect::<Vec<_>>())),
            Arc::new(Int64Array::from(rows.iter().map(|r| r.4).collect::<Vec<_>>())),
            Arc::new(Int64Array::from(vec![0; k])),
            Arc::new(StringArray::from(vec![""; k])),
        ];
        w.write(&RecordBatch::try_new(schema.clone(), cols).unwrap()).unwrap();
    };
    let size = |i: usize| 1 + (i * 7919 % 997) as i64;
    // `(depth, path)` order: the bucket, its folders, their objects.
    let total: i64 = (0..n).map(size).sum();
    write(vec![(1, "bk".into(), "dir", total, n as i64)]);
    let mut rows = Vec::new();
    for d in 0..folders {
        let lo = d * 1000;
        let hi = (lo + 1000).min(n);
        rows.push((2, format!("bk/d{d:05}"), "dir", (lo..hi).map(size).sum::<i64>(), (hi - lo) as i64));
    }
    write(rows);
    let mut rows = Vec::with_capacity(1 << 16);
    for d in 0..folders {
        for i in d * 1000..((d + 1) * 1000).min(n) {
            rows.push((3, format!("bk/d{d:05}/f{i:08}.parquet"), "file", size(i), 1));
            if rows.len() == 1 << 16 {
                write(std::mem::take(&mut rows));
            }
        }
    }
    write(rows);
    w.close().unwrap();
    dir.to_path_buf()
}

/// A `vmd` serving `tenants` from `conf`, and a signed `/v1/view` caller: `(status, body)`.
fn server(conf: &Path, tenants: Vec<Value>, threads: usize) -> impl Fn(&str, &Value) -> (u16, Value) {
    std::fs::write(conf, json!({"threads": threads, "tenants": tenants}).to_string()).unwrap();
    std::env::set_var(KEY_ENV, "k");
    let srv = Server::new(conf.to_path_buf()).unwrap();
    for t in Conf::read(conf).unwrap().tenants {
        let l = Loaded::open(&t, threads).unwrap();
        srv.tenants.write().unwrap().insert(t.name.clone(), TenantState { current: Some(Arc::new(l)), ..Default::default() });
    }
    move |tenant: &str, body: &Value| {
        let body = body.to_string().into_bytes();
        let ts = now().to_string();
        let sig = sign(b"k", &request_string("POST", "/v1/view", tenant, &ts, &body));
        let (r, _) = srv.handle("POST", "/v1/view", Some(tenant), Some(ts.as_str()), Some(sig.as_str()), &body);
        (r.status, r.body)
    }
}

/// A search's answer as the Worker reads it: totals, tree and lists.
fn lists(b: &Value) -> Value {
    let mut v = json!({"total": b["total"], "nodes": b["nodes"], "tree": b["tree"], "matched": b["matched"], "match_count": b["match_count"]});
    for k in ["matches_capped", "excluded", "excluded_capped"] {
        if !b[k].is_null() {
            v[k] = b[k].clone();
        }
    }
    v
}

#[test]
fn listed_roots_are_the_full_lists() {
    // 20,000 objects (20 folders) of 997 sizes, so most weights tie: every object a root under `parquet`.
    let n = 20_000;
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join("roots-lists");
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    let gen = generation(&d.join("gen"), n);
    let ix = SlimIndex::from_index(&load(&store::open(&gen).unwrap(), None).unwrap()).unwrap();
    let pack = d.join("whole.fsb");
    ix.write(&pack).unwrap();
    let rows = ix.n_o();
    let mut tenants = vec![
        json!({"name": "whole", "pack": pack, "key_env": KEY_ENV, "prefault": false}),
        json!({"name": "logical", "pack": pack, "shards": 5, "key_env": KEY_ENV, "prefault": false}),
    ];
    // Physical shard packs cut through folders (3) and at an odd count (7).
    for k in [3usize, 7] {
        let packs: Vec<PathBuf> = (0..k)
            .map(|i| {
                let p = d.join(format!("p{k}-{i}.fsb"));
                ix.slice(rows * i / k, rows * (i + 1) / k, i as u64, k as u64).unwrap().write(&p).unwrap();
                p
            })
            .collect();
        tenants.push(json!({"name": format!("p{k}"), "packs": packs, "key_env": KEY_ENV, "prefault": false}));
    }
    let view = server(&d.join("vmd.json"), tenants, 4);
    let sub = |t: &str| json!({"kind": "sub", "text": t});
    // Every object a root; ten folders roots (some drawn); half the objects roots (a negative on the others' own names:
    // no root above them, so nothing excluded); the folder the one root, its excluded paths a tenth of the objects.
    let queries = [
        json!({"alts": [[sub("parquet")]], "neg": []}),
        json!({"alts": [[sub("d0000")]], "neg": []}),
        json!({"alts": [[sub("parquet")]], "neg": [sub("f0000")]}),
        json!({"alts": [[]], "neg": [sub("7.parquet")]}),
    ];
    let (mut checked, mut capped, mut ex_capped) = (0, 0, 0);
    for q in &queries {
        for path in ["", "bk", "bk/d00003"] {
            for share in [10u32, 20] {
                let body = |flat: bool| json!({"pins": {}, "scan": "s1", "path": path, "q": q, "cell": {"share_log2": share, "atten_log2": 1, "max_nodes": 50_000}, "flat": flat});
                for tenant in ["whole", "logical", "p3", "p7"] {
                    let (s0, all) = view(tenant, &body(true));
                    let (s1, some) = view(tenant, &body(false));
                    assert_eq!((s0, s1), (200, 200), "{tenant} {path:?} {q}");
                    assert_eq!(lists(&some), lists(&all), "{tenant} {path:?} {q} 2^-{share}: the listed roots differ from every root's lists");
                    checked += 1;
                    capped += some["matches_capped"].is_boolean() as usize;
                    ex_capped += some["excluded_capped"].is_boolean() as usize;
                }
            }
        }
    }
    // What a shard leaves out is exercised: the `parquet` cases list past the cap (1,000 to 20,000 roots; none at
    // `bk/d00003` less `f0000`, whose objects all hold it), and the excluded paths pass theirs at the root and the bucket
    // (2,000 `…7.parquet`).
    assert_eq!((checked, capped, ex_capped), (96, 40, 16));
}

#[test]
#[ignore]
fn millions_of_match_roots() {
    let n: usize = std::env::var("VM_ROOTS_BENCH").ok().and_then(|v| v.parse().ok()).unwrap_or(3_000_000);
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join("roots-bench");
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    let t0 = Instant::now();
    let gen = generation(&d.join("gen"), n);
    let ix = SlimIndex::from_index(&load(&store::open(&gen).unwrap(), None).unwrap()).unwrap();
    let pack = d.join("whole.fsb");
    ix.write(&pack).unwrap();
    eprintln!("roots-bench: {n} objects written and packed in {:.1} s", t0.elapsed().as_secs_f64());
    let tenants = vec![
        json!({"name": "whole", "pack": pack, "key_env": KEY_ENV, "prefault": true}),
        json!({"name": "logical", "pack": pack, "shards": 4, "key_env": KEY_ENV, "prefault": true}),
    ];
    let ask = server(&d.join("vmd.json"), tenants, 16);
    let view = |tenant: &str, path: &str| -> (f64, Value) {
        let body = json!({"pins": {}, "scan": "s1", "path": path, "q": {"alts": [[{"kind": "sub", "text": "parquet"}]], "neg": []}, "cell": {"share": [16, 1_048_576], "atten_log2": 1, "max_nodes": 50_000}, "ages": true});
        let t = Instant::now();
        let (status, b) = ask(tenant, &body);
        let wall = t.elapsed().as_secs_f64() * 1e3;
        assert_eq!(status, 200, "{b}");
        (wall, b)
    };
    let mut rows = Vec::new();
    for tenant in ["whole", "logical"] {
        for path in ["", "bk"] {
            for run in 0..3 {
                let (wall, b) = view(tenant, path);
                // Every object its own root: all counted, the list capped at the drawn roots and 200 others.
                assert_eq!((b["match_count"]["count"].as_u64(), b["matches_capped"].as_bool()), (Some(n as u64), Some(n > 200)), "{tenant} {path:?}");
                let t = &b["timing"];
                let ms = |k: &str| t[k].as_f64().unwrap();
                let per = ms("total_ms") / (n as f64 / 1e6);
                eprintln!(
                    "roots-bench {tenant:>7} {path:>4?} run {run}: pass {:8.1} ms  merge {:7.1} ms  total {:8.1} ms  wall {:8.1} ms  ({per:.1} ms per million roots; {} listed)",
                    ms("pass_ms"),
                    ms("merge_ms"),
                    ms("total_ms"),
                    wall,
                    b["matched"].as_array().unwrap().len()
                );
                rows.push(json!({"tenant": tenant, "path": path, "run": run, "pass_ms": ms("pass_ms"), "merge_ms": ms("merge_ms"), "total_ms": ms("total_ms"), "wall_ms": wall}));
            }
        }
    }
    if let Ok(out) = std::env::var("VM_ROOTS_BENCH_OUT") {
        std::fs::write(out, serde_json::to_string_pretty(&json!({"objects": n, "runs": rows})).unwrap()).unwrap();
    }
}
