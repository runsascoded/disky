"""`disky_cloud.iris_cluster` (specs/cw2.md §2.1, §2.5): an Iris head's own job, and what `reconcile` learns of it. A fake
`IrisClient` stands in for the cluster (no Iris job runs)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from disky_cloud.iris_cluster import cluster_of, head_job, lookup, lost_reason, region


def test_head_job():
    assert [head_job(e) for e in ({"IRIS_TASK_ID": "/disky/cw2-scan-2026-12-01t0600/0:0"},
                                   {"IRIS_TASK_ID": "/disky/parent/child/3:2"},
                                   {"IRIS_TASK_ID": "/disky/0"}, {"IRIS_TASK_ID": ""}, {})] == [
        "/disky/cw2-scan-2026-12-01t0600", "/disky/parent/child", None, None, None]


def test_region():
    assert (region("cw-us-east-02a"), cluster_of("iris:cw-us-east-02a"), cluster_of("us-east1"), cluster_of(None)) == (
        "iris:cw-us-east-02a", "cw-us-east-02a", None, None)


class NotFound(Exception):
    code = SimpleNamespace(name="NOT_FOUND")


class Iris:
    """`IrisClient.job_status` over a table of jobs: `(state, error, finished epoch seconds)`."""
    def __init__(self, jobs: dict[str, tuple[str, str, int | None]]):
        self.jobs, self.asked = jobs, []

    def job_status(self, name):
        self.asked.append(str(name))
        if str(name) not in self.jobs:
            raise NotFound(str(name))
        if self.jobs[str(name)] == "boom":
            raise RuntimeError("UNAVAILABLE")
        state, error, ended = self.jobs[str(name)]
        return SimpleNamespace(state=state, error_message=error,
                               finished_at=None if ended is None else SimpleNamespace(epoch_seconds=lambda: ended + 0.5))


IRIS = Iris({
    "/disky/run": ("running", "", None),
    "/disky/pend": ("pending", "", None),
    "/disky/ok": ("succeeded", "", 1000),
    "/disky/oom": ("failed", "Exit code 137: OOMKilled\n(task 0)", 2000),
    "/disky/node": ("worker_failed", "", 3000),
    "/disky/killed": ("killed", "Terminated by user", 4000),
})


@pytest.mark.parametrize("job, reason", [
    ("/disky/run", None),
    ("/disky/pend", None),
    ("/disky/ok", ("lost: Iris job SUCCEEDED, but the run never recorded its end", 1000)),
    ("/disky/oom", ("lost: Iris job FAILED: Exit code 137: OOMKilled (task 0)", 2000)),
    ("/disky/node", ("lost: Iris job WORKER_FAILED", 3000)),
    ("/disky/killed", ("cancelled", 4000)),
    ("/disky/gone", ("lost: Iris job not found", None)),
])
def test_lost_reason(job: str, reason):
    assert lost_reason(IRIS, job) == reason


def test_lost_reason_raises_what_isnt_an_answer():
    with pytest.raises(RuntimeError) as e:
        lost_reason(Iris({"/disky/x": "boom"}), "/disky/x")
    assert str(e.value) == "UNAVAILABLE"


def test_lookup_connects_once_per_cluster():
    connected: list[str] = []

    def connect(cluster: str) -> Iris:
        connected.append(cluster)
        return IRIS

    look = lookup(connect)
    assert [look("cw-a", "/disky/run"), look("cw-a", "/disky/ok"), look("cw-b", "/disky/killed")] == [
        None, ("lost: Iris job SUCCEEDED, but the run never recorded its end", 1000), ("cancelled", 4000)]
    assert connected == ["cw-a", "cw-b"]
