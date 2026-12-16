//! Objects a store keeps only in a directory's row (specs/vm-mode.md §6.1, "Objects in a directory's row"): a hand-made
//! generation holding each case of the loader's rule (`load::residuals`), through the loader and the slim pack. The
//! pack's own versions at each directory are the ones the rule names, `common::dir_objects` (the parity tests' brute
//! force over the rows) names the same, and a series of each directory, plain and in an owner scope, is its row's.

mod common;

use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use arrow_array::{ArrayRef, Int32Array, Int64Array, RecordBatch, StringArray};
use arrow_schema::{DataType, Field, Schema};
use full_scan::brk::{path_groups, scoped_series};
use full_scan::index::{CLS_SHIFT, COMPLEX};
use full_scan::load::load;
use full_scan::query::OwnerSel;
use full_scan::series::{series, Scope};
use full_scan::slim::SlimIndex;
use full_scan::store::{self, OPEN};
use parquet::arrow::ArrowWriter;

/// `(depth, path, vf, vt, kind, size, n_files, mtime, c2, us)`.
type Row = (i32, &'static str, i64, i64, &'static str, i64, i64, i64, i64, &'static str);

/// Three scans: `s0` from a directory-only source (no object row: `bk` holds 5 objects nothing under it shows), `s1`, `s2`.
/// - `bk/t`: an object at a folder's own path (30 B, alice's) beside `bk/t/f`, at `s1` and `s2`: one version, both scans.
/// - `bk/p`: a folder placeholder (a `…/` key) with nothing under it, at `s1`: an object of 0 B, unnamed.
/// - `bk/q`: an object (7 B) and a placeholder at one path, at `s2`: two objects, the second of 0 B.
/// - `bk/m`: a row naming alice 130 and bob 50 B, 70 B in class 2, over `a` (alice's, 100 B) and `b` (bob's, 50 B, class
///   2): 30 B more, alice's, 20 of them in class 2.
/// - `bk/x`: a row smaller than its child (and naming `zed`, whom no object names): nothing, and `zed` isn't the pack's.
/// - `bk/y`: a row 65 objects past its child, more than one path holds: nothing.
fn rows() -> Vec<Row> {
    vec![
        (1, "bk", 100, 200, "dir", 500, 5, 10, 0, ""),
        (1, "bk", 200, 300, "dir", 325, 73, 80, 70, r#"[["alice",260],["bob",50],["zed",10]]"#),
        (1, "bk", 300, OPEN, "dir", 382, 75, 80, 70, r#"[["alice",260],["bob",50],["zed",10]]"#),
        (2, "bk/m", 200, OPEN, "dir", 180, 3, 80, 70, r#"[["alice",130],["bob",50]]"#),
        (2, "bk/p", 200, 300, "dir", 0, 1, 60, 0, ""),
        (2, "bk/q", 300, OPEN, "dir", 57, 3, 70, 0, ""),
        (2, "bk/t", 200, OPEN, "dir", 130, 2, 50, 0, r#"[["alice",130]]"#),
        (2, "bk/x", 200, OPEN, "dir", 10, 1, 20, 0, r#"[["zed",10]]"#),
        (2, "bk/y", 200, OPEN, "dir", 5, 66, 30, 0, ""),
        (3, "bk/m/a", 200, OPEN, "file", 100, 1, 75, 0, "alice"),
        (3, "bk/m/b", 200, OPEN, "file", 50, 1, 76, 50, "bob"),
        (3, "bk/q/f", 300, OPEN, "file", 50, 1, 65, 0, ""),
        (3, "bk/t/f", 200, OPEN, "file", 100, 1, 40, 0, "alice"),
        (3, "bk/x/f", 200, OPEN, "file", 20, 1, 20, 0, ""),
        (3, "bk/y/f", 200, OPEN, "file", 5, 1, 30, 0, ""),
    ]
}

fn generation(dir: &Path) -> PathBuf {
    let _ = std::fs::remove_dir_all(dir);
    std::fs::create_dir_all(dir.join("served")).unwrap();
    std::fs::write(dir.join("scans.json"), r#"{"scans": [{"id": "s0", "ts": 100}, {"id": "s1", "ts": 200}, {"id": "s2", "ts": 300}]}"#).unwrap();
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
        Field::new("mtime", DataType::Int64, false),
        Field::new("wb", DataType::Int64, false),
        Field::new("c2", DataType::Int64, false),
        Field::new("c3", DataType::Int64, false),
        Field::new("c4", DataType::Int64, false),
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
        i64s(&|r| r.7),
        i64s(&|_| 0),
        i64s(&|r| r.8),
        i64s(&|_| 0),
        i64s(&|_| 0),
        Arc::new(StringArray::from(rows.iter().map(|r| r.9).collect::<Vec<_>>())),
    ];
    let batch = RecordBatch::try_new(Arc::new(Schema::new(fields)), cols).unwrap();
    let mut w = ArrowWriter::try_new(File::create(dir.join("served/path.parquet")).unwrap(), batch.schema(), None).unwrap();
    w.write(&batch).unwrap();
    w.close().unwrap();
    dir.to_path_buf()
}

/// An own version: `(path, vf, vt, bytes, owner slices by name, bytes per class slot, mtime)`.
type Own = (String, u16, u16, u64, Vec<(String, u64)>, [u64; 4], u32);

/// Every directory's own object versions in the pack (`dself`), in row order.
fn own_versions(ix: &SlimIndex) -> Vec<Own> {
    let mut out = Vec::new();
    for &j in ix.dself.iter() {
        let j = j as usize;
        for r in ix.dlo[j] as usize..ix.own_end(j) {
            let (owners, cls) = if ix.cls[r] & COMPLEX != 0 {
                let cx = ix.complex_of(r);
                (cx.owners.iter().map(|&(u, b)| (ix.owners[u as usize].clone(), b)).collect(), cx.cls)
            } else {
                let mut c = [0u64; 4];
                c[((ix.cls[r] >> CLS_SHIFT) & 3) as usize] = ix.size[r];
                (vec![(ix.owners[ix.owner[r] as usize].clone(), ix.size[r])], c)
            };
            out.push((ix.dir_path(j), ix.vf[r], ix.vt[r], ix.size[r], owners, cls, ix.mtime[r]));
        }
    }
    out
}

#[test]
fn directory_rows_own_objects() {
    let d = Path::new(env!("CARGO_TARGET_TMPDIR")).join("dir-objects");
    let gen = generation(&d.join("gen"));
    let idx = load(&store::open(&gen).unwrap(), None).unwrap();
    assert_eq!(idx.stats.dir_objects, 5);
    let ix = SlimIndex::from_index(&idx).unwrap();
    let s = |x: &str| x.to_string();
    let own = |p: &str, vf, vt, z, owners: Vec<(&str, u64)>, cls: [u64; 4], mt| -> Own { (s(p), vf, vt, z, owners.into_iter().map(|(u, b)| (s(u), b)).collect(), cls, mt) };
    assert_eq!(
        own_versions(&ix),
        vec![
            own("bk/m", 1, 3, 30, vec![("alice", 30)], [10, 20, 0, 0], 80),
            own("bk/p", 1, 2, 0, vec![("", 0)], [0, 0, 0, 0], 60),
            own("bk/q", 2, 3, 7, vec![("", 7)], [7, 0, 0, 0], 70),
            own("bk/q", 2, 3, 0, vec![("", 0)], [0, 0, 0, 0], 70),
            own("bk/t", 1, 3, 30, vec![("alice", 30)], [30, 0, 0, 0], 50),
        ]
    );
    // Owners the objects name: `zed` (only `bk/x`'s row names them) isn't the pack's.
    assert_eq!(ix.owners, vec![s(""), s("alice"), s("bob")]);
    // The brute force names the same objects, scan by scan.
    let brute: Vec<(String, i64, i64, u64, String, [u64; 3], i64)> = common::dir_objects(&gen).into_iter().map(|o| (o.path, o.vf, o.vt, o.size, o.us, o.cls, o.mtime)).collect();
    let alice30 = s(r#"[["alice",30]]"#);
    assert_eq!(
        brute,
        vec![
            (s("bk/m"), 200, 300, 30, alice30.clone(), [20, 0, 0], 80),
            (s("bk/m"), 300, OPEN, 30, alice30.clone(), [20, 0, 0], 80),
            (s("bk/p"), 200, 300, 0, s(""), [0, 0, 0], 60),
            (s("bk/q"), 300, OPEN, 7, s(""), [0, 0, 0], 70),
            (s("bk/q"), 300, OPEN, 0, s(""), [0, 0, 0], 70),
            (s("bk/t"), 200, 300, 30, alice30.clone(), [0, 0, 0], 50),
            (s("bk/t"), 300, OPEN, 30, alice30, [0, 0, 0], 50),
        ]
    );
    // A series of each directory is its row's (at the scans holding an object row), plain and alice's.
    let pool = rayon::ThreadPoolBuilder::new().num_threads(2).build().unwrap();
    let parts = [ix];
    let alice = OwnerSel::In(vec![s("alice")]);
    for p in ["bk/m", "bk/p", "bk/q", "bk/t"] {
        let got = series(&parts, p, None, false, Scope::All, &pool).unwrap();
        let mine = scoped_series(&parts, &|ix| Ok(path_groups(ix, &[p])), None, None, Some((&alice, &[])), &pool).unwrap();
        let want: Vec<[u64; 3]> = (1..3)
            .map(|j| {
                let ts = [100, 200, 300][j];
                let r = rows().into_iter().find(|r| r.1 == p && r.2 <= ts && ts < r.3);
                r.map_or([0; 3], |r| {
                    let a = if r.9.is_empty() { 0 } else { serde_json::from_str::<Vec<(String, u64)>>(r.9).unwrap()[0].1 };
                    [r.5 as u64, r.6 as u64, a]
                })
            })
            .collect();
        let have: Vec<[u64; 3]> = (1..3).map(|j| [got.bytes[j], got.objects[j], mine.bytes[j]]).collect();
        assert_eq!(have, want, "{p}");
    }
}
