"""Candidate compactions (specs/candidate-compaction.md): a candidate's fold holds the compaction lease marked `candidate`
(another compaction waits, appends don't), a whole candidate is never folded again, and `Runner.adopt` catches it up
under its own coordinator lease, then promotes it under the source's, catching up again when a scan lands meanwhile."""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from disky_cloud import append_runner as ar
from disky_cloud.static_profile import Profile

from test_append_runner import Clock
from test_compact_level import _static_runner
from test_static_runner import GEN, _py

P = "p"
OLD, NEW = "g", "g.c001"
S1, S2, S3, S4 = "2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"


def _run(d: str) -> dict:
    return {"key": f"deltas/{d}", "first": d, "last": d, "level": 0, "scans": [d]}


class Mini(ar.Runner):
    """`append_runner.Runner` over a dict store: an append (`one`) writes the scan's manifest, the promote job writes the
    source's `successor.json`."""
    store_prefix = P
    job_prefix = "t"

    def one(self, d: str) -> None:
        keys = self.manifests()
        runs = self.read_json(keys[-1])["runs"] if keys else []
        self.events.append(("append", self.p.gen, d))
        self.store[f"{self.root}/manifests/{d}.json"] = {"date": d, "runs": [*runs, _run(d)]}

    def with_gen(self, gen: str) -> Profile:
        return replace(self.cfg, gen=gen)

    def promote_jobs(self, scan: str, old: str, new: str) -> list[tuple[str, dict]]:
        return [(f"t-promote-{new}", {"labels": {"stage": "promote"}, "old": old, "new": new, "scan": scan})]


class World:
    """The store (`keys`: key → JSON), the published scans, and what ran (`events`): appends, lease takes and releases,
    jobs. `busy[prefix]`: how many more takes of that coordinator lease raise `Busy`; `on_busy`: run at each."""

    def __init__(self, base: list[str], old_runs: list[str]):
        self.keys: dict = {f"{P}/{g}/scans.json": {"scans": [{"id": s} for s in base]} for g in (OLD, NEW)}
        self.keys[f"{P}/{NEW}/{ar.CANDIDATE}"] = {"from": OLD}
        self.keys[f"{P}/{NEW}/{ar.COMPACTION}"] = {"from": OLD}
        for i, d in enumerate(old_runs):
            self.keys[f"{P}/{OLD}/manifests/{d}.json"] = {"date": d, "runs": [_run(x) for x in old_runs[:i + 1]]}
        self.published = [*base, *old_runs]
        self.events: list[tuple] = []
        self.busy: dict[str, int] = {}
        self.on_busy = lambda: None
        self.sleeps: list[float] = []
        #: The promote job fails (`JobFailed`: R2 lacks a file of the candidate, which the coordinator can't see).
        self.refuse = False
        #: The promote job fails after GCS moved (`promote -r`'s R2 pointers).
        self.fail_after = False
        self.logs: list[str] = []

    def land(self, scan: str) -> None:
        """A scan's append to the source (as a scan's own step makes it)."""
        keys = sorted(k for k in self.keys if k.startswith(f"{P}/{OLD}/manifests/"))
        runs = self.keys[keys[-1]]["runs"] if keys else []
        self.keys[f"{P}/{OLD}/manifests/{scan}.json"] = {"date": scan, "runs": [*runs, _run(scan)]}
        self.published.append(scan)

    def runner(self, cls: type[Mini] | None = None, **kw) -> Mini:
        store = SimpleNamespace(exists=lambda k: k in self.keys, read_json=lambda k: self.keys[k])

        @contextmanager
        def lease():
            prefix = ar.coordinator_prefix(store, P, r.cfg.gen)
            if self.busy.get(prefix, 0) > 0:
                self.busy[prefix] -= 1
                self.events.append(("busy", prefix))
                self.on_busy()
                raise ar.Busy("the coordinator lease is held by scan-x", lease="coordinator")
            self.events.append(("lock", prefix))
            try:
                yield lambda: None
            finally:
                self.events.append(("unlock", prefix))

        def run_job(name: str, spec: dict, wait: float | None = None) -> None:
            self.events.append(("job", name, wait))
            if spec.get("pointers"):
                # the R2 account's job moving R2's pointers after the GCS promote, failing
                raise ar.JobFailed(f"Batch job {name}: FAILED")
            if "new" not in spec:
                # the candidate's R2 copy, submitted and not waited on (as `BatchRunner` with `wait=0`)
                raise ar.StillRunning(f"Batch job {name}: still running after 0s")
            if self.refuse:
                raise ar.JobFailed(f"Batch job {name}: FAILED")
            self.keys[f"{P}/{spec['old']}/{ar.SUCCESSOR}"] = {"gen": spec["new"]}
            if self.fail_after:
                raise ar.JobFailed(f"Batch job {name}: FAILED")

        cfg = Profile(name="t", layouts=("x/{id}",), gen=OLD, project="proj", region="r", image="img", sa="sa", bucket="b", scratch="s", hex_runs="off")
        r = (cls or Mini)(cfg=cfg, exists=lambda k: k in self.keys, count=lambda p, s: 0, read_json=lambda k: self.keys[k],
                          published=lambda layouts, start: [s for s in self.published if s >= start], run_job=run_job, prepare=lambda d: None,
                          prune=lambda d: None, list_keys=lambda prefix: [k for k in self.keys if k.startswith(prefix)], merge=False,
                          log=self.logs.append, coordination=lease, **kw)
        r.store, r.events = self.keys, self.events
        return r

    def adopt(self, r: Mini, **kw) -> dict | None:
        return r.adopt(sleep=self.sleeps.append, **kw)


def test_adopt_catches_the_candidate_up_then_promotes_under_the_sources_lease():
    """Two scans landed on `g` during the fold: appended to `g.c001` under its own lease, then the promote job under
    `g`'s (the one every scan's append holds), the runner on `g.c001` after."""
    w = World([S1], [S2, S3])
    r = w.runner()
    assert w.adopt(r) == {"from": OLD, "gen": NEW, "rounds": 1, "appended": [S2, S3], "promoted": True}
    assert w.events == [("lock", f"{P}/{NEW}"), ("append", NEW, S2), ("append", NEW, S3), ("unlock", f"{P}/{NEW}"),
                        ("lock", P), ("job", f"t-promote-{NEW}", None), ("unlock", P)]
    assert (w.keys[f"{P}/{OLD}/{ar.SUCCESSOR}"], r.p.gen, r.candidate, r.defer_compaction) == ({"gen": NEW}, NEW, False, False)


def test_a_scan_landing_while_the_source_is_held_is_caught_up_next_round():
    """The source's lease is held by a scan's append (Busy: retried after `poll_s`), which lands `s4`: the next round
    appends it to the candidate before promoting."""
    w = World([S1], [S2])
    w.busy[P] = 1
    w.on_busy = lambda: w.land(S4)
    r = w.runner()
    assert w.adopt(r, poll_s=60) == {"from": OLD, "gen": NEW, "rounds": 2, "appended": [S2, S4], "promoted": True}
    assert w.events == [("lock", f"{P}/{NEW}"), ("append", NEW, S2), ("unlock", f"{P}/{NEW}"), ("busy", P),
                        ("lock", P), ("unlock", P),
                        ("lock", f"{P}/{NEW}"), ("append", NEW, S4), ("unlock", f"{P}/{NEW}"),
                        ("lock", P), ("job", f"t-promote-{NEW}", None), ("unlock", P)]
    assert w.sleeps == [60]


def test_adopt_gives_up_when_the_source_stays_held():
    """`wait_s` spent waiting on the source's lease: nothing promoted, the runner still on `g` (a later adopt resumes)."""
    w = World([S1], [S2])
    w.busy[P] = 99
    r = w.runner()
    assert w.adopt(r, poll_s=300, wait_s=600) == {"from": OLD, "gen": NEW, "rounds": 1, "appended": [S2], "promoted": False}
    assert (w.sleeps, f"{P}/{OLD}/{ar.SUCCESSOR}" in w.keys, r.p.gen) == ([300, 300], False, OLD)


def test_a_caught_up_candidate_is_promoted_without_appends():
    w = World([S1, S2], [])
    assert w.adopt(w.runner()) == {"from": OLD, "gen": NEW, "rounds": 1, "appended": [], "promoted": True}
    assert w.events == [("lock", P), ("job", f"t-promote-{NEW}", None), ("unlock", P)]


@pytest.mark.parametrize("drop, why", [(ar.COMPACTION, "its fold didn't finish"), (ar.CANDIDATE, "not a candidate")])
def test_no_whole_candidate_no_adoption(drop, why):
    """A candidate whose fold died (no `compaction.json`), or a next generation that isn't one: nothing to adopt."""
    w = World([S1], [S2])
    del w.keys[f"{P}/{NEW}/{drop}"]
    r = w.runner()
    assert (r.whole_candidate(), w.adopt(r), w.events) == (None, None, [])


def test_a_whole_candidate_is_never_folded_again():
    """The compaction stage on `g` with `g.c001` whole: nothing submitted (a fold would replace it), however due."""
    w = World([S1], [S2])
    r = w.runner()
    r.compact_jobs = lambda scan: pytest.fail("folded again")
    r.compact_stage(S2)
    assert w.events == []


def test_a_candidates_compaction_lease_holds_off_compactions_not_appends(tmp_path):
    """`compaction_lease(candidate=True)`: its record says so; another compaction is refused, an append's check
    (`compaction_holds(appends=True)`) passes it, and a promoting compaction's lease still holds appends off."""
    file, clock = ar.LocalLeaseFile(tmp_path / "l.json"), Clock()
    with ar.compaction_lease(file, "g", holder="job-c", now=clock, candidate=True):
        assert (json.loads((tmp_path / "l.json").read_text())["candidate"], ar.compaction_holds(file, "g", clock(), appends=True),
                ar.compaction_holds(file, "g", clock())["holder"]) == (True, None, "job-c")
        with pytest.raises(ar.Busy):
            with ar.compaction_lease(file, "g", holder="job-d", now=clock):
                pass
    with ar.compaction_lease(file, "g", holder="job-e", now=clock):
        assert ("candidate" in json.loads((tmp_path / "l.json").read_text()), ar.compaction_holds(file, "g", clock(), appends=True)["holder"]) == (
            False, "job-e")


def test_the_static_promote_jobs():
    """One `promote -r` job as the stages' account when it holds the R2 credentials; else `promote` (GCS), then the R2
    account's `compact-r2` from the source (its chain's pointers)."""
    def commands(r):
        return [(s["labels"]["stage"], s["allocationPolicy"]["serviceAccount"]["email"], s["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1])
                for _, s in r.promote_jobs("2026-10-10", GEN, f"{GEN}.c001")]

    r = _static_runner(1)
    assert commands(r) == [("promote", "build@proj", _py("static_merge", "promote", f"{GEN}.c001", mount=False)),
                           ("compact-r2", "copy@proj", _py("static_merge", "compact-r2", "-g", GEN, mount=False))]
    topic = "projects/p/topics/d-scan-events"
    r.cfg = replace(r.cfg, events_topic=topic)
    # the R2 pointers' job alerts on a failure (GCS has promoted: no later run submits it again); `promote` doesn't (its
    # refusal is `adopt`'s to heal, each run)
    assert [(s["labels"]["stage"], s["labels"].get("events"), s.get("notifications")) for _, s in r.promote_jobs("2026-10-10", GEN, f"{GEN}.c001")] == [
        ("promote", None, None), ("compact-r2", "alert", [{"pubsubTopic": topic, "message": {"type": "JOB_STATE_CHANGED"}}])]
    r.cfg = replace(r.cfg, r2_sa=r.cfg.sa)
    assert commands(r) == [("promote", "build@proj", _py("static_merge", "promote", "-r", f"{GEN}.c001", mount=False))]


class Healing(Mini):
    """`Mini` whose candidate has an R2 copy job (`candidate_r2_job`)."""

    def candidate_r2_job(self, scan: str, old: str, new: str) -> tuple[str, dict]:
        return ar.candidate_job_id(self.job_prefix, "compact-r2", new), {"labels": {"stage": "compact-r2"}}


COPY = "t-compact-r2-g-c001"
REFUSED = f"Batch job t-promote-{NEW}: FAILED"


@pytest.mark.parametrize("copy, jobs, last", [
    (f"{COPY} gone", [("job", COPY, 0)],
     f"adopt: {REFUSED}; submitted {COPY}, {NEW}'s R2 copy (`promote` refuses while R2 lacks a file of it): a later run promotes {NEW}"),
    (None, [], f"adopt: {REFUSED}; {NEW}'s R2 copy {COPY} is still running: a later run promotes {NEW}"),
    (f"{COPY} FAILED", [], f"adopt: {REFUSED}; {NEW}'s R2 copy {COPY} ended FAILED: awaiting a retry by hand (under a new id)"),
    (f"{COPY} CANCELLED", [], f"adopt: {REFUSED}; {NEW}'s R2 copy {COPY} ended CANCELLED: awaiting a retry by hand (under a new id)"),
])
def test_a_failed_promote_leaves_the_candidate_to_its_r2_copy(copy, jobs, last):
    """The promote job failed (`promote_gen` refuses while R2 lacks a file of the candidate: cw's 12-04 fold copied none of
    it, and seven coordinators failed on it): the candidate's R2 copy, by its one id, submitted when there's none yet (not
    waited on); while it runs, or once it failed (its own Batch events alerted), nothing more. Unpromoted, nothing raised:
    a later run's promote finds R2 whole."""
    w = World([S1, S2], [])
    w.refuse = True
    asked: list = []
    r = w.runner(Healing, job_ended=lambda name, region: asked.append((name, region)) or copy)
    assert w.adopt(r) == {"from": OLD, "gen": NEW, "rounds": 1, "appended": [], "promoted": False}
    assert (w.events, asked, w.logs[-1], r.p.gen) == ([("lock", P), ("job", f"t-promote-{NEW}", None), *jobs, ("unlock", P)], [(COPY, "r")], last, OLD)


@pytest.mark.parametrize("cls", [Mini, Healing])
def test_a_failed_promote_with_nothing_to_copy_raises(cls):
    """`Mini` has no R2 copy job; `Healing`'s succeeded, so R2 holds the candidate and its promote failed for another
    reason, which nobody has been told: raised, the source's lease let go, the runner still on the source."""
    w = World([S1, S2], [])
    w.refuse = True
    r = w.runner(cls, job_ended=lambda name, region: f"{name} SUCCEEDED")
    with pytest.raises(ar.JobFailed) as e:
        w.adopt(r)
    assert (str(e.value), w.events, r.p.gen) == (REFUSED, [("lock", P), ("job", f"t-promote-{NEW}", None), ("unlock", P)], OLD)


class TwoJobs(Healing):
    """`Healing` whose promote is two jobs: `promote` (GCS), then the R2 account's, moving R2's pointers."""

    def promote_jobs(self, scan: str, old: str, new: str) -> list[tuple[str, dict]]:
        return [*super().promote_jobs(scan, old, new), (f"t-pointers-{new}", {"labels": {"stage": "compact-r2"}, "pointers": True})]


@pytest.mark.parametrize("cls, jobs, failed", [
    (Healing, [f"t-promote-{NEW}"], REFUSED),
    (TwoJobs, [f"t-promote-{NEW}", f"t-pointers-{NEW}"], f"Batch job t-pointers-{NEW}: FAILED"),
])
def test_a_failure_after_gcs_promoted_raises_and_copies_nothing(cls, jobs, failed):
    """GCS moved (the source's successor record written), then R2's pointers failed: in `promote -r`'s own job, or in the
    R2 account's job after `promote`. Raised, no R2 copy looked up or submitted: the next run follows the successor and
    finds no candidate, so nothing else would move R2's pointers (its readers would stay on the source, which gets no
    appends)."""
    w = World([S1, S2], [])
    w.fail_after = cls is Healing
    r = w.runner(cls, job_ended=lambda name, region: pytest.fail(f"{name} looked up"))
    with pytest.raises(ar.JobFailed) as e:
        w.adopt(r)
    assert (str(e.value), w.events, w.keys[f"{P}/{OLD}/{ar.SUCCESSOR}"]) == (
        failed, [("lock", P), *(("job", j, None) for j in jobs), ("unlock", P)], {"gen": NEW})


def test_a_candidates_job_id_is_its_generation_as_a_label():
    assert ar.candidate_job_id("sn", "compact-r2", "2026-10-15cw.c005") == "sn-compact-r2-2026-10-15cw-c005"
    with pytest.raises(ValueError) as e:
        ar.candidate_job_id("sn", "compact-r2", "x" * 50)
    assert str(e.value) == (f"Batch job id 'sn-compact-r2-{'x' * 50}': at most 63 characters, a lowercase letter first, then lowercase "
                            "letters, digits and '-', not ending in '-'")


def test_the_static_candidates_r2_copy_job():
    """`compact-r2 -g SOURCE -N` as the R2 account, named for the candidate; with the profile's `events_topic`, its failure
    alerts (`events: alert`)."""
    topic = "projects/p/topics/d-scan-events"
    r = _static_runner(1)

    def copy():
        name, s = r.candidate_r2_job("2026-10-10", GEN, f"{GEN}.c001")
        return (name, s["labels"]["stage"], s["allocationPolicy"]["serviceAccount"]["email"],
                s["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1], s["labels"].get("events"), s.get("notifications"))

    job = (f"sn-compact-r2-{GEN}-c001", "compact-r2", "copy@proj", _py("static_merge", "compact-r2", "-g", GEN, "-N", mount=False))
    assert copy() == (*job, None, None)
    r.cfg = replace(r.cfg, events_topic=topic)
    assert copy() == (*job, "alert", [{"pubsubTopic": topic, "message": {"type": "JOB_STATE_CHANGED"}}])


def test_another_adopter_holding_the_candidate_stands_this_one_down():
    """The candidate's own lease held (another coordinator catching it up): this adopt returns unpromoted, no error."""
    w = World([S1], [S2])
    w.busy[f"{P}/{NEW}"] = 1
    r = w.runner()
    assert (w.adopt(r), w.events, r.p.gen) == (
        {"from": OLD, "gen": NEW, "rounds": 1, "appended": [], "promoted": False}, [("busy", f"{P}/{NEW}")], OLD)
