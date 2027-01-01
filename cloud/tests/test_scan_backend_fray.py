"""`disky_cloud.scan_backend_fray` (specs/orchestrator-abstraction.md §4): the scan's DAG scheduled over a fray `Client`.
A fake client scripts each job's statuses; `test_local_client` runs real subprocesses through fray's `LocalClient`
where fray is installed."""
from __future__ import annotations

import datetime as dt
import json
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from disky_cloud.scan_backend import Run
from disky_cloud.scan_backend_fray import FrayBackend, job_name, machine_shape, task_script
from disky_cloud.scan_dag import build
from disky_cloud.scan_head import params, session_id
from disky_cloud.scan_profile import Disk, Machine, parse

SCAN = "2026-11-21T1200"


class Handle:
    def __init__(self, job_id: str, statuses: list[str]):
        self.job_id, self.statuses, self.terminated = job_id, statuses, False

    def status(self) -> str:
        if self.terminated:
            return "stopped"
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

    def terminate(self) -> None:
        self.terminated = True

    def logs(self, max_lines: int = 0) -> tuple[str, ...]:
        return (f"{self.job_id}: log line",)


class Client:
    """Each job's statuses by job name suffix (the node and tag): `succeeded` after one poll unless scripted."""
    def __init__(self, script: dict[str, list[str]] | None = None, on_submit=None):
        self.script, self.on_submit, self.submitted, self.handles = script or {}, on_submit, [], {}

    def submit(self, req) -> Handle:
        self.submitted.append(req)
        key = next((k for k in self.script if k in req.name), None)
        h = self.handles[req.name] = Handle(req.name, list(self.script.get(key, ["succeeded"])))
        if self.on_submit:
            self.on_submit(req)
        return h


def request(name, script, cpu, ram, disk, image, retries, secrets=None):
    return SimpleNamespace(name=name, script=script, cpu=cpu, ram=ram, disk=disk, image=image, retries=retries,
                           secrets=secrets)


def profile(tmp_path: Path, **kw):
    return parse({"deployment": "fix", "executor": {"kind": "local"}, "work": str(tmp_path / "work"),
                  "data": str(tmp_path / "data"), "layout": {"layer2": "l2/{scan}/", "snapshots": ""},
                  "sources": ["s3://a", {"uri": "s3://b", "machine": "n2-highmem-4", "disk": {"request": 200}}],
                  "skip": ["static-names", "digest", "interval-store", "warm-cache", "probe"],
                  "options": {"list": {"import": True}}, "env": {"SITE_URL": "https://x"}, **kw})


def mkrun(tmp_path: Path, prof=None, **kw) -> Run:
    prof = prof or profile(tmp_path)
    env = {"DISKY_LABELS": "app=disky,deployment=fix"}
    return Run(prof, json.dumps({"deployment": "fix"}), build(prof), SCAN, "G1", "1", "run-1",
               session_id("fix", SCAN), tmp_path / "launch", env, dt.datetime(2026, 11, 21, 12, tzinfo=dt.timezone.utc), **kw)


def go(backend: FrayBackend, run: Run) -> int:
    backend.prepare(run)
    backend.start(run)
    rc = None
    while rc is None:
        rc = backend.wait(5)
    return rc


def submitted(client: Client) -> list[str]:
    return [r.name.removeprefix(f"disky-fix-{SCAN.lower()}-") for r in client.submitted]


def test_runs_the_dag_in_waves(tmp_path):
    client = Client()
    b = FrayBackend(client, request, poll=0)
    run = mkrun(tmp_path)
    assert go(b, run) == 0
    assert submitted(client) == ["list_source-s3-a", "list_source-s3-b", "index", "index_rows", "publish_r2", "post", "over_time"]
    assert [(r.cpu, r.ram, r.disk, r.retries) for r in client.submitted[:3]] == [
        (1.0, "4g", "64g", 1), (4.0, "32g", "200g", 1), (1.0, "4g", "64g", 0)]
    markers = sorted(p.relative_to(tmp_path / "work").as_posix() for p in (tmp_path / "work").rglob("*.done"))
    assert markers == sorted(f"fray/{run.session}/{n}.done" for n in (
        "list_source/s3%3A%2F%2Fa", "list_source/s3%3A%2F%2Fb", "index/_", "index_rows/_", "publish_r2/_", "post/_", "over_time/_"))
    assert json.loads(b.dag_file(run).read_text()) == json.loads(run.dag.graph().to_json())


def test_a_failure_lets_running_tasks_finish_and_starts_nothing(tmp_path):
    """s3://a's listing fails while s3://b's is still running: b finishes (its marker kept for a resume), index never
    starts; the error names the first failed task."""
    client = Client({"list_source-s3-a": ["failed"], "list_source-s3-b": ["running", "running", "succeeded"]})
    b = FrayBackend(client, request, poll=0)
    run = mkrun(tmp_path)
    assert go(b, run) == 1
    assert submitted(client) == ["list_source-s3-a", "list_source-s3-b"]
    assert [(t.label, t.state) for t in b.tasks[:3]] == [
        ("list_source (s3://a)", "failed"), ("list_source (s3://b)", "succeeded"), ("index", "waiting")]
    assert b.error(run, 1) == f"fray exit 1: list_source (s3://a) failed (session {run.session})"

    # the resume (same session) runs only what didn't finish, and says which tasks it found done
    client2 = Client()
    b2 = FrayBackend(client2, request, poll=0)
    assert go(b2, run) == 0
    assert submitted(client2) == ["list_source-s3-a", "index", "index_rows", "publish_r2", "post", "over_time"]
    assert json.loads(b2.dag_file(run).read_text())["cached_tasks"] == ["list_source (s3://b)"]
    # `fresh`: every task again
    client3 = Client()
    assert go(FrayBackend(client3, request, poll=0), mkrun(tmp_path, fresh=True)) == 0
    assert len(client3.submitted) == 7


def test_interrupt_terminates_the_running_tasks(tmp_path):
    client = Client({"list_source-s3-": ["running"]})
    b = FrayBackend(client, request, poll=0)
    run = mkrun(tmp_path)
    b.prepare(run)
    b.start(run)
    while [t.state for t in b.tasks[:2]] != ["running", "running"]:
        assert b.wait(0.01) is None
    b.interrupt()
    rc = None
    while rc is None:
        rc = b.wait(5)
    assert (rc, [t.state for t in b.tasks[:3]], [h.terminated for h in client.handles.values()]) == (
        1, ["stopped", "stopped", "waiting"], [True, True])
    assert submitted(client) == ["list_source-s3-a", "list_source-s3-b"]


def test_task_script(tmp_path):
    """A task's env, then each call through `secrets exec` with its bindings: a source's own for its list call."""
    from disky_cloud.scan_steps import profile_env_value

    prof = profile(tmp_path, sources=[{"uri": "s3://a", "secrets": {"AWS_ACCESS_KEY_ID": "a-key"}}, "s3://b"],
                   secrets={"AWS_ACCESS_KEY_ID": "base-key"})
    run = mkrun(tmp_path, prof)
    p = params(prof, run.profile_json, SCAN, "G1", "1", "run-1", run.session, run.env, dag=run.dag)
    node = run.dag["list_source"]
    lines = task_script(run, node, node.tasks[0], p, "e2-standard-4").splitlines()
    env = [("SNAP_ID", SCAN), ("SCAN_ID", SCAN), ("GEN", "G1"), ("DT_JOB_START", "1"), ("NF_PROCESS", "list_source"),
           ("NF_TAG", "s3://a"), ("NF_MACHINE", "e2-standard-4"), ("SITE_URL", "https://x"),
           ("DISKY_LABELS", "app=disky,deployment=fix"), ("DT_RUN_ID", "run-1"),
           ("DT_SCAN_PROFILE_JSON", profile_env_value(run.profile_json))]
    assert [lines[0], *map(shlex.split, lines[1:])] == [
        "set -e",
        *[["export", f"{k}={v}"] for k, v in env],
        ["dt-cloud", "secrets", "exec", "-s", "AWS_ACCESS_KEY_ID=base-key", "--", "dt-cloud", "scan", "step", "bucket-check"],
        ["dt-cloud", "secrets", "exec", "-s", "AWS_ACCESS_KEY_ID=a-key", "--", "dt-cloud", "scan", "step", "list", "s3://a"],
    ]


@pytest.mark.parametrize("m, shape", [
    (Machine("n2-standard-8"), (8.0, "32g")),
    (Machine("n2-highmem-16"), (16.0, "128g")),
    (Machine("e2-medium"), (2.0, "4g")),
    (Machine("n2-standard-8", cpus=6, memory="20 GB"), (6.0, "20g")),
    (Machine(cpus=2), (2.0, "4g")),
    (Machine(disk=Disk(100)), (1.0, "4g")),
])
def test_machine_shape(m: Machine, shape: tuple[float, str]):
    assert machine_shape(m) == shape


@pytest.mark.parametrize("ram, size", [("32g", "32GB"), ("4g", "4GB"), ("512mi", "512MiB"), ("1.5t", "1.5TB")])
def test_mem_size(ram: str, size: str):
    from disky_cloud.scan_backend_fray import mem_size

    assert mem_size(ram) == size


def test_machine_shape_unknown():
    with pytest.raises(ValueError) as e:
        machine_shape(Machine("a3-megagpu-8g"))
    assert str(e.value) == "machine type 'a3-megagpu-8g': no vCPU / memory shape known (set the label's `cpus` and `memory`)"


def test_job_name(tmp_path):
    run = mkrun(tmp_path, profile(tmp_path, store="meta"))
    node = run.dag["list_source"]
    assert [job_name(run, node, t) for t in node.tasks] == [
        f"disky-fix-meta-{SCAN.lower()}-list_source-s3-a", f"disky-fix-meta-{SCAN.lower()}-list_source-s3-b"]


def test_local_client(tmp_path, monkeypatch):
    """fray's own `LocalClient`, each task a real `bash -c` (every step faked: `DT_SCAN_STEP_FAKE`)."""
    local = pytest.importorskip("fray.local_backend")
    import os
    import sys

    marks = tmp_path / "marks"
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "dt-cloud").write_text(f"#!/bin/sh\nexec {sys.executable} -m disky_cloud.cli \"$@\"\n")
    (shim / "dt-cloud").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("DT_SCAN_STEP_FAKE", str(marks))
    client = local.LocalClient()
    b = FrayBackend(client, poll=0.2)
    assert go(b, mkrun(tmp_path)) == 0
    assert sorted(marks.read_text().splitlines()) == sorted(
        ["bucket-check", "list s3://a", "list s3://b", "index", "index-rows", "publish-r2", "index-sync", "over-time", "index-gc"])


# ── on Iris (`executor.kind: iris`, specs/cw2.md §2.3): each task's job carries exactly its own secrets ──

def iris_profile(tmp_path: Path, **kw):
    """Every call binds the profile's Slack token; s3://a's list also its own key, publish-r2 also its R2 key. Work and
    data in an in-memory store (an `iris` profile's are URLs)."""
    return profile(tmp_path, **{
        "executor": {"kind": "iris", "cluster": "cw-x", "image": "img@sha256:1"},
        "work": f"memory://{tmp_path.name}/work", "data": f"memory://{tmp_path.name}/data",
        "sources": [{"uri": "s3://a", "secrets": {"AWS_ACCESS_KEY_ID": "a-key"}},
                    {"uri": "s3://b", "machine": "n2-highmem-4", "disk": {"request": 200}}],
        "secrets": {"SLACK_BOT_TOKEN": "slack"},
        "options": {"list": {"import": True}, "publish-r2": {"secrets": {"R2_KEY": "r2-key"}}}, **kw})


def bundle(tmp_path: Path, **secrets: str) -> dict[str, str]:
    """The head's own Iris secret bundle, as files (`$RIGGING_SECRETS_DIR`); its env for the run."""
    d = tmp_path / "head-secrets"
    d.mkdir()
    for k, v in secrets.items():
        (d / k.replace("_", "-")).write_text(f"{v}\n")
    return {"DISKY_LABELS": "app=disky,deployment=fix", "RIGGING_SECRETS_DIR": str(d)}


def iris_run(tmp_path: Path, env: dict[str, str]) -> Run:
    run = mkrun(tmp_path, iris_profile(tmp_path))
    run.env.clear()
    run.env.update(env)
    return run


def test_iris_hands_each_task_exactly_its_secrets(tmp_path):
    client = Client()
    b = FrayBackend(client, request, poll=0, secret_files=True)
    run = iris_run(tmp_path, bundle(tmp_path, slack="S", a_key="A", r2_key="R", unused="U"))
    assert go(b, run) == 0
    assert [(n, r.secrets) for n, r in zip(submitted(client), client.submitted)] == [
        ("list_source-s3-a", {"slack": "S", "a-key": "A"}),
        ("list_source-s3-b", {"slack": "S"}),
        ("index", {"slack": "S"}),
        ("index_rows", {"slack": "S"}),
        ("publish_r2", {"slack": "S", "r2-key": "R"}),
        ("post", {"slack": "S"}),
        ("over_time", {"slack": "S"}),
    ]
    def size(script: str) -> tuple[str, str]:
        env = dict(shlex.split(line)[1].split("=", 1) for line in script.splitlines() if line.startswith("export "))
        return env["DT_NPROC"], env["DT_MEM"]

    # each task's own request as its budget (the default 1 vCPU / 4g; s3://b's n2-highmem-4)
    assert [size(r.script) for r in client.submitted[:2]] == [("1", "4GB"), ("4", "32GB")]
    script = client.submitted[0].script.splitlines()
    assert [shlex.split(line) for line in script if line.startswith("dt-cloud")] == [
        ["dt-cloud", "secrets", "exec", "-f", "-s", "SLACK_BOT_TOKEN=slack", "--", "dt-cloud", "scan", "step", "bucket-check"],
        ["dt-cloud", "secrets", "exec", "-f", "-s", "SLACK_BOT_TOKEN=slack", "-s", "AWS_ACCESS_KEY_ID=a-key", "--",
         "dt-cloud", "scan", "step", "list", "s3://a"],
    ]


def test_iris_a_secret_missing_from_the_head_submits_nothing(tmp_path):
    client = Client()
    b = FrayBackend(client, request, poll=0, secret_files=True)
    env = bundle(tmp_path, slack="S")
    run = iris_run(tmp_path, env)
    assert (go(b, run), client.submitted) == (1, [])
    assert b.error(run, 1) == (f"fray exit 1: LookupError: not in the head's secret bundle ({env['RIGGING_SECRETS_DIR']}): "
                               f"a-key, r2-key (session {run.session})")


def test_connects_when_the_run_starts_and_closes_when_it_finishes(tmp_path):
    from contextlib import ExitStack

    client, events = Client(), []

    def connect():
        events.append("connect")
        stack = ExitStack()
        stack.callback(events.append, "close")
        return client, stack

    b = FrayBackend(request=request, poll=0, connect=connect)
    run = mkrun(tmp_path)
    b.prepare(run)
    assert events == []  # a dry run stops at `prepare`: no cluster
    b.start(run)
    while (rc := b.wait(5)) is None:
        pass
    b.finish(run, rc, None)
    assert (rc, events, len(client.submitted)) == (0, ["connect", "close"], 7)


def test_fray_request_on_iris():
    """An Iris task's job: its bundle, isolated (nothing of the head's inherited), the image as is (no setup)."""
    pytest.importorskip("fray.types")
    from rigging.secrets import SecretBehavior

    from disky_cloud.scan_backend_fray import fray_request

    req = fray_request("disky-x", "set -e\n", 2.0, "8g", "100g", "img@sha256:1", 1, {"slack": "S"})
    env = req.environment
    assert (req.name, req.entrypoint.binary_entrypoint.command, list(req.entrypoint.binary_entrypoint.args),
            req.resources.cpu, req.resources.ram, req.resources.disk, req.resources.image, req.max_retries_failure,
            env.docker_image, env.secrets, env.secret_behavior, list(env.setup_scripts)) == (
        "disky-x", "bash", ["-c", "set -e\n"], 2.0, "8g", "100g", "img@sha256:1", 1,
        "img@sha256:1", {"slack": "S"}, SecretBehavior.ISOLATE, [])
    assert fray_request("disky-x", "", 1.0, "4g", "64g", None, 0).environment is None


def test_backend_for_iris(tmp_path):
    from disky_cloud import iris_cluster
    from disky_cloud.scan_head import backend_for

    b = backend_for(iris_profile(tmp_path, executor={"kind": "iris", "cluster": "cw-x", "image": "i", "user": "disky"},
                                 queue_size=7), tmp_path / "nf")
    assert (type(b), b.client, b.secret_files, b.limit, b.connect.func, b.connect.args) == (
        FrayBackend, None, True, 7, iris_cluster.client, ("cw-x", None, "disky"))


def test_iris_head_records_its_job(tmp_path):
    """A head in an Iris task: its run id names the engine, and the run record its Iris job, where `reconcile` looks."""
    from disky_cloud.scan_head import local_run_id, start_args

    prof = iris_profile(tmp_path)
    rid = local_run_id(prof, SCAN)
    assert rid == f"fix-iris-{SCAN.lower()}"
    assert start_args(prof, "G1", SCAN, rid, batch=False, env={"IRIS_TASK_ID": "/disky/fix-scan/0:1"}) == [
        "-r", rid, "-j", "/disky/fix-scan", "-R", "iris:cw-x", "-g", "G1", SCAN]
    assert start_args(prof, "G1", SCAN, rid, batch=False, env={}) == ["-r", rid, "-g", "G1", SCAN]


class BundleClient:
    """fray's `LocalClient`, delivering each job's `EnvironmentConfig.secrets` as Iris does: files in a dir of the job's
    own (`$RIGGING_SECRETS_DIR`, which Iris's mount path stands in for)."""
    def __init__(self, local, root: Path):
        self.local, self.root, self.n = local, root, 0

    def submit(self, req):
        from dataclasses import replace

        from fray.types import Entrypoint

        self.n += 1
        d = self.root / f"job{self.n}"
        d.mkdir(parents=True)
        for k, v in req.environment.secrets.items():
            (d / k).write_text(f"{v}\n")
        script = f"export RIGGING_SECRETS_DIR={shlex.quote(str(d))}\n{req.entrypoint.binary_entrypoint.args[1]}"
        return self.local.submit(replace(req, entrypoint=Entrypoint.from_binary("bash", ["-c", script])))


def test_local_client_iris(tmp_path, monkeypatch):
    """The Iris path through fray's real `LocalClient`: `secrets exec -f` (the real CLI) sets each call's bindings from
    its job's own bundle, over a value the job inherited; every step is a shim recording what it saw."""
    local = pytest.importorskip("fray.local_backend")
    import os
    import sys

    seen = tmp_path / "seen"
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "dt-cloud").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = scan ] && [ "$2" = step ]; then\n'
        f'  echo "$3${{4:+ $4}}|$AWS_ACCESS_KEY_ID|$SLACK_BOT_TOKEN|${{R2_KEY-}}" >> {shlex.quote(str(seen))}; exit 0\n'
        "fi\n"
        f'exec {sys.executable} -m disky_cloud.cli "$@"\n')
    (shim / "dt-cloud").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "inherited")
    monkeypatch.delenv("R2_KEY", raising=False)
    b = FrayBackend(BundleClient(local.LocalClient(), tmp_path / "jobs"), poll=0.2, secret_files=True)
    assert go(b, iris_run(tmp_path, bundle(tmp_path, slack="S", a_key="A", r2_key="R"))) == 0
    assert sorted(seen.read_text().splitlines()) == sorted([
        "bucket-check|inherited|S|", "list s3://a|A|S|", "list s3://b|inherited|S|",
        "index|inherited|S|", "index-rows|inherited|S|", "publish-r2|inherited|S|R", "index-sync|inherited|S|",
        "over-time|inherited|S|", "index-gc|inherited|S|"])
