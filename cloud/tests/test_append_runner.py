"""`disky_cloud.append_runner`, the machinery both run stores share, where the stores' own tests don't reach: the R2 copy of
one manifest (its runs, each run's liveness markers after the rest of it, a check, the manifest last; nothing of the
manifest when the check fails), the Batch poll's cap, `exit_on`'s exit codes, the merge status record's R2 sink, and the
coordinator lease."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from disky_cloud import append_runner as ar
from disky_cloud import publish as pub
from disky_cloud import static_names as sn

ROOT = "interval-store/g1"


@dataclass(frozen=True)
class Obj:
    key: str
    size: int
    md5: str | None = None
    content_type: str | None = None


class R2:
    """GCS objects by key, and R2 as the keys copied there in order; `lose`: keys a copy "succeeds" on but never lands."""

    def __init__(self, keys: list[str], lose: frozenset = frozenset()):
        self.gcs = {k: Obj(k, 10) for k in keys}
        self.r2: list[str] = []
        self.lose = lose

    def patch(self, monkeypatch, manifest: dict) -> None:
        monkeypatch.setattr(sn, "read_json", lambda uri: manifest)
        monkeypatch.setattr(pub, "list_source", lambda bucket, prefixes: sorted((o for o in self.gcs.values() if any(o.key.startswith(p) for p in prefixes)), key=lambda o: o.key))
        monkeypatch.setattr(pub, "r2_client", lambda: None)
        monkeypatch.setattr(pub, "r2_bucket", lambda: "r2b")
        monkeypatch.setattr(pub, "head_dest", lambda s3, bucket, key: key if key in self.r2 else None)
        monkeypatch.setattr(pub, "should_copy", lambda o, dst: dst is None)
        monkeypatch.setattr(pub, "copy_one", lambda bucket, s3, r2, o: None if o.key in self.lose else self.r2.append(o.key))


RUNS = [{"key": "deltas/a_b"}, {"key": "deltas/c"}]
FILES = ["served/path.parquet", "served/path.groups.parquet", "drill/meta.json", "drill/x.parquet", "pvl/r0000.parquet"]


def test_r2_publish_copies_each_run_then_its_markers_then_checks_then_the_manifest(monkeypatch):
    keys = [f"{ROOT}/{r['key']}/{f}" for r in RUNS for f in FILES] + [f"{ROOT}/manifests/c.m001.json", f"{ROOT}/manifests/c.json"]
    r2 = R2(keys)
    r2.patch(monkeypatch, {"runs": RUNS})
    doc = ar.r2_publish("data", ROOT, "c.m001", served=("served/", "drill/"), markers=("drill/meta.json",), workers=1, log=lambda m: None)
    body = [f"{ROOT}/{r['key']}/{f}" for r in RUNS for f in ("drill/x.parquet", "served/path.groups.parquet", "served/path.parquet")]
    assert r2.r2 == [*body, *(f"{ROOT}/{r['key']}/drill/meta.json" for r in RUNS), f"{ROOT}/manifests/c.m001.json"]
    assert doc == {"manifest": "c.m001", "runs": ["deltas/a_b", "deltas/c"], "objects": 8, "copied": 8, "bytes": 80, "s": doc["s"]}
    # A rerun copies only the manifest (`should_copy` skips what R2 holds), the check passing again.
    r2.r2 = [k for k in r2.r2 if "/manifests/" not in k]
    ar.r2_publish("data", ROOT, "c.m001", served=("served/", "drill/"), markers=("drill/meta.json",), workers=1, log=lambda m: None)
    assert r2.r2[-1:] == [f"{ROOT}/manifests/c.m001.json"]


def test_r2_publish_never_copies_the_manifest_when_a_run_is_missing_there(monkeypatch):
    keys = [f"{ROOT}/{r['key']}/{f}" for r in RUNS for f in FILES] + [f"{ROOT}/manifests/c.json"]
    lost = f"{ROOT}/deltas/c/served/path.parquet"
    r2 = R2(keys, lose=frozenset({lost}))
    r2.patch(monkeypatch, {"runs": RUNS})
    with pytest.raises(SystemExit) as e:
        ar.r2_publish("data", ROOT, "c", served=("served/",), workers=1, log=lambda m: None)
    assert str(e.value) == f"r2 c: 1 of 4 served files not on R2 after the copy (e.g. {lost}): manifest not copied"
    assert [k for k in r2.r2 if "/manifests/" in k] == []


THROTTLED = "Failed to upload a/b to r2b/a/b: An error occurred (ServiceUnavailable) when calling the UploadPart operation: Reduce your concurrent request rate for the same object."


def test_r2_copy_copies_a_throttled_object_again_after_a_backoff(monkeypatch):
    """R2 throttling one object past botocore's retries (cw's level-5 compaction, 10-29) costs that object a backoff and
    a whole new copy, not the generation's copy."""
    r2 = R2(["a/b", "a/c"])
    r2.patch(monkeypatch, {"runs": []})
    fails = {"a/b": 2}

    def copy(bucket, s3, dst, o):
        if fails.get(o.key):
            fails[o.key] -= 1
            raise RuntimeError(THROTTLED)
        r2.r2.append(o.key)

    monkeypatch.setattr(pub, "copy_one", copy)
    sleeps: list[float] = []
    monkeypatch.setattr(ar.time, "sleep", sleeps.append)
    logs: list[str] = []
    doc = ar.r2_copy("data", list(r2.gcs.values()), workers=1, log=logs.append)
    assert (r2.r2, sleeps, doc["copied"]) == (["a/b", "a/c"], [pub.R2_RETRY_S, 2 * pub.R2_RETRY_S], 2)
    assert [m for m in logs if "↻" in m] == [f"  ↻ a/b: R2 throttled ({THROTTLED}); again in {s:.0f}s" for s in sleeps]


@pytest.mark.parametrize("msg, attempts", [(THROTTLED, pub.R2_ATTEMPTS), ("An error occurred (AccessDenied) when calling the PutObject operation", 1)])
def test_r2_copy_raises_past_its_attempts_or_on_any_other_error(monkeypatch, msg, attempts):
    r2 = R2(["a/b"])
    r2.patch(monkeypatch, {"runs": []})
    tries: list[str] = []

    def copy(bucket, s3, dst, o):
        tries.append(o.key)
        raise RuntimeError(msg)

    monkeypatch.setattr(pub, "copy_one", copy)
    monkeypatch.setattr(ar.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError) as e:
        ar.r2_copy("data", list(r2.gcs.values()), workers=1, log=lambda m: None)
    assert (str(e.value), len(tries)) == (msg, attempts)


def test_r2_copy_logs_what_reached_r2_even_when_a_copy_fails(monkeypatch):
    """Each copy ends with `log_egress` of the bytes it sent (what R2 already held isn't), a failed one's too: the
    objects copied before it went out all the same."""
    r2 = R2(["a/b", "a/c", "a/d"])
    r2.patch(monkeypatch, {"runs": []})
    r2.r2 = ["a/b"]
    events: list[tuple[int, int]] = []
    monkeypatch.setattr(pub, "log_egress", lambda nbytes, objects: events.append((nbytes, objects)))
    doc = ar.r2_copy("data", list(r2.gcs.values()), workers=1, log=lambda m: None)
    assert (doc["copied"], doc["bytes"], events) == (2, 20, [(20, 2)])

    r2 = R2(["a/b", "a/c"])
    r2.patch(monkeypatch, {"runs": []})

    denied = "An error occurred (AccessDenied) when calling the PutObject operation"

    def copy(bucket, s3, dst, o):
        if o.key == "a/c":
            raise RuntimeError(denied)
        r2.r2.append(o.key)
    monkeypatch.setattr(pub, "copy_one", copy)
    with pytest.raises(RuntimeError) as e:
        ar.r2_copy("data", list(r2.gcs.values()), workers=1, log=lambda m: None)
    assert (str(e.value), r2.r2, events) == (denied, ["a/b"], [(20, 2), (10, 1)])


def test_batch_runner_polls_at_most_every_30s(monkeypatch):
    from disky_cloud import batch, gcp

    sleeps = []
    states = iter(["QUEUED", "RUNNING", "RUNNING", "RUNNING", "RUNNING", "SUCCEEDED"])
    monkeypatch.setattr(batch, "submit_job", lambda spec, name, region, project, **kw: None)
    monkeypatch.setattr(gcp, "batch_job", lambda name, project, region: {"status": {"state": next(states)}})
    monkeypatch.setattr(ar.time, "sleep", sleeps.append)
    ar.BatchRunner(ar.Profile(region="r", project="p"), lambda m: None)("j", {})
    assert sleeps == [10, 20, 30, 30, 30]


COMPACTING_MSG = "x: generation g1 is being compacted by iv-compact-x (since 2026-11-21T04:36:00+00:00): the append waits for its successor"


@pytest.mark.parametrize("raise_, compacting, code, logged", [
    (ar.NotNext("not yet"), False, ar.NOT_NEXT, ["x: not yet"]),
    (RuntimeError("Batch job j: FAILED"), False, 1, ["x: Batch job j: FAILED"]),
    (ar.Busy("the coordinator lease is held by j"), False, ar.BUSY, ["x: the coordinator lease is held by j"]),
    (ar.Busy("the coordinator lease is held by j"), True, ar.BUSY, ["x: the coordinator lease is held by j"]),
    # a compaction's hold is `BUSY` to a CLI that doesn't ask (static-names' `runs add`), `COMPACTING` to one that does
    (ar.Compacting("g1", "iv-compact-x", "2026-11-21T04:36:00+00:00"), False, ar.BUSY, [COMPACTING_MSG]),
    (ar.Compacting("g1", "iv-compact-x", "2026-11-21T04:36:00+00:00"), True, ar.COMPACTING, [COMPACTING_MSG]),
    (ar.LeaseLost("lost the coordinator lease: it was deleted"), False, 1, ["x: lost the coordinator lease: it was deleted"]),
])
def test_exit_on(raise_, compacting, code, logged):
    logs = []

    def fn():
        raise raise_

    with pytest.raises(SystemExit) as e:
        ar.exit_on("x", fn, logs.append, compacting=compacting)
    assert (e.value.code, logs) == (code, logged)
    assert ar.exit_on("x", lambda: [1], logs.append) == [1]


@pytest.mark.parametrize("have, published, scan, want", [
    # the run's own scan only: deferred, nothing stuck
    (["d1", "d2"], ["d1", "d2", "d3"], "d3", {"newest": "d2", "pending": ["d3"], "stuck": []}),
    # an earlier run's deferred scan is still out: stuck; a scan published after this run's isn't counted
    (["d1", "d2"], ["d1", "d2", "d3", "d4", "d5"], "d4", {"newest": "d2", "pending": ["d3", "d4"], "stuck": ["d3"]}),
    # this run's scan isn't published (its append refused it before reading): earlier pending ones are still stuck
    (["d1"], ["d1", "d2"], "d3", {"newest": "d1", "pending": ["d2"], "stuck": ["d2"]}),
])
def test_deferral(have, published, scan, want):
    assert ar.deferral(have, published, scan) == want


@pytest.mark.parametrize("stuck, marked, want", [
    ([], None, None),
    (["d3"], None, "start"),
    (["d3", "d4"], "d3", None),  # the same episode, a scan later: alerted already
    (["d5"], "d3", "start"),  # d3 went in, then d5 got stuck: a new episode
    ([], "d3", "end"),
])
def test_deferral_episode(stuck, marked, want):
    assert ar.deferral_episode(stuck, marked) == want


class S3:
    """A boto3 S3 client recording its calls."""

    def __init__(self):
        self.calls: list[tuple] = []

    def put_object(self, **kw):
        self.calls.append(("put_object", kw))

    def delete_object(self, **kw):
        self.calls.append(("delete_object", kw))


def test_r2_merge_status_writes_beside_the_store():
    """The record goes to `<prefix>/<gen>/merging.json` in the serving bucket (no reader lists the generation's root),
    uncached; a delete removes it."""
    s3 = S3()
    st = ar.R2MergeStatus(s3, "r2b", f"{ROOT}/{ar.MERGE_STATUS}")
    st.put({"holder": "iv-merge-x", "merges": []})
    st.delete()
    assert s3.calls == [
        ("put_object", {"Bucket": "r2b", "Key": "interval-store/g1/merging.json", "Body": b'{\n "holder": "iv-merge-x",\n "merges": []\n}\n',
                        "ContentType": "application/json", "CacheControl": "no-store"}),
        ("delete_object", {"Bucket": "r2b", "Key": "interval-store/g1/merging.json"}),
    ]


def test_r2_merge_status_from_the_env():
    """Built from the R2 copy's env; without an endpoint or bucket, None (logged): the merge runs, /health doesn't see it."""
    logs = []
    assert ar.r2_merge_status(ROOT, env={"R2_BUCKET": "r2b"}, log=logs.append) is None
    assert logs == ["merge status: no R2_ENDPOINT in the env; /health won't show this merge"]
    st = ar.r2_merge_status(ROOT, env={"R2_ENDPOINT": "https://acct.r2.cloudflarestorage.com", "R2_BUCKET": "r2b", "R2_ACCESS_KEY_ID": "k",
                                       "R2_SECRET_ACCESS_KEY": "s"}, log=logs.append)
    assert (type(st), st.bucket, st.key, st.client.meta.endpoint_url, len(logs)) == (
        ar.R2MergeStatus, "r2b", "interval-store/g1/merging.json", "https://acct.r2.cloudflarestorage.com", 1)


# ── Prune: the runs a carry folded ─────────────────────────────────────────

S1, S2, S3_, S4, S5 = "2026-10-01T0001", "2026-10-01T0601", "2026-10-01T1201", "2026-10-01T1801", "2026-10-02T0001"
#: Each run dir's files (its served file, its version deltas, its pinned scan).
RUN_FILES = ("served/path.parquet", "cdelta/r0000.parquet", "scans.json")
#: The base generation's files (a manifest-shaped name among them): never deleted.
BASE = ["scans.json", "ranges.json", "cintervals/r0000.parquet", "drill/meta.json", f"{S1}.json"]


def _run(*scans: str) -> str:
    return ar.run_key(scans[0], scans[-1])


def _listing(runs: list[str], manifests: dict[str, list[str]]) -> dict[str, int]:
    """A store: the base's files (size 5), each run's `RUN_FILES` (sizes 1, 2, 3), the manifests (size 9)."""
    return {**{k: 5 for k in BASE}, **{f"{r}/{f}": i + 1 for r in runs for i, f in enumerate(RUN_FILES)}, **{m: 9 for m in manifests}}



#: The binary counter over five scans, a carry after the 2nd and the 4th: each manifest's runs.
CHAIN = {
    f"{S1}.json": [_run(S1)],
    f"{S2}.json": [_run(S1), _run(S2)],
    f"{S2}.m001.json": [_run(S1, S2)],
    f"{S3_}.json": [_run(S1, S2), _run(S3_)],
    f"{S4}.json": [_run(S1, S2), _run(S3_), _run(S4)],
    f"{S4}.m001.json": [_run(S1, S4)],
    f"{S5}.json": [_run(S1, S4), _run(S5)],
}
ALL_RUNS = [_run(S1), _run(S2), _run(S1, S2), _run(S3_), _run(S4), _run(S1, S4), _run(S5)]
#: Now, and a day.
T, DAY = 1_800_000_000, 86_400


def _upto(last: str) -> dict[str, list[str]]:
    """`manifests/<name>` → its runs, for the chain's manifests through `last`."""
    names = list(CHAIN)
    return {f"manifests/{m}": CHAIN[m] for m in names[:names.index(last) + 1]}


def _times(m: dict[str, list[str]], recent: dict[str, float] | None = None) -> list[tuple[str, float]]:
    """`(key, mtime)` of manifests `m`: a day apart, the last a day before `T`, but those `recent` names (`<name>.json`)
    at the times it gives."""
    recent = recent or {}
    return [(k, recent.get(k.removeprefix("manifests/"), T - (len(m) - i) * DAY)) for i, k in enumerate(m)]


def _files(*runs: str, files: tuple[str, ...] = RUN_FILES) -> list[str]:
    return sorted(f"{r}/{f}" for r in runs for f in files)


#: A catch-up: three manifests within a minute (`S4`'s, the carry's revision of it, `S5`'s), the rest days old.
CATCH_UP = {f"{S4}.json": T, f"{S4}.m001.json": T + 20, f"{S5}.json": T + 40}


def test_a_catch_up_within_a_minute_prunes_nothing_they_list():
    """A minute after a catch-up of three manifests, every manifest superseded within the grace is kept (`S3`'s too:
    superseded by `S4`'s, a minute ago), so a reader holding any of them never 404s: only `S1`, `S2` go, folded by `S2`'s
    revision days ago. (One revision of grace would have kept only `S4.m001` and `S5`, deleting `S1_S2`, `S3` and `S4`,
    which a reader holding `S4`'s manifest, cached 40 s ago, still reads.)"""
    m = _upto(f"{S5}.json")
    times = _times(m, CATCH_UP)
    assert ar.grace_manifests(times, T + 60) == [f"manifests/{x}" for x in (f"{S3_}.json", f"{S4}.json", f"{S4}.m001.json", f"{S5}.json")]
    assert ar.plan_prune(_listing(ALL_RUNS, m), times, m, T + 60) == _files(_run(S1), _run(S2))


def test_past_the_grace_the_folded_runs_go():
    """The same manifests, `now` past the grace window: only the newest is kept, and every run folded into its runs goes.
    A manifest is kept while its successor's write time is less than `grace_s` before `now`."""
    m = _upto(f"{S5}.json")
    times = _times(m, CATCH_UP)
    assert ar.grace_manifests(times, T + 40 + ar.GRACE_S - 1) == [f"manifests/{S4}.m001.json", f"manifests/{S5}.json"]
    assert ar.grace_manifests(times, T + 40 + ar.GRACE_S) == [f"manifests/{S5}.json"]
    assert ar.plan_prune(_listing(ALL_RUNS, m), times, m, T + 40 + ar.GRACE_S) == _files(_run(S1), _run(S2), _run(S1, S2), _run(S3_), _run(S4))
    # a shorter grace: past it sooner
    assert ar.plan_prune(_listing(ALL_RUNS, m), times, m, T + 40 + 600, grace_s=600) == _files(_run(S1), _run(S2), _run(S1, S2), _run(S3_), _run(S4))


def test_plan_prune_reads_only_the_manifests_in_the_window():
    """Runs of manifests outside the window are irrelevant: passing only those `grace_manifests` keeps plans the same; one
    of those missing raises."""
    m = _upto(f"{S5}.json")
    times = _times(m, CATCH_UP)
    kept = ar.grace_manifests(times, T + 60)
    listing = _listing(ALL_RUNS, m)
    assert ar.plan_prune(listing, times, {k: m[k] for k in kept}, T + 60) == ar.plan_prune(listing, times, m, T + 60) == _files(_run(S1), _run(S2))
    with pytest.raises(KeyError):
        ar.plan_prune(listing, times, {k: m[k] for k in kept[1:]}, T + 60)


def test_plan_prune_keeps_runs_in_flight():
    """No manifest lists them, and none is a run a carry folded: an append's run past the newest manifest (`S5`), and a
    merge's output spanning several of its runs (`S3_S4`, until its revision lists it), are kept. A dir inside one of the
    newest's runs that no manifest lists (a superseded merge's output: `S3_S4` under `S1_S4`) is garbage: deleted."""
    m = _upto(f"{S4}.json")
    runs = [_run(S1, S2), _run(S3_), _run(S4), _run(S3_, S4), _run(S5)]
    assert ar.plan_prune(_listing(runs, m), _times(m), m, T) == []
    m = _upto(f"{S4}.m001.json")
    runs = [_run(S1, S2), _run(S3_), _run(S4), _run(S1, S4), _run(S3_, S4), _run(S5)]
    assert ar.plan_prune(_listing(runs, m), _times(m), m, T) == _files(_run(S1, S2), _run(S3_), _run(S4), _run(S3_, S4))


def test_plan_prune_never_deletes_the_base_manifests_or_retained_files():
    """The base generation's files (outside `deltas/`) and every manifest stay, whatever is folded; `retain` keeps those
    run-relative paths (a prefix ending `/`, or an exact name) of a folded run. A file directly under `deltas/`, or a dir
    there that isn't a run's, is no run's: kept."""
    m = _upto(f"{S3_}.json")
    runs = [_run(S1), _run(S2), _run(S1, S2), _run(S3_)]
    listing = {**_listing(runs, m), "deltas/README": 1, "deltas/tmp/x.parquet": 1}
    assert ar.plan_prune(listing, _times(m), m, T, retain=("cdelta/", "scans.json")) == _files(_run(S1), _run(S2), files=("served/path.parquet",))
    # neither a prefix (no trailing `/`) nor a whole name: retains nothing
    assert ar.plan_prune(listing, _times(m), m, T, retain=("cdelta", "scans")) == _files(_run(S1), _run(S2))
    assert ar.plan_prune({k: 1 for k in BASE}, [], {}, T) == []


def _write_store(root, listing: dict[str, int], manifests: dict[str, list[str]], times: list[tuple[str, float]]) -> None:
    for k, n in listing.items():
        p = root / k
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"runs": [{"key": r} for r in manifests[k]]}) if k in manifests else "x" * n)
    for k, t in times:
        os.utime(root / k, (t, t))


def test_prune_folded_deletes_with_bytes_logged(tmp_path):
    """Over a local store, its manifests' mtimes the write times: the plan's files deleted (emptied dirs too), each run
    logged with its objects and bytes; a dry run logs the same and deletes nothing; a second prune finds nothing."""
    m = _upto(f"{S3_}.json")
    times = _times(m, {f"{S3_}.json": T - 10})  # `S2`'s revision superseded 10 s ago: in the grace
    _write_store(tmp_path, _listing([_run(S1), _run(S2), _run(S1, S2), _run(S3_)], m), m, times)
    store = ar.LocalRunStore(tmp_path, tmp_path / "scratch")
    assert sorted(store.mtimes("manifests/").items()) == sorted(times)
    before = sorted(store.listing(""))
    logs = []
    doc = ar.prune_folded(store, now=T, retain=("cdelta/",), dry_run=True, log=logs.append)
    keys = _files(_run(S1), _run(S2), files=("served/path.parquet", "scans.json"))
    assert doc == {"manifest": f"manifests/{S3_}.json", "grace": [f"manifests/{S2}.m001.json"],
                   "runs": [{"key": _run(S1), "objects": 2, "bytes": 4}, {"key": _run(S2), "objects": 2, "bytes": 4}],
                   "objects": 4, "bytes": 8, "deleted": 0, "keys": keys}
    kept = f"(newest manifests/{S3_}.json; superseded within 3600 s: manifests/{S2}.m001.json)"
    assert logs == [f"prune: would delete deltas/{S1}/ (2 objects, 4 B)", f"prune: would delete deltas/{S2}/ (2 objects, 4 B)",
                    f"prune: would delete 2 folded runs, 4 objects, 8 B {kept}"]
    assert sorted(store.listing("")) == before
    logs.clear()
    doc = ar.prune_folded(store, now=T, retain=("cdelta/",), where=" gcs", log=logs.append)
    assert (doc["deleted"], logs[-1]) == (4, f"prune gcs: deleting 2 folded runs, 4 objects, 8 B {kept}")
    assert sorted(store.listing("")) == sorted(set(before) - set(keys))
    assert sorted(p.relative_to(tmp_path).as_posix() for p in (tmp_path / "deltas" / S1).rglob("*")) == [
        f"deltas/{S1}/cdelta", f"deltas/{S1}/cdelta/r0000.parquet"]
    assert ar.prune_folded(store, now=T, retain=("cdelta/",), log=logs.append)["deleted"] == 0


class R2Fake:
    """A boto3 S3 client over `objects` (`{key: (bytes, mtime)}`): `list_objects_v2` in pages of `page` keys,
    `get_object`, and `delete_objects` (each batch recorded)."""

    def __init__(self, objects: dict[str, tuple[bytes, float]], page: int = 2):
        self.objects, self.page, self.batches = dict(objects), page, []

    def get_paginator(self, name: str):
        fake = self

        class Pages:
            def paginate(self, Bucket, Prefix):
                keys = sorted(k for k in fake.objects if k.startswith(Prefix))
                for i in range(0, len(keys), fake.page):
                    yield {"Contents": [{"Key": k, "Size": len(fake.objects[k][0]),
                                         "LastModified": datetime.fromtimestamp(fake.objects[k][1], timezone.utc)} for k in keys[i:i + fake.page]]}
        assert name == "list_objects_v2"
        return Pages()

    def get_object(self, Bucket, Key):
        body = self.objects[Key][0]
        return {"Body": type("Body", (), {"read": lambda s: body})()}

    def delete_objects(self, Bucket, Delete):
        self.batches.append([o["Key"] for o in Delete["Objects"]])
        for o in Delete["Objects"]:
            del self.objects[o["Key"]]
        return {}


def test_prune_folded_on_r2_plans_by_r2s_own_manifests():
    """R2 is planned by its own manifests and their `LastModified`, which may lag GCS's: here R2's newest is `S4`'s own
    (GCS's revision, folding `S1_S2`, `S3`, `S4`, not copied yet), so only what `S2`'s revision folded goes."""
    m = _upto(f"{S4}.json")
    times = dict(_times(m))
    r2 = R2Fake({f"{ROOT}/{k}": ((json.dumps({"runs": [{"key": r} for r in m[k]]}).encode(), times[k]) if k in m else (b"x" * n, T - DAY))
                 for k, n in _listing(ALL_RUNS[:5], m).items()})
    store = ar.R2RunStore(r2, "r2b", ROOT)
    doc = ar.prune_folded(store, now=T, log=lambda s: None)
    assert (doc["keys"], r2.batches) == (_files(_run(S1), _run(S2)), [[f"{ROOT}/{k}" for k in _files(_run(S1), _run(S2))]])
    assert sorted(store.listing("deltas/")) == _files(_run(S1, S2), _run(S3_), _run(S4))


def test_r2_publish_refuses_a_run_without_served_files(monkeypatch):
    """A manifest whose run is gone from GCS (folded and pruned) never reaches R2."""
    r2 = R2([f"{ROOT}/deltas/a_b/{f}" for f in FILES] + [f"{ROOT}/manifests/c.json"])
    r2.patch(monkeypatch, {"runs": RUNS})
    with pytest.raises(SystemExit) as e:
        ar.r2_publish("data", ROOT, "c", served=("served/",), workers=1, log=lambda m: None)
    assert str(e.value) == "r2 c: deltas/c has no served files on GCS (folded and pruned?): manifest not copied"
    assert r2.r2 == []


# ── The coordinator lease ──────────────────────────────────────────────────

T0 = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, t: datetime = T0):
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def tick(self, s: float) -> None:
        from datetime import timedelta

        self.t += timedelta(seconds=s)


def _lease(path, clock: Clock, holder: str) -> ar.CoordinatorLease:
    return ar.CoordinatorLease(ar.LocalLeaseFile(path), holder=holder, now=clock)


def test_a_held_lease_refuses_another_coordinator(tmp_path):
    clock = Clock()
    a, b = _lease(tmp_path / "l.json", clock, "job-a"), _lease(tmp_path / "l.json", clock, "job-b")
    a.take()
    with pytest.raises(ar.Busy) as e:
        b.take()
    assert str(e.value) == "the coordinator lease is held by job-a (since 2026-10-22T12:00:00+00:00)"


def test_a_renewal_keeps_when_the_lease_was_taken(tmp_path):
    """`at` moves with each beat; `since` stays the take's, so a refusal names when the holder took it, not its last beat."""
    clock = Clock()
    a, b = _lease(tmp_path / "l.json", clock, "job-a"), _lease(tmp_path / "l.json", clock, "job-b")
    a.take()
    clock.tick(ar.HEARTBEAT_S)
    a.renew()
    with pytest.raises(ar.Busy) as e:
        b.take()
    assert ({k: v for k, v in json.loads((tmp_path / "l.json").read_text()).items() if k != "owner"}, str(e.value), e.value.lease) == (
        {"holder": "job-a", "at": "2026-10-22T12:05:00+00:00", "since": "2026-10-22T12:00:00+00:00", "ttl_s": ar.COORD_TTL_S},
        "the coordinator lease is held by job-a (since 2026-10-22T12:00:00+00:00)", "coordinator")


def test_exit_on_writes_the_holder_where_dt_busy_out_says(tmp_path, monkeypatch):
    """A `Busy` exit writes `busy_record` (with the CLI's `facts`) to `$DT_BUSY_OUT`: a compaction's generations and job,
    a coordinator's job and start. Unset, nothing is written; the exit codes are as ever."""
    out, logs = tmp_path / "busy.json", []
    held = {"owner": "o", "holder": "sn-compact-x", "at": "2026-11-26T03:00:00+00:00", "since": "2026-11-25T21:58:00+00:00",
            "ttl_s": ar.COORD_TTL_S, "gen": "2026-10-15cw.c003"}

    def compacting():
        raise ar.Compacting("2026-10-15cw.c003", "sn-compact-x", "2026-11-25T21:58:00+00:00", held=held)

    def coordinated():
        a = _lease(tmp_path / "l.json", Clock(), "job-a")
        a.take()
        _lease(tmp_path / "l.json", Clock(), "job-b").take()

    def code(fn, compact: bool = False) -> int:
        with pytest.raises(SystemExit) as e:
            ar.exit_on("runs add s", fn, logs.append, compacting=compact, facts={"region": "us-east1", "project": "proj"})
        return e.value.code

    assert (code(compacting), (tmp_path / "busy.json").exists()) == (ar.BUSY, False)
    monkeypatch.setenv(ar.BUSY_OUT_VAR, str(out))
    assert (code(compacting, compact=True), json.loads(out.read_text())) == (ar.COMPACTING, {
        "lease": "compaction", "holder": "sn-compact-x", "since": "2026-11-25T21:58:00+00:00", "gen": "2026-10-15cw.c003",
        "to": "2026-10-15cw.c004", "region": "us-east1", "project": "proj"})
    assert (code(coordinated), json.loads(out.read_text())) == (ar.BUSY, {
        "lease": "coordinator", "holder": "job-a", "since": "2026-10-22T12:00:00+00:00", "region": "us-east1", "project": "proj"})
    assert logs == [
        "runs add s: generation 2026-10-15cw.c003 is being compacted by sn-compact-x (since 2026-11-25T21:58:00+00:00): the append waits for its successor",
        "runs add s: generation 2026-10-15cw.c003 is being compacted by sn-compact-x (since 2026-11-25T21:58:00+00:00): the append waits for its successor",
        "runs add s: the coordinator lease is held by job-a (since 2026-10-22T12:00:00+00:00)",
    ]


def test_a_renewed_lease_stays_held_and_a_stale_one_is_taken_over(tmp_path):
    clock = Clock()
    a, b = _lease(tmp_path / "l.json", clock, "job-a"), _lease(tmp_path / "l.json", clock, "job-b")
    a.take()
    clock.tick(ar.COORD_TTL_S - 1)
    a.renew()
    clock.tick(ar.COORD_TTL_S - 1)
    with pytest.raises(ar.Busy):
        b.take()
    clock.tick(2)
    b.take()
    assert json.loads((tmp_path / "l.json").read_text()) == {
        "owner": b.owner, "holder": "job-b", "at": "2026-10-22T12:30:00+00:00", "since": "2026-10-22T12:30:00+00:00", "ttl_s": ar.COORD_TTL_S}
    # `a`'s next beat finds it taken: lost, and `a` neither renews nor releases b's lease
    a.renew()
    with pytest.raises(ar.LeaseLost) as e:
        a.check()
    assert str(e.value) == "lost the coordinator lease: it is now job-b's"
    a.release()
    assert json.loads((tmp_path / "l.json").read_text())["owner"] == b.owner


def _ended_lease(path, clock: Clock, holder: str, ended, logs: list[str]) -> ar.CoordinatorLease:
    return ar.CoordinatorLease(ar.LocalLeaseFile(path), holder=holder, now=clock, ended=ended, log=logs.append)


def _held(path, clock: Clock, holder: str, region: str | None = "r1") -> None:
    ar.CoordinatorLease(ar.LocalLeaseFile(path), holder=holder, now=clock, region=region).take()


def test_a_lease_whose_holder_ended_is_taken_at_once(tmp_path):
    """A held lease whose holder's job has ended (cancelled, failed) is taken without waiting out its TTL, logged; the
    job is looked up in the region its record names."""
    clock, logs, asked = Clock(), [], []
    _held(tmp_path / "l.json", clock, "job-a")

    def ended(job, region):
        asked.append((job, region))
        return f"{job} CANCELLED"
    b = _ended_lease(tmp_path / "l.json", clock, "job-b", ended, logs)
    b.take()
    assert (asked, logs, json.loads((tmp_path / "l.json").read_text())["owner"]) == (
        [("job-a", "r1")], ["coordinator lease: its holder ended (job-a CANCELLED): taking it"], b.owner)


def test_a_lease_whose_holder_runs_stays_held(tmp_path):
    clock, logs = Clock(), []
    _held(tmp_path / "l.json", clock, "job-a")
    with pytest.raises(ar.Busy) as e:
        _ended_lease(tmp_path / "l.json", clock, "job-b", lambda job, region: None, logs).take()
    assert (str(e.value), logs) == ("the coordinator lease is held by job-a (since 2026-10-22T12:00:00+00:00)", [])


def test_an_unreadable_holder_state_falls_back_to_the_ttl(tmp_path):
    """A failed state read never takes a lease: the TTL decides, and the failure is logged."""
    clock, logs = Clock(), []
    _held(tmp_path / "l.json", clock, "job-a")

    def ended(job, region):
        raise RuntimeError("403 forbidden")
    b = _ended_lease(tmp_path / "l.json", clock, "job-b", ended, logs)
    with pytest.raises(ar.Busy):
        b.take()
    clock.tick(ar.COORD_TTL_S + 1)
    b.take()
    # read once: past the TTL, the holder's state isn't asked
    assert logs == ["coordinator lease: holder job-a's state unreadable (RuntimeError: 403 forbidden); its TTL decides"]


@pytest.mark.parametrize("holder, region", [("host:123", "r1"), ("job-a", None)])
def test_a_holder_with_no_job_name_or_no_region_is_never_looked_up(tmp_path, holder, region):
    """Only a job named with its region is asked about: another region's lookup would 404 for a live holder."""
    clock, asked = Clock(), []
    _held(tmp_path / "l.json", clock, holder, region)
    with pytest.raises(ar.Busy):
        _ended_lease(tmp_path / "l.json", clock, "job-b", lambda job, region: asked.append(job), []).take()
    assert asked == []


def test_a_lease_record_keeps_its_region_and_an_adopter_carries_it(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setenv(ar.JOB_REGION_VAR, "us-east1")
    a = ar.CoordinatorLease(ar.LocalLeaseFile(tmp_path / "a.json"), holder="job-a", now=clock)
    a.take()
    monkeypatch.delenv(ar.JOB_REGION_VAR)
    ar.CoordinatorLease(ar.LocalLeaseFile(tmp_path / "b.json"), holder="job-b", now=clock, region="r2").take()
    c = ar.CoordinatorLease(ar.LocalLeaseFile(tmp_path / "b.json"), holder="job-b", now=clock, adopt=True)
    c.take()
    assert ([json.loads((tmp_path / f).read_text()).get("region") for f in ("a.json", "b.json")]) == ["us-east1", "r2"]


class _HTTPError(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.response = type("R", (), {"status_code": code})()


def _backend(states: dict[str, str], code: int = 404):
    """A job backend per region: `states[region]` the job's state there; any other region raises HTTP `code`."""
    from disky_cloud import job_backend as jb

    class Backend:
        def __init__(self, region):
            self.region = region

        def status(self, job):
            if self.region not in states:
                raise _HTTPError(code)
            return jb.JobStatus(states[self.region], "")
    return lambda region=None, project=None, **kw: Backend(region)


@pytest.mark.parametrize("state, want", [("CANCELLED", "j CANCELLED"), ("SUCCEEDED", "j SUCCEEDED"), ("FAILED", "j FAILED"),
                                         ("RUNNING", None), ("QUEUED", None)])
def test_job_ended_names_a_terminal_state(monkeypatch, state, want):
    from disky_cloud import job_backend as jb

    monkeypatch.setattr(jb, "resolve", _backend({"r1": state}))
    assert ar.job_ended("p")("j", "r1") == want


def test_job_ended_reads_a_missing_job_as_gone_and_raises_other_errors(monkeypatch):
    from disky_cloud import job_backend as jb

    monkeypatch.setattr(jb, "resolve", _backend({}))
    assert ar.job_ended("p")("j", "r1") == "j gone"
    monkeypatch.setattr(jb, "resolve", _backend({}, code=500))
    with pytest.raises(_HTTPError):
        ar.job_ended("p")("j", "r1")


@pytest.mark.parametrize("record_region, taken", [("r1", False), ("r2", True)])
def test_a_404_takes_the_lease_only_in_the_records_own_region(tmp_path, monkeypatch, record_region, taken):
    """The holder runs in r1, and r2's backend has no such job (404). A record naming r1 is asked in r1 (running: held);
    only a record naming r2, where the job is gone, is taken. The taker's own region never stands in for the record's."""
    from disky_cloud import job_backend as jb

    monkeypatch.setattr(jb, "resolve", _backend({"r1": "RUNNING"}))
    monkeypatch.setenv(ar.JOB_REGION_VAR, "r2")
    clock = Clock()
    _held(tmp_path / "l.json", clock, "job-a", record_region)
    b = ar.CoordinatorLease(ar.LocalLeaseFile(tmp_path / "l.json"), holder="job-b", now=clock, ended=ar.job_ended("p"), log=lambda m: None)
    if taken:
        b.take()
    else:
        with pytest.raises(ar.Busy):
            b.take()
    assert json.loads((tmp_path / "l.json").read_text())["holder"] == ("job-b" if taken else "job-a")


def test_release_removes_only_its_own_lease(tmp_path):
    clock = Clock()
    a = _lease(tmp_path / "l.json", clock, "job-a")
    a.take()
    a.release()
    assert not (tmp_path / "l.json").exists()
    _lease(tmp_path / "l.json", clock, "job-b").take()


def test_coordinator_lease_releases_on_a_raise(tmp_path):
    with pytest.raises(RuntimeError, match="stage failed"):
        with ar.coordinator_lease(ar.LocalLeaseFile(tmp_path / "l.json"), holder="job-a", now=Clock()) as check:
            check()
            assert json.loads((tmp_path / "l.json").read_text())["holder"] == "job-a"
            raise RuntimeError("stage failed")
    assert not (tmp_path / "l.json").exists()

