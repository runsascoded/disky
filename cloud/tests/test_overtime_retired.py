"""A retired scan remains usable by the over-time grouper through the interval store."""
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from disky_cloud import overtime as ot
from test_interval_generation import ON, SCANS, _build, world  # noqa: F401


def test_retired_inputs_produce_identical_over_time_groups(world, tmp_path: Path) -> None:  # noqa: F811
    store, work = tmp_path / "store", tmp_path / "work"
    _build(world, store, work / "build", ON, len(SCANS) - 1)
    dates = [SCANS[0], SCANS[3], SCANS[-1]]
    originals = [(date, str(world / ON.format(id=date))) for date in dates]
    retired = [(date, str(tmp_path / "retired" / date / "path-index.parquet")) for date in dates]
    # one live scan between two retired ones: the live one is read in place, the retired two rebuilt in one read
    mixed = [retired[0], originals[1], retired[2]]
    sources = ot.group_sources(mixed, work, interval_store=str(store), mem="512MB", threads=1)
    assert sources == [
        (dates[0], str(work / "reconstructed" / dates[0] / "path-index.parquet")),
        originals[1],
        (dates[2], str(work / "reconstructed" / dates[2] / "path-index.parquet")),
    ]
    reconstructed = ot.group_sources(retired, work, interval_store=str(store), mem="512MB", threads=1)
    ref = ot.write_over_time_index(originals, tmp_path / "reference", mem="512MB", threads=1)
    for name, pairs in (("actual", reconstructed), ("mixed", sources)):
        actual = ot.write_over_time_index(pairs, tmp_path / name, mem="512MB", threads=1)
        assert pq.read_table(actual["file"]).to_pylist() == pq.read_table(ref["file"]).to_pylist()
        assert Path(actual["scans_file"]).read_bytes() == Path(ref["scans_file"]).read_bytes()


def test_live_inputs_are_read_in_place(world, tmp_path: Path) -> None:  # noqa: F811
    pairs = [(date, str(world / ON.format(id=date))) for date in SCANS[:2]]
    assert ot.group_sources(pairs, tmp_path, interval_store=None, mem="512MB", threads=1) == pairs


def test_missing_secondary_input_cannot_read_the_primary_interval_store(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError) as failure:
        ot.group_sources([("2026-10-01", "missing/index.parquet")], tmp_path,
                         interval_store=None, mem="512MB", threads=1)
    assert str(failure.value) == "missing/index.parquet: per-scan index is unavailable and no interval-store source is configured"
