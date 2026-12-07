"""`egress.py` (specs/vm-egress.md phases 1–2): recorded `timeSeries.list` pages → exact host rows, short reads retried
then refused, and a day's hosts attributed to its job tables with bytes conserved."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dt_cloud import egress as E

DAY = dt.date(2026, 12, 5)
UTC = dt.timezone.utc


def at(h: int, day: dt.date = DAY) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(), tzinfo=UTC) + dt.timedelta(hours=h)


def point(hour_start: dt.datetime, v: int) -> dict:
    end = hour_start + dt.timedelta(hours=1)
    return {"interval": {"startTime": E._rfc3339(hour_start), "endTime": E._rfc3339(end)}, "value": {"int64Value": str(v)}}


def flow(zone: str, iid: str, country: str | None, *points: dict) -> dict:
    return {"resource": {"type": "gce_instance", "labels": {"zone": zone, "instance_id": iid}},
            "metric": {"labels": {"remote_country": country} if country else {}}, "points": list(points)}


def named(iid: str, name: str) -> dict:
    return {"resource": {"type": "gce_instance", "labels": {"instance_id": iid}}, "metric": {"labels": {"instance_name": name}},
            "points": [{"interval": {"endTime": "2026-12-05T01:00:00Z"}, "value": {"doubleValue": 60.0}}]}


FLOWS = [
    {"timeSeries": [
        # the hour before the day (an aligned point ending at its start) and after it are dropped
        flow("us-central2-b", "111", "United States", point(at(-1), 7), point(at(0), 100), point(at(1), 50), point(at(24), 9)),
        flow("us-central2-b", "111", "Canada", point(at(0), 3)),
    ], "nextPageToken": "p2"},
    # an instance deleted at 23:xx: its last hour has no `system_labels` (why the read groups by id), named by `uptime`
    {"timeSeries": [flow("us-central1-a", "222", None, point(at(23), 40), point(at(22), 0))]},
]
NAMES = [{"timeSeries": [named("111", "t1v-n-aaaa-w-0"), named("222", "iris-controller")]}]


class Reader:
    """A recorded `timeSeries.list`: each read of a metric answers the next of its `answers` (the last repeats)."""

    def __init__(self, answers: dict[str, list[list[dict]]]):
        self.answers, self.reads = answers, []

    def __call__(self, project: str, params: dict) -> list[dict]:
        metric = E.VM_FLOW if E.VM_FLOW in params["filter"] else E.UPTIME
        self.reads.append((project, metric, params["aggregation.groupByFields"], params["interval.startTime"], params["interval.endTime"]))
        n = sum(1 for r in self.reads if r[1] == metric) - 1
        got = self.answers[metric]
        return got[min(n, len(got) - 1)]


def test_project_rows_reads_by_instance_and_names_from_uptime():
    read = Reader({E.VM_FLOW: [FLOWS], E.UPTIME: [NAMES]})
    rows = E.project_rows(read, "proj", DAY, sleep=lambda s: None)
    assert sorted(rows, key=E._sort_key) == [
        {"hour": at(0), "project": "proj", "zone": "us-central2-b", "instance_id": "111", "host": "t1v-n-aaaa-w-0", "country": "Canada", "bytes": 3},
        {"hour": at(0), "project": "proj", "zone": "us-central2-b", "instance_id": "111", "host": "t1v-n-aaaa-w-0", "country": "United States", "bytes": 100},
        {"hour": at(1), "project": "proj", "zone": "us-central2-b", "instance_id": "111", "host": "t1v-n-aaaa-w-0", "country": "United States", "bytes": 50},
        {"hour": at(23), "project": "proj", "zone": "us-central1-a", "instance_id": "222", "host": "iris-controller", "country": None, "bytes": 40},
    ]
    assert read.reads == [
        ("proj", E.VM_FLOW, list(E.EGRESS_GROUP), "2026-12-05T00:00:00Z", "2026-12-06T00:00:00Z"),
        ("proj", E.UPTIME, list(E.UPTIME_GROUP), "2026-12-05T00:00:00Z", "2026-12-06T00:00:00Z"),
    ]


def test_a_short_read_is_read_again_then_refused():
    short = [{"timeSeries": [], "executionErrors": [{"code": 13, "message": "partial"}]}]
    sleeps: list[float] = []
    read = Reader({E.VM_FLOW: [short, FLOWS], E.UPTIME: [[{"timeSeries": [named("111", "t1v-n-aaaa-w-0")]}], NAMES]})
    rows = E.project_rows(read, "proj", DAY, sleep=sleeps.append)
    # vm_flow read twice (the first short), uptime twice (the first naming one of the two instances)
    assert ([r[1] for r in read.reads], sleeps, len(rows)) == ([E.VM_FLOW, E.VM_FLOW, E.UPTIME, E.UPTIME], [E.RETRY_S, E.RETRY_S], 4)
    with pytest.raises(E.ShortRead, match=r"^proj vm_flow: incomplete after 3 reads$"):
        E.project_rows(Reader({E.VM_FLOW: [short], E.UPTIME: [NAMES]}), "proj", DAY, sleep=lambda s: None)
    with pytest.raises(E.ShortRead, match=r"^proj 2026-12-05: 1 instance\(s\) with egress and no name \(e\.g\. 222\)$"):
        E.project_rows(Reader({E.VM_FLOW: [FLOWS], E.UPTIME: [[{"timeSeries": [named("111", "a")]}]]}), "proj", DAY, sleep=lambda s: None)


def test_an_instance_named_two_ways_raises():
    with pytest.raises(ValueError, match="^instance 111: named both a and b$"):
        E.instance_names([{"timeSeries": [named("111", "a"), named("111", "b")]}])


def test_hosts_day_writes_the_day_once_it_is_complete(tmp_path):
    read = Reader({E.VM_FLOW: [FLOWS], E.UPTIME: [NAMES]})
    early = at(24) + E.LAG - dt.timedelta(minutes=1)
    assert E.hosts_day(str(tmp_path), DAY, ["proj"], now=early, read=read) == {"day": "2026-12-05", "status": "incomplete"}
    assert read.reads == []
    out = E.hosts_day(str(tmp_path), DAY, ["proj"], now=at(24) + E.LAG, read=read)
    assert out == {"day": "2026-12-05", "status": "written", "rows": 4, "hosts": 2, "bytes": 193}
    t = pq.read_table(tmp_path / "hosts/2026-12-05.parquet")
    assert (t.schema, t.to_pylist()) == (E.hosts_schema(), [
        {"hour": at(0), "project": "proj", "zone": "us-central2-b", "instance_id": "111", "host": "t1v-n-aaaa-w-0", "country": "Canada", "bytes": 3},
        {"hour": at(0), "project": "proj", "zone": "us-central2-b", "instance_id": "111", "host": "t1v-n-aaaa-w-0", "country": "United States", "bytes": 100},
        {"hour": at(1), "project": "proj", "zone": "us-central2-b", "instance_id": "111", "host": "t1v-n-aaaa-w-0", "country": "United States", "bytes": 50},
        {"hour": at(23), "project": "proj", "zone": "us-central1-a", "instance_id": "222", "host": "iris-controller", "country": None, "bytes": 40},
    ])
    n = len(read.reads)
    assert E.hosts_day(str(tmp_path), DAY, ["proj"], skip_written=True, now=at(48), read=read) == {"day": "2026-12-05", "status": "exists"}
    assert len(read.reads) == n


def write(path: Path, rows: list[dict], schema: pa.Schema) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)


HOSTS = [
    # a TPU host with two tasks (a worker that restarted within the hour: two worker rows, one host)
    {"hour": at(0), "project": "proj", "zone": "z", "instance_id": "1", "host": "t1v-a-w-0", "country": "US", "bytes": 1000},
    # an Iris worker with no sampled task that hour
    {"hour": at(1), "project": "proj", "zone": "z", "instance_id": "1", "host": "t1v-a-w-0", "country": "US", "bytes": 10},
    # not a worker: the scheduler's controller
    {"hour": at(0), "project": "proj", "zone": "z", "instance_id": "2", "host": "iris-controller", "country": None, "bytes": 7},
]
WORKERS = pa.schema([("hour", pa.timestamp("us")), ("worker_id", pa.string()), ("tpu_name", pa.string()), ("gce_instance_name", pa.string()),
                     ("zone", pa.string()), ("address", pa.string()), ("device_variant", pa.string())])
TASKS = pa.schema([("hour", pa.timestamp("us")), ("task_id", pa.string()), ("owner", pa.string()), ("job", pa.string()),
                   ("attempt_id", pa.int64()), ("worker_id", pa.string()), ("n_samples", pa.int64())])
H0, H1 = dt.datetime(2026, 12, 5, 0), dt.datetime(2026, 12, 5, 1)


def jobs_tables(jobs: Path) -> None:
    w = lambda h, wid: {"hour": h, "worker_id": wid, "tpu_name": "t1v-a", "gce_instance_name": "t1v-a-w-0", "zone": "z", "address": "10.0.0.1:1", "device_variant": "v4-8"}
    write(jobs / "2026-12-05/workers.parquet", [w(H0, "wk-1"), w(H0, "wk-2"), w(H1, "wk-2")], WORKERS)
    t = lambda h, tid, owner, job, wid, n: {"hour": h, "task_id": tid, "owner": owner, "job": job, "attempt_id": 0, "worker_id": wid, "n_samples": n}
    write(jobs / "2026-12-05/tasks.parquet", [
        t(H0, "a", "Ada.L@example.edu", "/Ada.L@example.edu/train/train-r1", "wk-1", 30),
        t(H0, "b", "bob", "/bob/eval", "wk-2", 10),
        t(H1, "c", "bob", "/bob/eval", "wk-2", 0),  # no samples: no share
    ], TASKS)


def attributed(root: Path) -> list[dict]:
    return pq.read_table(root / "attributed/2026-12-05.parquet").to_pylist()


def test_attribute_splits_a_host_hour_between_its_tasks_and_conserves_bytes(tmp_path):
    root, jobs = tmp_path / "egress", tmp_path / "jobs"
    write(root / "hosts/2026-12-05.parquet", HOSTS, E.hosts_schema())
    # before the job tables land: every row `no-roster`
    out = E.attribute_day(str(root), str(jobs), DAY)
    assert out == {"day": "2026-12-05", "status": "written", "rows": 3, "bytes": 1017.0, "share": {"no-roster": 1.0}}
    assert [(r["host"], r["via"], r["bytes"]) for r in attributed(root)] == [
        ("iris-controller", "no-roster", 7.0), ("t1v-a-w-0", "no-roster", 1000.0), ("t1v-a-w-0", "no-roster", 10.0),
    ]
    assert E.attribute_day(str(root), str(jobs), DAY, skip_unchanged=True)["status"] == "unchanged"
    jobs_tables(jobs)
    out = E.attribute_day(str(root), str(jobs), DAY, skip_unchanged=True)  # the inputs changed: redone
    assert out == {"day": "2026-12-05", "status": "written", "rows": 4, "bytes": 1017.0,
                   "share": {"host": round(7 / 1017, 4), "task": round(1000 / 1017, 4), "worker": round(10 / 1017, 4)}}
    base = {"project": "proj", "zone": "z"}
    assert attributed(root) == [
        {"hour": at(0), **base, "instance_id": "2", "host": "iris-controller", "country": None, "node": None, "variant": None,
         "owner": None, "job": None, "via": "host", "bytes": 7.0},
        {"hour": at(0), **base, "instance_id": "1", "host": "t1v-a-w-0", "country": "US", "node": "t1v-a", "variant": "v4-8",
         "owner": "ada-l", "job": "train-r1", "via": "task", "bytes": 750.0},
        {"hour": at(0), **base, "instance_id": "1", "host": "t1v-a-w-0", "country": "US", "node": "t1v-a", "variant": "v4-8",
         "owner": "bob", "job": "eval", "via": "task", "bytes": 250.0},
        {"hour": at(1), **base, "instance_id": "1", "host": "t1v-a-w-0", "country": "US", "node": "t1v-a", "variant": "v4-8",
         "owner": None, "job": None, "via": "worker", "bytes": 10.0},
    ]
    md = pq.read_metadata(root / "attributed/2026-12-05.parquet").metadata
    assert json.loads(md[E.INPUTS_KEY.encode()]) == {
        "hosts/2026-12-05.parquet": (root / "hosts/2026-12-05.parquet").stat().st_size,
        "jobs/2026-12-05/tasks.parquet": (jobs / "2026-12-05/tasks.parquet").stat().st_size,
        "jobs/2026-12-05/workers.parquet": (jobs / "2026-12-05/workers.parquet").stat().st_size,
    }
    assert E.attribute_day(str(root), str(jobs), dt.date(2026, 12, 6)) == {"day": "2026-12-06", "status": "no-hosts"}
