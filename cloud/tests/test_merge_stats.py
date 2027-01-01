"""`merge_stats.describe`: a merge's `MergeStats` as the step log's line."""

import pyarrow as pa
from pyrmts.runs import MergeStats, merge_sorted

from disky_cloud.merge_stats import describe, total


def _st(rows_in: int, rows_out: int, read_s: float, merge_s: float, out_s: float, buffered: int) -> MergeStats:
    return MergeStats(inputs=3, batches_in=rows_in // 10, rows_in=rows_in, rows_out=rows_out, max_buffered_rows=buffered,
                      read_s=read_s, merge_s=merge_s, out_s=out_s)


def test_one_stream():
    assert describe([_st(4_000_000, 3_500_000, 2.0, 5.0, 1.0, 70_000)]) == (
        "4,000,000 rows in → 3,500,000 out (400,000 batches from 3 inputs, at most 70,000 rows buffered); "
        "read 2.0s, merge 5.0s, write 1.0s (500,000 rows/s a stream)"
    )


def test_streams_summed_and_the_slowest_named():
    a, b = _st(1_000, 900, 1.0, 2.0, 1.0, 300), _st(3_000, 2_000, 2.0, 3.0, 1.0, 500)
    assert total([a, b]) == MergeStats(inputs=3, batches_in=400, rows_in=4_000, rows_out=2_900, max_buffered_rows=500,
                                       read_s=3.0, merge_s=5.0, out_s=2.0)
    assert describe([a, b]) == (
        "2 streams: 4,000 rows in → 2,900 out (400 batches from 3 inputs, at most 500 rows buffered); "
        "read 3.0s, merge 5.0s, write 2.0s (400 rows/s a stream); slowest 6.0s (3,000 rows in)"
    )


def test_a_real_merge_fills_what_describe_reads():
    """The pinned pyrmts fills the counters `describe` reads (a pin without `stats=` raises a TypeError here)."""
    st = MergeStats()
    old = [pa.record_batch({"k": [1, 3], "v": [10, 30]})]
    new = [pa.record_batch({"k": [2, 3], "v": [20, 31]})]
    rows = pa.Table.from_batches(list(merge_sorted([old, new], ["k"], reduce="newest", stats=st)))
    assert (rows.to_pydict(), st.inputs, st.rows_in, st.rows_out) == ({"k": [1, 2, 3], "v": [10, 20, 31]}, 2, 4, 3)
