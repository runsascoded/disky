"""The Batch compaction stage (both stores' runners, `append_runner.Runner.compact_stage`) and its job
(`append_runner.run_compaction`, `r2_publish_gen`): the runners submit `compact` when the policy fires or `-K` forces
it (and `compact-r2` as the R2 account when the stages' account can't hold the R2 credentials), follow a compacted
generation's `successor.json` on their next run, and the job publishes GCS first, then R2 with the pointer last."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from click.testing import CliRunner

from conftest import tree_mem
from disky_cloud import append_runner as ar
from disky_cloud import interval_compact as ic
from disky_cloud import interval_store as ist
from disky_cloud import static_compact as sk
from disky_cloud import static_names as sn
from disky_cloud.blobstore import Store

from test_compact_level import _static_runner
from test_interval_append import COMMON, G1, Fake as IvFake
from test_interval_compact import DATES, LAYOUT, RG, add, build, make_world
from test_static_local import _build, _layout, _small_groups
from test_static_runner import GEN, ROOT, _py
from test_static_names import fixture, scan_ids  # noqa: F401


def _two_l0(f: IvFake) -> None:
    runs = [{"key": f"deltas/{d}", "first": d, "last": d, "level": 0, "scans": [d]} for d in ("2026-08-04", "2026-08-05")]
    f.keys[f"{G1}/manifests/2026-08-05.json"] = {"date": "2026-08-05", "runs": runs}


def test_interval_compact_now():
    """`-K`: the compaction stage runs with nothing due (`compact -K`); its reason is recorded."""
    f = IvFake(["2026-08-03"], compact_level=1)
    f.keys[f"{G1}/manifests/2026-08-04.json"] = {"date": "2026-08-04", "runs": [{"key": "deltas/2026-08-04", "first": "2026-08-04",
                                                                                 "last": "2026-08-04", "level": 0, "scans": ["2026-08-04"]}]}
    r = f.runner(merge_wait=None)
    r.compact_now = True
    r.carries()
    assert (f.calls(), r.compaction) == ([("compact", f"compact -C level:1 -K -r -j 1 -M 90GB -p 16 {COMMON} -m /gcs/data")], "forced (-K)")


def test_compaction_submitted_not_waited_on():
    """A due compaction's job is submitted and not waited on (`compact_wait` 0, the default), however long the merge job
    is waited on: a scan's step never sits out an hours-long fold. `compact_wait` None waits to its end (`merge`'s)."""
    waits: list[tuple[str, float | None]] = []

    def run(f: IvFake, **kw) -> None:
        job = f.run_job

        def spy(name: str, spec: dict, wait: float | None = None) -> None:
            waits.append((spec["labels"]["stage"], wait))
            job(name, spec, wait)
        f.run_job = spy
        _two_l0(f)
        r = f.runner(merge_wait=1800, **kw)
        r.compact_now = True
        r.carries()

    run(IvFake(["2026-08-03"], compact_level=1))
    run(IvFake(["2026-08-03"], compact_level=1), compact_wait=None)
    assert waits == [("compact", 0), ("compact", None)]


def test_carries_and_folds_are_labelled_upkeep():
    """A carry's job is labelled `upkeep: carry` and a fold's `upkeep: fold`, on the job and its allocation (what its VMs
    bill under), so a run's cost lists them apart from its own (specs/scan-cost-by-stage.md)."""
    seen: list[tuple] = []

    def run(f: IvFake, compact: bool) -> None:
        job = f.run_job

        def spy(name: str, spec: dict, wait: float | None = None) -> None:
            seen.append((spec["labels"]["stage"], spec["labels"].get("upkeep"), spec["allocationPolicy"]["labels"].get("upkeep")))
            job(name, spec, wait)
        f.run_job = spy
        _two_l0(f)
        r = f.runner(merge_wait=1800)
        r.compact_now = compact
        r.carries()

    run(IvFake(["2026-08-03"], compact_level=1), True)
    run(IvFake(["2026-08-03"], compact_level=None), False)
    # the R2 copy of the carry's revision (`r2`, minutes) goes through the scan's own path, unlabelled
    assert seen == [("compact", "fold", "fold"), ("merge", "carry", "carry"), ("r2", None, None)]


def test_a_carry_nothing_waits_on_alerts_through_the_profiles_topic():
    """A carry submitted with a finite `merge_wait` runs on unwatched past it (`StillRunning`), so with the profile's
    `events_topic` it publishes its end labelled `events: alert` (`batch_events.catch_all`); one waited on to its end
    (`merge_wait` None) reports its own failure, and a topicless profile's publishes nothing. Both stores' runners."""
    topic = "projects/p/topics/d-scan-events"
    notes = [{"pubsubTopic": topic, "message": {"type": "JOB_STATE_CHANGED"}}]
    seen: list[tuple] = []

    def run(f: IvFake, wait: float | None) -> None:
        job = f.run_job

        def spy(name: str, spec: dict, wait: float | None = None) -> None:
            if spec["labels"]["stage"] == "merge":
                seen.append((wait, spec["labels"].get("events"), spec.get("notifications")))
            job(name, spec, wait)
        f.run_job = spy
        _two_l0(f)
        f.runner(merge_wait=wait).carries()

    run(IvFake(["2026-08-03"], compact_level=None, events_topic=topic), 0)
    run(IvFake(["2026-08-03"], compact_level=None, events_topic=topic), None)
    run(IvFake(["2026-08-03"], compact_level=None), 0)
    assert seen == [(0, "alert", notes), (None, None, None), (0, None, None)]
    sr = _static_runner(None)
    _, spec = sr.merge_job("2026-10-10")
    plain = sr.alerting(spec)
    sr.cfg = replace(sr.cfg, events_topic=topic)
    published = sr.alerting(spec)
    assert (plain, published["labels"], published["notifications"]) == (spec, {**spec["labels"], "events": "alert"}, notes)


def test_compact_jobs_run_long_on_standard_vms():
    """Both stores' `compact` job: STANDARD even on a spot profile (a reclaimed fold restarts from zero), no retries, and
    `LONG_RUN_S` rather than `MAX_RUN_S`; the interval store's folds `compact_jobs` sorts at a time (`-j`); `compact-r2` and
    every other stage keep the default."""
    r = IvFake(["2026-08-03"], compact_level=1, spot=True, compact_jobs=4).runner(merge_wait=None)

    def shape(spec):
        task = spec["taskGroups"][0]["taskSpec"]
        return (spec["labels"]["stage"], spec["allocationPolicy"]["instances"][0]["policy"]["provisioningModel"], task["maxRetryCount"],
                task["maxRunDuration"])

    iv = r.compact_jobs("2026-08-04")
    sr = _static_runner(1).compact_jobs("2026-10-10")
    assert ([shape(s) for _, s in iv], [shape(s) for _, s in sr]) == (
        [("compact", "STANDARD", 0, f"{ar.LONG_RUN_S}s")], [("compact", "STANDARD", 0, f"{ar.LONG_RUN_S}s"), ("compact-r2", "SPOT", 3, f"{ar.MAX_RUN_S}s")])
    assert iv[0][1]["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1].split("disky_cloud.interval_append ")[1] == (
        f"compact -C level:1 -r -j 4 -M 90GB -p 16 {COMMON} -m /gcs/data")


def test_compact_jobs_publish_their_ends_when_the_profile_names_a_topic():
    """#82 (2): with `events_topic`, the compaction's jobs name it in `notifications`, the last (the pointer's) labelled
    `events: catch-up`, and carry the run's profile for the catch-up; a candidate's (`-N`) only alerts (it publishes no
    pointer, so nothing to catch up); a topicless profile's publish nothing."""
    topic = "projects/p/topics/d-scan-events"

    def ends(r):
        return [(s["labels"]["stage"], s["labels"].get("events"), s.get("notifications"),
                 s["taskGroups"][0]["taskSpec"]["environment"]["variables"].get("INTERVAL_STORE_PROFILE")) for _, s in r.compact_jobs("2026-08-04")]

    r = IvFake(["2026-08-03"], compact_level=1, events_topic=topic).runner(merge_wait=None)
    r.profile_ref = "/app/job/interval-store.json"
    assert ends(r) == [("compact", "catch-up", [{"pubsubTopic": topic, "message": {"type": "JOB_STATE_CHANGED"}}], "/app/job/interval-store.json")]
    r.candidate = True
    assert ends(r) == [("compact", "alert", [{"pubsubTopic": topic, "message": {"type": "JOB_STATE_CHANGED"}}], "/app/job/interval-store.json")]
    assert ends(IvFake(["2026-08-03"], compact_level=1).runner(merge_wait=None)) == [("compact", None, None, None)]


def test_interval_follows_the_successor():
    """A generation compacted since the profile named it: the next run appends to its successor (its own ranges)."""
    f = IvFake(["2026-08-03", "2026-08-06"])
    _two_l0(f)
    f.keys[f"{G1}/successor.json"] = {"gen": "g1.c001"}
    f.keys["interval-store/g1.c001/ranges.json"] = {"k": 4}
    f.keys["interval-store/g1.c001/scans.json"] = {"scans": [{"id": d} for d in ("2026-08-03", "2026-08-04", "2026-08-05")]}
    r = f.runner(dry_run=True)
    r.run("2026-08-06")
    assert (r.p.gen, r.cfg.ranges_gen, [m for m in f.log if "compacted" in m]) == (
        "g1.c001", "g1.c001", ["g1 was compacted into g1.c001 (g1 → g1.c001): appending there"])


def test_static_compact_jobs_split_by_account():
    """The static profile's R2 account differs from the stages': `compact` (GCS only), then `compact-r2` as the R2
    account (no mount); the successor's generation is the runner's next. The drill fold runs a chunk per 6 vCPUs at once
    (`-j 2` on the 16-vCPU machine) unless the profile's `fold_jobs` says otherwise."""
    r = _static_runner(1)
    jobs = r.compact_jobs("2026-10-10")
    assert [(spec["labels"]["stage"], spec["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1],
             spec["allocationPolicy"]["serviceAccount"]["email"]) for _, spec in jobs] == [
        ("compact", _py("static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "2", "-M", "90GB", "-p", "16"), "build@proj"),
        ("compact-r2", _py("static_merge", "compact-r2", "-g", GEN, mount=False), "copy@proj"),
    ]
    r.cfg = replace(r.cfg, fold_jobs=5)
    assert r.compact_jobs("2026-10-10")[0][1]["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1] == _py(
        "static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "5", "-M", "90GB", "-p", "16")
    assert r.with_gen(f"{GEN}.c001").gen == f"{GEN}.c001"
    assert ROOT == f"static-names/{GEN}"


def test_static_compact_jobs_publish_their_ends_when_the_profile_names_a_topic():
    """With `events_topic`, every static-names compaction job names it in `notifications`, labelled `events: alert` (a
    failure alerts; nothing follows a success), a candidate's too (cw's 12-04 candidate fold failed its R2 copy unseen);
    a topicless profile's don't."""
    topic = "projects/p/topics/d-scan-events"

    def ends(r):
        return [(s["labels"]["stage"], s["labels"].get("events"), s.get("notifications")) for _, s in r.compact_jobs("2026-10-10")]

    r = _static_runner(1)
    assert ends(r) == [("compact", None, None), ("compact-r2", None, None)]
    r.cfg = replace(r.cfg, events_topic=topic)
    note = [{"pubsubTopic": topic, "message": {"type": "JOB_STATE_CHANGED"}}]
    assert ends(r) == [("compact", "alert", note), ("compact-r2", "alert", note)]
    r.candidate = True
    assert ends(r) == [("compact", "alert", note), ("compact-r2", "alert", note)]


def test_a_candidate_runners_compact_jobs_pass_n():
    """`runs add -N`: the `compact` job writes a candidate (`-N`), and `compact-r2` copies that candidate (`-N`)."""
    r = _static_runner(1)
    r.candidate = True
    assert [spec["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1] for _, spec in r.compact_jobs("2026-10-10")] == [
        _py("static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "2", "-N", "-M", "90GB", "-p", "16"),
        _py("static_merge", "compact-r2", "-g", GEN, "-N", mount=False),
    ]


def _compact_params(command: str) -> dict:
    """The `static_merge compact` job command `command`'s arguments as `compact` itself parses them (`-b`: the profile's
    bucket, from the job's env)."""
    from disky_cloud.static_merge import compact_cmd

    args = command.split("disky_cloud.static_merge compact ", 1)[1].split()
    return compact_cmd.make_context("compact", ["-b", "data", *args]).params


def test_a_fanned_out_compaction_gets_its_task_count_and_the_profile():
    """`measure_tasks` 3: the compaction runs `-D 3` (not `-F`: `compact_options`' `--read-from`, which refused `3`),
    which `compact` parses as its measure tasks, with the profile inline in `$STATIC_NAMES_PROFILE` (its helper jobs are
    built from it, as the runner's are), which loads back as the runner's own."""
    from disky_cloud.static_profile import load_profile

    r = _static_runner(1)
    r.cfg = replace(r.cfg, measure_tasks=3)
    spec = r.compact_jobs("2026-10-10")[0][1]["taskGroups"][0]["taskSpec"]
    cmd = spec["runnables"][0]["container"]["commands"][1]
    assert cmd == _py("static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "2", "-D", "3", "-M", "90GB", "-p", "16")
    params = _compact_params(cmd)
    assert (params["measure_tasks"], params["anchor_tasks"], params["read_from"]) == (3, 1, "gcs")
    assert load_profile({"STATIC_NAMES_PROFILE": spec["environment"]["variables"]["STATIC_NAMES_PROFILE"]}) == r.cfg


def test_an_anchors_fanned_out_compaction_gets_its_task_count_and_the_profile():
    """`anchor_tasks` 4: the compaction runs `-A 4` (parsed by `compact` as its anchor tasks), with the profile inline
    in `$STATIC_NAMES_PROFILE`, which loads back as the runner's own; with `measure_tasks` too, both flags."""
    from disky_cloud.static_profile import load_profile

    r = _static_runner(1)
    r.cfg = replace(r.cfg, anchor_tasks=4)
    spec = r.compact_jobs("2026-10-10")[0][1]["taskGroups"][0]["taskSpec"]
    cmd = spec["runnables"][0]["container"]["commands"][1]
    assert cmd == _py("static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "2", "-A", "4", "-M", "90GB", "-p", "16")
    params = _compact_params(cmd)
    assert (params["measure_tasks"], params["anchor_tasks"]) == (1, 4)
    assert load_profile({"STATIC_NAMES_PROFILE": spec["environment"]["variables"]["STATIC_NAMES_PROFILE"]}) == r.cfg
    r.cfg = replace(r.cfg, measure_tasks=3)
    assert r.compact_jobs("2026-10-10")[0][1]["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1] == _py(
        "static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "2", "-D", "3", "-A", "4", "-M", "90GB", "-p", "16")


# ── The job: `run_compaction` over local stand-ins of the data bucket ──────


def test_run_compaction_interval(tmp_path):
    """The interval store's job over a store dir (its own mount): not due → nothing; due → the next generation,
    published with its pointer, a rerun idempotent (the successor isn't due); the predecessor kept for the grace."""
    world = make_world(tmp_path / "scans", False)
    store_dir = tmp_path / "store"
    build(world, store_dir, tmp_path / "wb", "g", DATES[1])
    for d in DATES[2:4]:
        add(world, store_dir, tmp_path / "wa", "-t", d, "-C", "none")
    store = Store(str(store_dir))
    c = ic.compactor(RG)
    kw = dict(threads=2, mem=tree_mem(), log=lambda m: None, now=0.0)
    assert ar.run_compaction(store, c, "g", store_dir, tmp_path / "w1", policy=ar.parse_policy("x", "every:3s"), **kw) == {
        "gen": "g", "why": None, "compact": None, "predecessors": []}
    doc = ar.run_compaction(store, c, "g", store_dir, tmp_path / "w2", policy=ar.parse_policy("x", "every:2s"), **kw)
    assert (doc["gen"], doc["why"], doc["compact"]["gen"], doc["compact"]["current"], doc["compact"]["reads"]["source"],
            [(p["gen"], p["deleted"]) for p in doc["predecessors"]]) == ("g", "every 2s: 2 scans past the base", "g.c001", True, f"{store_dir} (mount)",
                                                                         [("g", 0)])
    assert json.loads((store_dir / ist.PREFIX / "CURRENT.json").read_text()) == {"gen": "g.c001"}
    again = ar.run_compaction(store, c, "g", store_dir, tmp_path / "w3", policy=ar.parse_policy("x", "every:2s"), **kw)
    assert (again["gen"], again["compact"]) == ("g.c001", None)


def test_r2_publish_gen_order(monkeypatch):
    """R2: the new generation's files (in parallel), then its liveness files in order, then `compaction.json`, checked;
    then the old generation's `successor.json`; then the store's `CURRENT.json`, last."""
    class Obj:
        def __init__(self, key):
            self.key, self.size = key, 1

    keys = {"p/g.c001/": ["p/g.c001/a.parquet", "p/g.c001/compaction.json", "p/g.c001/scans.json", "p/g.c001/served/b.parquet"],
            "p/g/successor.json": ["p/g/successor.json"], "p/CURRENT.json": ["p/CURRENT.json"]}
    copied: list[list[str]] = []
    monkeypatch.setattr(ar, "r2_objects", lambda bucket, prefixes: [Obj(k) for p in prefixes for k in keys[p]])
    monkeypatch.setattr(ar, "r2_copy", lambda bucket, objs, **kw: copied.append([o.key for o in objs]) or {"copied": len(objs), "bytes": len(objs)})
    monkeypatch.setattr(ar, "r2_missing", lambda objs, **kw: [])
    doc = ar.r2_publish_gen("data", "p", "g.c001", "g", log=lambda m: None)
    assert copied == [["p/g.c001/a.parquet", "p/g.c001/served/b.parquet"], ["p/g.c001/scans.json"], ["p/g.c001/compaction.json"],
                      ["p/g/successor.json"], ["p/CURRENT.json"]]
    assert {k: v for k, v in doc.items() if k != "s"} == {"objects": 4, "copied": 4, "bytes": 4}


def test_run_compaction_static(fixture, tmp_path):  # noqa: F811
    """The static store's job (`static_merge compact`'s) over a store dir: forced (`-K`) with runs, its pointer moved,
    no predecessor pruned (`Compactor.prune` off: readers pin `STATIC_GEN`); the CLI reads the same."""
    from disky_cloud import static_local as sl


    root, scans, _ = fixture
    ids = scan_ids(scans)
    store_dir = tmp_path / "store"
    with _small_groups():
        _build(root, scans, store_dir, tmp_path / "wb", through=ids[2])
        res = CliRunner().invoke(sl.add_cmd, ["-g", "g", "-L", _layout(scans), "-s", str(root), "-o", str(store_dir), "-w", str(tmp_path / "wa"),
                                              "-p", "2", "-M", tree_mem(), "-t", ids[3]], catch_exceptions=False)
        assert res.exit_code == 0, res.output
        doc = ar.run_compaction(Store(str(store_dir)), sk.compactor(), "g", store_dir, tmp_path / "w1", policy=ar.NEVER, force=True, threads=2,
                                mem=tree_mem(), log=lambda m: None)
    assert (doc["why"], doc["compact"]["gen"], doc["compact"]["current"], doc["predecessors"]) == ("forced (-K)", "g.c001", True, [])
    assert json.loads((store_dir / sn.PREFIX / "CURRENT.json").read_text()) == {"gen": "g.c001"}
    assert sorted(p.name for p in (store_dir / sn.PREFIX).iterdir()) == ["CURRENT.json", "g", "g.c001"]


# ── An append landing during a compaction (the fold runs for hours) ─────────


def _racing(c: ar.Compactor, during):
    """`c` with its fold running `during()` after folding: what lands on the old generation meanwhile."""
    def fold(*a, **kw):
        out = c.fold(*a, **kw)
        during()
        return out
    return replace(c, fold=fold)


def _gens(store_dir: Path) -> list[str]:
    """The generations holding any file (a local store's deletes leave empty dirs; a bucket has none)."""
    return sorted(p.name for p in (store_dir / ist.PREFIX).iterdir() if p.is_dir() and any(f.is_file() for f in p.rglob("*")))


def test_compaction_superseded_by_an_append_during_the_fold(tmp_path):
    """A scan appended to the old generation while it was folded: nothing published (no successor, no pointer, the new
    generation deleted, no prune); the next compaction folds it too."""
    world = make_world(tmp_path / "scans", False)
    store_dir = tmp_path / "store"
    build(world, store_dir, tmp_path / "wb", "g", DATES[1])
    for d in DATES[2:4]:
        add(world, store_dir, tmp_path / "wa", "-t", d, "-C", "none")
    store = Store(str(store_dir))
    ar.set_current(store, ist.PREFIX, "g")
    logs: list[str] = []
    kw = dict(threads=2, mem=tree_mem(), log=logs.append, now=0.0, force=True, policy=ar.NEVER)
    race = _racing(ic.compactor(RG), lambda: add(world, store_dir, tmp_path / "wr", "-t", DATES[4], "-C", "none"))
    doc = ar.run_compaction(store, race, "g", store_dir, tmp_path / "w1", **kw)
    newest, runs = ar.store_newest_runs(store, f"{ist.PREFIX}/g")
    assert (doc["compact"]["superseded"], ar.run_scans(runs)[-1], doc["compact"]["scans"], doc["predecessors"]) == (newest, DATES[4], 4, [])
    assert (_gens(store_dir), (store_dir / ist.PREFIX / "g" / ar.SUCCESSOR).exists(), ar.current(store, ist.PREFIX)) == (["g"], False, "g")
    again = ar.run_compaction(store, ic.compactor(RG), "g", store_dir, tmp_path / "w2", **kw)
    assert (again["compact"]["gen"], again["compact"]["scans"], "superseded" in again["compact"]) == ("g.c001", 5, False)
    assert json.loads((store_dir / ist.PREFIX / ar.CURRENT).read_text()) == {"gen": "g.c001"}


def test_compaction_rolls_back_when_an_append_lands_with_its_successor(tmp_path):
    """A scan appended between the compaction's check and its `successor.json`: the check after it finds the scan, so
    the successor record and the new generation are removed again."""
    world = make_world(tmp_path / "scans", False)
    store_dir = tmp_path / "store"
    build(world, store_dir, tmp_path / "wb", "g", DATES[1])
    add(world, store_dir, tmp_path / "wa", "-t", DATES[2], "-C", "none")
    ar.set_current(Store(str(store_dir)), ist.PREFIX, "g")

    class Racing(Store):
        def write_text(self, key: str, text: str) -> None:
            if key.endswith(f"/g/{ar.SUCCESSOR}"):
                add(world, store_dir, tmp_path / "wr", "-t", DATES[3], "-C", "none")
            super().write_text(key, text)

    doc = ar.run_compaction(Racing(str(store_dir)), ic.compactor(RG), "g", store_dir, tmp_path / "w1",
                            threads=2, mem=tree_mem(), log=lambda m: None, now=0.0, force=True, policy=ar.NEVER)
    newest, runs = ar.store_newest_runs(Store(str(store_dir)), f"{ist.PREFIX}/g")
    assert (doc["compact"]["superseded"], ar.run_scans(runs)[-1]) == (newest, DATES[3])
    assert (_gens(store_dir), (store_dir / ist.PREFIX / "g" / ar.SUCCESSOR).exists(), ar.current(Store(str(store_dir)), ist.PREFIX)) == (["g"], False, "g")


# ── A candidate: compacted, published, pointed at only by `promote` ─────────


def _candidate(tmp_path):
    """`g` (a base through DATES[1], DATES[2:4] appended), current; compacted into candidate `g.c001`."""
    world = make_world(tmp_path / "scans", False)
    store_dir = tmp_path / "store"
    build(world, store_dir, tmp_path / "wb", "g", DATES[1])
    for d in DATES[2:4]:
        add(world, store_dir, tmp_path / "wa", "-t", d, "-C", "none")
    store = Store(str(store_dir))
    ar.set_current(store, ist.PREFIX, "g")
    doc = ar.run_compaction(store, ic.compactor(RG), "g", store_dir, tmp_path / "w1", threads=2, mem=tree_mem(), log=lambda m: None, now=0.0, force=True,
                            policy=ar.NEVER, promote=False)
    return world, store_dir, store, doc


def test_a_candidate_points_nothing_until_promoted(tmp_path):
    """`compact -N`: `g.c001` published whole (`candidate.json`, `compaction.json` marked) but no successor, the pointer
    on `g`, nothing pruned; `promote_gen` then moves both."""
    world, store_dir, store, doc = _candidate(tmp_path)
    assert (doc["compact"]["gen"], doc["compact"]["candidate"], doc["compact"]["current"], doc["predecessors"]) == ("g.c001", True, False, [])
    g, c = store_dir / ist.PREFIX / "g", store_dir / ist.PREFIX / "g.c001"
    assert ((g / ar.SUCCESSOR).exists(), ar.current(store, ist.PREFIX), json.loads((c / ar.CANDIDATE).read_text()),
            json.loads((c / ar.COMPACTION).read_text())["candidate"]) == (False, "g", {"from": "g"}, True)
    # appends to the candidate coordinate under its own lease; to `g`, the store's
    assert [ar.coordinator_prefix(store, ist.PREFIX, x) for x in ("g", "g.c001")] == [ist.PREFIX, f"{ist.PREFIX}/g.c001"]
    assert ar.promote_gen(store, ist.PREFIX, "g.c001", log=lambda m: None) == {"from": "g", "gen": "g.c001", "current": True}
    assert (json.loads((g / ar.SUCCESSOR).read_text()), ar.current(store, ist.PREFIX)) == ({"gen": "g.c001"}, "g.c001")
    assert ar.coordinator_prefix(store, ist.PREFIX, "g.c001") == ist.PREFIX
    with pytest.raises(SystemExit) as e:
        ar.promote_gen(store, ist.PREFIX, "g.c001", log=lambda m: None)
    assert str(e.value) == f"{store.root}/{ist.PREFIX}/g: already compacted into g.c001"


def test_promote_wants_the_scans_appended_since_the_fold(tmp_path):
    """A scan appended to `g` after the candidate's fold: `promote_gen` refuses (nothing moved) until it's appended to
    the candidate too; an append to the candidate leaves the pointer on `g`."""
    world, store_dir, store, _ = _candidate(tmp_path)
    add(world, store_dir, tmp_path / "wa", "-t", DATES[4], "-C", "none")
    with pytest.raises(SystemExit) as e:
        ar.promote_gen(store, ist.PREFIX, "g.c001", log=lambda m: None)
    assert str(e.value) == f"g.c001 lacks 1 scan g holds ({DATES[4]}): append it to g.c001 first"
    assert ((store_dir / ist.PREFIX / "g" / ar.SUCCESSOR).exists(), ar.current(store, ist.PREFIX)) == (False, "g")
    add(world, store_dir, tmp_path / "wc", "-g", "g.c001", "-t", DATES[4], "-C", "none")
    assert ar.current(store, ist.PREFIX) == "g"
    assert ar.promote_gen(store, ist.PREFIX, "g.c001", log=lambda m: None) == {"from": "g", "gen": "g.c001", "current": True}
    assert ar.gen_scans(store, f"{ist.PREFIX}/g.c001")[-1] == DATES[4]


def test_promote_checks_r2_for_what_the_appends_copied(tmp_path, monkeypatch):
    """Promote's R2 check (`r2_wanted`) asks for the candidate's base as `compact-r2` copied it, the newest manifest, and
    of each run appended since only its served files (`r2_publish`'s copy), never the run's other files nor the parity
    markers appends write on GCS alone (`verify/`)."""
    world, store_dir, store, _ = _candidate(tmp_path)
    add(world, store_dir, tmp_path / "wc", "-g", "g.c001", "-t", DATES[4], "-C", "none")
    keys = sorted(str(f.relative_to(store_dir)) for f in store_dir.rglob("*") if f.is_file())
    monkeypatch.setattr(ar, "r2_objects", lambda bucket, prefixes, keep=lambda k: True: [
        SimpleNamespace(key=k) for k in keys if k.startswith(tuple(prefixes)) and keep(k)])
    gp = f"{ist.PREFIX}/g.c001"
    newest, runs = ar.store_newest_runs(store, gp)
    run = f"{gp}/{runs[0]['key']}/"
    assert ([r["scans"] for r in runs], newest) == ([[DATES[4]]], f"manifests/{DATES[4]}.json")
    unserved = [k for k in keys if k.startswith(run) and not k.startswith(f"{run}served/")]
    assert unserved != []
    assert [k for k in keys if k.startswith(f"{gp}/verify/")] != []
    base = [k for k in keys if k.startswith(f"{gp}/") and not k.startswith((f"{gp}/manifests/", f"{gp}/deltas/", f"{gp}/verify/"))]
    assert sorted(o.key for o in ar.r2_wanted("b", store, gp, ("served/",), ("verify/",))) == sorted(
        [*base, f"{gp}/{newest}", *(k for k in keys if k.startswith(f"{run}served/"))])


def test_the_static_promote_checks_r2_for_its_runs_served_files_only(monkeypatch):
    """`static_merge promote -r` asks R2 for each run's `R2_SERVED` files, what `r2_publish` copies: a run merged into a
    candidate while it caught up keeps its census and drill state on GCS alone (cw's c005, 12-06: 5 such files refused
    the promote, `static-names/<gen>/deltas/<run>/anchors/census-end.parquet` first)."""
    from disky_cloud import static_merge as sm

    got: dict[str, object] = {}
    monkeypatch.setattr(ar, "promote_gen", lambda store, prefix, gen, **kw: (got.update(gen=gen, **kw), {"gen": gen})[1])
    res = CliRunner().invoke(sm.cli, ["promote", "-r", "-b", "data", "g.c001"], catch_exceptions=False)
    assert (res.exit_code, got) == (0, {"gen": "g.c001", "r2_bucket": "data", "served": sn.R2_SERVED})


def test_a_promoting_compaction_refuses_a_candidate(tmp_path):
    """The scheduled (promoting) compaction of `g` won't replace a waiting candidate `g.c001`."""
    _, store_dir, store, _ = _candidate(tmp_path)
    with pytest.raises(SystemExit) as e:
        ar.run_compaction(store, ic.compactor(RG), "g", store_dir, tmp_path / "w2", threads=2, mem=tree_mem(), log=lambda m: None, now=0.0, force=True,
                          policy=ar.NEVER)
    assert str(e.value) == f"{store.root}/{ist.PREFIX}/g.c001: a candidate generation (`compact -N`): promote it or delete it before compacting g again"
    assert ((store_dir / ist.PREFIX / "g" / ar.SUCCESSOR).exists(), ar.current(store, ist.PREFIX)) == (False, "g")


def test_r2_publish_gen_candidate_skips_the_pointers(monkeypatch):
    """A candidate's R2 copy: the generation, no `successor.json`, no `CURRENT.json`."""
    class Obj:
        def __init__(self, key):
            self.key, self.size = key, 1

    keys = {"p/g.c001/": ["p/g.c001/a.parquet", "p/g.c001/compaction.json", "p/g.c001/scans.json"]}
    copied: list[list[str]] = []
    monkeypatch.setattr(ar, "r2_objects", lambda bucket, prefixes: [Obj(k) for p in prefixes for k in keys[p]])
    monkeypatch.setattr(ar, "r2_copy", lambda bucket, objs, **kw: copied.append([o.key for o in objs]) or {"copied": len(objs), "bytes": len(objs)})
    monkeypatch.setattr(ar, "r2_missing", lambda objs, **kw: [])
    ar.r2_publish_gen("data", "p", "g.c001", "g", promote=False, log=lambda m: None)
    assert copied == [["p/g.c001/a.parquet"], ["p/g.c001/scans.json"], ["p/g.c001/compaction.json"]]


def test_publish_scan_never_into_a_compacted_generation(tmp_path):
    """An append whose generation has a successor is refused before its manifest; one whose successor appears while it
    publishes fails after (its rerun appends to the successor)."""
    new = {"key": "runs/s2", "scans": ["s2"]}
    doc = lambda prev, runs: {"runs": runs}  # noqa: E731
    store = ar.LocalRunStore(tmp_path / "g", tmp_path / "scratch", gen="g")
    store.create("manifests/s1.json", json.dumps({"runs": [{"key": "runs/s1", "scans": ["s1"], "level": 0}]}))
    store.create(ar.SUCCESSOR, json.dumps({"gen": "g.c001"}))
    with pytest.raises(SystemExit) as e:
        ar.publish_scan(store, "s2", new, doc, lambda runs: [])
    assert (str(e.value), store.exists("manifests/s2.json")) == (
        "not publishing manifests/s2.json: generation g was compacted (successor.json); the rerun appends to its successor", False)

    class Racing(ar.LocalRunStore):
        def create(self, key: str, text: str) -> None:
            super().create(key, text)
            super().create(ar.SUCCESSOR, json.dumps({"gen": "h.c001"}))

    racing = Racing(tmp_path / "h", tmp_path / "scratch", gen="h")
    with pytest.raises(SystemExit) as e:
        ar.publish_scan(racing, "s2", new, doc, lambda runs: [])
    assert str(e.value) == ("manifests/s2.json published while generation h was compacted (successor.json appeared): when the "
                            "compaction kept its successor, that lacks scan s2; the rerun appends it there")


def test_compact_now_skips_the_due_carries():
    """`-K` with a carry due: the compaction folds every run, so the merge stage submits no carry (gcs, 2026-10-22: an L3
    static carry's drill tier spilled 1.2 TiB and failed, then held the forced compaction behind its retries)."""
    f = IvFake(["2026-08-03"], compact_level=5)
    _two_l0(f)
    r = f.runner(merge_wait=None)
    r.compact_now = True
    r.carries()
    assert (f.calls(), [m for m in f.log if m.startswith("merge")]) == (
        [("compact", f"compact -C level:5 -K -r -j 1 -M 90GB -p 16 {COMMON} -m /gcs/data")],
        ["merge: compaction forced (-K): it folds every run, so the due carries are skipped (1 merge)"])


def test_a_due_compaction_skips_the_due_carries():
    """A compaction due under the policy with a carry also due: the compaction folds every run, so no carry is submitted.
    Carries first, a scan step's detached carry (`merge_wait` 0) left the merge stage before the compaction (gcs,
    2026-11-25 and 11-26: an L4 carry each run, and the level 5 fold never submitted)."""
    f = IvFake(["2026-08-03"], compact_level=2)
    runs = [{"key": "deltas/2026-08-02_2026-08-03", "first": "2026-08-02", "last": "2026-08-03", "level": 1, "scans": ["2026-08-02", "2026-08-03"]},
            *({"key": f"deltas/{d}", "first": d, "last": d, "level": 0, "scans": [d]} for d in ("2026-08-04", "2026-08-05"))]
    f.keys[f"{G1}/manifests/2026-08-05.json"] = {"date": "2026-08-05", "runs": runs}
    r = f.runner(merge_wait=0)
    r.carries()
    assert (f.calls(), [m for m in f.log if m.startswith("merge")]) == (
        [("compact", f"compact -C level:2 -r -j 1 -M 90GB -p 16 {COMMON} -m /gcs/data")],
        ["merge: level 2 is due: compact into a new base generation (carries stop below it)",
         "merge: the due compaction folds every run, so the due carries are skipped (1 merge)"])


def test_defer_compaction_reports_it_and_submits_nothing():
    """`-D` (a scan's step with `compact_cmd`): a due compaction is reported (`deferred`, its reason) and not submitted, so
    the scan's task never waits out the fold; the caller runs `runs merge` apart."""
    f = IvFake(["2026-08-03"], compact_level=1)
    _two_l0(f)
    r = f.runner(merge_wait=None)
    r.defer_compaction = True
    r.carries()
    why = "level 1: two runs at level 0 (deltas/2026-08-04, deltas/2026-08-05)"
    assert (f.calls(), r.compaction, r.deferred, [m for m in f.log if m.startswith("compact")]) == (
        [], why, why, [f"compact: {why}: deferred (`-D`), for the caller to run on its own"])


def test_the_fan_outs_helper_job_is_a_real_stage_job_named_by_the_compactions_scan():
    """`helper_job` through the static runner's own `job()` (not a fake submitter: c001's race failed there, its plan's
    key passed as the scan id): stage `measure`, named and labelled by the compaction's newest scan, `n` tasks of
    `measure-shard` over the plan, on the `measure` stage's machine, no mount."""
    import re

    from disky_cloud.append_runner import duckdb_args
    from disky_cloud.static_merge import helper_job

    r = _static_runner(1)
    name, spec = helper_job(r, "gs://scr/static-names/compact-checkpoints/g.c001/abc/fold", "measured/plan-2.json", 15, "c0de", "2026-10-23T0702")
    assert re.fullmatch(r"[a-z0-9-]+-measure-2026-10-23-0702-\d{6}", name), name
    v = spec["taskGroups"][0]["taskSpec"]["environment"]["variables"]
    assert {k: v.get(k) for k in ("DT_RECORD_SCAN", "DT_RECORD_GEN", "DT_JOB_NAME")} == {"DT_RECORD_SCAN": "2026-10-23T0702",
                                                                                    "DT_RECORD_GEN": f"static-names/{r.cfg.gen}", "DT_JOB_NAME": name}
    group = spec["taskGroups"][0]
    assert (spec["labels"]["stage"], group["taskCount"], group["taskSpec"]["runnables"][0]["container"]["commands"][1]) == (
        "measure", 15, _py("static_merge", "measure-shard", "-c", "gs://scr/static-names/compact-checkpoints/g.c001/abc/fold", "-P", "measured/plan-2.json",
                           "-V", "c0de", *duckdb_args(r.cfg.machine_for("measure")), mount=False))


def test_the_fold_fan_outs_helper_job_is_a_real_stage_job_named_by_the_compactions_scan():
    """`fold_helper_job` through the static runner's own `job()` (no fake submitter): stage `fold-shard`, named and
    labelled by the compaction's newest scan (never the plan's key), `n` tasks of `fold-shard` over the plan on the
    stage's machine and local SSD (the profile's `machines` / `ssd_gbs` entries), `fold_jobs` units at a time, no
    mount, spot with retries, recorded under the scan; the arguments parse back through `fold-shard`'s own command."""
    import re

    from disky_cloud.append_runner import duckdb_args
    from disky_cloud.static_merge import FOLD_STAGE, fold_helper_job, fold_shard_cmd

    r = _static_runner(1)
    r.cfg = replace(r.cfg, machines={**r.cfg.machines, FOLD_STAGE: "n2-highmem-32"}, ssd_gbs={**r.cfg.ssd_gbs, FOLD_STAGE: 1500})
    url = "gs://scr/static-names/compact-checkpoints/g.c001/abc/fold"
    name, spec = fold_helper_job(r, url, "folded/plan-2.json", 15, "c0de", "2026-10-23T0702")
    assert re.fullmatch(r"[a-z0-9-]+-fold-shard-2026-10-23-0702-\d{6}", name), name
    group = spec["taskGroups"][0]
    policy = spec["allocationPolicy"]["instances"][0]["policy"]
    cmd = group["taskSpec"]["runnables"][0]["container"]["commands"][1]
    assert (spec["labels"]["stage"], group["taskCount"], cmd, policy["machineType"], policy["provisioningModel"], policy["disks"][0]["newDisk"]["sizeGb"],
            group["taskSpec"]["maxRetryCount"]) == (
        FOLD_STAGE, 15, _py("static_merge", "fold-shard", "-c", url, "-P", "folded/plan-2.json", "-V", "c0de", "-j", "5", *duckdb_args("n2-highmem-32"),
                            mount=False), "n2-highmem-32", "SPOT", "1500", 3)
    v = group["taskSpec"]["environment"]["variables"]
    assert {k: v.get(k) for k in ("DT_RECORD_SCAN", "DT_RECORD_GEN", "DT_JOB_NAME")} == {"DT_RECORD_SCAN": "2026-10-23T0702",
                                                                                    "DT_RECORD_GEN": f"static-names/{r.cfg.gen}", "DT_JOB_NAME": name}
    args = cmd.split("disky_cloud.static_merge fold-shard ", 1)[1].split()
    params = fold_shard_cmd.make_context("fold-shard", args).params
    assert params == {"checkpoint": url, "index": None, "jobs": 5, "mem": "180GB", "threads": 32, "plan": "folded/plan-2.json", "tmp": "/stage/tmp/fold-shard",
                      "code": "c0de"}


def test_a_fold_fanned_out_compaction_gets_its_task_count_and_the_profile():
    """`fold_tasks` 3: the compaction runs `-L 3`, which `compact` parses as its fold tasks (no collision with its other
    options or `compact_options`'), with the profile inline in `$STATIC_NAMES_PROFILE`, which loads back as the
    runner's own; with every fan-out on, all three flags."""
    from disky_cloud.static_profile import load_profile

    r = _static_runner(1)
    r.cfg = replace(r.cfg, fold_tasks=3)
    spec = r.compact_jobs("2026-10-10")[0][1]["taskGroups"][0]["taskSpec"]
    cmd = spec["runnables"][0]["container"]["commands"][1]
    assert cmd == _py("static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "2", "-L", "3", "-M", "90GB", "-p", "16")
    params = _compact_params(cmd)
    assert (params["fold_tasks"], params["measure_tasks"], params["anchor_tasks"], params["jobs"]) == (3, 1, 1, 2)
    assert load_profile({"STATIC_NAMES_PROFILE": spec["environment"]["variables"]["STATIC_NAMES_PROFILE"]}) == r.cfg
    assert load_profile({"STATIC_NAMES_PROFILE": "", "STATIC_NAMES_FOLD_TASKS": "4"}).fold_tasks == 4
    r.cfg = replace(r.cfg, measure_tasks=2, anchor_tasks=4)
    cmd = r.compact_jobs("2026-10-10")[0][1]["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1]
    assert cmd == _py("static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "2", "-D", "2", "-A", "4", "-L", "3", "-M", "90GB", "-p", "16")
    params = _compact_params(cmd)
    assert (params["fold_tasks"], params["measure_tasks"], params["anchor_tasks"]) == (3, 2, 4)


def test_a_profiles_keep_is_the_compactions_k():
    """`keep` 1024: the compaction runs `-k 1024`, which `compact` parses as its new generation's K; unset, no `-k` (the
    generation's K). `STATIC_NAMES_KEEP` sets it too."""
    from disky_cloud.static_profile import load_profile

    r = _static_runner(1)
    plain = r.compact_jobs("2026-10-10")[0][1]["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1]
    r.cfg = replace(r.cfg, keep=1024)
    cmd = r.compact_jobs("2026-10-10")[0][1]["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1]
    assert (plain, cmd) == (_py("static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "2", "-M", "90GB", "-p", "16"),
                            _py("static_merge", "compact", "-g", GEN, "-S", "scr", "-C", "level:1", "-j", "2", "-k", "1024", "-M", "90GB", "-p", "16"))
    assert (_compact_params(plain)["keep"], _compact_params(cmd)["keep"]) == (None, 1024)
    assert load_profile({"STATIC_NAMES_PROFILE": "", "STATIC_NAMES_KEEP": "1024"}).keep == 1024


def test_the_anchors_fan_outs_helper_job_is_a_real_stage_job_named_by_the_compactions_scan():
    """`anchor_helper_job` through the static runner's own `job()` (no fake submitter): stage `anchor-shard`, named and
    labelled by the compaction's newest scan (never the plan's key), `n` tasks of `anchor-shard` over the plan, on the
    `anchor-shard` stage's machine (the profile's `machines` entry when set), no mount, spot with retries."""
    import re

    from disky_cloud.append_runner import duckdb_args
    from disky_cloud.static_merge import ANCHOR_STAGE, anchor_helper_job

    r = _static_runner(1)
    r.cfg = replace(r.cfg, machines={**r.cfg.machines, ANCHOR_STAGE: "n2-highmem-32"}, ssd_gbs={**r.cfg.ssd_gbs, ANCHOR_STAGE: 1500})
    url = "gs://scr/static-names/compact-checkpoints/g.c001/abc"
    name, spec = anchor_helper_job(r, url, "anchored/plan-1.json", 7, "c0de", "2026-10-23T0702")
    assert re.fullmatch(r"[a-z0-9-]+-anchor-shard-2026-10-23-0702-\d{6}", name), name
    group = spec["taskGroups"][0]
    assert (spec["labels"]["stage"], group["taskCount"], group["taskSpec"]["runnables"][0]["container"]["commands"][1],
            spec["allocationPolicy"]["instances"][0]["policy"]["machineType"], spec["allocationPolicy"]["instances"][0]["policy"]["provisioningModel"],
            group["taskSpec"]["maxRetryCount"]) == (
        ANCHOR_STAGE, 7, _py("static_merge", "anchor-shard", "-c", url, "-P", "anchored/plan-1.json", "-V", "c0de", *duckdb_args("n2-highmem-32"),
                             mount=False), "n2-highmem-32", "SPOT", 3)
    assert duckdb_args("n2-highmem-32") == ["-M", "180GB", "-p", "32"]
