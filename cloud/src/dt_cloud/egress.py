"""VM egress attribution (specs/vm-egress.md): the bytes a deployment's VMs send out of the cloud, per host and hour,
attributed to the jobs that ran there. Generic: the projects and the roster are a deployment's configuration.

- `hosts` (phase 1): one UTC day of Monitoring's egress to external addresses (`VM_FLOW`, its
  `remote_location_type = EXTERNAL` series) per instance, hour and remote country, from each of the configured
  projects, into `<root>/hosts/<day>.parquet` (`HOSTS_SCHEMA`). Read by `resource.label.instance_id` and named from
  `UPTIME`'s `instance_name`: grouping by `metadata.system_labels.name` drops each instance's last hour (1.1% of a
  day's bytes, measured). A response carrying `executionErrors` (a read that came back short) is read again, then
  fails the day; so does an instance `UPTIME` doesn't name (a short read can also be silent: the names are read again
  first). A day is read only once it ended `LAG` ago.
- `attribute` (phase 2): a day's hosts joined to a scheduler's job tables (`access_jobs`: `<jobs>/<day>/{workers,
  tasks}.parquet`; a host is a worker's `gce_instance_name`, a worker's bytes split between its tasks by their samples
  that hour, as `access_attribute` splits requests) into `<root>/attributed/<day>.parquet` (`ATTRIBUTED_COLUMNS`):
  the hosts' columns plus `node` (the worker's slice, `tpu_name`), `variant`, `owner` (`usernames.sanitize_username`:
  never an email), `job` (the job path's last segment: the scheduler's paths embed their owner's address) and `via`:
  `task`, `worker` (a worker with no sampled task that hour), `host` (no worker on the host that hour: the scheduler's
  controller, VMs outside it) or `no-roster` (the day's job tables aren't written yet). Bytes are conserved (checked).
  A written day records its inputs' sizes (`INPUTS_KEY`), so a later run redoes a day whose job tables landed since.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path

err = partial(print, file=sys.stderr)

VM_FLOW = "networking.googleapis.com/vm_flow/egress_bytes_count"
UPTIME = "compute.googleapis.com/instance/uptime"
HOUR = dt.timedelta(hours=1)
#: How long after a day ends it is read: `vm_flow`'s points land minutes after the minute they count, and a day
#: written short would be skipped as written ever after (`hosts -s`).
LAG = dt.timedelta(hours=2)
#: Reads of one series set before a short one (`executionErrors`, or names missing) fails the day.
TRIES = 3
RETRY_S = 10.0
#: A written attribution's parquet key-value metadata: its inputs (`{key: size}`, JSON).
INPUTS_KEY = "disky.inputs"
ATTRIBUTED_COLUMNS = ("hour", "project", "zone", "instance_id", "host", "country", "node", "variant", "owner", "job", "via", "bytes")
VIAS = ("task", "worker", "host", "no-roster")


def hosts_schema():
    import pyarrow as pa

    return pa.schema([("hour", pa.timestamp("us", tz="UTC")), ("project", pa.string()), ("zone", pa.string()),
                      ("instance_id", pa.string()), ("host", pa.string()), ("country", pa.string()), ("bytes", pa.int64())])


class ShortRead(RuntimeError):
    """A Monitoring read that stayed incomplete after `TRIES` reads."""


def _ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def _rfc3339(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def day_bounds(day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    start = dt.datetime.combine(day, dt.time(), tzinfo=dt.timezone.utc)
    return start, start + dt.timedelta(days=1)


def series_params(flt: str, group: Sequence[str], start: dt.datetime, end: dt.datetime) -> dict:
    """`timeSeries.list`'s parameters: each series summed per hour over [start, end), then summed across `group`."""
    return {"filter": flt, "interval.startTime": _rfc3339(start), "interval.endTime": _rfc3339(end),
            "aggregation.alignmentPeriod": f"{int(HOUR.total_seconds())}s", "aggregation.perSeriesAligner": "ALIGN_SUM",
            "aggregation.crossSeriesReducer": "REDUCE_SUM", "aggregation.groupByFields": list(group)}


def egress_filter() -> str:
    return f'metric.type="{VM_FLOW}" AND resource.type="gce_instance" AND metric.label.remote_location_type="EXTERNAL"'


def uptime_filter() -> str:
    return f'metric.type="{UPTIME}" AND resource.type="gce_instance"'


EGRESS_GROUP = ("resource.label.zone", "resource.label.instance_id", "metric.label.remote_country")
UPTIME_GROUP = ("resource.label.instance_id", "metric.label.instance_name")

#: `(project, params) -> pages`: one `timeSeries.list` read, every page (`gcp.pages`); tests pass recorded pages.
Reader = Callable[[str, dict], list[dict]]


def monitoring_reader(project: str, params: dict) -> list[dict]:
    from .gcp import pages

    return pages(f"https://monitoring.googleapis.com/v3/projects/{project}/timeSeries", **dict(params))


def read_whole(read: Reader, project: str, params: dict, *, what: str, tries: int = TRIES,
               sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """`read`'s pages, read again while any carries `executionErrors`; `ShortRead` after `tries`."""
    for n in range(tries):
        got = read(project, params)
        errors = [e for p in got for e in p.get("executionErrors") or []]
        if not errors:
            return got
        err(f"egress: {project} {what}: read {n + 1}/{tries} incomplete ({errors[0].get('message', errors[0])})")
        if n + 1 < tries:
            sleep(RETRY_S * 2 ** n)
    raise ShortRead(f"{project} {what}: incomplete after {tries} reads")


def egress_bytes(pages: list[dict], day: dt.date) -> dict[tuple[dt.datetime, str, str, str | None], int]:
    """`{(hour, zone, instance_id, country): bytes}` of `day`'s hours (a point's hour is its interval's end − 1 h; points
    outside the day are dropped), zeros left out."""
    lo, hi = day_bounds(day)
    out: dict[tuple[dt.datetime, str, str, str | None], int] = defaultdict(int)
    for p in pages:
        for s in p.get("timeSeries") or []:
            r, m = s["resource"]["labels"], (s.get("metric") or {}).get("labels") or {}
            for pt in s.get("points") or []:
                hour = _ts(pt["interval"]["endTime"]) - HOUR
                v = int(pt["value"].get("int64Value", 0))
                if lo <= hour < hi and v:
                    out[(hour, r["zone"], r["instance_id"], m.get("remote_country") or None)] += v
    return dict(out)


def instance_names(pages: list[dict]) -> dict[str, str]:
    """`{instance_id: instance_name}` from `UPTIME`'s series; an id named two ways raises."""
    names: dict[str, str] = {}
    for p in pages:
        for s in p.get("timeSeries") or []:
            iid = s["resource"]["labels"]["instance_id"]
            if not (name := ((s.get("metric") or {}).get("labels") or {}).get("instance_name")):
                continue
            if names.setdefault(iid, name) != name:
                raise ValueError(f"instance {iid}: named both {names[iid]} and {name}")
    return names


def project_rows(read: Reader, project: str, day: dt.date, *, tries: int = TRIES,
                 sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """`project`'s rows of `day` (`HOSTS_SCHEMA`), every instance named (the names read again while any is missing)."""
    lo, hi = day_bounds(day)
    flows = egress_bytes(read_whole(read, project, series_params(egress_filter(), EGRESS_GROUP, lo, hi), what="vm_flow",
                                    tries=tries, sleep=sleep), day)
    ids = {iid for (_, _, iid, _) in flows}
    names: dict[str, str] = {}
    for n in range(tries):
        names = instance_names(read_whole(read, project, series_params(uptime_filter(), UPTIME_GROUP, lo, hi),
                                          what="uptime", tries=tries, sleep=sleep))
        if not (unnamed := sorted(ids - names.keys())):
            break
        err(f"egress: {project} uptime: read {n + 1}/{tries} names {len(ids) - len(unnamed)} of {len(ids)} instances")
        if n + 1 < tries:
            sleep(RETRY_S * 2 ** n)
    else:
        raise ShortRead(f"{project} {day}: {len(unnamed)} instance(s) with egress and no name (e.g. {unnamed[0]})")
    return [{"hour": hour, "project": project, "zone": zone, "instance_id": iid, "host": names[iid], "country": country, "bytes": b}
            for (hour, zone, iid, country), b in flows.items()]


def _sort_key(r: Mapping) -> tuple:
    return (r["hour"], r["project"], r["zone"], r["host"], r["instance_id"], r["country"] or "")


def hosts_key(day: dt.date) -> str:
    return f"hosts/{day}.parquet"


def attributed_key(day: dt.date) -> str:
    return f"attributed/{day}.parquet"


def hosts_day(root: str, day: dt.date, projects: Sequence[str], *, skip_written: bool = False,
              now: dt.datetime | None = None, read: Reader = monitoring_reader,
              sleep: Callable[[float], None] = time.sleep) -> dict:
    """Write `<root>/hosts/<day>.parquet` from `projects` (see the module doc). Returns `{day, status: written | exists |
    incomplete, rows?, hosts?, bytes?}`: `exists` when `skip_written` and the day is there, `incomplete` when the day
    ended less than `LAG` ago (nothing read)."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from .blobstore import Store

    store = Store(root)
    if skip_written and store.exists(hosts_key(day)):
        return {"day": str(day), "status": "exists"}
    if (now or dt.datetime.now(dt.timezone.utc)) < day_bounds(day)[1] + LAG:
        return {"day": str(day), "status": "incomplete"}
    rows = sorted((r for p in projects for r in project_rows(read, p, day, sleep=sleep)), key=_sort_key)
    table = pa.Table.from_pylist(rows, schema=hosts_schema())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "hosts.parquet"
        pq.write_table(table, path, compression="zstd")
        store.put(path, hosts_key(day))
    total = sum(r["bytes"] for r in rows)
    hosts = len({(r["project"], r["instance_id"]) for r in rows})
    err(f"egress hosts {day}: {len(rows):,} rows, {hosts:,} hosts, {total / 2 ** 40:.2f} TiB → {store.uri(hosts_key(day))}")
    return {"day": str(day), "status": "written", "rows": len(rows), "hosts": hosts, "bytes": total}


def attribute_sql(hosts: str, workers: str | None, tasks: str | None) -> list[str]:
    """The statements building table `att` (`ATTRIBUTED_COLUMNS` but `owner` raw) from local parquet paths; without job
    tables every row is `no-roster`."""
    stmts = [f"CREATE TABLE h AS SELECT * FROM read_parquet('{hosts}')"]
    if workers and tasks:
        stmts += [
            f"""CREATE TABLE w AS SELECT DISTINCT hour::TIMESTAMPTZ AS hour, worker_id, gce_instance_name AS host,
                  tpu_name AS node, device_variant AS variant FROM read_parquet('{workers}')""",
            # each host-hour once (a worker restarted within the hour is a second worker row on the same host)
            "CREATE TABLE hostinfo AS SELECT hour, host, min(node) AS node, min(variant) AS variant FROM w GROUP BY ALL",
            # each host-hour's tasks (across its workers) and their shares of its samples
            f"""CREATE TABLE shares AS SELECT w.hour, w.host, t.owner, regexp_extract(t.job, '[^/]+$') AS job,
                  sum(t.n) / sum(sum(t.n)) OVER (PARTITION BY w.hour, w.host) AS share
                FROM w JOIN (SELECT hour::TIMESTAMPTZ AS hour, worker_id, owner, job, sum(n_samples) AS n
                             FROM read_parquet('{tasks}') WHERE n_samples > 0 GROUP BY ALL) t
                  ON t.hour = w.hour AND t.worker_id = w.worker_id
                GROUP BY w.hour, w.host, t.owner, regexp_extract(t.job, '[^/]+$')""",
            """CREATE TABLE att AS SELECT h.hour, h.project, h.zone, h.instance_id, h.host, h.country, i.node, i.variant,
                  s.owner, s.job, CASE WHEN s.share IS NOT NULL THEN 'task' WHEN i.host IS NOT NULL THEN 'worker' ELSE 'host' END AS via,
                  h.bytes * coalesce(s.share, 1) AS bytes
                FROM h LEFT JOIN hostinfo i ON i.hour = h.hour AND i.host = h.host
                LEFT JOIN shares s ON s.hour = h.hour AND s.host = h.host""",
        ]
    else:
        stmts.append("""CREATE TABLE att AS SELECT hour, project, zone, instance_id, host, country, NULL::VARCHAR AS node,
              NULL::VARCHAR AS variant, NULL::VARCHAR AS owner, NULL::VARCHAR AS job, 'no-roster' AS via, bytes::DOUBLE AS bytes FROM h""")
    return stmts


def _inputs(store, jobs, day: dt.date) -> dict[str, int]:
    """`day`'s inputs and their sizes: its hosts (`hosts/<day>.parquet`) and, once both are written, its job tables
    (`jobs/<day>/<file>`, keys in the jobs store less the `jobs/`)."""
    from .access_jobs import FILES

    out = {k: v for k, v in store.listing("hosts").items() if k == hosts_key(day)}
    listed = jobs.listing(str(day))
    if all(f"{day}/{f}" in listed for f in FILES):
        out.update({f"jobs/{day}/{f}": listed[f"{day}/{f}"] for f in FILES})
    return dict(sorted(out.items()))


def _one(con, sql: str) -> tuple:
    row = con.sql(sql).fetchone()
    if row is None:
        raise RuntimeError(f"no row: {sql}")
    return row


def attribute_day(root: str, jobs_root: str, day: dt.date, *, skip_unchanged: bool = False) -> dict:
    """Write `<root>/attributed/<day>.parquet` (see the module doc). `skip_unchanged`: a day already written from the
    same inputs (`INPUTS_KEY`) is left. Returns `{day, status: written | unchanged | no-hosts, rows?, bytes?, share?}`,
    `share` being each `via`'s fraction of the day's bytes."""
    import duckdb
    import pyarrow.parquet as pq

    from .blobstore import Store
    from .usernames import sanitize_username

    store, jobs = Store(root), Store(jobs_root)
    ins = _inputs(store, jobs, day)
    if hosts_key(day) not in ins:
        return {"day": str(day), "status": "no-hosts"}
    out_key = attributed_key(day)
    if skip_unchanged and store.exists(out_key):
        with store.open(out_key) as f:
            md = pq.read_metadata(f).metadata or {}
        if md.get(INPUTS_KEY.encode()) == json.dumps(ins).encode():
            return {"day": str(day), "status": "unchanged"}
    with tempfile.TemporaryDirectory() as tmp:
        local = {}
        for k in ins:
            dst = Path(tmp) / k
            if k.startswith("jobs/"):
                jobs.get(k.removeprefix("jobs/"), dst)
            else:
                store.get(k, dst)
            local[k] = dst.as_posix()
        con = duckdb.connect()
        con.sql("SET TimeZone = 'UTC'")
        roster = [local.get(f"jobs/{day}/{f}") for f in ("workers.parquet", "tasks.parquet")]
        for s in attribute_sql(local[hosts_key(day)], *roster):
            con.sql(s)
        raw = [r[0] for r in con.sql("SELECT DISTINCT owner FROM att WHERE owner IS NOT NULL").fetchall()]
        con.sql("CREATE TABLE owners (raw VARCHAR, owner VARCHAR)")
        if raw:
            con.executemany("INSERT INTO owners VALUES (?, ?)", [(o, sanitize_username(o)) for o in raw])
        (total_in,) = _one(con, "SELECT coalesce(sum(bytes), 0)::DOUBLE FROM h")
        total_out, rows = _one(con, "SELECT coalesce(sum(bytes), 0)::DOUBLE, count(*) FROM att")
        if abs(total_out - total_in) > 1e-9 * max(total_in, 1.0):
            raise RuntimeError(f"egress attribute {day}: {total_out} bytes attributed of {total_in}")
        share = {via: round(f, 4) for via, f in con.sql(
            "SELECT via, sum(bytes) / nullif((SELECT sum(bytes) FROM att), 0) FROM att GROUP BY 1 ORDER BY 1").fetchall() if f is not None}
        meta = json.dumps(ins).replace("'", "''")
        path = Path(tmp) / "attributed.parquet"
        cols = ", ".join("o.owner" if c == "owner" else f"a.{c}" for c in ATTRIBUTED_COLUMNS)
        con.sql(f"""COPY (SELECT {cols} FROM att a LEFT JOIN owners o ON o.raw = a.owner
                          ORDER BY a.hour, a.project, a.zone, a.host, a.country, o.owner, a.job)
                    TO '{path.as_posix()}' (FORMAT parquet, COMPRESSION zstd, KV_METADATA {{'{INPUTS_KEY}': '{meta}'}})""")
        store.put(path, out_key)
    err(f"egress attribute {day}: {rows:,} rows, " + ", ".join(f"{k} {v:.1%}" for k, v in share.items()) + f" → {store.uri(out_key)}")
    return {"day": str(day), "status": "written", "rows": rows, "bytes": total_in, "share": share}
