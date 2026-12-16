"""Where a `pyrmts.runs` merge's time went: its `MergeStats` (rows in and out, batches, the most rows buffered, and wall
seconds reading the inputs, merging, and in the consumer between batches) summed over a merge's streams (its key ranges,
or a run's ranges per table) into one log line. Log text only: no output byte depends on it."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pyrmts.runs import MergeStats


def life(s: MergeStats) -> float:
    """A stream's wall seconds, from its first batch asked for to its exhaustion."""
    return s.read_s + s.merge_s + s.out_s


def total(stats: Iterable[MergeStats]) -> MergeStats:
    """`stats`' counts and seconds summed; `inputs` and `max_buffered_rows` their largest."""
    from pyrmts.runs import MergeStats

    t = MergeStats()
    for s in stats:
        t.inputs = max(t.inputs, s.inputs)
        t.batches_in += s.batches_in
        t.rows_in += s.rows_in
        t.rows_out += s.rows_out
        t.max_buffered_rows = max(t.max_buffered_rows, s.max_buffered_rows)
        t.read_s += s.read_s
        t.merge_s += s.merge_s
        t.out_s += s.out_s
    return t


def describe(stats: list[MergeStats]) -> str:
    """`stats` as one line: rows in and out, batches, the most rows buffered, then the seconds reading, merging and
    writing (the consumer's whole time between batches), summed over the streams (process-seconds when they ran in
    parallel), and rows in per stream-second; over several streams, also the slowest."""
    t = total(stats)
    s = life(t)
    rate = f"{t.rows_in / s:,.0f} rows/s a stream" if s else "no time"
    line = (f"{t.rows_in:,} rows in → {t.rows_out:,} out ({t.batches_in:,} batches from {t.inputs} inputs, at most "
            f"{t.max_buffered_rows:,} rows buffered); read {t.read_s:.1f}s, merge {t.merge_s:.1f}s, write {t.out_s:.1f}s ({rate})")
    if len(stats) > 1:
        slow = max(stats, key=life)
        line = f"{len(stats)} streams: {line}; slowest {life(slow):.1f}s ({slow.rows_in:,} rows in)"
    return line
