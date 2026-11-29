//! The size-over-time series (`vmd`'s `POST /v1/series`, specs/vm-mode.md §4.5): a path's bytes and objects at each
//! scan the pack holds, and with `roots` each top-level child's (`/api/series`' `split=roots`).
//!
//! Every object version under the path counts at each scan it is live at (`vf ≤ s < vt`, as a view's pass counts it):
//! one pass over the path's rows adds each version at its `vf` and takes it away at its `vt` (a difference array over
//! scan ordinals, one per piece of rows, summed), and a prefix sum gives every scan's total. A path's rows are its
//! subtree's whole (a directory's own versions, when the path was also an object, included), so a scan's point is what
//! the index reader's row for the path holds: its directory row and its object row together.
//!
//! Physical shard packs (`slim::Edge`) each sum their own rows and the sums add, children by name; logical shards
//! don't enter (the pass is already parallel over the rows).

use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::Instant;

use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::serve::{error, Loaded, Pins, Reply, Server};
use crate::slim::SlimIndex;
use crate::util::{err, Result};

/// Rows per piece of a span's pass, each piece its own difference array; a span this short is summed on the caller's
/// thread.
const PIECE: usize = 1 << 16;

/// A scan's `[bytes, objects]`.
pub type Point = [u64; 2];

/// Per scan ordinal (`0..n`), the bytes and objects of the versions `(vf, vt, size)` live at it.
pub fn sums(vf: &[u16], vt: &[u16], size: &[u64], n: usize, pool: &rayon::ThreadPool) -> Vec<Point> {
    let zero = || vec![[0u64; 2]; n + 1];
    let d = if vf.len() <= PIECE {
        let mut d = zero();
        add(&mut d, vf, vt, size);
        d
    } else {
        pool.install(|| {
            vf.par_chunks(PIECE)
                .zip(vt.par_chunks(PIECE))
                .zip(size.par_chunks(PIECE))
                .fold(zero, |mut d, ((f, t), z)| {
                    add(&mut d, f, t, z);
                    d
                })
                .reduce(zero, |mut x, y| {
                    plus(&mut x, &y);
                    x
                })
        })
    };
    let mut run = [0u64; 2];
    d[..n]
        .iter()
        .map(|x| {
            run = [run[0].wrapping_add(x[0]), run[1].wrapping_add(x[1])];
            run
        })
        .collect()
}

/// Each version added at its `vf` and taken away at its `vt` (`n`, the slot past the last scan, while it is open).
/// Wrapping: a slot may go below zero, every prefix sum is a live total.
#[inline(never)]
fn add(d: &mut [Point], vf: &[u16], vt: &[u16], size: &[u64]) {
    let n = d.len() - 1;
    for ((&f, &t), &z) in vf.iter().zip(vt).zip(size) {
        let (f, t) = (f as usize, (t as usize).min(n));
        if f < t {
            d[f][0] = d[f][0].wrapping_add(z);
            d[f][1] = d[f][1].wrapping_add(1);
            d[t][0] = d[t][0].wrapping_sub(z);
            d[t][1] = d[t][1].wrapping_sub(1);
        }
    }
}

fn plus(x: &mut [Point], y: &[Point]) {
    for (p, q) in x.iter_mut().zip(y) {
        *p = [p[0].wrapping_add(q[0]), p[1].wrapping_add(q[1])];
    }
}

/// Directory `folder`'s children (`None`: the root's) as `(name id, rows)`, in row order: each child directory's rows
/// (its own versions with its subtree's) and each object path's versions. A physical shard's first rows may continue
/// an object path of the previous shard (their `cont` bits set): they are that path's versions here.
fn children(ix: &SlimIndex, folder: Option<usize>) -> Vec<(u32, usize, usize)> {
    let (lo, hi, mut k, end_d) = match folder {
        None => (0, ix.n_o(), 0, ix.n_d()),
        Some(j) => (ix.own_end(j), ix.dhi[j] as usize, j + 1, ix.dend[j] as usize + 1),
    };
    let mut out = Vec::new();
    let mut r = lo;
    while r < hi {
        if k < end_d && ix.dlo[k] as usize == r {
            out.push((ix.dname[k], r, ix.dhi[k] as usize));
            r = ix.dhi[k] as usize;
            k = ix.dend[k] as usize + 1;
            continue;
        }
        let mut e = r + 1;
        while e < hi && ix.is_cont(e) {
            e += 1;
        }
        out.push((ix.name[r], r, e));
        r = e;
    }
    out
}

/// `path`'s object rows in `ix`: the root's (every row), a directory's (its own versions with its subtree's), or an
/// object path's versions; `None` when `ix` holds none.
pub fn span_of(ix: &SlimIndex, path: &str) -> Option<(usize, usize)> {
    match ix.find_dir(path) {
        Ok(None) => Some((0, ix.n_o())),
        Ok(Some(j)) => Some((ix.dlo[j] as usize, ix.dhi[j] as usize)),
        Err(()) => {
            let (parent, name) = path.rsplit_once('/').unwrap_or(("", path));
            let p = ix.find_dir(parent).ok()?;
            let id = ix.dict.find(name)?;
            children(ix, p).into_iter().find(|c| c.0 == id).map(|c| (c.1, c.2))
        }
    }
}

/// A top-level child's series: its bytes and objects at each asked scan.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Root {
    pub name: String,
    pub bytes: Vec<u64>,
    pub objects: Vec<u64>,
}

/// A series: `path`'s bytes and objects at each of `scans` (as asked), and with `roots` each top-level child holding an
/// object at any of them, by name.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Series {
    pub scans: Vec<String>,
    pub bytes: Vec<u64>,
    pub objects: Vec<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub roots: Option<Vec<Root>>,
    /// Object rows read.
    #[serde(skip)]
    pub rows: u64,
}

/// The series of `path` over `parts` (one pack, or each physical shard pack of one) at `scans` (ids; `None`: every scan
/// the pack holds, oldest first). `roots`: also each top-level child's, the store root's only (`path` `""`).
pub fn series(parts: &[SlimIndex], path: &str, scans: Option<&[String]>, roots: bool, pool: &rayon::ThreadPool) -> Result<Series> {
    if roots && !path.is_empty() {
        return err(format!("`roots` is the store root's (`path` \"\"), not {path:?}'s"));
    }
    let ix0 = parts.first().ok_or("no pack")?;
    let n = ix0.scans.len();
    let (ids, ords): (Vec<String>, Vec<usize>) = match scans {
        None => (ix0.scans.iter().map(|s| s.id.clone()).collect(), (0..n).collect()),
        Some(ids) => (ids.to_vec(), ids.iter().map(|id| ix0.scan(id).map(usize::from).ok_or_else(|| format!("no scan {id}"))).collect::<std::result::Result<_, _>>()?),
    };
    let mut total = vec![[0u64; 2]; n];
    let mut kids: BTreeMap<String, Vec<Point>> = BTreeMap::new();
    let mut rows = 0u64;
    for ix in parts {
        let mut sum = |a: usize, b: usize| {
            rows += (b - a) as u64;
            sums(&ix.vf[a..b], &ix.vt[a..b], &ix.size[a..b], n, pool)
        };
        if roots {
            for (id, a, b) in children(ix, None) {
                let s = sum(a, b);
                plus(&mut total, &s);
                plus(kids.entry(ix.dict.orig(id).to_string()).or_insert_with(|| vec![[0; 2]; n]), &s);
            }
        } else if let Some((a, b)) = span_of(ix, path) {
            let s = sum(a, b);
            plus(&mut total, &s);
        }
    }
    let at = |v: &[Point], k: usize| ords.iter().map(|&o| v[o][k]).collect::<Vec<u64>>();
    let roots = roots.then(|| {
        kids.iter()
            .filter(|(_, v)| ords.iter().any(|&o| v[o][1] > 0))
            .map(|(name, v)| Root { name: name.clone(), bytes: at(v, 0), objects: at(v, 1) })
            .collect()
    });
    Ok(Series { scans: ids, bytes: at(&total, 0), objects: at(&total, 1), roots, rows })
}

/// The `/v1/series` body (specs/vm-mode.md §4.5).
#[derive(Clone, Debug, Deserialize)]
pub struct SeriesReq {
    pub pins: Pins,
    #[serde(default)]
    pub path: String,
    /// The scans to answer, in this order (default: every scan the pack holds).
    #[serde(default)]
    pub scans: Option<Vec<String>>,
    #[serde(default)]
    pub roots: bool,
    #[serde(default)]
    pub deadline_ms: Option<u64>,
}

/// The tenant's loaded pack when its pins are the request's; else what `/v1/view` answers: `503 loading` (not loaded
/// yet, or a new pack loading) or `409 pins` naming the loaded pins (`have`).
fn pinned(srv: &Server, tenant: &str, pins: &Pins) -> std::result::Result<Arc<Loaded>, Reply> {
    let ts = srv.tenants.read().unwrap();
    let Some(s) = ts.get(tenant) else { return Err(error(503, "loading", "not loaded yet")) };
    match &s.current {
        Some(l) if &l.pins == pins => Ok(l.clone()),
        _ if s.loading => {
            let mut r = error(503, "loading", "a new pack is loading");
            r.headers.push(("retry-after".into(), "10".into()));
            Err(r)
        }
        cur => {
            let mut r = error(409, "pins", "the loaded pack's pins differ");
            r.body["have"] = json!(cur.as_ref().map(|l| &l.pins));
            Err(r)
        }
    }
}

/// `POST /v1/series`: the request's series at the tenant's pack, with the pins, the path and the pass's timing.
pub fn serve(srv: &Server, tenant: &str, body: &[u8]) -> Reply {
    let t0 = Instant::now();
    let rq: SeriesReq = match serde_json::from_slice(body) {
        Ok(r) => r,
        Err(e) => return error(400, "bad-request", e.to_string()),
    };
    let l = match pinned(srv, tenant, &rq.pins) {
        Ok(l) => l,
        Err(r) => return r,
    };
    let path = rq.path.trim_end_matches('/');
    let t_pass = Instant::now();
    let s = match series(&l.parts, path, rq.scans.as_deref(), rq.roots, &srv.pool) {
        Ok(s) => s,
        Err(e) => return error(400, "bad-request", e.to_string()),
    };
    let pass_ms = t_pass.elapsed().as_secs_f64() * 1e3;
    let total_ms = t0.elapsed().as_secs_f64() * 1e3;
    if let Some(d) = rq.deadline_ms {
        if total_ms > d as f64 {
            return error(504, "deadline", format!("{total_ms:.0} ms > deadline {d} ms"));
        }
    }
    let mut b = json!({"v": 1, "tenant": tenant, "pins": l.pins, "path": path});
    for (k, v) in serde_json::to_value(&s).unwrap().as_object().unwrap() {
        b[k] = v.clone();
    }
    b["timing"] = json!({"pass_ms": pass_ms, "total_ms": total_ms, "rows": s.rows, "shards": l.shards});
    Reply { status: 200, body: b, headers: Vec::new() }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pool() -> rayon::ThreadPool {
        rayon::ThreadPoolBuilder::new().num_threads(4).build().unwrap()
    }

    #[test]
    fn versions_count_where_live() {
        // Three scans: `[0, 3)` open (vt 3), `[1, 2)`, `[2, 3)`, `[0, 1)`; an empty version (`vf == vt`) and one
        // whose `vt` is past the pack's last slot (read as open) beside them.
        let (vf, vt, size) = (vec![0, 1, 2, 0, 1, 2], vec![3, 2, 3, 1, 1, 9], vec![100, 20, 7, 5, 1000, 3]);
        assert_eq!(sums(&vf, &vt, &size, 3, &pool()), vec![[105, 2], [120, 2], [110, 3]]);
        assert_eq!(sums(&[], &[], &[], 3, &pool()), vec![[0, 0]; 3]);
    }

    #[test]
    fn pieces_sum_as_one_pass() {
        // More rows than a piece: the pieces' difference arrays, summed, against a count at each scan.
        let n = 7usize;
        let rows = 3 * PIECE + 17;
        let mut x = 0x9e37_79b9_7f4a_7c15u64;
        let mut next = || {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            x
        };
        let (mut vf, mut vt, mut size) = (Vec::new(), Vec::new(), Vec::new());
        for _ in 0..rows {
            let f = (next() % n as u64) as u16;
            vf.push(f);
            vt.push(f + 1 + (next() % (n as u64 - f as u64)) as u16);
            size.push(next() >> 20);
        }
        let want: Vec<Point> = (0..n as u16)
            .map(|s| {
                let live = (0..rows).filter(|&r| vf[r] <= s && s < vt[r]);
                [live.clone().map(|r| size[r]).sum(), live.count() as u64]
            })
            .collect();
        assert_eq!(sums(&vf, &vt, &size, n, &pool()), want);
    }
}
