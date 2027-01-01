"""Reviewed dispatch keeps deployment credentials, pins code and disables retries."""

import json

import pytest

from disky_cloud.sweep_job import reviewed_job_spec, wait_drained


IMAGE = "registry/image@sha256:" + "a" * 64
#: The tests' deployment (`conftest`) and the sweep's component, on the job and its allocation.
COST = {"app": "disky", "deployment": "test", "component": "sweep"}


@pytest.fixture
def template():
    return {
        "name": "old-job", "uid": "old-uid",
        "taskGroups": [{"taskSpec": {
            "environment": {"variables": {"DATA_BUCKET": "data", "PLAN_ID": "1", "PLAN_DIGEST": "digest", "D1_DB_ID": "db", "SITE_URL": "https://site.test"}, "secretVariables": {"SITE_TOKEN": "secret-ref"}},
            "computeResource": {"cpuMilli": 32000, "memoryMib": 250000},
        }}],
        "allocationPolicy": {
            "instances": [{"policy": {"machineType": "n2-highmem-32"}}],
            "serviceAccount": {"email": "job@example.test"},
            "location": {"allowedLocations": ["regions/us-central1", "zones/us-central1-a"]},
            "labels": {"batch-job-id": "old-job"},
        },
    }


def test_reviewed_job_spec(template):
    env = template["taskGroups"][0]["taskSpec"]["environment"]
    result = reviewed_job_spec(template, "gs://data/dry", "gs://data/plan.json", "gs://data/new", IMAGE, for_real=True, buckets=("b1",))
    assert result == {
        "taskGroups": [{"taskCount": 1, "taskSpec": {
            "runnables": [{"container": {"imageUri": IMAGE, "entrypoint": "/bin/bash", "commands": ["-c", '\n'.join([
                "set -euo pipefail",
                'trap \'curl -fsS -m 60 -o /dev/null -H "Authorization: Bearer $SITE_TOKEN" "$SITE_URL/api/sweep/jobs" || true\' EXIT',
                "dt-cloud sweep execute-reviewed -e xml -j 32 -r 8000 -p gs://data/plan.json -o gs://data/new -w /work/reviewed -B 6 -c guided -b b1 --for-real gs://data/dry",
            ])]}}],
            "computeResource": {"cpuMilli": 32000, "memoryMib": 250000},
            "maxRetryCount": 0, "maxRunDuration": "259200s",
            "environment": {**env, "variables": {**env["variables"], "DISKY_LABELS": "app=disky,deployment=test"}},
        }}],
        "allocationPolicy": {
            "instances": [{"policy": {"machineType": "n2-highmem-32"}}],
            "serviceAccount": {"email": "job@example.test"},
            "location": {"allowedLocations": ["regions/us-central1"]},
            "labels": COST,
        },
        "labels": COST,
        "logsPolicy": {"destination": "CLOUD_LOGGING"},
    }


def test_a_prior_jobs_expected_size_stays_behind(template):
    """The template's `EXPECTED_*` was its dispatch's selection; this run has its own, and the row would show the stale one."""
    variables = template["taskGroups"][0]["taskSpec"]["environment"]["variables"]
    before = dict(variables)
    variables |= {"EXPECTED_BYTES": "137000", "EXPECTED_OBJECTS": "754"}
    result = reviewed_job_spec(template, "gs://data/dry", "gs://data/plan.json", "gs://data/new", IMAGE)
    assert result["taskGroups"][0]["taskSpec"]["environment"]["variables"] == {**before, "DISKY_LABELS": "app=disky,deployment=test"}


def test_dry_dispatch_and_shell_quoting(template):
    result = reviewed_job_spec(template, "gs://data/dry space", "plan", "out", IMAGE)
    script = result["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1]
    assert script.splitlines()[-1] == "dt-cloud sweep execute-reviewed -e xml -j 32 -r 8000 -p plan -o out -w /work/reviewed -B 6 -c guided 'gs://data/dry space'"


def test_refuses_unpinned_image(template):
    with pytest.raises(ValueError, match="^reviewed job image must be pinned by sha256 digest$"):
        reviewed_job_spec(template, "source", "plan", "out", "registry/image:latest")


def test_requires_plan_identity(template):
    del template["taskGroups"][0]["taskSpec"]["environment"]["variables"]["PLAN_DIGEST"]
    with pytest.raises(ValueError, match="^reviewed job template lacks PLAN_DIGEST$"):
        reviewed_job_spec(template, "source", "plan", "out", IMAGE)


def test_wait_barrier_is_before_any_execute(template):
    result = reviewed_job_spec(template, "source", "plan", "out", IMAGE, after_run="gs://data/old")
    script = result["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1]
    assert script.splitlines()[2:] == [
        "dt-cloud sweep wait-drained gs://data/old",
        "dt-cloud sweep execute-reviewed -e xml -j 32 -r 8000 -p plan -o out -w /work/reviewed -B 6 -c guided source",
    ]


def test_bucket_concurrency_uses_one_explicit_shared_worker_pool(template):
    result = reviewed_job_spec(template, "source", "plan", "out", IMAGE, workers=32, bucket_workers=4, pacing="adaptive")
    script = result["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1]
    assert script.splitlines()[-1] == "dt-cloud sweep execute-reviewed -e xml -j 32 -r 8000 -p plan -o out -w /work/reviewed -B 4 -c adaptive source"


def test_resume_exclusions_are_after_the_drain_barrier(template):
    result = reviewed_job_spec(template, "source", "plan", "out", IMAGE, after_run="gs://data/old", bucket_workers=4, exclude_runs=("gs://data/old", "gs://data/older"))
    script = result["taskGroups"][0]["taskSpec"]["runnables"][0]["container"]["commands"][1]
    assert script.splitlines()[2:] == [
        "dt-cloud sweep wait-drained gs://data/old",
        "dt-cloud sweep execute-reviewed -e xml -j 32 -r 8000 -p plan -o out -w /work/reviewed -B 4 -c guided -x gs://data/old -x gs://data/older source",
    ]


def test_wait_drained_requires_stop_and_valid_summary(tmp_path):
    run = str(tmp_path)
    with pytest.raises(ValueError, match="^handoff requires the old run's STOP marker$"):
        wait_drained(run, timeout=0)
    (tmp_path / "STOP").touch()
    with pytest.raises(TimeoutError, match="^old executor did not drain before the handoff timeout; no XML deletions started$"):
        wait_drained(run, timeout=0)
    (tmp_path / "deleted-summary.json").write_text(json.dumps({"plan": run, "for_real": False}))
    with pytest.raises(ValueError, match="^old run drain summary does not identify the real executor$"):
        wait_drained(run, timeout=0)
    expected = {"plan": run, "for_real": True, "buckets": {"b1": {"decisions": {"delete": 5}}}}
    (tmp_path / "deleted-summary.json").write_text(json.dumps(expected))
    assert wait_drained(run, timeout=0) == expected


def test_a_submitted_reviewed_job_alerts_through_its_templates_topic(template, tmp_path, monkeypatch):
    """`job submit-reviewed --submit`: nothing waits on the deletion job, so it publishes its end to the topic its template's
    job did, labelled `events: alert` (read through the template's `SITE_REFRESH` when it names one, else
    `batch_events.catch_all`); a template naming no topic submits it as built."""
    from click.testing import CliRunner

    from disky_cloud import batch
    from disky_cloud.cli import main

    topic = "projects/p/topics/gcs-scan-events"
    got: list[tuple[str, dict, bool]] = []
    monkeypatch.setattr(batch, "submit_job", lambda spec, name, region, *, waited, **kw: got.append((name, spec, waited)) or name)
    name = "gcs-sweep-real-20261207-000000z"
    built = reviewed_job_spec(template, "gs://data/dry", "gs://data/plan.json", f"gs://data/sweep/runs/{name}", IMAGE, 32, 8000, True)
    for described in ({**template, "notifications": [{"pubsubTopic": topic, "message": {"type": "JOB_STATE_CHANGED"}}]}, template):
        path = tmp_path / "template.json"
        path.write_text(json.dumps(described))
        res = CliRunner().invoke(main, ["job", "submit-reviewed", "-i", IMAGE, "-n", name, "-o", f"gs://data/sweep/runs/{name}",
                                        "-p", "gs://data/plan.json", "-t", str(path), "--for-real", "--submit", "gs://data/dry"],
                                 catch_exceptions=False)
        assert (res.exit_code, res.stdout) == (0, f"{name}\n")
    assert got == [
        (name, {**built, "labels": {**built["labels"], "events": "alert"},
                "notifications": [{"pubsubTopic": topic, "message": {"type": "JOB_STATE_CHANGED"}}]}, False),
        (name, built, False),
    ]
