//! The size-over-time series (`vmd`'s `POST /v1/series`, specs/vm-mode.md §4.5): a path's bytes and objects at each
//! scan the pack holds, and with `roots` each top-level child's (`/api/series`' `split=roots`).
//!
//! Every object version under the path counts at each scan it is live at (`vf ≤ s < vt`, as a view's pass counts it):
//! one pass over the path's rows adds each version at its `vf` and takes it away at its `vt` (a difference array over
//! scan ordinals, one per piece of rows, summed), and a prefix sum gives every scan's total. A path's rows are its
//! subtree's whole (a directory's own versions, when the path was also an object, included), so a scan's point is what
//! the index reader's row for the path holds: its directory row and its object row together.
//!
//! A name filter (`q`) sums only the object versions its expression holds on (`query.rs`: its atoms over each object's
//! full path), so a scan's point is its match roots' totals less what its negatives exclude: the index reader's filtered
//! series (the static name index's per-scan roots). One walk of the directories under the path finds those rows as
//! spans (a directory whose matched atoms decide the expression for every descendant is one span, or none), then the same
//! difference-array pass sums the spans. A filter's match roots (`paths`) are each summed whole and added. A class scope
//! (`classes`, with `paths` or none) and an owner scope (`owners` with the ledger's `owner_regions`, over a path, a filter's
//! match roots or a name filter) are `brk::scoped_series`' (`scoped`).
//!
//! Physical shard packs (`slim::Edge`) each sum their own rows and the sums add, children by name; logical shards
//! don't enter (the pass is already parallel over the rows).

use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::Instant;

use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::dict::Dict;
use crate::brk::{path_groups, scoped_series, ScopedSeries};
use crate::query::{compile_search, Expr, OwnerSel, Region, Search};
use crate::serve::{error, expr_of, Loaded, Pins, QueryAst, Reply, Server, Unsupported};
use crate::slim::SlimIndex;
use crate::slim_scan::{decided, NO, YES};
use crate::util::{err, Result};

/// Rows per piece of a span's pass, each piece its own difference array; a span this short is summed on the caller's
/// thread.
const PIECE: usize = 1 << 16;

/// A name filter's walk takes a directory holding more object rows than this child by child on the pool.
const SPLIT: usize = 1 << 20;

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

/// Per scan ordinal (`0..n`), the bytes and objects of the versions in row spans `spans` live at it: the spans cut into
/// pieces of at most `PIECE` rows, each piece's difference array its own, summed on the pool.
pub fn span_sums(ix: &SlimIndex, spans: &[(usize, usize)], n: usize, pool: &rayon::ThreadPool) -> Vec<Point> {
    let mut pieces: Vec<(usize, usize)> = Vec::new();
    for &(a, b) in spans {
        let mut x = a;
        while x < b {
            let y = (x + PIECE).min(b);
            pieces.push((x, y));
            x = y;
        }
    }
    let zero = || vec![[0u64; 2]; n + 1];
    let d = if pieces.len() <= 1 {
        let mut d = zero();
        for &(a, b) in &pieces {
            add(&mut d, &ix.vf[a..b], &ix.vt[a..b], &ix.size[a..b]);
        }
        d
    } else {
        pool.install(|| {
            pieces
                .par_iter()
                .fold(zero, |mut d, &(a, b)| {
                    add(&mut d, &ix.vf[a..b], &ix.vt[a..b], &ix.size[a..b]);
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

/// A child of a directory: a directory (its id), or an object path's versions `[a, b)`.
#[derive(Clone, Copy)]
enum Kid {
    Dir(usize),
    Obj(usize, usize),
}

/// Directory `folder`'s children (`None`: the root's), in row order: each child directory, and each object path's
/// versions. A physical shard's first rows may continue an object path of the previous shard (their `cont` bits set):
/// they are that path's versions here.
fn each_kid(ix: &SlimIndex, folder: Option<usize>, mut f: impl FnMut(Kid)) {
    let (lo, hi, mut k, end_d) = match folder {
        None => (0, ix.n_o(), 0, ix.n_d()),
        Some(j) => (ix.own_end(j), ix.dhi[j] as usize, j + 1, ix.dend[j] as usize + 1),
    };
    let mut r = lo;
    while r < hi {
        if k < end_d && ix.dlo[k] as usize == r {
            f(Kid::Dir(k));
            r = ix.dhi[k] as usize;
            k = ix.dend[k] as usize + 1;
            continue;
        }
        let mut e = r + 1;
        while e < hi && ix.is_cont(e) {
            e += 1;
        }
        f(Kid::Obj(r, e));
        r = e;
    }
}

/// A child's name id and rows (a directory's: its own versions with its subtree's).
fn kid_rows(ix: &SlimIndex, kid: Kid) -> (u32, usize, usize) {
    match kid {
        Kid::Dir(k) => (ix.dname[k], ix.dlo[k] as usize, ix.dhi[k] as usize),
        Kid::Obj(a, b) => (ix.name[a], a, b),
    }
}

/// Directory `folder`'s children (`None`: the root's) as `(name id, rows)`, in row order (`each_kid`).
fn children(ix: &SlimIndex, folder: Option<usize>) -> Vec<(u32, usize, usize)> {
    let mut out = Vec::new();
    each_kid(ix, folder, |kid| out.push(kid_rows(ix, kid)));
    out
}

/// Where a path is in `ix`: the root, a directory, or an object path's versions; `None` when `ix` holds none of it.
#[derive(Clone, Copy)]
enum At {
    Root,
    At(Kid),
}

fn at(ix: &SlimIndex, path: &str) -> Option<At> {
    match ix.find_dir(path) {
        Ok(None) => Some(At::Root),
        Ok(Some(j)) => Some(At::At(Kid::Dir(j))),
        Err(()) => {
            let (parent, name) = path.rsplit_once('/').unwrap_or(("", path));
            let p = ix.find_dir(parent).ok()?;
            let id = ix.dict.find(name)?;
            let mut found = None;
            each_kid(ix, p, |kid| {
                if let Kid::Obj(a, b) = kid {
                    if found.is_none() && ix.name[a] == id {
                        found = Some(At::At(Kid::Obj(a, b)));
                    }
                }
            });
            found
        }
    }
}

/// `path`'s object rows in `ix`: the root's (every row), a directory's (its own versions with its subtree's), or an
/// object path's versions; `None` when `ix` holds none.
pub fn span_of(ix: &SlimIndex, path: &str) -> Option<(usize, usize)> {
    Some(match at(ix, path)? {
        At::Root => (0, ix.n_o()),
        At::At(kid) => {
            let (_, a, b) = kid_rows(ix, kid);
            (a, b)
        }
    })
}

/// A name filter's walk over one pack (`ix`, its own dictionary): which object rows its expression holds on.
struct Walk<'a> {
    ix: &'a SlimIndex,
    s: Search,
    /// Per mask, whether the expression is decided for every descendant (`slim_scan::decided`).
    dec: Vec<u8>,
}

impl Walk<'_> {
    fn new<'a>(ix: &'a SlimIndex, e: &Expr, pool: &rayon::ThreadPool) -> Result<Walk<'a>> {
        let s = pool.install(|| compile_search(&ix.dict, e, pool.current_num_threads()))?;
        let dec = decided(&s.lut, s.lut.len().trailing_zeros() as usize);
        Ok(Walk { ix, s, dec })
    }

    /// The mask and path-term states one segment (name `id`) below a prefix's (`slim_scan`'s `atom_bits`).
    fn step(&self, mask: u32, pst: &[u32], id: u32) -> (u32, Vec<u32>) {
        step(&self.s, mask, pst, id)
    }

    /// The mask and path-term states at the end of `path` (its segments, by this pack's name ids); `None` when a
    /// segment isn't a name the pack holds.
    fn at_path(&self, path: &str) -> Option<(u32, Vec<u32>)> {
        let mut st = (0u32, vec![0u32; self.s.path_atoms.len()]);
        if !path.is_empty() {
            for seg in path.split('/') {
                let id = self.ix.dict.find(seg)?;
                st = self.step(st.0, &st.1, id);
            }
        }
        Some(st)
    }

    /// The rows of `kid` (its mask `m` and states `ps`, its own name's included) the expression holds on, into `out`.
    fn kid(&self, kid: Kid, m: u32, ps: &[u32], out: &mut Vec<(usize, usize)>) {
        let ix = self.ix;
        match kid {
            Kid::Obj(a, b) => {
                if self.s.lut[m as usize] {
                    out.push((a, b));
                }
            }
            Kid::Dir(j) => match self.dec[m as usize] {
                YES => out.push((ix.dlo[j] as usize, ix.dhi[j] as usize)),
                NO => {}
                _ => {
                    // Its own versions (a path that was also an object) are its path's: the directory's mask.
                    let own = ix.own_end(j);
                    if self.s.lut[m as usize] && own > ix.dlo[j] as usize {
                        out.push((ix.dlo[j] as usize, own));
                    }
                    self.kids(Some(j), m, ps, out);
                }
            },
        }
    }

    /// Directory `folder`'s children's matching rows (`None`: the root's), the folder's mask `m`; a folder of more than
    /// `SPLIT` rows walks its child directories on the pool (its objects on this thread: a flat folder's are only
    /// name lookups), so its spans aren't in row order (no sum needs them to be).
    fn kids(&self, folder: Option<usize>, m: u32, ps: &[u32], out: &mut Vec<(usize, usize)>) {
        let ix = self.ix;
        let (lo, hi) = folder.map_or((0, ix.n_o()), |j| (ix.own_end(j), ix.dhi[j] as usize));
        let name = |kid: Kid| kid_rows(ix, kid).0;
        if hi - lo <= SPLIT {
            each_kid(ix, folder, |kid| {
                let (km, kps) = self.step(m, ps, name(kid));
                self.kid(kid, km, &kps, out);
            });
            return;
        }
        let mut dirs = Vec::new();
        each_kid(ix, folder, |kid| match kid {
            Kid::Dir(j) => dirs.push(j),
            Kid::Obj(..) => {
                let (km, kps) = self.step(m, ps, name(kid));
                self.kid(kid, km, &kps, out);
            }
        });
        let parts: Vec<Vec<(usize, usize)>> = dirs
            .par_iter()
            .map(|&j| {
                let mut o = Vec::new();
                let (km, kps) = self.step(m, ps, ix.dname[j]);
                self.kid(Kid::Dir(j), km, &kps, &mut o);
                o
            })
            .collect();
        for p in parts {
            out.extend(p);
        }
    }

    /// The rows under `path` the expression holds on, as spans in row order (adjacent ones joined); `None` when `ix`
    /// holds none of `path`.
    fn spans(&self, path: &str, pool: &rayon::ThreadPool) -> Option<Vec<(usize, usize)>> {
        let at = at(self.ix, path)?;
        let (m, ps) = self.at_path(path)?;
        let mut out = Vec::new();
        pool.install(|| match at {
            At::Root => match self.dec[m as usize] {
                YES => out.push((0, self.ix.n_o())),
                NO => {}
                _ => self.kids(None, m, &ps, &mut out),
            },
            At::At(kid) => self.kid(kid, m, &ps, &mut out),
        });
        Some(joined(out))
    }

    /// Each top-level child's rows the expression holds on (the root's children's), by name id.
    fn root_spans(&self, pool: &rayon::ThreadPool) -> Vec<(u32, Vec<(usize, usize)>)> {
        let ps = vec![0u32; self.s.path_atoms.len()];
        let mut kids = Vec::new();
        each_kid(self.ix, None, |kid| kids.push(kid));
        pool.install(|| {
            kids.par_iter()
                .map(|&kid| {
                    let id = kid_rows(self.ix, kid).0;
                    let (m, kps) = self.step(0, &ps, id);
                    let mut o = Vec::new();
                    self.kid(kid, m, &kps, &mut o);
                    (id, joined(o))
                })
                .collect()
        })
    }
}

/// One segment (name `id`) below a prefix with `mask` and path-term states `pst`: the atoms its name holds join the
/// mask, and each path term's state moves on (bit `i`: the segments ending here match its parts `0..=i`).
fn step(s: &Search, mask: u32, pst: &[u32], id: u32) -> (u32, Vec<u32>) {
    let mut m = mask;
    for (bit, bs) in &s.name_atoms {
        if bs.get(id) {
            m |= 1 << bit;
        }
    }
    let mut out = Vec::with_capacity(pst.len());
    for (j, pa) in s.path_atoms.iter().enumerate() {
        let k = pa.parts.len();
        let mut sat = 0u32;
        for (i, bs) in pa.parts.iter().enumerate() {
            if bs.get(id) {
                sat |= 1 << i;
            }
        }
        let st = (sat & 1) | ((pst[j] << 1) & sat);
        if st >> (k - 1) & 1 != 0 {
            m |= 1 << pa.bit;
        }
        out.push(st);
    }
    (m, out)
}

/// Spans in row order, adjacent ones joined.
fn joined(spans: Vec<(usize, usize)>) -> Vec<(usize, usize)> {
    let mut out: Vec<(usize, usize)> = Vec::with_capacity(spans.len());
    for (a, b) in spans {
        match out.last_mut() {
            Some(l) if l.1 == a => l.1 = b,
            _ => out.push((a, b)),
        }
    }
    out
}

/// Whether `e` holds on `path` itself and its positive part does (`Search::pos_lut`): the query's one match root is
/// then the folder, as the index reader reads a query its view root matches (`api/series.ts`: the folder's own point,
/// less what the negatives exclude). The root (`""`) has no segment; its mask is empty.
pub fn folder_matches(e: &Expr, path: &str) -> Result<bool> {
    let mut segs: Vec<&str> = if path.is_empty() { Vec::new() } else { path.split('/').collect() };
    let order = segs.clone();
    segs.sort_unstable();
    segs.dedup();
    let dict = Dict::build_iter(segs.iter().copied(), segs.len());
    let s = compile_search(&dict, e, 1)?;
    let mut st = (0u32, vec![0u32; s.path_atoms.len()]);
    for seg in order {
        st = step(&s, st.0, &st.1, dict.find(seg).ok_or("a segment outside its own dictionary")?);
    }
    let m = st.0 as usize;
    Ok(s.pos_lut[m] && s.lut[m])
}

/// Whether `e` holds a `not`.
fn has_not(e: &Expr) -> bool {
    match e {
        Expr::Not(_) => true,
        Expr::And(xs) | Expr::Or(xs) => xs.iter().any(has_not),
        _ => false,
    }
}

/// What a series sums under its path: every object version, those a name filter's expression holds on, or each of a
/// filter's match roots whole (`path` then unused).
#[derive(Clone, Copy)]
pub enum Scope<'a> {
    All,
    Q(&'a Expr),
    Paths(&'a [String]),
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
    /// A name filter's, when it holds on the path itself (the folder is its one match root, `folder_matches`): the
    /// folder's objects at each asked scan, every one counted. Where it is 0 the path isn't in the scan, and the index
    /// reader has no point there (its point is the folder's own row less what the negatives exclude).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub folder_objects: Option<Vec<u64>>,
    /// Object rows read.
    #[serde(skip)]
    pub rows: u64,
}

/// The series of `path` over `parts` (one pack, or each physical shard pack of one) at `scans` (ids; `None`: every scan
/// the pack holds, oldest first), of what `scope` sums. `roots`: also each top-level child's, the store root's only
/// (`path` `""`), never a filter's match roots'.
pub fn series(parts: &[SlimIndex], path: &str, scans: Option<&[String]>, roots: bool, scope: Scope, pool: &rayon::ThreadPool) -> Result<Series> {
    if roots && !path.is_empty() {
        return err(format!("`roots` is the store root's (`path` \"\"), not {path:?}'s"));
    }
    if roots && matches!(scope, Scope::Paths(_)) {
        return err("`roots` is the store root's children's, not a filter's match roots' (`paths`)");
    }
    let ix0 = parts.first().ok_or("no pack")?;
    let n = ix0.scans.len();
    let (ids, ords): (Vec<String>, Vec<usize>) = match scans {
        None => (ix0.scans.iter().map(|s| s.id.clone()).collect(), (0..n).collect()),
        Some(ids) => (ids.to_vec(), ids.iter().map(|id| ix0.scan(id).map(usize::from).ok_or_else(|| format!("no scan {id}"))).collect::<std::result::Result<_, _>>()?),
    };
    // A filter holding on the folder itself: its objects are counted too (all of them, when no negative excludes any).
    let folder = match scope {
        Scope::Q(e) => folder_matches(e, path)?.then(|| has_not(e)),
        _ => None,
    };
    let mut total = vec![[0u64; 2]; n];
    let mut whole = vec![[0u64; 2]; n];
    let mut kids: BTreeMap<String, Vec<Point>> = BTreeMap::new();
    let mut rows = 0u64;
    for ix in parts {
        let mut sum = |spans: &[(usize, usize)]| {
            rows += spans.iter().map(|&(a, b)| (b - a) as u64).sum::<u64>();
            match spans {
                [(a, b)] => sums(&ix.vf[*a..*b], &ix.vt[*a..*b], &ix.size[*a..*b], n, pool),
                _ => span_sums(ix, spans, n, pool),
            }
        };
        match scope {
            Scope::All if roots => {
                for (id, a, b) in children(ix, None) {
                    let s = sum(&[(a, b)]);
                    plus(&mut total, &s);
                    plus(kids.entry(ix.dict.orig(id).to_string()).or_insert_with(|| vec![[0; 2]; n]), &s);
                }
            }
            Scope::All => {
                if let Some(ab) = span_of(ix, path) {
                    plus(&mut total, &sum(&[ab]));
                }
            }
            Scope::Paths(ps) => {
                // Each match root whole, as the index reader sums one root read per path (`readRootAgg`).
                for p in ps {
                    if let Some(ab) = span_of(ix, p.trim_end_matches('/')) {
                        plus(&mut total, &sum(&[ab]));
                    }
                }
            }
            Scope::Q(e) => {
                let w = Walk::new(ix, e, pool)?;
                if roots {
                    for (id, spans) in w.root_spans(pool) {
                        let s = sum(&spans);
                        plus(&mut total, &s);
                        plus(kids.entry(ix.dict.orig(id).to_string()).or_insert_with(|| vec![[0; 2]; n]), &s);
                    }
                } else if let Some(spans) = w.spans(path, pool) {
                    plus(&mut total, &sum(&spans));
                }
                if folder == Some(true) {
                    if let Some(ab) = span_of(ix, path) {
                        plus(&mut whole, &sum(&[ab]));
                    }
                }
            }
        }
    }
    let at = |v: &[Point], k: usize| ords.iter().map(|&o| v[o][k]).collect::<Vec<u64>>();
    let roots = roots.then(|| {
        kids.iter()
            .filter(|(_, v)| ords.iter().any(|&o| v[o][1] > 0))
            .map(|(name, v)| Root { name: name.clone(), bytes: at(v, 0), objects: at(v, 1) })
            .collect()
    });
    let folder_objects = folder.map(|neg| at(if neg { &whole } else { &total }, 1));
    Ok(Series { scans: ids, bytes: at(&total, 0), objects: at(&total, 1), roots, folder_objects, rows })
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
    /// A name filter (the Worker's `QueryAst`, as `/v1/view` takes it): only the object versions it holds on count.
    #[serde(default)]
    pub q: Option<QueryAst>,
    /// A filter's match roots: each one's series whole, summed (`path` unused); not with `q` or `roots`.
    #[serde(default)]
    pub paths: Option<Vec<String>>,
    /// A class scope (class ids the pack holds): the path's (or each of `paths`') bytes in them, and its objects as the
    /// index reader counts them there (`brk::scoped_series`). Not with `roots` or `q`, which the index reader doesn't
    /// scope by class either (a filter's class-scoped series is its match roots', `paths`).
    #[serde(default)]
    pub classes: Option<Vec<u8>>,
    /// An owner scope (`/v1/view`'s `owners`): the bytes and files of the owners it keeps, a file under one of
    /// `owner_regions` (the live ledger's bands, specs/vm-mode.md §2.1) wholly that region's owner's. With a path, a
    /// filter's match roots (`paths`) or a name filter (`q`, not with `classes`); not with `roots`.
    #[serde(default)]
    pub owners: Option<OwnerSel>,
    #[serde(default)]
    pub owner_regions: Option<Vec<Region>>,
    #[serde(default)]
    pub deadline_ms: Option<u64>,
}

/// A class- or owner-scoped series (`brk::scoped_series`) of `path`, a filter's match roots (`Scope::Paths`: each one's
/// rows a group) or, under an owner scope alone, the object versions a name filter holds on (`Scope::Q`); with a filter
/// that holds on the folder itself, the folder's objects at each scan whatever the scope (`folder_objects`: whether the
/// folder is in the scan, as `series` gives them).
pub fn scoped(
    parts: &[SlimIndex],
    path: &str,
    scans: Option<&[String]>,
    scope: Scope,
    classes: Option<&[u8]>,
    owners: Option<(&OwnerSel, &[Region])>,
    pool: &rayon::ThreadPool,
) -> Result<(ScopedSeries, Option<Vec<u64>>)> {
    let groups = |ix: &SlimIndex| -> Result<crate::brk::Groups> {
        Ok(match scope {
            Scope::All => path_groups(ix, &[path]),
            Scope::Paths(ps) => path_groups(ix, &ps.iter().map(|p| p.trim_end_matches('/')).collect::<Vec<_>>()),
            Scope::Q(e) => Walk::new(ix, e, pool)?.spans(path, pool).map(|s| vec![((0, String::new()), s)]).unwrap_or_default(),
        })
    };
    let s = scoped_series(parts, &groups, scans, classes, owners, pool)?;
    let folder = match scope {
        Scope::Q(e) if folder_matches(e, path)? => Some(series(parts, path, scans, false, Scope::All, pool)?.objects),
        _ => None,
    };
    Ok((s, folder))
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
    // A name filter as `/v1/view` takes one: refused (`422`) where the tenant's hex-run rule changes it or it isn't in
    // the language; one with no term (`expr_of`: none) filters nothing.
    if let Some(why) = rq.q.as_ref().and_then(|q| l.conf.hex_runs.refuses(q)) {
        return error(422, "unsupported", why);
    }
    let q = match rq.q.as_ref().map(expr_of).transpose() {
        Ok(q) => q.flatten(),
        Err(Unsupported(m)) => return error(422, "unsupported", m),
    };
    let scope = match (&q, &rq.paths) {
        (Some(_), Some(_)) => return error(400, "bad-request", "give `q` or `paths`, not both"),
        (Some(e), None) => Scope::Q(e),
        (None, Some(ps)) => Scope::Paths(ps),
        (None, None) => Scope::All,
    };
    let t_pass = Instant::now();
    let owners = rq.owners.as_ref().map(|o| (o, rq.owner_regions.as_deref().unwrap_or(&[])));
    let s = match (&rq.classes, owners, scope) {
        (None, None, _) if rq.owner_regions.is_some() => Err("`owner_regions` apply to an owner scope (`owners`), and none was sent".into()),
        (None, None, scope) => series(&l.parts, path, rq.scans.as_deref(), rq.roots, scope, &srv.pool).map(|s| (serde_json::to_value(&s).unwrap(), s.rows)),
        (Some(_), _, _) if rq.roots => Err("a class-scoped series has no per-root split (`split=roots` is the unscoped root's)".into()),
        (_, Some(_), _) if rq.roots => Err("an owner-scoped series has no per-root split (`split=roots` is the unscoped root's)".into()),
        (Some(_), _, Scope::Q(_)) => Err("a class-scoped series takes no name filter (`q`): a filter's is its match roots' (`paths`), as the index reader's".into()),
        (cl, own, scope) => scoped(&l.parts, path, rq.scans.as_deref(), scope, cl.as_deref(), own, &srv.pool).map(|(s, folder)| {
            let mut v = serde_json::to_value(&s).unwrap();
            if let Some(f) = folder {
                v["folder_objects"] = json!(f);
            }
            (v, s.rows)
        }),
    };
    let (s, rows): (serde_json::Value, u64) = match s {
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
    // The scope echoed as sent (`owner_regions` aside, which go with `owners`): a Worker that sent one can tell this
    // answer from a `vmd` that predates it (which ignores the field and sums the path unfiltered, or unscoped).
    if rq.q.is_some() || rq.paths.is_some() || rq.owners.is_some() {
        let sent: serde_json::Value = serde_json::from_slice(body).unwrap_or_default();
        for k in ["q", "paths", "owners"] {
            if !sent[k].is_null() {
                b[k] = sent[k].clone();
            }
        }
    }
    for (k, v) in s.as_object().unwrap() {
        b[k] = v.clone();
    }
    b["timing"] = json!({"pass_ms": pass_ms, "total_ms": total_ms, "rows": rows, "shards": l.shards});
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

    #[test]
    fn spans_join() {
        assert_eq!(joined(vec![(0, 2), (2, 5), (7, 8), (8, 9), (10, 11)]), vec![(0, 5), (7, 9), (10, 11)]);
        assert_eq!(joined(Vec::new()), Vec::new());
    }

    #[test]
    fn a_query_on_its_folder() {
        let lit = |t: &str| Expr::Lit { text: t.into(), start: false, end: false };
        let not = |e: Expr| Expr::Not(Box::new(e));
        let at = |e: &Expr, p: &str| folder_matches(e, p).unwrap();
        // A literal its path holds (any segment, any case); the root has no segment.
        assert_eq!([at(&lit("ckpt"), "bk/CKPT-1/x"), at(&lit("ckpt"), "bk"), at(&lit("ckpt"), "")], [true, false, false]);
        // Negatives alone: the folder is the root unless its path holds one; with a positive part, both must hold.
        assert_eq!([at(&not(lit("tmp")), ""), at(&not(lit("tmp")), "bk/tmp/x"), at(&Expr::And(vec![lit("ck"), not(lit("tmp"))]), "bk/ck")], [true, false, true]);
        // A path term spans its segments; `{"t": "$"}` (an empty end-anchored term) holds on any segment, none at the root.
        let p = Expr::Lit { text: "r2/ck".into(), start: false, end: false };
        assert_eq!([at(&p, "bk/runs/r2/ckpt"), at(&p, "bk/r2"), at(&Expr::T("$".into()), "bk"), at(&Expr::T("$".into()), "")], [true, false, true, false]);
    }
}
