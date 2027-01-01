"""Plan-driven deletion engine: plan model, manifest builder, executor."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from disky_cloud.sweep import (
    Plan,
    SweepError,
    build_manifest,
    eligible,
    execute_plan,
    load_plan,
    normalize_prefix,
    prefix_free,
    purge_run,
    undo_run,
)

BUCKET = "marin-us-east-02a"


def test_normalize_prefix() -> None:
    assert normalize_prefix(f"s3://{BUCKET}/marin/ckpt/", BUCKET) == "marin/ckpt/"
    assert normalize_prefix(f"s3://{BUCKET}/marin/ckpt", BUCKET) == "marin/ckpt/"
    assert normalize_prefix("marin/ckpt", BUCKET) == "marin/ckpt/"
    assert normalize_prefix("/marin/ckpt/", BUCKET) == "marin/ckpt/"


def test_plan_validate_rejects_bad() -> None:
    with pytest.raises(SweepError):
        Plan(name="empty", bucket=BUCKET, sweep=[]).validate()
    with pytest.raises(SweepError):
        Plan(name="no-slash", bucket=BUCKET, sweep=["marin/ckpt"]).validate()  # normalize adds slash; raw lacks it
    with pytest.raises(SweepError):
        Plan(name="dotdot", bucket=BUCKET, sweep=["../etc/"]).validate()


def test_load_plan_normalizes(tmp_path: Path) -> None:
    p = tmp_path / "plan.json"
    p.write_text(json.dumps({
        "plan_id": 7,
        "name": "old ckpts",
        "bucket": BUCKET,
        "sweep": [f"s3://{BUCKET}/marin/ckpt/", "marin/scratch"],
        "as_of": {"marin/ckpt/": "2026-10-06T0600"},
    }))
    plan = load_plan(p)
    assert plan == Plan(
        name="old ckpts",
        bucket=BUCKET,
        sweep=["marin/ckpt/", "marin/scratch/"],
        plan_id=7,
        as_of={"marin/ckpt/": "2026-10-06T0600"},
    )


def _write_l2(path: Path, rows: list[tuple[str, int, int, str]]) -> None:
    """Write a minimal layer-2 parquet: (path, size, mtime, kind)."""
    tbl = pa.table({
        "path": [r[0] for r in rows],
        "size": pa.array([r[1] for r in rows], pa.int64()),
        "mtime": pa.array([r[2] for r in rows], pa.int64()),
        "kind": [r[3] for r in rows],
        "version": [f'"{r[0]}"' if r[3] == "file" else None for r in rows],
    })
    pq.write_table(tbl, path)


def _read_manifest(path: Path) -> list[tuple]:
    return duckdb.connect().execute(
        f"SELECT name, size_bytes, mtime, dir FROM read_parquet('{path}') ORDER BY name"
    ).fetchall()


def test_build_manifest_covers_staged_prefixes(tmp_path: Path) -> None:
    l2 = tmp_path / "l2.parquet"
    _write_l2(l2, [
        (".", 999, 0, "dir"),                     # bucket root — excluded (not a file)
        ("marin/ckpt", 500, 0, "dir"),            # dir row — excluded
        ("marin/ckpt/a", 100, 111, "file"),       # swept
        ("marin/ckpt/sub/d", 200, 222, "file"),   # swept (deeper under the sweep prefix)
        ("marin/other/c", 800, 444, "file"),      # not under any sweep prefix
    ])
    plan = Plan(name="p", bucket=BUCKET, sweep=["marin/ckpt/"], plan_id=3)
    out = tmp_path / "run"
    summary = build_manifest(str(l2), plan, str(out))

    assert _read_manifest(out / "manifest" / f"{BUCKET}.parquet") == [
        ("marin/ckpt/a", 100, 111, "marin/ckpt/"),
        ("marin/ckpt/sub/d", 200, 222, "marin/ckpt/sub/"),
    ]
    assert summary == {
        "plan_id": 3,
        "name": "p",
        "bucket": BUCKET,
        "sweep": ["marin/ckpt/"],
        "as_of": {},
        "objects": 2,
        "bytes": 300,
        "skipped_after_as_of": {"objects": 0, "bytes": 0, "new_objects": 0, "changed_objects": 0},
        "manifest": str(out / "manifest" / f"{BUCKET}.parquet"),
    }
    assert json.loads((out / "plan-summary.json").read_text()) == summary


def test_build_manifest_holds_back_what_changed_after_as_of(tmp_path: Path) -> None:
    # `marin/ckpt/` staged as of 2026-10-06; `marin/tmp/` as of the pinned scan.
    now, then = tmp_path / "now.parquet", tmp_path / "then.parquet"
    _write_l2(now, [
        ("marin/ckpt/a", 100, 111, "file"),       # same mtime then → swept
        ("marin/ckpt/b", 200, 999, "file"),       # rewritten since (mtime 222 then) → held back
        ("marin/ckpt/new", 400, 999, "file"),     # absent then → held back
        ("marin/tmp/new", 800, 999, "file"),      # as of the pinned scan → swept
    ])
    _write_l2(then, [
        ("marin/ckpt/a", 100, 111, "file"),
        ("marin/ckpt/b", 200, 222, "file"),
        ("marin/ckpt/gone", 1600, 333, "file"),
    ])
    plan = Plan(name="p", bucket=BUCKET, sweep=["marin/ckpt/", "marin/tmp/"], plan_id=3,
                as_of={"marin/ckpt/": "2026-10-06", "marin/tmp/": "2026-10-07"})
    out = tmp_path / "run"
    summary = build_manifest(str(now), plan, str(out), date="2026-10-07", l2_for={"2026-10-06": str(then)}.__getitem__)
    assert _read_manifest(out / "manifest" / f"{BUCKET}.parquet") == [
        ("marin/ckpt/a", 100, 111, "marin/ckpt/"),
        ("marin/tmp/new", 800, 999, "marin/tmp/"),
    ]
    assert {k: summary[k] for k in ("as_of", "objects", "bytes", "skipped_after_as_of")} == {
        "as_of": {"marin/ckpt/": "2026-10-06"},
        "objects": 2,
        "bytes": 900,
        "skipped_after_as_of": {"objects": 2, "bytes": 600, "new_objects": 1, "changed_objects": 1},
    }


def test_build_manifest_as_of_needs_its_layer2(tmp_path: Path) -> None:
    l2 = tmp_path / "l2.parquet"
    _write_l2(l2, [("marin/ckpt/a", 100, 111, "file")])
    plan = Plan(name="p", bucket=BUCKET, sweep=["marin/ckpt/"], as_of={"marin/ckpt/": "2026-10-06"})
    with pytest.raises(SweepError) as e:
        build_manifest(str(l2), plan, str(tmp_path / "run"), date="2026-10-07")
    assert str(e.value) == "plan items staged as of other scans (2026-10-06) need their layer-2s"


def test_prefix_free_and_eligible() -> None:
    assert prefix_free(["a/b/", "a/", "c/"]) == ["a/", "c/"]
    assert eligible("a/b/x", ["a/"]) is True
    assert eligible("a/y", ["a/", "c/"]) is True
    assert eligible("z/q", ["a/"]) is False  # no sweep match


class _FakeStore:
    """A minimal in-memory S3 for the executor: versioning, paginated list, batch delete."""

    def __init__(self, objects: dict[str, tuple[int, int]], versioning: str | None = "Enabled",
                 page: int = 2, fail_keys: set[str] | None = None, raced: set[str] | None = None,
                 fail_requests: bool = False, slow: dict[str, int] | None = None) -> None:
        # objects: key -> (size, mtime_epoch); `raced`: keys rewritten between the listing and the delete
        self.objects = dict(objects)
        self._versioning = versioning
        self._page = page
        self._fail = fail_keys or set()
        self._raced = raced or set()
        self._fail_requests = fail_requests
        # `slow`: key -> how many delete attempts the store refuses with `SlowDown` (inside a 200 reply) before taking it
        self._slow = dict(slow or {})
        self.delete_calls = 0
        self.batches: list[list[str]] = []

    def get_bucket_versioning(self, Bucket: str) -> dict:  # noqa: N803
        return {"Status": self._versioning} if self._versioning else {}

    def get_bucket_lifecycle_configuration(self, Bucket: str) -> dict:  # noqa: N803
        from botocore.exceptions import ClientError

        raise ClientError({"Error": {"Code": "NoSuchLifecycleConfiguration", "Message": "none"}}, "GetBucketLifecycleConfiguration")

    def list_objects_v2(self, Bucket: str, Prefix: str = "", ContinuationToken: str | None = None) -> dict:  # noqa: N803
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken) if ContinuationToken else 0
        chunk = keys[start:start + self._page]
        contents = [
            {"Key": k, "Size": self.objects[k][0],
             "ETag": f'"{k}"',
             "LastModified": dt.datetime.fromtimestamp(self.objects[k][1], tz=dt.timezone.utc)}
            for k in chunk
        ]
        nxt = start + self._page
        truncated = nxt < len(keys)
        return {"Contents": contents, "IsTruncated": truncated,
                **({"NextContinuationToken": str(nxt)} if truncated else {})}

    def delete_objects(self, Bucket: str, Delete: dict) -> dict:  # noqa: N803
        from botocore.exceptions import ClientError

        self.delete_calls += 1
        self.batches.append([o["Key"] for o in Delete["Objects"]])
        if self._fail_requests:
            raise ClientError({"Error": {"Code": "InternalError"}}, "DeleteObjects")
        deleted, errors = [], []
        for o in Delete["Objects"]:
            k = o["Key"]
            if self._slow.get(k, 0) > 0:
                self._slow[k] -= 1
                errors.append({"Key": k, "Code": "SlowDown"})
            elif k in self._fail:
                errors.append({"Key": k, "Code": "AccessDenied"})
            elif k in self._raced or o["ETag"] != f'"{k}"':
                errors.append({"Key": k, "Code": "PreconditionFailed"})
            else:
                self.objects.pop(k, None)
                deleted.append({"Key": k})
        return {"Deleted": deleted, "Errors": errors}


def _run_with_manifest(tmp_path: Path) -> Path:
    """Build a run dir whose manifest = {a:(100,111), sub/d:(200,222), gone:(300,333)}."""
    l2 = tmp_path / "l2.parquet"
    _write_l2(l2, [
        ("marin/ckpt/a", 100, 111, "file"),
        ("marin/ckpt/sub/d", 200, 222, "file"),
        ("marin/ckpt/gone", 300, 333, "file"),
        ("marin/other/c", 400, 444, "file"),  # outside the plan — not in manifest
    ])
    plan = Plan(name="p", bucket=BUCKET, sweep=["marin/ckpt/"], plan_id=3)
    out = tmp_path / "run"
    build_manifest(str(l2), plan, str(out))
    return out


# Live store: a matches; sub/d overwritten (mtime drift); gone is absent;
# other/c live but outside the plan (ignored); new live + eligible → drift.
_LIVE = {
    "marin/ckpt/a": (100, 111),
    "marin/ckpt/sub/d": (200, 999),
    "marin/other/c": (400, 444),
    "marin/ckpt/new": (50, 555),
}
_COUNTS = {"deleted_objects": 1, "deleted_bytes": 100, "skipped_gone": 1,
           "skipped_overwritten": 1, "drift_new": 1, "delete_failed": 0}


def test_execute_dry_run_decides_without_deleting(tmp_path: Path) -> None:
    run = _run_with_manifest(tmp_path)
    store = _FakeStore(_LIVE, versioning=None)  # dry run needs no versioning
    s = execute_plan(str(run), for_real=False, client=store)

    assert {k: s[k] for k in _COUNTS} == _COUNTS
    assert s["mode"] == "dry"
    assert store.delete_calls == 0 and "marin/ckpt/a" in store.objects  # nothing deleted
    # decision log: exact (name, decision) set
    log = duckdb.connect().execute(
        f"SELECT name, decision FROM read_parquet('{run}/would-delete/{BUCKET}/part-00000.parquet') ORDER BY name"
    ).fetchall()
    assert log == [
        ("marin/ckpt/a", "delete"),
        ("marin/ckpt/gone", "skipped_gone"),
        ("marin/ckpt/sub/d", "skipped_overwritten"),
    ]


def test_execute_for_real_deletes_matched(tmp_path: Path) -> None:
    run = _run_with_manifest(tmp_path)
    store = _FakeStore(_LIVE, versioning="Enabled")
    s = execute_plan(str(run), for_real=True, client=store)

    assert {k: s[k] for k in _COUNTS} == _COUNTS
    assert s["mode"] == "real"
    assert "marin/ckpt/a" not in store.objects  # the one matched key is gone
    assert set(store.objects) == {"marin/ckpt/sub/d", "marin/other/c", "marin/ckpt/new"}
    assert s["bands"] == [{"prefix": "marin/ckpt/", "bytes": 100, "objects": 1,
                           "gone": 1, "overwritten": 1, "drift_new": 1}]


@pytest.mark.parametrize("for_real,mode", [(True, "deleted"), (False, "would-delete")])
def test_execute_writes_final_progress(tmp_path: Path, for_real: bool, mode: str) -> None:
    """`progress/<bucket>.json` ends as gcs's executor's snapshot of the same decisions, `done`."""
    run = _run_with_manifest(tmp_path)
    execute_plan(str(run), for_real=for_real, client=_FakeStore(_LIVE, versioning="Enabled"))
    snap = json.loads((run / "progress" / f"{BUCKET}.json").read_text())
    assert dt.datetime.fromisoformat(snap.pop("started")) <= dt.datetime.fromisoformat(snap.pop("updated"))
    assert snap == {
        "bucket": BUCKET, "mode": mode, "roots": 1, "roots_done": 1,
        "decisions": {"skipped_gone": 1, "skipped_overwritten": 1, "delete": 1},
        "delete_bytes": 100, "done": True,
    }


@pytest.mark.parametrize("versioning", ["Enabled", "Suspended", None])
def test_execute_for_real_needs_no_versioning(
    tmp_path: Path,
    versioning: str | None,
) -> None:
    run = _run_with_manifest(tmp_path)
    store = _FakeStore(_LIVE, versioning=versioning)
    s = execute_plan(str(run), for_real=True, client=store)
    assert {k: s[k] for k in _COUNTS} == _COUNTS
    assert s["versioning_guard"] is False
    assert store.delete_calls == 1
    assert store.objects == {k: v for k, v in _LIVE.items() if k != "marin/ckpt/a"}
    assert json.loads((run / "deleted-summary.json").read_text()) == s


def test_execute_records_delete_failure(tmp_path: Path) -> None:
    run = _run_with_manifest(tmp_path)
    store = _FakeStore(_LIVE, versioning="Enabled", fail_keys={"marin/ckpt/a"})
    s = execute_plan(str(run), for_real=True, client=store)
    assert (s["deleted_objects"], s["delete_failed"]) == (0, 1)
    assert store.objects == _LIVE
    assert duckdb.connect().execute(
        f"SELECT name, decision FROM read_parquet('{s['log_dir']}/part-00000.parquet') ORDER BY name"
    ).fetchall() == [
        ("marin/ckpt/a", "delete_failed"),
        ("marin/ckpt/gone", "skipped_gone"),
        ("marin/ckpt/sub/d", "skipped_overwritten"),
    ]


def test_execute_deletes_in_batches_with_each_reviewed_etag(tmp_path: Path, monkeypatch) -> None:
    """`DELETE_BATCH` keys a call; a key rewritten after the listing is refused on its ETag and left, as overwritten."""
    monkeypatch.setattr("disky_cloud.sweep.DELETE_BATCH", 2)
    l2 = tmp_path / "l2.parquet"
    _write_l2(l2, [(f"marin/ckpt/k{i}", 10, 111, "file") for i in range(5)])
    run = tmp_path / "run"
    build_manifest(str(l2), Plan(name="p", bucket=BUCKET, sweep=["marin/ckpt/"], plan_id=3), str(run))
    store = _FakeStore({f"marin/ckpt/k{i}": (10, 111) for i in range(5)}, raced={"marin/ckpt/k3"})
    s = execute_plan(str(run), for_real=True, client=store)
    assert sorted(store.batches) == [["marin/ckpt/k0", "marin/ckpt/k1"], ["marin/ckpt/k2", "marin/ckpt/k3"], ["marin/ckpt/k4"]]
    assert store.objects == {"marin/ckpt/k3": (10, 111)}
    assert (s["deleted_objects"], s["deleted_bytes"], s["skipped_overwritten"], s["delete_failed"]) == (4, 40, 1, 0)
    assert duckdb.connect().execute(
        f"SELECT name, decision FROM read_parquet('{s['log_dir']}/part-00000.parquet') ORDER BY name"
    ).fetchall() == [(f"marin/ckpt/k{i}", "skipped_overwritten" if i == 3 else "delete") for i in range(5)]


def test_a_throttled_item_is_sent_again_alone_until_taken_or_out_of_tries(tmp_path: Path, monkeypatch) -> None:
    """An item a `DeleteObjects` reply refuses with `SlowDown` (in a 200 reply, no exception) is sent again with only
    the other refused ones, its ETag still on it, up to `ITEM_RETRIES` more times; past that it is `delete_failed`."""
    monkeypatch.setattr("disky_cloud.sweep.ITEM_BACKOFF_S", 0)
    l2 = tmp_path / "l2.parquet"
    _write_l2(l2, [(f"marin/ckpt/k{i}", 10, 111, "file") for i in range(3)])
    run = tmp_path / "run"
    build_manifest(str(l2), Plan(name="p", bucket=BUCKET, sweep=["marin/ckpt/"], plan_id=3), str(run))
    store = _FakeStore({f"marin/ckpt/k{i}": (10, 111) for i in range(3)}, slow={"marin/ckpt/k1": 2, "marin/ckpt/k2": 9})
    s = execute_plan(str(run), for_real=True, client=store)
    assert store.batches == [["marin/ckpt/k0", "marin/ckpt/k1", "marin/ckpt/k2"], ["marin/ckpt/k1", "marin/ckpt/k2"],
                             ["marin/ckpt/k1", "marin/ckpt/k2"], ["marin/ckpt/k2"]]
    assert (store.objects, s["deleted_objects"], s["delete_failed"]) == ({"marin/ckpt/k2": (10, 111)}, 2, 1)


def test_execute_counts_a_failed_batch_call_as_failed(tmp_path: Path) -> None:
    run = _run_with_manifest(tmp_path)
    store = _FakeStore(_LIVE, fail_requests=True)
    s = execute_plan(str(run), for_real=True, client=store)
    assert (s["deleted_objects"], s["delete_failed"], store.delete_calls) == (0, 1, 1)
    assert store.objects == _LIVE


@pytest.mark.parametrize("has_preservation_sidecar", [True, False])
def test_preserved_keys_keep_their_review_reason(
    tmp_path: Path,
    has_preservation_sidecar: bool,
) -> None:
    then, now = tmp_path / "then.parquet", tmp_path / "now.parquet"
    _write_l2(then, [("p/unchanged", 7, 100, "file"), ("p/changed", 7, 100, "file")])
    _write_l2(now, [("p/unchanged", 7, 100, "file"), ("p/changed", 7, 200, "file"), ("p/new", 7, 200, "file")])
    out = tmp_path / "run"
    build_manifest(
        str(now), Plan(name="p", bucket=BUCKET, sweep=["p/"], as_of={"p/": "then"}),
        str(out), date="now", l2_for=lambda _: str(then),
    )
    sidecar = out / "manifest" / f"{BUCKET}-preserved.parquet"
    assert pq.read_table(sidecar).to_pylist() == [
        {"name": "p/changed", "reason": "changed_since_review"},
        {"name": "p/new", "reason": "new_since_review"},
    ]
    if not has_preservation_sidecar:
        sidecar.unlink()
    store = _FakeStore({"p/unchanged": (7, 100), "p/changed": (7, 200), "p/new": (7, 200), "p/after": (7, 300)})
    result = execute_plan(str(out), for_real=True, client=store)
    assert result["preserved_breakdown"] == (
        {"new_since_review": 1, "changed_since_review": 1, "new_since_scan": 1, "unclassified": 0}
        if has_preservation_sidecar else
        {"new_since_review": 0, "changed_since_review": 0, "new_since_scan": 0, "unclassified": 3}
    )
    assert (result["deleted_objects"], result["drift_new"], result["delete_failed"]) == (1, 3, 0)
    assert store.objects == {"p/changed": (7, 200), "p/new": (7, 200), "p/after": (7, 300)}


class _FakeVersionedStore:
    """Versioned in-memory S3 for the delete→undo→purge lifecycle: a delete with
    no VersionId appends a delete marker; a delete with VersionId drops that version."""

    def __init__(self, objects: dict[str, tuple[int, int]], page: int = 100) -> None:
        self._n = 0
        self._page = page
        # key -> list of versions {VersionId, Size, mtime, dm}, oldest first (last = latest)
        self.versions: dict[str, list[dict]] = {}
        for k, (size, mtime) in objects.items():
            self.versions[k] = [self._ver(size, mtime, False)]

    def _ver(self, size: int, mtime: int, dm: bool) -> dict:
        self._n += 1
        return {"VersionId": f"v{self._n}", "Size": size, "mtime": mtime, "dm": dm}

    def get_bucket_versioning(self, Bucket: str) -> dict:  # noqa: N803
        return {"Status": "Enabled"}

    def get_bucket_lifecycle_configuration(self, Bucket: str) -> dict:  # noqa: N803
        return {"Rules": []}

    def _live(self, key: str) -> dict | None:
        vs = self.versions.get(key)
        if vs and not vs[-1]["dm"]:
            return vs[-1]
        return None

    def list_objects_v2(self, Bucket: str, Prefix: str = "", ContinuationToken: str | None = None) -> dict:  # noqa: N803
        keys = sorted(k for k in self.versions if k.startswith(Prefix) and self._live(k))
        contents = [
            {"Key": k, "Size": self._live(k)["Size"],  # type: ignore[index]
             "ETag": f'"{k}"',
             "LastModified": dt.datetime.fromtimestamp(self._live(k)["mtime"], tz=dt.timezone.utc)}  # type: ignore[index]
            for k in keys
        ]
        return {"Contents": contents, "IsTruncated": False}

    def list_object_versions(self, Bucket: str, Prefix: str = "",  # noqa: N803
                             KeyMarker: str | None = None, VersionIdMarker: str | None = None) -> dict:
        versions, markers = [], []
        for k in sorted(self.versions):
            if not k.startswith(Prefix):
                continue
            vs = self.versions[k]
            for i, v in enumerate(vs):
                latest = i == len(vs) - 1
                row = {"Key": k, "VersionId": v["VersionId"], "IsLatest": latest}
                if v["dm"]:
                    markers.append(row)
                else:
                    versions.append({**row, "Size": v["Size"]})
        return {"Versions": versions, "DeleteMarkers": markers, "IsTruncated": False}

    def delete_objects(self, Bucket: str, Delete: dict) -> dict:  # noqa: N803
        deleted = []
        for o in Delete["Objects"]:
            k, vid = o["Key"], o.get("VersionId")
            assert o.get("ETag", f'"{k}"') == f'"{k}"'
            vs = self.versions.get(k)
            if vs is None:
                continue
            if vid is None:
                vs.append(self._ver(0, 0, True))  # write a delete marker
            else:
                self.versions[k] = [v for v in vs if v["VersionId"] != vid]
            deleted.append({"Key": k})
        return {"Deleted": deleted, "Errors": []}


def test_delete_undo_purge_lifecycle(tmp_path: Path) -> None:
    run = _run_with_manifest(tmp_path)  # manifest = a(100,111), sub/d(200,222), gone(300,333)
    store = _FakeVersionedStore({
        "marin/ckpt/a": (100, 111),         # matches → deleted
        "marin/ckpt/sub/d": (200, 999),     # overwritten → skipped
        "marin/other/c": (400, 444),        # outside the plan → ignored
        "marin/ckpt/new": (50, 555),        # drift → ignored
    })

    # 1. real delete → `a` gets a delete marker; it disappears from a live list.
    s1 = execute_plan(str(run), for_real=True, client=store)
    assert s1["deleted_objects"] == 1
    assert store._live("marin/ckpt/a") is None
    assert [v["dm"] for v in store.versions["marin/ckpt/a"]] == [False, True]

    # 2. undo → the delete marker is removed; `a` is live again.
    u = undo_run(str(run), client=store)
    assert (u["restored"], u["restore_failed"]) == (1, 0)
    assert store._live("marin/ckpt/a") is not None
    assert [v["dm"] for v in store.versions["marin/ckpt/a"]] == [False]

    # 3. re-delete, then purge → every version of `a` is gone (data + marker).
    execute_plan(str(run), for_real=True, client=store)
    p = purge_run(str(run), client=store)
    assert (p["purged_versions"], p["purged_bytes"]) == (2, 100)
    assert store.versions["marin/ckpt/a"] == []


def _delete_a(tmp_path: Path) -> tuple[Path, _FakeVersionedStore]:
    run = _run_with_manifest(tmp_path)
    store = _FakeVersionedStore({"marin/ckpt/a": (100, 111)})
    execute_plan(str(run), for_real=True, client=store)
    return run, store


def test_purge_leaves_a_key_written_since_the_run(tmp_path: Path) -> None:
    run, store = _delete_a(tmp_path)
    rewritten = store._ver(500, 777, False)
    store.versions["marin/ckpt/a"].append(rewritten)

    p = purge_run(str(run), client=store)

    assert (p["purged_versions"], p["purged_bytes"], p["skipped_live"]) == (0, 0, 1)
    assert store._live("marin/ckpt/a") == rewritten


def test_purge_leaves_a_key_undo_restored(tmp_path: Path) -> None:
    run, store = _delete_a(tmp_path)
    undo_run(str(run), client=store)

    p = purge_run(str(run), client=store)

    assert (p["purged_versions"], p["skipped_live"]) == (0, 1)
    assert store._live("marin/ckpt/a") is not None


def test_undo_says_what_the_bucket_did_not_keep(tmp_path: Path) -> None:
    run, store = _delete_a(tmp_path)
    store.versions["marin/ckpt/a"] = []  # an unversioned bucket: the delete left nothing behind

    u = undo_run(str(run), client=store)

    assert (u["restored"], u["restore_failed"], u["already_live"], u["unrecoverable"]) == (0, 0, 0, 1)
    assert json.loads((run / "undo-summary.json").read_text())["unrecoverable"] == 1


def test_undo_summary_says_what_a_dying_job_restored(tmp_path: Path, monkeypatch) -> None:
    run, store = _delete_a(tmp_path)
    monkeypatch.setattr("disky_cloud.sweep.DELETE_BATCH", 1)
    real, calls = store.delete_objects, []

    def dies_on_the_second_batch(**kw: object) -> dict:
        calls.append(kw)
        if len(calls) == 2:
            raise RuntimeError("the job died")
        return real(**kw)

    store.versions["marin/ckpt/b"] = list(store.versions["marin/ckpt/a"])
    monkeypatch.setattr("disky_cloud.sweep._deleted_keys", lambda *_: ["marin/ckpt/a", "marin/ckpt/b"])
    monkeypatch.setattr("disky_cloud.sweep.listing_roots", lambda *_: ["marin/ckpt/"])
    monkeypatch.setattr(store, "delete_objects", dies_on_the_second_batch)

    with pytest.raises(RuntimeError):
        undo_run(str(run), client=store)

    s = json.loads((run / "undo-summary.json").read_text())
    assert (s["restored"], s["restore_failed"], s["unrecoverable"]) == (1, 0, 0)


@pytest.mark.parametrize("command, summary, code", [
    ("undo", {"restored": 3, "restore_failed": 0, "already_live": 0, "unrecoverable": 0, "skipped_live": 0}, 0),
    ("undo", {"restored": 2, "restore_failed": 1, "already_live": 0, "unrecoverable": 0, "skipped_live": 0}, 1),
    ("undo", {"restored": 0, "restore_failed": 0, "already_live": 0, "unrecoverable": 3, "skipped_live": 0}, 1),
    ("purge", {"purged_versions": 2, "purged_bytes": 1, "purge_failed": 0, "skipped_live": 0}, 0),
    ("purge", {"purged_versions": 1, "purged_bytes": 1, "purge_failed": 1, "skipped_live": 0}, 1),
])
def test_plan_sweep_undo_and_purge_exit_nonzero_short_of_done(command: str, summary: dict, code: int, monkeypatch) -> None:
    from click.testing import CliRunner

    from disky_cloud.cli import main

    monkeypatch.setattr(f"disky_cloud.sweep.{command}_run", lambda *a, **k: summary)
    assert CliRunner().invoke(main, ["plan-sweep", command, "run"]).exit_code == code


def test_undo_dry_run_touches_nothing(tmp_path: Path) -> None:
    run = _run_with_manifest(tmp_path)
    store = _FakeVersionedStore({"marin/ckpt/a": (100, 111)})
    execute_plan(str(run), for_real=True, client=store)
    before = list(store.versions["marin/ckpt/a"])
    u = undo_run(str(run), client=store, dry_run=True)
    assert u["restored"] == 1 and u["dry_run"] is True
    assert store.versions["marin/ckpt/a"] == before  # unchanged


class _NoVersioningPermission(_FakeStore):
    def get_bucket_versioning(self, Bucket: str) -> dict:  # noqa: N803
        from botocore.exceptions import ClientError

        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetBucketVersioning")


class _Retaining(_FakeStore):
    """Versioning `Enabled`, with a noncurrent rule of `days` (None: no lifecycle configuration)."""

    def __init__(self, objects: dict, days: int | None) -> None:
        super().__init__(objects)
        self.days = days

    def get_bucket_lifecycle_configuration(self, Bucket: str) -> dict:  # noqa: N803
        from botocore.exceptions import ClientError

        if self.days is None:
            raise ClientError({"Error": {"Code": "NoSuchLifecycleConfiguration", "Message": "none"}}, "GetBucketLifecycleConfiguration")
        return {"Rules": [{"Status": "Enabled", "NoncurrentVersionExpiration": {"NoncurrentDays": self.days}}]}


@pytest.mark.parametrize(("store", "minimum", "error"), [
    (_FakeStore(_LIVE, versioning=None), 1, f"not deleting: {BUCKET} retains deleted data for 0 days, and this deployment requires at least 1"),
    (_Retaining(_LIVE, 3), 7, f"not deleting: {BUCKET} retains deleted data for 3 days, and this deployment requires at least 7"),
    (_NoVersioningPermission(_LIVE), 1, f"not deleting: can't read {BUCKET}'s retention, and this deployment requires at least 1 days (An error occurred (AccessDenied) when calling the GetBucketVersioning operation: no)"),
])
def test_real_run_refuses_a_bucket_retaining_less_than_the_minimum(tmp_path: Path, store: _FakeStore, minimum: int, error: str) -> None:
    run = _run_with_manifest(tmp_path)
    with pytest.raises(SweepError) as e:
        execute_plan(str(run), for_real=True, client=store, min_soft_delete_days=minimum)
    assert (str(e.value), store.objects, store.delete_calls) == (error, _LIVE, 0)


@pytest.mark.parametrize(("store", "minimum", "days"), [
    (_FakeStore(_LIVE, versioning=None), 0, 0),
    (_Retaining(_LIVE, 3), 3, 3),
    (_Retaining(_LIVE, None), 90, 36500),
])
def test_real_run_records_the_minimum_and_what_the_bucket_retains(tmp_path: Path, store: _FakeStore, minimum: int, days: int) -> None:
    run = _run_with_manifest(tmp_path)
    s = execute_plan(str(run), for_real=True, client=store, min_soft_delete_days=minimum)
    assert (s["min_soft_delete_days"], s["soft_delete_days"], s["deleted_objects"]) == (minimum, days, _COUNTS["deleted_objects"])


def test_execute_cli_needs_no_versioning_permission(tmp_path: Path, monkeypatch) -> None:
    from click.testing import CliRunner

    from disky_cloud.cli import main

    run = _run_with_manifest(tmp_path)
    store = _NoVersioningPermission(_LIVE)
    monkeypatch.setattr("disky_cloud.sweep.s3_client", lambda **_: store)
    result = CliRunner().invoke(main, ["plan-sweep", "execute", "--for-real", str(run)])
    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert {k: summary[k] for k in _COUNTS} == _COUNTS
    assert (summary["mode"], summary["versioning_guard"], summary["min_soft_delete_days"], summary["soft_delete_days"]) == ("real", False, 0, None)
    assert json.loads((run / "deleted-summary.json").read_text()) == summary
    assert store.objects == {k: v for k, v in _LIVE.items() if k != "marin/ckpt/a"}


def test_execute_cli_fails_on_per_object_delete_errors(tmp_path: Path, monkeypatch) -> None:
    from click.testing import CliRunner

    from disky_cloud.cli import main

    run = _run_with_manifest(tmp_path)
    store = _FakeStore(_LIVE, fail_keys={"marin/ckpt/a"})
    monkeypatch.setattr("disky_cloud.sweep.s3_client", lambda **_: store)
    result = CliRunner().invoke(main, ["plan-sweep", "execute", "--for-real", str(run)])
    assert result.exit_code == 1, result.output
    summary = json.loads(result.stdout)
    assert {k: summary[k] for k in _COUNTS} == {
        **_COUNTS, "deleted_objects": 0, "deleted_bytes": 0, "delete_failed": 1,
    }
    assert json.loads((run / "deleted-summary.json").read_text()) == summary
    assert store.objects == _LIVE


def test_deletes_run_many_small_calls_at_once() -> None:
    """CAIOS checks a `DeleteObjects` call's ETags one after another (cw's 2026-11-26 run: 1000-key calls, 4 at once, 95
    objects/s): calls carry `DELETE_BATCH` keys, `DELETE_WORKERS` in flight, and the client's pool holds a connection for
    each (botocore's default 10 would queue the rest) with a read timeout a slow call stays under."""
    import inspect

    from disky_cloud import sweep

    cfg = sweep.s3_client("https://example.invalid", pool=sweep.DELETE_WORKERS + 4).meta.config
    assert (sweep.DELETE_BATCH, sweep.DELETE_WORKERS, inspect.signature(sweep.execute_plan).parameters["delete_workers"].default,
            cfg.max_pool_connections, cfg.read_timeout) == (250, 32, 32, 36, 120)
