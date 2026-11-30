//! One bounded pass over the slim index (`slim.rs`): a walk of the folder's directories in the view's depth window,
//! with every run of object versions below it summed flat.
//!
//! A chunk of object rows `[lo, hi)` walks the directories whose first object falls in it, merged with the object rows:
//! the objects between two directory starts are the deepest open directory's direct children. Where a directory is at
//! the window's deepest level (and no search needs its descendants' names), its whole subtree is one flat sum over
//! `vf`/`vt`/`size`, never visiting the directories under it. A search walks every directory below (their names count),
//! except under a directory whose matched atoms already decide the expression for any descendant: then its subtree is
//! summed flat (decided true) or skipped (decided false).
//!
//! Same semantics, threshold and answers as the full index's pass (`scan.rs`), which the bench checks.
//!
//! A view that asks for ages (`Query::ages`, never a diff) reads each summed row's `mtime` too (`AGE`), so every sum
//! carries the max of its counted rows' (`Acc::m`), and each drawn node gets its own read day (a directory's looked up
//! when it is pushed, with its own versions' where the path is also an object; an object's from its live version): one
//! more column on the rows, nothing on the directories. A search's match roots carry none (the index reader's
//! `matched` list has bytes and objects only).
//!
//! Under an owner selection, **owner regions** (`Query::owner_regions`, `brk::regions`: the live ledger's bands as
//! disjoint row spans, each one owner's) decide a row's owner where they hold it: `flat` sums each region's rows with
//! the owner decided once (only the class scope splits them; a region the selection drops is skipped unread), `filtered`
//! (row by row) finds a row's region by a cursor (`assigned_at`). A view's breakdowns (`brk::apply`) run after the
//! merge; under a search, the pass hands them its roots' and excluded paths' rows (`ShardAnswer::hits`).
//!
//! A search also names its **match roots** (`query.rs` `Search::pos_lut`: the outermost paths the query matches) with
//! each one's sums, and its **excluded** paths (the outermost paths under a root its negatives hold) with their live
//! objects. The current path's root is kept per depth as its prefixes are entered (`Chunk::rk`); a root's rows are
//! contiguous, so they are summed in one register (`Chunk::rcur`), never looked up per row. An excluded directory's
//! rows, which the expression skips, are summed flat for their liveness alone (what lists it, and its root, on a side).
//! Both are kept by key (a directory's id, an object's first row), never by path: the shard builds the paths of only
//! those an answer may list and counts the rest (`listable`), so millions of roots (dev.r2's `marin-na` under
//! `parquet`: 3.28M) cost sums, not strings. Inside a match root a node's levels count from the root's depth
//! (`Cut::keep_from`, each frame's `base`), and so do the window (`Frame::inw`, `Cut::kids_in`) and the pruning bound.

use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Instant;

use rayon::prelude::*;
use serde::Serialize;

use crate::brk;
use crate::cell::Cut;
use crate::index::{CLS_SHIFT, COMPLEX};
use crate::merge::{merge, Tree};
use crate::query::{compile_classes, compile_owners, compile_search, Query, Search};
use crate::scan::{Answer, Timing};
use crate::serve::{EXCLUDED_CAP, MATCH_LIST_CAP};
use crate::shard::{cmp_path, heaviest, Floor, Hits, SNode, SRoot, ShardAnswer};
use crate::slim::SlimIndex;
use crate::util::{err, Result};

#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
struct Acc {
    bytes: u64,
    files: u64,
    /// The newest `mtime` of the rows counted (a view asking for ages; else 0).
    m: u32,
}

impl Acc {
    #[inline(always)]
    fn add(&mut self, o: Acc) {
        self.bytes += o.bytes;
        self.files += o.files;
        self.m = self.m.max(o.m);
    }
    fn nonzero(&self) -> bool {
        self.bytes != 0 || self.files != 0
    }
}

/// Decided: the expression's value is fixed for every superset of the matched atoms.
const UNDECIDED: u8 = 0;
pub(crate) const YES: u8 = 1;
pub(crate) const NO: u8 = 2;

/// An object path's node key (its first row); a directory's is its id.
const OBJ: u64 = 1 << 63;

/// `Chunk::rk`'s "no match root on the path yet", and the folder's key as a match root (a query its path matches).
const NOROOT: u64 = u64::MAX;
const FOLDER: u64 = u64::MAX - 1;

pub struct SCompiled {
    pub sa: u16,
    pub sb: Option<u16>,
    pub dp: u8,
    pub folder: Option<usize>,
    pub lo: usize,
    pub hi: usize,
    pub path: String,
    pub maxd: u8,
    pub cut: Cut,
    pub search: Option<Search>,
    pub dec: Vec<u8>,
    pub owners: Option<Vec<bool>>,
    /// `owners` as 0 / 1 bytes, for the branchless filtered sum.
    pub own_u8: Option<Vec<u8>>,
    pub classes: Option<u8>,
    /// Merged `[a, b)` object-row spans of the staged prefixes.
    pub staged: Option<Vec<(u32, u32)>>,
    /// A view's ages (`Query::ages`; never a diff's).
    pub ages: bool,
    /// Send every match root and excluded path with its path (the flat answer's, for the parity checks), not only those
    /// an answer may list (`shard_answer`).
    pub all_roots: bool,
    /// The owner table `owners` is over: the pack's owners, then each owner region's owner the pack doesn't name
    /// (`brk::regions`).
    pub owner_names: Vec<String>,
    /// The owner regions' rows (`Query::owner_regions`): disjoint sorted `[a, b)` spans, each wholly one owner's (an
    /// `owner_names` id); rows outside every span keep their own slices.
    pub assigned: brk::Assigned,
    /// A view's breakdowns (`Query::breakdown`, `brk.rs`; never a diff's).
    pub breakdown: bool,
}

impl SCompiled {
    fn filtered(&self) -> bool {
        self.owners.is_some() || self.classes.is_some() || self.staged.is_some()
    }
}

/// Per mask, whether the expression is decided for every superset (`YES` / `NO`) or not.
pub(crate) fn decided(lut: &[bool], k: usize) -> Vec<u8> {
    let n = lut.len();
    let (mut all_t, mut all_f) = (lut.to_vec(), lut.iter().map(|&x| !x).collect::<Vec<_>>());
    for m in (0..n).rev() {
        for b in 0..k {
            if m >> b & 1 == 0 {
                let s = m | 1 << b;
                all_t[m] &= all_t[s];
                all_f[m] &= all_f[s];
            }
        }
    }
    (0..n).map(|m| if all_t[m] { YES } else if all_f[m] { NO } else { UNDECIDED }).collect()
}

pub fn compile(ix: &SlimIndex, q: &Query, parts: usize) -> Result<SCompiled> {
    if q.dirs {
        return err(format!("{}: the slim index has no directory totals", q.id));
    }
    let scan = |id: &str| ix.scan(id).ok_or_else(|| format!("no scan {id}"));
    let (sa, sb) = match (&q.scan, &q.from, &q.to) {
        (Some(s), None, None) => (scan(s)?, None),
        (None, Some(a), Some(b)) => (scan(a)?, Some(scan(b)?)),
        _ => return err(format!("{}: give `scan`, or `from` and `to`", q.id)),
    };
    // A path that isn't a directory holding object versions (never one, or an object path) has no rows: an empty
    // view, as on the full index. The slim index can't tell it from a path that doesn't exist.
    let (folder, dp, lo, hi) = match ix.find_dir(&q.path) {
        Ok(None) => (None, 0u8, 0, ix.n_o()),
        // The folder's own versions (a path also an object) aren't in its view.
        Ok(Some(j)) => (Some(j), ix.ddepth[j], ix.own_end(j), ix.dhi[j] as usize),
        Err(()) => (None, q.path.split('/').count() as u8, 0, 0),
    };
    let cut = match &q.cell {
        Some(cell) => cell.cut_for(dp, q.q.is_some())?,
        None if q.depth == 0 => return err("depth must be ≥ 1"),
        None => Cut::ppm(dp, q.depth, q.min_ppm),
    };
    let search = q.q.as_ref().map(|e| compile_search(&ix.dict, e, parts)).transpose()?;
    let dec = search.as_ref().map_or(Vec::new(), |s| decided(&s.lut, s.lut.len().trailing_zeros() as usize));
    let staged = q.staged.as_ref().map(|ps| {
        let mut iv: Vec<(u32, u32)> = ps.iter().filter_map(|p| ix.rows_of(p)).map(|(a, b)| (a as u32, b as u32)).collect();
        iv.sort_unstable();
        let mut out: Vec<(u32, u32)> = Vec::new();
        for (a, b) in iv {
            match out.last_mut() {
                Some(l) if a <= l.1 => l.1 = l.1.max(b),
                _ => out.push((a, b)),
            }
        }
        out
    });
    // The owner regions over this pack's rows, and the owner table a selection is over.
    let (owner_names, assigned) = match &q.owner_regions {
        Some(rs) => brk::regions(ix, rs),
        None => (ix.owners.clone(), Vec::new()),
    };
    let owners = q.owners.as_ref().map(|sel| compile_owners(&owner_names, sel));
    Ok(SCompiled {
        sa,
        sb,
        dp,
        folder,
        lo,
        hi,
        path: q.path.clone(),
        maxd: cut.maxd(),
        cut,
        search,
        dec,
        own_u8: owners.as_ref().map(|o| o.iter().map(|&b| b as u8).collect()),
        owners,
        classes: q.classes.as_ref().map(|v| compile_classes(&ix.classes, v)).transpose()?,
        staged,
        ages: q.ages && sb.is_none(),
        all_roots: false,
        owner_names,
        assigned,
        breakdown: q.breakdown && sb.is_none(),
    })
}

#[derive(Clone, Copy)]
struct Frame {
    node: u64,
    depth: u8,
    dhi: u32,
    dend: u32,
    dec: u8,
    partial: bool,
    /// The node is a match root (`Search::pos_lut`).
    matched: bool,
    /// The depth its levels count from (`Cut::keep_from`): the match root's strictly above it, else the folder's.
    base: u8,
    /// Its children's: its own depth when it is a match root, else `base`.
    cb: u8,
    /// It is in the window, as every frame above it is (a chunk's first frames, pushed for its position, may not be).
    inw: bool,
    /// Its nonempty children seen whole in this chunk (a child split across chunks is counted where they're merged).
    kids: u64,
    a: Acc,
    b: Acc,
    /// The chunk's drawn nodes when it was pushed: what follows is its subtree's (a Δ map drops them unless it opens).
    mark: usize,
    /// Its directory's read day at the scan (`day + 1`, 0: none), when the view asks for ages.
    rd: u16,
}

#[derive(Clone, Copy, Debug)]
struct NodeOut {
    key: u64,
    depth: u8,
    /// The node is a match root.
    matched: bool,
    kids: u64,
    a: Acc,
    b: Acc,
    /// Its own read day at the scan (`day + 1`, 0: none), when the view asks for ages.
    rd: u16,
}

/// A match root's sums in one chunk, by its key (a directory's id, an object's `OBJ | first row`, `FOLDER`): what passes
/// the query, per side, and its live objects the negatives exclude. No path: one is built only for a root the answer
/// lists (`shard_answer`), so a search's cost doesn't grow with its roots' paths.
#[derive(Clone, Copy, Debug)]
struct RootOut {
    key: u64,
    a: Acc,
    b: Acc,
    xa: u64,
    xb: u64,
}

impl RootOut {
    fn empty() -> RootOut {
        RootOut { key: NOROOT, a: Acc::default(), b: Acc::default(), xa: 0, xb: 0 }
    }
}

/// An excluded path's live objects in one chunk, per side, by its key.
#[derive(Clone, Copy, Debug)]
struct ExclOut {
    key: u64,
    a: Acc,
    b: Acc,
}

/// What a pass read.
#[derive(Clone, Copy, Default, Debug, Serialize)]
pub struct Touched {
    /// Object rows whose `vf`, `vt`, `size` were read (under a search, only rows of matching paths).
    pub rows: u64,
    /// Rows whose `name` a search read (every row it walked).
    pub named: u64,
    /// Rows that also read the filter columns (`owner` + `cls` for an owner scope, `cls` for a class scope).
    pub filtered: u64,
    /// Rows of object paths that are nodes (also read `cont`).
    pub cont: u64,
    /// Directories visited (`ddepth`, `dend`, `dlo`, `dhi`; `dname` under a search).
    pub dirs: u64,
    /// Rows under a decided-false directory, never read.
    pub skipped: u64,
}

impl Touched {
    pub fn add(&mut self, o: &Touched) {
        self.rows += o.rows;
        self.named += o.named;
        self.filtered += o.filtered;
        self.cont += o.cont;
        self.dirs += o.dirs;
        self.skipped += o.skipped;
    }

    /// Bytes read: 12 per row (16 with ages' `mtime`), + 4 for `name`, + 3 / 1 for the owner / class columns, + ⅛ for
    /// `cont`; 13 per directory (+ 4 for its name under a search); + the dictionary bytes the search scanned.
    pub fn bytes(&self, c: &SCompiled) -> u64 {
        let filt = if c.owners.is_some() { 3.0 } else if c.classes.is_some() { 1.0 } else { 0.0 };
        let dn = if c.search.is_some() { 4.0 } else { 0.0 };
        let row = if c.ages { 16.0 } else { 12.0 };
        let b = row * self.rows as f64 + 4.0 * self.named as f64 + filt * self.filtered as f64 + self.cont as f64 / 8.0 + (13.0 + dn) * self.dirs as f64;
        b as u64 + c.search.as_ref().map_or(0, |s| s.dict_bytes)
    }
}

#[derive(Default)]
struct ChunkOut {
    done: Vec<NodeOut>,
    partial: Vec<NodeOut>,
    /// The folder's nonempty children seen whole in this chunk.
    root_kids: u64,
    a: Acc,
    b: Acc,
    errors: u64,
    t: Touched,
    /// A search's match roots and excluded paths holding live objects in this chunk (a root or path across chunks:
    /// one piece in each).
    roots: Vec<RootOut>,
    excl: Vec<ExclOut>,
}

struct Ctx<'a> {
    ix: &'a SlimIndex,
    c: &'a SCompiled,
    /// The running totals every chunk (of every in-process shard) has published: a lower bound on the view's.
    ga: &'a AtomicU64,
    gb: &'a AtomicU64,
    /// A Δ map's (`Cut::delta`) lower bound on its totals, fixed for the pass (`delta_lo`): what its cuts run against.
    delta_lo: Option<u64>,
}

/// Object row `r`'s `cont` bit.
#[inline(always)]
fn cont_bit(cont: &[u64], r: usize) -> bool {
    unsafe { *cont.get_unchecked(r >> 6) >> (r & 63) & 1 != 0 }
}

/// The columns a chunk reads, as plain slices (no per-access `Col` dispatch in the loops).
#[derive(Clone, Copy)]
struct Cols<'a> {
    vf: &'a [u16],
    vt: &'a [u16],
    size: &'a [u64],
    name: &'a [u32],
    owner: &'a [u16],
    cls: &'a [u8],
    cont: &'a [u64],
    /// The ages' `mtime` (empty: the pack has none).
    mt: &'a [u32],
    ddepth: &'a [u8],
    dname: &'a [u32],
    dlo: &'a [u32],
    dhi: &'a [u32],
    dend: &'a [u32],
    dever: &'a [u64],
}

impl<'a> Cols<'a> {
    fn of(ix: &'a SlimIndex) -> Cols<'a> {
        Cols {
            vf: &ix.vf,
            vt: &ix.vt,
            size: &ix.size,
            name: &ix.name,
            owner: &ix.owner,
            cls: &ix.cls,
            cont: &ix.cont,
            mt: &ix.mtime,
            ddepth: &ix.ddepth,
            dname: &ix.dname,
            dlo: &ix.dlo,
            dhi: &ix.dhi,
            dend: &ix.dend,
            dever: &ix.dever,
        }
    }
}

/// `AGE`: a view asking for ages (never with `DIFF`).
struct Chunk<'a, const SEARCH: bool, const DIFF: bool, const FILT: bool, const AGE: bool> {
    ctx: &'a Ctx<'a>,
    k: Cols<'a>,
    lo: usize,
    hi: usize,
    st: Vec<Frame>,
    mask: [u32; 257],
    pstate: Vec<[u32; 257]>,
    out: ChunkOut,
    sp: usize,
    run_a: u64,
    run_b: u64,
    pub_a: u64,
    pub_b: u64,
    since: u64,
    /// The largest side's running total as last published: chunks drop whole nodes the cut fails against it.
    gtot: u64,
    /// `deep`'s per-depth row bounds (only a depth it entered is read, so never cleared between calls).
    hi_at: Vec<usize>,
    /// Per depth below the folder (1..=window), the bytes a node needs against `gtot` (`Cut::min_bytes`), kept as
    /// `gtot` moves: what the pruning bound and the fast object path compare with.
    thr: [u64; 65],
    /// Whether the `dever` bound applies at all: the pack has it, the rule can drop nodes, `$FSB_NO_PRUNE` unset.
    pruning: bool,
    /// A physical shard's edges (`slim::Edge`): its first / last object path continues in another shard.
    edge_first: bool,
    edge_last: bool,
    /// A search's current path, per depth (the folder's and below): the match root of its prefix at that depth
    /// (`NOROOT`: none yet; `FOLDER`: the folder).
    rk: [u64; 257],
    /// The root the latest rows were summed into (`NOROOT`: none): flushed to `out.roots` when another starts.
    rcur: RootOut,
    /// `assigned_at`'s cursor into the owner regions' spans.
    rp: usize,
}

#[inline(never)]
fn sum_live(vf: &[u16], vt: &[u16], size: &[u64], s: u16) -> Acc {
    let (mut b, mut n) = (0u64, 0u64);
    for ((&f, &t), &z) in vf.iter().zip(vt).zip(size) {
        let l = ((f <= s) & (s < t)) as u64;
        b += z & l.wrapping_neg();
        n += l;
    }
    Acc { bytes: b, files: n, m: 0 }
}

/// `sum_live` with the live rows' newest `mtime` (a view asking for ages).
#[inline(never)]
fn sum_live_m(vf: &[u16], vt: &[u16], size: &[u64], mt: &[u32], s: u16) -> Acc {
    let (mut b, mut n, mut m) = (0u64, 0u64, 0u32);
    for (((&f, &t), &z), &w) in vf.iter().zip(vt).zip(size).zip(mt) {
        let l = ((f <= s) & (s < t)) as u64;
        b += z & l.wrapping_neg();
        n += l;
        m = m.max(w & (l as u32).wrapping_neg());
    }
    Acc { bytes: b, files: n, m }
}

/// `sum_live`(`2`) under an owner and / or class scope, for rows whose slices are whole (no complex row in the range):
/// a row counts when live and its owner's byte in `own` (when given) and its class's bit in `cm` (when given) are set.
/// `AGE`: the counted rows' newest `mtime` too (side `a`).
#[inline(never)]
fn sum_filt<const DIFF: bool, const OWN: bool, const CLS: bool, const AGE: bool>(k: &Cols, a: usize, b: usize, own: &[u8], cm: u8, s: u16, s2: u16) -> (Acc, Acc) {
    let (mut x, mut y) = (Acc::default(), Acc::default());
    for r in a..b {
        let (f, t, z) = (k.vf[r], k.vt[r], k.size[r]);
        let mut ok = 1u64;
        if OWN {
            ok &= own[k.owner[r] as usize] as u64;
        }
        if CLS {
            ok &= ((cm >> ((k.cls[r] >> CLS_SHIFT) & 3)) & 1) as u64;
        }
        let l = ((f <= s) & (s < t)) as u64 & ok;
        x.bytes += z & l.wrapping_neg();
        x.files += l;
        if AGE {
            x.m = x.m.max(k.mt[r] & (l as u32).wrapping_neg());
        }
        if DIFF {
            let l2 = ((f <= s2) & (s2 < t)) as u64 & ok;
            y.bytes += z & l2.wrapping_neg();
            y.files += l2;
        }
    }
    (x, y)
}

#[inline(never)]
fn sum_live2(vf: &[u16], vt: &[u16], size: &[u64], s: u16, s2: u16) -> (Acc, Acc) {
    let (mut b, mut n, mut b2, mut n2) = (0u64, 0u64, 0u64, 0u64);
    for ((&f, &t), &z) in vf.iter().zip(vt).zip(size) {
        let l = ((f <= s) & (s < t)) as u64;
        let l2 = ((f <= s2) & (s2 < t)) as u64;
        b += z & l.wrapping_neg();
        n += l;
        b2 += z & l2.wrapping_neg();
        n2 += l2;
    }
    (Acc { bytes: b, files: n, m: 0 }, Acc { bytes: b2, files: n2, m: 0 })
}

impl<'a, const SEARCH: bool, const DIFF: bool, const FILT: bool, const AGE: bool> Chunk<'a, SEARCH, DIFF, FILT, AGE> {
    /// Whether the rows' `mtime` is read: a view asking for ages, on a pack that has it.
    #[inline(always)]
    fn am(&self) -> bool {
        AGE && !self.k.mt.is_empty()
    }

    #[inline(always)]
    fn atom_bits(&mut self, id: u32, d: usize) {
        let s: &Search = self.ctx.c.search.as_ref().unwrap();
        let mut m = self.mask[d - 1];
        for (bit, bs) in &s.name_atoms {
            if bs.get(id) {
                m |= 1 << bit;
            }
        }
        for (j, pa) in s.path_atoms.iter().enumerate() {
            let k = pa.parts.len();
            let mut sat = 0u32;
            for (i, bs) in pa.parts.iter().enumerate() {
                if bs.get(id) {
                    sat |= 1 << i;
                }
            }
            let st = (sat & 1) | ((self.pstate[j][d - 1] << 1) & sat);
            self.pstate[j][d] = st;
            if st >> (k - 1) & 1 != 0 {
                m |= 1 << pa.bit;
            }
        }
        self.mask[d] = m;
    }

    /// The match root of the current path's prefix at depth `d` (directory `key`, its mask just set): its parent's, else
    /// the prefix itself where the positive part and the expression both hold (`Search::pos_lut`), else none.
    #[inline(always)]
    fn set_root(&mut self, d: usize, key: u64) {
        if self.rk[d - 1] != NOROOT {
            self.rk[d] = self.rk[d - 1];
        } else {
            let s = self.ctx.c.search.as_ref().unwrap();
            let m = self.mask[d] as usize;
            self.rk[d] = if s.pos_lut[m] && s.lut[m] { key } else { NOROOT };
        }
    }

    /// The register on root `key`, the last one flushed when it differs: a root's rows are contiguous, so its sums are
    /// one register's.
    #[inline]
    fn root_at(&mut self, key: u64) -> &mut RootOut {
        if self.rcur.key != key {
            self.flush_root();
            self.rcur = RootOut { key, ..RootOut::empty() };
        }
        &mut self.rcur
    }

    fn flush_root(&mut self) {
        if self.rcur.key != NOROOT {
            let r = std::mem::replace(&mut self.rcur, RootOut::empty());
            self.out.roots.push(r);
        }
    }

    /// Sums that pass the query, into the match root of the current path's prefix at depth `d`.
    #[inline]
    fn to_root(&mut self, d: usize, x: Acc, y: Acc) {
        let key = self.rk[d];
        if key == NOROOT || !(x.nonzero() || y.nonzero()) {
            return;
        }
        let r = self.root_at(key);
        r.a.add(x);
        r.b.add(y);
    }

    /// Live versions in `[a, b)` per side, whatever their owners and classes (inside its spans, under a staged scope):
    /// an excluded path's.
    fn live_in(&mut self, a: usize, b: usize) -> (Acc, Acc) {
        let k = self.k;
        let c = self.ctx.c;
        let (sa, sb) = (c.sa, c.sb.unwrap_or(0));
        let sum = |lo: usize, hi: usize| {
            if DIFF {
                sum_live2(&k.vf[lo..hi], &k.vt[lo..hi], &k.size[lo..hi], sa, sb)
            } else {
                (sum_live(&k.vf[lo..hi], &k.vt[lo..hi], &k.size[lo..hi], sa), Acc::default())
            }
        };
        let Some(st) = &c.staged else {
            self.out.t.rows += (b - a) as u64;
            return sum(a, b);
        };
        let (mut x, mut y) = (Acc::default(), Acc::default());
        let mut i = st.partition_point(|s| (s.1 as usize) <= a);
        while i < st.len() && (st[i].0 as usize) < b {
            let (lo, hi) = ((st[i].0 as usize).max(a), (st[i].1 as usize).min(b));
            let (p, q) = sum(lo, hi);
            x.add(p);
            y.add(q);
            self.out.t.rows += (hi - lo) as u64;
            i += 1;
        }
        (x, y)
    }

    /// An excluded path at depth `d` (directory `key`'s rows `[a, b)`, or an object's versions, `key` `OBJ | first row`)
    /// when a match root holds it (the prefix at `d − 1`'s): its live objects listed, and counted toward its root's
    /// presence on each side. Whether its rows were read.
    fn excluded(&mut self, key: u64, d: usize, a: usize, b: usize) -> bool {
        let up = self.rk[d - 1];
        if up == NOROOT {
            return false;
        }
        let (x, y) = self.live_in(a, b);
        if x.files == 0 && y.files == 0 {
            return true;
        }
        let r = self.root_at(up);
        r.xa += x.files;
        r.xb += y.files;
        self.out.excl.push(ExclOut { key, a: x, b: y });
        true
    }

    /// One object path's live versions `[r, e)`, filtered, per side.
    #[inline(always)]
    fn sum_path(&mut self, r: usize, e: usize) -> (Acc, Acc) {
        let k = self.k;
        let c = self.ctx.c;
        let am = self.am();
        let (sa, sb) = (c.sa, c.sb.unwrap_or(0));
        let (mut x, mut y) = (Acc::default(), Acc::default());
        for v in r..e {
            let (f0, t0) = (k.vf[v], k.vt[v]);
            let la = f0 <= sa && sa < t0;
            let lbv = DIFF && f0 <= sb && sb < t0;
            if !(la || lbv) {
                continue;
            }
            let (bytes, cnt) = if FILT {
                let q = self.filtered(v);
                if q.1 == 0 {
                    continue;
                }
                q
            } else {
                (k.size[v], 1)
            };
            if la {
                x.bytes += bytes;
                x.files += cnt;
                if am {
                    x.m = x.m.max(k.mt[v]);
                }
            }
            if lbv {
                y.bytes += bytes;
                y.files += cnt;
            }
        }
        (x, y)
    }

    /// One object path's versions `[r, e)` at depth `d` under a search (`start`: its first row, before `r` when the
    /// chunk starts inside it): whether its name passes, and then its sums, added to its match root (its parent's, else
    /// the object itself); failing under a root, it is excluded.
    #[inline]
    fn search_path(&mut self, r: usize, e: usize, d: usize, start: usize) -> (bool, Acc, Acc) {
        let name = self.k.name[r];
        self.atom_bits(name, d);
        if !self.ctx.c.search.as_ref().unwrap().lut[self.mask[d] as usize] {
            self.excluded(OBJ | start as u64, d, r, e);
            return (false, Acc::default(), Acc::default());
        }
        let (x, y) = self.sum_path(r, e);
        if x.nonzero() || y.nonzero() {
            let up = self.rk[d - 1];
            let root = self.root_at(if up != NOROOT { up } else { OBJ | start as u64 });
            root.a.add(x);
            root.b.add(y);
        }
        (true, x, y)
    }

    /// A passing row's `(bytes, count)`, `(0, 0)` when it fails a filter (the full pass's `filtered`).
    #[inline]
    fn filtered(&mut self, r: usize) -> (u64, u64) {
        let c = self.ctx.c;
        let ix = self.ctx.ix;
        if let Some(st) = &c.staged {
            while self.sp < st.len() && (st[self.sp].1 as usize) <= r {
                self.sp += 1;
            }
            if !(self.sp < st.len() && st[self.sp].0 as usize <= r) {
                return (0, 0);
            }
        }
        let k = self.k;
        let f = k.cls[r];
        // A file in an owner region is wholly its owner's: the selection keeps it or not, the class scope alone splits it.
        if let Some(x) = self.assigned_at(r) {
            if !c.owners.as_ref().map_or(true, |o| o[x as usize]) {
                return (0, 0);
            }
            if f & COMPLEX == 0 {
                return if c.classes.map_or(true, |m| m >> ((f >> CLS_SHIFT) & 3) & 1 != 0) { (k.size[r], 1) } else { (0, 0) };
            }
            let cx = ix.complex_of(r);
            return match c.classes {
                None => (k.size[r], 1),
                Some(m) if cx.cls_mask & m != 0 => ((0..4).filter(|j| m >> j & 1 != 0 && cx.cls_mask >> j & 1 != 0).map(|j| cx.cls[j]).sum(), 1),
                Some(_) => (0, 0),
            };
        }
        if f & COMPLEX == 0 {
            let own = c.owners.as_ref().map_or(true, |o| o[k.owner[r] as usize]);
            let cls = c.classes.map_or(true, |m| m >> ((f >> CLS_SHIFT) & 3) & 1 != 0);
            return if own && cls { (k.size[r], 1) } else { (0, 0) };
        }
        let cx = ix.complex_of(r);
        let (own_sel, own_pass) = match &c.owners {
            None => (ix.size[r], true),
            Some(o) => {
                let sel = cx.owners.iter().filter(|s| o[s.0 as usize]);
                (sel.clone().map(|s| s.1).sum(), sel.count() > 0)
            }
        };
        let (cls_sel, cls_pass) = match c.classes {
            None => (ix.size[r], true),
            Some(m) => ((0..4).filter(|k| m >> k & 1 != 0 && cx.cls_mask >> k & 1 != 0).map(|k| cx.cls[k]).sum(), cx.cls_mask & m != 0),
        };
        let bytes = match (c.owners.is_some(), c.classes.is_some()) {
            (false, false) => ix.size[r],
            (true, false) => own_sel,
            (false, true) => cls_sel,
            (true, true) => {
                if cx.cls_mask.count_ones() == 1 {
                    if cls_pass { own_sel } else { 0 }
                } else if cx.owners.len() == 1 {
                    if own_pass { cls_sel } else { 0 }
                } else {
                    self.out.errors += 1;
                    0
                }
            }
        };
        if own_pass && cls_pass { (bytes, 1) } else { (0, 0) }
    }

    /// The owner region row `r` is in under an owner selection (`brk::Assigned`), as its owner's id; `None` outside
    /// every region, or with no selection (a region changes nothing else the pass sums). Rows come in order within a
    /// chunk, so a cursor (`rp`) finds it; a row before the cursor's span looks it up again.
    #[inline]
    fn assigned_at(&mut self, r: usize) -> Option<u32> {
        let c = self.ctx.c;
        let asg = &c.assigned;
        if asg.is_empty() || c.owners.is_none() {
            return None;
        }
        if self.rp > 0 && asg[self.rp - 1].1 as usize > r {
            self.rp = asg.partition_point(|s| (s.1 as usize) <= r);
        }
        while self.rp < asg.len() && (asg[self.rp].1 as usize) <= r {
            self.rp += 1;
        }
        (self.rp < asg.len() && asg[self.rp].0 as usize <= r).then(|| asg[self.rp].2)
    }

    /// The frame rows under frame `ti` are summed into: the deepest in the window at or above it.
    #[inline(always)]
    fn target(&self, ti: usize) -> usize {
        (0..=ti).rev().find(|&i| self.st[i].inw).unwrap_or(0)
    }

    fn publish(&mut self, rows: u64) {
        self.since += rows;
        // A Δ map cuts against its fixed bound, never the running totals.
        if self.since < 1 << 16 || !self.ctx.c.cut.prunes() || self.ctx.delta_lo.is_some() {
            return;
        }
        self.since = 0;
        let ta = self.ctx.ga.fetch_add(self.run_a - self.pub_a, Ordering::Relaxed) + self.run_a - self.pub_a;
        let tb = if DIFF { self.ctx.gb.fetch_add(self.run_b - self.pub_b, Ordering::Relaxed) + self.run_b - self.pub_b } else { 0 };
        self.pub_a = self.run_a;
        self.pub_b = self.run_b;
        self.gtot = ta.max(tb);
        self.set_thr();
    }

    /// Rows `[a, b)` summed into frame `t`, and under a search into the match root of the current path's prefix at depth
    /// `rd` (every row summed flat under a search lies under one).
    fn flat(&mut self, t: usize, a: usize, b: usize, rd: usize) {
        let k = self.k;
        let c = self.ctx.c;
        let (sa, sb) = (c.sa, c.sb.unwrap_or(0));
        let n = (b - a) as u64;
        self.out.t.rows += n;
        let am = self.am();
        if !FILT {
            let (x, y) = if DIFF {
                sum_live2(&k.vf[a..b], &k.vt[a..b], &k.size[a..b], sa, sb)
            } else if am {
                (sum_live_m(&k.vf[a..b], &k.vt[a..b], &k.size[a..b], &k.mt[a..b], sa), Acc::default())
            } else {
                (sum_live(&k.vf[a..b], &k.vt[a..b], &k.size[a..b], sa), Acc::default())
            };
            self.st[t].a.add(x);
            self.run_a += x.bytes;
            if DIFF {
                self.st[t].b.add(y);
                self.run_b += y.bytes;
            }
            if SEARCH {
                self.to_root(rd, x, y);
            }
            self.publish((b - a) as u64);
            return;
        }
        self.out.t.filtered += n;
        let (mut x, mut y) = (Acc::default(), Acc::default());
        if c.owners.is_none() || c.assigned.is_empty() {
            (x, y) = self.flat_piece(a, b, None);
        } else {
            // Owner regions: each region's rows wholly its owner's, the others their own slices.
            let asg = &c.assigned;
            let mut i = asg.partition_point(|s| (s.1 as usize) <= a);
            let mut o = a;
            while o < b {
                let inside = i < asg.len() && (asg[i].0 as usize) <= o;
                let e = if inside { (asg[i].1 as usize).min(b) } else if i < asg.len() { (asg[i].0 as usize).min(b) } else { b };
                let (p, q) = self.flat_piece(o, e, inside.then(|| asg[i].2));
                x.add(p);
                y.add(q);
                if inside {
                    i += 1;
                }
                o = e;
            }
        }
        self.st[t].a.add(x);
        self.run_a += x.bytes;
        if DIFF {
            self.st[t].b.add(y);
            self.run_b += y.bytes;
        }
        if SEARCH {
            self.to_root(rd, x, y);
        }
        self.publish(n);
    }

    /// `flat`'s filtered rows `[a, b)`, all in one owner region (`who`: its owner) or none: per side, what passes. Every
    /// row a whole slice: branchless, a staged scope as the row spans it keeps, a region's owner decided once (only the
    /// class scope splits its rows). Else row by row (`sum_path`).
    fn flat_piece(&mut self, a: usize, b: usize, who: Option<u32>) -> (Acc, Acc) {
        let c = self.ctx.c;
        let n = (b - a) as u64;
        if who.is_some_and(|x| !c.owners.as_ref().is_some_and(|o| o[x as usize])) {
            // A region whose owner the selection leaves out: none of its rows count, none is read.
            self.out.t.rows -= n;
            self.out.t.filtered -= n;
            return (Acc::default(), Acc::default());
        }
        let ix = self.ctx.ix;
        let cx = ix.complex_rows.partition_point(|&r| (r as usize) < a);
        if cx < ix.complex_rows.len() && (ix.complex_rows[cx] as usize) < b {
            // Some row's slices are complex: row by row.
            return self.sum_path(a, b);
        }
        let k = self.k;
        let (sa, sb) = (c.sa, c.sb.unwrap_or(0));
        let am = self.am();
        let own: &[u8] = c.own_u8.as_deref().unwrap_or(&[]);
        let cm = c.classes.unwrap_or(0);
        let own_on = c.owners.is_some() && who.is_none();
        let sum = |lo: usize, hi: usize| -> (Acc, Acc) {
            match (own_on, c.classes.is_some(), am) {
                (true, true, false) => sum_filt::<DIFF, true, true, false>(&k, lo, hi, own, cm, sa, sb),
                (true, false, false) => sum_filt::<DIFF, true, false, false>(&k, lo, hi, own, cm, sa, sb),
                (false, true, false) => sum_filt::<DIFF, false, true, false>(&k, lo, hi, own, cm, sa, sb),
                (false, false, false) => sum_filt::<DIFF, false, false, false>(&k, lo, hi, own, cm, sa, sb),
                (true, true, true) => sum_filt::<DIFF, true, true, true>(&k, lo, hi, own, cm, sa, sb),
                (true, false, true) => sum_filt::<DIFF, true, false, true>(&k, lo, hi, own, cm, sa, sb),
                (false, true, true) => sum_filt::<DIFF, false, true, true>(&k, lo, hi, own, cm, sa, sb),
                (false, false, true) => sum_filt::<DIFF, false, false, true>(&k, lo, hi, own, cm, sa, sb),
            }
        };
        let (mut x, mut y) = (Acc::default(), Acc::default());
        match &c.staged {
            None => {
                let (p, q) = sum(a, b);
                x.add(p);
                y.add(q);
            }
            Some(st) => {
                // Only the spans' rows are read.
                self.out.t.rows -= n;
                self.out.t.filtered -= n;
                let mut i = st.partition_point(|s| (s.1 as usize) <= a);
                while i < st.len() && (st[i].0 as usize) < b {
                    let (lo, hi) = ((st[i].0 as usize).max(a), (st[i].1 as usize).min(b));
                    self.out.t.rows += (hi - lo) as u64;
                    self.out.t.filtered += (hi - lo) as u64;
                    let (p, q) = sum(lo, hi);
                    x.add(p);
                    y.add(q);
                    i += 1;
                }
            }
        }
        (x, y)
    }

    /// Rows `[a, b)`: the direct object children (at depth `d`) of an undecided frame at the window's deepest level,
    /// each path summed into frame `t` where its own name passes (`search_path`).
    fn flat_search(&mut self, t: usize, a: usize, b: usize, d: usize) {
        let k = self.k;
        self.out.t.named += (b - a) as u64;
        let (mut x, mut y) = (Acc::default(), Acc::default());
        let mut r = a;
        while r < b {
            let mut e = r + 1;
            while e < b && cont_bit(k.cont, e) {
                e += 1;
            }
            let start = if r == self.lo && cont_bit(k.cont, r) { self.ctx.ix.obj_rows(r).0 } else { r };
            let (pass, p, q) = self.search_path(r, e, d, start);
            if pass {
                self.out.t.rows += (e - r) as u64;
                if FILT {
                    self.out.t.filtered += (e - r) as u64;
                }
                x.add(p);
                y.add(q);
            }
            r = e;
        }
        self.st[t].a.add(x);
        self.run_a += x.bytes;
        if DIFF {
            self.st[t].b.add(y);
            self.run_b += y.bytes;
        }
        self.publish((b - a) as u64);
    }

    /// A search below the window: frame `ti` (at the deepest level or below, undecided) from object row `o` to `e`, the
    /// directories from `j` on. One loop over objects and directories with per-depth bounds instead of frames, every
    /// passing row summed into the window node; a directory whose atoms decide the expression is summed flat or skipped
    /// whole. Returns where it stopped: `(o, j)`.
    fn deep(&mut self, ti: usize, mut o: usize, e: usize, mut j: usize) -> (usize, usize) {
        let k = self.k;
        let ix = self.ctx.ix;
        let c = self.ctx.c;
        let nd = k.ddepth.len();
        let t = self.target(ti);
        let d0 = self.st[ti].depth as usize;
        let lut: &[bool] = &c.search.as_ref().unwrap().lut;
        // The chunk's buffer, held locally for the loop (only a depth entered in this call is read: never cleared).
        let mut hi_at = std::mem::take(&mut self.hi_at);
        let mut cur = d0;
        let (mut x, mut y) = (Acc::default(), Acc::default());
        let (mut rows, mut dirs, mut passed) = (0u64, 0u64, 0u64);
        loop {
            while cur > d0 && hi_at[cur] <= o {
                cur -= 1;
            }
            let bound = if cur > d0 { hi_at[cur].min(e) } else { e };
            let next = if j < nd && (k.dlo[j] as usize) < bound { k.dlo[j] as usize } else { bound };
            // `cur`'s direct objects, a path at a time.
            let dd = cur + 1;
            let mut r = o;
            while r < next {
                let mut z = r + 1;
                while z < next && cont_bit(k.cont, z) {
                    z += 1;
                }
                let start = if r == self.lo && cont_bit(k.cont, r) { ix.obj_rows(r).0 } else { r };
                let (pass, p, q) = self.search_path(r, z, dd, start);
                if pass {
                    passed += (z - r) as u64;
                    x.add(p);
                    y.add(q);
                }
                r = z;
            }
            rows += (next - o) as u64;
            o = next;
            if o >= e {
                break;
            }
            if o == bound {
                continue;
            }
            // Enter directory `j`, a child of `cur`.
            let dj = cur + 1;
            self.atom_bits(k.dname[j], dj);
            self.set_root(dj, j as u64);
            dirs += 1;
            let jhi = k.dhi[j] as usize;
            match c.dec[self.mask[dj] as usize] {
                NO => {
                    let z = jhi.min(e);
                    if !self.excluded(j as u64, dj, o, z) {
                        self.out.t.skipped += (z - o) as u64;
                    }
                    o = z;
                    j = k.dend[j] as usize + 1;
                }
                YES => {
                    let z = jhi.min(e);
                    self.flat(t, o, z, dj);
                    o = z;
                    j = k.dend[j] as usize + 1;
                }
                _ => {
                    if !ix.dself.is_empty() {
                        // Its own versions: the directory's path's atoms decide them.
                        let z = ix.own_end(j).min(e);
                        if z > o {
                            if lut[self.mask[dj] as usize] {
                                self.flat(t, o, z, dj);
                            }
                            o = z;
                        }
                    }
                    cur = dj;
                    hi_at[dj] = jhi;
                    j += 1;
                }
            }
        }
        self.out.t.rows += passed;
        self.out.t.named += rows;
        if FILT {
            self.out.t.filtered += passed;
        }
        self.out.t.dirs += dirs;
        self.st[t].a.add(x);
        self.run_a += x.bytes;
        if DIFF {
            self.st[t].b.add(y);
            self.run_b += y.bytes;
        }
        self.publish(rows);
        self.hi_at = hi_at;
        (o, j)
    }

    /// Rows `[a, b)`: direct children of frame `ti` at a depth in the window, each object path a node.
    fn obj_nodes(&mut self, ti: usize, a: usize, b: usize) {
        let ix = self.ctx.ix;
        let k = self.k;
        let c = self.ctx.c;
        let d = self.st[ti].depth as usize + 1;
        let need_search = SEARCH && self.st[ti].dec == UNDECIDED;
        let n = (b - a) as u64;
        self.out.t.rows += n;
        self.out.t.cont += n;
        if need_search {
            self.out.t.named += n;
        }
        if FILT {
            self.out.t.filtered += n;
        }
        let mut r = a;
        while r < b {
            let start = if r == self.lo && cont_bit(k.cont, r) { ix.obj_rows(r).0 } else { r };
            let mut e = r + 1;
            while e < b && cont_bit(k.cont, e) {
                e += 1;
            }
            let continues = (e == self.hi && e < k.vf.len() && cont_bit(k.cont, e)) || (e == k.vf.len() && self.edge_last);
            let cut_before = start < self.lo || (start == 0 && self.edge_first);
            // Under a search, the object is its own match root when its parent's path holds none.
            let own_root = SEARCH && self.rk[d - 1] == NOROOT;
            let (pass, x, y) = if need_search {
                self.search_path(r, e, d, start)
            } else {
                let (x, y) = self.sum_path(r, e);
                if SEARCH {
                    self.to_root(d - 1, x, y);
                }
                (true, x, y)
            };
            if x.nonzero() || y.nonzero() {
                let rd = if AGE { ix.obj_read_at(r, e, c.sa) } else { 0 };
                let n = NodeOut { key: OBJ | start as u64, depth: d as u8, matched: own_root && pass, kids: 0, a: x, b: y, rd };
                let split = cut_before || continues;
                if split {
                    self.out.partial.push(n);
                } else if c.cut.keep_from(x.bytes.max(y.bytes), d as u8, self.st[ti].cb, self.gtot) {
                    self.out.done.push(n);
                }
                let f = &mut self.st[ti];
                if !split {
                    f.kids += 1;
                }
                f.a.add(x);
                self.run_a += x.bytes;
                if DIFF {
                    f.b.add(y);
                    self.run_b += y.bytes;
                }
            }
            // The lower bound moves within a run too: a flat directory's millions of small objects are dropped
            // here, not handed to the assembly.
            self.publish((e - r) as u64);
            r = e;
        }
    }

    /// `obj_nodes` for a plain view or diff (no filter, no search left to decide), in one tight loop: each path's live
    /// versions summed, the nonempty ones counted, and a node emitted only for a path at least `Cut::min_bytes` (against
    /// the running total, per block of 64K rows). A path split at the chunk's edge goes through `obj_nodes`. Same nodes,
    /// sums and counts as `obj_nodes`.
    fn obj_nodes_fast(&mut self, ti: usize, a: usize, b: usize) {
        let k = self.k;
        let n = k.vf.len();
        // The chunk's first path, when it started before the chunk (or in the previous shard).
        let mut x0 = a;
        if a == self.lo && cont_bit(k.cont, a) {
            x0 += 1;
            while x0 < b && cont_bit(k.cont, x0) {
                x0 += 1;
            }
            self.obj_nodes(ti, a, x0);
        }
        // The chunk's last path, when it continues past the chunk (or into the next shard).
        let mut x1 = b;
        if x1 > x0 && b == self.hi && ((b < n && cont_bit(k.cont, b)) || (b == n && self.edge_last)) {
            x1 -= 1;
            while x1 > x0 && cont_bit(k.cont, x1) {
                x1 -= 1;
            }
        }
        let c = self.ctx.c;
        let (sa, sb) = (c.sa, c.sb.unwrap_or(0));
        let d = self.st[ti].depth + 1;
        let am = self.am();
        let nn = (x1 - x0) as u64;
        self.out.t.rows += nn;
        self.out.t.cont += nn;
        let mut x = x0;
        while x < x1 {
            let mut y = (x + (1 << 16)).min(x1);
            while y < x1 && cont_bit(k.cont, y) {
                y += 1;
            }
            let tmin = self.thr[(d - self.st[ti].cb) as usize];
            let (mut ta, mut tb) = (Acc::default(), Acc::default());
            let mut cnt = 0u64;
            let mut r = x;
            while r < y {
                let s = r;
                let (mut u, mut v) = (Acc::default(), Acc::default());
                loop {
                    let (f0, t0, z) = (k.vf[r], k.vt[r], k.size[r]);
                    let la = ((f0 <= sa) & (sa < t0)) as u64;
                    u.bytes += z & la.wrapping_neg();
                    u.files += la;
                    if am {
                        u.m = u.m.max(k.mt[r] & (la as u32).wrapping_neg());
                    }
                    if DIFF {
                        let lb = ((f0 <= sb) & (sb < t0)) as u64;
                        v.bytes += z & lb.wrapping_neg();
                        v.files += lb;
                    }
                    r += 1;
                    if r >= y || !cont_bit(k.cont, r) {
                        break;
                    }
                }
                if u.files | v.files != 0 {
                    cnt += 1;
                    ta.add(u);
                    tb.add(v);
                    if u.bytes.max(v.bytes) >= tmin {
                        // Under a search only a decided frame comes here: its root holds these objects.
                        let rd = if AGE { self.ctx.ix.obj_read_at(s, r, sa) } else { 0 };
                        self.out.done.push(NodeOut { key: OBJ | s as u64, depth: d, matched: false, kids: 0, a: u, b: v, rd });
                    }
                }
            }
            let f = &mut self.st[ti];
            f.kids += cnt;
            f.a.add(ta);
            self.run_a += ta.bytes;
            if DIFF {
                f.b.add(tb);
                self.run_b += tb.bytes;
            }
            if SEARCH {
                self.to_root(d as usize - 1, ta, tb);
            }
            self.publish((y - x) as u64);
            x = y;
        }
        if x1 < b {
            self.obj_nodes(ti, x1, b);
        }
    }

    fn pop(&mut self) {
        let f = self.st.pop().unwrap();
        if !f.inw {
            return;
        }
        let split = f.partial || f.dhi as usize > self.hi || self.ctx.ix.is_open(f.node as usize);
        // A Δ map draws nothing under a directory that doesn't open: drop what its subtree drew (a split one's verdict
        // waits for its sums: `shard_answer`, the merge).
        if let Some(lo) = self.ctx.delta_lo {
            if !split && !self.ctx.c.cut.opens([f.a.bytes, f.a.files], [f.b.bytes, f.b.files], f.depth, f.cb, lo) {
                self.out.done.truncate(f.mark);
            }
        }
        let p = self.st.last_mut().unwrap();
        p.a.add(f.a);
        if DIFF {
            p.b.add(f.b);
        }
        if f.a.nonzero() || f.b.nonzero() {
            if !split {
                p.kids += 1;
            }
            let n = NodeOut { key: f.node, depth: f.depth, matched: f.matched, kids: f.kids, a: f.a, b: f.b, rd: f.rd };
            if split {
                self.out.partial.push(n);
            } else if self.ctx.c.cut.keep_from(f.a.bytes.max(f.b.bytes), f.depth, f.base, self.gtot) {
                self.out.done.push(n);
            }
        }
    }

    /// A walked frame's own object versions `[a, b)` (a path that is also a directory): the node's own bytes, matched
    /// by its own path's atoms.
    fn own(&mut self, ti: usize, a: usize, b: usize) {
        if SEARCH && self.st[ti].dec == UNDECIDED && !self.ctx.c.search.as_ref().unwrap().lut[self.mask[self.st[ti].depth as usize] as usize] {
            return;
        }
        let t = self.target(ti);
        self.flat(t, a, b, self.st[ti].depth as usize);
    }

    /// Push directory `j` (a child of the top frame).
    fn push(&mut self, j: usize, partial: bool) {
        let k = self.k;
        let d = k.ddepth[j];
        let parent = self.st.last().unwrap();
        let (parent_dec, base, up_inw) = (parent.dec, parent.cb, parent.inw);
        let mut dec = parent_dec;
        // Under a search: whether the directory is a match root (the first prefix of its path the query matches).
        let mut matched = false;
        if SEARCH {
            let du = d as usize;
            if parent_dec == UNDECIDED {
                self.atom_bits(k.dname[j], du);
                dec = self.ctx.c.dec[self.mask[du] as usize];
                self.set_root(du, j as u64);
                matched = self.rk[du] == j as u64;
            } else {
                // Decided above: a decided-true parent's root holds it (a decided-false one's children aren't pushed).
                self.rk[du] = self.rk[du - 1];
            }
        }
        self.out.t.dirs += 1;
        let mark = self.out.done.len();
        let rd = if AGE { self.ctx.ix.node_read_at(j, self.ctx.c.sa) } else { 0 };
        let cut = &self.ctx.c.cut;
        let inw = up_inw && d <= cut.maxd() && d - base <= cut.levels;
        let cb = if matched { d } else { base };
        self.st.push(Frame { node: j as u64, depth: d, dhi: k.dhi[j], dend: k.dend[j], dec, partial, matched, base, cb, inw, kids: 0, a: Acc::default(), b: Acc::default(), mark, rd });
    }

    /// Whether frame `ti`'s children are in the window (`Cut::kids_in`): its direct objects are nodes, its directories
    /// are walked.
    #[inline]
    fn kids_in(&self, ti: usize) -> bool {
        let f = &self.st[ti];
        f.inw && self.ctx.c.cut.kids_in(f.depth, f.cb)
    }

    /// Whether frame `ti` sums its rows flat (`Some(true)`), skips them (`Some(false)`), or is walked (`None`).
    #[inline]
    fn mode(&self, ti: usize) -> Option<bool> {
        let f = &self.st[ti];
        if SEARCH && f.dec == NO {
            return Some(false);
        }
        if ti > 0 && !self.kids_in(ti) && (!SEARCH || f.dec == YES) {
            return Some(true);
        }
        // A staged scope: a directory none of whose rows is staged contributes nothing.
        if ti > 0 && FILT && !self.staged_in(f.node as usize) {
            return Some(false);
        }
        // A directory that can't be drawn (`pruned`) is summed flat, unless a search is undecided under it (then
        // `deep` sums its matches, as below the window).
        if (!SEARCH || f.dec == YES) && self.pruned(ti) {
            return Some(true);
        }
        None
    }

    /// Whether frame `ti`'s directory can't be drawn, nor anything under it: every version's bytes under it together
    /// (`dever`, an upper bound on its bytes at any scan, under any filter or search) is under what its depth needs
    /// against the running total, its levels counted from its base. (Under a match root a level's threshold is lower
    /// than the root's, but nothing under a root is drawn unless the root is.)
    #[inline]
    fn pruned(&self, ti: usize) -> bool {
        if !self.pruning || ti == 0 {
            return false;
        }
        let f = &self.st[ti];
        f.inw && self.k.dever[f.node as usize] < self.thr[(f.depth - f.base) as usize]
    }

    /// `thr` from the running total (after it moves).
    fn set_thr(&mut self) {
        let c = self.ctx.c;
        for r in 1..=(c.maxd - c.dp) as usize {
            self.thr[r] = c.cut.min_bytes(c.dp + r as u8, self.gtot);
        }
    }

    /// Whether directory `j`'s rows meet a staged span (always, without a staged scope).
    #[inline]
    fn staged_in(&self, j: usize) -> bool {
        let Some(st) = &self.ctx.c.staged else { return true };
        let (a, b) = (self.k.dlo[j], self.k.dhi[j]);
        let i = st.partition_point(|s| s.1 <= a);
        i < st.len() && st[i].0 < b
    }

    fn run(mut self) -> ChunkOut {
        let ix = self.ctx.ix;
        let c = self.ctx.c;
        let (lo, hi) = (self.lo, self.hi);
        let nd = ix.n_d();
        // The first directory starting in this chunk, never the folder or above.
        let c0 = ix.dlo.partition_point(|&x| (x as usize) < lo);
        let mut j = c.folder.map_or(c0, |f| c0.max(f + 1));
        let chain = ix.chain_before(j, lo);
        self.st.push(Frame { node: u64::MAX, depth: c.dp, dhi: u32::MAX, dend: u32::MAX, dec: UNDECIDED, partial: true, matched: false, base: c.dp, cb: c.dp, inw: true, kids: 0, a: Acc::default(), b: Acc::default(), mark: 0, rd: 0 });
        // The folder and its ancestors give the search its first matched atoms; the chain below it is pushed as
        // partial frames, down to the first frame that sums flat or skips.
        if SEARCH {
            for &g in chain.iter().filter(|&&g| ix.ddepth[g as usize] <= c.dp) {
                self.atom_bits(ix.dname[g as usize], ix.ddepth[g as usize] as usize);
            }
            let m = self.mask[c.dp as usize] as usize;
            self.st[0].dec = c.dec[m];
            // The folder is the one match root when the query matches its path (or holds no positive term).
            let s = c.search.as_ref().unwrap();
            self.rk[c.dp as usize] = if s.pos_lut[m] && s.lut[m] { FOLDER } else { NOROOT };
        }
        for &g in chain.iter().filter(|&&g| ix.ddepth[g as usize] > c.dp) {
            if self.mode(self.st.len() - 1).is_some() {
                break;
            }
            self.push(g as usize, true);
        }
        // The threshold's lower bound as other chunks have already published it (a Δ map's: fixed).
        if c.cut.prunes() {
            self.gtot = self.ctx.delta_lo.unwrap_or_else(|| self.ctx.ga.load(Ordering::Relaxed).max(self.ctx.gb.load(Ordering::Relaxed)));
            self.set_thr();
        }
        let mut o = lo;
        // The chunk may start inside the deepest open directory's own versions.
        let ti = self.st.len() - 1;
        if ti > 0 && self.mode(ti).is_none() {
            let e = ix.own_end(self.st[ti].node as usize).min(hi);
            if e > o {
                self.own(ti, o, e);
                o = e;
            }
        }
        loop {
            let ti = self.st.len() - 1;
            let (dhi, dend) = (self.st[ti].dhi as usize, self.st[ti].dend as usize);
            if let Some(sum) = self.mode(ti) {
                let e = dhi.min(hi);
                if e > o {
                    if sum {
                        let t = self.target(ti);
                        self.flat(t, o, e, self.st[ti].depth as usize);
                    } else {
                        // A directory a negative excludes under a match root: read for its liveness alone.
                        let d = self.st[ti].depth as usize;
                        let read = SEARCH && ti > 0 && self.st[ti].dec == NO && self.excluded(self.st[ti].node, d, o, e);
                        if !read {
                            self.out.t.skipped += (e - o) as u64;
                        }
                    }
                }
                o = e;
                if o == dhi && ti > 0 {
                    j = j.max(dend + 1);
                    self.pop();
                    continue;
                }
                break;
            }
            if SEARCH && ti > 0 && (!self.kids_in(ti) || self.pruned(ti)) {
                (o, j) = self.deep(ti, o, dhi.min(hi), j);
                if o == dhi {
                    self.pop();
                    continue;
                }
                break;
            }
            let t = if j < nd && (self.k.dlo[j] as usize) < hi { self.k.dlo[j] as usize } else { hi };
            let e = t.min(dhi);
            if e > o {
                let d = self.st[ti].depth;
                if self.kids_in(ti) {
                    if !FILT && (!SEARCH || self.st[ti].dec == YES) {
                        self.obj_nodes_fast(ti, o, e);
                    } else {
                        self.obj_nodes(ti, o, e);
                    }
                } else {
                    let tg = self.target(ti);
                    if SEARCH {
                        self.flat_search(tg, o, e, d as usize + 1);
                    } else {
                        self.flat(tg, o, e, 0);
                    }
                }
                o = e;
            }
            if o == dhi && ti > 0 {
                self.pop();
                continue;
            }
            if o >= hi {
                break;
            }
            self.push(j, false);
            let ti = self.st.len() - 1;
            if !ix.dself.is_empty() && self.mode(ti).is_none() {
                let e = ix.own_end(j).min(hi);
                if e > o {
                    self.own(ti, o, e);
                    o = e;
                }
            }
            j += 1;
        }
        self.publish(1 << 16);
        while self.st.len() > 1 {
            let f = self.st.last_mut().unwrap();
            f.partial = true;
            self.pop();
        }
        self.flush_root();
        self.out.a = self.st[0].a;
        self.out.b = self.st[0].b;
        self.out.root_kids = self.st[0].kids;
        self.out
    }
}

impl Ctx<'_> {
    fn chunk_any(&self, lo: usize, hi: usize) -> ChunkOut {
        let (s, d, f, a) = (self.c.search.is_some(), self.c.sb.is_some(), self.c.filtered(), self.c.ages);
        macro_rules! go {
            ($s:literal, $d:literal, $f:literal, $a:literal) => {{
                let n_path = self.c.search.as_ref().map_or(0, |s| s.path_atoms.len());
                Chunk::<$s, $d, $f, $a> {
                    ctx: self,
                    k: Cols::of(self.ix),
                    lo,
                    hi,
                    st: Vec::with_capacity(64),
                    mask: [0; 257],
                    pstate: vec![[0; 257]; n_path],
                    out: ChunkOut::default(),
                    sp: 0,
                    run_a: 0,
                    run_b: 0,
                    pub_a: 0,
                    pub_b: 0,
                    since: 0,
                    gtot: 0,
                    hi_at: vec![0; 257],
                    thr: [0; 65],
                    pruning: !self.ix.dever.is_empty() && self.c.cut.prunes() && prune(),
                    edge_first: self.ix.edge.as_ref().is_some_and(|e| e.first_cont),
                    edge_last: self.ix.edge.as_ref().is_some_and(|e| e.last_cont),
                    rk: [NOROOT; 257],
                    rcur: RootOut::empty(),
                    rp: 0,
                }
                .run()
            }};
        }
        match (s, d, f, a) {
            (false, false, false, false) => go!(false, false, false, false),
            (false, false, true, false) => go!(false, false, true, false),
            (false, true, false, false) => go!(false, true, false, false),
            (false, true, true, false) => go!(false, true, true, false),
            (true, false, false, false) => go!(true, false, false, false),
            (true, false, true, false) => go!(true, false, true, false),
            (true, true, false, false) => go!(true, true, false, false),
            (true, true, true, false) => go!(true, true, true, false),
            (false, false, false, true) => go!(false, false, false, true),
            (false, false, true, true) => go!(false, false, true, true),
            (true, false, false, true) => go!(true, false, false, true),
            (true, false, true, true) => go!(true, false, true, true),
            (_, true, _, true) => unreachable!("a diff has no ages (`compile`)"),
        }
    }
}

/// Whether the `dever` bound prunes (`$FSB_NO_PRUNE` set: never, to check its answers against the walk's).
fn prune() -> bool {
    static P: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *P.get_or_init(|| std::env::var_os("FSB_NO_PRUNE").is_none())
}

/// The smallest chunk, in object rows: 64K, or `$FSB_CHUNK_MIN` (tests set it tiny, to put chunk edges everywhere).
fn chunk_min() -> usize {
    std::env::var("FSB_CHUNK_MIN").ok().and_then(|v| v.parse().ok()).unwrap_or(1 << 16)
}

/// The view's whole answer on one pack (every row one shard, merged): the bench's flat `Answer` (`fsb run` / `bench`).
pub fn run(ix: &SlimIndex, q: &Query, pool: &rayon::ThreadPool) -> Result<(Answer, Timing, Touched)> {
    let t0 = Instant::now();
    let threads = pool.current_num_threads();
    let c = pool.install(|| compile(ix, q, threads))?;
    let compile_ms = t0.elapsed().as_secs_f64() * 1e3;
    let t1 = Instant::now();
    let (ga, gb) = (AtomicU64::new(0), AtomicU64::new(0));
    let (sa, touched, chunks) = shard_pass(ix, &c, (0, ix.n_o()), Floor::Local, pool, &ga, &gb)?;
    let pass_ms = t1.elapsed().as_secs_f64() * 1e3;
    let t2 = Instant::now();
    let tree = merge(vec![sa], &c.cut, &c.path, c.sb.is_some());
    let answer = tree.answer(&q.id);
    let assemble_ms = t2.elapsed().as_secs_f64() * 1e3;
    let timing = Timing {
        compile_ms,
        pass_ms,
        assemble_ms,
        total_ms: t0.elapsed().as_secs_f64() * 1e3,
        rows: touched.rows,
        bytes: touched.bytes(&c),
        chunks,
    };
    Ok((answer, timing, touched))
}

/// One shard's partial answer (specs/vm-mode.md §3.1): the pass over the folder's object rows inside the shard's
/// `range` (all of a physical shard pack's rows), on `pool`'s threads. `ga` / `gb`: running totals shared with the
/// other shards of this process (a lower bound on the view's), so chunks drop what can't be drawn early.
pub fn shard_pass(
    ix: &SlimIndex,
    c: &SCompiled,
    range: (usize, usize),
    floor: Floor,
    pool: &rayon::ThreadPool,
    ga: &AtomicU64,
    gb: &AtomicU64,
) -> Result<(ShardAnswer, Touched, u64)> {
    let threads = pool.current_num_threads();
    let (lo, hi) = (c.lo.max(range.0), c.hi.min(range.1));
    let len = hi.saturating_sub(lo);
    let step = (len.div_ceil(threads * 8)).max(chunk_min());
    let spans: Vec<(usize, usize)> = if len == 0 { Vec::new() } else { (lo..hi).step_by(step.max(1)).map(|a| (a, (a + step).min(hi))).collect() };
    let ctx = Ctx { ix, c, ga, gb, delta_lo: delta_lo(c, floor) };
    let outs: Vec<ChunkOut> = pool.install(|| spans.par_iter().map(|&(a, b)| ctx.chunk_any(a, b)).collect());
    let errors: u64 = outs.iter().map(|o| o.errors).sum();
    if errors > 0 {
        return err(format!("{errors} files hold several owner and several class slices"));
    }
    let mut touched = Touched::default();
    outs.iter().for_each(|o| touched.add(&o.t));
    // On the pool: the roots' sort (`by_key`) runs on its threads.
    Ok((pool.install(|| shard_answer(ix, c, range, floor, outs)), touched, spans.len() as u64))
}

/// A Δ map's (`Cut::delta`) lower bound on its totals, what a shard's pass cuts against (specs/vm-mode.md §2.3):
/// `{"total": T}`, the caller's (`/v1/view`'s: the folder's |Δ| from its totals round, `delta::prepass`); none under
/// `local` or `all` (the view's change isn't any shard's: nothing is dropped by size); and `totals` drops every node, so
/// its pass cuts as tight as it can. `None` outside a Δ map.
fn delta_lo(c: &SCompiled, floor: Floor) -> Option<u64> {
    c.cut.delta.then_some(match floor {
        Floor::Total(t) => t,
        Floor::Totals => u64::MAX,
        Floor::Local | Floor::All => 0,
    })
}

/// Whether node `key`'s rows reach outside the shard: a pack row range `range`, and a physical shard's open edges.
fn out_of_shard(ix: &SlimIndex, key: u64, range: (usize, usize)) -> bool {
    let edge = ix.edge.as_ref();
    if key & OBJ != 0 {
        let start = (key & !OBJ) as usize;
        let (_, e) = ix.obj_rows(start);
        start < range.0 || e > range.1 || edge.is_some_and(|g| (start == 0 && g.first_cont) || (e == ix.n_o() && g.last_cont))
    } else {
        let j = key as usize;
        (ix.dlo[j] as usize) < range.0 || ix.dhi[j] as usize > range.1 || ix.is_open(j)
    }
}

/// The key of node `key`'s parent node, `None` for the folder (a node one level below it).
fn parent_key(ix: &SlimIndex, key: u64, depth: u8, dp: u8) -> Option<u64> {
    if depth <= dp + 1 {
        return None;
    }
    let chain = if key & OBJ != 0 { ix.chain_of_row((key & !OBJ) as usize) } else { ix.dir_chain(key as usize) };
    chain.last().map(|&g| g as u64)
}

/// The chunks' nodes as one shard's partial answer: pieces of a node split across chunks summed (a piece-split node
/// whole within the shard counts once toward its parent's children, here); what the shard's `floor` can't draw
/// dropped, never a node split across the shard's edge; nodes whose parent was dropped dropped too (they can't be
/// drawn); then each node's path, and all of them in path order.
fn shard_answer(ix: &SlimIndex, c: &SCompiled, range: (usize, usize), floor: Floor, outs: Vec<ChunkOut>) -> ShardAnswer {
    let (mut ta, mut tb) = (Acc::default(), Acc::default());
    let mut root_kids = 0u64;
    let mut nodes: Vec<NodeOut> = Vec::new();
    let mut pieces: HashMap<u64, NodeOut> = HashMap::new();
    // A search's roots and excluded paths, each chunk's piece of one summed by key (below).
    let mut roots: Vec<RootOut> = Vec::new();
    let mut excl: Vec<ExclOut> = Vec::new();
    for o in outs {
        ta.add(o.a);
        tb.add(o.b);
        root_kids += o.root_kids;
        nodes.extend(o.done);
        roots.extend(o.roots);
        excl.extend(o.excl);
        for p in o.partial {
            pieces
                .entry(p.key)
                .and_modify(|x| {
                    x.a.add(p.a);
                    x.b.add(p.b);
                    x.kids += p.kids;
                    x.matched |= p.matched;
                    x.rd = x.rd.max(p.rd);
                })
                .or_insert(p);
        }
    }
    let mut split: HashSet<u64> = HashSet::new();
    let mut add_kids: HashMap<Option<u64>, u64> = HashMap::new();
    for (&k, p) in &pieces {
        if !(p.a.nonzero() || p.b.nonzero()) {
            continue;
        }
        if out_of_shard(ix, k, range) {
            split.insert(k);
        } else {
            *add_kids.entry(parent_key(ix, k, p.depth, c.dp)).or_default() += 1;
        }
    }
    nodes.extend(pieces.into_values().filter(|n| n.a.nonzero() || n.b.nonzero()));
    root_kids += add_kids.remove(&None).unwrap_or(0);
    for n in nodes.iter_mut() {
        if let Some(k) = add_kids.get(&Some(n.key)) {
            n.kids += k;
        }
    }
    let total = ta.bytes.max(tb.bytes);
    let lo = delta_lo(c, floor);
    if floor == Floor::Totals {
        nodes.clear();
    }
    // Whether the shard's `floor` can draw a node whose levels count from `base` (`Cut::keep_from`); a split one's
    // verdict is the merge's.
    let kept = |n: &NodeOut, base: u8| -> bool {
        let x = n.a.bytes.max(n.b.bytes);
        match (floor, lo) {
            (Floor::Totals, _) => false,
            (Floor::All, _) => true,
            _ if split.contains(&n.key) => true,
            (_, Some(t)) | (Floor::Total(t), None) => c.cut.keep_from(x, n.depth, base, t),
            (Floor::Local, None) => c.cut.keep_from(x, n.depth, base, total),
        }
    };
    // Pre-order: a directory at its first object row, before that row; nested directories by id.
    let pos = |k: u64| -> (u64, u8, u64) {
        if k & OBJ != 0 {
            (k & !OBJ, 1, 0)
        } else {
            (ix.dlo[k as usize] as u64, 0, k)
        }
    };
    nodes.sort_unstable_by_key(|n| pos(n.key));
    // A Δ map draws nothing under a whole node that doesn't open (`Cut::opens`, against the pass's bound); a split one's
    // verdict is the merge's. Every node under `all`.
    let gate = lo.filter(|_| floor != Floor::All);
    let opens = |n: &NodeOut, cb: u8| gate.map_or(true, |lo| split.contains(&n.key) || c.cut.opens([n.a.bytes, n.a.files], [n.b.bytes, n.b.files], n.depth, cb, lo));
    // (depth, rows end, path, opens, the depth its children's levels count from) of the nodes kept so far that may hold
    // the next one; the folder at the bottom.
    let mut stack: Vec<(u8, u64, String, bool, u8)> = vec![(c.dp, u64::MAX, c.path.clone(), true, c.dp)];
    let mut out = Vec::with_capacity(nodes.len());
    // The nodes sent, by key: a root one is may be drawn, so it is listed whatever its weight.
    let mut sent: HashMap<u64, String> = HashMap::new();
    for n in nodes {
        let (p, _, _) = pos(n.key);
        while stack.len() > 1 && (stack.last().unwrap().0 >= n.depth || stack.last().unwrap().1 <= p) {
            stack.pop();
        }
        let top = stack.last().unwrap();
        if top.0 + 1 != n.depth || !top.3 || !kept(&n, top.4) {
            // Its parent was dropped, or doesn't open, or the floor drops it: it can't be drawn.
            continue;
        }
        let cb = if n.matched { n.depth } else { top.4 };
        let obj = n.key & OBJ != 0;
        let (name_id, hi) = if obj { (ix.name[p as usize], p + 1) } else { (ix.dname[n.key as usize], ix.dhi[n.key as usize] as u64) };
        let name = ix.dict.orig(name_id);
        let path = if top.2.is_empty() { name.to_string() } else { format!("{}/{}", top.2, name) };
        if n.matched {
            sent.insert(n.key, path.clone());
        }
        out.push(SNode {
            path: path.clone(),
            depth: n.depth,
            file: obj,
            matched: n.matched,
            partial: split.contains(&n.key),
            a: [n.a.bytes, n.a.files],
            b: [n.b.bytes, n.b.files],
            kids: n.kids,
            mtime: n.a.m,
            last_read: day(n.rd),
        });
        stack.push((n.depth, hi, path, opens(&n, cb), cb));
    }
    out.sort_by(|x, y| cmp_path(&x.path, &y.path));
    let roots = by_key(roots, |r| r.key, |x, y| {
        x.a.add(y.a);
        x.b.add(y.b);
        x.xa += y.xa;
        x.xb += y.xb;
    });
    let excl = by_key(excl, |r| r.key, |x, y| {
        x.a.add(y.a);
        x.b.add(y.b);
    });
    // A view's breakdowns under a search: the rows every root and excluded path holds here, by key (`brk.rs`), before
    // `listable` keeps only those an answer may list.
    let hits = (c.breakdown && c.search.is_some()).then(|| {
        let span = |key: u64| -> (u32, u32) {
            if key == FOLDER {
                (c.lo as u32, c.hi as u32)
            } else if key & OBJ != 0 {
                let (a, e) = ix.obj_rows((key & !OBJ) as usize);
                (a as u32, e as u32)
            } else {
                (ix.dlo[key as usize], ix.dhi[key as usize])
            }
        };
        Hits { roots: roots.iter().map(|r| span(r.key)).collect(), excl: excl.iter().map(|r| span(r.key)).collect() }
    });
    let (roots, roots_rest, excluded, excluded_rest) = listable(ix, c, range, roots, excl, &sent);
    ShardAnswer {
        total: [ta.bytes, ta.files, tb.bytes, tb.files],
        root_kids,
        nodes: out,
        roots,
        roots_rest,
        excluded,
        excluded_rest,
        ages: c.ages,
        mtime: ta.m,
        last_read: if c.ages { day(root_read(ix, c)) } else { None },
        hits,
    }
}

/// `v`'s items by key (sorted on the pool), each key's pieces summed into its first (`add`): a sort, not a map, so
/// millions of roots cost no hashing.
fn by_key<T: Send>(mut v: Vec<T>, key: impl Fn(&T) -> u64 + Sync, add: impl Fn(&mut T, &T)) -> Vec<T> {
    v.par_sort_unstable_by_key(|x| key(x));
    let mut out: Vec<T> = Vec::with_capacity(v.len());
    for x in v {
        match out.last_mut() {
            Some(l) if key(l) == key(&x) => add(l, &x),
            _ => out.push(x),
        }
    }
    out
}

/// A match root's or an excluded path's full path, from its key: the folder's, a directory's, an object's.
fn key_path(ix: &SlimIndex, c: &SCompiled, key: u64) -> String {
    if key == FOLDER {
        c.path.clone()
    } else if key & OBJ != 0 {
        ix.obj_path((key & !OBJ) as usize)
    } else {
        ix.dir_path(key as usize)
    }
}

/// The match roots and excluded paths a shard sends, with their paths (`SCompiled::all_roots`: every one), and what it
/// counts of the rest (specs/vm-mode.md §4.2). The roots an answer lists are those its tree draws and then the
/// `MATCH_LIST_CAP` heaviest others (`serve.rs` `say_matches`); a drawn root is a node some shard sends, and a root wholly
/// in one shard is that shard's alone, so the shard sends every root a node it sends is (`sent`), every root across its
/// edge (the merge sums those by path), and the `MATCH_LIST_CAP` heaviest of its other listed roots, and counts the rest
/// with their listed sums (`roots_rest`). Excluded paths: every one across its edge and the `EXCLUDED_CAP` heaviest live
/// at the scan, the rest counted. Paths are built for those alone: a search with millions of roots builds a few hundred.
fn listable(
    ix: &SlimIndex,
    c: &SCompiled,
    range: (usize, usize),
    roots: Vec<RootOut>,
    excl: Vec<ExclOut>,
    sent: &HashMap<u64, String>,
) -> (Vec<SRoot>, [u64; 3], Vec<SRoot>, u64) {
    let diff = c.sb.is_some();
    let root = |path: String, r: &RootOut| SRoot { path, a: [r.a.bytes, r.a.files], b: [r.b.bytes, r.b.files], x: [r.xa, r.xb] };
    let ex = |path: String, r: &ExclOut| SRoot { path, a: [r.a.bytes, r.a.files], b: [r.b.bytes, r.b.files], x: [0, 0] };
    if c.all_roots {
        let rs = roots.iter().map(|r| root(key_path(ix, c, r.key), r)).collect();
        let es = excl.iter().map(|r| ex(key_path(ix, c, r.key), r)).collect();
        return (rs, [0; 3], es, 0);
    }
    let edge = |key: u64| key == FOLDER || out_of_shard(ix, key, range);
    // Where a root is listed (bit 1: at the scan, a diff's `from`; 2: at `to`), and the sums it is listed at.
    let listed = |r: &RootOut| -> Option<[u64; 2]> {
        let on = (r.a.files + r.xa > 0) as u8 | (((r.b.files + r.xb > 0) as u8) << 1);
        let shown = if diff { on != 0 } else { on & 1 != 0 };
        shown.then(|| if diff && on & 2 != 0 { [r.b.bytes, r.b.files] } else { [r.a.bytes, r.a.files] })
    };
    let mut out = Vec::new();
    // The roots a sent node is, by index (`roots` is by key): walked beside it, never looked up per root.
    let mut named: Vec<(usize, &String)> = sent.iter().filter_map(|(k, p)| roots.binary_search_by_key(k, |r| r.key).ok().map(|i| (i, p))).collect();
    named.sort_unstable_by_key(|x| x.0);
    let mut next = named.iter().peekable();
    // The others listed: `(bytes, (index, objects))` at their listed sums.
    let mut others: Vec<(u64, (usize, u64))> = Vec::new();
    for (i, r) in roots.iter().enumerate() {
        if let Some((_, p)) = next.next_if(|x| x.0 == i) {
            out.push(root((*p).clone(), r));
        } else if edge(r.key) {
            out.push(root(key_path(ix, c, r.key), r));
        } else if let Some(s) = listed(r) {
            others.push((s[0], (i, s[1])));
        }
    }
    for (_, (i, _)) in heaviest(&mut others, MATCH_LIST_CAP, |(i, _)| key_path(ix, c, roots[i].key)) {
        out.push(root(key_path(ix, c, roots[i].key), &roots[i]));
    }
    let rest = others.iter().fold([0u64; 3], |s, &(bytes, (_, objects))| [s[0] + 1, s[1] + bytes, s[2] + objects]);
    let mut ex_out = Vec::new();
    let mut live: Vec<(u64, usize)> = Vec::new();
    for (i, r) in excl.iter().enumerate() {
        if edge(r.key) {
            ex_out.push(ex(key_path(ix, c, r.key), r));
        } else if r.a.files > 0 {
            live.push((r.a.bytes, i));
        }
    }
    for (_, i) in heaviest(&mut live, EXCLUDED_CAP, |i| key_path(ix, c, excl[i].key)) {
        ex_out.push(ex(key_path(ix, c, excl[i].key), &excl[i]));
    }
    (out, rest, ex_out, live.len() as u64)
}

/// A read day as the answer says it: `day + 1` → the day; 0 → none.
fn day(rd: u16) -> Option<u32> {
    (rd > 0).then(|| rd as u32 - 1)
}

/// The folder's read day at the scan (`day + 1`; 0: none): its own (a directory's); the root's, as the index reader's
/// root is its depth-1 rows, the max of its top-level directories' and of the objects directly under it. Over this
/// pack's directories and rows (every shard holding a top-level directory has its read days; the merge takes the max).
fn root_read(ix: &SlimIndex, c: &SCompiled) -> u16 {
    match c.folder {
        Some(j) => ix.node_read_at(j, c.sa),
        None if c.dp == 0 => {
            let (mut m, mut o, mut j) = (0u16, 0usize, 0usize);
            while j < ix.n_d() {
                let a = ix.dlo[j] as usize;
                m = m.max(root_objects_read(ix, o, a, c.sa));
                if ix.ddepth[j] == 1 {
                    m = m.max(ix.node_read_at(j, c.sa));
                }
                o = o.max(ix.dhi[j] as usize);
                j = ix.dend[j] as usize + 1;
            }
            m.max(root_objects_read(ix, o, ix.n_o(), c.sa))
        }
        // A path that holds no directory here: nothing of it in this pack.
        None => 0,
    }
}

/// The read day at scan `s` of the objects among rows `[a, b)` (`day + 1`; 0: none).
fn root_objects_read(ix: &SlimIndex, a: usize, b: usize, s: u16) -> u16 {
    if ix.read.is_empty() || a >= b {
        return 0;
    }
    ix.obj_read_at(a, b, s)
}

/// Answer a view over one pack split into `shards` logical shards (row ranges of equal size), each a partial answer,
/// merged (`merge`). The shards run one after another on `pool`'s threads, sharing the running totals.
pub fn run_sharded(ix: &SlimIndex, c: &SCompiled, shards: usize, pool: &rayon::ThreadPool) -> Result<(Tree, Touched, u64)> {
    let n = ix.n_o();
    let k = shards.max(1);
    let (ga, gb) = (AtomicU64::new(0), AtomicU64::new(0));
    let mut answers = Vec::with_capacity(k);
    let mut touched = Touched::default();
    let mut chunks = 0;
    for i in 0..k {
        let range = (n * i / k, n * (i + 1) / k);
        let (a, t, ch) = shard_pass(ix, c, range, Floor::Local, pool, &ga, &gb)?;
        touched.add(&t);
        chunks += ch;
        answers.push(a);
    }
    Ok((merge(answers, &c.cut, &c.path, c.sb.is_some()), touched, chunks))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decided_masks() {
        // a AND NOT b over bits (a = 1, b = 2): {} undecided, {a} undecided, {b} no, {a, b} no.
        let lut = vec![false, true, false, false];
        assert_eq!(decided(&lut, 2), vec![UNDECIDED, UNDECIDED, NO, NO]);
        // a OR b: {} undecided, every nonempty set yes.
        assert_eq!(decided(&[false, true, true, true], 2), vec![UNDECIDED, YES, YES, YES]);
    }
}
