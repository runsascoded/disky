//! Owner regions, breakdowns (specs/vm-mode.md §7.2) and class-scoped series (§4.5): which owner a file's bytes are
//! under once the live ledger applies, and what a view's drawn nodes and a series' points are made of, by owner and by
//! storage class, as the index reader says it.
//!
//! **Owner regions** (`Query::owner_regions`, the ledger's effective bands, §2.1): `regions` maps them onto a pack's
//! object rows as disjoint spans (`Assigned`), each wholly one owner's: the innermost region holding a row names its
//! owner, a release (`null`) leaves the row its own slices, as does no region. The pass's owner filter (`slim_scan`)
//! and the breakdowns key a file by its region's owner there, by its own slices elsewhere.
//!
//! **A view's breakdowns** (`apply`, after the merge, over the folder's rows once more): the drawn nodes' rows (found
//! top down, each drawn node's direct children read once: `drawn_spans`) cut the folder's rows into segments, each the
//! rows of its deepest drawn node. A segment's rows the view counts (live at its scan, in its staged spans, under a
//! search's match roots and outside their excluded paths, as the pass found them: `Hits`) are summed per owner key
//! (`Slice`: bytes, files, bytes in the scope's classes) and per class slot; a node's sums are its segment's and its
//! drawn children's. The index reader's fields from them (`site/functions/_lib/view.ts` `display`):
//! - `owners`: each named owner holding a counted file under the node (with zero bytes too, as a path's `us` lists one)
//!   with its bytes in the scope, largest first; an `(other)`'s, the owners its rest holds bytes of (`subtract` keeps
//!   positive rests).
//! - `class_bytes`: per class after class 1 (the store's class columns), its bytes in the scope, where nonzero.
//! - `cl_objects` (a class scope): the objects as `classRow` counts them, each owner slice of the node's row scaled by
//!   its bytes in the scope over its bytes, rounded (`Math.round`), summed; the store root's, its top-level children's
//!   summed (its rows are theirs, `readRootAgg`); an `(other)`'s, its parent's less its drawn children's, at least 0.
//! A region's rows count as one slice of its owner's. The index reader's slices are the scan's attribution, so where a
//! region's owner isn't its rows' attribution the two say different owners (specs/vm-mode.md §7.2).
//!
//! **A scoped series** (`scoped_series`): a class scope, an owner scope (an owner selection with the ledger's regions, as a
//! view's), or both. Per scan, the bytes and files the scope keeps (each file as a view's pass counts it, `kept`: in an
//! owner region wholly its owner's), its live files whatever the scope (whether the path is in the scan: the index reader
//! has a point only then), and under a class scope its objects as `classRow` counts them (per owner slice of the path's
//! row, or per top-level child's at the store root; a region's files are its owner's slice).

use std::collections::{BTreeMap, HashMap};

use rayon::prelude::*;
use serde::Serialize;

use crate::index::{Complex, CLS_SHIFT, COMPLEX};
use crate::merge::{Tree, TreeNode, OTHER};
use crate::query::{compile_owners, OwnerSel, Region};
use crate::series::span_of;
use crate::shard::Hits;
use crate::slim::SlimIndex;
use crate::slim_scan::SCompiled;
use crate::util::Result;

/// The owner regions' rows: disjoint `[a, b)` spans in row order, each wholly the owner its third field names (an id in
/// the query's owner table, `regions`).
pub type Assigned = Vec<(u32, u32, u32)>;

/// `rs` on `ix`'s rows: the owner table (`ix.owners`, then each region owner it doesn't name) and the spans the regions'
/// owners hold (`Assigned`; a release's rows, and rows under no region, are in none). A region whose path holds no row
/// here is none of this pack's.
pub fn regions(ix: &SlimIndex, rs: &[Region]) -> (Vec<String>, Assigned) {
    let mut names = ix.owners.clone();
    let mut id: HashMap<String, u32> = names.iter().enumerate().map(|(i, n)| (n.clone(), i as u32)).collect();
    let mut spans = Vec::with_capacity(rs.len());
    for r in rs {
        let p = r.prefix.trim_end_matches('/');
        let Some((a, b)) = span_of(ix, p) else { continue };
        let o = r.owner.as_ref().map(|n| {
            *id.entry(n.clone()).or_insert_with(|| {
                names.push(n.clone());
                (names.len() - 1) as u32
            })
        });
        spans.push((a as u32, b as u32, depth_of(p), o));
    }
    (names, paint(spans))
}

fn depth_of(p: &str) -> usize {
    if p.is_empty() {
        0
    } else {
        p.split('/').count()
    }
}

/// Nested spans (any two disjoint, or one inside the other), each with a value or none, as disjoint spans in row order
/// each holding its innermost span's value; a `None`'s left out, adjacent equal ones joined. Of two equal spans the
/// deeper (the third field) is the inner one.
pub fn paint<T: Copy + PartialEq>(mut spans: Vec<(u32, u32, usize, Option<T>)>) -> Vec<(u32, u32, T)> {
    fn emit<T: Copy + PartialEq>(out: &mut Vec<(u32, u32, T)>, a: u32, b: u32, v: Option<T>) {
        let Some(v) = v else { return };
        if a >= b {
            return;
        }
        match out.last_mut() {
            Some(l) if l.1 == a && l.2 == v => l.1 = b,
            _ => out.push((a, b, v)),
        }
    }
    spans.sort_by(|x, y| x.0.cmp(&y.0).then(y.1.cmp(&x.1)).then(x.2.cmp(&y.2)));
    let mut out = Vec::new();
    // The spans holding the cursor, innermost last: (end, value).
    let mut st: Vec<(u32, Option<T>)> = Vec::new();
    let mut cur = 0u32;
    for (a, b, _, v) in spans {
        if a >= b {
            continue;
        }
        while let Some(&(e, w)) = st.last() {
            if e > a {
                break;
            }
            emit(&mut out, cur, e, w);
            cur = cur.max(e);
            st.pop();
        }
        if let Some(&(_, w)) = st.last() {
            emit(&mut out, cur, a, w);
        }
        cur = cur.max(a);
        // A span reaching past the one holding it (never, for subtrees) is cut at its end.
        let b = st.last().map_or(b, |&(e, _)| b.min(e));
        st.push((b, v));
    }
    while let Some((e, w)) = st.pop() {
        emit(&mut out, cur, e, w);
        cur = cur.max(e);
    }
    out
}

/// An owner key's sums under a node: bytes (every class), files holding a slice of it (each once), and bytes in the
/// scope's classes (every class without one).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize)]
pub struct Slice {
    pub b: u64,
    pub n: u64,
    pub cb: u64,
}

impl Slice {
    fn add(&mut self, o: Slice) {
        self.b += o.b;
        self.n += o.n;
        self.cb += o.cb;
    }
}

/// A node's sums: per owner key, and per class slot the bytes the owner selection keeps (every class).
#[derive(Clone, Debug, Default)]
struct Sums<K: std::hash::Hash + Eq> {
    own: HashMap<K, Slice>,
    slot: [u64; 4],
}

impl<K: std::hash::Hash + Eq + Clone> Sums<K> {
    fn add(&mut self, o: &Sums<K>) {
        for (k, s) in &o.own {
            self.own.entry(k.clone()).or_default().add(*s);
        }
        for k in 0..4 {
            self.slot[k] += o.slot[k];
        }
    }
}

/// `x · num / den`, rounded down (`den > 0`).
fn prop(x: u64, num: u64, den: u64) -> u64 {
    (x as u128 * num as u128 / den as u128) as u64
}

/// An owner slice's objects as the index reader counts them in a class scope (`classRow`): its files scaled by its
/// bytes in the classes over its bytes, rounded half up (`Math.round`; every value here is ≥ 0, where Rust's rounding
/// away from zero is the same), in the same floating point steps.
pub fn apportion(s: &Slice) -> u64 {
    if s.b == 0 {
        return 0;
    }
    let f = s.cb as f64 / s.b as f64;
    (s.n as f64 * f).round() as u64
}

/// A complex file's (`Complex`) slices: per owner slice the selection keeps, `(owner, bytes, bytes in the classes cm)`
/// (whole when the file is in one class, else the file's split when it has one owner, else in proportion), and the
/// kept bytes per class slot. `who`: the owner region holding it (one slice of all its bytes).
fn complex_slices(cx: &Complex, size: u64, who: Option<u32>, sel: Option<&[bool]>, cm: u8, mut f: impl FnMut(u32, Slice), slot: &mut [u64; 4]) {
    let scoped: u64 = (0..4).filter(|k| cm >> k & 1 != 0 && cx.cls_mask >> k & 1 != 0).map(|k| cx.cls[k]).sum();
    if let Some(x) = who {
        f(x, Slice { b: size, n: 1, cb: scoped });
        for k in (0..4).filter(|k| cx.cls_mask >> k & 1 != 0) {
            slot[k] += cx.cls[k];
        }
        return;
    }
    let one_class = cx.cls_mask.count_ones() == 1;
    let in_scope = cm >> cx.cls_mask.trailing_zeros() & 1 != 0;
    let mut kept = 0u64;
    for &(u, b) in &cx.owners {
        if sel.is_some_and(|s| !s[u as usize]) {
            continue;
        }
        kept += b;
        let cb = if one_class {
            if in_scope {
                b
            } else {
                0
            }
        } else if cx.owners.len() == 1 {
            scoped
        } else if size > 0 {
            prop(b, scoped, size)
        } else {
            0
        };
        f(u as u32, Slice { b, n: 1, cb });
    }
    if kept == 0 {
        return;
    }
    for k in (0..4).filter(|k| cx.cls_mask >> k & 1 != 0) {
        slot[k] += if one_class || kept == size { cx.cls[k] } else { prop(cx.cls[k], kept, size.max(1)) };
    }
}

/// What a breakdown's rows sum: a pack's columns at a scan, the owner selection (over the query's owner table) and the
/// scope's class slots.
struct Rows<'a> {
    ix: &'a SlimIndex,
    s: u16,
    sel: Option<&'a [bool]>,
    cm: u8,
}

impl Rows<'_> {
    /// Rows `[a, b)`, all in owner region `who` or in none, into `into`: each live file's slices. Branchless but for a
    /// complex row (rare) and an owner change (rows of one owner come in runs): a run's sums and each class slot's are
    /// kept in registers, a row that isn't live or that the selection drops adding zeros.
    fn sum(&self, a: usize, b: usize, who: Option<u32>, into: &mut Sums<u32>) {
        if let (Some(x), Some(sel)) = (who, self.sel) {
            if !sel[x as usize] {
                return;
            }
        }
        let ix = self.ix;
        let (vf, vt, size, owner, cls): (&[u16], &[u16], &[u64], &[u16], &[u8]) = (&ix.vf, &ix.vt, &ix.size, &ix.owner, &ix.cls);
        let (s, cm) = (self.s, self.cm);
        // Outside a region the selection gates each row by its owner; inside one, it was checked above.
        let gate: Option<&[bool]> = if who.is_some() { None } else { self.sel };
        let mut slot = [0u64; 4];
        let (mut s0, mut s1, mut s2, mut s3) = (0u64, 0u64, 0u64, 0u64);
        let (mut cur, mut run) = (u32::MAX, Slice::default());
        for r in a..b {
            let f = cls[r];
            if f & COMPLEX != 0 {
                if vf[r] <= s && s < vt[r] {
                    complex_slices(ix.complex_of(r), size[r], who, self.sel, cm, |u, x| into.own.entry(u).or_default().add(x), &mut slot);
                }
                continue;
            }
            let o = match who {
                Some(x) => x,
                None => owner[r] as u32,
            };
            let ok = match gate {
                None => 1u64,
                Some(g) => g[o as usize] as u64,
            };
            let l = ((vf[r] <= s) & (s < vt[r])) as u64 & ok;
            if o != cur {
                if run.n > 0 {
                    into.own.entry(cur).or_default().add(run);
                }
                cur = o;
                run = Slice::default();
            }
            let k = ((f >> CLS_SHIFT) & 3) as u64;
            let z = size[r] & l.wrapping_neg();
            run.b += z;
            run.n += l;
            run.cb += z & ((cm as u64 >> k) & 1).wrapping_neg();
            s0 += z & ((k == 0) as u64).wrapping_neg();
            s1 += z & ((k == 1) as u64).wrapping_neg();
            s2 += z & ((k == 2) as u64).wrapping_neg();
            s3 += z & ((k == 3) as u64).wrapping_neg();
        }
        if run.n > 0 {
            into.own.entry(cur).or_default().add(run);
        }
        for (k, x) in [s0, s1, s2, s3].into_iter().enumerate() {
            into.slot[k] += slot[k] + x;
        }
    }
}

/// Rows a breakdown's batch sums on one thread.
const BATCH: usize = 1 << 16;

/// `pieces` (`[a, b)`, node, owner region) summed per node, in batches of about `BATCH` rows on `pool`.
fn sum_pieces(rows: &Rows, pieces: &[(u32, u32, usize, Option<u32>)], pool: &rayon::ThreadPool) -> HashMap<usize, Sums<u32>> {
    let mut cut: Vec<(u32, u32, usize, Option<u32>)> = Vec::with_capacity(pieces.len());
    for &(a, b, n, w) in pieces {
        let mut o = a;
        while o < b {
            let e = b.min(o.saturating_add(BATCH as u32));
            cut.push((o, e, n, w));
            o = e;
        }
    }
    let mut batches: Vec<(usize, usize)> = Vec::new();
    let (mut i, mut rows_in) = (0usize, 0usize);
    for (j, p) in cut.iter().enumerate() {
        rows_in += (p.1 - p.0) as usize;
        if rows_in >= BATCH {
            batches.push((i, j + 1));
            (i, rows_in) = (j + 1, 0);
        }
    }
    if i < cut.len() {
        batches.push((i, cut.len()));
    }
    let merge = |mut x: HashMap<usize, Sums<u32>>, y: HashMap<usize, Sums<u32>>| {
        for (k, s) in y {
            x.entry(k).or_default().add(&s);
        }
        x
    };
    pool.install(|| {
        batches
            .par_iter()
            .map(|&(i, j)| {
                let mut m: HashMap<usize, Sums<u32>> = HashMap::new();
                for &(a, b, n, w) in &cut[i..j] {
                    rows.sum(a as usize, b as usize, w, m.entry(n).or_default());
                }
                m
            })
            .reduce(HashMap::new, merge)
    })
}

/// `xs` (disjoint, in row order, each with a value) cut to `keep` (disjoint, in row order).
fn clip<T: Copy>(xs: &[(u32, u32, T)], keep: &[(u32, u32)]) -> Vec<(u32, u32, T)> {
    let mut out = Vec::with_capacity(xs.len());
    let mut j = 0;
    for &(a, b, v) in xs {
        while j < keep.len() && keep[j].1 <= a {
            j += 1;
        }
        let mut i = j;
        while i < keep.len() && keep[i].0 < b {
            let (lo, hi) = (a.max(keep[i].0), b.min(keep[i].1));
            if lo < hi {
                out.push((lo, hi, v));
            }
            i += 1;
        }
    }
    out
}

/// `xs` (disjoint, in row order) cut at the owner regions' edges, each piece with the owner whose region holds it
/// (`None`: none does).
fn split<T: Copy>(xs: &[(u32, u32, T)], asg: &[(u32, u32, u32)]) -> Vec<(u32, u32, T, Option<u32>)> {
    let mut out = Vec::with_capacity(xs.len());
    let mut j = 0;
    for &(a, b, v) in xs {
        while j < asg.len() && asg[j].1 <= a {
            j += 1;
        }
        let (mut o, mut i) = (a, j);
        while o < b {
            if i < asg.len() && asg[i].0 <= o {
                let e = b.min(asg[i].1);
                out.push((o, e, v, Some(asg[i].2)));
                if e == asg[i].1 {
                    i += 1;
                }
                o = e;
            } else {
                let e = if i < asg.len() { b.min(asg[i].0) } else { b };
                out.push((o, e, v, None));
                o = e;
            }
        }
    }
    out
}

/// Spans sorted and joined (their union, disjoint, in row order).
fn union(mut v: Vec<(u32, u32)>) -> Vec<(u32, u32)> {
    v.retain(|s| s.0 < s.1);
    v.sort_unstable();
    let mut out: Vec<(u32, u32)> = Vec::with_capacity(v.len());
    for (a, b) in v {
        match out.last_mut() {
            Some(l) if a <= l.1 => l.1 = l.1.max(b),
            _ => out.push((a, b)),
        }
    }
    out
}

/// `xs` less `ys` (each disjoint, in row order).
fn minus(xs: &[(u32, u32)], ys: &[(u32, u32)]) -> Vec<(u32, u32)> {
    let mut out = Vec::with_capacity(xs.len());
    let mut j = 0;
    for &(a, b) in xs {
        while j < ys.len() && ys[j].1 <= a {
            j += 1;
        }
        let (mut o, mut i) = (a, j);
        while o < b {
            if i < ys.len() && ys[i].0 < b {
                if ys[i].0 > o {
                    out.push((o, ys[i].0));
                }
                o = o.max(ys[i].1);
                i += 1;
            } else {
                out.push((o, b));
                o = b;
            }
        }
    }
    out
}

/// A drawn node (pre-order; 0 is the folder): its name, whether it is an object, its drawn children.
struct Flat {
    name: String,
    file: bool,
    kids: Vec<usize>,
}

fn is_other(t: &TreeNode) -> bool {
    t.name == OTHER && t.folded.is_some()
}

fn flatten(t: &TreeNode, out: &mut Vec<Flat>) -> usize {
    let i = out.len();
    out.push(Flat { name: t.name.clone(), file: t.kind == "file", kids: Vec::new() });
    let kids: Vec<usize> = t.children.iter().filter(|c| !is_other(c)).map(|c| flatten(c, out)).collect();
    out[i].kids = kids;
    i
}

/// Each drawn node's rows in `ix` (`(a, b, depth below the folder, node)`, the folder's `c.lo..c.hi` first), found from
/// the folder down, matched to a drawn node's children by name: its child directories by stepping over their subtrees
/// (`dend`), and only while a drawn child object is still unfound, the object rows between them (a physical shard's
/// first rows may continue the previous shard's last object: they are that path's here). With `aux`, the folder's
/// children no drawn node is, every one: `(name, a, b)`.
#[allow(clippy::type_complexity)]
fn drawn_spans(ix: &SlimIndex, c: &SCompiled, nodes: &[Flat], aux: bool) -> (Vec<(u32, u32, usize, Option<usize>)>, Vec<(String, u32, u32)>) {
    if c.lo >= c.hi {
        return (Vec::new(), Vec::new());
    }
    let mut spans = vec![(c.lo as u32, c.hi as u32, 0, Some(0))];
    let mut extra = Vec::new();
    let mut todo = vec![(0usize, c.folder, c.lo, c.hi, 0usize)];
    // Names repeat across a tree (`0`, `c`, `zarr.json`): each looked up in the dictionary once.
    let mut ids: HashMap<&str, Option<u32>> = HashMap::new();
    while let Some((n, j, lo, hi, d)) = todo.pop() {
        let want: HashMap<u32, usize> = nodes[n].kids.iter().filter_map(|&k| (*ids.entry(&nodes[k].name).or_insert_with(|| ix.dict.find(&nodes[k].name))).map(|id| (id, k))).collect();
        let all = aux && n == 0;
        if want.is_empty() && !all {
            continue;
        }
        let mut objs = want.values().filter(|&&k| nodes[k].file).count();
        let mut hit = |id: u32, a: usize, b: usize, dir: Option<usize>, spans: &mut Vec<_>, todo: &mut Vec<_>| -> bool {
            match want.get(&id) {
                Some(&k) => {
                    spans.push((a as u32, b as u32, d + 1, Some(k)));
                    if let Some(dj) = dir.filter(|_| !nodes[k].kids.is_empty()) {
                        todo.push((k, Some(dj), ix.own_end(dj), ix.dhi[dj] as usize, d + 1));
                    }
                    true
                }
                None => {
                    if all {
                        extra.push((ix.dict.orig(id).to_string(), a as u32, b as u32));
                    }
                    false
                }
            }
        };
        let (mut k, end_d) = match j {
            None => (0, ix.n_d()),
            Some(j) => (j + 1, ix.dend[j] as usize + 1),
        };
        let mut r = lo;
        while r < hi {
            let next = if k < end_d { (ix.dlo[k] as usize).min(hi) } else { hi };
            // The object paths before the next child directory, while one is wanted.
            if objs > 0 || all {
                while r < next {
                    let mut e = r + 1;
                    while e < next && ix.is_cont(e) {
                        e += 1;
                    }
                    if hit(ix.name[r], r, e, None, &mut spans, &mut todo) {
                        objs -= 1;
                    }
                    r = e;
                }
            }
            if k >= end_d {
                break;
            }
            hit(ix.dname[k], ix.dlo[k] as usize, ix.dhi[k] as usize, Some(k), &mut spans, &mut todo);
            r = ix.dhi[k] as usize;
            k = ix.dend[k] as usize + 1;
        }
    }
    (spans, extra)
}

/// Whether a pack's breakdowns are trivial: no owner named (its owner table is the unnamed one alone), no complex row,
/// every row in class 1 (read once, at load: `serve::Loaded::plain`). A view's nodes then list no owner and no class
/// after 1, and a class scope's objects are its counted ones (`trivial`).
pub fn plain(ix: &SlimIndex) -> bool {
    ix.owners.len() <= 1 && ix.complex.is_empty() && (ix.classes.len() <= 1 || ix.cls.par_chunks(1 << 20).all(|c| c.iter().all(|&f| (f >> CLS_SHIFT) & 3 == 0)))
}

/// `apply` on a plain pack (`plain`) with no owner region naming an owner: no pass, every node's `owners` and
/// `class_bytes` empty, and under a class scope `cl_objects` its objects (one class, one unnamed slice: `classRow`
/// scales nothing).
fn trivial(t: &mut TreeNode, scope: Option<u8>) {
    t.cl_objects = scope.map(|_| t.objects);
    for c in t.children.iter_mut() {
        trivial(c, scope);
    }
}

/// One pack's part of a view, for its breakdowns: the pack, the query compiled on it, and a search's counted rows in it
/// (`ShardAnswer::hits`, every shard of the pack's together).
pub struct Part<'a> {
    pub ix: &'a SlimIndex,
    pub c: &'a SCompiled,
    pub hits: Option<Hits>,
}

/// A node's fields from its sums (owner keys: `names`' ids; `slots`: each class slot's class).
fn fields(t: &mut TreeNode, own: &HashMap<u32, Slice>, names: &[String], slot: &[u64; 4], slots: &[u8], scope: Option<u8>, other: bool) {
    let mut owners: Vec<(String, u64)> = own
        .iter()
        .filter(|(&k, s)| !names[k as usize].is_empty() && if other { s.cb > 0 } else { s.n > 0 })
        .map(|(&k, s)| (names[k as usize].clone(), s.cb))
        .collect();
    owners.sort_by(|x, y| y.1.cmp(&x.1).then_with(|| x.0.cmp(&y.0)));
    t.owners = owners;
    t.class_bytes = (1..slots.len().min(4))
        .filter(|&k| slot[k] > 0 && scope.is_none_or(|m| m >> k & 1 != 0))
        .map(|k| (slots[k].to_string(), slot[k]))
        .collect::<BTreeMap<_, _>>();
}

/// The view's breakdowns (the module doc) set on `tree`'s nodes, from its parts' rows (`plain`: the packs' breakdowns
/// are trivial, `plain`, and no owner region names an owner: none read). The rows read.
pub fn apply(parts: &[Part], tree: &mut Tree, pool: &rayon::ThreadPool, plain: bool) -> Result<u64> {
    let Some(p0) = parts.first() else { return Ok(0) };
    let scope = p0.c.classes;
    if plain && parts.iter().all(|p| p.c.assigned.is_empty()) {
        trivial(&mut tree.root, scope);
        return Ok(0);
    }
    let slots = p0.ix.classes.clone();
    let mut nodes = Vec::new();
    flatten(&tree.root, &mut nodes);
    let m = nodes.len();
    // The store root under a class scope: each top-level child's objects counted on its own (`cl_objects`).
    let aux = scope.is_some() && tree.path.is_empty();
    let mut aux_id: HashMap<String, usize> = HashMap::new();
    // Owner keys across the parts (each pack's owner table its own): interned, so sums merge and roll up by id.
    let mut names: Vec<String> = Vec::new();
    let mut name_id: HashMap<String, u32> = HashMap::new();
    let mut res: Vec<Sums<u32>> = vec![Sums::default(); m];
    let mut rows_read = 0u64;
    for p in parts {
        let (ix, c) = (p.ix, p.c);
        let (spans, extra) = drawn_spans(ix, c, &nodes, aux);
        if spans.is_empty() {
            continue;
        }
        let mut all = spans;
        for (name, a, b) in extra {
            let next = m + aux_id.len();
            let k = *aux_id.entry(name).or_insert(next);
            all.push((a, b, 1, Some(k)));
        }
        let segs = paint(all);
        // The rows the view counts: its staged spans, a search's roots less their excluded paths.
        let mut keep: Option<Vec<(u32, u32)>> = c.staged.clone();
        if c.search.is_some() {
            let h = p.hits.as_ref().ok_or("a search's breakdowns need its hits")?;
            let found = minus(&union(h.roots.clone()), &union(h.excl.clone()));
            keep = Some(match keep {
                Some(st) => clip(&found.iter().map(|&(a, b)| (a, b, ())).collect::<Vec<_>>(), &st).into_iter().map(|(a, b, _)| (a, b)).collect(),
                None => found,
            });
        }
        let segs = match &keep {
            Some(k) => clip(&segs, k),
            None => segs,
        };
        let pieces = split(&segs, &c.assigned);
        rows_read += pieces.iter().map(|p| (p.1 - p.0) as u64).sum::<u64>();
        let rows = Rows { ix, s: c.sa, sel: c.owners.as_deref(), cm: c.classes.unwrap_or(0b1111) };
        let mut global: Vec<Option<u32>> = vec![None; c.owner_names.len()];
        for (n, s) in sum_pieces(&rows, &pieces, pool) {
            if n >= res.len() {
                res.resize(n + 1, Sums::default());
            }
            let r = &mut res[n];
            for (u, x) in s.own {
                let g = *global[u as usize].get_or_insert_with(|| {
                    let name = &c.owner_names[u as usize];
                    *name_id.entry(name.clone()).or_insert_with(|| {
                        names.push(name.clone());
                        (names.len() - 1) as u32
                    })
                });
                r.own.entry(g).or_default().add(x);
            }
            for k in 0..4 {
                r.slot[k] += s.slot[k];
            }
        }
    }
    res.resize(m + aux_id.len(), Sums::default());
    // Each node's sums: its segment's, its drawn children's, the folder's aux children's (pre-order: a child's index is
    // past its parent's, so the deepest are done first).
    let mut tot = res.clone();
    for n in (0..m).rev() {
        for &k in &nodes[n].kids {
            let (lo, hi) = tot.split_at_mut(k);
            lo[n].add(&hi[0]);
        }
    }
    {
        let (lo, hi) = tot.split_at_mut(m);
        for x in hi.iter() {
            lo[0].add(x);
        }
    }
    let cl: Vec<u64> = (0..m)
        .map(|n| {
            if n == 0 && aux {
                nodes[0].kids.iter().map(|&k| tot[k].own.values().map(apportion).sum::<u64>()).sum::<u64>()
                    + (m..tot.len()).map(|k| tot[k].own.values().map(apportion).sum::<u64>()).sum::<u64>()
            } else {
                tot[n].own.values().map(apportion).sum()
            }
        })
        .collect();
    // Set them, in the same pre-order.
    #[allow(clippy::too_many_arguments)]
    fn set(t: &mut TreeNode, i: &mut usize, names: &[String], tot: &[Sums<u32>], res: &[Sums<u32>], cl: &[u64], m: usize, slots: &[u8], scope: Option<u8>) {
        let n = *i;
        *i += 1;
        fields(t, &tot[n].own, names, &tot[n].slot, slots, scope, false);
        t.cl_objects = scope.map(|_| cl[n]);
        let mut kids_cl = 0u64;
        for c in t.children.iter_mut().filter(|c| !is_other(c)) {
            kids_cl += cl[*i];
            set(c, i, names, tot, res, cl, m, slots, scope);
        }
        if let Some(o) = t.children.iter_mut().find(|c| is_other(c)) {
            // Its rest: the node's own segment, and at the folder its aux children.
            let mut rest = res[n].clone();
            if n == 0 {
                for x in &res[m..] {
                    rest.add(x);
                }
            }
            fields(o, &rest.own, names, &rest.slot, slots, scope, true);
            o.cl_objects = scope.map(|_| cl[n].saturating_sub(kids_cl));
        }
    }
    let mut i = 0;
    set(&mut tree.root, &mut i, &names, &tot, &res, &cl, m, &slots, scope);
    Ok(rows_read)
}

/// The pack's top-level children, by name, each one's rows: a directory's subtree, an object path's versions (a physical
/// shard's first rows may continue the previous shard's last object).
fn top_level(ix: &SlimIndex) -> Vec<(String, usize, usize)> {
    let mut out = Vec::new();
    let (mut r, mut k) = (0usize, 0usize);
    while r < ix.n_o() {
        if k < ix.n_d() && ix.dlo[k] as usize == r {
            out.push((ix.dict.orig(ix.dname[k]).to_string(), r, ix.dhi[k] as usize));
            r = ix.dhi[k] as usize;
            k = ix.dend[k] as usize + 1;
            continue;
        }
        let mut e = r + 1;
        while e < ix.n_o() && ix.is_cont(e) {
            e += 1;
        }
        out.push((ix.dict.orig(ix.name[r]).to_string(), r, e));
        r = e;
    }
    out
}

/// An owner scope over one pack (`/v1/series`' `owners` with its `owner_regions`, specs/vm-mode.md §4.5): the selection
/// over the pack's owner table extended by the regions' owners it doesn't name (`regions`), and the regions' spans.
pub struct OwnerScope {
    pub names: Vec<String>,
    pub sel: Vec<bool>,
    pub assigned: Assigned,
}

impl OwnerScope {
    pub fn of(ix: &SlimIndex, sel: &OwnerSel, rs: &[Region]) -> OwnerScope {
        let (names, assigned) = regions(ix, rs);
        OwnerScope { sel: compile_owners(&names, sel), names, assigned }
    }
}

/// What live row `r` counts under a scope, as a view's pass counts it (`slim_scan`'s `filtered`): its bytes, and whether
/// it is an object there. `who`: the owner region holding it (its owner, in the scope's table: wholly that owner's), `sel`
/// the owner selection, `cm` the class scope's slots (`None`: every class).
fn kept(ix: &SlimIndex, r: usize, who: Option<u32>, sel: Option<&[bool]>, cm: Option<u8>) -> (u64, bool) {
    let f = ix.cls[r];
    let in_cls = |m: Option<u8>| m.is_none_or(|m| m >> ((f >> CLS_SHIFT) & 3) & 1 != 0);
    let scoped = |cx: &Complex, m: u8| -> u64 { (0..4).filter(|k| m >> k & 1 != 0 && cx.cls_mask >> k & 1 != 0).map(|k| cx.cls[k]).sum() };
    if let Some(x) = who {
        if !sel.is_none_or(|s| s[x as usize]) {
            return (0, false);
        }
        if f & COMPLEX == 0 {
            return if in_cls(cm) { (ix.size[r], true) } else { (0, false) };
        }
        let cx = ix.complex_of(r);
        return match cm {
            None => (ix.size[r], true),
            Some(m) if cx.cls_mask & m != 0 => (scoped(cx, m), true),
            Some(_) => (0, false),
        };
    }
    if f & COMPLEX == 0 {
        let own = sel.is_none_or(|s| s[ix.owner[r] as usize]);
        return if own && in_cls(cm) { (ix.size[r], true) } else { (0, false) };
    }
    let cx = ix.complex_of(r);
    let (own_sel, own_pass) = match sel {
        None => (ix.size[r], true),
        Some(o) => {
            let mine = cx.owners.iter().filter(|s| o[s.0 as usize]);
            (mine.clone().map(|s| s.1).sum(), mine.count() > 0)
        }
    };
    let (cls_sel, cls_pass) = match cm {
        None => (ix.size[r], true),
        Some(m) => (scoped(cx, m), cx.cls_mask & m != 0),
    };
    let bytes = match (sel.is_some(), cm.is_some()) {
        (false, false) => ix.size[r],
        (true, false) => own_sel,
        (false, true) => cls_sel,
        // Both: the class gates the owners' bytes when the file is in one class, the owner gates the class bytes when it
        // has one owner; a file of several of each is the pass's error too (counted there, nothing here).
        (true, true) if cx.cls_mask.count_ones() == 1 => own_sel * cls_pass as u64,
        (true, true) if cx.owners.len() == 1 => cls_sel * own_pass as u64,
        (true, true) => 0,
    };
    if own_pass && cls_pass {
        (bytes, true)
    } else {
        (0, false)
    }
}

/// A scoped series (`/v1/series` with `classes` or `owners`; the module doc): each array aligned with `scans`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct ScopedSeries {
    pub scans: Vec<String>,
    /// The bytes the scope keeps (a class scope's: in its classes), and the files it keeps (each once).
    pub bytes: Vec<u64>,
    pub objects: Vec<u64>,
    /// A class scope's: its objects as the index reader counts them there (`classRow`).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cl_objects: Option<Vec<u64>>,
    /// Its live files, whatever the scope: the path is in the scan where this is nonzero.
    pub live: Vec<u64>,
    /// Object rows read.
    #[serde(skip)]
    pub rows: u64,
}

/// Spans' per-scan sums, as difference arrays over scan ordinals (`n + 1` slots): per owner key (dense, by the scope's
/// owner table, else the pack's; empty where none holds a slice) its kept slices' `(bytes, files, bytes in the classes)`,
/// and in total `(live files, files the scope keeps, bytes it keeps)`.
#[derive(Clone)]
struct Diffs {
    own: Vec<Vec<[i64; 3]>>,
    tot: Vec<[i64; 3]>,
}

impl Diffs {
    fn new(owners: usize, n: usize) -> Diffs {
        Diffs { own: vec![Vec::new(); owners], tot: vec![[0; 3]; n + 1] }
    }

    fn put(v: &mut Vec<[i64; 3]>, len: usize, f: usize, t: usize, x: [i64; 3]) {
        if v.is_empty() {
            v.resize(len, [0; 3]);
        }
        for k in 0..3 {
            v[f][k] += x[k];
            v[t][k] -= x[k];
        }
    }

    fn plus(x: &mut Vec<[i64; 3]>, y: &[[i64; 3]]) {
        if y.is_empty() {
            return;
        }
        if x.is_empty() {
            x.resize(y.len(), [0; 3]);
        }
        for (p, q) in x.iter_mut().zip(y) {
            for k in 0..3 {
                p[k] += q[k];
            }
        }
    }

    fn add(&mut self, o: &Diffs) {
        for (x, y) in self.own.iter_mut().zip(&o.own) {
            Diffs::plus(x, y);
        }
        Diffs::plus(&mut self.tot, &o.tot);
    }
}

/// The versions of rows `spans`, each added at its `vf` and taken away at its `vt` (`Diffs`), under the class scope `cm`
/// (`None`: every class) and the owner scope `own` (a file in an owner region wholly the region's owner's, elsewhere its
/// own slices, as `kept` counts it); per owner key only with `per_owner` (a class scope's `cl_objects`).
fn scoped_diffs(ix: &SlimIndex, spans: &[(usize, usize)], cm: Option<u8>, own: Option<&OwnerScope>, per_owner: bool, pool: &rayon::ThreadPool) -> Diffs {
    let n = ix.scans.len();
    let no = own.map_or(ix.owners.len(), |o| o.names.len());
    let sel = own.map(|o| o.sel.as_slice());
    let asg: &[(u32, u32, u32)] = own.map_or(&[], |o| &o.assigned);
    let cmv = cm.unwrap_or(0b1111);
    let piece = |lo: usize, hi: usize| {
        let mut d = Diffs::new(no, n);
        let mut slot = [0u64; 4];
        // The owner region holding the cursor's row: rows come in order, as the spans do.
        let mut rp = asg.partition_point(|s| (s.1 as usize) <= lo);
        for r in lo..hi {
            let (f, t) = (ix.vf[r] as usize, (ix.vt[r] as usize).min(n));
            if f >= t {
                continue;
            }
            while rp < asg.len() && (asg[rp].1 as usize) <= r {
                rp += 1;
            }
            let who = (rp < asg.len() && asg[rp].0 as usize <= r).then(|| asg[rp].2);
            let (kb, kc) = kept(ix, r, who, sel, cm);
            Diffs::put(&mut d.tot, n + 1, f, t, [1, kc as i64, kb as i64]);
            if !per_owner {
                continue;
            }
            let (z, fl) = (ix.size[r], ix.cls[r]);
            let in_scope = |k: u8| cmv >> k & 1 != 0;
            match who {
                Some(x) if !sel.is_none_or(|s| s[x as usize]) => {}
                Some(x) => {
                    let cb = if fl & COMPLEX != 0 {
                        let cx = ix.complex_of(r);
                        (0..4u8).filter(|&k| in_scope(k) && cx.cls_mask >> k & 1 != 0).map(|k| cx.cls[k as usize]).sum()
                    } else if in_scope((fl >> CLS_SHIFT) & 3) {
                        z
                    } else {
                        0
                    };
                    Diffs::put(&mut d.own[x as usize], n + 1, f, t, [z as i64, 1, cb as i64]);
                }
                None if fl & COMPLEX != 0 => {
                    let own = &mut d.own;
                    complex_slices(ix.complex_of(r), z, None, sel, cmv, |u, x| Diffs::put(&mut own[u as usize], n + 1, f, t, [x.b as i64, x.n as i64, x.cb as i64]), &mut slot);
                }
                None if sel.is_none_or(|s| s[ix.owner[r] as usize]) => {
                    let cb = if in_scope((fl >> CLS_SHIFT) & 3) { z } else { 0 };
                    Diffs::put(&mut d.own[ix.owner[r] as usize], n + 1, f, t, [z as i64, 1, cb as i64]);
                }
                None => {}
            }
        }
        d
    };
    let mut cut: Vec<(usize, usize)> = Vec::new();
    for &(a, b) in spans {
        let mut x = a;
        while x < b {
            let y = (x + BATCH).min(b);
            cut.push((x, y));
            x = y;
        }
    }
    if cut.len() <= 1 {
        return cut.first().map_or_else(|| Diffs::new(no, n), |&(a, b)| piece(a, b));
    }
    pool.install(|| {
        cut.par_iter().map(|&(x, y)| piece(x, y)).reduce(
            || Diffs::new(no, n),
            |mut x, y| {
                x.add(&y);
                x
            },
        )
    })
}

/// A series' groups on one pack: per group (its path's index among the asked, and a name: a top-level child's at the store
/// root, else `""`) the row spans it sums. A class scope's objects are counted per group and owner before they are added.
pub type Groups = Vec<((usize, String), Vec<(usize, usize)>)>;

/// Each of `paths` as `Groups`: the store root as its top-level children, each on its own (its rows are theirs,
/// `readRootAgg`), a path as its rows, a path the pack holds none of as none.
pub fn path_groups(ix: &SlimIndex, paths: &[&str]) -> Groups {
    let mut out = Groups::new();
    for (i, path) in paths.iter().enumerate() {
        if path.is_empty() {
            out.extend(top_level(ix).into_iter().map(|(name, a, b)| ((i, name), vec![(a, b)])));
        } else if let Some(ab) = span_of(ix, path) {
            out.push(((i, String::new()), vec![ab]));
        }
    }
    out
}

/// A scoped series of what `groups` gives each of `parts` (one pack, or each physical shard pack of one) at `scans` (ids;
/// `None`: every scan, oldest first): in the classes `classes` (ids the pack holds) and the owner scope `owners` (a
/// selection and the ledger's regions), either or both. A group or a slice split across shard packs is summed before it
/// is apportioned (`cl_objects`).
pub fn scoped_series(
    parts: &[SlimIndex],
    groups: &dyn Fn(&SlimIndex) -> Result<Groups>,
    scans: Option<&[String]>,
    classes: Option<&[u8]>,
    owners: Option<(&OwnerSel, &[Region])>,
    pool: &rayon::ThreadPool,
) -> Result<ScopedSeries> {
    let ix0 = parts.first().ok_or("no pack")?;
    let n = ix0.scans.len();
    let cm = classes.map(|c| crate::classes::mask(&ix0.classes, c)).transpose()?;
    let (ids, ords): (Vec<String>, Vec<usize>) = match scans {
        None => (ix0.scans.iter().map(|s| s.id.clone()).collect(), (0..n).collect()),
        Some(ids) => (ids.to_vec(), ids.iter().map(|id| ix0.scan(id).map(usize::from).ok_or_else(|| format!("no scan {id}"))).collect::<std::result::Result<_, _>>()?),
    };
    // Per group and owner name, the slices' sums (a class scope's); the groups' totals.
    let mut own: HashMap<((usize, String), String), Vec<[i64; 3]>> = HashMap::new();
    let mut tot = vec![[0i64; 3]; n + 1];
    let mut rows = 0u64;
    for ix in parts {
        let scope = owners.map(|(sel, rs)| OwnerScope::of(ix, sel, rs));
        let names = scope.as_ref().map_or(&ix.owners, |s| &s.names);
        for (g, spans) in groups(ix)? {
            rows += spans.iter().map(|&(a, b)| (b - a) as u64).sum::<u64>();
            let d = scoped_diffs(ix, &spans, cm, scope.as_ref(), classes.is_some(), pool);
            for (u, v) in d.own.iter().enumerate().filter(|(_, v)| !v.is_empty()) {
                Diffs::plus(own.entry((g.clone(), names[u].clone())).or_default(), v);
            }
            Diffs::plus(&mut tot, &d.tot);
        }
    }
    let prefix = |v: &[[i64; 3]]| -> Vec<[u64; 3]> {
        let mut run = [0i64; 3];
        v[..n]
            .iter()
            .map(|x| {
                for k in 0..3 {
                    run[k] += x[k];
                }
                [run[0].max(0) as u64, run[1].max(0) as u64, run[2].max(0) as u64]
            })
            .collect()
    };
    let at = |f: &dyn Fn(usize) -> u64| ords.iter().map(|&o| f(o)).collect::<Vec<u64>>();
    let cl_objects = classes.map(|_| {
        let mut cl = vec![0u64; n];
        for v in own.values() {
            for (s, x) in prefix(v).iter().enumerate() {
                cl[s] += apportion(&Slice { b: x[0], n: x[1], cb: x[2] });
            }
        }
        at(&|o| cl[o])
    });
    let t = prefix(&tot);
    Ok(ScopedSeries { scans: ids, bytes: at(&|o| t[o][2]), objects: at(&|o| t[o][1]), cl_objects, live: at(&|o| t[o][0]), rows })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nested_spans_paint_their_innermost_value() {
        // `a` [0, 100) owned by 1, `a/b` [10, 40) a release, `a/b/c` [20, 30) by 2, `d` [100, 120) by 1, `a/e` [40, 60)
        // by 1 again (joins its parent's), and `x` [130, 140) a release (left out).
        let got = paint(vec![(0, 100, 1, Some(1)), (10, 40, 2, None), (20, 30, 3, Some(2)), (100, 120, 1, Some(1)), (40, 60, 2, Some(1)), (130, 140, 1, None::<u32>)]);
        assert_eq!(got, vec![(0, 10, 1), (20, 30, 2), (40, 120, 1)]);
        // Equal spans: the deeper is the inner one, whichever comes first.
        assert_eq!(paint(vec![(5, 9, 2, Some(7)), (5, 9, 1, Some(3))]), vec![(5, 9, 7)]);
        assert_eq!(paint(vec![(5, 9, 1, Some(3)), (5, 9, 2, None)]), vec![]);
        assert_eq!(paint::<u32>(vec![]), vec![]);
    }

    #[test]
    fn span_algebra() {
        assert_eq!(union(vec![(5, 9), (0, 3), (2, 4), (9, 10), (12, 12)]), vec![(0, 4), (5, 10)]);
        assert_eq!(minus(&[(0, 10), (20, 30)], &[(2, 4), (8, 22), (25, 26)]), vec![(0, 2), (4, 8), (22, 25), (26, 30)]);
        assert_eq!(minus(&[(0, 10)], &[]), vec![(0, 10)]);
        assert_eq!(clip(&[(0, 10, 'a'), (10, 20, 'b')], &[(5, 15)]), vec![(5, 10, 'a'), (10, 15, 'b')]);
        assert_eq!(
            split(&[(0, 10, 'a'), (10, 30, 'b')], &[(5, 12, 7), (20, 25, 8)]),
            vec![(0, 5, 'a', None), (5, 10, 'a', Some(7)), (10, 12, 'b', Some(7)), (12, 20, 'b', None), (20, 25, 'b', Some(8)), (25, 30, 'b', None)]
        );
    }

    #[test]
    fn apportioned_as_javascript_rounds() {
        // `Math.round(n · (cb / b))`: 3 · (100 / 400) = 0.75 → 1; 2 · (100 / 400) = 0.5 → 1 (half up); 0 bytes → 0.
        let a = |b, n, cb| apportion(&Slice { b, n, cb });
        assert_eq!([a(400, 3, 100), a(400, 2, 100), a(400, 1, 100), a(0, 5, 0), a(7, 7, 7), a(10, 3, 0)], [1, 1, 0, 0, 7, 0]);
    }
}
