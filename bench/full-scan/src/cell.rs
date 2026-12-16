//! The cell rule (specs/vm-mode.md §2.2, specs/serverless-tiers.md §7 item 1): which nodes a view draws.
//!
//! A node `r` levels below the folder (`r ≥ 1`), with bytes `x` (a diff: the larger side's), in a view whose total is
//! `T` (a diff: the larger side's), is drawn when it is nonempty, `r ≤ depth`, and
//!
//! ```text
//! x · 2^share_log2 ≥ T · 2^(atten_log2 · (r − 1))        (share)
//! x · den ≥ T · num · 2^(atten_log2 · (r − 1))            (an exact share `[num, den]`: the page's cell over its canvas)
//! x ≥ floor_bytes · 2^(atten_log2 · (r − 1))              (an absolute floor, when given)
//! x · 10^6 ≥ min_ppm · T                                  (the bench's legacy form)
//! ```
//!
//! in exact integer arithmetic. Every test is monotone: a larger `T` only drops nodes, and a node never passes where
//! its parent fails (bytes only shrink down a path, the right side only grows), so the drawn set is a tree, and a
//! cut against any `T' ≤ T` keeps a superset of the cut against `T` (what a shard or a chunk that hasn't seen the
//! whole total relies on).
//!
//! `share` is the index reader's own rule (`view.ts`: a node's bytes at least `T · minArea / (w · h)`, halving per level),
//! exactly: the site sends `[minArea, w · h]`, so both backends draw the same nodes on any canvas. `share_log2` (the
//! share rounded down to a power of 2) stays for the bench and its checks.
//!
//! `max_nodes` caps the drawn set: past it, the merge draws under the cut tightened by the fewest powers of 2 that fit
//! (`Cut::tighter`: a smaller `share_log2`, a doubled `share`, else a doubled `floor_bytes`), which only drops nodes and
//! keeps the set a tree.
//!
//! `measure: delta` is the Δ map's rule (specs/vm-mode.md §2.3): the same tests, against the change's totals instead
//! of the view's, and a node's children are drawn only where it changed enough to hold a cell below (`Cut::opens`).
//!
//! **Under a name filter** the levels restart at each match root, as the index reader draws a filtered view (`view.ts`
//! `rebasedThreshold`): a node strictly below a match root `r` is cut with `r = d − depth(r)` levels (`Cut::keep_from`,
//! `base` the root's depth), and is drawn only under its drawn root; the roots and their ancestors keep the folder's
//! (`base` the folder's depth; the two coincide where the folder is the root). Below a root a level's threshold is again
//! the first level's, lower than the root's own, so the set stays a tree only by the parent rule (a node is drawn only
//! under a drawn parent), which every caller applies. The window does the same: without a `depth`, a node may be as many
//! levels below its base as the plain window allows (`Cut::levels`), within twice that from the folder (`Cell::cut_for`).
//! A `depth` the request gives is a cap from the folder, as the index reader's `maxDepth` is.

use serde::{Deserialize, Serialize};

use crate::util::{err, Result};

/// The deepest window a request may ask for.
pub const MAX_DEPTH: u8 = 64;

/// The attenuation a request that names none gets: the share halves per level below the folder's children, as today's
/// Worker's does (`ATTEN_DEFAULT = 2`). Ryan's decision, 2026-11-14 (specs/vm-mode.md §10 item 1); `0` is the pure share.
pub const ATTEN_LOG2: u8 = 1;

fn atten_log2_default() -> u8 {
    ATTEN_LOG2
}

/// What a diff's cells are drawn by (specs/vm-mode.md §2.3).
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Measure {
    /// Each node by its larger side, against the view's larger total.
    #[default]
    Max,
    /// The Δ map: the folder's children against the folder's |Δ bytes|, deeper nodes against the map's total `G`, and
    /// only under a node that opens (`Cut::opens`).
    Delta,
}

impl Measure {
    fn is_max(&self) -> bool {
        *self == Measure::Max
    }
}

/// The rule as a request carries it.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct Cell {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub share_log2: Option<u8>,
    /// The exact share `num / den` (`[minArea, w · h]` from the site): `x · den ≥ T · num · 2^(atten_log2 · (r − 1))`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub share: Option<[u64; 2]>,
    /// Absent: `ATTEN_LOG2` (halving per level).
    #[serde(default = "atten_log2_default")]
    pub atten_log2: u8,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub depth: Option<u8>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub floor_bytes: Option<u64>,
    /// The bench's legacy form (`x · 10^6 ≥ min_ppm · T`), for checks against its oracle-checked answers.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub min_ppm: Option<u64>,
    /// The most nodes the view draws (the folder and `(other)`s not counted): past it, the cut tightens (`Cut::tighter`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_nodes: Option<u32>,
    /// What a diff's cells are drawn by: `max` (absent) or `delta`, the Δ map.
    #[serde(default, skip_serializing_if = "Measure::is_max")]
    pub measure: Measure,
}

impl Default for Cell {
    fn default() -> Self {
        Cell { share_log2: None, share: None, atten_log2: ATTEN_LOG2, depth: None, floor_bytes: None, min_ppm: None, max_nodes: None, measure: Measure::Max }
    }
}

/// The rule, resolved for one folder.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Cut {
    /// The folder's depth.
    pub dp: u8,
    /// The window: nodes at relative depths `1..=depth`.
    pub depth: u8,
    /// The most levels a node may be below its base (the folder, or under a name filter the match root above it): the
    /// window again where a search rebases (`Cell::cut_for`), else `depth`.
    pub levels: u8,
    pub share_log2: Option<u8>,
    /// The exact share `[num, den]` (`Cell::share`).
    pub share: Option<[u64; 2]>,
    pub atten_log2: u8,
    pub floor_bytes: u64,
    pub min_ppm: u64,
    /// Applied by the merge alone (a shard's nodes are a superset of any tighter cut's).
    pub max_nodes: Option<u32>,
    /// The Δ map's rule (`Measure::Delta`).
    pub delta: bool,
}

impl Cell {
    /// The window when the request doesn't give one: as deep as a node can pass under attenuation, else 8. A Δ map's
    /// thresholds are shares of its change, not of the view, so nothing bounds its window but the pack: `MAX_DEPTH`
    /// (`/v1/view` narrows it from its totals round, `delta::prepass`).
    pub fn default_depth(&self) -> u8 {
        match (self.measure, self.share_log2.or(self.share.map(share_bits)), self.atten_log2) {
            (Measure::Delta, _, _) => MAX_DEPTH,
            (_, Some(s), a) if a > 0 => (1 + s / a).min(MAX_DEPTH),
            _ => 8,
        }
    }

    /// The rule for a folder at depth `dp`, outside a name filter.
    pub fn cut(&self, dp: u8) -> Result<Cut> {
        self.cut_for(dp, false)
    }

    /// The rule for a folder at depth `dp`; `search`: under a name filter, whose match roots restart the levels (the
    /// module doc). Without a `depth`, a search's window is then twice the plain one from the folder (a drawn root is
    /// within the plain window, and its insides within as many levels again), each node within the plain one below its
    /// base (`Cut::levels`); a `depth` given is the window from the folder, as it is outside a search.
    pub fn cut_for(&self, dp: u8, search: bool) -> Result<Cut> {
        let plain = self.default_depth();
        let (depth, levels) = match self.depth {
            Some(d) => (d, d),
            None if search && self.measure == Measure::Max => (plain.saturating_mul(2).min(MAX_DEPTH), plain),
            None => (plain, plain),
        };
        if depth == 0 || depth > MAX_DEPTH {
            return err(format!("cell.depth {depth}: 1..={MAX_DEPTH}"));
        }
        if self.share_log2.is_some_and(|s| s > 63) || self.atten_log2 > 63 {
            return err("cell.share_log2 and cell.atten_log2 are at most 63");
        }
        if self.max_nodes == Some(0) {
            return err("cell.max_nodes is at least 1");
        }
        if self.share.is_some_and(|[n, d]| n == 0 || d == 0) {
            return err("cell.share [num, den]: both at least 1");
        }
        if self.share.is_some() && self.share_log2.is_some() {
            return err("cell.share and cell.share_log2: one or the other");
        }
        Ok(Cut {
            dp,
            depth,
            levels,
            share_log2: self.share_log2,
            share: self.share,
            atten_log2: self.atten_log2,
            floor_bytes: self.floor_bytes.unwrap_or(0),
            min_ppm: self.min_ppm.unwrap_or(0),
            max_nodes: self.max_nodes,
            delta: self.measure == Measure::Delta,
        })
    }

    /// This rule as cut `c` (its tightened form, `merge::Tree::capped`) draws: `c`'s share, floor and window.
    pub fn at(&self, c: &Cut) -> Cell {
        Cell { share_log2: c.share_log2, share: c.share, depth: Some(c.depth), floor_bytes: self.floor_bytes.map(|_| c.floor_bytes), ..*self }
    }
}

impl Cut {
    /// The bench's rule: `min_ppm` millionths of the total, a fixed window, no attenuation.
    pub fn ppm(dp: u8, depth: u8, min_ppm: u64) -> Cut {
        Cut { dp, depth, levels: depth, share_log2: None, share: None, atten_log2: 0, floor_bytes: 0, min_ppm, max_nodes: None, delta: false }
    }

    /// How many powers of 2 the cut can tighten by: its share up to the whole total, else its floor up to what a u64
    /// holds; `min_ppm` alone never tightens.
    pub fn slack(&self) -> u8 {
        match (self.share_log2, self.share) {
            (Some(s), _) => s,
            (None, Some(f)) => share_bits(f),
            (None, None) if self.floor_bytes > 0 => self.floor_bytes.leading_zeros() as u8,
            (None, None) => 0,
        }
    }

    /// The cut `k ≤ slack()` powers of 2 tighter: the share `2^-(share_log2 − k)` or `num · 2^k / den`, else the floor
    /// `floor_bytes · 2^k`. It draws a subset of this cut's nodes, still closed under parents (each test stays monotone).
    pub fn tighter(&self, k: u8) -> Cut {
        match (self.share_log2, self.share) {
            (Some(s), _) => Cut { share_log2: Some(s - k), ..*self },
            (None, Some([n, d])) => Cut { share: Some([n << k, d]), ..*self },
            (None, None) => Cut { floor_bytes: self.floor_bytes << k, ..*self },
        }
    }

    /// The deepest absolute depth drawn.
    pub fn maxd(&self) -> u8 {
        self.dp.saturating_add(self.depth)
    }

    /// Whether a nonempty node at absolute depth `d` with bytes `x` is drawn in a view whose total is `total`, its levels
    /// counted from the folder.
    #[inline]
    pub fn keep(&self, x: u64, d: u8, total: u64) -> bool {
        self.keep_from(x, d, self.dp, total)
    }

    /// `keep` with the levels counted from `base`: the depth of the match root strictly above the node under a name
    /// filter, else the folder's (`dp ≤ base < d`). Its parent's verdict is the caller's (the module doc).
    #[inline]
    pub fn keep_from(&self, x: u64, d: u8, base: u8, total: u64) -> bool {
        debug_assert!(base >= self.dp && (d <= self.dp || base < d));
        d > self.dp && d <= self.maxd() && d - base <= self.levels && self.passes_from(x, d, base, total)
    }

    /// Whether a node at depth `d` whose children count their levels from `cb` (itself when it is a match root, else its
    /// base) has its children in the window: where its `(other)` goes, and a pass reads its children.
    #[inline]
    pub fn kids_in(&self, d: u8, cb: u8) -> bool {
        d < self.maxd() && d + 1 - cb <= self.levels
    }

    /// Whether a directory at absolute depth `d` with these sides (`[bytes, objects]`) opens in a Δ map whose total is
    /// `g`: it changed, and its |Δ bytes| clears its children's level counted from `cb` (`passes_from`, whatever the
    /// window: a node at the window's deepest level opens with no children drawn). A plain view's or diff's drawn nodes
    /// always open.
    #[inline]
    pub fn opens(&self, a: [u64; 2], b: [u64; 2], d: u8, cb: u8, g: u64) -> bool {
        !self.delta || (a != b && self.passes_from(a[0].abs_diff(b[0]), d.saturating_add(1), cb, g))
    }

    /// `keep`'s test of `x` at depth `d` (below the folder) against `total`, whatever the window.
    #[inline]
    pub fn passes(&self, x: u64, d: u8, total: u64) -> bool {
        self.passes_from(x, d, self.dp, total)
    }

    /// `passes` with the levels counted from `base` (`keep_from`).
    #[inline]
    pub fn passes_from(&self, x: u64, d: u8, base: u8, total: u64) -> bool {
        let shift = self.atten_log2 as u32 * (d - base - 1) as u32;
        let x = x as u128;
        if let Some(s) = self.share_log2 {
            // T · 2^shift overflows u128 only past shift 63: then nothing nonzero passes (x · 2^s < 2^127).
            if shift > 63 {
                if total > 0 {
                    return false;
                }
            } else if x << s < (total as u128) << shift {
                return false;
            }
        }
        if let Some([n, d]) = self.share {
            // T · num · 2^shift past u128 is past x · den too (< 2^128): nothing passes then but a zero right side.
            let rhs = total as u128 * n as u128;
            if rhs != 0 && (shift >= 128 || rhs.leading_zeros() < shift || x * (d as u128) < rhs << shift) {
                return false;
            }
        }
        if self.floor_bytes > 0 && (shift > 63 || x < (self.floor_bytes as u128) << shift) {
            return false;
        }
        if self.min_ppm > 0 && x * 1_000_000 < self.min_ppm as u128 * total as u128 {
            return false;
        }
        true
    }

    /// The fewest bytes a node at depth `d` (within the window) needs to be drawn when the total is `total`: `keep(x,
    /// d, total)` holds exactly for `x ≥ min_bytes(d, total)` (`u64::MAX` + 1 saturates to `u64::MAX`: nothing passes).
    pub fn min_bytes(&self, d: u8, total: u64) -> u64 {
        let shift = self.atten_log2 as u32 * (d.saturating_sub(self.dp + 1)) as u32;
        let mut m: u128 = 0;
        if let Some(s) = self.share_log2 {
            if shift > 63 {
                if total > 0 {
                    return u64::MAX;
                }
            } else {
                let v = (total as u128) << shift;
                m = m.max((v + (1u128 << s) - 1) >> s);
            }
        }
        if let Some([n, d]) = self.share {
            let v = total as u128 * n as u128;
            if v != 0 {
                if shift >= 128 || v.leading_zeros() < shift {
                    return u64::MAX;
                }
                m = m.max((v << shift).div_ceil(d as u128));
            }
        }
        if self.floor_bytes > 0 {
            if shift > 63 {
                return u64::MAX;
            }
            m = m.max((self.floor_bytes as u128) << shift);
        }
        if self.min_ppm > 0 {
            m = m.max((self.min_ppm as u128 * total as u128).div_ceil(1_000_000));
        }
        m.min(u64::MAX as u128) as u64
    }

    /// Whether the rule can drop anything (a chunk tracks the running total only then).
    pub fn prunes(&self) -> bool {
        self.share_log2.is_some() || self.share.is_some() || self.floor_bytes > 0 || self.min_ppm > 0
    }
}

/// `⌊log2(den / num)⌋`: the powers of 2 an exact share `[num, den]` can double by before it is the whole total, and the
/// deepest level (under halving) a node can pass at.
fn share_bits([n, d]: [u64; 2]) -> u8 {
    match d / n.max(1) {
        0 => 0,
        q => (63 - q.leading_zeros()) as u8,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn share_and_atten() {
        // Folder at depth 1, share 2^-4, halving per level: depth 2 needs x ≥ T/16, depth 3 x ≥ T/8.
        let c = Cell { share: None, share_log2: Some(4), atten_log2: 1, depth: None, floor_bytes: None, min_ppm: None, max_nodes: None, measure: Measure::Max }.cut(1).unwrap();
        assert_eq!(c.depth, 5);
        assert_eq!(
            [(100, 2), (99, 2), (200, 3), (199, 3), (1600, 6), (1600, 7)].map(|(x, d)| c.keep(x, d, 1600)),
            [true, false, true, false, true, false]
        );
    }

    #[test]
    fn halving_is_the_default() {
        // A request naming only the share gets `ATTEN_LOG2` = 1: a phone's 2^-16 draws 17 levels.
        let c: Cell = serde_json::from_str(r#"{"share_log2": 16}"#).unwrap();
        assert_eq!(c, Cell { share: None, share_log2: Some(16), atten_log2: 1, depth: None, floor_bytes: None, min_ppm: None, max_nodes: None, measure: Measure::Max });
        assert_eq!(c, Cell { share_log2: Some(16), ..Cell::default() });
        assert_eq!(c.cut(0).unwrap().depth, 17);
        assert_eq!(serde_json::to_string(&c).unwrap(), r#"{"share_log2":16,"atten_log2":1}"#);
        // The pure share is asked for by name.
        let p: Cell = serde_json::from_str(r#"{"share_log2": 16, "atten_log2": 0}"#).unwrap();
        assert_eq!((p.atten_log2, p.cut(0).unwrap().depth), (0, 8));
    }

    #[test]
    fn floor_and_ppm() {
        let c = Cell { share: None, share_log2: None, atten_log2: 1, depth: Some(3), floor_bytes: Some(10), min_ppm: None, max_nodes: None, measure: Measure::Max }.cut(0).unwrap();
        assert_eq!([(10, 1), (9, 1), (20, 2), (19, 2), (40, 3), (1000, 4)].map(|(x, d)| c.keep(x, d, 0)), [true, false, true, false, true, false]);
        let p = Cut::ppm(0, 2, 500);
        assert_eq!([(500, 1), (499, 1), (500, 3)].map(|(x, d)| p.keep(x, d, 1_000_000)), [true, false, false]);
    }

    #[test]
    fn min_bytes_is_the_boundary() {
        let cells = [
            Cell { share: None, share_log2: Some(15), atten_log2: 1, depth: None, floor_bytes: None, min_ppm: None, max_nodes: None, measure: Measure::Max },
            Cell { share: None, share_log2: Some(3), atten_log2: 0, depth: Some(4), floor_bytes: Some(7), min_ppm: None, max_nodes: None, measure: Measure::Max },
            Cell { share: None, share_log2: None, atten_log2: 2, depth: Some(5), floor_bytes: Some(1000), min_ppm: None, max_nodes: None, measure: Measure::Max },
            Cell { share: None, share_log2: None, atten_log2: 0, depth: Some(3), floor_bytes: None, min_ppm: Some(500), max_nodes: None, measure: Measure::Max },
            Cell { share: Some([12, 6_553_600]), ..Cell::default() },
            Cell { share: Some([7, 1000]), atten_log2: 2, depth: Some(4), ..Cell::default() },
        ];
        let mut got = Vec::new();
        for (i, cell) in cells.iter().enumerate() {
            let c = cell.cut(2).unwrap();
            for d in 3..=c.maxd() {
                for t in [0u64, 1, 999, 123_456_789, 1 << 50] {
                    let m = c.min_bytes(d, t);
                    let ok = c.keep(m, d, t) && (m == 0 || !c.keep(m - 1, d, t));
                    if !ok {
                        got.push((i, d, t, m));
                    }
                }
            }
        }
        assert_eq!(got, vec![]);
    }

    #[test]
    fn exact_share_is_the_index_readers_rule() {
        // The site's `[minArea, w · h]`: 12 px² on a 2048×3200 canvas. The index reader draws a node at the folder's
        // children when its bytes are at least T · 12 / 6,553,600, doubling per level; `vmd` now does exactly that.
        let cell: Cell = serde_json::from_str(r#"{"share": [12, 6553600]}"#).unwrap();
        assert_eq!(cell, Cell { share: Some([12, 6_553_600]), ..Cell::default() });
        let c = cell.cut(0).unwrap();
        let t = 6_553_600 * 1000;
        assert_eq!(
            [(12_000, 1), (11_999, 1), (24_000, 2), (23_999, 2)].map(|(x, d)| c.keep(x, d, t)),
            [true, false, true, false]
        );
        // As deep as a node can pass: ⌊log2(6,553,600 / 12)⌋ = 19 halvings, so 20 levels; tightening doubles the share.
        assert_eq!((c.depth, c.slack(), c.tighter(3).share), (20, 19, Some([96, 6_553_600])));
        assert_eq!(serde_json::to_string(&cell).unwrap(), r#"{"share":[12,6553600],"atten_log2":1}"#);
        // One share form at a time, and neither side zero.
        assert_eq!(
            [r#"{"share": [12, 100], "share_log2": 3}"#, r#"{"share": [0, 100]}"#, r#"{"share": [1, 0]}"#]
                .map(|j| serde_json::from_str::<Cell>(j).unwrap().cut(0).is_err()),
            [true, true, true]
        );
        // A right side past u128 (a huge total, deep) draws nothing nonzero; a zero total draws everything.
        let deep = Cell { share: Some([u64::MAX, 1]), atten_log2: 63, depth: Some(3), ..Cell::default() }.cut(0).unwrap();
        assert_eq!([deep.keep(u64::MAX, 3, u64::MAX), deep.keep(1, 3, 0)], [false, true]);
    }

    #[test]
    fn delta_measure() {
        // Named in the request, echoed only when it's the Δ map's; its window defaults to all of them.
        let c: Cell = serde_json::from_str(r#"{"share_log2": 3, "measure": "delta"}"#).unwrap();
        assert_eq!(c, Cell { share_log2: Some(3), measure: Measure::Delta, ..Cell::default() });
        assert_eq!(serde_json::to_string(&c).unwrap(), r#"{"share_log2":3,"atten_log2":1,"measure":"delta"}"#);
        assert_eq!(serde_json::from_str::<Cell>(r#"{"share_log2": 3, "measure": "max"}"#).unwrap(), Cell { share_log2: Some(3), ..Cell::default() });
        assert_eq!((c.cut(0).unwrap().depth, c.cut(0).unwrap().delta, Cell { measure: Measure::Max, ..c }.cut(0).unwrap().delta), (MAX_DEPTH, true, false));
        // A directory opens when it changed and its |Δ| clears its children's level against `G` (650 · 2 / 2^3 at
        // depth 2 = 162.5 B), whatever the window; a plain cut's drawn nodes always open.
        let cut = Cell { depth: Some(1), ..c }.cut(0).unwrap();
        assert_eq!(
            [
                cut.opens([400, 4], [800, 7], 1, 0, 650),
                cut.opens([400, 4], [563, 7], 1, 0, 650),
                cut.opens([400, 4], [562, 7], 1, 0, 650),
                cut.opens([400, 4], [400, 4], 1, 0, 0),
                cut.opens([400, 4], [400, 5], 1, 0, 0),
                Cell { measure: Measure::Max, ..c }.cut(0).unwrap().opens([400, 4], [400, 4], 1, 0, 650),
            ],
            [true, true, false, false, true, true]
        );
    }

    #[test]
    fn rebased_under_a_search() {
        // A folder at depth 1, a share of 2^-4 halving per level, total 1600: from the folder, depth 3 needs 200 B and
        // depth 5 800 B; below a match root at depth 4, depth 5 is its first level (100 B) and depth 6 its second (200 B).
        let cell = Cell { share_log2: Some(4), ..Cell::default() };
        let c = cell.cut_for(1, true).unwrap();
        assert_eq!(
            [(200, 3, 1), (199, 3, 1), (800, 5, 1), (100, 5, 4), (99, 5, 4), (200, 6, 4), (199, 6, 4)].map(|(x, d, base)| c.keep_from(x, d, base, 1600)),
            [true, false, true, true, false, true, false]
        );
        // Every form restarts there: the exact share and the floor too.
        let share = Cell { share: Some([1, 16]), ..Cell::default() }.cut_for(1, true).unwrap();
        let floor = Cell { floor_bytes: Some(100), depth: Some(10), ..Cell::default() }.cut_for(1, true).unwrap();
        assert_eq!(
            [share.keep_from(100, 5, 4, 1600), share.keep_from(99, 5, 4, 1600), floor.keep_from(100, 5, 4, 0), floor.keep_from(99, 5, 4, 0), floor.keep_from(100, 5, 1, 0)],
            [true, false, true, false, false]
        );
        // The window: a search without a `depth` reaches twice the plain one (5 levels at 2^-4) from the folder, each
        // node at most 5 below its base; outside a search, and with a `depth` given, the plain window from the folder.
        let w = |c: Cut| (c.depth, c.levels, c.maxd());
        assert_eq!([w(c), w(cell.cut(1).unwrap()), w(Cell { depth: Some(3), ..cell }.cut_for(1, true).unwrap())], [(10, 5, 11), (5, 5, 6), (3, 3, 4)]);
        assert_eq!(
            [c.keep_from(1600, 7, 1, 1600), c.keep_from(1600, 7, 4, 1600), c.keep_from(1600, 10, 6, 1600), c.keep_from(1600, 11, 6, 1600), c.keep_from(1600, 12, 7, 1600)],
            [false, true, true, true, false]
        );
        // Whose children are in the window: the folder's level counts, or the root's for a root's.
        assert_eq!([c.kids_in(6, 1), c.kids_in(5, 1), c.kids_in(6, 6), c.kids_in(10, 6), c.kids_in(11, 7)], [false, true, true, true, false]);
    }

    #[test]
    fn deep_shift() {
        let c = Cell { share: None, share_log2: Some(63), atten_log2: 63, depth: Some(3), floor_bytes: None, min_ppm: None, max_nodes: None, measure: Measure::Max }.cut(0).unwrap();
        assert_eq!([c.keep(u64::MAX, 1, u64::MAX), c.keep(u64::MAX, 2, u64::MAX), c.keep(1, 3, 0)], [true, true, true]);
        assert!(!c.keep(u64::MAX, 3, 1));
    }
}
