"""`dt-cloud batch-events`: a Batch state-change push → reconcile + converge on a terminal state, nothing otherwise."""

import base64
import json

from disky_cloud import scan_runs
import pytest

from disky_cloud.batch import unalerted
from disky_cloud.batch_events import catch_all, catch_up_id, catch_up_spec, compaction, handle, job_ref, post, scan_ended, site_origins, site_refresh
from disky_cloud.d1_schema import table_ddl


def push(attrs: dict | None, data: bytes = b"", mid: str = "m1") -> bytes:
    msg: dict = {"data": base64.b64encode(data).decode(), "messageId": mid}
    if attrs is not None:
        msg["attributes"] = attrs
    return json.dumps({"message": msg, "subscription": "projects/p/subscriptions/s"}).encode()


def changed(state: str, uid: str = "gcs-usage-snapshot-abc") -> dict:
    return {"Type": "JOB_STATE_CHANGED", "JobUID": uid, "JobName": f"projects/p/locations/r/jobs/{uid}", "NewJobState": state}


def run(body: bytes, fail: bool = False) -> tuple[int, list[dict]]:
    seen: list[dict] = []

    def act(attrs):
        seen.append(dict(attrs))
        if fail:
            raise RuntimeError("D1 down")
        return "acted"

    return handle(body, act), seen


def test_a_terminal_state_reconciles_and_converges():
    for state in ("SUCCEEDED", "FAILED", "CANCELLED"):
        assert run(push(changed(state))) == (204, [changed(state)])


def test_other_changes_are_acked_untouched():
    assert run(push(changed("RUNNING"))) == (204, [])
    assert run(push(changed("CANCELLATION_IN_PROGRESS"))) == (204, [])
    assert run(push({"Type": "TASK_STATE_CHANGED", "NewJobState": "FAILED"})) == (204, [])
    assert run(push(None)) == (204, [])


def test_a_failing_action_is_redelivered():
    assert run(push(changed("CANCELLED")), fail=True) == (500, [changed("CANCELLED")])


def test_a_body_that_isnt_a_push_is_refused():
    assert run(b"not json") == (400, [])
    assert run(json.dumps({"nope": 1}).encode()) == (400, [])
    assert run(json.dumps({"message": {"data": "!!"}}).encode()) == (400, [])


def test_each_delivery_logs_what_its_action_did(monkeypatch):
    """The action's own line: a job another handler answered (`catch_all`'s "nothing to do") isn't logged as reconciled."""
    from disky_cloud import batch_events

    logged = []
    monkeypatch.setattr(batch_events, "err", logged.append)  # bound to the import's stderr: neither capsys nor capfd sees it
    assert handle(push(changed("SUCCEEDED")), lambda attrs: "job x SUCCEEDED: nothing to do") == 204
    assert handle(push(changed("RUNNING"), mid="m2"), lambda attrs: "unreached") == 204
    assert logged == [
        "batch-events: message m1: projects/p/locations/r/jobs/gcs-usage-snapshot-abc JOB_STATE_CHANGED → SUCCEEDED: job x SUCCEEDED: nothing to do",
        "batch-events: message m2: projects/p/locations/r/jobs/gcs-usage-snapshot-abc JOB_STATE_CHANGED → RUNNING: nothing to do",
    ]


def test_converge_says_which_handler_answered(monkeypatch):
    """An `events` job's end is `catch_all`'s line (nothing reconciled); a scan head's is the profile's reconcile, and a
    thread converge only when the profile names one."""
    from disky_cloud import batch_events

    head = "cw-usage-snapshot-20261207-06"
    jobs = {JOB: events_job("static-names", stage="merge", gen="g-c005"), head: {"labels": {"app": "disky", "component": "scan"}}}
    ended = []
    monkeypatch.setattr(scan_runs, "batch_lookup", lambda project, name, region: jobs[name])
    monkeypatch.setattr(scan_runs, "load_profile", lambda path: scan_runs.parse_profile({"name": "test", "project": "p"}))
    monkeypatch.setattr(scan_runs, "sink_for", lambda dry_run, sqlite, d1: None)
    monkeypatch.setattr(batch_events, "scan_ended", lambda attrs, sink, profile, lookup, now: ended.append(attrs["JobUID"]))
    act = batch_events.converge({})
    merge, scan = ({**changed("SUCCEEDED", j), "JobName": f"projects/123/locations/r/jobs/{j}"} for j in (JOB, head))
    assert ([act(merge), act(scan)], ended) == ([f"job {JOB} SUCCEEDED: nothing to do", "reconciled"], [head])


# ── an interval-store compaction's end (#82): the catch-up, or an alert ──

JOB = "iv-compact-2026-11-21-0703-071234"
IMAGE = "us-docker.pkg.dev/p/r/scan:abc123"


def compact_job(event: str = "catch-up", profile: str | None = "/app/job/interval-store.json") -> dict:
    """Batch's record of a compaction job, as `gcp.batch_job` returns it (the fields `catch_up_spec` reads)."""
    variables = {"STATIC_NAMES_BUCKET": "data", "DISKY_LABELS": "app=disky,deployment=d", "DT_JOB_NAME": JOB, "DT_JOB_IMAGE": "scan:abc123"}
    if profile:
        variables["INTERVAL_STORE_PROFILE"] = profile
    return {
        "name": f"projects/123/locations/r/jobs/{JOB}",
        "taskGroups": [{"name": f"projects/123/locations/r/jobs/{JOB}/taskGroups/group0", "taskCount": "1", "parallelism": "1", "taskSpec": {
            "runnables": [{"container": {"imageUri": IMAGE, "entrypoint": "bash", "commands": ["-c", "python3 -m disky_cloud.interval_append compact"],
                                         "volumes": ["/mnt/disks/gcs/data:/gcs/data:ro"]}}],
            "environment": {"variables": variables, "secretVariables": {"CLOUDFLARE_API_TOKEN": "projects/p/secrets/t/versions/latest"}},
            "computeResource": {"cpuMilli": "32000", "memoryMib": "246400"}, "maxRetryCount": 0, "maxRunDuration": "57600s",
        }}],
        "allocationPolicy": {"instances": [{"policy": {"machineType": "n2-highmem-32"}}], "labels": {"app": "disky", "component": "interval-store"}},
        "labels": {"app": "disky", "deployment": "d", "component": "interval-store", "purpose": "interval-store", "stage": "compact",
                   "gen": "g3-c001", "events": event},
        "logsPolicy": {"destination": "CLOUD_LOGGING"},
        "notifications": [{"pubsubTopic": "projects/p/topics/t", "message": {"type": "JOB_STATE_CHANGED"}}],
    }


def ended(state: str, job: dict | None) -> tuple[str | None, list]:
    calls: list = []

    def submit(spec, jid, region, project):
        calls.append(("submit", jid, region, project, spec["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"]))
        return jid

    attrs = {**changed(state, JOB), "JobName": f"projects/123/locations/r/jobs/{JOB}"}
    return compaction(attrs, job, submit, lambda level, title, message: calls.append(("alert", level, title, message))), calls


def test_job_ref_and_catch_up_id():
    assert job_ref(changed("SUCCEEDED", JOB)) == ("p", "r", JOB)
    assert job_ref({"JobName": "jobs/x"}) is None
    assert catch_up_id(JOB) == f"{JOB}-catch-up"
    assert catch_up_id("a" * 60) == "a" * 54 + "-catch-up"


def test_the_catch_up_runs_the_append_in_the_compactions_image_account_and_env():
    job = compact_job()
    assert catch_up_spec(job) == {
        "taskGroups": [{"taskCount": 1, "parallelism": 1, "taskSpec": {
            "runnables": [{"container": {"imageUri": IMAGE, "entrypoint": "bash", "commands": ["-c", "dt-cloud interval-store append -c -l"],
                                         "volumes": ["/mnt/disks/gcs/data:/gcs/data:ro"]}}],
            "environment": {"variables": {"STATIC_NAMES_BUCKET": "data", "DISKY_LABELS": "app=disky,deployment=d",
                                          "INTERVAL_STORE_PROFILE": "/app/job/interval-store.json", "INTERVAL_STORE_IMAGE": IMAGE},
                            "secretVariables": {"CLOUDFLARE_API_TOKEN": "projects/p/secrets/t/versions/latest"}},
            "computeResource": {"cpuMilli": "32000", "memoryMib": "246400"}, "maxRetryCount": 0, "maxRunDuration": "57600s",
        }}],
        "allocationPolicy": {"instances": [{"policy": {"machineType": "n2-highmem-32"}}], "labels": {"app": "disky", "component": "interval-store"}},
        "labels": {"app": "disky", "deployment": "d", "component": "interval-store", "purpose": "interval-store", "stage": "catch-up", "gen": "g3-c001",
                   "events": "alert"},
        "logsPolicy": {"destination": "CLOUD_LOGGING"},
        "notifications": [{"pubsubTopic": "projects/p/topics/t", "message": {"type": "JOB_STATE_CHANGED"}}],
    }
    assert catch_up_spec(compact_job(profile=None)) is None


def test_the_catch_up_alerts_through_the_compactions_topic():
    """Nothing waits on the catch-up (`batch_events.submit`, `waited=False`): it carries what `batch.unalerted` asks of
    such a job, the compaction's own topic and an `events: alert` label."""
    assert unalerted(catch_up_spec(compact_job())) is None


def test_a_catch_ups_failure_alerts_as_one_and_its_success_does_nothing():
    """Not the compaction's words ("the generation isn't compacted": it is): the deferred scans are what's behind."""
    job = {**catch_up_spec(compact_job()), "name": f"projects/123/locations/r/jobs/{JOB}"}
    assert ended("SUCCEEDED", job) == (f"catch-up {JOB} SUCCEEDED: nothing to do", [])
    for state in ("FAILED", "CANCELLED"):
        assert ended(state, job) == (f"catch-up {JOB} {state}: alerted", [(
            "alert", "fail", "interval-store catch-up", f"interval-store catch-up job {JOB} (after generation g3-c001's compaction) ended {state}: "
                                                        "the new generation doesn't hold the scans deferred while it compacted yet. They go in "
                                                        "with the next scan's append anyway (`interval-store append -c`: every published scan "
                                                        "the store doesn't hold, in order), unless what failed this one fails that too: this "
                                                        "job's log says why.")])


def test_a_compactions_end_submits_the_catch_up_or_alerts():
    cmd = ["-c", "dt-cloud interval-store append -c -l"]
    assert ended("SUCCEEDED", compact_job()) == (f"compaction {JOB} SUCCEEDED: catch-up {JOB}-catch-up submitted",
                                                 [("submit", f"{JOB}-catch-up", "r", "123", cmd)])
    assert ended("SUCCEEDED", compact_job("alert")) == (f"compaction {JOB} SUCCEEDED: a step before the pointer's, nothing to do", [])
    for state in ("FAILED", "CANCELLED"):
        for event in ("catch-up", "alert"):
            assert ended(state, compact_job(event)) == (f"compaction {JOB} {state}: alerted", [(
                "alert", "fail", "interval-store compact", f"interval-store compaction job {JOB} (generation g3-c001) ended {state}: the generation isn't compacted. "
                                 "Appends wait on the compaction lease until it lapses; while the compaction is due, the next append submits it again.")])
    assert ended("SUCCEEDED", compact_job(profile=None)) == (f"compaction {JOB} SUCCEEDED: no profile, alerted", [(
        "alert", "warn", "interval-store compact", f"interval-store compaction {JOB} (generation g3-c001) published, but its job names no $INTERVAL_STORE_PROFILE: "
                         "no catch-up submitted; the scans it deferred go in with the next scan's append")])


def test_a_static_names_compactions_failure_alerts_and_its_success_does_nothing():
    job = compact_job("alert", profile=None)
    job["labels"] = {**job["labels"], "component": "static-names", "purpose": "static-names", "gen": "2026-10-15cw-c003"}
    assert ended("SUCCEEDED", job) == (f"compaction {JOB} SUCCEEDED: nothing to do", [])
    for state in ("FAILED", "CANCELLED"):
        assert ended(state, job) == (f"compaction {JOB} {state}: alerted", [(
            "alert", "fail", "static-names compact", f"static-names compaction job {JOB} (generation 2026-10-15cw-c003) ended {state}: the generation isn't compacted. "
                             "Its runs keep piling up (each scan's anchors and drill read them all); while the compaction is due, "
                             "the next scan's append submits it again.")])


def test_an_r2_copys_failure_alerts_as_one_and_its_success_does_nothing():
    """A compacted generation's R2 copy (`compact-r2`: the compaction's own, or a candidate's that `adopt` submitted)."""
    for component, gen in (("static-names", "2026-10-15cw-c004"), ("interval-store", "g3-c001")):
        job = compact_job("alert", profile=None)
        job["labels"] = {**job["labels"], "component": component, "purpose": component, "stage": "compact-r2", "gen": gen}
        assert ended("SUCCEEDED", job) == (f"compaction {JOB} SUCCEEDED: " + ("nothing to do" if component == "static-names" else
                                                                             "a step before the pointer's, nothing to do"), [])
        for state in ("FAILED", "CANCELLED"):
            assert ended(state, job) == (f"compaction {JOB} {state}: alerted", [(
                "alert", "fail", f"{component} compact-r2", f"{component} R2 copy job {JOB} (the generation compacted from {gen}) ended {state}: R2 lacks the new "
                                 "generation, so R2's pointers don't name it (a candidate isn't promoted while R2 lacks a file of it). "
                                 "Rerun the copy under a new job id: it skips what R2 already holds.")])


def test_a_coordinators_failure_alerts_as_one_and_its_success_does_nothing():
    """The job a scan's `compact_cmd` submits (cw: `job/cw-static-submit.sh`), labelled by its submitter: no generation."""
    job = compact_job("alert", profile=None)
    labels = {k: v for k, v in job["labels"].items() if k != "gen"}
    job["labels"] = {**labels, "component": "static-names", "purpose": "static-names", "stage": "coordinator"}
    assert ended("SUCCEEDED", job) == (f"compaction {JOB} SUCCEEDED: nothing to do", [])
    for state in ("FAILED", "CANCELLED"):
        assert ended(state, job) == (f"compaction {JOB} {state}: alerted", [(
            "alert", "fail", "static-names coordinator", f"static-names coordinator job {JOB} ended {state}: the work it ran (`static-names runs merge`: the due "
                             "carries, a compaction, its promote) didn't finish. Search keeps serving the current generation, which still "
                             "takes each scan's append; each later scan with that work due submits another coordinator, failing the same "
                             "way until its cause (this job's log) is fixed.")])


def test_any_other_job_is_left_to_the_scan_path():
    head = compact_job()
    head["labels"] = {"app": "disky", "component": "scan"}
    unlabelled = compact_job()
    del unlabelled["labels"]["events"]
    assert [ended("SUCCEEDED", j) for j in (head, unlabelled, None)] == [(None, []), (None, []), (None, [])]


# ── any other job labelled `events`: the catch-all ──


def caught(state: str, job: dict | None) -> tuple[str | None, list]:
    calls: list = []
    attrs = {**changed(state, JOB), "JobName": f"projects/123/locations/r/jobs/{JOB}"}
    return catch_all(attrs, job, lambda level, title, message: calls.append((level, title, message))), calls


def events_job(component: str, events: str | None = "alert", **labels: str) -> dict:
    """Batch's record of a job nothing waits on (only what `catch_all` reads)."""
    return {"name": f"projects/123/locations/r/jobs/{JOB}", "notifications": compact_job()["notifications"],
            "labels": {"app": "disky", "deployment": "d", "component": component, **({"events": events} if events else {}), **labels}}


def test_any_other_events_jobs_failure_alerts_with_its_component_id_and_stage():
    """A job `compaction` doesn't speak for (another component, or another stage of its components) alerts through the
    catch-all: a new detached job needs only the label and the topic (`batch.unalerted`), no edit here."""
    vm_pack, merge = events_job("vm-pack"), events_job("interval-store", stage="merge", gen="g3-c001")
    caught_up = events_job("access", "catch-up", stage="ingest")
    assert [ended("FAILED", j) for j in (vm_pack, merge, caught_up)] == [(None, [])] * 3
    for state in ("FAILED", "CANCELLED"):
        assert [caught(state, j) for j in (vm_pack, merge, caught_up)] == [
            (f"job {JOB} {state}: alerted", [("fail", "vm-pack", f"vm-pack job {JOB} ended {state}")]),
            (f"job {JOB} {state}: alerted", [("fail", "interval-store merge", f"interval-store job {JOB} (stage merge) ended {state}")]),
            (f"job {JOB} {state}: alerted", [("fail", "access ingest", f"access job {JOB} (stage ingest) ended {state}")]),
        ]
    assert [caught("SUCCEEDED", j) for j in (vm_pack, merge, caught_up)] == [(f"job {JOB} SUCCEEDED: nothing to do", [])] * 3


def test_the_catch_all_leaves_unlabelled_jobs_and_scan_heads_alone():
    """A scan head is `scan_ended`'s (its run reconciled, its thread converged), whatever its labels."""
    assert [caught("FAILED", j) for j in (events_job("vm-pack", None), events_job("scan"), events_job("scan", None), None)] == [(None, [])] * 4


def test_an_alert_is_titled_by_its_jobs_component_and_stage(monkeypatch):
    """Not "compaction" for every alert: a coordinator's, a catch-up's or any other job's names it."""
    from disky.notify import push

    from disky_cloud import batch_events

    sent, logged = [], []
    monkeypatch.setattr(push, "send", lambda notice, chans, env, post: sent.append((notice, chans)) or [(c, None) for c in chans])
    monkeypatch.setattr(batch_events, "err", logged.append)  # bound to the import's stderr: neither capsys nor capfd sees it
    post({"DISKY_NOTIFY": "slack", "SLACK_BOT_TOKEN": "t", "SLACK_ALERT_CHANNEL": "C"}, "fail", "static-names coordinator", "it failed")
    post({}, "warn", "interval-store compact", "no profile")
    assert (sent, logged) == ([(push.Notice("❌ static-names coordinator", "it failed", priority=1, icon=":x:", sender="static-names coordinator"), ["slack"])], [
        "batch-events: alert: slack: sent",
        "batch-events: alert (no channel configured): ⚠️ interval-store compact: no profile",
    ])



# ── a site-dispatched job's end: an allowed route on an allowed origin, read with the service's own token ──


def site_job(variables: dict) -> dict:
    """A plan-sweep job as `sweepBatchSpec` submits it with `BATCH_EVENTS_TOPIC` (only what `site_refresh` reads)."""
    return {
        "name": "projects/p/locations/us-east1/jobs/cw-sweep-real-20261206-063750z",
        "taskGroups": [{"taskSpec": {"environment": {"variables": variables, "secretVariables": {"SITE_TOKEN": "projects/p/secrets/any/versions/latest"}}}}],
    }


SITE_VARS = {"SWEEP_BUCKET": "b", "SITE_URL": "https://cw.test/", "SITE_REFRESH": "/api/plan-sweep/jobs"}
ORIGINS = site_origins("https://cw.test, https://dev.cw.test/")


def refresh(job: dict | None, origins: frozenset[str] = ORIGINS, token: str | None = "service token", status: int = 200) -> tuple[str | None, list[tuple[str, str]]]:
    gets: list[tuple[str, str]] = []

    def get(url: str, tok: str) -> int:
        gets.append((url, tok))
        return status

    return site_refresh(job, origins, token, get), gets


def test_site_origins_parses_the_allowlist():
    assert site_origins("https://cw.test, https://dev.cw.test/,") == frozenset({"https://cw.test", "https://dev.cw.test"})
    assert site_origins(None) == frozenset()


def test_a_site_jobs_end_reads_its_route_with_the_services_token():
    assert refresh(site_job(SITE_VARS)) == (
        "site job cw-sweep-real-20261206-063750z: https://cw.test/api/plan-sweep/jobs read (200)",
        [("https://cw.test/api/plan-sweep/jobs", "service token")],
    )


def test_a_site_jobs_failed_read_is_redelivered():
    with pytest.raises(RuntimeError, match=r"^https://cw\.test/api/plan-sweep/jobs: HTTP 503$"):
        refresh(site_job(SITE_VARS), status=503)


def test_anything_the_service_doesnt_allow_is_refused_with_nothing_sent():
    name = "site job cw-sweep-real-20261206-063750z"
    assert [
        refresh(site_job({**SITE_VARS, "SITE_URL": "https://evil.test"})),
        refresh(site_job({**SITE_VARS, "SITE_REFRESH": "/api/admin/history"})),
        refresh(site_job({k: v for k, v in SITE_VARS.items() if k != "SITE_URL"})),
        refresh(site_job(SITE_VARS), origins=frozenset()),
        refresh(site_job(SITE_VARS), token=None),
    ] == [
        (f"{name}: refused https://evil.test/api/plan-sweep/jobs: origin not in SITE_ORIGINS", []),
        (f"{name}: refused https://cw.test/api/admin/history: route not allowed", []),
        (f"{name}: refused (no SITE_URL)/api/plan-sweep/jobs: origin not in SITE_ORIGINS", []),
        (f"{name}: refused https://cw.test/api/plan-sweep/jobs: origin not in SITE_ORIGINS", []),
        (f"{name}: refused https://cw.test/api/plan-sweep/jobs: no SITE_TOKEN", []),
    ]


def test_a_refused_refresh_warns_whatever_the_jobs_state():
    """The site never records a refused job's end (a success's D1 row stays stale too): the service warns, naming the
    route to read only when it's a known one, never the job's own origin."""
    warned: list[str] = []
    name = "cw-sweep-real-20261206-063750z"
    for job, state, kw in ((site_job(SITE_VARS), "FAILED", {"token": None}),
                           (site_job({**SITE_VARS, "SITE_URL": "https://evil.test"}), "SUCCEEDED", {}),
                           (site_job({**SITE_VARS, "SITE_REFRESH": "/api/admin/history"}), "CANCELLED", {})):
        site_refresh(job, kw.get("origins", ORIGINS), kw.get("token", "service token"), lambda url, tok: 200, state, warned.append)
    site_refresh(site_job(SITE_VARS), ORIGINS, "service token", lambda url, tok: 200, "FAILED", warned.append)
    assert warned == [
        f"site job {name} ended FAILED, but its refresh was refused (no SITE_TOKEN): the site hasn't recorded its end; "
        "read /api/plan-sweep/jobs on its site by hand",
        f"site job {name} ended SUCCEEDED, but its refresh was refused (origin not in SITE_ORIGINS): the site hasn't recorded "
        "its end; read /api/plan-sweep/jobs on its site by hand",
        f"site job {name} ended CANCELLED, but its refresh was refused (route not allowed): the site hasn't recorded its end; "
        "check the job against the site by hand",
    ]


def test_a_job_naming_no_route_is_left_to_the_scan_path():
    assert [refresh(j) for j in (site_job({k: v for k, v in SITE_VARS.items() if k != "SITE_REFRESH"}), compact_job(), None)] == [(None, [])] * 3


# ── a scan head's end: its run reconciled, a cancel recorded `cancelled` ──


def head_cancelled(job: str) -> dict:
    return {**changed("CANCELLED", job), "JobName": f"projects/p/locations/r1/jobs/{job}"}


def test_a_cancelled_heads_trapped_run_is_cancelled_unless_a_step_had_failed_first():
    # the head's exit trap recorded the cancel's SIGTERM (its running phase closed at the trap's write); in `early`, a
    # step had failed on its own 10 minutes before
    s = scan_runs.SqliteSink(":memory:", ddl=table_ddl(scan_runs.TABLES))
    profile = scan_runs.parse_profile({"name": "test", "project": "p"})
    t0, end = 1_800_000_000, 1_800_003_600
    for rid in ("pure", "early"):
        s.execute([scan_runs.run_sql(scan_runs.Run(rid, "2026-11-21T0700", "scan", "failed", started_ts=t0, finished_ts=end, job_name=f"j-{rid}",
                                                   region="r1", failed_phase="index", error="head terminated (signal; session s1)"), end),
                   scan_runs.phase_sql(rid, scan_runs.Phase("index", 1, t0 + 600, end, "failed", "failed (exit 143)"))])
    s.execute([scan_runs.phase_sql("early", scan_runs.Phase("listing", 0, t0, end - 600, "failed", "failed (exit 1)"))])

    def lookup(name: str, region: str):
        raise AssertionError(f"no running row to look up: {name} {region}")

    for job in ("j-pure", "j-early"):
        scan_ended(head_cancelled(job), s, profile, lookup, end + 60)
    assert [tuple(r.values()) for r in s.query("SELECT run_id, status, error, finished_ts, updated_ts FROM scan_runs ORDER BY run_id")] == [
        ("early", "failed", "head terminated (signal; session s1)", end, end),
        ("pure", "cancelled", "cancelled", end, end + 60),
    ]


def test_a_cancelled_heads_running_run_is_reconciled_cancelled_unless_a_step_had_failed_first():
    # no trap ran: the rows are still `running`, and Batch says the job was CANCELLED at `end`
    s = scan_runs.SqliteSink(":memory:", ddl=table_ddl(scan_runs.TABLES))
    profile = scan_runs.parse_profile({"name": "test", "project": "p"})
    t0, end = 1_800_000_000, 1_800_003_600
    for rid in ("pure", "early"):
        s.execute([scan_runs.run_sql(scan_runs.Run(rid, "2026-11-21T0700", "scan", "running", started_ts=t0, job_name=f"j-{rid}", region="r1"), end - 60),
                   scan_runs.phase_sql(rid, scan_runs.Phase("index", 1, t0 + 600, None, "running"))])
    s.execute([scan_runs.phase_sql("early", scan_runs.Phase("listing", 0, t0, end - 600, "failed", "failed (exit 1)"))])
    cancelled = {"status": {"state": "CANCELLED", "statusEvents": [
        {"eventTime": "2027-01-15T09:00:00Z", "description": "Job state is set from RUNNING to CANCELLED."}]}}  # `end`
    scan_ended(head_cancelled("j-pure"), s, profile, lambda name, region: cancelled, end + 60)
    assert [tuple(r.values()) for r in s.query("SELECT run_id, status, error, failed_phase, finished_ts, updated_ts FROM scan_runs ORDER BY run_id")] == [
        ("early", "failed", "cancelled", "index", end, end + 60),
        ("pure", "cancelled", "cancelled", "index", end, end + 60),
    ]
    assert [tuple(r.values()) for r in s.query("SELECT run_id, phase, status, note, finished_ts FROM scan_run_phases ORDER BY run_id, seq")] == [
        ("early", "listing", "failed", "failed (exit 1)", end - 600),
        ("early", "index", "failed", "cancelled", end),
        ("pure", "index", "failed", "cancelled", end),
    ]
