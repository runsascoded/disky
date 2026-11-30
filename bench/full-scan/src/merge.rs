//! The merge layer (specs/vm-mode.md §3.2): shards' partial answers (`shard.rs`) → the view's tree.
//!
//! 1. A k-way merge of the shards' node lists by path (each sorted by `cmp_path`), summing each path's sides and
//!    children counts.
//! 2. A node some shard saw only part of, nonempty once summed, counts once toward its parent's children.
//! 3. The cell rule (`cell.rs`) against the summed total, top down: a node is drawn only under a drawn parent, and
//!    under a name filter a node inside a match root (one some shard marks `matched`) counts its levels from the
//!    root's depth (`Cut::keep_from`). Past `max_nodes`, under the cut tightened by the fewest powers of 2 that draw
//!    at most that many (`Tree::capped`). A Δ map (`Measure::Delta`, specs/vm-mode.md §2.3) draws the folder's
//!    children against the folder's |Δ|, deeper nodes against the map's total `G` (`delta_total`), and only under a
//!    parent that opens (`Cut::opens`).
//! 4. The tree: drawn children by bytes (then name), and under each drawn node whose children are in the window
//!    (`Cut::kids_in`), and the folder, an `(other)` holding the exact rest, with `folded` = its nonempty children not
//!    drawn. A node the cap drops is one more undrawn child: `kids` counts every nonempty child, drawn or not. In a Δ
//!    map only a node that opens (marked `open`) has children or an `(other)`.
//! 5. Ages (a view that asks): each node's `mtime` and `last_read` the max of its shards' (a node's newest write is the
//!    max over its versions, wherever they sit; its read day is its own, the same in every shard that holds it). An
//!    `(other)` has none: a max doesn't subtract (the site gives it its parent's, as the index reader's fold does).
//!
//! The cut is final only here: it needs the view's total, which no shard has alone.

use std::cmp::{Ordering, Reverse};
use std::collections::{BTreeMap, BinaryHeap, HashMap, HashSet};

use serde::Serialize;

use crate::cell::Cut;
use crate::scan::Answer;
use crate::shard::{cmp_path, SNode, SRoot, ShardAnswer};

/// A node of the answer's tree, in `/api/subtree`'s `ViewNode` shape (`site/functions/_lib/view.ts`); a diff's adds
/// the `to` side.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub struct TreeNode {
    pub name: String,
    pub kind: &'static str,
    pub bytes: u64,
    pub objects: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bytes_to: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub objects_to: Option<u64>,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub matched: bool,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub children: Vec<TreeNode>,
    /// An `(other)`: how many nonempty children it stands for.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub folded: Option<u64>,
    /// A Δ map's node that opens (`Cut::opens`, the folder when it changed): its drawn children and `(other)` are
    /// listed (none at the window's deepest level). Never set outside a Δ map.
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub open: bool,
    /// A view's ages (asked for): the newest write at or under the node (epoch seconds; absent: none), and its own read
    /// day at the scan (epoch days; absent: never read). Never on an `(other)`.
    #[serde(skip_serializing_if = "crate::shard::is_zero")]
    pub mtime: u32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_read: Option<u32>,
    /// A view's breakdowns (asked for, `brk.rs`): its bytes by owner (`[name, bytes]`, the named owners, largest
    /// first), by class (class id → bytes, the classes after 1 that hold any), and under a class scope its objects as
    /// the index reader counts them (each owner slice's objects scaled by its bytes in the scope).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub owners: Vec<(String, u64)>,
    #[serde(skip_serializing_if = "BTreeMap::is_empty")]
    pub class_bytes: BTreeMap<String, u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cl_objects: Option<u64>,
}

pub const OTHER: &str = "(other)";

#[derive(Clone, Debug, Serialize)]
pub struct Tree {
    pub path: String,
    pub diff: bool,
    /// `[bytes a, objects a, bytes b, objects b]`.
    pub total: [u64; 4],
    /// Drawn nodes (the folder and `(other)`s not counted).
    pub nodes: usize,
    pub root: TreeNode,
    /// The tighter cut it was drawn under, when the requested one drew more than `max_nodes`.
    #[serde(skip)]
    pub capped: Option<Cut>,
    /// A Δ map's total `G` (`delta_total`), when its cut has a share (a floor alone needs none).
    #[serde(skip)]
    pub delta_total: Option<u64>,
    /// A search's match roots, summed over the shards, in path order, each with whether the tree draws it (a drawn
    /// node at its path; the folder's root is the tree's own).
    #[serde(skip)]
    pub roots: Vec<(SRoot, bool)>,
    /// The roots the shards counted but didn't send (`ShardAnswer::roots_rest`): `[count, bytes, objects]`.
    #[serde(skip)]
    pub roots_rest: [u64; 3],
    /// …and its excluded paths.
    #[serde(skip)]
    pub excluded: Vec<SRoot>,
    /// The live excluded paths the shards counted but didn't send.
    #[serde(skip)]
    pub excluded_rest: u64,
    /// Asked for ages (any shard's answer was).
    #[serde(skip)]
    pub ages: bool,
}

/// The shards' roots (or excluded paths), each path's pieces summed, in path order.
fn sum_roots(lists: Vec<Vec<SRoot>>) -> Vec<SRoot> {
    let mut at: HashMap<String, usize> = HashMap::new();
    let mut out: Vec<SRoot> = Vec::new();
    for r in lists.into_iter().flatten() {
        match at.get(&r.path) {
            Some(&i) => {
                let m = &mut out[i];
                for k in 0..2 {
                    m.a[k] += r.a[k];
                    m.b[k] += r.b[k];
                    m.x[k] += r.x[k];
                }
            }
            None => {
                at.insert(r.path.clone(), out.len());
                out.push(r);
            }
        }
    }
    out.sort_by(|x, y| cmp_path(&x.path, &y.path));
    out
}

/// The Δ map's total (specs/vm-mode.md §2.3), as the index reader's descent takes it: the folder's |Δ bytes|
/// (`dp_delta`), or, when larger, the |Δ bytes| of its children drawn against that (`cut` at the folder's first level)
/// summed: their changes cancel in the folder's. `first`: each first-level node's sides.
pub fn delta_total(cut: &Cut, dp_delta: u64, first: impl Iterator<Item = ([u64; 2], [u64; 2])>) -> u64 {
    let d = cut.dp + 1;
    let sum: u64 = first.filter(|(a, b)| (*a != [0, 0] || *b != [0, 0]) && cut.keep(a[0].max(b[0]), d, dp_delta)).map(|(a, b)| a[0].abs_diff(b[0])).sum();
    dp_delta.max(sum)
}

struct Key(String, usize, usize);

impl PartialEq for Key {
    fn eq(&self, o: &Key) -> bool {
        self.cmp(o) == Ordering::Equal
    }
}
impl Eq for Key {}
impl PartialOrd for Key {
    fn partial_cmp(&self, o: &Key) -> Option<Ordering> {
        Some(self.cmp(o))
    }
}
impl Ord for Key {
    fn cmp(&self, o: &Key) -> Ordering {
        cmp_path(&self.0, &o.0).then(self.1.cmp(&o.1))
    }
}

/// Step 1: the shards' nodes as one list in path order, each path's pieces summed (`partial`: some shard saw only
/// part of it).
fn kway(answers: &[ShardAnswer]) -> Vec<SNode> {
    let mut heap: BinaryHeap<Reverse<Key>> = BinaryHeap::new();
    for (s, a) in answers.iter().enumerate() {
        if let Some(n) = a.nodes.first() {
            heap.push(Reverse(Key(n.path.clone(), s, 0)));
        }
    }
    let mut out: Vec<SNode> = Vec::new();
    while let Some(Reverse(Key(_, s, i))) = heap.pop() {
        let n = &answers[s].nodes[i];
        match out.last_mut() {
            Some(m) if m.path == n.path => {
                for k in 0..2 {
                    m.a[k] += n.a[k];
                    m.b[k] += n.b[k];
                }
                m.kids += n.kids;
                m.partial |= n.partial;
                m.matched |= n.matched;
                m.mtime = m.mtime.max(n.mtime);
                m.last_read = m.last_read.max(n.last_read);
            }
            _ => out.push(n.clone()),
        }
        if let Some(x) = answers[s].nodes.get(i + 1) {
            heap.push(Reverse(Key(x.path.clone(), s, i + 1)));
        }
    }
    out
}

fn parent_of(path: &str) -> &str {
    path.rsplit_once('/').map_or("", |(p, _)| p)
}

/// How many powers of 2 tighter than `cut` the view is drawn (`Cut::tighter`): 0 within `max_nodes` (or without
/// one), else the fewest that draw at most `max_nodes` (`count`: the nodes a cut draws), else `slack()` (the tightest).
/// The count only falls as the cut tightens, so a binary search finds it in at most 7 counts.
fn tighten_by(cut: &Cut, count: impl Fn(&Cut) -> usize) -> u8 {
    let Some(max) = cut.max_nodes.map(|m| m as usize) else { return 0 };
    if count(cut) <= max {
        return 0;
    }
    // `lo` draws too many; `hi` fits, or is the tightest.
    let (mut lo, mut hi) = (0, cut.slack());
    while hi - lo > 1 {
        let m = lo + (hi - lo) / 2;
        if count(&cut.tighter(m)) <= max {
            hi = m;
        } else {
            lo = m;
        }
    }
    hi
}

/// The view's tree from its shards' partial answers (`path`: the folder; `diff`: answer both sides).
pub fn merge(mut answers: Vec<ShardAnswer>, cut: &Cut, path: &str, diff: bool) -> Tree {
    let mut total = [0u64; 4];
    let mut root_kids = 0u64;
    let (mut ages, mut root_mtime, mut root_read) = (false, 0u32, None);
    for a in &answers {
        for k in 0..4 {
            total[k] += a.total[k];
        }
        root_kids += a.root_kids;
        ages |= a.ages;
        root_mtime = root_mtime.max(a.mtime);
        root_read = root_read.max(a.last_read);
    }
    let roots = sum_roots(answers.iter_mut().map(|a| std::mem::take(&mut a.roots)).collect());
    let excluded = sum_roots(answers.iter_mut().map(|a| std::mem::take(&mut a.excluded)).collect());
    let (mut roots_rest, mut excluded_rest) = ([0u64; 3], 0u64);
    for a in &answers {
        for k in 0..3 {
            roots_rest[k] += a.roots_rest[k];
        }
        excluded_rest += a.excluded_rest;
    }
    let mut nodes = kway(&answers);
    let at: HashMap<String, usize> = nodes.iter().enumerate().map(|(i, n)| (n.path.clone(), i)).collect();
    let nonzero = |n: &SNode| n.a != [0, 0] || n.b != [0, 0];
    // Step 2.
    let mut add: Vec<(Option<usize>, u64)> = Vec::new();
    for n in nodes.iter().filter(|n| n.partial && nonzero(n)) {
        add.push((if n.depth == cut.dp + 1 { None } else { at.get(parent_of(&n.path)).copied() }, 1));
    }
    for (p, k) in add {
        match p {
            None => root_kids += k,
            Some(i) => nodes[i].kids += k,
        }
    }
    // Step 3: nodes are in path order, so a parent's verdict precedes its children's. A plain view or diff cuts every
    // level against its larger total; a Δ map its first level against the folder's |Δ| and below against `G`, which
    // the requested cut fixes (the cap's tighter cuts keep it).
    // The folder opens when it changed (a Δ map), always otherwise; an unchanged one's `G` is its |Δ| (nothing below
    // it is read).
    let root_open = !cut.delta || [total[0], total[1]] != [total[2], total[3]];
    let dp_delta = total[0].abs_diff(total[2]);
    let (t1, g, delta_g) = if cut.delta {
        let g = if root_open { delta_total(cut, dp_delta, nodes.iter().filter(|n| n.depth == cut.dp + 1).map(|n| (n.a, n.b))) } else { dp_delta };
        (dp_delta, g, (cut.share_log2.is_some() || cut.share.is_some() || cut.min_ppm > 0).then_some(g))
    } else {
        let t = total[0].max(total[2]);
        (t, t, None)
    };
    let up: Vec<Option<usize>> = nodes.iter().map(|n| if n.depth == cut.dp + 1 { None } else { at.get(parent_of(&n.path)).copied() }).collect();
    // Each node's base, the depth its levels count from (`Cut::keep_from`: the match root's strictly above it under a
    // name filter, else the folder's), and its children's (`cb`: its own depth when it is a match root).
    let (mut base, mut cb) = (vec![cut.dp; nodes.len()], vec![cut.dp; nodes.len()]);
    for (i, n) in nodes.iter().enumerate() {
        if let Some(p) = up[i] {
            base[i] = cb[p];
        }
        cb[i] = if n.matched { n.depth } else { base[i] };
    }
    // Each node's (drawn, opens): drawn only under a parent that opens. A plain view's drawn nodes all open.
    let draw = |cut: &Cut| -> Vec<(bool, bool)> {
        let mut v = vec![(false, false); nodes.len()];
        for (i, n) in nodes.iter().enumerate() {
            let first = n.depth == cut.dp + 1;
            let under = if first { root_open } else { up[i].is_some_and(|p| v[p].1) };
            let drawn = under && nonzero(n) && cut.keep_from(n.a[0].max(n.b[0]), n.depth, base[i], if first { t1 } else { g });
            v[i] = (drawn, drawn && !(cut.delta && n.file) && cut.opens(n.a, n.b, n.depth, cb[i], g));
        }
        v
    };
    let tight = tighten_by(cut, |c| draw(c).iter().filter(|d| d.0).count());
    let cut = &cut.tighter(tight);
    let (drawn, open): (Vec<bool>, Vec<bool>) = draw(cut).into_iter().unzip();
    let mut kids: Vec<Vec<usize>> = vec![Vec::new(); nodes.len()];
    let mut top: Vec<usize> = Vec::new();
    for i in (0..nodes.len()).filter(|&i| drawn[i]) {
        match up[i] {
            Some(p) => kids[p].push(i),
            None => top.push(i),
        }
    }
    let count = drawn.iter().filter(|&&d| d).count();
    let side = |a: [u64; 2], b: [u64; 2], name: String, kind: &'static str, matched: bool| TreeNode {
        name,
        kind,
        bytes: a[0],
        objects: a[1],
        bytes_to: diff.then_some(b[0]),
        objects_to: diff.then_some(b[1]),
        matched,
        children: Vec::new(),
        folded: None,
        open: false,
        mtime: 0,
        last_read: None,
        owners: Vec::new(),
        class_bytes: BTreeMap::new(),
        cl_objects: None,
    };
    // Whether a node's (the folder: `None`) children are in the window (`Cut::kids_in`): it has an `(other)` then.
    let kids_in = |i: Option<usize>| -> bool { i.map_or(cut.kids_in(cut.dp, cut.dp), |i| cut.kids_in(nodes[i].depth, cb[i])) };
    // A Δ map marks what opens (the folder: `None`); a node that doesn't has no children and no `(other)`.
    let opens = |i: Option<usize>| -> Option<bool> { cut.delta.then(|| i.map_or(root_open, |i| open[i])) };
    // Step 4.
    #[allow(clippy::too_many_arguments)]
    fn build(
        i: Option<usize>,
        nodes: &[SNode],
        kids: &[Vec<usize>],
        top: &[usize],
        own: TreeNode,
        nk: u64,
        kids_in: &dyn Fn(Option<usize>) -> bool,
        opens: &dyn Fn(Option<usize>) -> Option<bool>,
        side: &dyn Fn([u64; 2], [u64; 2], String, &'static str, bool) -> TreeNode,
    ) -> TreeNode {
        let mut t = own;
        if let Some(o) = opens(i) {
            t.open = o;
            if !o {
                return t;
            }
        }
        let list = match i {
            None => top,
            Some(i) => &kids[i],
        };
        let mut ch: Vec<TreeNode> = list
            .iter()
            .map(|&k| {
                let n = &nodes[k];
                let name = n.path.rsplit('/').next().unwrap_or("").to_string();
                let own = TreeNode { mtime: n.mtime, last_read: n.last_read, ..side(n.a, n.b, name, if n.file { "file" } else { "dir" }, n.matched) };
                build(Some(k), nodes, kids, top, own, n.kids, kids_in, opens, side)
            })
            .collect();
        let big = |x: &TreeNode| x.bytes.max(x.bytes_to.unwrap_or(0));
        ch.sort_by(|x, y| big(y).cmp(&big(x)).then_with(|| x.name.cmp(&y.name)));
        if kids_in(i) {
            let (mut ra, mut rb) = ([t.bytes, t.objects], [t.bytes_to.unwrap_or(0), t.objects_to.unwrap_or(0)]);
            for c in &ch {
                let sub = |x: &mut u64, y: u64| *x = x.checked_sub(y).expect("drawn children exceed their parent");
                sub(&mut ra[0], c.bytes);
                sub(&mut ra[1], c.objects);
                sub(&mut rb[0], c.bytes_to.unwrap_or(0));
                sub(&mut rb[1], c.objects_to.unwrap_or(0));
            }
            if ra != [0, 0] || rb != [0, 0] {
                let mut o = side(ra, rb, OTHER.to_string(), "dir", false);
                o.folded = Some(nk.saturating_sub(ch.len() as u64));
                ch.push(o);
            }
        }
        t.children = ch;
        t
    }
    let name = path.rsplit('/').next().unwrap_or("").to_string();
    // The folder is drawn as the tree's root, marked when it is the search's one match root.
    let root = TreeNode { mtime: root_mtime, last_read: root_read, ..side([total[0], total[1]], [total[2], total[3]], name, "dir", roots.iter().any(|r| r.path == path)) };
    let root = build(None, &nodes, &kids, &top, root, root_kids, &kids_in, &opens, &side);
    let at: HashSet<&str> = nodes.iter().zip(&drawn).filter(|(_, &d)| d).map(|(n, _)| n.path.as_str()).collect();
    let roots = roots
        .into_iter()
        .map(|r| {
            let d = at.contains(r.path.as_str());
            (r, d)
        })
        .collect();
    Tree { path: path.to_string(), diff, total, nodes: count, root, capped: (tight > 0).then_some(*cut), delta_total: delta_g, roots, roots_rest, excluded, excluded_rest, ages }
}

impl Tree {
    /// The bench's flat answer: every drawn node's path and sides, and each `(other)`'s as its parent's rest; a view
    /// that asked for ages, the folder's and every drawn node's.
    pub fn answer(&self, id: &str) -> Answer {
        let mut nodes = Vec::with_capacity(self.nodes);
        let mut rest = Vec::new();
        let mut ages = Vec::new();
        type Ages = Vec<(String, u32, Option<u32>)>;
        fn walk(t: &TreeNode, path: &str, nodes: &mut Vec<(String, u64, u64, u64, u64)>, rest: &mut Vec<(String, i64, i64, i64, i64)>, ages: &mut Ages) {
            for c in &t.children {
                if c.folded.is_some() && c.name == OTHER {
                    rest.push((path.to_string(), c.bytes as i64, c.objects as i64, c.bytes_to.unwrap_or(0) as i64, c.objects_to.unwrap_or(0) as i64));
                    continue;
                }
                let p = if path.is_empty() { c.name.clone() } else { format!("{path}/{}", c.name) };
                nodes.push((p.clone(), c.bytes, c.objects, c.bytes_to.unwrap_or(0), c.objects_to.unwrap_or(0)));
                ages.push((p.clone(), c.mtime, c.last_read));
                walk(c, &p, nodes, rest, ages);
            }
        }
        walk(&self.root, &self.path, &mut nodes, &mut rest, &mut ages);
        nodes.sort();
        rest.sort();
        if self.ages {
            ages.push((self.path.clone(), self.root.mtime, self.root.last_read));
            ages.sort();
        } else {
            ages.clear();
        }
        Answer { id: id.to_string(), total: self.total, nodes, rest, ages }
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::cell::{Cell, Measure};

    fn n(path: &str, a: [u64; 2], kids: u64, partial: bool) -> SNode {
        SNode { path: path.into(), depth: path.split('/').count() as u8, file: false, matched: false, partial, a, b: [0, 0], kids, mtime: 0, last_read: None }
    }

    #[test]
    fn pieces_sum_and_count_once() {
        // `a` split across two shards (one child whole in the first), `a/y` split too.
        let s1 = ShardAnswer { total: [60, 3, 0, 0], root_kids: 0, nodes: vec![n("a", [60, 2], 1, true), n("a/x", [40, 1], 0, false), n("a/y", [20, 1], 0, true)], ..Default::default() };
        let s2 = ShardAnswer { total: [40, 3, 0, 0], root_kids: 1, nodes: vec![n("a", [30, 1], 0, true), n("a/y", [20, 1], 0, true), n("b", [10, 2], 0, false)], ..Default::default() };
        let cut = Cut::ppm(0, 2, 150_000);
        let t = merge(vec![s1, s2], &cut, "", false);
        // a = 90 (children: x whole, y counted once here); b (10) is under 15% of 100: the root's `(other)`.
        let a = t.answer("q");
        assert_eq!(a.total, [100, 6, 0, 0]);
        assert_eq!(a.nodes, vec![("a".into(), 90, 3, 0, 0), ("a/x".into(), 40, 1, 0, 0), ("a/y".into(), 40, 2, 0, 0)]);
        assert_eq!(a.rest, vec![("".into(), 10, 3, 0, 0), ("a".into(), 10, 0, 0, 0)]);
        let folds = |t: &TreeNode| t.children.iter().map(|c| (c.name.clone(), c.folded)).collect::<Vec<_>>();
        assert_eq!(folds(&t.root), vec![("a".to_string(), None), (OTHER.to_string(), Some(1))]);
        assert_eq!(folds(&t.root.children[0]), vec![("x".to_string(), None), ("y".to_string(), None), (OTHER.to_string(), Some(0))]);
    }

    #[test]
    fn ages_are_each_shards_max() {
        // `a` split between two shards (its newest write in the second; its read day, its own, the same in both), `b`
        // whole in the second; the folder's ages, each shard's max. No `(other)` (nothing folds), and none would carry any.
        let aged = |n: SNode, mtime: u32, last_read: Option<u32>| SNode { mtime, last_read, ..n };
        let s1 = ShardAnswer { total: [60, 3, 0, 0], root_kids: 0, nodes: vec![aged(n("a", [60, 3], 0, true), 500, Some(9))], ages: true, mtime: 500, last_read: Some(9), ..Default::default() };
        let s2 = ShardAnswer {
            total: [40, 2, 0, 0],
            root_kids: 1,
            nodes: vec![aged(n("a", [30, 1], 0, true), 700, Some(9)), aged(n("b", [10, 1], 0, false), 100, None)],
            ages: true,
            mtime: 700,
            last_read: Some(12),
            ..Default::default()
        };
        let t = merge(vec![s1, s2], &Cut::ppm(0, 1, 0), "", false);
        let aged = |t: TreeNode, mtime: u32, last_read: Option<u32>| TreeNode { mtime, last_read, ..t };
        assert_eq!(t.root, aged(dir("", [100, 5], vec![aged(dir("a", [90, 4], vec![]), 700, Some(9)), aged(dir("b", [10, 1], vec![]), 100, None)]), 700, Some(12)));
        assert_eq!(t.answer("q").ages, vec![("".to_string(), 700, Some(12)), ("a".to_string(), 700, Some(9)), ("b".to_string(), 100, None)]);
        // Without ages asked, the flat answer lists none.
        assert_eq!(merge(shards(), &Cut::ppm(0, 1, 0), "", false).answer("q").ages, vec![]);
    }

    /// A view of 1000 B over two shards, `a` split between them: `a` 600 (`x` 300, `y` 200, `z` 100), `b` 300 (`p` 200,
    /// `q` 100), `c` 100 (`r` 100).
    fn shards() -> Vec<ShardAnswer> {
        vec![
            ShardAnswer { total: [500, 5, 0, 0], root_kids: 0, nodes: vec![n("a", [500, 5], 2, true), n("a/x", [300, 3], 0, false), n("a/y", [200, 2], 0, false)], ..Default::default() },
            ShardAnswer {
                total: [500, 5, 0, 0],
                root_kids: 2,
                nodes: vec![
                    n("a", [100, 1], 1, true),
                    n("a/z", [100, 1], 0, false),
                    n("b", [300, 3], 2, false),
                    n("b/p", [200, 2], 0, false),
                    n("b/q", [100, 1], 0, false),
                    n("c", [100, 1], 1, false),
                    n("c/r", [100, 1], 0, false),
                ],
                ..Default::default()
            },
        ]
    }

    fn dir(name: &str, x: [u64; 2], children: Vec<TreeNode>) -> TreeNode {
        TreeNode { name: name.into(), kind: "dir", bytes: x[0], objects: x[1], bytes_to: None, objects_to: None, matched: false, children, folded: None, open: false, mtime: 0, last_read: None, owners: vec![], class_bytes: BTreeMap::new(), cl_objects: None }
    }

    fn other(x: [u64; 2], folded: u64) -> TreeNode {
        TreeNode { folded: Some(folded), ..dir(OTHER, x, vec![]) }
    }

    #[test]
    fn max_nodes_tightens_the_share() {
        // Halving per level over two levels: 2^-5 draws all 9 nodes, 2^-4 6 (not `a/z`, `b/q`, `c/r`), 2^-3 3 (`a`,
        // `a/x`, `b`), 2^-2 2 (`a`, `b`), 2^-1 1 (`a`).
        let cell = |max_nodes| Cell { share_log2: Some(5), depth: Some(2), max_nodes, ..Cell::default() };
        let tree = |max_nodes| merge(shards(), &cell(max_nodes).cut(0).unwrap(), "", false);
        let all = tree(None);
        assert_eq!((all.capped, all.nodes), (None, 9));
        assert_eq!(
            all.root,
            dir("", [1000, 10], vec![
                dir("a", [600, 6], vec![dir("x", [300, 3], vec![]), dir("y", [200, 2], vec![]), dir("z", [100, 1], vec![])]),
                dir("b", [300, 3], vec![dir("p", [200, 2], vec![]), dir("q", [100, 1], vec![])]),
                dir("c", [100, 1], vec![dir("r", [100, 1], vec![])]),
            ])
        );
        // At most 4: 2^-3, the largest share that fits. What it drops goes into its parent's `(other)`, and counts there.
        let t = tree(Some(4));
        assert_eq!((t.capped, t.nodes), (Some(Cut { share_log2: Some(3), ..cell(Some(4)).cut(0).unwrap() }), 3));
        assert_eq!(
            t.root,
            dir("", [1000, 10], vec![
                dir("a", [600, 6], vec![dir("x", [300, 3], vec![]), other([300, 3], 2)]),
                dir("b", [300, 3], vec![other([300, 3], 2)]),
                other([100, 1], 1),
            ])
        );
        // What `vmd` echoes as the answer's `cell`: the cut it drew under.
        assert_eq!(serde_json::to_value(cell(Some(4)).at(&t.capped.unwrap())).unwrap(), json!({"share_log2": 3, "atten_log2": 1, "depth": 2, "max_nodes": 4}));
        // Each cap's share and drawn count; at 9 or more, the requested cut's answer, unchanged.
        let caps = [1, 2, 3, 5, 6, 8, 9, 100].map(|m| {
            let t = tree(Some(m));
            (t.capped.map(|c| c.share_log2), t.nodes)
        });
        assert_eq!(caps, [(Some(Some(1)), 1), (Some(Some(2)), 2), (Some(Some(3)), 3), (Some(Some(3)), 3), (Some(Some(4)), 6), (Some(Some(4)), 6), (None, 9), (None, 9)]);
        assert_eq!(tree(Some(9)).root, all.root);
    }

    #[test]
    fn max_nodes_raises_a_floor() {
        // A floor of 50 B, doubling per level, draws all 9 nodes; 100 B 6; 200 B 2 (`a`, `b`).
        let cell = Cell { floor_bytes: Some(50), depth: Some(2), max_nodes: Some(4), ..Cell::default() };
        let cut = cell.cut(0).unwrap();
        let t = merge(shards(), &cut, "", false);
        assert_eq!((t.capped, t.nodes), (Some(Cut { floor_bytes: 200, ..cut }), 2));
        assert_eq!(
            t.root,
            dir("", [1000, 10], vec![dir("a", [600, 6], vec![other([600, 6], 3)]), dir("b", [300, 3], vec![other([300, 3], 2)]), other([100, 1], 1)])
        );
        assert_eq!(serde_json::to_value(cell.at(&t.capped.unwrap())).unwrap(), json!({"atten_log2": 1, "depth": 2, "floor_bytes": 200, "max_nodes": 4}));
    }

    /// A diff's node: both sides.
    fn nd(path: &str, a: [u64; 2], b: [u64; 2], kids: u64, partial: bool) -> SNode {
        SNode { path: path.into(), depth: path.split('/').count() as u8, file: false, matched: false, partial, a, b, kids, mtime: 0, last_read: None }
    }

    fn side(name: &str, kind: &'static str, a: [u64; 2], b: [u64; 2], open: bool, children: Vec<TreeNode>) -> TreeNode {
        TreeNode { name: name.into(), kind, bytes: a[0], objects: a[1], bytes_to: Some(b[0]), objects_to: Some(b[1]), matched: false, children, folded: None, open, mtime: 0, last_read: None, owners: vec![], class_bytes: BTreeMap::new(), cl_objects: None }
    }

    fn rest(a: [u64; 2], b: [u64; 2], folded: u64) -> TreeNode {
        TreeNode { folded: Some(folded), ..side(OTHER, "dir", a, b, false, vec![]) }
    }

    /// A diff over two shards: `a` +300 (split between them: `x` +300 in the first, `y` and `z` unchanged), `b` −300
    /// (`p` gone, `q` unchanged), `f` added (50 B). The folder: 1000 → 1050 B.
    fn diff_shards() -> Vec<ShardAnswer> {
        let f = SNode { file: true, ..nd("f", [0, 0], [50, 1], 0, false) };
        vec![
            ShardAnswer {
                total: [400, 4, 700, 7],
                root_kids: 0,
                nodes: vec![nd("a", [400, 4], [700, 7], 2, true), nd("a/x", [300, 3], [600, 6], 0, false), nd("a/z", [100, 1], [100, 1], 0, false)],
                ..Default::default()
            },
            ShardAnswer {
                total: [600, 6, 350, 4],
                root_kids: 2,
                nodes: vec![
                    nd("a", [200, 2], [200, 2], 1, true),
                    nd("a/y", [200, 2], [200, 2], 0, false),
                    nd("b", [400, 4], [100, 1], 2, false),
                    nd("b/p", [300, 3], [0, 0], 0, false),
                    nd("b/q", [100, 1], [100, 1], 0, false),
                    f,
                ],
                ..Default::default()
            },
        ]
    }

    #[test]
    fn delta_map() {
        // |Δ| = 50 draws the folder's children of at least 50 / 2^3 B (`a`, `b`, `f`); their |Δ|s sum to `G` = 650, more
        // than the folder's (they cancel there), so below them a node needs 650 · 2^(r−1) / 2^3 (162.5 B at depth 2)
        // under a parent that opens: `a` and `b` (|Δ| 300 ≥ 162.5), not `f` (an object), nor `a/x` or `b/p` (300 < 325).
        let cell = |max_nodes| Cell { share_log2: Some(3), depth: Some(3), max_nodes, measure: Measure::Delta, ..Cell::default() };
        let t = merge(diff_shards(), &cell(None).cut(0).unwrap(), "", true);
        assert_eq!((t.capped, t.nodes, t.delta_total), (None, 6, Some(650)));
        assert_eq!(
            t.root,
            side("", "dir", [1000, 10], [1050, 11], true, vec![
                side("a", "dir", [600, 6], [900, 9], true, vec![
                    side("x", "dir", [300, 3], [600, 6], false, vec![]),
                    side("y", "dir", [200, 2], [200, 2], false, vec![]),
                    rest([100, 1], [100, 1], 1),
                ]),
                side("b", "dir", [400, 4], [100, 1], true, vec![side("p", "dir", [300, 3], [0, 0], false, vec![]), rest([100, 1], [100, 1], 1)]),
                side("f", "file", [0, 0], [50, 1], false, vec![]),
            ])
        );
        // The same answers under the plain rule: everything against the larger total, 1050 B (131.25 B at depth 1,
        // 262.5 at 2), under any drawn node: `a/x` and `b/p`, not `a/y` nor `f`.
        let plain = merge(diff_shards(), &Cell { measure: Measure::Max, ..cell(None) }.cut(0).unwrap(), "", true);
        assert_eq!(plain.answer("q").nodes, vec![
            ("a".into(), 600, 6, 900, 9),
            ("a/x".into(), 300, 3, 600, 6),
            ("b".into(), 400, 4, 100, 1),
            ("b/p".into(), 300, 3, 0, 0),
        ]);
        // At most 4: under 2^-2 nothing opens (|Δ| 300 < 325), so the folder's three children alone; `G` stays.
        let t = merge(diff_shards(), &cell(Some(4)).cut(0).unwrap(), "", true);
        assert_eq!((t.capped.map(|c| c.share_log2), t.nodes, t.delta_total), (Some(Some(2)), 3, Some(650)));
        assert_eq!(
            t.root,
            side("", "dir", [1000, 10], [1050, 11], true, vec![
                side("a", "dir", [600, 6], [900, 9], false, vec![]),
                side("b", "dir", [400, 4], [100, 1], false, vec![]),
                side("f", "file", [0, 0], [50, 1], false, vec![]),
            ])
        );
    }

    fn root(path: &str, a: [u64; 2], x: [u64; 2]) -> SRoot {
        SRoot { path: path.into(), a, b: [0, 0], x }
    }

    #[test]
    fn match_roots_sum_across_shards() {
        // `shards()` under a search: `a` is a match root split between the shards (its pieces 500 B / 5 and 100 B / 1,
        // and 2 objects its negatives exclude in the second), `c/r` a root wholly in the second, `b/q` one in the first
        // holding only excluded objects; `a/x/tmp` an excluded path split too.
        let mut s = shards();
        s[0].roots = vec![root("a", [500, 5], [0, 0]), root("b/q", [0, 0], [1, 0])];
        s[1].roots = vec![root("a", [100, 1], [2, 0]), root("c/r", [100, 1], [0, 0])];
        s[0].excluded = vec![root("a/x/tmp", [40, 1], [0, 0])];
        s[1].excluded = vec![root("a/x/tmp", [10, 1], [0, 0]), root("b/q/tmp", [7, 1], [0, 0])];
        let cell = Cell { share_log2: Some(3), depth: Some(2), ..Cell::default() };
        let t = merge(s, &cell.cut(0).unwrap(), "", false);
        // Drawn at 2^-3 (halving): `a`, `a/x`, `b` (≥ 125 B at depth 1, 250 at 2); `c/r` (100 B) isn't, nor `b/q`.
        assert_eq!(
            t.roots,
            vec![(root("a", [600, 6], [2, 0]), true), (root("b/q", [0, 0], [1, 0]), false), (root("c/r", [100, 1], [0, 0]), false)]
        );
        assert_eq!(t.excluded, vec![root("a/x/tmp", [50, 2], [0, 0]), root("b/q/tmp", [7, 1], [0, 0])]);
        assert!(!t.root.matched);
        // The folder as the one root marks the tree's own root.
        let mut s = shards();
        s[1].roots = vec![root("", [1000, 10], [0, 0])];
        let t = merge(s, &cell.cut(0).unwrap(), "", false);
        assert_eq!((t.root.matched, t.roots.len(), t.roots[0].1), (true, 1, false));
    }

    #[test]
    fn match_root_rebases_across_shards() {
        // A search's match root `a/b/c` (800 B of the view's 1000) split between two shards: `x` (500 B) and its `y`
        // (300 B) in the first, `z` (300 B) in the second. At 2^-3 halving per level from the folder, `x` and `z` would
        // need 1000 B; inside the root the rule restarts there (specs/vm-mode.md §2.2): 125 B at its children, 250 B
        // below. `a/e` (200 B), no root's, keeps the folder's 250 B.
        let m = |n: SNode| SNode { matched: true, ..n };
        let s1 = ShardAnswer {
            total: [700, 3, 0, 0],
            root_kids: 0,
            nodes: vec![
                n("a", [700, 3], 1, true),
                n("a/b", [500, 2], 0, true),
                m(n("a/b/c", [500, 2], 1, true)),
                n("a/b/c/x", [500, 2], 1, false),
                n("a/b/c/x/y", [300, 1], 0, false),
                n("a/e", [200, 1], 0, false),
            ],
            ..Default::default()
        };
        let s2 = ShardAnswer {
            total: [300, 1, 0, 0],
            root_kids: 0,
            nodes: vec![n("a", [300, 1], 0, true), n("a/b", [300, 1], 0, true), m(n("a/b/c", [300, 1], 1, true)), n("a/b/c/z", [300, 1], 0, false)],
            ..Default::default()
        };
        let cut = Cell { share_log2: Some(3), depth: Some(5), ..Cell::default() }.cut(0).unwrap();
        let a = merge(vec![s1, s2], &cut, "", false).answer("q");
        assert_eq!(
            (a.nodes, a.rest),
            (
                vec![
                    ("a".into(), 1000, 4, 0, 0),
                    ("a/b".into(), 800, 3, 0, 0),
                    ("a/b/c".into(), 800, 3, 0, 0),
                    ("a/b/c/x".into(), 500, 2, 0, 0),
                    ("a/b/c/x/y".into(), 300, 1, 0, 0),
                    ("a/b/c/z".into(), 300, 1, 0, 0),
                ],
                vec![("a".into(), 200, 1, 0, 0), ("a/b/c/x".into(), 200, 1, 0, 0), ("a/b/c/z".into(), 300, 1, 0, 0)],
            )
        );
    }

    #[test]
    fn delta_map_unchanged_folder() {
        // `a` −50, `b` +50: the folder's sides are equal, so nothing opens and nothing is drawn; `G` is its |Δ|, 0.
        let s = ShardAnswer { total: [200, 2, 200, 2], root_kids: 2, nodes: vec![nd("a", [100, 1], [50, 1], 0, false), nd("b", [100, 1], [150, 1], 0, false)], ..Default::default() };
        let t = merge(vec![s], &Cell { share_log2: Some(3), measure: Measure::Delta, ..Cell::default() }.cut(0).unwrap(), "", true);
        assert_eq!((t.nodes, t.delta_total, t.root), (0, Some(0), side("", "dir", [200, 2], [200, 2], false, vec![])));
        assert_eq!(delta_total(&Cell { share_log2: Some(3), measure: Measure::Delta, ..Cell::default() }.cut(0).unwrap(), 0, [([100, 1], [50, 1]), ([100, 1], [150, 1])].into_iter()), 100);
    }
}
