"""Scan runs (specs/done/scan-runs-ui.md): what each scan job did — when it ran, its phases, what it wrote — recorded
in the site's D1 (`scan_runs`, `scan_run_phases`, `scan_run_outputs`; migration `0016_scan_runs.sql` in the cw
lineage) and shown at `/scans`.

Two writers share one record shape and one SQL path:
- `record`: the job itself, incrementally — `-S` at start, `-P <phase>` as each phase ends (measuring the outputs
  the profile ties to it), `-x <rc>` from its exit trap — so a failed run still leaves its record.
- `backfill` (`scan_runs_backfill`): past runs, reconstructed from the Batch API, Cloud Logging's phase markers and
  the data bucket.
- `reconcile` (also each `start`'s): `running` rows whose Batch job ended without its exit trap (maxRunDuration, a
  lost VM) marked failed, naming the job's state.

Nothing here assumes a deployment: the job kinds, markers, outputs and prices come from a profile (`Profile`), a JSON
file named by `-c` / `$SCAN_RUNS_PROFILE`, which each deployment branch checks in.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from functools import partial
from pathlib import Path
from typing import Protocol

from . import run_dag
from .d1_schema import table_ddl
from .heartbeat import Heartbeat, Tail, interval_of, join_all, pipe_kwargs, pump_all
from .heartbeat import scrub as scrub_secrets
from .scan_id import check_scan_id

err = partial(print, file=sys.stderr)

PROFILE_ENV = "SCAN_RUNS_PROFILE"
TABLES = ("scan_runs", "scan_run_phases", "scan_run_outputs", "scan_run_dags")
#: `cancelled`: stopped on purpose (/scans' Cancel, a Batch cancel), terminal and never a failure; migration
#: `scan-run-cancelled`. Final: a later write (the head's exit trap) never turns it back (`run_sql`, `record`).
STATUSES = ("running", "succeeded", "failed", "nop", "cancelled")
#: What started the run, as GitHub Actions' `event_name`: the deployment's cron (its job body sets `DT_TRIGGER=schedule`)
#: or a hand submit / resume (its submitter sets `manual`). Opt-in per deployment, with migration `scan-run-trigger`:
#: unset, nothing is recorded, and the digest goes by the clock. A scan's trigger is its first run's (`digest_quota.scan_triggers`).
TRIGGER_ENV = "DT_TRIGGER"
TRIGGERS = ("schedule", "manual")
#: Who started a manual run: the signed-in address the site's "Run a scan" dispatches as, or what a hand submit names
#: (`--update-env-vars DT_TRIGGER=manual,DT_TRIGGER_BY=<who>`). Recorded only on a manual run, with migration
#: `scan-run-trigger-by`; unset, the run's starter is unknown.
TRIGGER_BY_ENV = "DT_TRIGGER_BY"
#: An address or a handle (`ada@example.org`, `claude (disky-r2)`): nothing Slack's mrkdwn reads as markup (`<!channel>`,
#: `<@U…>`, `<url|text>`), since the scan-health thread renders it
TRIGGER_BY_RE = re.compile(r"[\w.+@:'() -]{1,200}")


def trigger_of(env: Mapping[str, str]) -> str | None:
    """`$DT_TRIGGER` (one of `TRIGGERS`); None when unset (a deployment that doesn't state its triggers)."""
    t = (env.get(TRIGGER_ENV) or "").strip() or None
    if t is not None and t not in TRIGGERS:
        raise ValueError(f"${TRIGGER_ENV}={t!r}: not one of {TRIGGERS}")
    return t


def trigger_by_of(env: Mapping[str, str], trigger: str | None) -> str | None:
    """`$DT_TRIGGER_BY` on a manual run (`TRIGGER_BY_RE`); None when unset or the run
    isn't manual (a cron's run has no starter)."""
    who = (env.get(TRIGGER_BY_ENV) or "").strip() or None
    if who is None or trigger != "manual":
        return None
    if not TRIGGER_BY_RE.fullmatch(who):
        raise ValueError(f"${TRIGGER_BY_ENV}: want an address or handle (letters, digits, `.+@:'()-`, spaces; at most 200)")
    return who


# ── The record ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Run:
    run_id: str
    scan: str
    kind: str
    status: str
    source: str = "job"
    store: str = "primary"
    parent: str | None = None
    failed_phase: str | None = None
    error: str | None = None
    started_ts: int | None = None
    finished_ts: int | None = None
    job_name: str | None = None
    region: str | None = None
    machine: str | None = None
    spot: int | None = None
    tasks: int | None = None
    image: str | None = None
    cost_usd: float | None = None
    gen: str | None = None
    #: `TRIGGERS`; None: unknown (a backfilled run, or a write that doesn't state it)
    trigger: str | None = None
    #: Who started a manual run (`TRIGGER_BY_ENV`); None: unknown, or not manual
    trigger_by: str | None = None


@dataclass(frozen=True)
class Phase:
    phase: str
    seq: int
    started_ts: int | None
    finished_ts: int | None
    status: str = "done"
    note: str | None = None
    #: The Batch job the phase ran in, when not the run's own (a Nextflow step's task), and its machine
    job_name: str | None = None
    machine: str | None = None
    #: The pipeline node that ran it: a Nextflow task's `<process> (<tag>)` (`$NF_PROCESS`, `$NF_TAG`)
    task: str | None = None


def phase_status(note: str | None) -> str:
    """Live notes and legacy `wall, failed …` markers carry nonfatal phase failures."""
    return "failed" if re.search(r"(?:^|,\s*)failed\b", note or "", re.IGNORECASE) else "done"


def phase_skip(note: str | None) -> str | None:
    """A phase's explicit skip: its note's `skipped[ (kind)]: reason` clause (at the start or after a comma, e.g.
    `overlapped, skipped (busy): …`), or None. The phase is done, but its work is not: the run reads short on
    /scans with this reason (`scanRunsModel.phaseSkip`; `partial` or `incomplete` by its step's `side`, `recovered` once
    done), and a later step may act on it (the probe's `-i`)."""
    m = re.search(r"(?:^|,\s*)(skipped(?: \([^)]*\))?: .+)$", note or "")
    return m[1] if m else None


@dataclass(frozen=True)
class Output:
    key: str
    uri: str
    bytes: int | None = None
    objects: int | None = None
    rows: int | None = None
    gen: str | None = None


@dataclass(frozen=True)
class Record:
    """One run as written: the row, its phases, its outputs."""
    run: Run
    phases: tuple[Phase, ...] = ()
    outputs: tuple[Output, ...] = ()
    #: The run's pipeline DAG: (engine, the engine-neutral graph's JSON, `run_dag`), written by its head's `finish -D`
    dag: tuple[str, str] | None = None


def lit(v: object) -> str:
    """A SQL literal (the D1 HTTP API takes one SQL string; values are inlined, quoted)."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(round(v, 4))
    return "'" + str(v).replace("'", "''") + "'"


# Columns an upsert never clears: a later partial write (a phase, the exit trap) leaves what it doesn't name alone.
_KEEP = ("parent", "failed_phase", "error", "started_ts", "finished_ts", "job_name", "region", "machine", "spot", "tasks",
         "image", "cost_usd", "gen", "trigger", "trigger_by")


def run_sql(run: Run, now: int) -> str:
    """Upsert a run row. Never `INSERT OR REPLACE` (it deletes the row, which the children's FKs refuse): on conflict
    the status, kind and scan move to this write's, a NULL field keeps the stored value, and `source` keeps the first
    writer's (a backfill completing a job-written run stays `job`). A `cancelled` row keeps its status and error."""
    if run.status not in STATUSES:
        raise ValueError(f"scan run {run.run_id}: status {run.status!r} not one of {STATUSES}")
    # `trigger` / `trigger_by` only when known, so a database without the column (migrations `scan-run-trigger`,
    # `scan-run-trigger-by`) still takes the run
    optional = {"trigger": run.trigger, "trigger_by": run.trigger_by}
    cols = [f.name for f in fields(Run) if f.name not in optional or optional[f.name] is not None] + ["updated_ts"]
    vals = [getattr(run, c) for c in cols[:-1]] + [now]
    sets = ["scan = excluded.scan", "kind = excluded.kind", "store = excluded.store", "updated_ts = excluded.updated_ts",
            "status = CASE WHEN scan_runs.status = 'cancelled' THEN 'cancelled' ELSE excluded.status END"]
    sets += [f"{c} = COALESCE(excluded.{c}, scan_runs.{c})" for c in _KEEP if c in cols and c != "error"]
    if "error" in cols:
        # a cancelled run keeps its cancel's reason: the exit trap's (`head terminated …`) is the cancel's effect
        sets.append("error = CASE WHEN scan_runs.status = 'cancelled' THEN scan_runs.error ELSE COALESCE(excluded.error, scan_runs.error) END")
    return (f"INSERT INTO scan_runs ({', '.join(cols)}) VALUES ({', '.join(lit(v) for v in vals)}) "
            f"ON CONFLICT(run_id) DO UPDATE SET {', '.join(sets)}")


def thread_url_sql(run_id: str, url: str) -> str:
    """Where the run's reply in its deployment's run thread is (`nominal.link_threads`: the reply's Slack permalink);
    migration `scan-run-thread-url`. A run reported again in a later thread moves to that reply."""
    return f"UPDATE scan_runs SET thread_url = {lit(url)} WHERE run_id = {lit(run_id)}"


def heartbeat_sql(run_id: str, now: int) -> str:
    """A running run's liveness: `updated_ts` alone, and only while the row is `running` (a beat racing the job's
    finishing write never moves its status back, nor stamps a finished row)."""
    return f"UPDATE scan_runs SET updated_ts = {lit(now)} WHERE run_id = {lit(run_id)} AND status = 'running'"


#: A phase write's note: a closing write (its `finished_ts`, over a running row's NULL) states the phase's final note,
#: replacing a phase heartbeat's live progress line (`phase_beat_sql`) even with NULL; any other write keeps the
#: stored note unless it names one.
NOTE_UPSERT = ("CASE WHEN excluded.finished_ts IS NOT NULL AND scan_run_phases.finished_ts IS NULL THEN excluded.note "
               "ELSE COALESCE(excluded.note, scan_run_phases.note) END")


def phase_sql(run_id: str, p: Phase) -> str:
    cols = ["run_id", "phase", "seq", "started_ts", "finished_ts", "status", "note"]
    vals = [run_id, p.phase, p.seq, p.started_ts, p.finished_ts, p.status, p.note]
    # The task columns only when known, so a database without them (migrations `scan-run-phase-jobs`,
    # `scan-run-dags`) still takes every one-VM run's phases.
    task = [(c, v) for c, v in (("job_name", p.job_name), ("machine", p.machine), ("task", p.task)) if v is not None]
    cols += [c for c, _ in task]
    vals += [v for _, v in task]
    return (f"INSERT INTO scan_run_phases ({', '.join(cols)}) VALUES ({', '.join(lit(v) for v in vals)}) "
            "ON CONFLICT(run_id, phase) DO UPDATE SET seq = excluded.seq, status = excluded.status, "
            "started_ts = COALESCE(excluded.started_ts, scan_run_phases.started_ts), "
            "finished_ts = COALESCE(excluded.finished_ts, scan_run_phases.finished_ts), "
            f"note = {NOTE_UPSERT}"
            + "".join(f", {c} = COALESCE(excluded.{c}, scan_run_phases.{c})" for c, _ in task))


def phase_beat_sql(run_id: str, phase: str, note: str | None, now: int) -> list[str]:
    """A running phase's heartbeat (`JobRun.heartbeat`): its live `note`, then the run's `heartbeat_sql`. Each touches
    only a row still running, so a beat racing the phase's end or the run's finish never reopens or rewrites it."""
    return [f"UPDATE scan_run_phases SET note = {lit(note)} WHERE run_id = {lit(run_id)} AND phase = {lit(phase)} "
            "AND status = 'running' AND finished_ts IS NULL", heartbeat_sql(run_id, now)]


def output_sql(run_id: str, o: Output) -> str:
    cols = ["run_id", "key", "uri", "bytes", "objects", "rows", "gen"]
    vals = [run_id, o.key, o.uri, o.bytes, o.objects, o.rows, o.gen]
    return (f"INSERT INTO scan_run_outputs ({', '.join(cols)}) VALUES ({', '.join(lit(v) for v in vals)}) "
            "ON CONFLICT(run_id, key) DO UPDATE SET uri = excluded.uri, bytes = excluded.bytes, "
            "objects = excluded.objects, rows = excluded.rows, gen = COALESCE(excluded.gen, scan_run_outputs.gen)")


def dag_sql(run_id: str, engine: str, dag: str) -> str:
    return (f"INSERT INTO scan_run_dags (run_id, engine, dag) VALUES ({lit(run_id)}, {lit(engine)}, {lit(dag)}) "
            "ON CONFLICT(run_id) DO UPDATE SET engine = excluded.engine, dag = excluded.dag")


def record_sql(rec: Record, now: int) -> list[str]:
    """The statements writing `rec`: the run first (its children reference it)."""
    return ([run_sql(rec.run, now)]
            + [phase_sql(rec.run.run_id, p) for p in rec.phases]
            + [output_sql(rec.run.run_id, o) for o in rec.outputs])


# ── Sinks: D1 (the job, the backfill), a local SQLite file (dry runs, tests), stdout (`-n`) ──────────────────


class Sink(Protocol):
    def execute(self, statements: Sequence[str]) -> None: ...

    def query(self, sql: str) -> list[dict]: ...


class D1Sink:
    """The deployment's D1 over the HTTP API (`index_footer._d1_query`: `$D1_DB_ID`, `CLOUDFLARE_API_TOKEN` +
    `CLOUDFLARE_ACCOUNT_ID`), as `index-sync` writes it."""

    def __init__(self, db_id: str | None = None):
        from . import index_footer as f

        # the env now, not `index_footer.D1_DB_ID` (read at its import): `scan head` sets `$D1_DB_ID` from the profile
        # after the CLI has imported it, and its own start / finish found no database
        self.db_id = db_id or os.environ.get("D1_DB_ID") or f.D1_DB_ID
        if not self.db_id:
            raise SystemExit("scan-run: no D1 database: set $D1_DB_ID to this deployment's D1 (or pass --sqlite / -n)")
        self._tok, self._acct = f._creds()
        self._q = f._d1_query

    def execute(self, statements: Sequence[str]) -> None:
        for s in statements:
            self._q(s, self._acct, self._tok, self.db_id)

    def query(self, sql: str) -> list[dict]:
        return self._q(sql, self._acct, self._tok, self.db_id)


class SqliteSink:
    """A local SQLite file with foreign keys ON (as D1 enforces them); the tables are created from the D1 schema
    (`site/schema.sql`, the one source of it) when absent."""

    def __init__(self, path: str | Path, ddl: str | None = None):
        self.con = sqlite3.connect(str(path))
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA foreign_keys = ON")
        if not self.con.execute("SELECT 1 FROM sqlite_master WHERE name = 'scan_runs'").fetchone():
            self.con.executescript(ddl if ddl is not None else table_ddl(TABLES))

    def execute(self, statements: Sequence[str]) -> None:
        with self.con:
            for s in statements:
                self.con.execute(s)

    def query(self, sql: str) -> list[dict]:
        return [dict(r) for r in self.con.execute(sql).fetchall()]


class PrintSink:
    """`-n`: each statement on stdout (`;`-terminated, so the output is a file `wrangler d1 execute --file` runs);
    queries see an empty store."""

    def __init__(self, out=None):
        self.out = out or sys.stdout

    def execute(self, statements: Sequence[str]) -> None:
        for s in statements:
            print(f"{s};", file=self.out)

    def query(self, sql: str) -> list[dict]:
        return []


# ── The profile ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class JobKind:
    """A class of Batch jobs: `where` matches a job (every given field must match), `scan` says where its scan id is.

    `where` keys (regexes, `re.search`): `name`, `image`, `entrypoint`, `commands` (joined by spaces); `env` (each
    named var must be set), `no_env` (each must be unset). `scan` sources, tried in order: `{"env": VAR}`,
    `{"commands": REGEX}` / `{"log": REGEX}` (group 1 is the id), `{"started": STRFTIME}` (the task's start, UTC),
    `{"created": STRFTIME}` (the job's creation)."""
    kind: str
    where: Mapping[str, object]
    scan: tuple[Mapping[str, str], ...]
    #: A downstream kind: linked to the orchestrating run of the same scan whose window holds it (`parent`).
    downstream: bool = False
    #: A standalone single-command job's phase, when older logs have no explicit phase markers.
    single_phase: str | None = None
    #: This kind's no-work marker (a log-line regex), in place of the profile's `nop_marker`.
    nop_marker: str | None = None


@dataclass(frozen=True)
class OutputSpec:
    """A structure a run writes: `uri` a prefix (ends `/`) or an object, templated by `{scan}`, `{gen}` (the run's index
    generation) and `{static_gen:<profile>}` (that static-names profile's live generation: `<profile>` a JSON file —
    relative to the scan-run profile's own dir, e.g. `{static_gen:static-names.json}` beside `job/scan-runs.json` — or
    an example's name with `STATIC_NAMES_GEN` set).

    - `after`: the phase whose end measures it (`record -P`; unset = the run's successful end); `kinds`: the run kinds that write it (empty = all).
    - `exclude`: sub-prefixes (relative) left out of the total.
    - `split`: `dir` = also one output per immediate subdir (`<key>/<dir>`), `stem` = also one per file stem
      (`<key>/<name up to its first .>`), each a sum of its files.
    - `rows`: `{"json": NAME, "field": F}` = a split part's rows are field F of its JSON file NAME (a listing's
      `_SUCCESS.json` `objects`); `"groups"` = a stem's rows are the last `row_end` of its `<stem>.groups.parquet`.
    - `manifest`: the uri is a glob for a static-names-style manifest JSON: `<key>` totals its `runs[]` (`objects` =
      the run count), each of which is also a `<key>/<run key>` output (its own rows/bytes); `gen` is its generation."""
    key: str
    uri: str
    after: str | None = None
    kinds: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    split: str | None = None
    rows: object = None
    manifest: bool = False


@dataclass(frozen=True)
class Profile:
    store: str = "primary"
    project: str | None = None
    regions: tuple[str, ...] = ()
    jobs: tuple[JobKind, ...] = ()
    outputs: tuple[OutputSpec, ...] = ()
    #: A phase marker in the task log: groups `name` and (optional) `note` (`PHASE <name>: <s>s (<note>)`).
    phase_marker: str = r"^PHASE (?P<name>[^:]+): -?\d+s(?: \((?P<note>[^)]*)\))?"
    phase_start_marker: str = r"^PHASE-START (?P<name>[^:]+): \d+s"
    #: Markers that are not phases (a final total).
    phase_ignore: tuple[str, ...] = ("total",)
    #: Phases that run beside the others (from the start, or from `record -b`; their marker is where they joined), by name.
    overlapped: tuple[str, ...] = ()
    #: Phases that run beside each other after the serial phase before them: each starts where the last phase
    #: outside this set (and `overlapped`) ended, and the next serial phase starts where the last of them ended.
    concurrent: tuple[str, ...] = ()
    #: A log line meaning the run did nothing (an already-published scan): group 1 the scan id.
    nop_marker: str | None = None
    #: Log lines naming a failure (the ERR trap's xtrace), groups `rc`, `line`, `cmd`; the first that matches wins. The
    #: profile may give one regex or a list (a job whose trap changed shape keeps the old one for its older logs).
    error_marker: tuple[str, ...] = ()
    #: On-demand $/h by machine type; `spot_factor` scales it for SPOT VMs. A machine not here has no cost estimate.
    prices: Mapping[str, float] = field(default_factory=dict)
    spot_factor: float | None = None
    #: List $/GB-month by Batch disk type (`pd-balanced`, `local-ssd`, …): the run-cost report prices each job's boot and
    #: attached disks over its observed VM time (`scan_cost.HOURS_PER_MONTH`); a Spot job's at `<type>-spot` where given
    #: (`local-ssd-spot`: GCP's Spot local-SSD SKU). Empty: disks unpriced (an exclusion).
    disk_prices: Mapping[str, float] = field(default_factory=dict)
    #: $/GiB by egress destination (`r2`): the run-cost report prices the bytes each job sent there, from its task log's
    #: egress events (`publish.log_egress`, one per copy to R2), at what the deployment's cloud bills that route (e.g. a
    #: GCE VM's transfer to R2, GCP's carrier-peering egress). Empty: egress unpriced (an exclusion), no task logs read.
    egress_prices: Mapping[str, float] = field(default_factory=dict)
    #: How far back the backfill reads (Cloud Logging keeps 30 d by default; Batch keeps its jobs).
    log_days: int = 30
    #: The env vars `record` reads the run id from when `-r` isn't given; the first one set wins (the job's own id
    #: under its scheduler).
    run_id_env: tuple[str, ...] = ("BATCH_JOB_UID",)
    #: Phases that bill no compute (a run that starts before its job does: the capture it ingests, its queue wait).
    #: A run's cost at `record -x` leaves them out.
    unbilled: tuple[str, ...] = ()
    #: The job wrapper's alerts (specs/done/scan-job-wrapper.md): `label` names the deployment in each alert; `logs_url` is
    #: a template over the run's job facts (`{job_uid}`, `{project}`, `{region}`, `{job}`, `{scan}`, `{kind}`) linked
    #: from each alert, and an alert whose run lacks a fact it names carries no link.
    alerts: Mapping[str, str] = field(default_factory=dict)
    #: Env vars whose values never leave the job: each is replaced by `<NAME>` in any alert, note or error text.
    secrets: tuple[str, ...] = ()
    #: Optional nominal Slack thread, updated only after the authoritative final run record (nominal.Config).
    nominal: Mapping[str, object] | None = None

    def kind(self, name: str) -> JobKind | None:
        return next((k for k in self.jobs if k.kind == name), None)


def load_profile(path: str | Path | None = None) -> Profile:
    """The profile JSON at `path` (else `$SCAN_RUNS_PROFILE`). No defaults: a deployment names its own."""
    path = path or os.environ.get(PROFILE_ENV)
    if not path:
        raise SystemExit(f"scan-run: no profile: pass -c FILE or set ${PROFILE_ENV} (the deployment's job/scan-runs.json)")
    return parse_profile(json.loads(Path(path).read_text()), base=Path(path).parent)


def parse_profile(d: Mapping, base: Path | None = None) -> Profile:
    """A profile from its JSON. `base`: the file's dir, which a relative `{static_gen:<file>}` resolves against."""
    known = {f.name for f in fields(Profile)}
    if bad := sorted(set(d) - known - {"name", "comment"}):
        raise ValueError(f"scan-run profile: unknown fields {bad}")
    kw = {k: v for k, v in d.items() if k in known}
    kw["regions"] = tuple(d.get("regions", ()))
    kw["phase_ignore"] = tuple(d.get("phase_ignore", Profile.phase_ignore))
    kw["overlapped"] = tuple(d.get("overlapped", ()))
    kw["concurrent"] = tuple(d.get("concurrent", ()))
    kw["run_id_env"] = tuple(d.get("run_id_env", Profile.run_id_env))
    kw["unbilled"] = tuple(d.get("unbilled", ()))
    kw["secrets"] = tuple(d.get("secrets", ()))
    em = d.get("error_marker", ())
    kw["error_marker"] = (em,) if isinstance(em, str) else tuple(em)
    kw["alerts"] = dict(d.get("alerts", {}))
    if d.get("nominal") is not None:
        from .nominal import config

        config(d['nominal'])
    if bad := sorted(set(kw["alerts"]) - {"label", "logs_url", "comment"}):
        raise ValueError(f"scan-run profile: unknown alerts fields {bad}")
    kw["jobs"] = tuple(JobKind(kind=j["kind"], where=j.get("where", {}), scan=tuple(j.get("scan", ())),
                               downstream=bool(j.get("downstream", False)), single_phase=j.get("single_phase"),
                               nop_marker=j.get("nop_marker")) for j in d.get("jobs", ()))
    kw["outputs"] = tuple(OutputSpec(key=o["key"], uri=anchor_static_gen(o["uri"], base), after=o.get("after"), kinds=tuple(o.get("kinds", ())),
                                     exclude=tuple(o.get("exclude", ())), split=o.get("split"), rows=o.get("rows"),
                                     manifest=bool(o.get("manifest", False))) for o in d.get("outputs", ()))
    for o in kw["outputs"]:
        if o.split not in (None, "dir", "stem"):
            raise ValueError(f"scan-run profile: output {o.key}: split {o.split!r} (want dir | stem)")
    return Profile(**kw)


# ── Measuring outputs ───────────────────────────────────────────────────────


class ObjectStore(Protocol):
    def list(self, uri: str) -> list[tuple[str, int]]:
        """Every object under the prefix `uri` (or the one object), as `(full uri, bytes)`."""

    def read(self, uri: str) -> bytes: ...

    def last_row_end(self, uri: str) -> int | None:
        """The `row_end` of the last row group listed in a `.groups.parquet` (the tier's row count)."""


def split_uri(uri: str) -> tuple[str, str, str]:
    m = re.fullmatch(r"([a-z0-9]+)://([^/]+)/?(.*)", uri)
    if not m:
        raise ValueError(f"not a store URI: {uri!r}")
    return m.group(1), m.group(2), m.group(3)


class GcsStore:
    def __init__(self):
        from google.cloud import storage

        self.client = storage.Client()

    def list(self, uri: str) -> list[tuple[str, int]]:
        _, b, key = split_uri(uri)
        return [(f"gs://{b}/{o.name}", o.size) for o in self.client.list_blobs(b, prefix=key)]

    def read(self, uri: str) -> bytes:
        _, b, key = split_uri(uri)
        return self.client.bucket(b).blob(key).download_as_bytes()

    def last_row_end(self, uri: str) -> int | None:
        import pyarrow.parquet as pq

        _, b, key = split_uri(uri)
        with self.client.bucket(b).blob(key).open("rb", chunk_size=256 << 10) as f:
            pf = pq.ParquetFile(f)
            n = pf.metadata.num_row_groups
            if not n:
                return 0
            return max(pf.read_row_group(n - 1, columns=["row_end"]).column("row_end").to_pylist())


class FsspecStore:
    """r2:// / s3:// (and anything fsspec reads) through `disk_tree.blobfs`."""

    def list(self, uri: str) -> list[tuple[str, int]]:
        from disk_tree import blobfs

        fs, path = blobfs.fs_for(uri)
        scheme = uri.split("://", 1)[0]
        found = fs.find(path, detail=True) if uri.endswith("/") else {path: fs.info(path)} if fs.exists(path) else {}
        return [(f"{scheme}://{k}", int(v.get("size") or 0)) for k, v in sorted(found.items())]

    def read(self, uri: str) -> bytes:
        from disk_tree import blobfs

        fs, path = blobfs.fs_for(uri)
        return fs.cat_file(path)

    def last_row_end(self, uri: str) -> int | None:
        import pyarrow.parquet as pq
        from disk_tree import blobfs

        f = blobfs.open_read(uri)
        try:
            pf = pq.ParquetFile(f)
            n = pf.metadata.num_row_groups
            return max(pf.read_row_group(n - 1, columns=["row_end"]).column("row_end").to_pylist()) if n else 0
        finally:
            f.close()


class AnyStore:
    """Dispatch by scheme: gs:// → `GcsStore`, else `FsspecStore`."""

    def __init__(self):
        self._gcs: GcsStore | None = None
        self._fs = FsspecStore()

    def _for(self, uri: str) -> ObjectStore:
        if uri.startswith("gs://"):
            self._gcs = self._gcs or GcsStore()
            return self._gcs
        return self._fs

    def list(self, uri):
        return self._for(uri).list(uri)

    def read(self, uri):
        return self._for(uri).read(uri)

    def last_row_end(self, uri):
        return self._for(uri).last_row_end(uri)


STATIC_GEN = re.compile(r"\{static_gen:([^{}]+)\}")


def anchor_static_gen(template: str, base: Path | None) -> str:
    """`template` with each relative `{static_gen:<file>}` made absolute against `base` (the scan-run profile's dir),
    so it names the same file from any working dir. An example's name stays a name."""
    if base is None:
        return template
    from .static_profile_examples import EXAMPLES

    def anchor(m: re.Match) -> str:
        sel = m.group(1)
        if sel in EXAMPLES or Path(sel).is_absolute():
            return m.group(0)
        return f"{{static_gen:{(base / sel).resolve()}}}"
    return STATIC_GEN.sub(anchor, template)


def static_gen(sel: str, env: Mapping[str, str] | None = None) -> str:
    """The static name index generation of profile `sel` (`static_profile.load_profile`: a JSON file or an example's
    name, `STATIC_NAMES_GEN` over it), so an output template follows the live generation instead of pinning one. No gen
    (an example without `STATIC_NAMES_GEN`) is an error naming the variable."""
    from .static_profile import load_profile
    env = dict(os.environ if env is None else env)
    return load_profile({**env, "STATIC_NAMES_PROFILE": sel}).need("gen")


def fill(template: str, scan: str, gen: str | None) -> str | None:
    """`template` with `{scan}` / `{gen}` / `{static_gen:<profile>}`; None when it needs a gen the run has none of."""
    if "{gen}" in template and not gen:
        return None
    template = STATIC_GEN.sub(lambda m: static_gen(m.group(1)), template)
    return template.replace("{scan}", scan).replace("{gen}", gen or "")


def _stem(name: str) -> str:
    return name.split(".", 1)[0]


def measure(spec: OutputSpec, scan: str, gen: str | None, store: ObjectStore) -> list[Output]:
    """The outputs `spec` names for this scan, measured from the store: the total, then its split parts (sorted). An
    absent prefix measures nothing (no output: the run did not write it)."""
    uri = fill(spec.uri, scan, gen)
    if uri is None:
        return []
    if spec.manifest:
        return _manifest_outputs(spec, uri, store)
    objs = [(u, n) for u, n in store.list(uri)
            if not u.endswith("/") and not any(u.startswith(uri + x) for x in spec.exclude)]  # `…/` = a folder placeholder
    if not objs:
        return []
    out = [Output(spec.key, uri, bytes=sum(n for _, n in objs), objects=len(objs), gen=gen if "{gen}" in spec.uri else None)]
    if spec.split and uri.endswith("/"):
        parts: dict[str, list[tuple[str, int]]] = {}
        for u, n in objs:
            rel = u[len(uri):]
            if spec.split == "dir":
                if "/" not in rel:
                    continue
                parts.setdefault(rel.split("/", 1)[0], []).append((u, n))
            else:
                parts.setdefault(_stem(rel.rsplit("/", 1)[-1]), []).append((u, n))
        rows_total = 0
        for name in sorted(parts):
            rows = _part_rows(spec, uri, name, store)
            if rows is not None:
                rows_total += rows
            ps = parts[name]
            out.append(Output(f"{spec.key}/{name}", f"{uri}{name}/" if spec.split == "dir" else f"{uri}{name}",
                              bytes=sum(n for _, n in ps), objects=len(ps), rows=rows, gen=out[0].gen))
        if spec.split == "dir" and isinstance(spec.rows, Mapping) and len(out) > 1 and all(o.rows is not None for o in out[1:]):
            out[0] = replace(out[0], rows=rows_total)
    return out


def _part_rows(spec: OutputSpec, uri: str, name: str, store: ObjectStore) -> int | None:
    if isinstance(spec.rows, Mapping) and spec.split == "dir":
        try:
            return int(json.loads(store.read(f"{uri}{name}/{spec.rows['json']}"))[spec.rows["field"]])
        except FileNotFoundError:
            return None
        except Exception as e:  # noqa: BLE001 — a missing/odd marker is "rows unknown", named on stderr
            if type(e).__name__ != "NotFound":
                err(f"scan-run: {uri}{name}/{spec.rows['json']}: {type(e).__name__}: {e}")
            return None
    if spec.rows == "groups" and spec.split == "stem" and not name.endswith("groups"):
        groups = f"{uri}{name}.groups.parquet"
        if any(u == groups for u, _ in store.list(groups)):
            return store.last_row_end(groups)
    return None


def _manifest_outputs(spec: OutputSpec, pattern: str, store: ObjectStore) -> list[Output]:
    """Every manifest the glob matches (one per index generation the scan was appended to): its runs as outputs."""
    star = pattern.find("*")
    base = pattern[:star] if star >= 0 else pattern
    rx = re.compile(re.escape(pattern).replace(r"\*", "[^/]+") + "$")
    out = []
    for u, _ in sorted(store.list(base)):
        if not rx.match(u):
            continue
        m = json.loads(store.read(u))
        gen = m.get("gen")
        root = u.rsplit("/manifests/", 1)[0] + "/"
        runs = m.get("runs", ())
        out.append(Output(spec.key, u, bytes=sum(r.get("bytes") or 0 for r in runs), rows=sum(r.get("rows") or 0 for r in runs),
                          objects=len(runs), gen=gen))
        for r in runs:
            out.append(Output(f"{spec.key}/{r['key']}", f"{root}{r['key']}/", bytes=r.get("bytes"),
                              objects=r.get("objects"), rows=r.get("rows"), gen=gen))
    return out


ALL = object()


def measure_after(profile: Profile, phase: object, kind: str, scan: str, gen: str | None,
                  store: ObjectStore) -> list[Output]:
    """The outputs the profile ties to `phase` (None: those measured at the run's end, `ALL`: every one) for a run
    of `kind`."""
    out = []
    for spec in profile.outputs:
        if phase is not ALL and spec.after != phase:
            continue
        if spec.kinds and kind not in spec.kinds:
            continue
        out.extend(measure(spec, scan, gen, store))
    return out


# ── Cost ────────────────────────────────────────────────────────────────────


def cost(profile: Profile, machine: str | None, spot: bool | None, tasks: int | None, seconds: float | None) -> float | None:
    """The run's estimated compute $: the machine's $/h (× `spot_factor` on SPOT) × hours × tasks. None when the
    profile prices no such machine."""
    if not machine or seconds is None or machine not in profile.prices:
        return None
    rate = profile.prices[machine] * (profile.spot_factor if spot and profile.spot_factor is not None else 1.0)
    return round(rate * seconds / 3600 * (tasks or 1), 4)


def labelled_cost(profile: Profile, jobs: Iterable[Mapping], labels: Mapping[str, str], now: int | None = None) -> float | None:
    """The summed cost estimate (`job_fields`) of the Batch `jobs` carrying every one of `labels`: a run that spans
    several jobs (a Nextflow head's step tasks, by their `nf-session`). None when none matches or none is priced."""
    costs = [job_fields(profile, j, now)["cost_usd"] for j in jobs
             if all((j.get("labels") or {}).get(k) == v for k, v in labels.items())]
    priced = [c for c in costs if c is not None]
    return round(sum(priced), 4) if priced else None


# ── `record`: the job's incremental writes ──────────────────────────────────


def env_run_id(profile: Profile, env: Mapping[str, str] | None = None) -> str | None:
    """The run id from the first of the profile's `run_id_env` vars that is set."""
    env = os.environ if env is None else env
    return next((v for k in profile.run_id_env if (v := env.get(k, "").strip())), None)


#: The job facts `record` takes directly (a scheduler with no Batch-API lookup states its own).
JOB_FACTS = ("job_name", "region", "machine", "spot", "tasks", "image")


def billed_secs(profile: Profile, started: int | None, finished: int | None, phases: Iterable[Mapping | Phase]) -> int | None:
    """The run's billed wall time: start to end, less its `unbilled` phases."""
    if started is None or finished is None:
        return None
    unbilled = 0
    for p in phases:
        name, s, e = (p.phase, p.started_ts, p.finished_ts) if isinstance(p, Phase) else (p["phase"], p["started_ts"], p["finished_ts"])
        if name in profile.unbilled and s is not None and e is not None:
            unbilled += e - s
    return max(0, finished - started - unbilled)


def stored(sink: Sink, run_id: str) -> tuple[dict | None, list[dict]]:
    """The run row and its phases as the sink holds them (both empty under `-n`)."""
    rows = sink.query(f"SELECT * FROM scan_runs WHERE run_id = {lit(run_id)}")
    phases = sink.query(f"SELECT * FROM scan_run_phases WHERE run_id = {lit(run_id)} ORDER BY seq")
    return (rows[0] if rows else None), phases


def record(
    sink: Sink,
    profile: Profile,
    scan: str,
    run_id: str,
    now: int,
    store: ObjectStore | None = None,
    kind: str = "scan",
    start: bool = False,
    phase: str | None = None,
    phase_start: bool = False,
    note: str | None = None,
    began: int | None = None,
    outputs: Sequence[tuple[str, str]] = (),
    gen: str | None = None,
    exit_code: int | None = None,
    nop: bool = False,
    failed_phase: str | None = None,
    error: str | None = None,
    parent: str | None = None,
    job: Mapping | None = None,
    facts: Mapping[str, object] | None = None,
    extra_cost: float | None = None,
    task: Mapping[str, str] | None = None,
    dag: tuple[str, str] | None = None,
    trigger: str | None = None,
    trigger_by: str | None = None,
) -> Record:
    """One incremental write of run `run_id` (scan `scan`): start it, start/close a phase (measuring completed outputs tied to
    it), measure named outputs, finish it (`exit_code`, or `nop`). The run row is upserted every time, so any call
    may come first. Returns what was written.

    `facts`: job facts the caller states (`JOB_FACTS`; a None is "unknown", never a clear). With a machine known (here
    or stored) and no Batch `job`, the finishing write estimates the run's cost over its billed time (`billed_secs`),
    plus `extra_cost` (the jobs it ran apart from its own: `labelled_cost`).

    `task`: where phase `phase` ran: its Batch job when not the run's own (`job_name`, `machine`) and its pipeline node
    (`task`; `JobRun.task`). `dag`: the run's pipeline DAG, (engine, graph JSON). `trigger`: what started it (`TRIGGERS`), `trigger_by`: who (a manual run's)."""
    check_scan_id(scan)
    if phase_start and not phase:
        raise ValueError("scan-run: a phase start needs a phase name")
    row, phases = stored(sink, run_id)
    started = row.get("started_ts") if row else None
    status = row["status"] if row and row["status"] in ("nop", "failed", "succeeded", "cancelled") else "running"
    if status == "cancelled":
        pass  # a cancel is final: the head's exit trap after it reports no failure (`run_sql` keeps it too)
    elif nop:
        status = "nop"
    elif exit_code is not None and not (exit_code == 0 and status == "nop"):  # the exit trap after a NOP keeps it
        status = "succeeded" if exit_code == 0 else "failed"
    elif start or (phase and not phase_start):
        status = "running" if status != "nop" else status
    # A run's first write starts it, whichever it is: a step's phase record can come first when its head never
    # recorded (the box's first r2 attempt, 2026-11-28: the head lacked its profile's env), and a row with no start
    # breaks every reader that orders runs (`nominal.ordered`). The phase's own begin when it states one.
    first = row is None and not start
    run = Run(run_id=run_id, scan=scan, kind=kind, status=status, store=profile.store, parent=parent,
              started_ts=(began if first and began is not None else now) if (start or first) and not started else None,
              gen=gen, source="job", trigger=trigger, trigger_by=trigger_by)
    if exit_code is not None or nop:
        run = replace(run, finished_ts=now)
        if exit_code:
            run = replace(run, failed_phase=failed_phase, error=error or f"exit {exit_code}")
    if facts:
        if bad := sorted(set(facts) - set(JOB_FACTS)):
            raise ValueError(f"scan-run: unknown job facts {bad}")
        run = replace(run, **{k: (int(v) if k == "spot" else v) for k, v in facts.items() if v is not None})
    if job:
        # only what the job knows: one read just after start has no RUNNING event yet, and its None must not clear
        # the start `-S` stamped
        run = replace(run, **{k: v for k, v in job_fields(profile, job, now).items() if v is not None})
    new_phases: list[Phase] = []
    if phase:
        existing = next((p for p in phases if p["phase"] == phase), None)
        skip = profile.overlapped + (profile.concurrent if phase in profile.concurrent else ())
        prev_end = max((p["finished_ts"] for p in phases if p.get("finished_ts") and p["phase"] not in skip), default=None)
        begin = run.started_ts or started
        p_start = began if began is not None else existing["started_ts"] if existing and existing["started_ts"] is not None else (
            now if phase_start else begin if phase in profile.overlapped else (prev_end or begin))
        seq = next((p["seq"] for p in phases if p["phase"] == phase), len(phases))
        if not phase_start or not existing or existing["finished_ts"] is None:
            new_phases.append(Phase(phase, seq, p_start, None if phase_start else now,
                                    "running" if phase_start else phase_status(note), note,
                                    **{k: v for k, v in (task or {}).items() if k in ("job_name", "machine", "task")}))
    if exit_code:
        new_phases.extend(Phase(p["phase"], p["seq"], p["started_ts"], now, "failed", f"failed (exit {exit_code})")
                          for p in phases if p["status"] == "running" and p["finished_ts"] is None)
    machine = run.machine or (row.get("machine") if row else None)
    if (exit_code is not None or nop) and not job and machine:
        spot = run.spot if run.spot is not None else (row.get("spot") if row else None)
        tasks = run.tasks if run.tasks is not None else (row.get("tasks") if row else None)
        merged = {p["phase"]: p for p in phases} | {p.phase: p for p in new_phases}  # this write's phases over the stored
        secs = billed_secs(profile, run.started_ts or started, now, merged.values())
        own = cost(profile, machine, bool(spot), tasks, secs)
        run = replace(run, cost_usd=round(own + (extra_cost or 0), 4) if own is not None else None)
    outs: list[Output] = []
    gen_now = gen or (row.get("gen") if row else None)
    if store is not None and phase and not phase_start:
        outs += measure_after(profile, phase, kind, scan, gen_now, store)
    if store is not None and exit_code is not None and not exit_code:
        outs += measure_after(profile, None, kind, scan, gen_now, store)  # outputs with no `after`: the run's end
    for key, uri in outputs:
        if store is None:
            raise SystemExit("scan-run: -o needs a store to measure (it isn't available under this sink)")
        outs += measure(OutputSpec(key=key, uri=uri, split=None), scan, gen_now, store)
    rec = Record(run, tuple(new_phases), tuple(outs), dag)
    sink.execute(record_sql(rec, now))
    if dag is not None:
        # apart from the run's own write: the DAG is a view, and its failure (a database without `scan_run_dags` in
        # this shape) must never leave the run unfinished
        try:
            sink.execute([dag_sql(run_id, *dag)])
        except Exception as e:  # noqa: BLE001
            report_failure(e)
    return rec


def job_fields(profile: Profile, job: Mapping, now: int | None = None) -> dict:
    """The run's Batch facts from its job resource: name, region, machine, SPOT, tasks, image, the task's start and
    end, and the cost estimate."""
    name = job["name"].rsplit("/", 1)[-1]
    region = job["name"].split("/locations/", 1)[1].split("/", 1)[0] if "/locations/" in job["name"] else None
    tg = (job.get("taskGroups") or [{}])[0]
    inst = (job.get("allocationPolicy", {}).get("instances") or [{}])[0].get("policy", {})
    machine = inst.get("machineType")
    spot = inst.get("provisioningModel") == "SPOT"
    st = job.get("status", {})
    for g in (st.get("taskGroups") or {}).values():
        for i in g.get("instances", ()):
            machine = machine or i.get("machineType")
            spot = spot or i.get("provisioningModel") == "SPOT"
    tasks = int(tg.get("taskCount", 1))
    par = int(tg.get("parallelism", tasks) or tasks)
    started = finished = None
    for ev in st.get("statusEvents", ()):
        d = ev.get("description", "")
        if " to RUNNING" in d and started is None:
            started = _epoch(ev["eventTime"])
        if re.search(r" to (SUCCEEDED|FAILED|CANCELLED)", d):
            finished = _epoch(ev["eventTime"])
    secs = (finished or now) - started if started and (finished or now) else None
    image = ((tg.get("taskSpec", {}).get("runnables") or [{}])[0].get("container", {}).get("imageUri") or "").rsplit("/", 1)[-1] or None
    return dict(job_name=name, region=region, machine=machine, spot=int(spot), tasks=tasks, image=image,
                started_ts=started, finished_ts=finished, cost_usd=cost(profile, machine, spot, min(tasks, par), secs))


def recovery_record(
    sink: Sink,
    profile: Profile,
    parent: str,
    phase: str,
    job: Mapping,
    now: int,
    note: str | None = None,
    shared: bool = False,
) -> Record:
    """Attach a completed Batch attempt without rewriting the failed phase.

    A shared attempt repairs multiple scans/phases: each relationship has its
    own stable id, the same provider job link, and no duplicated cost estimate.
    """
    from .scan_runs_backfill import BATCH_STATES, failure_of

    row, phases = stored(sink, parent)
    if row is None or row["store"] != profile.store:
        raise ValueError(f"scan-run recovery: no parent {parent!r} in store {profile.store!r}")
    original = next((p for p in phases if p["phase"] == phase), None)
    if original is None or (original["status"] != "failed" and phase_status(original.get("note")) != "failed"):
        raise ValueError(f"scan-run recovery: parent has no failed phase {phase!r}")
    state = job.get("status", {}).get("state")
    if state not in ("SUCCEEDED", "FAILED", "CANCELLED"):
        raise ValueError(f"scan-run recovery: Batch attempt is not terminal ({state!r})")
    jf = job_fields(profile, job, now)
    start, end = jf["started_ts"], jf["finished_ts"]
    if start is None or end is None or end < start or (original["finished_ts"] is not None and end <= original["finished_ts"]):
        raise ValueError("scan-run recovery: missing or invalid Batch attempt times")
    uid = f"{job['uid']}/{parent}/{phase}" if shared else job["uid"]
    if shared:
        jf["cost_usd"] = None
    existing, existing_phases = stored(sink, uid)
    if existing and (existing["parent"], existing["scan"], existing["store"], existing["kind"], [p["phase"] for p in existing_phases]) != (
        parent, row["scan"], profile.store, "phase-recovery", [phase],
    ):
        raise ValueError(f"scan-run recovery: conflicting existing attempt {uid!r}")
    run = Run(run_id=uid, scan=row["scan"], kind="phase-recovery", parent=parent, status=BATCH_STATES[state],
              store=profile.store, source="backfill", error=failure_of(profile, job, []), **jf)
    attempt = Phase(phase, 0, start, end, "done" if state == "SUCCEEDED" else "failed", note)
    return Record(run, (attempt,))


# ── Reconciling lost runs: a `running` row whose job Batch ended without its exit trap (maxRunDuration, a lost VM) ──

#: How long a `running` row goes without a write (a phase, a heartbeat) before `reconcile` asks Batch about its job:
#: 30 missed heartbeats (`heartbeat.HEARTBEAT_S`), the site's `LOST_S`. Batch decides; this only bounds how soon.
RECONCILE_AFTER_S = 1800
#: Batch states after which the job writes nothing more: DELETION_IN_PROGRESS is a deleted (cancelled) job's.
BATCH_ENDED = ("SUCCEEDED", "FAILED", "CANCELLED", "DELETION_IN_PROGRESS")


#: A cancelled job's `error` (`lost_reason`, `batch_cancelled`): someone stopped it on purpose.
CANCELLED = "cancelled"
#: The start of the head's exit trap's error when a signal stopped it (`scan_head`): a cancel's SIGTERM, or a lost VM's.
SIGNAL_ERROR = "head terminated (signal"
#: The notes of a phase a cancel stopped, not one that failed on its own: `reconcile` closes a lost job's running phases
#: `failed (lost)`, a cancelled job's `cancelled`.
STOPPED_NOTES = ("failed (lost)", CANCELLED)


def failed_before(run_id: str, before: str) -> str:
    """SQL: run `run_id` has a step that failed on its own before `before` (both SQL expressions): a failed phase with a
    note other than `STOPPED_NOTES`, ended earlier. A cancel of such a run leaves it `failed`: its failure is real, and
    `failed_phase` can't say so (a cancel records the step it stopped there). The rule `scan-run-cancelled`'s backfill
    applied; `site/functions/_lib/scanCancel.ts` writes it again for /scans' Cancel."""
    notes = ", ".join(lit(n) for n in STOPPED_NOTES)
    return (f"EXISTS (SELECT 1 FROM scan_run_phases p WHERE p.run_id = {run_id} AND p.status = 'failed' "
            f"AND COALESCE(p.note, '') NOT IN ({notes}) AND p.finished_ts < {before})")


@dataclass(frozen=True)
class Lost:
    """One `running` row reconciled: why (`error`), when its job ended (`finished_ts`), and what it is now (`status`:
    `failed`, or `cancelled` for a cancelled job whose steps hadn't failed on their own before it, `failed_before`)."""
    run_id: str
    scan: str
    error: str
    finished_ts: int | None
    failed_phase: str | None = None
    status: str = "failed"


def batch_lookup(project: str, name: str, region: str) -> Mapping | None:
    """The Batch job `name` in `region`, or None when Batch has no such job (deleted: a 404)."""
    from requests import HTTPError

    from .gcp import batch_job

    try:
        return batch_job(name, project, region)
    except HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return None
        raise


def no_batch(name: str, region: str) -> Mapping | None:
    """`reconcile`'s Batch lookup for a profile that names no project: a Batch row can't be looked up (logged, left)."""
    raise LookupError("the profile names no project (its runs' Batch jobs can't be looked up)")


def lost_reason(job: Mapping | None) -> tuple[str, int | None] | None:
    """Why a `running` row's run is over, and when it ended, from its Batch job (None: not found); None while the job
    still runs. The reason names the state and the job's last status event, on one line; a cancelled job is just
    `cancelled` (someone stopped it on purpose; Batch's event adds only its own wording)."""
    if job is None:
        return "lost: Batch job not found (deleted)", None
    st = job.get("status", {})
    state = st.get("state")
    if state not in BATCH_ENDED:
        return None
    events = st.get("statusEvents") or ()
    last = " ".join((events[-1].get("description") or "").split()) if events else ""
    if state == "CANCELLED":
        return CANCELLED, next((_epoch(ev["eventTime"]) for ev in reversed(events)
                                  if " to CANCELLED" in ev.get("description", "") and ev.get("eventTime")), None)
    what = f"Batch job {state}" + (", but the run never recorded its end" if state == "SUCCEEDED" else "")
    ended = next((_epoch(ev["eventTime"]) for ev in reversed(events)
                  if re.search(r" to (SUCCEEDED|FAILED|CANCELLED)", ev.get("description", "")) and ev.get("eventTime")), None)
    return clip_error(f"lost: {what}" + (f"; last event: {last}" if last else "")), ended


def aws_batch_lookup(job_id: str, region: str) -> Mapping | None:
    """AWS Batch retains ended jobs for a limited time; an empty response is unknown history."""
    import boto3

    jobs = boto3.client("batch", region_name=region).describe_jobs(jobs=[job_id])["jobs"]
    return jobs[0] if jobs else None


def aws_lost_reason(job: Mapping | None) -> tuple[str, int | None] | None:
    if job is None:
        return "lost: AWS Batch job not found (outside retention or deleted)", None
    state = job.get("status")
    if state not in ("SUCCEEDED", "FAILED"):
        return None
    what = f"lost: AWS Batch job {state}"
    if state == "SUCCEEDED":
        what += ", but the run never recorded its end"
    reason = " ".join((job.get("statusReason") or "").split())
    ended = job.get("stoppedAt")
    return clip_error(what + (f"; {reason}" if reason else "")), int(ended // 1000) if ended else None


def aws_run_job(row: Mapping) -> str | None:
    """A recorded AWS run uses its Batch UUID, optionally followed by the secondary meta run's suffix."""
    rid = row["run_id"].removesuffix("-meta")
    return rid if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", rid) else None


def reconcile(
    sink: Sink,
    profile: Profile,
    now: int,
    lookup: Callable[[str, str], Mapping | None],
    after_s: int = RECONCILE_AFTER_S,
    out: Sink | None = None,
    skip: str | None = None,
    log: Callable[[str], None] | None = None,
    job_key: Callable[[Mapping], str | None] | None = None,
    reason: Callable[[Mapping | None], tuple[str, int | None] | None] = lost_reason,
    iris: Callable[[str, str], tuple[str, int | None] | None] | None = None,
) -> list[Lost]:
    """Mark failed the profile store's `running` rows quiet for over `after_s` whose Batch job (`lookup(job_name,
    region)`) has ended: FAILED, deleted or not found, and SUCCEEDED too (its own trap never recorded the success); a
    CANCELLED job's row is marked `cancelled` (never a failure), unless a step had already failed on its own before the
    cancel (`failed_before`): that run stays `failed`, error `cancelled`. `finished_ts` is the job's end when Batch has
    one, else the row's last write; its running phases close failed then (`cancelled` in their note for a cancel). A job
    still running, or a row naming no job, is left alone; a failed lookup is logged and skipped.
    A row whose head was an Iris job (`region` `iris:<cluster>`, `iris_cluster`) is looked up with `iris(cluster,
    job_name)` instead, which says why and when as `lost_reason` does; without `iris` it is left alone.
    Writes go to `out` (default `sink`; `PrintSink` for a dry run); `skip` is the caller's own run. Never alerts."""
    from .iris_cluster import cluster_of

    out, log = out or sink, log or err
    rows = sink.query(f"SELECT run_id, scan, job_name, region, finished_ts, updated_ts FROM scan_runs WHERE store = {lit(profile.store)} "
                      f"AND status = 'running' AND updated_ts < {now - after_s} ORDER BY updated_ts")
    lost: list[Lost] = []
    for row in rows:
        rid = row["run_id"]
        if rid == skip:
            continue
        key = job_key(row) if job_key else row["job_name"]
        if not key or not row["region"]:
            log(f"scan-run reconcile: {rid} ({row['scan']}): no Batch job recorded; left running")
            continue
        cluster = cluster_of(row["region"])
        if cluster is not None and iris is None:
            log(f"scan-run reconcile: {rid} ({row['scan']}): an Iris job ({cluster}) and no Iris lookup; left running")
            continue
        try:
            why = iris(cluster, row["job_name"]) if cluster is not None else reason(lookup(key, row["region"]))
        except Exception as e:  # noqa: BLE001 — one row's lookup never stops the others'
            log(f"scan-run reconcile: {rid} ({row['scan']}): {'Iris' if cluster else 'Batch'} lookup failed: {type(e).__name__}: {e}")
            continue
        if why is None:
            continue
        error, ended = why
        ended = ended if ended is not None else row["updated_ts"]
        status, note, kept = "failed", "failed (lost)", False
        if error == CANCELLED:
            cancel = row["finished_ts"] if row["finished_ts"] is not None else ended
            kept = bool(sink.query(f"SELECT {failed_before(lit(rid), lit(cancel))} AS kept")[0]["kept"])
            status, note = ("failed" if kept else "cancelled"), CANCELLED
        phases = sink.query(f"SELECT phase FROM scan_run_phases WHERE run_id = {lit(rid)} AND status = 'running' "
                            "AND finished_ts IS NULL ORDER BY seq")
        failed_phase = phases[-1]["phase"] if phases else None
        out.execute([
            f"UPDATE scan_run_phases SET status = 'failed', finished_ts = {lit(ended)}, note = {lit(note)} "
            f"WHERE run_id = {lit(rid)} AND status = 'running' AND finished_ts IS NULL",
            f"UPDATE scan_runs SET status = {lit(status)}, error = {lit(error)}, finished_ts = COALESCE(finished_ts, {lit(ended)}), "
            f"failed_phase = COALESCE(failed_phase, {lit(failed_phase)}), updated_ts = {now} "
            f"WHERE run_id = {lit(rid)} AND status = 'running'",
        ])
        lost.append(Lost(rid, row["scan"], error, ended, failed_phase, status))
        log(f"scan-run reconcile: {rid} ({row['scan']}) → {status}: {error}" + (" (a step had failed before it)" if kept else ""))
    return lost


def batch_cancelled(
    sink: Sink,
    profile: Profile,
    job: str,
    region: str,
    now: int,
    out: Sink | None = None,
    log: Callable[[str], None] | None = None,
) -> list[str]:
    """Batch says job `job` (in `region`) was CANCELLED (`batch-events`): the profile store's run of that job whose head's
    exit trap already recorded it failed by a signal (`SIGNAL_ERROR`: the cancel's SIGTERM, from the console or `gcloud`)
    becomes `cancelled`, as `reconcile` records a cancelled job's run it finds still running, unless a step had already
    failed on its own before the trap's write (`failed_before`): that run's failure is real, and it is left as the trap
    wrote it. A run failed any other way stays failed. Returns the run ids it marked."""
    out, log = out or sink, log or err
    rows = sink.query(f"SELECT run_id, scan, {failed_before('scan_runs.run_id', 'scan_runs.finished_ts')} AS kept FROM scan_runs "
                      f"WHERE store = {lit(profile.store)} AND job_name = {lit(job)} AND COALESCE(region, {lit(region)}) = {lit(region)} "
                      f"AND status = 'failed' AND error LIKE {lit(SIGNAL_ERROR + '%')}")
    marked: list[str] = []
    for row in rows:
        if row["kept"]:
            log(f"scan-run: {row['run_id']} ({row['scan']}) stays failed: its Batch job {job} was cancelled after a step had failed")
            continue
        out.execute([f"UPDATE scan_runs SET status = 'cancelled', error = {lit(CANCELLED)}, updated_ts = {now} "
                     f"WHERE run_id = {lit(row['run_id'])} AND status = 'failed'"])
        log(f"scan-run: {row['run_id']} ({row['scan']}) → cancelled: its Batch job {job} was cancelled")
        marked.append(row["run_id"])
    return marked


def _epoch(ts: str) -> int:
    import datetime as dt

    s = re.sub(r"(\.\d{6})\d*", r"\1", ts.replace("Z", "+00:00"))
    return int(dt.datetime.fromisoformat(s).timestamp())


def as_json(rec: Record) -> dict:
    return {"run": asdict(rec.run), "phases": [asdict(p) for p in rec.phases], "outputs": [asdict(o) for o in rec.outputs]}


def sink_for(dry_run: bool, sqlite: str | None, d1: str | None) -> Sink:
    if dry_run:
        return PrintSink()
    if sqlite:
        return SqliteSink(sqlite)
    return D1Sink(d1)


def write_all(sink: Sink, recs: Iterable[Record], now: int) -> int:
    n = 0
    for rec in recs:
        sink.execute(record_sql(rec, now))
        n += 1
    return n


def kinds_filter(kinds: Iterable[str]) -> Callable[[str], bool]:
    ks = set(kinds)
    return (lambda k: k in ks) if ks else (lambda k: True)


# ── CLI ─────────────────────────────────────────────────────────────────────

from click import Choice, IntRange, argument, group, option  # noqa: E402


@group("scan-run")
def cli() -> None:
    """Scan runs: what each scan job did (specs/done/scan-runs-ui.md), recorded in the site's D1."""


@cli.command("record")
@option("-A", "--phase-start", is_flag=True, help="With -P: mark the phase running now; measure no phase outputs until completion")
@option("-b", "--began", type=int, default=None, help="With -P: when the phase began (epoch seconds), for one run beside the main sequence (list it in the profile's `overlapped`)")
@option("-B", "--from-batch", is_flag=True, help="Fill the Batch facts (machine, SPOT, tasks, cost) from the job whose uid is the run id, found in the profile's regions")
@option("-c", "--profile", "profile_path", default=None, help=f"The deployment's profile JSON (default ${PROFILE_ENV})")
@option("-d", "--d1", default=None, help="D1 database id (default $D1_DB_ID)")
@option("-e", "--error", default=None, help="With a non-zero -x: the failure's one-line reason (default `exit <rc>`)")
@option("-F", "--failed-phase", default=None, help="With a non-zero -x: the phase that was running")
@option("-g", "--gen", default=None, help="The index generation this run writes (fills `{gen}` in output templates)")
@option("-i", "--image", default=None, help="Job fact: the image the run ran")
@option("-j", "--job-name", default=None, help="Job fact: the job's name (stated, not looked up; see -J)")
@option("-J", "--job", "batch_job_name", default=None, help="Fill the Batch facts from this GCP Batch job name (with -R)")
@option("-k", "--kind", default="scan", help="The run's kind (a profile job kind; default scan)")
@option("-K", "--store", "store_key", default=None, help="The store the run belongs to (`scan_runs.store`; default the profile's `store`)")
@option("-m", "--machine", default=None, help="Job fact: the machine; a key of the profile's `prices` gets the run a cost estimate when it finishes")
@option("-M", "--no-measure", is_flag=True, help="Don't measure outputs (record timings only)")
@option("-n", "--dry-run", is_flag=True, help="Print the SQL instead of writing it")
@option("-N", "--nop", is_flag=True, help="Finish the run as a no-op (the scan was already published)")
@option("-o", "--output", "outputs", multiple=True, help="Measure KEY=URI as an output too (repeatable)")
@option("-p", "--parent", default=None, help="The orchestrating run (a downstream job's)")
@option("-P", "--phase", default=None, help="A phase just ended: record it (it began where the last one ended) and measure the outputs the profile ties to it")
@option("-q", "--note", default=None, help="With -P: a note on the phase")
@option("-r", "--run-id", default=None, help="The run id (default the first set of the profile's `run_id_env` vars: $BATCH_JOB_UID unless it names others)")
@option("-R", "--region", default=None, help="The job's region: a job fact, or with -J / -B where to look the job up (default the profile's first)")
@option("-S", "--start", is_flag=True, help="Mark the run started (status running), at -t or now")
@option("-s", "--sqlite", default=None, help="Write to this local SQLite file (created from the migration) instead of D1")
@option("--spot/--no-spot", default=None, help="Job fact: the run ran on spot capacity (priced with the profile's `spot_factor`)")
@option("-t", "--at", type=int, default=None, help="This step's time, epoch seconds (default now): the start with -S, the phase's end with -P, the run's end with -x")
@option("-T", "--tasks", type=int, default=None, help="Job fact: the job's task count")
@option("-x", "--exit", "exit_code", type=IntRange(0, 255), default=None, help="Finish the run with this exit code (0 = succeeded)")
@argument("scan")
def record_cmd(phase_start, began, from_batch, profile_path, d1, error, failed_phase, gen, image, job_name, batch_job_name, kind, store_key, machine,
               no_measure, dry_run, nop, outputs, parent, phase, note, run_id, region, start, sqlite, spot, at, tasks, exit_code, scan) -> None:
    """Record one step of SCAN's run, from the job: `-S` at its start, `-P NAME` as each phase ends, `-x RC` from
    its exit trap. Never fails the job it reports on: an error is printed and the exit status is 0."""
    try:
        profile = load_profile(profile_path)
        if store_key:
            profile = replace(profile, store=store_key)
        run_id = run_id or env_run_id(profile)
        if not run_id:
            raise SystemExit(f"scan-run: no run id: pass -r or set {' / '.join('$' + k for k in profile.run_id_env)}")
        sink = sink_for(dry_run, sqlite, d1)
        store = None if no_measure else AnyStore()
        job = lookup_job(profile, run_id, batch_job_name, from_batch, region)
        pairs = [tuple(o.split("=", 1)) for o in outputs]
        facts = dict(job_name=job_name, region=None if (batch_job_name or from_batch) else region, machine=machine, spot=spot,
                     tasks=tasks, image=image)
        rec = record(sink, profile, scan, run_id, _now() if at is None else at, store=store, kind=kind, start=start,
                     phase=phase, phase_start=phase_start, note=note, began=began, outputs=pairs, gen=gen, exit_code=exit_code, nop=nop,
                     failed_phase=failed_phase, error=error, parent=parent, job=job, facts=facts)
        report_record(rec, phase)
    except (Exception, SystemExit) as e:  # noqa: BLE001 — reporting must never fail the scan
        report_failure(e)


def _now() -> int:
    """The clock every job-side write stamps (the seam tests pin)."""
    import time

    return int(time.time())


def lookup_job(profile: Profile, run_id: str, batch_job_name: str | None, from_batch: bool, region: str | None) -> Mapping | None:
    """The run's Batch job: `-J` by name (in `region`, else the profile's first, else `$BATCH_REGION`), `-B` by the run
    id (its uid) in the profile's regions; else None."""
    if batch_job_name:
        from .deploy import batch_region
        from .gcp import batch_job

        region = batch_region(region or (profile.regions[0] if profile.regions else None), "pass -R/--region, name the profile's `regions`")
        return batch_job(batch_job_name, profile.project, region)
    if from_batch:
        from .scan_runs_backfill import fetch_jobs

        job = next((j for j in fetch_jobs(profile.project or "", [region] if region else profile.regions) if j.get("uid") == run_id), None)
        if job is None:
            err(f"scan-run: no Batch job with uid {run_id} in {region or profile.regions}")
        return job
    return None


def report_record(rec: Record, phase: str | None) -> None:
    err(f"scan-run: {rec.run.scan} {rec.run.run_id} {rec.run.status}" + (f" · phase {phase}" if phase else "")
        + (f" · {len(rec.outputs)} outputs" if rec.outputs else ""))


def report_failure(e: BaseException) -> None:
    err(f"scan-run record failed (the scan continues): {type(e).__name__}: {e}")


@cli.command("recovery")
@option("-a", "--shared-attempt", is_flag=True, help="This completed job repaired multiple scans/phases; record a stable relationship per parent/phase without duplicating its cost")
@option("-c", "--profile", "profile_path", default=None, help=f"Deployment profile (default ${PROFILE_ENV})")
@option("-d", "--d1", default=None, help="D1 database id (default $D1_DB_ID)")
@option("-J", "--job", "job_name", required=True, help="Completed Batch job: its UID, times, status and links are read from Batch")
@option("-n", "--dry-run", is_flag=True, help="Validate against D1 and print SQL instead of writing it")
@option("-p", "--parent", required=True, help="Original scan run id (never overwritten)")
@option("-P", "--phase", required=True, help="The failed phase this attempt reran")
@option("-q", "--note", default=None, help="Describe the scope of this attempt, including reused work")
@option("-R", "--region", required=True, help="Batch job region")
@option("-s", "--sqlite", default=None, help="Use a local scan-run SQLite database instead of D1")
def recovery_cmd(
    shared_attempt: bool,
    profile_path: str | None,
    d1: str | None,
    job_name: str,
    dry_run: bool,
    parent: str,
    phase: str,
    note: str | None,
    region: str,
    sqlite: str | None,
) -> None:
    """Link a completed phase re-run to its original scan. No job is launched; safe to repeat."""
    import time

    from .gcp import batch_job

    profile = load_profile(profile_path)
    sink = sink_for(False, sqlite, d1)
    now = int(time.time())
    rec = recovery_record(sink, profile, parent, phase, batch_job(job_name, profile.project, region), now, note, shared=shared_attempt)
    write_all(PrintSink() if dry_run else sink, [rec], now)
    err(f"scan-run recovery: {rec.run.run_id} {rec.run.status} · {parent} / {phase}")


@cli.command("reconcile")
@option("-a", "--after", default="30m", help="Reconcile `running` rows with no write (phase, heartbeat) for this long (N[s|m|h|d]; default 30m: 30 missed heartbeats)")
@option("-b", "--backend", type=Choice(["gcp", "aws"]), default="gcp", help="The Batch provider whose job state settles the runs (default gcp)")
@option("-c", "--profile", "profile_path", default=None, help=f"The deployment's profile JSON (default ${PROFILE_ENV})")
@option("-d", "--d1", default=None, help="D1 database id (default $D1_DB_ID)")
@option("-K", "--store", "store_key", default=None, help="The store whose runs to reconcile (default the profile's `store`)")
@option("-n", "--dry-run", is_flag=True, help="Read the record and Batch, print the SQL instead of writing it")
@option("-s", "--sqlite", default=None, help="Use a local scan-run SQLite database instead of D1")
def reconcile_cmd(after, backend, profile_path, d1, store_key, dry_run, sqlite) -> None:
    """Mark failed the `running` runs whose Batch job ended without recording it (maxRunDuration, a lost VM, a delete):
    the error names the job's state and last status event; a cancelled job's run is marked cancelled, unless a step had
    failed on its own before the cancel. Runs whose job still runs are left alone; no alerts. A run whose head was an
    Iris job is looked up on its cluster (`iris_cluster.lookup`); a Batch run, only when the profile names a project."""
    from . import iris_cluster

    profile = load_profile(profile_path)
    if store_key:
        profile = replace(profile, store=store_key)
    sink = sink_for(False, sqlite, d1)
    if backend == "aws":
        lookup, opts = aws_batch_lookup, {"job_key": aws_run_job, "reason": aws_lost_reason}
    else:
        lookup, opts = (partial(batch_lookup, profile.project) if profile.project else no_batch), {}
    lost = reconcile(sink, profile, _now(), lookup, int(duration(after)), out=PrintSink() if dry_run else None,
                     iris=iris_cluster.lookup(), **opts)
    err(f"scan-run reconcile: {len(lost)} lost run{'' if len(lost) == 1 else 's'}{' (dry run)' if dry_run else ''}")


@cli.command("backfill")
@option("-c", "--profile", "profile_path", default=None, help=f"The deployment's profile JSON (default ${PROFILE_ENV})")
@option("-d", "--d1", default=None, help="D1 database id (default $D1_DB_ID)")
@option("-j", "--jobs-json", default=None, help="Read the Batch jobs from this JSON file (a list) instead of the API")
@option("-l", "--logs-json", default=None, help="Read the log entries from this JSON file instead of the API")
@option("-M", "--no-measure", is_flag=True, help="Don't measure outputs from the store")
@option("-n", "--dry-run", is_flag=True, help="Print the SQL instead of writing it")
@option("-o", "--summary", is_flag=True, help="Print one line per reconstructed run to stderr")
@option("-S", "--since", default=None, help="Only scans with ids ≥ this")
@option("-s", "--sqlite", default=None, help="Write to this local SQLite file (created from the migration) instead of D1")
@option("-w", "--save-inputs", default=None, help="Also save the fetched jobs + log entries to DIR/{jobs,logs}.json (replay with -j/-l)")
def backfill_cmd(profile_path, d1, jobs_json, logs_json, no_measure, dry_run, summary, since, sqlite, save_inputs) -> None:
    """Reconstruct past scan runs from the Batch API, Cloud Logging's markers and the data bucket (read-only), and
    upsert them. Idempotent; a run the job recorded itself keeps its own phases and source."""
    import time

    from . import scan_runs_backfill as bf

    profile = load_profile(profile_path)
    now = int(time.time())
    project = profile.project or ""
    if not project and not (jobs_json and logs_json):
        raise SystemExit("scan-run backfill: the profile names no project")
    jobs = json.loads(Path(jobs_json).read_text()) if jobs_json else bf.fetch_jobs(project, profile.regions)
    logs = json.loads(Path(logs_json).read_text()) if logs_json else bf.fetch_logs(profile, project, now)
    if save_inputs:
        Path(save_inputs).mkdir(parents=True, exist_ok=True)
        (Path(save_inputs) / "jobs.json").write_text(json.dumps(jobs))
        (Path(save_inputs) / "logs.json").write_text(json.dumps(logs))
    sink = sink_for(dry_run, sqlite, d1)  # before the store reads: a misconfigured sink fails fast
    recs = bf.reconstruct(profile, jobs, logs, None if no_measure else AnyStore(), now, since=since)
    write_all(sink, recs, now)
    if summary:
        for r in recs:
            ph = len(r.phases)
            err(f"{r.run.scan:16} {r.run.kind:8} {r.run.status:9} {r.run.job_name or r.run.run_id:44} phases={ph} outputs={len(r.outputs)}")
    err(f"scan-run backfill: {len(recs)} runs over {len({r.run.scan for r in recs})} scans "
        f"({len(jobs)} jobs, {len(logs)} log lines)")


# ── The job wrapper: `start`, `phase-begin`/`phase-end`, `phase -- CMD`, `finish` (specs/done/scan-job-wrapper.md) ─────
#
# A job script's recording, PHASE markers, redaction and failure alerts, so each deployment's script keeps only its
# step list, two one-line traps and its per-step messages. Every command reads the run id like `record` (`-r`, else
# the profile's `run_id_env`); with none (not a scheduled job) or `$DT_RECORD=off`, nothing is recorded, while the
# markers still print and alerts still post. `start` keeps the run's scan, kind, parent, gen and job facts in a state
# file beside the "already alerted" marker, under `${TMPDIR:-/tmp}/dt-scan-run/`, which the phases (background
# subshells included) and `finish` read.

JOB_START_ENV = "DT_JOB_START"
#: `stderr`: alerts print as `alert (suppressed): …` and nothing posts.
ALERTS_ENV = "DT_ALERTS"
#: `off` (or `0`): record nothing (a scratch / gate run); markers and alerts are unaffected.
RECORD_ENV = "DT_RECORD"
#: Set by `supervise` for its job: where `start` says which run it started (`finish` then leaves the state to it).
SUPERVISE_ENV = "DT_SUPERVISE"
#: Set by `supervise`: the most a `phase -T` group gets after a received TERM/INT before KILL (inside the supervisor's).
TERM_GRACE_ENV = "DT_TERM_GRACE"
#: What `start` tells `supervise` from the job's env (never a secret: the token is in both envs): the job script may
#: set them after `supervise` started it (gcs's `run.sh` exports `$D1_DB_ID`), and its `-H` beat and finish write the
#: same D1.
POINTER_ENV = (ALERTS_ENV, "SCAN_ID", "D1_DB_ID")
#: The container's cgroup (default `/sys/fs/cgroup`), where `finish` reads the memory limit, peak and OOM kills.
CGROUP_ENV = "DT_CGROUP"
#: An alert's ERR-trap text past this many characters keeps its head and its `(file:line)`.
ALERT_ERROR_CHARS = 240


def read_int(path: Path) -> int | None:
    """A cgroup counter file's integer (`max`, unreadable or absent: None)."""
    try:
        v = path.read_text().strip()
    except OSError:
        return None
    return int(v) if v.isdigit() else None


def read_keyed(path: Path, key: str) -> int | None:
    """One `key value` line's integer from a cgroup stats file (`memory.events`, `memory.oom_control`)."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    for ln in lines:
        k, _, v = ln.partition(" ")
        if k == key and v.strip().isdigit():
            return int(v)
    return None


def gib(n: int) -> str:
    return f"{n / 2**30:.1f} GiB"


def oom_note(cgroup: Path) -> str:
    """Why a command died of a SIGKILL nobody here sent (exit 137): the kernel's OOM killer, when the container's
    cgroup counted a kill (v2 `memory.events`, v1 `memory.oom_control`), else most likely it; with the memory limit
    and peak where the cgroup keeps them (v2 `memory.max`/`memory.peak`, v1 `memory.limit_in_bytes`/
    `memory.max_usage_in_bytes`)."""
    kills = read_keyed(cgroup / "memory.events", "oom_kill")
    if kills is None:
        kills = read_keyed(cgroup / "memory.oom_control", "oom_kill")
    limit = read_int(cgroup / "memory.max") or read_int(cgroup / "memory.limit_in_bytes")
    peak = read_int(cgroup / "memory.peak") or read_int(cgroup / "memory.max_usage_in_bytes")
    if limit is not None and limit >= 2**60:  # v1's "unlimited"
        limit = None
    mem = (f"peak {gib(peak)} of {gib(limit)}" if peak and limit else
           f"peak {gib(peak)}" if peak else f"limit {gib(limit)}" if limit else None)
    what = "out of memory (OOM-killed)" if kills else "killed (SIGKILL), most likely out of memory"
    return f"{what}{f', {mem}' if mem else ''}"


def clip_error(error: str, n: int = ALERT_ERROR_CHARS) -> str:
    """ERROR shortened for an alert past N characters: its head, `…`, and its trailing `(file:line)` if it has one."""
    if len(error) <= n:
        return error
    m = re.search(r" \([^()]+:\d+\)$", error)
    tail = m.group(0) if m else ""
    return f"{error[:n - len(tail) - 1].rstrip()}…{tail}"


def phase_line(name: str, secs: int, note: str | None = None, start: bool = False) -> str:
    """A PHASE marker, byte-identical to the job scripts' (`PHASE <name>: <N>s (wall[, note])`; the backfill parses
    them from the logs: `Profile.phase_marker` / `phase_start_marker`)."""
    if start:
        return f"PHASE-START {name}: {secs}s (wall)"
    return f"PHASE {name}: {secs}s (wall{f', {note}' if note else ''})"


def redact(text: str, names: Iterable[str], env: Mapping[str, str]) -> str:
    """`text` with each named env var's value (trailing whitespace stripped: an injected secret's newline is not part
    of it, and must not swallow the text's own) replaced by `<NAME>`; longer values first, so one secret containing
    another is replaced whole."""
    vals = sorted({(v, n) for n in names if (v := (env.get(n) or "").rstrip())}, key=lambda p: -len(p[0]))
    for v, n in vals:
        text = text.replace(v, f"<{n}>")
    return text


def duration(s: str) -> float:
    """`90`, `90s`, `120m`, `2h`, `1d` → seconds (coreutils `timeout`'s forms)."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", s.strip())
    if not m:
        raise ValueError(f"not a duration: {s!r} (want N[s|m|h|d])")
    return float(m[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m[2]]


def _off(v: str | None) -> bool:
    return (v or "").strip().lower() in ("0", "off", "false", "no")


def scan_alert_links(
    site_url: str | None,
    run_id: str | None,
    store: str = "primary",
) -> tuple[tuple[str, str], ...]:
    """Site links for an alert: the exact run when known, and its store's scans list."""
    from urllib.parse import quote

    if not site_url or not site_url.strip():
        return ()
    base = site_url.strip().rstrip('/')
    if store and store != "primary":
        base += '/' + quote(store, safe='')
    scans = base + '/scans'
    links = (("scan", scans + '/' + quote(run_id, safe='')),) if run_id else ()
    return (*links, ("all scans", scans))


def batch_job_url(project: str, region: str, job: str) -> str:
    """A Batch job's console page (the site's `scanRunsModel.batchHref`)."""
    from urllib.parse import quote

    return f"https://console.cloud.google.com/batch/jobsDetail/regions/{region}/jobs/{job}/details?project={quote(project, safe='')}"


def job_scans_url(site_url: str, job: str, region: str | None = None) -> str:
    """A Batch job's run on the site, by its name: `/scans?job=<name>[&region=<region>]`, which opens the run that job
    recorded (a compaction's, a merge's: `maint_runs`) once it has, else its Batch console page (`region` and the
    site's project). The primary store's list: maintenance runs are recorded there."""
    from urllib.parse import quote

    return f"{site_url.strip().rstrip('/')}/scans?job={quote(job, safe='')}" + (f"&region={quote(region, safe='')}" if region else "")


class JobRun:
    """One job's view of its run: profile, run id, sink, state file and alerted marker."""

    def __init__(
        self,
        profile_path: str | None,
        d1: str | None,
        dry_run: bool,
        run_id: str | None,
        sqlite: str | None,
        env: Mapping[str, str] | None = None,
    ):
        self.env = dict(os.environ) if env is None else dict(env)
        try:
            self.profile = load_profile(profile_path)
        except (Exception, SystemExit) as e:  # noqa: BLE001 — the wrapper never fails the job for its own reasons
            report_failure(e)
            self.profile = Profile()
        self.run_id = run_id or env_run_id(self.profile, self.env)
        self.recording = bool(self.run_id) and not _off(self.env.get(RECORD_ENV))
        self.d1, self.dry_run, self.sqlite = d1, dry_run, sqlite
        key = self.run_id or f"local-{self.env.get(JOB_START_ENV, '').strip() or 'run'}"
        self.key = re.sub(r"[^\w.-]", "_", key)
        self.dir = Path(self.env.get("TMPDIR") or "/tmp") / "dt-scan-run"
        self._beat_sink: Sink | None = None

    # state shared across the job's processes

    @property
    def state_path(self) -> Path:
        return self.dir / f"{self.key}.json"

    @property
    def alerted_path(self) -> Path:
        return self.dir / f"{self.key}.alerted"

    def state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}

    def save(self, fresh: bool = False, **kw: object) -> None:
        """Merge `kw` (None values skipped) into the state file, atomically and under an exclusive lock: phases in
        background subshells share it, and an unlocked read-merge-write lets a concurrent one drop another's field (a
        background phase's `failed_phase` lost to a foreground `phase-end`)."""
        import fcntl
        import tempfile

        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / f"{self.key}.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            st = {} if fresh else self.state()
            st.update({k: v for k, v in kw.items() if v is not None})
            fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=f".{self.key}.")
            with os.fdopen(fd, "w") as f:
                json.dump(st, f)
            os.replace(tmp, self.state_path)

    def alerted(self) -> bool:
        return self.alerted_path.exists()

    def mark_alerted(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.alerted_path.touch()

    def clear(self) -> None:
        for p in (self.state_path, self.alerted_path, self.dir / f"{self.key}.lock"):
            p.unlink(missing_ok=True)

    @property
    def scan(self) -> str | None:
        return self.state().get("scan") or self.env.get("SCAN_ID") or None

    def redact(self, text: str) -> str:
        return redact(text, self.profile.secrets, self.env)

    def scrub(self, text: str) -> str:
        """`redact`, and anything secret-shaped (`heartbeat.scrub`): for text the job didn't write itself (a
        command's output in a heartbeat's note)."""
        return scrub_secrets(text, self.env, self.profile.secrets)

    # the record

    def sink(self) -> Sink:
        """The run's sink: `-n`, `-s`, else D1 (`-d`, else this job's `$D1_DB_ID`)."""
        return sink_for(self.dry_run, self.sqlite, self.d1 or (self.env.get("D1_DB_ID") or "").strip() or None)

    def phases(self) -> list[dict]:
        """This run's phase rows as recorded so far (by `seq`; a Nextflow run's other tasks' too). [] when nothing is
        recorded or the read fails (printed): a step reading them then acts as if no phase said anything."""
        if not self.recording or not self.run_id:
            return []
        try:
            return stored(self.sink(), self.run_id)[1]
        except Exception as e:  # noqa: BLE001 — reading the record must never fail the scan
            report_failure(e)
            return []

    def touch(self, phase: str, note: str | None, at: int | None = None) -> None:
        """One phase heartbeat (`phase_beat_sql`): the running `phase`'s live note, the run's `updated_ts`. Raises on a
        failed write (the `Heartbeat` counts it); nothing without a recorded run."""
        if not self.recording or not self.run_id:
            return
        if self._beat_sink is None:
            self._beat_sink = self.sink()
        self._beat_sink.execute(phase_beat_sql(self.run_id, phase, note, _now() if at is None else at))

    @contextmanager
    def heartbeat(self, phase: str, **kw) -> Iterator[Tail | None]:
        """While the body runs, touch the record every `$DT_HEARTBEAT_S` (`heartbeat.Heartbeat`; `kw` its options):
        `phase`'s note from the `Tail` yielded (feed it the phase's command output: `run_teed`, `run_grouped`), the
        run's `updated_ts`. Yields None (no heartbeat) when nothing is recorded or the heartbeat is off. The thread is
        stopped before the body's exit continues, so the phase's end is the last write.

        `supervise -H` beats the run itself (`beat`); this is the phase's process (a Nextflow step's task, on its own
        VM, or `phase -- CMD`), the one that sees the phase's output."""
        interval = interval_of(self.env) if self.recording and self.run_id else None
        if interval is None:
            yield None
            return
        tail = Tail()
        label = f"scan-run heartbeat ({phase})"
        with Heartbeat(lambda note: self.touch(phase, note), interval, tail, scrub=self.scrub, label=label, **kw):
            yield tail

    def write(self, at: int | None = None, **kw) -> Record | None:
        """One `record` write of this run, at `at` (epoch s; default now). Never raises: a failure is printed, the job
        continues."""
        if not self.recording or not self.run_id:
            return None
        try:
            st = self.state()
            profile = replace(self.profile, store=st["store"]) if st.get("store") else self.profile
            if kw.get("gen") is None:
                kw["gen"] = st.get("gen")
            rec = record(self.sink(), profile, self.scan or "", self.run_id, _now() if at is None else at,
                         kind=st.get("kind", "scan"), parent=st.get("parent"), **kw)
            report_record(rec, kw.get("phase"))
            return rec
        except (Exception, SystemExit) as e:  # noqa: BLE001 — reporting must never fail the scan
            report_failure(e)
            return None

    def beat(self) -> None:
        """One heartbeat: a log line naming the running phases, and the run row's `updated_ts` (`heartbeat_sql`), so
        `/scans` tells a run waiting on a slow phase (or a Batch VM) from a dead one. Never raises."""
        running = self.state().get("running") or []
        err(f"heartbeat: alive{' · ' + ', '.join(running) if running else ''}")
        if not self.recording or not self.run_id:
            return
        try:
            self.sink().execute([heartbeat_sql(self.run_id, _now())])
        except (Exception, SystemExit) as e:  # noqa: BLE001 — a heartbeat never fails the job
            report_failure(e)

    # alerts

    def task(self) -> dict[str, str]:
        """The Batch job this process runs in when it isn't the run's own (a Nextflow step's task, `$BATCH_JOB_UID` ≠
        the run id): `uid`, `job_name`, `region`, `machine`; {} otherwise. Looked up once per task, kept in the state file.
        Plus `task`, the pipeline node running it (`$NF_PROCESS` + ` ($NF_TAG)`), on any executor."""
        proc, tag = (self.env.get("NF_PROCESS") or "").strip(), (self.env.get("NF_TAG") or "").strip()
        node = {"task": f"{proc} ({tag})" if tag else proc} if proc else {}
        st = self.state()
        if "task" in st:
            return {**st["task"], **node}
        uid = (self.env.get("BATCH_JOB_UID") or "").strip()
        t: dict[str, str] = {}
        if uid and uid != self.run_id and self.recording:
            try:
                from .deploy import batch_region
                from .gcp import batch_job_by_uid

                regions = self.profile.regions or (batch_region(how="name the profile's `regions`"),)
                job = next((j for r in regions if (j := batch_job_by_uid(uid, self.profile.project, r))), None)
                if job is None:
                    err(f"scan-run: no Batch job with uid {uid} in {regions}")
                else:
                    jf = job_fields(self.profile, job)
                    t = {"uid": uid, **{k: jf[k] for k in ("job_name", "region", "machine") if jf[k]}}
            except (Exception, SystemExit) as e:  # noqa: BLE001 — the task's links are a nicety; the phase records without them
                err(f"scan-run: task lookup failed ({type(e).__name__}: {e}); phases record without their task")
        self.save(task=t)
        return {**t, **node}

    def facts(self) -> dict[str, str]:
        st = self.state()
        # a step's alert links its own task (`job_uid`, `job`), not the head
        task = st.get("task") or {}
        f = {"job_uid": task.get("uid") or self.run_id, "project": self.profile.project, "region": task.get("region") or st.get("region"),
             "job": task.get("job_name") or st.get("job_name"),
             "scan": self.scan, "kind": st.get("kind", "scan"), "store": st.get("store") or self.profile.store}
        return {k: str(v) for k, v in f.items() if v}

    def logs_url(self) -> str | None:
        t = self.profile.alerts.get("logs_url")
        if not t:
            return None
        try:
            return t.format_map(self.facts())
        except (KeyError, IndexError, ValueError):
            return None

    def alert(self, level: str, message: str, links: Sequence[tuple[str, str]] = (), phase: str | None = None) -> None:
        """Post a `fail` / `warn` alert through `disk-tree notify`'s channels (or print it, under `DT_ALERTS=stderr`),
        `links` (`(label, url)`) beside its message: what it names (a skip's lease holder, `scan_steps.busy_links`).
        A `fail` waits for the run's scan-health thread when it groups failures (`nominal.defers_failures`): the report
        posts it then, unless the run became a reply in a failure thread. A `warn` about `phase` (a failed soft phase's,
        from `end`) isn't posted when that phase's channel issue is open and already says it (`nominal.defers_warning`):
        the run's report counts the run on that message. Never raises: alerting must never mask the failure it reports."""
        try:
            from .nominal import defers_failures, defers_warning

            if level == "fail" and defers_failures(self):
                self.save(deferred_alerts=[*(self.state().get("deferred_alerts") or []), message])
                err(self.redact(f"alert deferred to the scan-health thread: {message}"))
                return
            if level == "warn" and phase and defers_warning(self, phase, self.redact(message)):
                err(self.redact(f"alert held: the open {phase} issue's message already says it: {message}"))
                return
        except Exception as e:  # noqa: BLE001 — a broken nominal config posts the alert now
            err(self.redact(f"alert deferral failed (posting now): {type(e).__name__}: {e}"))
        self.post_alert(level, message, links)

    def post_alert(self, level: str, message: str, links: Sequence[tuple[str, str]] = ()) -> None:
        """`alert`'s post, now."""
        try:
            from disk_tree.notify import push

            label = self.profile.alerts.get("label") or "scan"
            name = self.redact(f"{label} {self.scan or ''}".rstrip())
            title = f"{'❌' if level == 'fail' else '⚠️'} {name}"
            message = self.redact(message)
            if (self.env.get(ALERTS_ENV) or "").strip() == "stderr":
                err(f"alert (suppressed): {title}: {message}" + "".join(f" · {label}: {u}" for label, u in links))
                return
            chans = push.configured(self.env)
            if not chans:
                err(f"alert (no channel configured): {title}: {message}")
                return
            url = self.logs_url()
            site = scan_alert_links(self.env.get("SITE_URL"), self.run_id, self.facts().get("store", "primary"))
            # In Slack its sender says the title, its icon the kind (specs/done/scan-thread-senders.md); the other
            # channels show the title whole. A bot that can't post as a sender (`nominal.senders: false`) keeps it too.
            senders = (self.profile.nominal or {}).get("senders", True)
            notice = push.Notice(title, message, url, "task logs" if url else None, 1 if level == "fail" else 0, site, group=self.run_id,
                                 icon=":x:" if level == "fail" else ":warning:", sender=name if senders else None, line_links=tuple(links))
            for c, e in push.send(notice, chans, env=self.env, post=push.http_post):
                err(self.redact(f"alert: {c}: {e or 'sent'}"))
        except Exception as e:  # noqa: BLE001
            err(self.redact(f"alert failed (the job continues): {type(e).__name__}: {e}"))

    def finish(self, rc: int, error: str | None = None, extra_cost: float | None = None, dag: tuple[str, str] | None = None) -> None:
        """Record the run finished with `rc` (`error` its one-line reason), and on a failure post the `fail` alert
        unless one was already posted (a phase's, or an earlier `finish`'s)."""
        error = self.redact(error) if error else None
        # A SIGKILL from outside (a child's exit 137 in the ERR trap's text, or `supervise`'s CMD killed): the OOM killer's.
        if rc == 137 and (error is None or error == "killed (SIGKILL)" or error.startswith("exit 137")):
            note = oom_note(Path(self.env.get(CGROUP_ENV) or "/sys/fs/cgroup"))
            error = f"{note}: {error}" if error and error.startswith("exit") else note
        st = self.state()
        # A failing `phase-end` names its phase; a plain command failing inside a begun phase (`set -e`, the ERR trap)
        # doesn't, so the one phase still running is the failure's. Several running (background phases): none named.
        running = st.get("running", [])
        failed_phase = st.get("failed_phase") or (running[0] if rc and len(running) == 1 else None)
        self.write(exit_code=rc, error=error, failed_phase=failed_phase, extra_cost=extra_cost, dag=dag)
        if rc and not self.alerted():
            self.mark_alerted()
            self.alert("fail", f"run failed (exit {rc}){f' in {failed_phase}' if failed_phase else ''}{f': {clip_error(error)}' if error else ''}")

    # under `supervise`

    @property
    def supervised(self) -> bool:
        return bool((self.env.get(SUPERVISE_ENV) or "").strip())

    def point_supervisor(self, profile_path: str | None, d1: str | None, dry_run: bool, sqlite: str | None) -> None:
        """Tell an enclosing `supervise` which run this job started, and how it is recorded, so it can finish it."""
        path = (self.env.get(SUPERVISE_ENV) or "").strip()
        if not path:
            return
        ptr = dict(run_id=self.run_id, recording=self.recording, profile=profile_path or self.env.get(PROFILE_ENV),
                   d1=d1, dry_run=dry_run, sqlite=str(Path(sqlite).absolute()) if sqlite else None, dir=str(self.dir),
                   key=self.key, env={k: self.env[k] for k in POINTER_ENV if k in self.env})
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(json.dumps(ptr))
        except OSError as e:
            err(f"scan-run: can't tell the supervisor the run ({path}): {e}")

    @classmethod
    def pointed(cls, path: Path) -> JobRun | None:
        """The run a supervised job's `start` pointed at (None: it started none)."""
        try:
            ptr = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        env = {k: v for k, v in os.environ.items() if k != SUPERVISE_ENV} | ptr["env"]
        j = cls(ptr["profile"], ptr["d1"], ptr["dry_run"], ptr["run_id"], ptr["sqlite"], env=env)
        j.recording, j.dir, j.key = ptr["recording"], Path(ptr["dir"]), ptr["key"]
        return j

    # the steps

    def clock(self, at: int | None = None) -> int:
        """Seconds from `$DT_JOB_START` to `at` (default now; negative for an instant before the job, e.g. a phase that
        ended before it existed); exits 2 when it isn't set (a PHASE line never prints another clock)."""
        v = (self.env.get(JOB_START_ENV) or "").strip()
        if not v.isdigit():
            err(f"scan-run: ${JOB_START_ENV} is not set: export {JOB_START_ENV}=$(date +%s) at the job's top")
            sys.exit(2)
        return (_now() if at is None else at) - int(v)

    def begin(self, name: str, began: int | None = None, gen: str | None = None) -> None:
        err(phase_line(name, self.clock(began), start=True))
        self.save(running=[*(r for r in self.state().get("running", []) if r != name), name], **({"gen": gen} if gen else {}))
        self.write(phase=name, phase_start=True, began=began, gen=gen, task=self.task())

    def end(
        self,
        name: str,
        rc: int = 0,
        warn: bool = False,
        msg: str | None = None,
        resume: str | None = None,
        note: str | None = None,
        outputs: Sequence[str] = (),
        measure: bool = True,
        timed_out: str | None = None,
        terminated: int | None = None,
        at: int | None = None,
    ) -> int:
        """Close phase `name` with exit code `rc` at `at` (epoch s; default now): the PHASE line, its record, and on a
        failure its alert. Returns the exit status: `rc` for a fatal failure, else 0."""
        secs = self.clock(at)
        self.save(running=[r for r in self.state().get("running", []) if r != name])
        if rc:
            note = f"failed (exit {rc})" + (f", {note}" if note else "")
        note = self.redact(note) if note else None
        err(phase_line(name, secs, note))
        pairs = [tuple(o.split("=", 1)) for o in outputs]
        # a failed phase's outputs are not measured: what it left is partial
        self.write(at, phase=name, note=note, store=AnyStore() if measure and not rc else None, outputs=() if rc else pairs,
                   task=self.task())
        if not rc:
            return 0
        why = f", timed out after {timed_out}" if timed_out else f", terminated by {signame(terminated)}" if terminated else ""
        text = f"{name} failed (exit {rc}{why})"
        if msg:
            text += f": {msg}"
        if resume:
            text += f"\nResume: `{resume}`"
        if warn:
            self.alert("warn", text, phase=name)
            return 0
        self.save(failed_phase=name)
        self.mark_alerted()  # first: a `finish` racing this post must not send a second
        self.alert("fail", text)
        return rc


@dataclass(frozen=True)
class Ran:
    """How a supervised command ended: `rc` (a signal death as 128+N; a timeout 124), whether `-T` timed it out, the
    first SIGTERM/SIGINT this process received (and forwarded), and whether its group was KILLed after the grace."""

    rc: int
    timed_out: bool = False
    signal: int | None = None
    killed: bool = False
    died_of: int | None = None  # the signal that ended CMD itself, if one did


def signame(sig: int) -> str:
    import signal

    return signal.Signals(sig).name


def run_grouped(cmd: Sequence[str], timeout: float | None, grace: float, session: bool | None = None,
                signal_grace: float | None = None, env: Mapping[str, str] | None = None, tail: Tail | None = None) -> Ran:
    """Run `cmd`, in its own session when `session` (default: with `timeout`). Past `timeout`, TERM its whole process
    group, wait `grace` for the group to empty, then KILL what's left (coreutils `timeout -k`, but group-wide:
    multiprocessing spawn workers and Batch submitters must not outlive it); a timeout is rc 124, a missing CMD 127.

    A SIGTERM / SIGINT this process receives is forwarded at once: to CMD's group when it has its own session (nothing
    else can reach it), else to CMD (whose group the sender is presumably signalling already). With its own session,
    the group is then given `signal_grace` (default `grace`) and KILLed; without one, the sender owns escalation.

    `tail`: CMD's stdout and stderr are piped through it on their way to ours (a phase's heartbeat note)."""
    import signal
    import subprocess
    import time

    session = timeout is not None if session is None else session
    p: subprocess.Popen | None = None
    got: list[int] = []

    def send(sig: int) -> None:
        if p is None:
            return
        try:
            if session:
                os.killpg(p.pid, sig)
            else:
                p.send_signal(sig)
        except (ProcessLookupError, PermissionError):
            pass

    def handle(sig: int, _frame) -> None:
        got.append(sig)
        send(sig)

    prev = {s: signal.signal(s, handle) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        try:
            p = subprocess.Popen(list(cmd), start_new_session=session, env=None if env is None else dict(env), **pipe_kwargs(tail))
        except OSError as e:
            err(f"scan-run: {cmd[0]}: {e.strerror or e}")
            return Ran(127, signal=got[0] if got else None)
        pumps = pump_all(p, tail)
        if got:  # arrived before CMD existed
            send(got[0])

        def group_alive() -> bool:
            try:
                os.killpg(p.pid, 0)
                return True
            except ProcessLookupError:
                return False
            except PermissionError:
                return True

        stop_at = time.monotonic() + timeout if timeout is not None else None
        kill_at: float | None = None
        timed_out = killed = False
        while True:
            now = time.monotonic()
            if got and kill_at is None and session:
                kill_at = now + (grace if signal_grace is None else min(grace, signal_grace))
            if stop_at is not None and not timed_out and not got and now >= stop_at:
                timed_out = True
                send(signal.SIGTERM)
                kill_at = now + grace
            rc = p.poll()  # reaps the leader, or its zombie keeps the group "alive"
            stopping = session and (timed_out or bool(got))
            if rc is not None and not (stopping and group_alive()):
                break
            if kill_at is not None and now >= kill_at and not killed:
                killed = True
                if session:
                    send(signal.SIGKILL)
                else:
                    p.kill()
            if rc is None and stop_at is None and kill_at is None:
                try:
                    p.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
            else:
                time.sleep(0.05)
        join_all(pumps)
        raw = p.returncode
        rc = 124 if timed_out else (128 - raw if raw < 0 else raw)
        return Ran(rc, timed_out, got[0] if got else None, killed, -raw if raw < 0 else None)
    finally:
        for s, h in prev.items():
            signal.signal(s, h)


def _wrapper_opts(f):
    """The options every wrapper command takes: where the profile and the record live, and the run id."""
    for o in reversed([
        option("-c", "--profile", "profile_path", default=None, help=f"The deployment's profile JSON (default ${PROFILE_ENV})"),
        option("-d", "--d1", default=None, help="D1 database id (default $D1_DB_ID)"),
        option("-n", "--dry-run", is_flag=True, help="Print the SQL instead of writing it"),
        option("-r", "--run-id", default=None, help="The run id (default the first set of the profile's `run_id_env` vars)"),
        option("-s", "--sqlite", default=None, help="Write to this local SQLite file instead of D1"),
    ]):
        f = o(f)
    return f


def _phase_end_opts(f):
    """`phase-end`'s options, shared by the `phase -- CMD` sugar."""
    for o in reversed([
        option("-m", "--msg", default=None, help="What a failure means for users; posted in the alert (fatal or -W)"),
        option("-M", "--no-measure", is_flag=True, help="Don't measure the phase's outputs"),
        option("-o", "--output", "outputs", multiple=True, help="Measure KEY=URI as an output too (repeatable)"),
        option("-q", "--note", default=None, help="A note on the phase (after `failed (exit N)` on a failure)"),
        option("-R", "--resume", default=None, help="A hand-written resume command, quoted in the alert (opt-in; never the argv)"),
        option("-W", "--warn", is_flag=True, help="A failure is non-fatal: record it, post a `warn` alert, exit 0"),
    ]):
        f = o(f)
    return f


@cli.command("start")
@option("-B", "--from-batch", is_flag=True, help="Fill the Batch facts from the job whose uid is the run id")
@option("-g", "--gen", default=None, help="The index generation this run writes")
@option("-i", "--image", default=None, help="Job fact: the image the run ran")
@option("-j", "--job-name", default=None, help="Job fact: the job's name")
@option("-J", "--job", "batch_job_name", default=None, help="Fill the Batch facts from this GCP Batch job name (with -R)")
@option("-k", "--kind", default="scan", help="The run's kind: scan | reproc | compute | access | … (default scan)")
@option("-K", "--store", "store_key", default=None, help="The store the run belongs to (default the profile's `store`)")
@option("-m", "--machine", default=None, help="Job fact: the machine (a key of the profile's `prices` gets a cost)")
@option("-o", "--trigger", type=Choice(TRIGGERS), default=None, help=f"What started the run (default ${TRIGGER_ENV}; unset: not recorded)")
@option("-p", "--parent", default=None, help="The orchestrating run's id")
@option("-R", "--region", default=None, help="Job fact: the region (or with -J / -B where to look the job up)")
@option("--spot/--no-spot", default=None, help="Job fact: the run ran on spot capacity")
@option("-t", "--at", type=int, default=None, help="When the run started (epoch seconds; default now): e.g. its capture's start, before the job")
@option("-T", "--tasks", type=int, default=None, help="Job fact: the job's task count")
@_wrapper_opts
@argument("scan", required=False)
def start_cmd(from_batch, gen, image, job_name, batch_job_name, kind, store_key, machine, trigger, parent, region, spot, at,
              tasks, profile_path, d1, dry_run, run_id, sqlite, scan) -> None:
    """Start the job's run of SCAN (default $SCAN_ID): record it running (`record -S`) with what started it, and keep
    its scan, kind, parent and job facts for the phases and `finish`; then `reconcile` the store's earlier runs Batch
    ended without recording it (a profile naming a project), and post its ⏳ reply in the scan-health thread
    (`nominal.report_start`, with a `nominal` profile). Never fails the job."""
    j = JobRun(profile_path, d1, dry_run, run_id, sqlite)
    try:
        trigger = trigger or trigger_of(j.env)
    except ValueError as e:
        report_failure(e)
        trigger = None
    try:
        trigger_by = trigger_by_of(j.env, trigger)
    except ValueError as e:
        report_failure(e)
        trigger_by = None
    scan = scan or j.env.get("SCAN_ID")
    j.clear()
    j.save(fresh=True, scan=scan, kind=kind, parent=parent, gen=gen, store=store_key, region=region, job_name=job_name)
    job = None
    if j.recording and j.run_id:
        try:
            job = lookup_job(j.profile, j.run_id, batch_job_name, from_batch, region)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            report_failure(e)
    facts = dict(job_name=job_name, region=None if (batch_job_name or from_batch) else region, machine=machine, spot=spot,
                 tasks=tasks, image=image)
    rec = j.write(at, start=True, job=job, facts=facts, trigger=trigger, trigger_by=trigger_by)
    if rec is not None:
        j.save(region=rec.run.region, job_name=rec.run.job_name)
        from . import iris_cluster

        project = j.profile.project
        if project or iris_cluster.cluster_of(rec.run.region):
            # earlier runs Batch (or Iris, for a head that is an Iris job) ended without their exit trap: best-effort,
            # never the run's failure
            try:
                profile = replace(j.profile, store=store_key) if store_key else j.profile
                reconcile(sink_for(j.dry_run, j.sqlite, j.d1), profile, _now(),
                          partial(batch_lookup, project) if project else no_batch, skip=j.run_id, iris=iris_cluster.lookup())
            except (Exception, SystemExit) as e:  # noqa: BLE001
                err(f"scan-run reconcile failed (the run continues): {type(e).__name__}: {e}")
        from .nominal import report_start

        report_start(j)
    j.point_supervisor(profile_path, d1, dry_run, sqlite)


@cli.command("phase-begin")
@option("-b", "--began", type=int, default=None, help="When the phase began (epoch seconds; one beside the sequence)")
@option("-g", "--gen", default=None, help="The index generation the run writes, from here on")
@_wrapper_opts
@argument("name")
def phase_begin_cmd(began, gen, profile_path, d1, dry_run, run_id, sqlite, name) -> None:
    """Phase NAME begins: `PHASE-START <name>: <N>s (wall)` on stderr (N since $DT_JOB_START; exit 2 if unset), and
    the phase recorded running."""
    JobRun(profile_path, d1, dry_run, run_id, sqlite).begin(name, began, gen)


@cli.command("phase-end")
@_phase_end_opts
@option("-t", "--at", type=int, default=None, help="When the phase ended (epoch seconds; default now): e.g. a phase that ended before the job")
@option("-x", "--exit", "rc", type=IntRange(0, 255), default=0, help="The phase's exit code (non-zero: it failed)")
@_wrapper_opts
@argument("name")
def phase_end_cmd(msg, no_measure, outputs, note, resume, warn, at, rc, profile_path, d1, dry_run, run_id, sqlite, name) -> None:
    """Phase NAME ended with exit code -x: `PHASE <name>: <N>s (wall[, note])` on stderr, the phase recorded (its
    outputs measured). A failure records the phase failed and alerts: fatal (default) posts `fail`, marks the run
    alerted and exits RC; `-W` posts `warn` and exits 0."""
    j = JobRun(profile_path, d1, dry_run, run_id, sqlite)
    sys.exit(j.end(name, rc, warn, msg, resume, note, outputs, not no_measure, at=at))


@cli.command("phase")
@_phase_end_opts
@option("-g", "--gen", default=None, help="The index generation the run writes, from here on")
@option("-G", "--grace", default="30s", help=f"With -T: how long the group has after TERM before KILL (default 30s; after a received TERM/INT at most ${TERM_GRACE_ENV})")
@option("-T", "--timeout", default=None, help="Run CMD in its own session; past this (N[s|m|h|d]) TERM then KILL its process group, exit 124")
@_wrapper_opts
@argument("name")
@argument("cmd", nargs=-1, required=True)
def phase_cmd(msg, no_measure, outputs, note, resume, warn, gen, grace, timeout, profile_path, d1, dry_run, run_id, sqlite, name, cmd) -> None:
    """`phase-begin NAME`, run CMD (after `--`), `phase-end NAME -x <its exit code>` with the same options; exits as
    `phase-end` does. A SIGTERM / SIGINT it receives goes on to CMD (to its process group, under -T, which is then
    KILLed after the grace), and the phase ends failed with CMD's status (a signal death as 128+N)."""
    j = JobRun(profile_path, d1, dry_run, run_id, sqlite)
    try:
        limit = duration(timeout) if timeout is not None else None
        grace_s = duration(grace)
    except ValueError as e:
        err(f"scan-run phase: {e}")
        sys.exit(2)
    j.begin(name, gen=gen)
    sig_grace = j.env.get(TERM_GRACE_ENV)
    with j.heartbeat(name) as tail:
        ran = run_grouped(cmd, limit, grace_s, signal_grace=float(sig_grace) if sig_grace else None, tail=tail)
    sys.exit(j.end(name, ran.rc, warn, msg, resume, note, outputs, not no_measure, timeout if ran.timed_out else None,
                   ran.signal if ran.rc else None))


@cli.command("dag")
@option("-c", "--profile", "profile_path", default=None, help=f"The deployment's profile JSON (default ${PROFILE_ENV})")
@option("-d", "--d1", default=None, help="D1 database id (default $D1_DB_ID)")
@option("-E", "--engine", default="nextflow", help="The engine whose DAG FILE is (default nextflow)")
@option("-n", "--dry-run", is_flag=True, help="Print the SQL instead of writing it")
@option("-s", "--sqlite", default=None, help="Write to this local SQLite file instead of D1")
@argument("run_id")
@argument("file")
def dag_cmd(profile_path, d1, engine, dry_run, sqlite, run_id, file) -> None:
    """Store RUN_ID's pipeline DAG from FILE (its engine's own format, e.g. a run's archived `dag.mmd`), as
    `finish -D` does: a run recorded before its head stored one, or a re-reduction."""
    load_profile(profile_path)
    dag = run_dag.read_file(engine, Path(file))
    sink_for(dry_run, sqlite, d1).execute([dag_sql(run_id, engine, dag.to_json())])
    err(f"scan-run dag: {run_id} · {engine} · {len(dag.nodes)} nodes, {len(dag.edges)} edges")


@cli.command("nop")
@_wrapper_opts
def nop_cmd(profile_path, d1, dry_run, run_id, sqlite) -> None:
    """Mark the run a no-op (its scan was already published; `record -N`). The EXIT trap's `finish -x 0` keeps it a
    NOP; a non-zero `finish` still fails it. Never fails the job."""
    JobRun(profile_path, d1, dry_run, run_id, sqlite).write(nop=True)


@cli.command("finish")
@option("-D", "--dag", "dag_path", default=None, help="The run's pipeline DAG in its engine's own format (`-E`; Nextflow's `-with-dag` Mermaid), stored with the run for /scans as the engine-neutral graph")
@option("-E", "--dag-engine", default="nextflow", help="The engine whose DAG -D is (default nextflow)")
@option("-e", "--error", default=None, help="With a non-zero -x: the failure's one-line reason (the ERR trap's)")
@option("-l", "--cost-of", "cost_labels", multiple=True, help="KEY=VALUE (repeatable): add the estimated cost of the Batch jobs carrying all these labels (a Nextflow head's step tasks: `nf-session=<id>`)")
@option("-x", "--exit", "rc", type=IntRange(0, 255), required=True, help="The job's exit code (0 = succeeded)")
@_wrapper_opts
def finish_cmd(dag_path, dag_engine, error, cost_labels, rc, profile_path, d1, dry_run, run_id, sqlite) -> None:
    """The job's EXIT trap: record the run finished (`record -x`; ERR as `scan_runs.error`), and on a non-zero RC
    post the `fail` alert unless a phase already did. Never fails the job. Under `supervise`, the state and the
    alerted marker are left for it."""
    j = JobRun(profile_path, d1, dry_run, run_id, sqlite)
    extra = None
    if cost_labels:
        from . import scan_runs_backfill as bf

        try:
            labels = dict(l.split("=", 1) for l in cost_labels)
            # the run's own job is priced as the run's (`own`): never again as one of its labelled jobs; carries and folds it
            # submitted (`upkeep`) are the generation's, not the run's (specs/scan-cost-by-stage.md)
            jobs = [x for x in bf.fetch_jobs(j.profile.project or "", j.profile.regions)
                    if (not run_id or x.get("uid") != run_id) and not (x.get("labels") or {}).get("upkeep")]
            extra = labelled_cost(j.profile, jobs, labels, _now())
        except Exception as e:  # noqa: BLE001 — the cost is an estimate; the record must still finish
            report_failure(e)
    dag = None
    if dag_path:
        try:
            dag = (dag_engine, run_dag.read_file(dag_engine, Path(dag_path)).to_json())
        except (OSError, ValueError) as e:  # the DAG is a view; the record must still finish
            report_failure(e)
    j.finish(rc, error, extra, dag)
    if j.supervised:
        j.save(finished=rc)  # `supervise` reads it (and clears the state) once the job has exited
    else:
        from .nominal import report_job

        report_job(j)
        j.clear()


@cli.command("supervise")
@option("-G", "--grace", default="20s", help="After a TERM/INT: how long CMD's group has before KILL (default 20s, under the usual 30s platform stop timeout)")
@option("-H", "--heartbeat", default="60s", help="While CMD runs, every this long: log the running phases and stamp the run row's `updated_ts` (default 60s; 0: off)")
@argument("cmd", nargs=-1, required=True)
def supervise_cmd(grace, heartbeat, cmd) -> None:
    """The job's entrypoint (`supervise -- bash job.sh`): run CMD in its own session and exit with its status (a
    signal death as 128+N). A SIGTERM / SIGINT goes to CMD's whole process group at once (bash, as PID 1, would defer
    it until its foreground child exits, and the platform signals only PID 1), and what's left after the grace is
    KILLed.

    If CMD then exits non-zero, the run its `start` began is recorded failed (exit 143, or 130 for INT; error
    `terminated (SIGTERM)`) over whatever its own EXIT trap recorded: a termination wins, even over a recorded success.
    The `fail` alert posts unless one already did. CMD exiting 0 despite the signal had finished: its record
    (`succeeded`, or `nop`) stands. Without a signal, a non-zero exit that never reached `finish` (an OOM kill, no
    trap) is recorded failed too.

    Every `-H` while CMD runs, a heartbeat (`JobRun.beat`) logs the running phases and stamps the run's `updated_ts`:
    a phase waiting long on its own Batch job (a VM the zone can't supply) reads as alive on `/scans`, not quiet."""
    import threading

    try:
        grace_s, beat_s = duration(grace), duration(heartbeat)
    except ValueError as e:
        err(f"scan-run supervise: {e}")
        sys.exit(2)
    ptr = Path(os.environ.get("TMPDIR") or "/tmp") / "dt-scan-run" / f"supervise-{os.getpid()}.json"
    ptr.unlink(missing_ok=True)
    os.environ[SUPERVISE_ENV] = str(ptr)
    os.environ[TERM_GRACE_ENV] = f"{grace_s / 2:g}"
    stop = threading.Event()

    def beats() -> None:
        while not stop.wait(beat_s):
            j = JobRun.pointed(ptr)
            if j is not None and j.state().get("finished") is None:
                j.beat()

    if beat_s > 0:
        threading.Thread(target=beats, daemon=True).start()
    ran = run_grouped(cmd, None, grace_s, session=True)
    stop.set()
    try:
        supervised_finish(ptr, ran, grace_s)
    except Exception as e:  # noqa: BLE001 — the job's own status passes through regardless
        report_failure(e)
    sys.exit(ran.rc)


def supervised_finish(ptr: Path, ran: Ran, grace: float) -> None:
    """`supervise`'s end: record the run failed when CMD was terminated (or died without `finish`); clear its state."""
    j = JobRun.pointed(ptr)
    ptr.unlink(missing_ok=True)
    if j is None:
        return
    finished = j.state().get("finished")
    if ran.rc and ran.signal:
        why = f"terminated ({signame(ran.signal)})" + (f"; killed after the {grace:g}s grace" if ran.killed else "")
        j.finish(128 + ran.signal, why)
    elif ran.rc and finished is None:
        j.finish(ran.rc, f"killed ({signame(ran.died_of)})" if ran.died_of else f"exit {ran.rc}, without `finish`")
    from .nominal import report_job

    report_job(j)
    j.clear()


@cli.command('nominal')
@option('-a', '--adopt-check', is_flag=True, help='Read/verify the configured existing Slack parent and render only missing replies; writes nothing')
@option('-c', '--profile', 'profile_path', default=None, help=f'The deployment scan-run profile (default ${PROFILE_ENV}); reads its nominal configuration')
@option('-n', '--dry-run', is_flag=True, help="Converge against the stored state and the channel, reads real (the deployment's own SLACK_BOT_TOKEN): list each write the report would make (deletes, edits as changed lines, posts); none made, no state written")
@option('-o', '--out', default=None, help='Write the rendered review copy or execution summary to this file')
@option('-r', '--run-id', default=None, help='Require this authoritative terminal run record to be visible')
@option('-x', '--execute', is_flag=True, help='Update Slack and persist state (default: render only; no Slack calls or state writes)')
def nominal_cmd(adopt_check: bool, profile_path: str | None, dry_run: bool, out: str | None, run_id: str | None, execute: bool) -> None:
    """Render or converge the deployment's nominal run thread (specs/done/nominal-run-threads.md)."""
    from click import echo

    from .nominal import run

    p = load_profile(profile_path)
    if not p.nominal:
        raise ValueError('scan-run nominal: profile has no nominal configuration')
    # An executed report records each reply's link on its run (`scan_runs.thread_url`) where the profile names a D1
    db = (os.environ.get("D1_DB_ID") or "").strip() if execute else ""
    text = run(p.nominal, os.environ, p.project, run_id, execute, adopt_check, sink=D1Sink(db) if db else None, dry_run=dry_run)
    if out:
        Path(out).write_text(text.rstrip() + '\n')
    else:
        echo(text)
