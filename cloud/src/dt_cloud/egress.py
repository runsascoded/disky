"""VM egress attribution (specs/vm-egress.md): the bytes a deployment's VMs send out of the cloud, per host and hour,
attributed to the jobs that ran there. Generic: the projects and the roster are a deployment's configuration.

- `hosts` (phase 1): one UTC day of Monitoring's egress to external addresses (`VM_FLOW`, its
  `remote_location_type = EXTERNAL` series) per instance, hour and remote country, from each of the configured
  projects, into `<root>/hosts/<day>.parquet` (`HOSTS_SCHEMA`). Read by `resource.label.instance_id` and named from
  `UPTIME`'s `instance_name`: grouping by `metadata.system_labels.name` drops each instance's last hour (1.1% of a
  day's bytes, measured). A response carrying `executionErrors` (a read that came back short) is read again, then
  fails the day. A short read can also be silent, so the rows must sum exactly to the same series read by zone alone
  (else both are read again, then the day fails), and the names are read again until two reads agree; an instance
  still unnamed then (a VM that lived minutes, with no `uptime` series) keeps its rows with `host` null, unless such
  instances hold over `UNNAMED_MAX` of the day's bytes. A day is read only once it ended `LAG` ago.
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
#: The most of a day's bytes its unnamed instances (no `uptime` series, the names stable across reads) may hold before
#: the day fails as a short read.
UNNAMED_MAX = 0.01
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
#: The same series summed by zone alone: what the per-instance rows must add up to (`whole_flows`).
ZONE_GROUP = ("resource.label.zone",)
UPTIME_GROUP = ("resource.label.instance_id", "metric.label.instance_name")

#: `(project, params) -> pages`: one `timeSeries.list` read, every page (`gcp.pages`); tests pass recorded pages.
Reader = Callable[[str, dict], list[dict]]


def monitoring_reader(project: str, params: dict) -> list[dict]:
    from .gcp import pages

    return pages(f"https://monitoring.googleapis.com/v3/projects/{project}/timeSeries", **dict(params))


#: HTTP statuses a read is tried again on (Monitoring answered a whole-day read with a 500 once, 2026-12-07).
TRANSIENT = (429, 500, 502, 503, 504)


def transient(e: BaseException) -> bool:
    """A failure worth reading again: a transient HTTP status, or the connection dropped."""
    import requests

    if isinstance(e, requests.HTTPError):
        return getattr(e.response, "status_code", None) in TRANSIENT
    return isinstance(e, (requests.ConnectionError, requests.Timeout))


def read_whole(read: Reader, project: str, params: dict, *, what: str, tries: int = TRIES,
               sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """`read`'s pages, read again while any carries `executionErrors` or the read fails transiently (`transient`);
    `ShortRead` after `tries` short reads, the last failure re-raised after `tries` failed ones."""
    for n in range(tries):
        try:
            got = read(project, params)
        except Exception as e:
            if not transient(e) or n + 1 == tries:
                raise
            err(f"egress: {project} {what}: read {n + 1}/{tries} failed ({e})")
            sleep(RETRY_S * 2 ** n)
            continue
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


def zone_bytes(pages: list[dict], day: dt.date) -> dict[str, int]:
    """`{zone: bytes}` of `day`'s hours from series grouped by zone alone (`ZONE_GROUP`)."""
    lo, hi = day_bounds(day)
    out: dict[str, int] = defaultdict(int)
    for p in pages:
        for s in p.get("timeSeries") or []:
            for pt in s.get("points") or []:
                if lo <= _ts(pt["interval"]["endTime"]) - HOUR < hi:
                    out[s["resource"]["labels"]["zone"]] += int(pt["value"].get("int64Value", 0))
    return {z: b for z, b in out.items() if b}


def whole_flows(read: Reader, project: str, day: dt.date, *, tries: int = TRIES,
                sleep: Callable[[float], None] = time.sleep) -> dict[tuple[dt.datetime, str, str, str | None], int]:
    """`egress_bytes` of `project`'s `day`, checked against the same series summed by zone alone: a per-instance read
    can come back short with no `executionErrors` (as an `uptime` read did), so the rows must sum to each zone's total
    exactly, else both are read again; `ShortRead` after `tries`."""
    lo, hi = day_bounds(day)
    for n in range(tries):
        flows = egress_bytes(read_whole(read, project, series_params(egress_filter(), EGRESS_GROUP, lo, hi), what="vm_flow",
                                        tries=tries, sleep=sleep), day)
        zones = zone_bytes(read_whole(read, project, series_params(egress_filter(), ZONE_GROUP, lo, hi), what="vm_flow by zone",
                                      tries=tries, sleep=sleep), day)
        got: dict[str, int] = defaultdict(int)
        for (_, zone, _, _), b in flows.items():
            got[zone] += b
        if dict(got) == zones:
            return flows
        err(f"egress: {project} vm_flow: read {n + 1}/{tries}: rows sum to {sum(got.values()):,} bytes, the zones to {sum(zones.values()):,}")
        if n + 1 < tries:
            sleep(RETRY_S * 2 ** n)
    raise ShortRead(f"{project} {day}: vm_flow rows sum to {sum(got.values()):,} bytes, its zones to {sum(zones.values()):,}, after {tries} reads")


def project_rows(read: Reader, project: str, day: dt.date, *, tries: int = TRIES,
                 sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """`project`'s rows of `day` (`HOSTS_SCHEMA`), each instance named from `UPTIME`. While any instance with egress
    is unnamed, the names are read again until two reads in a row name the same instances (a short read, silent or
    not, answers differently each time). A VM that lived for minutes can have egress and no `uptime` series at all
    (12-06: one, 813 KB in one hour); once the names are stable, its rows stay, `host` null, unless the unnamed bytes
    pass `UNNAMED_MAX` of the day's, which fails the day (`ShortRead`)."""
    lo, hi = day_bounds(day)
    flows = whole_flows(read, project, day, tries=tries, sleep=sleep)
    ids = {iid for (_, _, iid, _) in flows}
    names: dict[str, str] = {}
    prev: dict[str, str] | None = None
    for n in range(tries + 1):
        names = instance_names(read_whole(read, project, series_params(uptime_filter(), UPTIME_GROUP, lo, hi),
                                          what="uptime", tries=tries, sleep=sleep))
        unnamed = sorted(ids - names.keys())
        if not unnamed or names == prev:
            break
        err(f"egress: {project} uptime: read {n + 1}: names {len(ids) - len(unnamed)} of {len(ids)} instances")
        prev = names
        if n < tries:
            sleep(RETRY_S * 2 ** n)
    else:
        raise ShortRead(f"{project} {day}: uptime named {len(ids) - len(unnamed)} of {len(ids)} instances, differently each of {tries + 1} reads")
    if unnamed:
        lost = sum(b for (_, _, iid, _), b in flows.items() if iid not in names)
        total = sum(flows.values())
        if lost > UNNAMED_MAX * total:
            raise ShortRead(f"{project} {day}: {len(unnamed)} instance(s) with no name hold {lost:,} of {total:,} bytes (over {UNNAMED_MAX:.0%})")
        err(f"egress: {project} {day}: {len(unnamed)} instance(s) with no uptime series ({lost:,} bytes; e.g. {unnamed[0]}): host left null")
    return [{"hour": hour, "project": project, "zone": zone, "instance_id": iid, "host": names.get(iid), "country": country, "bytes": b}
            for (hour, zone, iid, country), b in flows.items()]


def _sort_key(r: Mapping) -> tuple:
    return (r["hour"], r["project"], r["zone"], r["host"] or "", r["instance_id"], r["country"] or "")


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
