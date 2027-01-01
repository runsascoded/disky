"""`dt-cloud scan-run`: the record's SQL path (against the real schema, FKs on), output measuring, and the
backfill's reconstruction from fake Batch jobs, log lines and a fake store (specs/done/scan-runs-ui.md)."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from click.testing import CliRunner

from disky_cloud import scan_runs
from disky_cloud.d1_schema import table_ddl

from disky_cloud.scan_runs import (
    ALL, Output, Phase, PrintSink, Record, Run, SqliteSink, cli, cost, env_run_id, fill, labelled_cost, load_profile, measure,
    measure_after,
    parse_profile, record, record_sql, recovery_record, write_all,
)
from disky_cloud.scan_runs_backfill import classify, failure_of, log_filter, owner_of_gen, phases_of, reconstruct, task_lines

DDL = table_ddl(scan_runs.TABLES)  # the tables as `site/schema.sql` has them


def ts(s: str) -> int:
    return int(dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc).timestamp())


@pytest.mark.parametrize("gen", ["20261013T071607Z", "20261013T071607992442Z"])
def test_generation_stamp_with_optional_microseconds_belongs_to_exact_run(gen: str) -> None:
    first = Run("first", "2026-10-13T0221", "scan", "succeeded", started_ts=ts("2026-10-13T02:21:00"), finished_ts=ts("2026-10-13T02:33:00"))
    second = Run("second", "2026-10-13T0716", "scan", "succeeded", started_ts=ts("2026-10-13T07:16:00"), finished_ts=ts("2026-10-13T07:26:00"))
    assert owner_of_gen(gen, [first, second]) == second


@pytest.mark.parametrize("gen", ["20261013T07160Z", "20261013T07160799Z", "20261013T0716079924420Z", "20261013T121607992442Z"])
def test_invalid_or_unowned_generation_has_no_run(gen: str) -> None:
    run = Run("second", "2026-10-13T0716", "scan", "succeeded", started_ts=ts("2026-10-13T07:16:00"), finished_ts=ts("2026-10-13T07:26:00"))
    assert owner_of_gen(gen, [run]) is None


def test_fill_static_gen_follows_the_profile_file_and_its_env_override(monkeypatch, tmp_path):
    """`{static_gen:<file>}`: the deployment's own profile file (relative to the scan-run profile's dir, anchored at
    load so any working dir resolves it), `STATIC_NAMES_GEN` over it; an absolute path is kept as is."""
    job = tmp_path / "job"
    job.mkdir()
    (job / "static-names.json").write_text(json.dumps({"name": "cw", "gen": "2026-10-10cw"}))
    (job / "scan-runs.json").write_text(json.dumps({"outputs": [
        {"key": "static", "uri": "gs://d/static-names/{static_gen:static-names.json}/manifests/{scan}.json", "manifest": True},
        {"key": "abs", "uri": f"gs://d/{{static_gen:{job}/static-names.json}}/"},
        {"key": "named", "uri": "gs://d/{static_gen:cw}/"},
    ]}))
    monkeypatch.chdir(tmp_path)  # not the profile's dir: the relative file is still found
    p = load_profile(str(job / "scan-runs.json"))
    assert [o.uri for o in p.outputs] == [
        f"gs://d/static-names/{{static_gen:{job.resolve()}/static-names.json}}/manifests/{{scan}}.json",
        f"gs://d/{{static_gen:{job}/static-names.json}}/",
        "gs://d/{static_gen:cw}/",
    ]
    assert [fill(o.uri, "2026-10-10T1201", None) for o in p.outputs[:2]] == [
        "gs://d/static-names/2026-10-10cw/manifests/2026-10-10T1201.json",
        "gs://d/2026-10-10cw/",
    ]
    monkeypatch.setenv("STATIC_NAMES_GEN", "2026-11-01cw")
    assert fill(p.outputs[0].uri, "2026-10-10T1201", None) == "gs://d/static-names/2026-11-01cw/manifests/2026-10-10T1201.json"
    # An example names no live generation: only `STATIC_NAMES_GEN` gives it one.
    assert fill(p.outputs[2].uri, "2026-10-10T1201", None) == "gs://d/2026-11-01cw/"
    monkeypatch.delenv("STATIC_NAMES_GEN")
    with pytest.raises(SystemExit) as e:
        fill(p.outputs[2].uri, "2026-10-10T1201", None)
    assert str(e.value) == "static names: no gen in the deployment profile: set STATIC_NAMES_GEN (or STATIC_NAMES_PROFILE)"


class FakeStore:
    """Objects by full URI → bytes; `.groups.parquet` row counts by URI."""

    def __init__(self, objects: dict[str, bytes | int], rows: dict[str, int] | None = None):
        self.objects = objects
        self.rows = rows or {}

    def list(self, uri):
        return sorted((u, v if isinstance(v, int) else len(v)) for u, v in self.objects.items() if u.startswith(uri))

    def read(self, uri):
        v = self.objects.get(uri)
        if not isinstance(v, bytes):
            raise FileNotFoundError(uri)
        return v

    def last_row_end(self, uri):
        return self.rows[uri]


PROFILE = parse_profile({
    "name": "test",
    "project": "proj",
    "regions": ["r1"],
    "jobs": [
        {"kind": "reproc", "where": {"entrypoint": "^$", "env": ["REPROC"]}, "scan": [{"env": "SNAPSHOT_DATE"}]},
        {"kind": "scan", "where": {"name": "^(job-|snap-)", "entrypoint": "^$", "no_env": ["REPROC"]},
         "scan": [{"env": "SNAP_ID"}, {"log": "^DONE (\\S+)"}, {"created": "%Y-%m-%d"}]},
        {"kind": "listing", "downstream": True, "where": {"commands": "bulk-list"},
         "scan": [{"commands": "/listing/([0-9T-]+)/"}]},
    ],
    "overlapped": ["ingest"],
    "concurrent": ["names", "iv"],
    "nop_marker": "^NOP ",
    "error_marker": [  # the old trap's shape, then the wrapper's `scan_err` function
        "^\\+\\+ fail_alert (?P<rc>\\d+) (?P<line>\\d+) (?P<cmd>.*)",
        "^\\+\\+ scan_err (?P<rc>\\d+) (?P<line>\\d+) (?P<cmd>.*)",
    ],
    "outputs": [
        {"key": "listing", "uri": "gs://data/listing/{scan}/", "exclude": ["index/"], "split": "dir",
         "rows": {"json": "_SUCCESS.json", "field": "objects"}, "after": "listing", "kinds": ["scan"]},
        {"key": "index", "uri": "gs://data/listing/{scan}/index/{gen}/", "split": "stem", "rows": "groups", "after": "index"},
        {"key": "snapshot", "uri": "gs://data/snapshots/{scan}/", "after": "publish"},
        {"key": "static", "uri": "gs://data/static/g1/manifests/{scan}.json", "manifest": True, "kinds": ["scan"]},
    ],
    "prices": {"m-32": 2.0, "m-8": 0.5},
    "spot_factor": 0.25,
})

STORE = FakeStore({
    "gs://data/listing/2026-10-08/b1/part-0.parquet": 100,
    "gs://data/listing/2026-10-08/b1/_SUCCESS.json": json.dumps({"objects": 7}).encode(),
    "gs://data/listing/2026-10-08/b2/part-0.parquet": 300,
    "gs://data/listing/2026-10-08/b2/_SUCCESS.json": json.dumps({"objects": 5}).encode(),
    "gs://data/listing/2026-10-08/index/20261008T070217Z/path-index.parquet": 1000,
    "gs://data/listing/2026-10-08/index/20261008T070217Z/path-index.groups.parquet": 40,
    "gs://data/listing/2026-10-08/index/20261008T070217Z/path-index.groups.json": 60,
    "gs://data/listing/2026-10-08/index/20261008T070217Z/attr.tsv": 9,
    "gs://data/listing/2026-10-08/index/20261008T070217Z/": 0,
    "gs://data/listing/2026-10-08/index/20261008T120000Z/path-index.parquet": 900,
    "gs://data/listing/2026-10-08/index/20261008T120000Z/path-index.groups.parquet": 30,
    "gs://data/snapshots/2026-10-08/meta.json": 20,
    "gs://data/snapshots/2026-10-08/age.json": 30,
    "gs://data/static/g1/manifests/2026-10-08.json": json.dumps(
        {"gen": "g1", "runs": [{"key": "deltas/2026-10-08", "rows": 44, "bytes": 1122}]}).encode(),
}, rows={
    "gs://data/listing/2026-10-08/index/20261008T070217Z/path-index.groups.parquet": 6000,
    "gs://data/listing/2026-10-08/index/20261008T120000Z/path-index.groups.parquet": 5999,
})


def sink() -> SqliteSink:
    return SqliteSink(":memory:", ddl=DDL)


def rows(s: SqliteSink, sql: str) -> list[tuple]:
    return [tuple(r.values()) for r in s.query(sql)]


# ── record: the job's incremental writes ────────────────────────────────────


@pytest.mark.parametrize("note,expected", [
    (None, "done"),
    ("failed (exit 124)", "failed"),
    ("wall, failed (exit 1", "failed"),
    ("wall, failed", "failed"),
    ("0 failed dirs", "done"),
])
def test_phase_failure_in_live_and_backfilled_records(note, expected):
    s = sink()
    record(s, PROFILE, "2026-10-08", "uid-phase", 100, start=True)
    rec = record(s, PROFILE, "2026-10-08", "uid-phase", 200, phase="names", note=note)
    assert [(p.status, p.note) for p in rec.phases] == [(expected, note)]
    marker = "PHASE names: 100s" + (f" ({note})" if note else "")
    assert [(p.status, p.note) for p in phases_of(PROFILE, [(200, marker)], 100)] == [(expected, note.rstrip(")") if note else None)]


def recovery_fixture():
    s = sink()
    record(s, PROFILE, "2026-10-08", "original", 100, start=True)
    record(s, PROFILE, "2026-10-08", "original", 200, phase="names", note="failed (exit 124)")
    record(s, PROFILE, "2026-10-08", "original", 210, exit_code=0)
    job = {
        "uid": "recovery", "name": "projects/proj/locations/r1/jobs/retry-names",
        "status": {"state": "SUCCEEDED", "statusEvents": [
            {"description": "Job state is set to RUNNING", "eventTime": "1970-01-01T00:05:00Z"},
            {"description": "Job state is set to SUCCEEDED", "eventTime": "1970-01-01T00:06:00Z"},
        ]},
    }
    return s, job


def test_recovery_links_verified_batch_facts_without_rewriting_original():
    s, job = recovery_fixture()
    original = s.query("SELECT * FROM scan_runs WHERE run_id = 'original'")
    original_phase = s.query("SELECT * FROM scan_run_phases WHERE run_id = 'original'")
    for now in (400, 500):
        rec = recovery_record(s, PROFILE, "original", "names", job, now, "Resumed anchors; reused completed append and drill")
        write_all(s, [rec], now)
    assert rows(s, "SELECT run_id, parent, scan, kind, status, started_ts, finished_ts, job_name, region FROM scan_runs WHERE run_id = 'recovery'") == [
        ("recovery", "original", "2026-10-08", "phase-recovery", "succeeded", 300, 360, "retry-names", "r1"),
    ]
    assert rows(s, "SELECT run_id, phase, started_ts, finished_ts, status, note FROM scan_run_phases WHERE run_id = 'recovery'") == [
        ("recovery", "names", 300, 360, "done", "Resumed anchors; reused completed append and drill"),
    ]
    assert s.query("SELECT * FROM scan_runs WHERE run_id = 'original'") == original
    assert s.query("SELECT * FROM scan_run_phases WHERE run_id = 'original'") == original_phase


@pytest.mark.parametrize("state,expected", [("FAILED", "failed"), ("CANCELLED", "failed")])
def test_unsuccessful_recovery_is_not_marked_successful(state, expected):
    s, job = recovery_fixture()
    job["status"]["state"] = state
    job["status"]["statusEvents"][-1]["description"] = f"Job state is set to {state}"
    rec = recovery_record(s, PROFILE, "original", "names", job, 400)
    assert (rec.run.status, [p.status for p in rec.phases]) == (expected, ["failed"])


@pytest.mark.parametrize("case,error", [
    ("missing-parent", "scan-run recovery: no parent 'missing' in store 'primary'"),
    ("missing-phase", "scan-run recovery: parent has no failed phase 'other'"),
    ("running", "scan-run recovery: Batch attempt is not terminal ('RUNNING')"),
    ("no-times", "scan-run recovery: missing or invalid Batch attempt times"),
    ("conflict", "scan-run recovery: conflicting existing attempt 'original'"),
])
def test_recovery_refuses_invented_or_conflicting_attempts(case, error):
    s, job = recovery_fixture()
    parent, phase_name = "original", "names"
    if case == "missing-parent":
        parent = "missing"
    elif case == "missing-phase":
        phase_name = "other"
    elif case == "running":
        job["status"]["state"] = "RUNNING"
    elif case == "no-times":
        job["status"]["statusEvents"] = []
    elif case == "conflict":
        job["uid"] = "original"
    with pytest.raises(ValueError) as e:
        recovery_record(s, PROFILE, parent, phase_name, job, 400)
    assert str(e.value) == error


def test_record_start_phases_exit():
    s = sink()
    t0 = ts("2026-10-08T07:01:00")
    record(s, PROFILE, "2026-10-08", "uid-1", t0, store=STORE, start=True)
    record(s, PROFILE, "2026-10-08", "uid-1", t0 + 1500, store=STORE, phase="listing")
    record(s, PROFILE, "2026-10-08", "uid-1", t0 + 1510, store=STORE, phase="ingest", note="overlapped")
    record(s, PROFILE, "2026-10-08", "uid-1", t0 + 3000, store=STORE, phase="index", gen="20261008T070217Z")
    record(s, PROFILE, "2026-10-08", "uid-1", t0 + 3100, store=STORE, phase="publish")
    record(s, PROFILE, "2026-10-08", "uid-1", t0 + 3200, store=STORE, exit_code=0)
    assert rows(s, "SELECT run_id, scan, kind, status, started_ts - %d, finished_ts - %d, gen, source FROM scan_runs" % (t0, t0)) == [
        ("uid-1", "2026-10-08", "scan", "succeeded", 0, 3200, "20261008T070217Z", "job"),
    ]
    assert rows(s, "SELECT phase, seq, started_ts - %d, finished_ts - %d, status, note FROM scan_run_phases ORDER BY seq" % (t0, t0)) == [
        ("listing", 0, 0, 1500, "done", None),
        ("ingest", 1, 0, 1510, "done", "overlapped"),
        ("index", 2, 1500, 3000, "done", None),
        ("publish", 3, 3000, 3100, "done", None),
    ]
    assert rows(s, "SELECT key, uri, bytes, objects, rows, gen FROM scan_run_outputs ORDER BY key") == [
        ("index", "gs://data/listing/2026-10-08/index/20261008T070217Z/", 1109, 4, None, "20261008T070217Z"),
        ("index/attr", "gs://data/listing/2026-10-08/index/20261008T070217Z/attr", 9, 1, None, "20261008T070217Z"),
        ("index/path-index", "gs://data/listing/2026-10-08/index/20261008T070217Z/path-index", 1100, 3, 6000, "20261008T070217Z"),
        ("listing", "gs://data/listing/2026-10-08/", 428, 4, 12, None),
        ("listing/b1", "gs://data/listing/2026-10-08/b1/", 114, 2, 7, None),
        ("listing/b2", "gs://data/listing/2026-10-08/b2/", 314, 2, 5, None),
        ("snapshot", "gs://data/snapshots/2026-10-08/", 50, 2, None, None),
        ("static", "gs://data/static/g1/manifests/2026-10-08.json", 1122, 1, 44, "g1"),
        ("static/deltas/2026-10-08", "gs://data/static/g1/deltas/2026-10-08/", 1122, None, 44, "g1"),
    ]



def test_a_runs_first_write_starts_it_even_a_phase():
    """A step's phase record that comes before any start (its head never recorded) creates the run started: at the
    phase's stated begin, else now; a later start doesn't move it."""
    s = sink()
    t0 = ts("2026-11-28T15:56:32")
    record(s, PROFILE, "2026-11-28", "box-1", t0 + 40, store=STORE, phase="listing", began=t0 + 5)
    record(s, PROFILE, "2026-11-28", "box-1", t0 + 60, store=STORE, start=True)
    record(s, PROFILE, "2026-11-28", "box-2", t0 + 40, store=STORE, phase="listing")
    assert rows(s, "SELECT run_id, status, started_ts - %d FROM scan_runs ORDER BY run_id" % t0) == [
        ("box-1", "running", 5),
        ("box-2", "running", 40),
    ]

def test_record_trigger():
    """What started the run: set at start, kept by the later writes (which don't state it)."""
    s = sink()
    record(s, PROFILE, "2026-10-08", "uid-1", 100, start=True, trigger="schedule")
    record(s, PROFILE, "2026-10-08", "uid-1", 200, phase="listing")
    record(s, PROFILE, "2026-10-08", "uid-1", 300, exit_code=0)
    record(s, PROFILE, "2026-10-08", "uid-2", 400, start=True)
    assert rows(s, "SELECT run_id, status, trigger FROM scan_runs ORDER BY run_id") == [
        ("uid-1", "succeeded", "schedule"),
        ("uid-2", "running", None),
    ]
    # a write without one never names the column: a database before migration `scan-run-trigger` takes it
    sql = scan_runs.run_sql(scan_runs.Run("uid-3", "2026-10-08", "scan", "running"), 500)
    assert sql.split(" VALUES ")[0] == ("INSERT INTO scan_runs (run_id, scan, kind, status, source, store, parent, failed_phase, "
                                        "error, started_ts, finished_ts, job_name, region, machine, spot, tasks, image, cost_usd, "
                                        "gen, updated_ts)")
    assert sql.endswith(", gen = COALESCE(excluded.gen, scan_runs.gen), error = CASE WHEN scan_runs.status = 'cancelled' "
                        "THEN scan_runs.error ELSE COALESCE(excluded.error, scan_runs.error) END")
    assert scan_runs.run_sql(scan_runs.Run("uid-3", "2026-10-08", "scan", "running", trigger="manual"), 500).endswith(
        ", gen = COALESCE(excluded.gen, scan_runs.gen), trigger = COALESCE(excluded.trigger, scan_runs.trigger), error = CASE "
        "WHEN scan_runs.status = 'cancelled' THEN scan_runs.error ELSE COALESCE(excluded.error, scan_runs.error) END")


def test_trigger_of():
    assert [scan_runs.trigger_of(e) for e in ({}, {"DT_TRIGGER": ""}, {"DT_TRIGGER": "schedule"}, {"DT_TRIGGER": "manual"})] == [
        None, None, "schedule", "manual"]
    with pytest.raises(ValueError, match=r"^\$DT_TRIGGER='cron': not one of \('schedule', 'manual'\)$"):
        scan_runs.trigger_of({"DT_TRIGGER": "cron"})


def test_record_trigger_by():
    """Who started a manual run: set at start, kept by the later writes; a write without one never names the column."""
    s = sink()
    record(s, PROFILE, "2026-10-08", "uid-1", 100, start=True, trigger="manual", trigger_by="ada@example.org")
    record(s, PROFILE, "2026-10-08", "uid-1", 300, exit_code=0)
    record(s, PROFILE, "2026-10-08", "uid-2", 400, start=True, trigger="manual")
    assert rows(s, "SELECT run_id, status, trigger, trigger_by FROM scan_runs ORDER BY run_id") == [
        ("uid-1", "succeeded", "manual", "ada@example.org"),
        ("uid-2", "running", "manual", None),
    ]
    sql = scan_runs.run_sql(scan_runs.Run("uid-3", "2026-10-08", "scan", "running", trigger="manual"), 500)
    assert sql.split(" VALUES ")[0].endswith(", gen, trigger, updated_ts)")


def test_trigger_by_of():
    by = {"DT_TRIGGER_BY": " ada@example.org "}
    assert [scan_runs.trigger_by_of(e, t) for e, t in ((by, "manual"), (by, "schedule"), (by, None), ({}, "manual"),
                                                      ({"DT_TRIGGER_BY": " "}, "manual"))] == [
        "ada@example.org", None, None, None, None]
    assert scan_runs.trigger_by_of({"DT_TRIGGER_BY": "claude (disky-r2)"}, "manual") == "claude (disky-r2)"
    for bad in ("x" * 201, "ada\nbob", "<!channel>", "<@U123>", "<https://x.test|ada>", "a&b"):
        with pytest.raises(ValueError, match=r"^\$DT_TRIGGER_BY: want an address or handle"):
            scan_runs.trigger_by_of({"DT_TRIGGER_BY": bad}, "manual")


def test_record_failure_keeps_phases_and_names_the_error():
    s = sink()
    record(s, PROFILE, "2026-10-08", "uid-2", 100, start=True)
    record(s, PROFILE, "2026-10-08", "uid-2", 200, phase="listing")
    record(s, PROFILE, "2026-10-08", "uid-2", 250, exit_code=1, failed_phase="index", error="exit 1: dt-cloud path-index (line 300)")
    assert rows(s, "SELECT status, started_ts, finished_ts, failed_phase, error FROM scan_runs") == [
        ("failed", 100, 250, "index", "exit 1: dt-cloud path-index (line 300)"),
    ]
    assert rows(s, "SELECT phase, started_ts, finished_ts FROM scan_run_phases") == [("listing", 100, 200)]


def test_record_phase_began_beside_the_sequence():
    s = sink()
    t0 = ts("2026-10-08T07:01:00")
    record(s, PROFILE, "2026-10-08", "uid-1", t0, store=STORE, start=True)
    record(s, PROFILE, "2026-10-08", "uid-1", t0 + 1500, store=STORE, phase="listing")
    record(s, PROFILE, "2026-10-08", "uid-1", t0 + 1900, store=STORE, phase="ingest", began=t0 + 1500)
    record(s, PROFILE, "2026-10-08", "uid-1", t0 + 2000, store=STORE, phase="index")
    assert rows(s, "SELECT phase, seq, started_ts - %d, finished_ts - %d FROM scan_run_phases ORDER BY seq" % (t0, t0)) == [
        ("listing", 0, 0, 1500),
        ("ingest", 1, 1500, 1900),
        ("index", 2, 1500, 2000),
    ]


def test_record_start_with_a_job_not_yet_running_keeps_the_start():
    """`scan_run -S -B` reads the Batch job right after it starts: its events may not show RUNNING yet, and the job's
    empty start must not clear the one `-S` stamps (the live cw runs had `started_ts` NULL)."""
    s = sink()
    job = {"name": "projects/p/locations/us-central1/jobs/job-x", "status": {"statusEvents": [
        {"description": "Job state is set from QUEUED to SCHEDULED", "eventTime": "2026-10-10T12:00:40Z"}]}}
    record(s, PROFILE, "2026-10-08", "uid-6", 1000, start=True, job=job)
    record(s, PROFILE, "2026-10-08", "uid-6", 1600, phase="listing")
    assert rows(s, "SELECT status, started_ts, job_name, region FROM scan_runs") == [("running", 1000, "job-x", "us-central1")]
    assert rows(s, "SELECT phase, started_ts, finished_ts FROM scan_run_phases") == [("listing", 1000, 1600)]


def test_record_nop_and_first_call_without_start():
    """A first call that isn't a start still starts the run (`nominal` orders runs by their start)."""
    s = sink()
    record(s, PROFILE, "2026-10-08", "uid-3", 500, nop=True)
    assert rows(s, "SELECT status, started_ts, finished_ts FROM scan_runs") == [("nop", 500, 500)]


def test_record_dry_run_prints_the_sql(capsys):
    record(PrintSink(), PROFILE, "2026-10-08", "uid-4", 7, start=True)
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "INSERT INTO scan_runs (run_id, scan, kind, status, source, store, parent, failed_phase, error, started_ts, "
        "finished_ts, job_name, region, machine, spot, tasks, image, cost_usd, gen, updated_ts) VALUES ('uid-4', "
        "'2026-10-08', 'scan', 'running', 'job', 'primary', NULL, NULL, NULL, 7, NULL, NULL, NULL, NULL, NULL, NULL, "
        "NULL, NULL, NULL, 7) ON CONFLICT(run_id) DO UPDATE SET scan = excluded.scan, kind = excluded.kind, store = "
        "excluded.store, updated_ts = excluded.updated_ts, status = CASE WHEN scan_runs.status = 'cancelled' THEN "
        "'cancelled' ELSE excluded.status END, parent = COALESCE(excluded.parent, scan_runs.parent), failed_phase = "
        "COALESCE(excluded.failed_phase, scan_runs.failed_phase), started_ts = COALESCE(excluded.started_ts, "
        "scan_runs.started_ts), finished_ts = COALESCE(excluded.finished_ts, scan_runs.finished_ts), job_name = "
        "COALESCE(excluded.job_name, scan_runs.job_name), region = COALESCE(excluded.region, scan_runs.region), "
        "machine = COALESCE(excluded.machine, scan_runs.machine), spot = COALESCE(excluded.spot, scan_runs.spot), "
        "tasks = COALESCE(excluded.tasks, scan_runs.tasks), image = COALESCE(excluded.image, scan_runs.image), "
        "cost_usd = COALESCE(excluded.cost_usd, scan_runs.cost_usd), gen = COALESCE(excluded.gen, scan_runs.gen), "
        "error = CASE WHEN scan_runs.status = 'cancelled' THEN scan_runs.error ELSE COALESCE(excluded.error, "
        "scan_runs.error) END;",
    ]


def test_backfill_upsert_keeps_the_jobs_source_and_quotes():
    s = sink()
    record(s, PROFILE, "2026-10-08", "uid-5", 10, start=True)
    rec = Record(Run("uid-5", "2026-10-08", "scan", "succeeded", source="backfill", finished_ts=99, job_name="job-x",
                     error=None), (Phase("it's", 0, 10, 20),), (Output("k", "gs://b/o'k/", 1, 1),))
    s.execute(record_sql(rec, 100))
    assert rows(s, "SELECT status, source, started_ts, finished_ts, job_name FROM scan_runs") == [("succeeded", "job", 10, 99, "job-x")]
    assert rows(s, "SELECT phase FROM scan_run_phases") == [("it's",)]
    assert rows(s, "SELECT uri FROM scan_run_outputs") == [("gs://b/o'k/",)]


def test_children_need_their_run():
    s = sink()
    with pytest.raises(Exception, match="FOREIGN KEY"):
        s.execute(["INSERT INTO scan_run_phases (run_id, phase, seq) VALUES ('nope', 'p', 0)"])


def test_bad_status_is_refused():
    with pytest.raises(ValueError, match="status 'done'"):
        record_sql(Record(Run("u", "2026-10-08", "scan", "done")), 0)


# ── measuring ───────────────────────────────────────────────────────────────


def test_absent_prefix_measures_nothing_and_gen_needs_a_gen():
    assert measure(PROFILE.outputs[2], "2026-10-07", None, STORE) == []
    assert measure(PROFILE.outputs[1], "2026-10-08", None, STORE) == []


def test_measure_after_filters_by_phase_and_kind():
    assert [o.key for o in measure_after(PROFILE, "listing", "reproc", "2026-10-08", None, STORE)] == []
    assert [o.key for o in measure_after(PROFILE, "publish", "reproc", "2026-10-08", None, STORE)] == ["snapshot"]
    assert [o.key for o in measure_after(PROFILE, None, "scan", "2026-10-08", None, STORE)] == ["static", "static/deltas/2026-10-08"]
    assert [o.key for o in measure_after(PROFILE, ALL, "reproc", "2026-10-08", None, STORE)] == ["snapshot"]


def test_cost():
    assert cost(PROFILE, "m-32", False, 1, 5400) == 3.0
    assert cost(PROFILE, "m-8", True, 4, 3600) == 0.5
    assert cost(PROFILE, "unknown", False, 1, 3600) is None


# ── backfill ────────────────────────────────────────────────────────────────


def job(name, uid, created, state, events, *, env=None, commands=(), entrypoint="", machine="m-32", tasks=1, region="r1"):
    return {
        "name": f"projects/proj/locations/{region}/jobs/{name}",
        "uid": uid,
        "createTime": created,
        "taskGroups": [{"taskCount": str(tasks), "parallelism": str(tasks), "taskSpec": {
            "runnables": [{"container": {"imageUri": "reg/img:latest", "entrypoint": entrypoint, "commands": list(commands)}}],
            "environment": {"variables": env or {}}}}],
        "allocationPolicy": {"instances": [{"policy": {"machineType": machine}}]},
        "status": {"state": state, "statusEvents": [
            {"description": f"Job state is set from {a} to {b} for job x.", "eventTime": t} for a, b, t in events]},
    }


RUNNING = ("SCHEDULED", "RUNNING")
JOBS = [
    job("job-a", "uid-a", "2026-10-08T07:00:00Z", "SUCCEEDED",
        [(*RUNNING, "2026-10-08T07:01:00Z"), ("RUNNING", "SUCCEEDED", "2026-10-08T08:01:00Z")]),
    job("job-l", "uid-l", "2026-10-08T07:02:00Z", "SUCCEEDED",
        [(*RUNNING, "2026-10-08T07:03:00Z"), ("RUNNING", "SUCCEEDED", "2026-10-08T07:30:00Z")],
        commands=["-c", "disk-tree bulk-list gcs://$b -o gs://data/listing/2026-10-08/$b"], entrypoint="/bin/bash",
        machine="m-8", tasks=2),
    job("snap-reproc", "uid-r", "2026-10-08T11:59:00Z", "SUCCEEDED",
        [(*RUNNING, "2026-10-08T12:00:00Z"), ("RUNNING", "SUCCEEDED", "2026-10-08T12:30:00Z")],
        env={"REPROC": "1", "SNAPSHOT_DATE": "2026-10-08"}),
    job("job-f", "uid-f", "2026-10-07T07:00:00Z", "FAILED",
        [(*RUNNING, "2026-10-07T07:01:00Z"), ("RUNNING", "FAILED", "2026-10-07T07:20:00Z")]),
    job("job-n", "uid-n", "2026-10-06T07:00:00Z", "SUCCEEDED",
        [(*RUNNING, "2026-10-06T07:01:00Z"), ("RUNNING", "SUCCEEDED", "2026-10-06T07:02:00Z")]),
    job("job-sweep", "uid-s", "2026-10-06T09:00:00Z", "SUCCEEDED", [], entrypoint="/bin/bash", commands=["-c", "sweep"]),
]


def log(uid, t, text):
    return {"timestamp": t, "labels": {"job_uid": uid}, "textPayload": text}


LOGS = [
    log("uid-a", "2026-10-08T07:30:00.5Z", "PHASE listing: 1740s (wall)"),
    log("uid-a", "2026-10-08T07:30:00.6Z", "PHASE ingest: 1740s (wall, overlapped the listing)"),
    log("uid-a", "2026-10-08T07:50:00Z", "PHASE index: 2940s (wall)"),
    log("uid-a", "2026-10-08T07:55:00Z", "+ echo 'PHASE publish: 3240s (wall)'"),
    log("uid-a", "2026-10-08T07:55:00Z", "PHASE publish: 3240s (wall)"),
    log("uid-a", "2026-10-08T08:00:00Z", "PHASE total: 3540s (wall)"),
    log("uid-a", "2026-10-08T08:00:01Z", "DONE 2026-10-08"),
    log("uid-r", "2026-10-08T12:20:00Z", "PHASE index: 1200s (wall)"),
    log("uid-f", "2026-10-07T07:19:00Z", "++ fail_alert 1 222 'dt-cloud job submit-listing -d 2026-10-07'"),
    log("uid-n", "2026-10-06T07:01:30Z", "NOP 2026-10-06 (already published)"),
]


def test_classify():
    assert [getattr(classify(PROFILE, j), "kind", None) for j in JOBS] == ["scan", "listing", "reproc", "scan", "scan", None]


def test_record_concurrent_phases():
    """Concurrent phases each start where the last serial phase ended; the next serial phase where the last of them did."""
    s = sink()
    t0 = ts("2026-10-08T07:01:00")
    record(s, PROFILE, "2026-10-08", "uid-c", t0, start=True)
    record(s, PROFILE, "2026-10-08", "uid-c", t0 + 1500, phase="listing")
    record(s, PROFILE, "2026-10-08", "uid-c", t0 + 1510, phase="ingest")
    record(s, PROFILE, "2026-10-08", "uid-c", t0 + 3000, phase="publish")
    record(s, PROFILE, "2026-10-08", "uid-c", t0 + 4000, phase="iv")
    record(s, PROFILE, "2026-10-08", "uid-c", t0 + 6000, phase="names")
    record(s, PROFILE, "2026-10-08", "uid-c", t0 + 6500, phase="sync")
    assert rows(s, "SELECT phase, seq, started_ts - %d, finished_ts - %d FROM scan_run_phases ORDER BY seq" % (t0, t0)) == [
        ("listing", 0, 0, 1500),
        ("ingest", 1, 0, 1510),
        ("publish", 2, 1500, 3000),
        ("iv", 3, 3000, 4000),
        ("names", 4, 3000, 6000),
        ("sync", 5, 6000, 6500),
    ]


def test_record_explicit_phase_starts_preserve_overlap_and_completion():
    s = sink()
    record(s, PROFILE, "2026-10-08", "live", 100, start=True)
    record(s, PROFILE, "2026-10-08", "live", 200, phase="publish")
    record(s, PROFILE, "2026-10-08", "live", 205, phase="names", phase_start=True)
    record(s, PROFILE, "2026-10-08", "live", 210, phase="iv", phase_start=True)
    assert rows(s, "SELECT phase, seq, started_ts, finished_ts, status FROM scan_run_phases ORDER BY seq") == [
        ("publish", 0, 100, 200, "done"),
        ("names", 1, 205, None, "running"),
        ("iv", 2, 210, None, "running"),
    ]
    record(s, PROFILE, "2026-10-08", "live", 300, phase="iv")
    record(s, PROFILE, "2026-10-08", "live", 400, phase="names")
    record(s, PROFILE, "2026-10-08", "live", 410, phase="names", phase_start=True)
    assert rows(s, "SELECT phase, seq, started_ts, finished_ts, status FROM scan_run_phases ORDER BY seq") == [
        ("publish", 0, 100, 200, "done"),
        ("names", 1, 205, 400, "done"),
        ("iv", 2, 210, 300, "done"),
    ]


def test_record_failed_exit_closes_running_phases():
    s = sink()
    record(s, PROFILE, "2026-10-08", "live", 100, start=True)
    record(s, PROFILE, "2026-10-08", "live", 200, phase="index", phase_start=True)
    record(s, PROFILE, "2026-10-08", "live", 250, exit_code=1)
    assert rows(s, "SELECT phase, started_ts, finished_ts, status, note FROM scan_run_phases") == [
        ("index", 200, 250, "failed", "failed (exit 1)"),
    ]


def test_phase_start_measures_nothing_and_does_not_reopen_a_finished_run():
    s = sink()
    record(s, PROFILE, "2026-10-08", "live", 100, start=True)
    begun = record(s, PROFILE, "2026-10-08", "live", 200, store=STORE, phase="publish", phase_start=True)
    assert (begun.phases, begun.outputs) == ((Phase("publish", 0, 200, None, "running"),), ())
    ended = record(s, PROFILE, "2026-10-08", "live", 300, store=STORE, phase="publish")
    assert ended.outputs == (Output("snapshot", "gs://data/snapshots/2026-10-08/", 50, 2),)
    record(s, PROFILE, "2026-10-08", "live", 310, exit_code=0)
    repeated = record(s, PROFILE, "2026-10-08", "live", 320, phase="publish", phase_start=True)
    assert (repeated.run.status, repeated.phases) == ("succeeded", ())
    assert rows(s, "SELECT phase, started_ts, finished_ts, status FROM scan_run_phases") == [
        ("publish", 200, 300, "done"),
    ]


def test_phases_from_markers():
    lines = task_lines(LOGS)["uid-a"]
    assert phases_of(PROFILE, lines, ts("2026-10-08T07:01:00")) == [
        Phase("listing", 0, ts("2026-10-08T07:01:00"), ts("2026-10-08T07:30:00"), "done", "wall"),
        Phase("ingest", 1, ts("2026-10-08T07:01:00"), ts("2026-10-08T07:30:00"), "done", "wall, overlapped the listing"),
        Phase("index", 2, ts("2026-10-08T07:30:00"), ts("2026-10-08T07:50:00"), "done", "wall"),
        Phase("publish", 3, ts("2026-10-08T07:50:00"), ts("2026-10-08T07:55:00"), "done", "wall"),
    ]


def test_phases_from_markers_concurrent():
    lines = [
        (ts("2026-10-08T07:30:00"), "PHASE listing: 1740s (wall)"),
        (ts("2026-10-08T07:50:00"), "PHASE publish: 2940s (wall)"),
        (ts("2026-10-08T08:05:00"), "PHASE iv: 3840s (wall)"),
        (ts("2026-10-08T08:40:00"), "PHASE names: 5940s (wall)"),
        (ts("2026-10-08T08:50:00"), "PHASE sync: 6540s (wall)"),
    ]
    assert phases_of(PROFILE, lines, ts("2026-10-08T07:01:00")) == [
        Phase("listing", 0, ts("2026-10-08T07:01:00"), ts("2026-10-08T07:30:00"), "done", "wall"),
        Phase("publish", 1, ts("2026-10-08T07:30:00"), ts("2026-10-08T07:50:00"), "done", "wall"),
        Phase("iv", 2, ts("2026-10-08T07:50:00"), ts("2026-10-08T08:05:00"), "done", "wall"),
        Phase("names", 3, ts("2026-10-08T07:50:00"), ts("2026-10-08T08:40:00"), "done", "wall"),
        Phase("sync", 4, ts("2026-10-08T08:40:00"), ts("2026-10-08T08:50:00"), "done", "wall"),
    ]


def test_phases_from_explicit_start_markers():
    assert phases_of(PROFILE, [
        (100, "PHASE-START listing: 0s (wall)"),
        (105, "PHASE-START ingest: 5s (wall)"),
        (200, "PHASE listing: 100s (wall)"),
        (210, "PHASE ingest: 110s (wall)"),
        (215, "PHASE-START names: 115s (wall)"),
        (220, "PHASE-START iv: 120s (wall)"),
        (250, "PHASE iv: 150s (wall)"),
    ], 100) == [
        Phase("listing", 0, 100, 200, "done", "wall"),
        Phase("ingest", 1, 105, 210, "done", "wall"),
        Phase("names", 2, 215, None, "running"),
        Phase("iv", 3, 220, 250, "done", "wall"),
    ]


def test_reconstruct():
    recs = reconstruct(PROFILE, JOBS, LOGS, STORE, now=ts("2026-10-09T00:00:00"))
    summary = [(r.run.run_id, r.run.scan, r.run.kind, r.run.status, r.run.parent, r.run.gen, r.run.cost_usd, r.run.error,
                len(r.phases), [o.key for o in r.outputs]) for r in recs]
    assert summary == [
        ("uid-n", "2026-10-06", "scan", "nop", None, None, 0.0333, None, 0, []),
        ("uid-f", "2026-10-07", "scan", "failed", None, None, 0.6333, "exit 1: 'dt-cloud job submit-listing -d 2026-10-07' (line 222)", 0, []),
        ("uid-a", "2026-10-08", "scan", "succeeded", None, "20261008T070217Z", 2.0, None, 4,
         ["listing", "listing/b1", "listing/b2", "index", "index/attr", "index/path-index", "static", "static/deltas/2026-10-08"]),
        ("uid-l", "2026-10-08", "listing", "succeeded", "uid-a", None, 0.45, None, 0, []),
        ("uid-r", "2026-10-08", "reproc", "succeeded", None, "20261008T120000Z", 1.0, None, 1,
         ["index", "index/path-index", "snapshot"]),
    ]
    reproc = recs[-1]
    assert reproc.run.job_name == "snap-reproc"
    assert reproc.run.started_ts == ts("2026-10-08T12:00:00")
    assert reproc.run.finished_ts == ts("2026-10-08T12:30:00")
    assert [(o.key, o.bytes, o.objects, o.rows) for o in reproc.outputs] == [
        ("index", 930, 2, None), ("index/path-index", 930, 2, 5999), ("snapshot", 50, 2, None),
    ]


def test_reconstruct_writes_idempotently():
    s = sink()
    now = ts("2026-10-09T00:00:00")
    for _ in range(2):
        for rec in reconstruct(PROFILE, JOBS, LOGS, STORE, now=now):
            s.execute(record_sql(rec, now))
    assert rows(s, "SELECT COUNT(*) FROM scan_runs") == [(5,)]
    assert rows(s, "SELECT COUNT(*) FROM scan_run_phases") == [(5,)]
    assert rows(s, "SELECT COUNT(*) FROM scan_run_outputs") == [(11,)]


def test_log_filter():
    since = dt.datetime(2026, 9, 9, tzinfo=dt.timezone.utc)
    assert log_filter(PROFILE, since) == (
        'log_id("batch_task_logs") AND timestamp >= "2026-09-09T00:00:00Z" AND ('
        'textPayload=~"^PHASE " OR textPayload=~"^PHASE-START " OR textPayload=~"^NOP " OR textPayload=~"^\\\\+\\\\+ fail_alert " OR textPayload=~"^\\\\+\\\\+ scan_err " OR '
        'textPayload=~"^DONE ")'
    )


def test_failure_from_either_error_marker():
    assert [failure_of(PROFILE, {}, [(0, "+ cp a b"), (1, ln)]) for ln in (
        "++ fail_alert 1 222 'dt-cloud job submit-listing -d 2026-10-07'",
        "++ scan_err 3 40 'cp a b'",
        "++ SR_ERR='exit 1: cp a b (run.sh:40)'",
    )] == ["exit 1: 'dt-cloud job submit-listing -d 2026-10-07' (line 222)", "exit 3: 'cp a b' (line 40)", None]


def test_batch_failure_reasons():
    def failed(desc):
        return {"status": {"statusEvents": [{"description": desc}]}}

    assert [failure_of(PROFILE, failed(d), []) for d in (
        'Job state is set from RUNNING to FAILED for job j.Job failed due to task failure. Specifically, task with index 0 failed due to the following task event: "Task state is updated from RUNNING to FAILED on zones/z/instances/1 with exit code 137."',
        'Job state is set from RUNNING to FAILED for job j.Job failed due to task failure. Specifically, task with index 0 failed due to the following task event: "Task state is updated from RUNNING to FAILED on zones/z/instances/1 due to task runs over the maximum runtime with exit code 50005."',
        "Job state is set from CANCELLATION_IN_PROGRESS to CANCELLED for job j.",
    )] == ["Batch: task failed (exit 137)", "Batch: over the maximum runtime (exit 50005)", "Batch: cancelled"]


def test_exit_trap_after_a_cancel_keeps_it():
    # a cancel is final: the head's exit trap after it (the SIGTERM a cancel sends) records no failure, nor its reason
    s = sink()
    record(s, PROFILE, "2026-10-08", "uid-7", 10, start=True)
    s.execute(["UPDATE scan_runs SET status = 'cancelled', error = 'cancelled from /scans', finished_ts = 20 WHERE run_id = 'uid-7'"])
    run = record(s, PROFILE, "2026-10-08", "uid-7", 21, exit_code=143, error="head terminated (signal; session s1)").run
    assert (run.status, rows(s, "SELECT status, error, finished_ts FROM scan_runs")) == (
        "cancelled", [("cancelled", "cancelled from /scans", 21)])


def test_exit_trap_after_a_nop_keeps_it():
    s = sink()
    record(s, PROFILE, "2026-10-08", "uid-6", 10, start=True)
    record(s, PROFILE, "2026-10-08", "uid-6", 20, nop=True)
    record(s, PROFILE, "2026-10-08", "uid-6", 21, exit_code=0)
    assert rows(s, "SELECT status, started_ts, finished_ts FROM scan_runs") == [("nop", 10, 21)]


# ── the generic seam: stated job facts, a step's own time, the store, unbilled phases ───────────────────


QUEUED = parse_profile({
    "name": "queued",
    "store": "primary",
    "run_id_env": ["JOB_ID", "BATCH_JOB_UID"],
    "unbilled": ["capture", "queue"],
    "prices": {"box-1": 0.36},
    "spot_factor": 0.5,
})


def test_profile_run_id_env_and_unbilled():
    assert (PROFILE.run_id_env, PROFILE.unbilled) == (("BATCH_JOB_UID",), ())
    assert (QUEUED.run_id_env, QUEUED.unbilled) == (("JOB_ID", "BATCH_JOB_UID"), ("capture", "queue"))
    assert [env_run_id(QUEUED, e) for e in ({"JOB_ID": "j1", "BATCH_JOB_UID": "u1"}, {"JOB_ID": " ", "BATCH_JOB_UID": "u1"}, {})] == [
        "j1", "u1", None,
    ]


def test_record_stated_facts_and_cost_over_billed_time():
    """A run that starts before its job (the capture it ingests, then the queue): facts stated at the start, each step
    at its own time, the cost at the finish over the billed time only (here 1000 s of 1600 s)."""
    s = sink()
    facts = dict(job_name="ingest-1", region="us-east-1", machine="box-1", spot=True, tasks=None, image="img:abc")
    record(s, QUEUED, "2026-10-14T0600", "job-1", 1000, start=True, kind="ingest", facts=facts)
    record(s, QUEUED, "2026-10-14T0600", "job-1", 1400, kind="ingest", phase="capture")
    record(s, QUEUED, "2026-10-14T0600", "job-1", 1600, kind="ingest", phase="queue")
    record(s, QUEUED, "2026-10-14T0600", "job-1", 2100, kind="ingest", phase="fetch")
    done = record(s, QUEUED, "2026-10-14T0600", "job-1", 2600, kind="ingest", phase="index-sync")
    assert done.run.cost_usd is None
    fin = record(s, QUEUED, "2026-10-14T0600", "job-1", 2600, kind="ingest", exit_code=0)
    assert fin.run.cost_usd == 0.05  # 0.36 $/h × 0.5 (spot) × 1000 s
    assert rows(s, "SELECT run_id, kind, status, store, started_ts, finished_ts, job_name, region, machine, spot, tasks, image, cost_usd FROM scan_runs") == [
        ("job-1", "ingest", "succeeded", "primary", 1000, 2600, "ingest-1", "us-east-1", "box-1", 1, None, "img:abc", 0.05),
    ]
    assert rows(s, "SELECT phase, seq, started_ts, finished_ts, status FROM scan_run_phases ORDER BY seq") == [
        ("capture", 0, 1000, 1400, "done"),
        ("queue", 1, 1400, 1600, "done"),
        ("fetch", 2, 1600, 2100, "done"),
        ("index-sync", 3, 2100, 2600, "done"),
    ]


def test_record_failed_finish_costs_billed_time_too():
    s = sink()
    record(s, QUEUED, "2026-10-14T0600", "job-2", 0, start=True, facts={"machine": "box-1", "spot": False})
    record(s, QUEUED, "2026-10-14T0600", "job-2", 3000, phase="queue")
    fin = record(s, QUEUED, "2026-10-14T0600", "job-2", 6600, exit_code=1, failed_phase="fetch")
    assert (fin.run.status, fin.run.failed_phase, fin.run.error, fin.run.cost_usd) == ("failed", "fetch", "exit 1", 0.36)


def test_record_without_a_priced_machine_has_no_cost():
    s = sink()
    record(s, QUEUED, "2026-10-14T0600", "job-3", 0, start=True, facts={"machine": "unpriced"})
    assert record(s, QUEUED, "2026-10-14T0600", "job-3", 3600, exit_code=0).run.cost_usd is None
    record(s, QUEUED, "2026-10-14T0600", "job-4", 0, start=True)
    assert record(s, QUEUED, "2026-10-14T0600", "job-4", 3600, exit_code=0).run.cost_usd is None


def test_labelled_cost_sums_the_jobs_carrying_every_label():
    def tagged(name, machine, labels, end="2026-10-08T08:01:00Z"):
        j = job(name, f"uid-{name}", "2026-10-08T07:00:00Z", "SUCCEEDED",
                [(*RUNNING, "2026-10-08T07:01:00Z"), ("RUNNING", "SUCCEEDED", end)], machine=machine)
        return {**j, "labels": labels}

    jobs = [
        tagged("nf-a", "m-32", {"nf-session": "s1", "deployment": "cw-s3"}),           # 1 h × 2.0 $/h
        tagged("nf-b", "m-32", {"nf-session": "s1"}, end="2026-10-08T07:31:00Z"),     # 0.5 h × 2.0 $/h
        tagged("nf-c", "unpriced", {"nf-session": "s1"}),                             # unpriced: left out
        tagged("nf-d", "m-32", {"nf-session": "s2"}),                                 # another session
    ]
    assert labelled_cost(PROFILE, jobs, {"nf-session": "s1"}) == 3.0
    assert labelled_cost(PROFILE, jobs, {"nf-session": "s1", "deployment": "cw-s3"}) == 2.0
    assert labelled_cost(PROFILE, jobs, {"nf-session": "s3"}) is None


def test_record_finish_adds_the_runs_other_jobs_cost():
    s = sink()
    record(s, QUEUED, "2026-10-14T0600", "job-6", 0, start=True, facts={"machine": "box-1", "spot": False})
    fin = record(s, QUEUED, "2026-10-14T0600", "job-6", 3600, exit_code=0, extra_cost=1.25)
    assert fin.run.cost_usd == 1.61  # 0.36 $/h × 1 h + 1.25
    record(s, QUEUED, "2026-10-14T0600", "job-7", 0, start=True, facts={"machine": "unpriced"})
    assert record(s, QUEUED, "2026-10-14T0600", "job-7", 3600, exit_code=0, extra_cost=1.25).run.cost_usd is None


def test_record_refuses_unknown_facts():
    with pytest.raises(ValueError) as e:
        record(sink(), QUEUED, "2026-10-14T0600", "job-5", 0, start=True, facts={"zone": "z"})
    assert str(e.value) == "scan-run: unknown job facts ['zone']"


def test_record_cli_store_at_facts_and_run_id_env(tmp_path, monkeypatch):
    profile = tmp_path / "scan-runs.json"
    profile.write_text(json.dumps({"store": "primary", "run_id_env": ["JOB_ID"], "unbilled": ["queue"], "prices": {"box-1": 0.36}}))
    db = tmp_path / "runs.sqlite"
    SqliteSink(db, ddl=DDL)
    monkeypatch.setenv("JOB_ID", "job-9")
    monkeypatch.delenv("BATCH_JOB_UID", raising=False)
    base = ["record", "-c", str(profile), "-s", str(db), "-M", "-K", "nas", "-k", "ingest"]
    calls = [
        ["-S", "-t", "100", "-m", "box-1", "--no-spot", "-T", "1", "-j", "ingest-9", "-R", "us-east-1", "-i", "img:1"],
        ["-P", "queue", "-t", "200"],
        ["-P", "fetch", "-t", "3800"],
        ["-x", "0", "-t", "3800"],
    ]
    for c in calls:
        r = CliRunner().invoke(cli, [*base, *c, "2026-10-14T0600"])
        assert (r.exit_code, r.exception, r.stdout) == (0, None, "")
    s = SqliteSink(db)
    assert rows(s, "SELECT run_id, kind, status, store, started_ts, finished_ts, job_name, region, machine, spot, tasks, image, cost_usd, source FROM scan_runs") == [
        ("job-9", "ingest", "succeeded", "nas", 100, 3800, "ingest-9", "us-east-1", "box-1", 0, 1, "img:1", 0.36, "job"),
    ]
    assert rows(s, "SELECT phase, started_ts, finished_ts FROM scan_run_phases ORDER BY seq") == [("queue", 100, 200), ("fetch", 200, 3800)]


def test_record_cli_without_a_run_id_reports_and_exits_zero(tmp_path, monkeypatch):
    profile = tmp_path / "scan-runs.json"
    profile.write_text(json.dumps({"run_id_env": ["JOB_ID"]}))
    monkeypatch.delenv("JOB_ID", raising=False)
    said: list[str] = []
    monkeypatch.setattr(scan_runs, "err", said.append)  # `err` writes the stderr bound at import
    r = CliRunner().invoke(cli, ["record", "-c", str(profile), "-n", "-S", "2026-10-14T0600"])
    assert (r.exit_code, r.stdout, said) == (
        0, "", ["scan-run record failed (the scan continues): SystemExit: scan-run: no run id: pass -r or set $JOB_ID"],
    )


def test_phase_sql_names_the_task_columns_only_when_known():
    """A one-VM run's phase writes no task columns, so a D1 without them (before `scan-run-phase-jobs`) still takes it."""
    head = ("INSERT INTO scan_run_phases (run_id, phase, seq, started_ts, finished_ts, status, note{c}) "
            "VALUES ('u1', 'list', 0, 1, 2, 'done', NULL{v}) ON CONFLICT(run_id, phase) DO UPDATE SET seq = excluded.seq, "
            "status = excluded.status, started_ts = COALESCE(excluded.started_ts, scan_run_phases.started_ts), "
            "finished_ts = COALESCE(excluded.finished_ts, scan_run_phases.finished_ts), "
            "note = CASE WHEN excluded.finished_ts IS NOT NULL AND scan_run_phases.finished_ts IS NULL THEN excluded.note "
            "ELSE COALESCE(excluded.note, scan_run_phases.note) END{u}")
    assert scan_runs.phase_sql("u1", Phase("list", 0, 1, 2)) == head.format(c="", v="", u="")
    assert scan_runs.phase_sql("u1", Phase("list", 0, 1, 2, job_name="nf-1", machine="e2-standard-4")) == head.format(
        c=", job_name, machine", v=", 'nf-1', 'e2-standard-4'",
        u=", job_name = COALESCE(excluded.job_name, scan_run_phases.job_name), machine = COALESCE(excluded.machine, scan_run_phases.machine)",
    )


def test_d1_sink_reads_the_database_id_when_made(monkeypatch):
    """`scan head` sets `$D1_DB_ID` from the profile after `index_footer` (whose `D1_DB_ID` is read at import) is loaded;
    the sink takes the env's value then, not the stale one (the generic head's first prod run recorded no start)."""
    from disky_cloud import index_footer

    monkeypatch.setattr(index_footer, "D1_DB_ID", "")
    monkeypatch.setattr(index_footer, "_creds", lambda: ("tok", "acct"))
    monkeypatch.setenv("D1_DB_ID", "db-from-profile")
    assert scan_runs.D1Sink().db_id == "db-from-profile"
    monkeypatch.delenv("D1_DB_ID")
    with pytest.raises(SystemExit) as e:
        scan_runs.D1Sink()
    assert str(e.value) == "scan-run: no D1 database: set $D1_DB_ID to this deployment's D1 (or pass --sqlite / -n)"


# ── reconcile: `running` rows whose Batch job ended without recording it ──────


def batch_job_doc(state: str, *events: tuple[str, str]) -> dict:
    return {"status": {"state": state, "statusEvents": [{"eventTime": t, "description": d} for t, d in events]}}


RUN_EV = ("2026-10-18T07:02:00Z", "Job state is set from SCHEDULED to RUNNING for job projects/p/locations/r1/jobs/j1.")
FAILED_EV = ("2026-10-18T11:02:00.123456789Z",
             "Job state is set from RUNNING to FAILED for job projects/p/locations/r1/jobs/j1.\nJob failed due to task "
             "failure. Specifically, task with index 0 failed due to the following task event: \"Task state is updated "
             "from RUNNING to FAILED on zones/r1-a/instances/1 due to maximum runtime exceeded.\"")


def reconcile_fixture() -> tuple[SqliteSink, int]:
    """Rows in every state `reconcile` must tell apart, all but `fresh` last written 2 h before `now`."""
    s = sink()
    t0 = ts("2026-10-18T07:01:00")
    now = t0 + 4 * 86400
    old = now - 7200

    def run(rid: str, status: str = "running", job: str | None = None, store: str = "primary", at: int = old) -> None:
        s.execute([scan_runs.run_sql(Run(rid, "2026-10-18T0701", "scan", status, store=store, started_ts=t0, job_name=job,
                                         region="r1" if job else None), at)])

    run("failed", job="j-failed")
    s.execute([scan_runs.phase_sql("failed", Phase("listing", 0, t0, t0 + 600)),
               scan_runs.phase_sql("failed", Phase("index", 1, t0 + 600, None, "running"))])
    run("succeeded", job="j-succeeded")
    run("gone", job="j-gone")
    run("live", job="j-live")
    run("broken", job="j-broken")
    run("fresh", job="j-fresh", at=now - 60)
    run("nojob")
    run("other-store", job="j-failed", store="meta")
    run("done", status="succeeded", job="j-failed")
    return s, now


def fake_batch(calls: list[tuple[str, str]]):
    jobs = {
        "j-failed": batch_job_doc("FAILED", RUN_EV, FAILED_EV),
        "j-succeeded": batch_job_doc("SUCCEEDED", RUN_EV, ("2026-10-18T09:00:00Z", "Job state is set from RUNNING to SUCCEEDED for job j2.")),
        "j-gone": None,
        "j-live": batch_job_doc("RUNNING", RUN_EV),
    }

    def lookup(name: str, region: str):
        calls.append((name, region))
        if name == "j-broken":
            raise RuntimeError("403 Forbidden")
        return jobs[name]

    return lookup


FAILED_ERROR = ("lost: Batch job FAILED; last event: Job state is set from RUNNING to FAILED for job "
                "projects/p/locations/r1/jobs/j1. Job failed due to task failure. Specifically, task with index 0 "
                "failed due to the following task event: \"Task state is upd…")  # `clip_error`: 240 characters


def test_reconcile_marks_runs_whose_batch_job_ended_failed():
    s, now = reconcile_fixture()
    old = now - 7200
    calls: list[tuple[str, str]] = []
    said: list[str] = []
    lost = scan_runs.reconcile(s, PROFILE, now, fake_batch(calls), log=said.append)
    assert calls == [("j-failed", "r1"), ("j-succeeded", "r1"), ("j-gone", "r1"), ("j-live", "r1"), ("j-broken", "r1")]
    assert lost == [
        scan_runs.Lost("failed", "2026-10-18T0701", FAILED_ERROR, ts("2026-10-18T11:02:00"), "index"),
        scan_runs.Lost("succeeded", "2026-10-18T0701",
                       "lost: Batch job SUCCEEDED, but the run never recorded its end; last event: Job state is set from "
                       "RUNNING to SUCCEEDED for job j2.", ts("2026-10-18T09:00:00")),
        scan_runs.Lost("gone", "2026-10-18T0701", "lost: Batch job not found (deleted)", old),
    ]
    assert rows(s, "SELECT run_id, store, status, failed_phase, error, finished_ts, updated_ts FROM scan_runs ORDER BY run_id") == [
        ("broken", "primary", "running", None, None, None, old),
        ("done", "primary", "succeeded", None, None, None, old),
        ("failed", "primary", "failed", "index", FAILED_ERROR, ts("2026-10-18T11:02:00"), now),
        ("fresh", "primary", "running", None, None, None, now - 60),
        ("gone", "primary", "failed", None, "lost: Batch job not found (deleted)", old, now),
        ("live", "primary", "running", None, None, None, old),
        ("nojob", "primary", "running", None, None, None, old),
        ("other-store", "meta", "running", None, None, None, old),
        ("succeeded", "primary", "failed", None,
         "lost: Batch job SUCCEEDED, but the run never recorded its end; last event: Job state is set from RUNNING to "
         "SUCCEEDED for job j2.", ts("2026-10-18T09:00:00"), now),
    ]
    t0 = ts("2026-10-18T07:01:00")
    assert rows(s, "SELECT run_id, phase, started_ts, finished_ts, status, note FROM scan_run_phases ORDER BY seq") == [
        ("failed", "listing", t0, t0 + 600, "done", None),
        ("failed", "index", t0 + 600, ts("2026-10-18T11:02:00"), "failed", "failed (lost)"),
    ]
    assert said == [
        f"scan-run reconcile: failed (2026-10-18T0701) → failed: {FAILED_ERROR}",
        "scan-run reconcile: succeeded (2026-10-18T0701) → failed: lost: Batch job SUCCEEDED, but the run never "
        "recorded its end; last event: Job state is set from RUNNING to SUCCEEDED for job j2.",
        "scan-run reconcile: gone (2026-10-18T0701) → failed: lost: Batch job not found (deleted)",
        "scan-run reconcile: broken (2026-10-18T0701): Batch lookup failed: RuntimeError: 403 Forbidden",
        "scan-run reconcile: nojob (2026-10-18T0701): no Batch job recorded; left running",
    ]
    # idempotent: nothing left to reconcile but the rows it leaves alone
    calls.clear()
    assert scan_runs.reconcile(s, PROFILE, now + 60, fake_batch(calls), log=said.append) == []
    assert calls == [("j-live", "r1"), ("j-broken", "r1")]


def test_reconcile_looks_an_iris_heads_job_up_on_its_cluster():
    """A run whose head was an Iris job (`region` `iris:<cluster>`) goes to the Iris lookup, never Batch's; without one
    it's left running."""
    s = sink()
    t0 = ts("2026-10-18T07:01:00")
    now, old = t0 + 86400, t0 + 86400 - 7200
    for rid, job, region in (("killed", "/disky/k", "iris:cw-x"), ("live", "/disky/l", "iris:cw-x"), ("batch", "j-live", "r1")):
        s.execute([scan_runs.run_sql(Run(rid, "2026-10-18T0701", "scan", "running", started_ts=t0, job_name=job, region=region), old)])
    batch: list[tuple[str, str]] = []
    iris: list[tuple[str, str]] = []

    def iris_lookup(cluster: str, job: str):
        iris.append((cluster, job))
        return {"/disky/k": ("cancelled", t0 + 600), "/disky/l": None}[job]

    said: list[str] = []
    lost = scan_runs.reconcile(s, PROFILE, now, fake_batch(batch), log=said.append, iris=iris_lookup)
    assert (batch, iris) == ([("j-live", "r1")], [("cw-x", "/disky/k"), ("cw-x", "/disky/l")])
    assert lost == [scan_runs.Lost("killed", "2026-10-18T0701", "cancelled", t0 + 600, None, "cancelled")]
    assert rows(s, "SELECT run_id, status, error, finished_ts FROM scan_runs ORDER BY run_id") == [
        ("batch", "running", None, None), ("killed", "cancelled", "cancelled", t0 + 600), ("live", "running", None, None)]
    said.clear()
    assert scan_runs.reconcile(s, PROFILE, now, fake_batch(batch), log=said.append) == []
    assert said == ["scan-run reconcile: live (2026-10-18T0701): an Iris job (cw-x) and no Iris lookup; left running"]


def test_reconcile_threshold_skip_and_dry_run(capsys):
    s, now = reconcile_fixture()
    before = rows(s, "SELECT * FROM scan_runs ORDER BY run_id")
    calls: list[tuple[str, str]] = []
    assert scan_runs.reconcile(s, PROFILE, now, fake_batch(calls), after_s=3 * 3600, log=lambda m: None) == []
    assert calls == []
    lost = scan_runs.reconcile(s, PROFILE, now, fake_batch(calls), out=PrintSink(), skip="failed", log=lambda m: None)
    assert [x.run_id for x in lost] == ["succeeded", "gone"]
    assert rows(s, "SELECT * FROM scan_runs ORDER BY run_id") == before
    end = ts("2026-10-18T09:00:00")
    assert capsys.readouterr().out.splitlines() == [
        f"UPDATE scan_run_phases SET status = 'failed', finished_ts = {end}, note = 'failed (lost)' "
        "WHERE run_id = 'succeeded' AND status = 'running' AND finished_ts IS NULL;",
        "UPDATE scan_runs SET status = 'failed', error = 'lost: Batch job SUCCEEDED, but the run never recorded its end; "
        f"last event: Job state is set from RUNNING to SUCCEEDED for job j2.', finished_ts = COALESCE(finished_ts, {end}), "
        f"failed_phase = COALESCE(failed_phase, NULL), updated_ts = {now} WHERE run_id = 'succeeded' AND status = 'running';",
        f"UPDATE scan_run_phases SET status = 'failed', finished_ts = {now - 7200}, note = 'failed (lost)' "
        "WHERE run_id = 'gone' AND status = 'running' AND finished_ts IS NULL;",
        "UPDATE scan_runs SET status = 'failed', error = 'lost: Batch job not found (deleted)', "
        f"finished_ts = COALESCE(finished_ts, {now - 7200}), failed_phase = COALESCE(failed_phase, NULL), "
        f"updated_ts = {now} WHERE run_id = 'gone' AND status = 'running';",
    ]


CANCEL_EV = ("2026-10-18T08:00:00Z", "Job state is set from RUNNING to CANCELLED.")


def test_reconcile_marks_a_cancelled_jobs_run_cancelled_not_failed():
    # runs whose head never recorded its end, their Batch jobs CANCELLED at 08:00: stopped on purpose, never a failure
    # (`stopped`; `at-cancel`, whose listing step wrote its own failure as the cancel stopped it), unless a step had
    # already failed on its own before the cancel (`failed-first`): that failure is real, and the run stays failed
    s, now = reconcile_fixture()
    t0, end = ts("2026-10-18T07:01:00"), ts("2026-10-18T08:00:00")
    for rid, listing in [("stopped", None), ("failed-first", Phase("listing", 0, t0, t0 + 600, "failed", "failed (exit 1)")),
                         ("at-cancel", Phase("listing", 0, t0, end, "failed", "failed (exit 143)"))]:
        s.execute([scan_runs.run_sql(Run(rid, "2026-10-18T0701", "scan", "running", started_ts=t0, job_name=f"j-{rid}", region="r1"), now - 7200),
                   scan_runs.phase_sql(rid, Phase("index", 1, t0 + 600, None, "running"))]
                  + ([scan_runs.phase_sql(rid, listing)] if listing else []))
    jobs = {f"j-{rid}": batch_job_doc("CANCELLED", RUN_EV, CANCEL_EV) for rid in ("stopped", "failed-first", "at-cancel")}
    said: list[str] = []
    lost = scan_runs.reconcile(s, PROFILE, now, lambda name, region: jobs.get(name, batch_job_doc("RUNNING", RUN_EV)), log=said.append)
    assert lost == [
        scan_runs.Lost("stopped", "2026-10-18T0701", "cancelled", end, "index", "cancelled"),
        scan_runs.Lost("failed-first", "2026-10-18T0701", "cancelled", end, "index", "failed"),
        scan_runs.Lost("at-cancel", "2026-10-18T0701", "cancelled", end, "index", "cancelled"),
    ]
    assert said == [
        "scan-run reconcile: nojob (2026-10-18T0701): no Batch job recorded; left running",
        "scan-run reconcile: stopped (2026-10-18T0701) → cancelled: cancelled",
        "scan-run reconcile: failed-first (2026-10-18T0701) → failed: cancelled (a step had failed before it)",
        "scan-run reconcile: at-cancel (2026-10-18T0701) → cancelled: cancelled",
    ]
    assert rows(s, "SELECT run_id, status, error, failed_phase, finished_ts FROM scan_runs "
                   "WHERE run_id IN ('stopped', 'failed-first', 'at-cancel') ORDER BY run_id") == [
        ("at-cancel", "cancelled", "cancelled", "index", end),
        ("failed-first", "failed", "cancelled", "index", end),
        ("stopped", "cancelled", "cancelled", "index", end),
    ]
    assert rows(s, "SELECT run_id, phase, status, note, finished_ts FROM scan_run_phases "
                   "WHERE run_id IN ('stopped', 'failed-first', 'at-cancel') ORDER BY run_id, seq") == [
        ("at-cancel", "listing", "failed", "failed (exit 143)", end),
        ("at-cancel", "index", "failed", "cancelled", end),
        ("failed-first", "listing", "failed", "failed (exit 1)", t0 + 600),
        ("failed-first", "index", "failed", "cancelled", end),
        ("stopped", "index", "failed", "cancelled", end),
    ]


def test_batch_cancelled_relabels_only_a_signal_failure_of_that_job():
    # Batch says the job was cancelled: the head's exit trap had recorded the cancel's SIGTERM as a failure, closing its
    # running step at its own write; `failed-first`'s listing step had failed on its own before, so its failure stands
    s = sink()
    t0 = ts("2026-10-18T07:01:00")
    for rid, job, region, error in [("trapped", "j1", "r1", "head terminated (signal; session s1)"), ("crashed", "j1", "r1", "exit 1"),
                                    ("elsewhere", "j1", "r2", "head terminated (signal; session s2)"),
                                    ("other", "j2", "r1", "head terminated (signal; session s3)"),
                                    ("failed-first", "j1", "r1", "head terminated (signal; session s4)")]:
        s.execute([scan_runs.run_sql(Run(rid, "2026-10-18T0701", "scan", "failed", started_ts=t0, finished_ts=t0 + 60, job_name=job,
                                         region=region, error=error), t0 + 60),
                   scan_runs.phase_sql(rid, Phase("index", 1, t0 + 30, t0 + 60, "failed", "failed (exit 143)"))])
    s.execute([scan_runs.phase_sql("failed-first", Phase("listing", 0, t0, t0 + 30, "failed", "failed (exit 1)"))])
    said: list[str] = []
    assert scan_runs.batch_cancelled(s, PROFILE, "j1", "r1", t0 + 120, log=said.append) == ["trapped"]
    assert rows(s, "SELECT run_id, status, error, updated_ts FROM scan_runs ORDER BY run_id") == [
        ("crashed", "failed", "exit 1", t0 + 60),
        ("elsewhere", "failed", "head terminated (signal; session s2)", t0 + 60),
        ("failed-first", "failed", "head terminated (signal; session s4)", t0 + 60),
        ("other", "failed", "head terminated (signal; session s3)", t0 + 60),
        ("trapped", "cancelled", "cancelled", t0 + 120),
    ]
    assert sorted(said) == [
        "scan-run: failed-first (2026-10-18T0701) stays failed: its Batch job j1 was cancelled after a step had failed",
        "scan-run: trapped (2026-10-18T0701) → cancelled: its Batch job j1 was cancelled",
    ]
    assert scan_runs.batch_cancelled(s, PROFILE, "j1", "r1", t0 + 180, log=lambda m: None) == []


@pytest.mark.parametrize("state", ["QUEUED", "SCHEDULED", "RUNNING", "CANCELLATION_IN_PROGRESS"])
def test_lost_reason_leaves_a_live_job(state):
    assert scan_runs.lost_reason(batch_job_doc(state, RUN_EV)) is None


def test_lost_reason_cancelled_and_deleting():
    assert scan_runs.lost_reason(batch_job_doc("CANCELLED", RUN_EV, ("2026-10-18T08:00:00Z", "Job state is set from RUNNING to CANCELLED."))) == (
        "cancelled", ts("2026-10-18T08:00:00"))
    assert scan_runs.lost_reason(batch_job_doc("DELETION_IN_PROGRESS", RUN_EV)) == (
        f"lost: Batch job DELETION_IN_PROGRESS; last event: {RUN_EV[1]}", None)


def test_reconcile_cli_store_and_threshold(tmp_path, monkeypatch):
    profile = tmp_path / "scan-runs.json"
    profile.write_text(json.dumps({"store": "primary", "project": "proj"}))
    db = tmp_path / "runs.sqlite"
    s = SqliteSink(db, ddl=DDL)
    s.execute([scan_runs.run_sql(Run("m1", "2026-10-18T0701", "scan", "running", store="meta", job_name="j", region="r1"), 1000),
               scan_runs.run_sql(Run("p1", "2026-10-18T0701", "scan", "running", job_name="j", region="r1"), 1000)])
    lookups: list[tuple[str, str, str]] = []
    monkeypatch.setattr(scan_runs, "batch_lookup", lambda project, name, region: lookups.append((project, name, region)))
    monkeypatch.setattr(scan_runs, "_now", lambda: 1000 + 1800)
    base = ["reconcile", "-c", str(profile), "-s", str(db)]
    for args in (["-K", "meta"], ["-K", "meta", "-a", "20m"]):
        r = CliRunner().invoke(cli, [*base, *args])
        assert (r.exit_code, r.exception, r.stdout) == (0, None, "")
    assert lookups == [("proj", "j", "r1")]
    assert rows(s, "SELECT run_id, status, finished_ts, updated_ts FROM scan_runs ORDER BY run_id") == [
        ("m1", "failed", 1000, 2800),
        ("p1", "running", None, 1000),
    ]
    # no project: a Batch run can't be looked up (logged, left running); an Iris run's head still could be
    profile.write_text(json.dumps({"store": "primary"}))
    said: list[str] = []
    monkeypatch.setattr(scan_runs, "err", said.append)
    r = CliRunner().invoke(cli, [*base, "-a", "20m"])
    assert (r.exit_code, r.exception, said) == (0, None, [
        "scan-run reconcile: p1 (2026-10-18T0701): Batch lookup failed: LookupError: the profile names no project (its runs' Batch jobs can't be looked up)",
        "scan-run reconcile: 0 lost runs",
    ])


@pytest.mark.parametrize("state", ["SUBMITTED", "PENDING", "RUNNABLE", "STARTING", "RUNNING"])
def test_aws_reconcile_keeps_live_jobs(state):
    assert scan_runs.aws_lost_reason({"status": state}) is None


def test_aws_reconcile_terminal_facts_and_unknown_retention():
    assert scan_runs.aws_lost_reason({
        "status": "FAILED", "statusReason": "Job attempt duration\nexceeded timeout", "stoppedAt": 1234567,
    }) == ("lost: AWS Batch job FAILED; Job attempt duration exceeded timeout", 1234)
    assert scan_runs.aws_lost_reason({"status": "SUCCEEDED", "stoppedAt": 2345678}) == (
        "lost: AWS Batch job SUCCEEDED, but the run never recorded its end", 2345,
    )
    assert scan_runs.aws_lost_reason(None) == (
        "lost: AWS Batch job not found (outside retention or deleted)", None,
    )


def test_aws_reconcile_cli_uses_batch_id_for_meta_and_preserves_other_store(tmp_path, monkeypatch):
    rid = "12345678-1234-1234-1234-123456789abc"
    profile = tmp_path / "scan-runs.json"
    profile.write_text(json.dumps({"store": "primary"}))
    db = tmp_path / "runs.sqlite"
    s = SqliteSink(db, ddl=DDL)
    for run_id, store in [(rid, "primary"), (f"{rid}-meta", "meta")]:
        s.execute([scan_runs.run_sql(Run(run_id, "2026-10-18T0701", "scan", "running", store=store,
                                         region="us-east-1", started_ts=900), 1000)])
        s.execute([scan_runs.phase_sql(run_id, Phase("index", 0, 950, None, "running"))])
    lookups = []

    def lookup(job_id, region):
        lookups.append((job_id, region))
        return {"status": "FAILED", "statusReason": "Job attempt duration exceeded timeout", "stoppedAt": 1200000}

    monkeypatch.setattr(scan_runs, "aws_batch_lookup", lookup)
    monkeypatch.setattr(scan_runs, "_now", lambda: 3000)
    args = ["reconcile", "-b", "aws", "-c", str(profile), "-s", str(db), "-K", "meta"]
    before = rows(s, "SELECT * FROM scan_runs ORDER BY run_id")
    dry = CliRunner().invoke(cli, [*args, "-n"])
    assert (dry.exit_code, dry.exception) == (0, None)
    assert rows(s, "SELECT * FROM scan_runs ORDER BY run_id") == before
    result = CliRunner().invoke(cli, args)
    assert (result.exit_code, result.exception, result.stdout) == (0, None, "")
    assert lookups == [(rid, "us-east-1"), (rid, "us-east-1")]
    assert rows(s, "SELECT run_id, status, finished_ts, failed_phase FROM scan_runs ORDER BY run_id") == [
        (rid, "running", None, None), (f"{rid}-meta", "failed", 1200, "index"),
    ]
    assert rows(s, "SELECT run_id, status, finished_ts FROM scan_run_phases ORDER BY run_id") == [
        (rid, "running", None), (f"{rid}-meta", "failed", 1200),
    ]
    again = CliRunner().invoke(cli, args)
    assert (again.exit_code, again.exception, again.stdout) == (0, None, "")
    assert lookups == [(rid, "us-east-1"), (rid, "us-east-1")]


def test_aws_job_id_rejects_non_batch_runs():
    assert [scan_runs.aws_run_job({"run_id": rid}) for rid in [
        "12345678-1234-1234-1234-123456789abc", "12345678-1234-1234-1234-123456789abc-meta", "local-run", "task-id-meta",
    ]] == ["12345678-1234-1234-1234-123456789abc", "12345678-1234-1234-1234-123456789abc", None, None]


def test_one_verified_repair_can_link_multiple_scans_without_rewriting_failures():
    s, job = recovery_fixture()
    record(s, PROFILE, '2026-10-09', 'second', 100, start=True)
    record(s, PROFILE, '2026-10-09', 'second', 200, phase='names', note='failed (exit 1)')
    record(s, PROFILE, '2026-10-09', 'second', 210, exit_code=0)
    original = s.query("SELECT * FROM scan_run_phases ORDER BY run_id, seq")
    for now in (400, 500):
        for parent in ('original', 'second'):
            rec = recovery_record(s, PROFILE, parent, 'names', job, now, 'Shared catch-up verified both scans', shared=True)
            write_all(s, [rec], now)
    assert rows(s, "SELECT run_id, parent, scan, kind, status, job_name, started_ts, finished_ts, cost_usd FROM scan_runs WHERE kind = 'phase-recovery' ORDER BY run_id") == [
        ('recovery/original/names', 'original', '2026-10-08', 'phase-recovery', 'succeeded', 'retry-names', 300, 360, None),
        ('recovery/second/names', 'second', '2026-10-09', 'phase-recovery', 'succeeded', 'retry-names', 300, 360, None),
    ]
    assert s.query("SELECT * FROM scan_run_phases WHERE run_id IN ('original', 'second') ORDER BY run_id, seq") == original


def test_phase_skip_is_an_explicit_skip_clause():
    """A phase note's `skipped[ (kind)]: reason` clause, at its start or after a comma; a verdict's `n skipped` and an
    `overlapped` lane note are not skips."""
    assert [scan_runs.phase_skip(n) for n in (
        "overlapped, skipped (busy): another coordinator holds the lease",
        "skipped: no current generation",
        "overlapped",
        "2 passed, 2 skipped (static-names skipped (busy): x), 0 failed",
        "failed (exit 1), overlapped",
        None,
    )] == [
        "skipped (busy): another coordinator holds the lease",
        "skipped: no current generation",
        None,
        None,
        None,
        None,
    ]


@pytest.mark.parametrize(('state', 'held', 'status', 'phase_status'), [
    ('FAILED', False, 'failed', 'failed'), ('SUCCEEDED', False, 'succeeded', 'done'),
    ('SUCCEEDED', True, 'nop', 'done'), ('RUNNING', False, 'running', 'running'),
])
def test_single_command_job_backfill(state, held, status, phase_status):
    profile = parse_profile({'jobs': [{
        'kind': 'poll', 'where': {'commands': 'poll'},
        'scan': [{'created': '%Y-%m-%dT%H%M'}], 'single_phase': 'poll',
        'nop_marker': '^lease held by ',
    }]})
    end = '2026-11-09T08:52:11Z'
    events = [(*RUNNING, '2026-11-09T08:21:23Z')]
    if state != 'RUNNING': events.append(('RUNNING', state, end))
    j = job('poller', 'poller-uid', '2026-11-09T08:20:23Z', state, events, commands=['poll --once'])
    logs = [log('poller-uid', end, 'lease held by other — skipping')] if held else []
    recs = reconstruct(profile, [j], logs, None, ts('2026-11-09T09:00:00Z'))
    assert len(recs) == 1
    r = recs[0]
    assert (r.run.kind, r.run.scan, r.run.parent, r.run.status, r.run.failed_phase) == (
        'poll', '2026-11-09T0820', None, status, 'poll' if state == 'FAILED' else None,
    )
    assert r.phases == (Phase(
        'poll', 0, ts('2026-11-09T08:21:23Z'), None if state == 'RUNNING' else ts(end), phase_status,
        'skipped: job reported no work' if held else 'backfilled from Batch task window; no phase markers retained',
    ),)
    assert r.outputs == ()
