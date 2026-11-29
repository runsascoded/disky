"""A scan on Marin's Iris (specs/cw2.md §2.1, §2.5): the fray client a head submits its DAG's tasks through, the head's
own Iris job as its run record names it, and what `scan-run reconcile` learns of that job when the head dies without
recording its end. `iris` and `fray` are imported where used: only an `executor.kind: iris` profile needs them (the
`fray` extra).

- **The client** (`client`): inside an Iris task (the head as an Iris job, the intended shape) the task's own client:
  each task's job is a child of the head's (`/<user>/<head>/<task>`), the cluster trusts it as in-cluster, and it
  presents the task's controller-minted token as the job's owner, so the principal is whoever submitted the head. Off
  the cluster (an operator through a port-forward or tunnel, or a trigger) a client for `cluster`'s controller:
  `controller` when given, else Iris's own config for `cluster` (`~/.config/marin/clusters`, the bundled configs),
  with rigging's credentials for it (`$MARIN_CLUSTER_TOKEN`: `cw-us-east-02a` is IP-locked to Marin's egress and an
  off-cluster request must present a bearer), its top-level jobs under `user` (`IRIS_USER`, else the OS user).
- **The run record**: a head in an Iris task records its job (`IRIS_TASK_ID` less its task index and attempt) as the
  run's `job_name`, and `iris:<cluster>` as its `region`, where `reconcile` finds it (`lost_reason`)."""
from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from contextlib import ExitStack

#: A run's `region` when its head is an Iris job: `iris:<cluster>`.
REGION_PREFIX = "iris:"


def region(cluster: str) -> str:
    return f"{REGION_PREFIX}{cluster}"


def cluster_of(region: str | None) -> str | None:
    """The cluster a run's `region` names, when its head was an Iris job; else None (a Batch region, or none)."""
    return region.removeprefix(REGION_PREFIX) if region and region.startswith(REGION_PREFIX) else None


def head_job(env: Mapping[str, str]) -> str | None:
    """This process's Iris job (`/<user>/<job>`) when it runs in an Iris task: `IRIS_TASK_ID` (`/<user>/<job>/<index>:
    <attempt>`) less its index and attempt; else None."""
    task = (env.get("IRIS_TASK_ID") or "").strip()
    if not task:
        return None
    job = task.rsplit(":", 1)[0].rsplit("/", 1)[0]
    return job if job.count("/") >= 2 else None


def client(cluster: str, controller: str | None = None, user: str | None = None) -> tuple[object, ExitStack]:
    """A fray client for `cluster` (module docstring), and what to close when the head is done with it (an off-cluster
    client's tunnel)."""
    from fray.iris_backend import FrayIrisClient
    from iris.client.client import get_iris_ctx

    resources = ExitStack()
    ctx = get_iris_ctx()
    if ctx is not None and ctx.client is not None:
        return FrayIrisClient.from_iris_client(ctx.client), resources
    from iris.cli.connect import connect_controller
    from iris.client.client import IrisClient

    if user:
        os.environ["IRIS_USER"] = user
    endpoint = resources.enter_context(connect_controller(cluster_name=cluster, controller_url=controller))
    iris = resources.enter_context(IrisClient.remote(endpoint.url, workspace=None, credentials=endpoint.credentials))
    return FrayIrisClient.from_iris_client(iris), resources


def _state(s: object) -> str:
    return str(getattr(s, "value", s)).lower()


#: An Iris job's states, as `reconcile` reads them: still going, or ended (and how).
LIVE = ("unspecified", "pending", "building", "running")
FAILED = ("failed", "worker_failed", "unschedulable")


def lost_reason(iris: object, job: str) -> tuple[str, int | None] | None:
    """Why a `running` row's run is over, and when it ended, from its head's Iris job (`iris`: an `IrisClient`, its
    `job_status`); None while the job is still live. Shaped as `scan_runs.lost_reason`'s for a Batch job: a killed job
    is `cancelled`, one that's gone `lost: Iris job not found`."""
    from .scan_runs import CANCELLED, clip_error

    try:
        from iris.cluster.types import JobName

        name: object = JobName.from_wire(job)
    except ModuleNotFoundError:
        name = job
    try:
        st = iris.job_status(name)
    except Exception as e:  # noqa: BLE001 — NOT_FOUND is an answer; anything else the caller logs
        if getattr(getattr(e, "code", None), "name", getattr(e, "code", None)) == "NOT_FOUND":
            return "lost: Iris job not found", None
        raise
    state = _state(st.state)
    if state in LIVE:
        return None
    ended = int(st.finished_at.epoch_seconds()) if st.finished_at is not None else None
    if state == "killed":
        return CANCELLED, ended
    what = f"Iris job {state.upper()}" + (", but the run never recorded its end" if state == "succeeded" else "")
    detail = " ".join((st.error_message or "").split())
    return clip_error(f"lost: {what}" + (f": {detail}" if detail else "")), ended


def lookup(connect: Callable[[str], object] | None = None) -> Callable[[str, str], tuple[str, int | None] | None]:
    """`reconcile`'s Iris lookup, `(cluster, job) → lost_reason`: one client per cluster for the pass (`connect`,
    default `client`'s, unwrapped from fray's)."""
    clients: dict[str, object] = {}

    def connect_default(cluster: str) -> object:
        fray, _ = client(cluster)
        return fray._iris  # noqa: SLF001 — fray's wrapper holds the IrisClient; its `job_status` is what's wanted

    def look(cluster: str, job: str) -> tuple[str, int | None] | None:
        if cluster not in clients:
            clients[cluster] = (connect or connect_default)(cluster)
        return lost_reason(clients[cluster], job)

    return look
