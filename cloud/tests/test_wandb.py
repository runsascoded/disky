"""Tests for multi-entity W&B mining, incremental refresh, and attribution signals."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import types
from pathlib import Path

import pandas as pd
import pytest
from click.testing import CliRunner

from disky_cloud.cli import main
from disky_cloud.identity import IdentityMap
from disky_cloud.wandb_mine import _row_of, mine_entities, mine_entity
from disky_cloud.wandb_signal import run_name_rows, writer_path_rows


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


def _install_fake_wandb(monkeypatch, store: dict[tuple[str, str], list[_FakeRun]], calls: list[tuple[str, str]] | None = None) -> None:
    """Install a minimal fake ``wandb`` module backed by ``{(entity, proj): [runs]}``."""
    mod = types.ModuleType("wandb")

    class _FakeApi:
        def __init__(self, timeout: int = 60):
            self.timeout = timeout

        def projects(self, entity: str):
            return [_FakeProject(proj) for (ent, proj) in store if ent == entity]

        def runs(self, path: str, filters: dict | None = None, per_page: int = 500):
            entity, proj = path.split("/", 1)
            if calls is not None:
                calls.append((entity, proj))
            return list(store.get((entity, proj), []))

    mod.Api = _FakeApi
    monkeypatch.setitem(sys.modules, "wandb", mod)


def test_row_of_includes_entity():
    run = _FakeRun("r1", "run-alpha", "gonzalobenegas")
    row = _row_of("gonzalobenegas", "marin", run)
    assert row["entity"] == "gonzalobenegas"
    assert row["project"] == "marin"
    assert row["run_id"] == "r1"


def test_mine_entities_preserves_same_project_and_run_id_across_entities(tmp_path: Path, monkeypatch):
    store = {
        ("marin-community", "marin"): [_FakeRun("abc123", "run-community", "alice")],
        ("gonzalobenegas", "marin"): [_FakeRun("abc123", "run-personal", "gonzalobenegas")],
    }
    _install_fake_wandb(monkeypatch, store)
    out = tmp_path / "wandb-runs.parquet"

    df = mine_entities(
        ["marin-community", "gonzalobenegas"],
        out,
        since="2026-01-01T00:00:00",
        until="2026-06-01T00:00:00",
    )

    assert set(zip(df["entity"], df["project"], df["run_id"])) == {
        ("marin-community", "marin", "abc123"),
        ("gonzalobenegas", "marin", "abc123"),
    }
    parts = sorted(p.name for p in (tmp_path / "wandb-runs-parts").glob("*.parquet"))
    assert len(parts) == 2
    assert any(name.startswith("marin-community__") for name in parts)
    assert any(name.startswith("gonzalobenegas__") for name in parts)


def test_mine_entity_deduplicates_same_entity_project_run_id(tmp_path: Path, monkeypatch):
    store = {
        ("ent", "marin"): [
            _FakeRun("dup1", "run-one", "alice"),
            _FakeRun("dup1", "run-one-dup", "alice"),
        ],
    }
    _install_fake_wandb(monkeypatch, store)
    out = tmp_path / "runs.parquet"

    df = mine_entity("ent", out, since="2026-01-01T00:00:00", until="2026-06-01T00:00:00")

    assert len(df) == 1
    assert df.loc[0, "entity"] == "ent"
    assert df.loc[0, "run_id"] == "dup1"


def test_mine_entity_skips_closed_window_part_only(tmp_path: Path, monkeypatch):
    calls: list[tuple[str, str]] = []
    store = {("ent", "marin"): [_FakeRun("r1", "old-run", "alice", created_at="2026-02-01T00:00:00")]}
    _install_fake_wandb(monkeypatch, store, calls=calls)
    out = tmp_path / "runs.parquet"

    # Closed window: part written after `hi` (2026-03-01) must be skipped on re-run.
    mine_entity("ent", out, since="2026-01-01T00:00:00", until="2026-03-01T00:00:00")
    assert len(calls) == 1
    closed_part = next((tmp_path / "runs-parts").glob("*.parquet"))
    closed_ts = dt.datetime(2026, 3, 2, tzinfo=dt.timezone.utc).timestamp()
    os.utime(closed_part, (closed_ts, closed_ts))

    calls.clear()
    mine_entity("ent", out, since="2026-01-01T00:00:00", until="2026-03-01T00:00:00")
    assert calls == []

    # Open/incomplete window: part written BEFORE `hi` must be re-mined so newly
    # created runs inside [lo, hi) are not hidden.
    open_ts = dt.datetime(2026, 2, 15, tzinfo=dt.timezone.utc).timestamp()
    os.utime(closed_part, (open_ts, open_ts))
    store[("ent", "marin")].append(_FakeRun("r2", "later-run", "alice", created_at="2026-02-20T00:00:00"))

    calls.clear()
    df = mine_entity("ent", out, since="2026-01-01T00:00:00", until="2026-03-01T00:00:00")
    assert len(calls) == 1
    assert set(df["run_id"]) == {"r1", "r2"}


def test_wandb_mine_cli_accepts_multiple_and_comma_separated_entities(tmp_path: Path, monkeypatch):
    seen: list[list[str]] = []

    def _fake_mine_entities(entities, out_path, project_filter=None, **kwargs):
        seen.append(list(entities))
        return pd.DataFrame()

    monkeypatch.setattr("disky_cloud.wandb_mine.mine_entities", _fake_mine_entities)
    runner = CliRunner()

    res1 = runner.invoke(
        main,
        ["wandb-mine", "-e", "marin-community", "-e", "gonzalobenegas", "-o", str(tmp_path / "a.parquet")],
    )
    assert res1.exit_code == 0, res1.output

    res2 = runner.invoke(
        main,
        ["wandb-mine", "-o", str(tmp_path / "b.parquet")],
        env={"WANDB_ENTITY": "marin-community, gonzalobenegas, marin-community"},
    )
    assert res2.exit_code == 0, res2.output

    assert seen == [
        ["marin-community", "gonzalobenegas"],
        ["marin-community", "gonzalobenegas"],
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
