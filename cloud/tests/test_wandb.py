"""Tests for multi-entity W&B mining, incremental refresh, and attribution signals."""

from __future__ import annotations

import datetime as dt
import json
import sys
import types
from pathlib import Path

import pandas as pd
from click.testing import CliRunner

from disky_cloud.cli import main
from disky_cloud.identity import IdentityMap
from disky_cloud.wandb_mine import _row_of, mine_entities, root_windows, window_edges
from disky_cloud.wandb_signal import run_name_rows, writer_path_rows

UTC = dt.timezone.utc


def _at(*ymdh: int) -> dt.datetime:
    return dt.datetime(*ymdh, tzinfo=UTC)


class _FakeUser:
    def __init__(self, username: str, name: str | None = None):
        self.username = username
        self.name = name or username


class _FakeRun:
    def __init__(
        self,
        run_id: str,
        name: str,
        user: str,
        created_at: str = "2026-09-01T00:00:00",
        state: str = "finished",
        config: dict | None = None,
    ):
        self.id = run_id
        self.name = name
        self.user = _FakeUser(user)
        self.state = state
        self.created_at = created_at
        self.config = config or {}


class _FakeProject:
    def __init__(self, name: str):
        self.name = name


def _install_fake_wandb(
    monkeypatch,
    store: dict[tuple[str, str], list[_FakeRun]],
    calls: list[tuple[str, str, str, str]] | None = None,
) -> None:
    """A minimal fake ``wandb`` backed by ``{(entity, proj): [runs]}``, honoring
    the miner's ``createdAt`` window filter; ``calls`` records each
    ``(entity, proj, lo, hi)`` queried."""
    mod = types.ModuleType("wandb")

    class _FakeApi:
        def __init__(self, timeout: int = 60):
            self.timeout = timeout

        def projects(self, entity: str):
            return [_FakeProject(proj) for (ent, proj) in store if ent == entity]

        def runs(self, path: str, filters: dict, per_page: int = 500):
            entity, proj = path.split("/", 1)
            gte = filters["$and"][0]["createdAt"]["$gte"]
            lt = filters["$and"][1]["createdAt"]["$lt"]
            if calls is not None:
                calls.append((entity, proj, gte, lt))
            return [r for r in store.get((entity, proj), []) if gte <= r.created_at < lt]

    mod.Api = _FakeApi
    monkeypatch.setitem(sys.modules, "wandb", mod)


def _records(df: pd.DataFrame) -> list[tuple[str, str, str, str]]:
    return list(zip(df["entity"], df["project"], df["run_id"], df["name"]))


def _parts(out: Path) -> list[str]:
    root = out.parent / (out.stem + "-parts")
    return sorted(str(p.relative_to(root)) for p in root.rglob("*.parquet"))


def test_row_of_includes_entity():
    run = _FakeRun("r1", "run-alpha", "gonzalobenegas", config={"output_path": "gs://b/exp/run-alpha"})
    assert _row_of("gonzalobenegas", "marin", run) == {
        "entity": "gonzalobenegas",
        "project": "marin",
        "run_id": "r1",
        "name": "run-alpha",
        "user": "gonzalobenegas",
        "display_name": "gonzalobenegas",
        "state": "finished",
        "created_at": "2026-09-01T00:00:00",
        "gs_paths": '[["output_path", "gs://b/exp/run-alpha"]]',
    }


def test_root_windows_and_edges_need_no_end_date():
    assert root_windows(_at(2027, 1, 1)) == [("2019-01-01T00:00:00", "2030-03-20T00:00:00")]
    assert root_windows(_at(2031, 1, 1)) == [
        ("2019-01-01T00:00:00", "2030-03-20T00:00:00"),
        ("2030-03-20T00:00:00", "2041-06-06T00:00:00"),
    ]
    assert window_edges(2, _at(2027, 1, 1)) == [
        "2019-01-01T00:00:00",
        "2021-10-21T00:00:00",
        "2024-08-10T00:00:00",
        "2027-05-31T00:00:00",
        "2030-03-20T00:00:00",
    ]
    assert window_edges(1, _at(2031, 1, 1)) == [
        "2019-01-01T00:00:00",
        "2024-08-10T00:00:00",
        "2030-03-20T00:00:00",
        "2035-10-28T00:00:00",
        "2041-06-06T00:00:00",
    ]


def test_mine_entities_keeps_same_project_and_run_id_across_entities(tmp_path: Path, monkeypatch):
    store = {
        ("marin-community", "marin"): [_FakeRun("abc123", "run-community", "alice")],
        ("gonzalobenegas", "marin"): [_FakeRun("abc123", "run-personal", "gonzalobenegas")],
    }
    _install_fake_wandb(monkeypatch, store)
    out = tmp_path / "wandb-runs.parquet"

    df = mine_entities(["marin-community", "gonzalobenegas"], out, now=_at(2027, 1, 1))

    assert _records(df) == [
        ("marin-community", "marin", "abc123", "run-community"),
        ("gonzalobenegas", "marin", "abc123", "run-personal"),
    ]
    assert _records(pd.read_parquet(out)) == _records(df)
    assert _parts(out) == [
        "gonzalobenegas/marin__2019-01-01T00_00_00__2030-03-20T00_00_00.parquet",
        "marin-community/marin__2019-01-01T00_00_00__2030-03-20T00_00_00.parquet",
    ]


def test_mine_entities_deduplicates_same_entity_project_run_id(tmp_path: Path, monkeypatch):
    store = {("ent", "marin"): [_FakeRun("dup1", "run-one", "alice"), _FakeRun("dup1", "run-one-dup", "alice")]}
    _install_fake_wandb(monkeypatch, store)

    df = mine_entities(["ent"], tmp_path / "runs.parquet", now=_at(2027, 1, 1))

    assert _records(df) == [("ent", "marin", "dup1", "run-one")]


def test_window_is_re_mined_until_closed(tmp_path: Path, monkeypatch):
    calls: list[tuple[str, str, str, str]] = []
    store = {("ent", "marin"): [_FakeRun("r1", "old-run", "alice", created_at="2026-02-01T00:00:00")]}
    _install_fake_wandb(monkeypatch, store, calls=calls)
    out = tmp_path / "runs.parquet"
    window = ("ent", "marin", "2026-01-01T00:00:00", "2026-03-01T00:00:00")

    def mine(now: dt.datetime) -> list[str]:
        calls.clear()
        df = mine_entities(["ent"], out, since=window[2], until=window[3], now=now)
        return list(df["run_id"])

    # Open: mined before the window ended, so runs created since then appear.
    assert mine(_at(2026, 2, 15)) == ["r1"]
    assert calls == [window]
    store[("ent", "marin")].append(_FakeRun("r2", "later-run", "alice", created_at="2026-02-20T00:00:00"))
    assert mine(_at(2026, 2, 25)) == ["r1", "r2"]
    assert calls == [window]
    # Within the grace hour after the window's end: still open.
    assert mine(dt.datetime(2026, 3, 1, 0, 30, tzinfo=UTC)) == ["r1", "r2"]
    assert calls == [window]
    # Mined an hour past the end: closed, never asked again.
    assert mine(_at(2026, 3, 1, 1)) == ["r1", "r2"]
    assert calls == [window]
    assert mine(_at(2026, 3, 2)) == ["r1", "r2"]
    assert calls == []


def test_part_without_mine_time_is_re_mined(tmp_path: Path, monkeypatch):
    # A part copied in from elsewhere (or written before parts recorded their
    # mine time) can't vouch for its window, whatever its file time says.
    calls: list[tuple[str, str, str, str]] = []
    store = {("ent", "marin"): [_FakeRun("r1", "run", "alice", created_at="2026-02-01T00:00:00")]}
    _install_fake_wandb(monkeypatch, store, calls=calls)
    out = tmp_path / "runs.parquet"
    part = tmp_path / "runs-parts" / "ent" / "marin__2026-01-01T00_00_00__2026-03-01T00_00_00.parquet"
    part.parent.mkdir(parents=True)
    pd.DataFrame([{"entity": "ent", "project": "marin", "run_id": "stale", "name": "stale"}]).to_parquet(part, index=False)

    df = mine_entities(["ent"], out, since="2026-01-01T00:00:00", until="2026-03-01T00:00:00", now=_at(2027, 1, 1))

    assert calls == [("ent", "marin", "2026-01-01T00:00:00", "2026-03-01T00:00:00")]
    assert _records(df) == [("ent", "marin", "r1", "run")]


def test_oversized_window_bisects_and_drops_superseded_part(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("disky_cloud.wandb_mine.WINDOW_MAX_RUNS", 1)
    calls: list[tuple[str, str, str, str]] = []
    store = {("ent", "marin"): [_FakeRun("r1", "a", "alice", created_at="2026-01-10T00:00:00")]}
    _install_fake_wandb(monkeypatch, store, calls=calls)
    out = tmp_path / "runs.parquet"
    lo, mid, hi = "2026-01-01T00:00:00", "2026-01-30T12:00:00", "2026-03-01T00:00:00"

    mine_entities(["ent"], out, since=lo, until=hi, now=_at(2026, 2, 1))
    assert _parts(out) == ["ent/marin__2026-01-01T00_00_00__2026-03-01T00_00_00.parquet"]

    store[("ent", "marin")].append(_FakeRun("r2", "b", "alice", created_at="2026-02-20T00:00:00"))
    calls.clear()
    df = mine_entities(["ent"], out, since=lo, until=hi, now=_at(2026, 2, 25))

    assert calls == [("ent", "marin", lo, hi), ("ent", "marin", lo, mid), ("ent", "marin", mid, hi)]
    assert _parts(out) == [
        "ent/marin__2026-01-01T00_00_00__2026-01-30T12_00_00.parquet",
        "ent/marin__2026-01-30T12_00_00__2026-03-01T00_00_00.parquet",
    ]
    assert _records(df) == [("ent", "marin", "r1", "a"), ("ent", "marin", "r2", "b")]


def test_windows_not_yet_begun_are_not_queried(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("disky_cloud.wandb_mine.WINDOW_MAX_RUNS", 1)
    calls: list[tuple[str, str, str, str]] = []
    store = {("ent", "marin"): [
        _FakeRun("r1", "a", "alice", created_at="2020-01-01T00:00:00"),
        _FakeRun("r2", "b", "alice", created_at="2026-01-01T00:00:00"),
        _FakeRun("r3", "c", "alice", created_at="2026-03-01T00:00:00"),
    ]}
    _install_fake_wandb(monkeypatch, store, calls=calls)

    df = mine_entities(["ent"], tmp_path / "runs.parquet", now=_at(2026, 6, 1))

    assert calls == [
        ("ent", "marin", "2019-01-01T00:00:00", "2030-03-20T00:00:00"),
        ("ent", "marin", "2019-01-01T00:00:00", "2024-08-10T00:00:00"),
        ("ent", "marin", "2024-08-10T00:00:00", "2030-03-20T00:00:00"),
        ("ent", "marin", "2024-08-10T00:00:00", "2027-05-31T00:00:00"),
        ("ent", "marin", "2024-08-10T00:00:00", "2026-01-04T00:00:00"),
        ("ent", "marin", "2026-01-04T00:00:00", "2027-05-31T00:00:00"),
    ]
    assert _records(df) == [("ent", "marin", "r1", "a"), ("ent", "marin", "r2", "b"), ("ent", "marin", "r3", "c")]


def test_parts_from_before_entity_dirs_are_ignored(tmp_path: Path, monkeypatch):
    # Earlier mines wrote flat parts with no entity column; merged with the new
    # ones, every run would appear twice (entity NULL and entity set).
    store = {("marin-community", "marin"): [_FakeRun("r1", "run", "alice")]}
    _install_fake_wandb(monkeypatch, store)
    out = tmp_path / "runs.parquet"
    legacy = tmp_path / "runs-parts" / "marin__2019-01-01T00_00_00__2027-01-01T00_00_00.parquet"
    legacy.parent.mkdir(parents=True)
    pd.DataFrame([{"project": "marin", "run_id": "r1", "name": "run"}]).to_parquet(legacy, index=False)

    df = mine_entities(["marin-community"], out, now=_at(2027, 1, 1))

    assert _records(df) == [("marin-community", "marin", "r1", "run")]


def test_wandb_mine_cli_accepts_multiple_and_comma_separated_entities(tmp_path: Path, monkeypatch):
    seen: list[tuple[list[str], str | None, str | None]] = []

    def _fake_mine_entities(entities, out_path, project_filter=None, since=None, until=None, **kwargs):
        seen.append((list(entities), since, until))
        return pd.DataFrame()

    monkeypatch.setattr("disky_cloud.wandb_mine.mine_entities", _fake_mine_entities)
    runner = CliRunner()

    res1 = runner.invoke(main, ["wandb-mine", "-e", "marin-community", "-e", "gonzalobenegas", "-o", str(tmp_path / "a.parquet")])
    assert res1.exit_code == 0, res1.output
    res2 = runner.invoke(
        main,
        ["wandb-mine", "-o", str(tmp_path / "b.parquet"), "-s", "2019-01-01T00:00:00", "-u", "2024-08-10T00:00:00"],
        env={"WANDB_ENTITY": "marin-community, gonzalobenegas, marin-community"},
    )
    assert res2.exit_code == 0, res2.output
    res3 = runner.invoke(main, ["wandb-mine", "-e", "ent", "-s", "2019-01-01T00:00:00"])
    assert res3.exit_code == 2
    assert res3.output.rstrip().split("\n")[-1] == "Error: -s/--since and -u/--until go together"

    assert seen == [
        (["marin-community", "gonzalobenegas"], None, None),
        (["marin-community", "gonzalobenegas"], "2019-01-01T00:00:00", "2024-08-10T00:00:00"),
    ]


def test_run_name_rows_resolves_gonzalobenegas_and_drops_ambiguous():
    identities = IdentityMap(
        users=frozenset({"gonzalo-benegas", "alice"}),
        alias_to_user={"gonzalobenegas": "gonzalo-benegas"},
        prefix_owners=(),
    )
    runs = pd.DataFrame([
        {"entity": "gonzalobenegas", "project": "marin", "run_id": "1", "name": "dna-exp-alpha", "user": "gonzalobenegas"},
        {"entity": "marin-community", "project": "marin", "run_id": "2", "name": "shared-run-name", "user": "alice"},
        {"entity": "gonzalobenegas", "project": "marin", "run_id": "3", "name": "shared-run-name", "user": "gonzalobenegas"},
    ])
    run_dirs = pd.DataFrame([
        {"bucket": "marin-us-east5", "parent": "checkpoints", "leaf": "dna-exp-alpha"},
        {"bucket": "marin-us-east5", "parent": "checkpoints", "leaf": "shared-run-name"},
    ])

    rows = run_name_rows(runs, run_dirs, identities, asof=dt.date(2026, 9, 10))
    assert [(r.prefix, r.user, r.source) for r in rows] == [
        ("gs://marin-us-east5/checkpoints/dna-exp-alpha/", "gonzalo-benegas", "wandb-run"),
    ]


def test_writer_path_rows_drops_ambiguous_prefix_across_entities():
    identities = IdentityMap(
        users=frozenset({"gonzalo-benegas", "alice"}),
        alias_to_user={"gonzalobenegas": "gonzalo-benegas"},
        prefix_owners=(),
    )
    runs = pd.DataFrame([
        {
            "entity": "gonzalobenegas",
            "project": "marin",
            "run_id": "r1",
            "user": "gonzalobenegas",
            "gs_paths": json.dumps([["output_path", "gs://marin-us-east5/exp/shared"]]),
        },
        {
            "entity": "marin-community",
            "project": "marin",
            "run_id": "r1",
            "user": "alice",
            "gs_paths": json.dumps([["output_path", "gs://marin-us-east5/exp/shared"]]),
        },
    ])

    rows = writer_path_rows(runs, identities, asof=dt.date(2026, 9, 10))
    assert rows == []
