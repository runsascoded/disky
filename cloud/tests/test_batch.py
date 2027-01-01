import json
from pathlib import Path

import pytest

from disky_cloud.batch import fleet_buckets, listing_dir, listing_job_spec, listing_regions


@pytest.fixture(autouse=True)
def _job_env(monkeypatch):
    monkeypatch.setenv("JOB_SA", "job@my-project.iam.gserviceaccount.com")
    monkeypatch.setenv("JOB_IMAGE", "registry.example/job:latest")


def script(date: str, buckets: str, weights_dirs: str = "", weights_cases: str = "") -> str:
    """The task script `listing_job_spec` writes, with the data bucket `my-data`."""
    return (
        "#!/usr/bin/env bash\n"
        "set -euxo pipefail\n"
        f"BUCKETS=({buckets})\n"
        "b=${BUCKETS[$BATCH_TASK_INDEX]}\n"
        "W=()\n"
        f"for d in $(ls -d /gcs/my-data/listing/*/$b{weights_dirs} 2>/dev/null | sort -r); do\n"
        f'  case "$d" in */listing/{date}/$b) continue;;{weights_cases} esac\n'
        '  if [ -f "$d/_SUCCESS.json" ]; then W=(-W "$d/*.parquet"); break; fi\n'
        "done\n"
        "if [ ${#W[@]} -eq 0 ]; then\n"
        "  sii=$(ls \"/gcs/$b/inventory-reports/\" 2>/dev/null | grep -oE '[0-9]{4}-[0-9]{2}-[0-9]{2}' | sort -ru | head -1)\n"
        '  [ -n "$sii" ] && W=(-W "/gcs/$b/inventory-reports/*_${sii}T*_*.parquet")\n'
        "fi\n"
        f'disk-tree bulk-list "gcs://$b" -o "gs://my-data/listing/{date}/$b" -P 4 -w 3 -x reuse "${{W[@]}}"\n'
    )


def test_listing_dir():
    assert listing_dir("my-data", "2026-07-30", "b1") == "my-data/listing/2026-07-30/b1"


def test_listing_job_spec_task_per_bucket():
    spec = listing_job_spec("2026-07-30", ["b1", "b2"], procs=4, threads=3)
    tg = spec["taskGroups"][0]
    assert (tg["taskCount"], tg["parallelism"]) == (2, 2)
    container = tg["taskSpec"]["runnables"][0]["container"]
    assert (container["entrypoint"], container["imageUri"]) == ("/bin/bash", "registry.example/job:latest")
    # The data bucket read-write; the job's own buckets (each task reads only
    # its `/gcs/$b`) read-only.
    assert container["volumes"] == [
        "/mnt/disks/gcs/my-data:/gcs/my-data:rw",
        "/mnt/disks/gcs/b1:/gcs/b1:ro",
        "/mnt/disks/gcs/b2:/gcs/b2:ro",
    ]
    assert container["commands"] == ["-c", script("2026-07-30", "b1 b2")]
    assert tg["taskSpec"]["volumes"] == [
        {"gcs": {"remotePath": b}, "mountPath": f"/mnt/disks/gcs/{b}", "mountOptions": ["--implicit-dirs"]}
        for b in ["my-data", "b1", "b2"]
    ]
    # cpuMilli/memoryMib derive from the machine (32 vCPU → 30 requested, 2 for
    # the agent), never a constant that could exceed the node.
    assert tg["taskSpec"]["computeResource"] == {"cpuMilli": 30000, "memoryMib": 48000}
    alloc = spec["allocationPolicy"]
    assert alloc["instances"][0]["policy"] == {"machineType": "n2-standard-32", "bootDisk": {"type": "pd-balanced", "sizeGb": "50"}}
    assert (alloc["serviceAccount"], alloc["location"]) == ({"email": "job@my-project.iam.gserviceaccount.com"}, {"allowedLocations": ["regions/my-region"]})


def test_legacy_weights_dirs_are_scanned_for_their_bucket_only():
    spec = listing_job_spec("2026-07-30", ["b1", "b2"], procs=4, threads=3, legacy={"b2": "old-listing"})
    assert spec["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1] == script(
        "2026-07-30", "b1 b2",
        weights_dirs=" /gcs/my-data/old-listing/*",
        weights_cases=' */old-listing/*) [ "$b" = b2 ] || continue;;',
    )


def test_listing_job_spec_compute_resource_fits_machine():
    # Regression: a hardcoded cpuMilli that exceeds the machine's vCPUs is a hard
    # 400 from Batch. The request must scale with `machine` and stay under its cap.
    for machine, vcpus in [("n2-standard-16", 16), ("n2-standard-32", 32), ("n2-standard-8", 8)]:
        cr = listing_job_spec("2026-07-30", ["b1"], machine=machine)["taskGroups"][0]["taskSpec"]["computeResource"]
        assert cr == {"cpuMilli": (vcpus - 2) * 1000, "memoryMib": vcpus * 1500}
        assert cr["cpuMilli"] <= vcpus * 1000


def test_fleet_and_regions_from_the_env(monkeypatch):
    monkeypatch.setenv("FLEET_BUCKETS", "b1 b2  b3")
    monkeypatch.setenv("LISTING_REGIONS", '{"b3": "europe-west4"}')
    assert (fleet_buckets(), listing_regions()) == (["b1", "b2", "b3"], {"b3": "europe-west4"})
    monkeypatch.delenv("LISTING_REGIONS")
    assert listing_regions() == {}


def test_unset_job_config_is_an_error_naming_it(monkeypatch):
    monkeypatch.delenv("FLEET_BUCKETS", raising=False)
    with pytest.raises(SystemExit) as e:
        fleet_buckets()
    assert str(e.value) == "FLEET_BUCKETS is unset: export the buckets to list (or pass -b per bucket)"
    for var, what in [("JOB_SA", "the service account the listing job runs as"), ("JOB_IMAGE", "the listing job's container image")]:
        monkeypatch.delenv(var)
        with pytest.raises(SystemExit) as e:
            listing_job_spec("2026-07-30", ["b1"])
        assert str(e.value) == f"{var} is unset: export {what}"
        monkeypatch.setenv(var, "x")


def test_live_labelled():
    from disky_cloud.batch import live_labelled

    def job(name: str, state: str, **labels: str) -> dict:
        return {"name": f"projects/p/locations/r/jobs/{name}", "status": {"state": state}, "labels": labels}

    jobs = [
        job("a", "SCHEDULED", **{"nf-session": "s1", "deployment": "cw-s3"}),
        job("b", "RUNNING", **{"nf-session": "s1"}),
        job("c", "SUCCEEDED", **{"nf-session": "s1"}),
        job("d", "DELETION_IN_PROGRESS", **{"nf-session": "s1"}),
        job("e", "QUEUED", **{"nf-session": "s2"}),
        job("f", "QUEUED"),
    ]
    assert live_labelled(jobs, {"nf-session": "s1"}) == ["a", "b"]
    assert live_labelled(jobs, {"nf-session": "s1", "deployment": "cw-s3"}) == ["a"]
    assert live_labelled(jobs, {"nf-session": "s3"}) == []


# ── a job nothing waits on alerts through its own Batch events (`unalerted`) ──

TOPIC = [{"pubsubTopic": "projects/p/topics/d-scan-events", "message": {"type": "JOB_STATE_CHANGED"}}]
NOTIFIED = "Batch notifications (JOB_STATE_CHANGED to the events topic)"
LABELLED = "an `events` label (`alert` or `catch-up`)"


def detached(component: str = "vm-pack", events: str | None = "alert", notifications: list | None = TOPIC) -> dict:
    labels = {"app": "disky", "deployment": "d", "component": component, **({"events": events} if events else {})}
    return {"labels": labels, "allocationPolicy": {"labels": labels}, **({"notifications": notifications} if notifications is not None else {})}


#: The cases infra's twin (`infra/gcp/gcp_jobs.py` `unalerted`, which a cron's body is checked by) asserts too
#: (`infra/tests/test_cron_alerts.py`): a change to either function fails one of the suites.
UNALERTED_CASES = json.loads((Path(__file__).resolve().parents[2] / "infra" / "tests" / "unalerted_cases.json").read_text())


@pytest.mark.parametrize("case", UNALERTED_CASES, ids=[c["name"] for c in UNALERTED_CASES])
def test_unalerted_names_what_a_detached_jobs_failure_lacks(case):
    """A scan head needs only the notifications (`batch_events.scan_ended` records its end); any other job also an
    `events` label `batch_events` alerts on."""
    from disky_cloud.batch import unalerted

    assert unalerted(case["spec"]) == case["why"]


class Posted:
    """`batch.session()` taking each POST (Batch's answer: the job named as asked)."""

    def __init__(self):
        self.posts: list[str] = []

    def __call__(self):
        return self

    def post(self, url, json, params):
        self.posts.append(params["job_id"])
        return self

    def raise_for_status(self):
        pass

    def json(self):
        return {"name": f"projects/p/locations/us-east1/jobs/{self.posts[-1]}"}


REFUSAL = ("Batch job {}: detached, and its failure would alert no one: it lacks {}. Pass waited (`dt-cloud batch submit -w`) when "
           "a caller or a person waits on its end; else give it Batch notifications to the deployment's events topic and an "
           "`events: alert` label (`batch_events.catch_all` alerts on its failure)")


def test_a_detached_job_that_alerts_no_one_is_refused_before_the_network(monkeypatch):
    """The guard: a job nothing waits on goes out only if its failure reaches someone (cw's search coordinator failed seven
    times unseen, 2026-12-05); one a caller waits on, one that alerts, and a scan head with its notifications go out."""
    from disky_cloud import batch

    net = Posted()
    monkeypatch.setattr(batch, "session", net)
    refused = {}
    for spec, jid in ((detached(events=None), "silent"), (detached(notifications=None), "unnotified"),
                      (detached("scan", events=None, notifications=None), "silent-head")):
        with pytest.raises(batch.Unalerted) as e:
            batch.submit_job(spec, jid, "us-east1", "p", waited=False)
        refused[jid] = str(e.value)
    assert (refused, net.posts) == ({
        "silent": REFUSAL.format("silent", LABELLED),
        "unnotified": REFUSAL.format("unnotified", NOTIFIED),
        "silent-head": REFUSAL.format("silent-head", NOTIFIED),
    }, [])
    names = [batch.submit_job(spec, jid, "us-east1", "p", waited=waited) for spec, jid, waited in (
        (detached(events=None, notifications=None), "watched", True),
        (detached(), "alerting", False),
        (detached("scan", events=None), "head", False),
    )]
    assert (names, net.posts) == (["watched", "alerting", "head"],) * 2


def test_the_shells_submit_refuses_a_silent_detached_job_unless_w(monkeypatch, tmp_path):
    """`dt-cloud batch submit`: detached by default, so a spec without Batch events is refused (exit 1) unless `-w`."""
    import json

    from click.testing import CliRunner

    from disky_cloud import batch
    from disky_cloud.cli import main

    net = Posted()
    monkeypatch.setattr(batch, "session", net)
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"taskGroups": [{"taskSpec": {}}], "allocationPolicy": {}}))
    runs = [CliRunner().invoke(main, ["batch", "submit", "-c", "analysis", "-L", "us-east1", "-p", "p", *flag, "j", str(spec)])
            for flag in ([], ["-w"])]
    assert [(r.exit_code, type(r.exception), str(r.exception)) for r in runs] == [
        (1, batch.Unalerted, REFUSAL.format("j", f"{NOTIFIED} and {LABELLED}")),
        (0, type(None), "None"),
    ]
    assert net.posts == ["j"]


def test_every_submit_states_whether_it_is_waited_on():
    """No default: a caller that doesn't say is a `TypeError` (and mypy's error) before anything is checked or posted."""
    from disky_cloud import batch

    with pytest.raises(TypeError) as e:
        batch.submit_job(detached(), "j", "us-east1", "p")  # type: ignore[call-arg]
    assert str(e.value) == "submit_job() missing 1 required keyword-only argument: 'waited'"
