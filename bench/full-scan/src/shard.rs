//! The shard layer (specs/vm-mode.md §3.1): a shard answers a view over its own range of a pack's object rows with a
//! partial answer, which the merge layer (`merge.rs`) sums by path and cuts. The partial answer is plain data (JSON),
//! so a shard may run in the merging process (`slim_scan::run_sharded`) or behind HTTP (`vmd`'s `/v1/shard`).
//!
//! A shard is logical (a row range of a mapped pack) or physical (`fsb shard`: a self-contained slim pack holding one
//! row range, with the directories its rows sit under, its own sub-dictionary and its open edges; `slim::Edge`).

use std::cmp::Ordering;

use serde::{Deserialize, Serialize};

/// What a shard may leave out of its partial answer. Never a node split across its edge.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Floor {
    /// One round: drop a whole node the cut fails against the shard's own total. The view's total is at least the
    /// shard's, so this keeps a superset of what the merge draws.
    Local,
    /// The first of two rounds: the shard's totals alone (no nodes).
    Totals,
    /// The second of two rounds: the view's total, from the first round's.
    Total(u64),
    /// Every node (tests).
    All,
}

/// A node as one shard saw it.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct SNode {
    pub path: String,
    pub depth: u8,
    /// An object path (else a directory).
    pub file: bool,
    pub matched: bool,
    /// Its rows reach past the shard's edge: other shards hold the rest.
    pub partial: bool,
    /// `[bytes, objects]` at the scan (a diff's `from`) and at a diff's `to`.
    pub a: [u64; 2],
    pub b: [u64; 2],
    /// Nonempty children wholly inside the shard.
    pub kids: u64,
    /// A view's ages (`ages`), as far as the shard saw: its newest write over its live object versions here (epoch
    /// seconds, 0: none), and its own read day at the scan (epoch days). A merge takes each one's max.
    #[serde(default, skip_serializing_if = "is_zero")]
    pub mtime: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_read: Option<u32>,
}

pub(crate) fn is_zero(x: &u32) -> bool {
    *x == 0
}

fn is_zero64(x: &u64) -> bool {
    *x == 0
}

fn is_zero3(x: &[u64; 3]) -> bool {
    *x == [0; 3]
}

/// A search's match root (or excluded path) as one shard saw it (`query.rs` `Search::pos_lut`): its sums, summed by
/// path across shards like a node's.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
pub struct SRoot {
    pub path: String,
    /// `[bytes, objects]` that pass the query, at the scan (a diff's `from`) and at a diff's `to`. An excluded path's:
    /// its live objects, whatever the scopes.
    pub a: [u64; 2],
    pub b: [u64; 2],
    /// A root's live objects its query's negatives exclude, per side (`[0, 0]` for an excluded path): a root is listed
    /// on a side where it holds a live object, counted or excluded.
    #[serde(default)]
    pub x: [u64; 2],
}

/// One shard's partial answer.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
pub struct ShardAnswer {
    /// `[bytes a, objects a, bytes b, objects b]` of the folder's rows in the shard.
    pub total: [u64; 4],
    /// The folder's nonempty children wholly inside the shard.
    pub root_kids: u64,
    /// In path order (`cmp_path`).
    pub nodes: Vec<SNode>,
    /// A search's match roots holding a live object in the shard, in no particular order (the merge sums them by path):
    /// those it may list (`slim_scan::shard_answer`: every root a node it sends is, every one across its edge, and its
    /// `MATCH_LIST_CAP` heaviest others), or every one (`SCompiled::all_roots`, the parity checks' flat answer).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub roots: Vec<SRoot>,
    /// The roots `roots` leaves out: how many are listed (a view's: live at its scan; a diff's: on either side), and their
    /// listed sums (a diff's: at `to` where live there, else at `from`), `[count, bytes, objects]`.
    #[serde(default, skip_serializing_if = "is_zero3")]
    pub roots_rest: [u64; 3],
    /// …and its excluded paths holding one: across its edge, and its `EXCLUDED_CAP` heaviest live at the scan (or all).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub excluded: Vec<SRoot>,
    /// The excluded paths live at the scan that `excluded` leaves out.
    #[serde(default, skip_serializing_if = "is_zero64")]
    pub excluded_rest: u64,
    /// Asked for ages: the folder's (`SNode`'s), and each node's.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub ages: bool,
    #[serde(default, skip_serializing_if = "is_zero")]
    pub mtime: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_read: Option<u32>,
    /// A search's counted rows here, for a view's breakdowns (`brk.rs`): in-process only, never on the wire.
    #[serde(skip)]
    pub hits: Option<Hits>,
}

/// A search's counted rows in a shard (`ShardAnswer::hits`), as row spans of its pack: its match roots' rows and, under
/// them, its excluded paths'. A row the view counts is in a root's span and in no excluded path's (`query.rs`
/// `Search::pos_lut`: a root's positive part holds for everything under it, its negatives at the excluded paths).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Hits {
    pub roots: Vec<(u32, u32)>,
    pub excl: Vec<(u32, u32)>,
}

/// Paths compared segment by segment (so a directory sorts directly before its subtree).
pub fn cmp_path(a: &str, b: &str) -> Ordering {
    a.split('/').cmp(b.split('/'))
}

/// Paths as JavaScript compares them (UTF-16 code units), so a list cut here is the Worker's.
pub fn cmp_js(a: &str, b: &str) -> Ordering {
    a.encode_utf16().cmp(b.encode_utf16())
}

/// The `k` first of `items` (`(weight, id)`) by weight, heaviest first, then path (`path_of`, as JavaScript orders
/// paths): every item heavier than the `k`-th is in, and a tie at the `k`-th weight is broken by building the paths of
/// the tied items alone. In no particular order; the rest are left in `items`.
pub fn heaviest<T: Copy>(items: &mut Vec<(u64, T)>, k: usize, path_of: impl Fn(T) -> String) -> Vec<(u64, T)> {
    if items.len() <= k {
        return std::mem::take(items);
    }
    if k == 0 {
        return Vec::new();
    }
    items.select_nth_unstable_by(k - 1, |x, y| y.0.cmp(&x.0));
    let t = items[k - 1].0;
    let (mut out, mut tie, mut rest) = (Vec::with_capacity(k), Vec::new(), Vec::new());
    for &it in items.iter() {
        match it.0.cmp(&t) {
            Ordering::Greater => out.push(it),
            Ordering::Equal => tie.push(it),
            Ordering::Less => rest.push(it),
        }
    }
    let need = k - out.len();
    if tie.len() > need {
        let mut named: Vec<(String, (u64, T))> = tie.into_iter().map(|it| (path_of(it.1), it)).collect();
        named.sort_by(|x, y| cmp_js(&x.0, &y.0));
        let later = named.split_off(need);
        out.extend(named.into_iter().map(|x| x.1));
        rest.extend(later.into_iter().map(|x| x.1));
    } else {
        out.extend(tie);
    }
    *items = rest;
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn path_order() {
        let mut v = vec!["a/b-c", "a/b/x", "a", "a/b", "b"];
        v.sort_by(|x, y| cmp_path(x, y));
        assert_eq!(v, vec!["a", "a/b", "a/b/x", "a/b-c", "b"]);
    }

    #[test]
    fn heaviest_breaks_ties_by_path() {
        // Weights 5, 3, 3, 3, 1 (ids 0..5, paths `p<id>` but id 3's `a`): the 3 heaviest are 5 and the two 3s first by
        // path (`a`, then `p1`); `p2` and the 1 left over. Paths built only for the tie.
        let mut items: Vec<(u64, usize)> = vec![(5, 0), (3, 1), (3, 2), (3, 3), (1, 4)];
        let built = std::cell::RefCell::new(Vec::new());
        let path = |i: usize| {
            built.borrow_mut().push(i);
            if i == 3 { "a".to_string() } else { format!("p{i}") }
        };
        let mut got = heaviest(&mut items, 3, path);
        got.sort();
        items.sort();
        let mut b = built.into_inner();
        b.sort();
        assert_eq!((got, items, b), (vec![(3, 1), (3, 3), (5, 0)], vec![(1, 4), (3, 2)], vec![1, 2, 3]));
        // Fewer than `k`: all of them, no path built; `k` 0: none.
        let mut few = vec![(1u64, 0usize), (2, 1)];
        assert_eq!((heaviest(&mut few, 3, |_| unreachable!()).len(), few.len()), (2, 0));
        let mut some = vec![(1u64, 0usize)];
        assert_eq!((heaviest(&mut some, 0, |_| unreachable!()).len(), some.len()), (0, 1));
    }

    #[test]
    fn floor_json() {
        assert_eq!(serde_json::to_string(&Floor::Total(7)).unwrap(), r#"{"total":7}"#);
        assert_eq!(serde_json::from_str::<Floor>(r#""local""#).unwrap(), Floor::Local);
    }
}
