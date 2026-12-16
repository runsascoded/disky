//! Shared by the parity tests: the objects a store keeps only in its directories' rows (specs/vm-mode.md §6.1, "Objects
//! in a directory's row"), read off the rows directly, scan by scan, with no code of the loader's (`load::residuals`).

use std::collections::HashMap;
use std::fs::File;
use std::path::Path;

use full_scan::classes;
use full_scan::store::{self, OPEN};
use full_scan::util::{ints, Strs};
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;

/// The most objects a directory's row may hold at its own path in a scan (`load::DIR_OBJECTS_MAX`).
const MAX: i64 = 64;

/// One object a store keeps only in a directory's row: at the directory's path and depth, live at one scan (`[vf, vt)`:
/// its stamp to the next scan's, open after the last), with its bytes, its owners as an object row's `us` says them (JSON
/// of the named owners' bytes, `''` for none), its bytes in the store's class columns, and the row's `mtime`.
#[derive(Clone, Debug)]
#[allow(dead_code)]
pub struct DirObject {
    pub depth: i64,
    pub path: String,
    pub vf: i64,
    pub vt: i64,
    pub size: u64,
    pub us: String,
    pub cls: [u64; 3],
    pub mtime: i64,
}

/// A row: `(kind is dir, size, n_files, us, class columns, mtime)`.
type Row = (bool, i64, i64, String, [i64; 3], i64);

/// A `us`'s named owners and their bytes: `''` none; a name, all `size`; JSON, each entry (at least 0).
fn named(us: &str, size: i64) -> Vec<(String, i64)> {
    if us.is_empty() {
        Vec::new()
    } else if !us.starts_with('[') {
        vec![(us.to_string(), size)]
    } else {
        let v: Vec<(String, i64)> = serde_json::from_str(us).unwrap();
        v.into_iter().map(|(u, b)| (u, b.max(0))).collect()
    }
}

/// Every object the generation `gen` keeps in a directory's row: at each scan holding an object row, each live directory
/// row whose bytes less its children's rows' (`B`) are at least 0 and whose `n_files` less theirs (an object row's 1, `F`)
/// is 1 to 64 holds `F` objects at its path: the first `B` bytes, under each owner the row names the bytes beyond its
/// children's (where positive; the rest unnamed), in each class column likewise; the others nothing.
pub fn dir_objects(gen: &Path) -> Vec<DirObject> {
    let g = store::open(gen).unwrap();
    // Each version once: `(depth, path, kind, vf)`, its smallest `vt`.
    let mut by: HashMap<(i64, String, bool, i64), (i64, Row)> = HashMap::new();
    for f in &g.files {
        let b = ParquetRecordBatchReaderBuilder::try_new(File::open(f).unwrap()).unwrap();
        let names: Vec<String> = b.schema().fields().iter().map(|f| f.name().clone()).collect();
        let cols = classes::region(&names).unwrap();
        let has_mtime = names.iter().any(|n| n == "mtime");
        for batch in b.build().unwrap() {
            let batch = batch.unwrap();
            let col = |n: &str| batch.column(batch.schema().index_of(n).unwrap()).clone();
            let (depth, vf, vt, size, nf) = (ints(&col("depth")).unwrap(), ints(&col("vf")).unwrap(), ints(&col("vt")).unwrap(), ints(&col("size")).unwrap(), ints(&col("n_files")).unwrap());
            let cs: Vec<Vec<i64>> = cols.iter().map(|c| ints(&col(c)).unwrap()).collect();
            let mt = has_mtime.then(|| ints(&col("mtime")).unwrap());
            let (path, kind, us) = (col("path"), col("kind"), col("us"));
            let (path, kind, us) = (Strs::of(&path).unwrap(), Strs::of(&kind).unwrap(), Strs::of(&us).unwrap());
            for i in 0..depth.len() {
                let dir = kind.get(i) == "dir";
                let mut c = [0i64; 3];
                for (k, v) in cs.iter().enumerate().take(3) {
                    c[k] = v[i].max(0);
                }
                let row = (dir, size[i].max(0), nf[i].max(0), us.get(i).to_string(), c, mt.as_ref().map_or(0, |m| m[i]));
                by.entry((depth[i], path.get(i).to_string(), dir, vf[i])).and_modify(|x| x.0 = x.0.min(vt[i])).or_insert((vt[i], row));
            }
        }
    }
    let mut out = Vec::new();
    for (j, s) in g.scans.iter().enumerate() {
        let (t, next) = (s.ts, g.scans.get(j + 1).map_or(OPEN, |n| n.ts));
        let live: Vec<(&(i64, String, bool, i64), &Row)> = by.iter().filter(|(k, v)| k.3 <= t && t < v.0).map(|(k, v)| (k, &v.1)).collect();
        if !live.iter().any(|(_, r)| !r.0) {
            continue;
        }
        let mut kids: HashMap<(i64, &str), Vec<&Row>> = HashMap::new();
        for (k, r) in &live {
            if let Some((parent, _)) = k.1.rsplit_once('/') {
                kids.entry((k.0 - 1, parent)).or_default().push(r);
            }
        }
        for (k, r) in &live {
            if !r.0 {
                continue;
            }
            let ks = kids.get(&(k.0, k.1.as_str())).map_or(&[][..], |v| v.as_slice());
            let b = r.1 - ks.iter().map(|c| c.1).sum::<i64>();
            let f = r.2 - ks.iter().map(|c| if c.0 { c.2 } else { 1 }).sum::<i64>();
            if b < 0 || !(1..=MAX).contains(&f) {
                continue;
            }
            let mut theirs: HashMap<String, i64> = HashMap::new();
            for c in ks {
                for (u, x) in named(&c.3, c.1) {
                    *theirs.entry(u).or_default() += x;
                }
            }
            let own: Vec<(String, i64)> = named(&r.3, r.1).into_iter().map(|(u, x)| {
                let y = x - theirs.get(&u).copied().unwrap_or(0);
                (u, y)
            }).filter(|o| o.1 > 0).collect();
            let us = if own.is_empty() { String::new() } else { serde_json::to_string(&own).unwrap() };
            let cls = [0, 1, 2].map(|q| (r.4[q] - ks.iter().map(|c| c.4[q]).sum::<i64>()).max(0) as u64);
            for n in 0..f {
                let first = n == 0;
                out.push(DirObject {
                    depth: k.0,
                    path: k.1.clone(),
                    vf: t,
                    vt: next,
                    size: if first { b as u64 } else { 0 },
                    us: if first { us.clone() } else { String::new() },
                    cls: if first { cls } else { [0; 3] },
                    mtime: r.5,
                });
            }
        }
    }
    out.sort_by(|a, b| (&a.path, a.vf).cmp(&(&b.path, b.vf)));
    out
}
