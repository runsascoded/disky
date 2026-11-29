//! The Δ map's first round (specs/vm-mode.md §2.3): what `/v1/view` runs before drawing a `measure: delta` cell.
//!
//! A Δ map's thresholds are shares of its change, which only a pass knows, and a pass can drop nothing without a lower
//! bound on them. The folder's |Δ bytes| is one (the map's total `G` is at least that, and the folder's children are
//! cut against exactly that), so a cheap totals round (every node dropped: `Floor::Totals`) comes first, and the draw
//! round's shards cut against it (`Floor::Total`). The merge then fixes `G` from the first level's drawn children and
//! cuts below against it. The totals also bound the window, when the request names none: no node is larger than the
//! view's larger side, so no level whose threshold is past that can draw anything.

use std::sync::atomic::AtomicU64;

use crate::cell::{Cell, Measure, MAX_DEPTH};
use crate::query::Query;
use crate::shard::Floor;
use crate::slim::SlimIndex;
use crate::slim_scan::{compile, shard_pass, Touched};
use crate::util::Result;

/// The view's totals (`[bytes a, objects a, bytes b, objects b]`), the folder's depth and what the round read, over
/// `shards` shards: logical ones of `parts[0]`, or one per physical part.
pub fn totals(parts: &[SlimIndex], shards: usize, q: &Query, pool: &rayon::ThreadPool, threads: usize) -> Result<([u64; 4], u8, Touched)> {
    let (ga, gb) = (AtomicU64::new(0), AtomicU64::new(0));
    let (mut t, mut dp, mut touched) = ([0u64; 4], 0, Touched::default());
    let mut shared = None;
    for i in 0..shards {
        let (ix, range) = if parts.len() > 1 {
            (&parts[i], (0, parts[i].n_o()))
        } else {
            let n = parts[0].n_o();
            (&parts[0], (n * i / shards, n * (i + 1) / shards))
        };
        if parts.len() > 1 || shared.is_none() {
            shared = Some(pool.install(|| compile(ix, q, threads))?);
        }
        let c = shared.as_ref().unwrap();
        dp = c.dp;
        let (a, read, _) = shard_pass(ix, c, range, Floor::Totals, pool, &ga, &gb)?;
        touched.add(&read);
        for (k, x) in a.total.iter().enumerate() {
            t[k] += x;
        }
    }
    Ok((t, dp, touched))
}

/// The deepest window a Δ map at folder depth `dp` can draw in, with a first-level total `lo` and the view's larger side
/// `tmax`: the last level whose threshold (`Cut::min_bytes`) is at most `tmax`, at least 1.
pub fn window(cell: &Cell, dp: u8, lo: u64, tmax: u64) -> Result<u8> {
    let cut = Cell { depth: Some(MAX_DEPTH), ..*cell }.cut(dp)?;
    Ok((1..=MAX_DEPTH).take_while(|&r| cut.min_bytes(dp.saturating_add(r), lo) <= tmax).last().unwrap_or(1))
}

/// A `measure: delta` view's first round: its totals, then how its draw round cuts (`None`: not a Δ map). An unchanged
/// folder draws nothing, so its draw round is another totals round; else the shards cut against the folder's |Δ bytes|,
/// and a request without a window gets the deepest that can draw (`window`).
pub fn prepass(parts: &[SlimIndex], shards: usize, q: &mut Query, pool: &rayon::ThreadPool, threads: usize) -> Result<Option<(Floor, Touched)>> {
    let Some(cell) = q.cell.filter(|c| c.measure == Measure::Delta) else { return Ok(None) };
    let (t, dp, touched) = totals(parts, shards, q, pool, threads)?;
    if [t[0], t[1]] == [t[2], t[3]] {
        return Ok(Some((Floor::Totals, touched)));
    }
    let lo = t[0].abs_diff(t[2]);
    if cell.depth.is_none() {
        q.cell = Some(Cell { depth: Some(window(&cell, dp, lo, t[0].max(t[2]))?), ..cell });
    }
    Ok(Some((Floor::Total(lo), touched)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn windows() {
        // A share of 2^-4, halving per level, folder at depth 1: level r needs ⌈lo · 2^(r−1) / 16⌉. With lo = 100 and
        // the larger side 1000: 7, 13, 25, 50, 100, 200, 400, 800 fit, 1600 doesn't (r = 9). No change bounds nothing.
        let share = Cell { share_log2: Some(4), measure: Measure::Delta, ..Cell::default() };
        assert_eq!(
            [window(&share, 1, 100, 1000), window(&share, 1, 100, 799), window(&share, 1, 0, 1000), window(&share, 1, 1600, 100)].map(|w| w.unwrap()),
            [8, 7, MAX_DEPTH, 1]
        );
        // A floor alone: 10 B doubling per level, whatever `lo`.
        let floor = Cell { floor_bytes: Some(10), measure: Measure::Delta, ..Cell::default() };
        assert_eq!([window(&floor, 0, 0, 80), window(&floor, 0, 1 << 40, 79), window(&floor, 0, 0, 9)].map(|w| w.unwrap()), [4, 3, 1]);
    }
}
