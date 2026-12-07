"""Nothing waits on a cron's Batch job, so its failure is heard only through its own Batch events: `BatchCron` and
`BatchSubmitCron` refuse a job that would alert no one (`alerting_spec`, the twin of `dt_cloud.batch.unalerted`) unless
`silent_because` says why it may fail unheard."""
import base64
import json
import sys
from pathlib import Path

import pulumi
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gcp"))
from gcp_jobs import Adopt, BatchCron, BatchSubmitCron, alerting_spec, unalerted
from test_cron_labels import FULL, NOTIFIED, TOPIC, Mocks, submitter

NOTIFICATIONS = "Batch notifications (JOB_STATE_CHANGED to the events topic)"
EVENTS = "an `events` label (`alert` or `catch-up`)"
INGEST = {**FULL, "component": "access-ingest"}


@pytest.mark.parametrize("spec, why", [
    ({"labels": FULL, "notifications": NOTIFIED}, None),
    ({"labels": FULL}, NOTIFICATIONS),
    ({"labels": FULL, "notifications": [{"pubsubTopic": TOPIC, "message": {"type": "TASK_STATE_CHANGED"}}]}, NOTIFICATIONS),
    ({"labels": FULL, "notifications": [{"message": {"type": "JOB_STATE_CHANGED"}}]}, NOTIFICATIONS),
    ({"labels": INGEST, "notifications": NOTIFIED}, EVENTS),
    ({"labels": {**INGEST, "events": "alert"}, "notifications": NOTIFIED}, None),
    ({"labels": {**INGEST, "events": "catch-up"}, "notifications": NOTIFIED}, None),
    ({"labels": {**INGEST, "events": "yes"}, "notifications": NOTIFIED}, EVENTS),
    ({"labels": INGEST}, f"{NOTIFICATIONS} and {EVENTS}"),
    ({}, f"{NOTIFICATIONS} and {EVENTS}"),
])
def test_unalerted_names_what_a_job_lacks(spec, why):
    """A scan head needs only the notifications (`batch-events serve` records its end); any other job also an `events`
    label that service alerts on. As `dt_cloud.batch.unalerted` says, word for word."""
    assert unalerted(spec) == why


def test_notify_adds_the_notifications():
    assert alerting_spec({"labels": FULL}, "daily", [TOPIC], None) == {"labels": FULL, "notifications": NOTIFIED}


@pytest.mark.parametrize("spec, notify, reason, error", [
    ({"labels": FULL}, [], None,
     f"cron daily: its Batch job alerts no one on failure, lacking {NOTIFICATIONS}: pass `notify=[<the stack's BatchEvents>.topic_path]` "
     "(and an `events` label on a job that isn't a scan head), or `silent_because=` why nobody need hear of a failure"),
    ({"labels": FULL}, [], "  ",
     f"cron daily: its Batch job alerts no one on failure, lacking {NOTIFICATIONS}: pass `notify=[<the stack's BatchEvents>.topic_path]` "
     "(and an `events` label on a job that isn't a scan head), or `silent_because=` why nobody need hear of a failure"),
    ({"labels": INGEST}, [TOPIC], None,
     f"cron daily: its Batch job alerts no one on failure, lacking {EVENTS}: pass `notify=[<the stack's BatchEvents>.topic_path]` "
     "(and an `events` label on a job that isn't a scan head), or `silent_because=` why nobody need hear of a failure"),
    ({"labels": FULL}, [TOPIC], "the next run redoes it",
     "cron daily: `silent_because` ('the next run redoes it') on a job that alerts: drop it"),
])
def test_a_job_that_alerts_no_one_needs_a_reason_and_only_it_may_have_one(spec, notify, reason, error):
    with pytest.raises(ValueError) as e:
        alerting_spec(spec, "daily", notify, reason)
    assert str(e.value) == error


def test_a_reason_lets_a_job_fail_unheard():
    assert alerting_spec({"labels": INGEST}, "hourly", [], "the next hour's run ingests what this one missed") == {"labels": INGEST}


def unnotified(tmp_path: Path, **kw) -> BatchCron:
    sub = submitter(tmp_path, {"taskGroups": [], "allocationPolicy": {"serviceAccount": {"email": "job@p"}}}, ["job", "allocation"])
    return BatchCron("daily", project="p", region="us-east1", schedule="0 7 * * *", submitter=sub, sa_email="job@p", adopt=Adopt(False), **kw)


def test_a_batch_cron_without_notify_or_a_reason_is_refused_before_any_resource(tmp_path, monkeypatch):
    mocks = Mocks()
    pulumi.runtime.set_mocks(mocks, project="test", stack="test", preview=False)
    monkeypatch.setenv("DISKY_LABELS", "app=disky,deployment=gcs")
    with pytest.raises(ValueError) as e:
        unnotified(tmp_path)
    assert (str(e.value).split(",")[0], mocks.resources) == ("cron daily: its Batch job alerts no one on failure", {})


@pulumi.runtime.test
def test_a_batch_cron_with_a_reason_posts_its_body_as_rendered(tmp_path, monkeypatch):
    mocks = Mocks()
    pulumi.runtime.set_mocks(mocks, project="test", stack="test", preview=False)
    monkeypatch.setenv("DISKY_LABELS", "app=disky,deployment=gcs")
    c = unnotified(tmp_path, silent_because="a test scan")

    def check(_):
        body = json.loads(base64.b64decode(mocks.resources["daily"][1]["httpTarget"]["body"]))
        assert body == {"taskGroups": [], "allocationPolicy": {"serviceAccount": {"email": "job@p"}, "labels": FULL}, "labels": FULL}

    return c.job.name.apply(check)


def test_a_batch_submit_cron_without_notify_or_a_reason_is_refused_before_any_resource(tmp_path, monkeypatch):
    mocks = Mocks()
    pulumi.runtime.set_mocks(mocks, project="test", stack="test", preview=False)
    monkeypatch.setenv("DISKY_LABELS", "app=disky,deployment=gcs")
    script = tmp_path / "scan-submit.sh"
    script.write_text("dt-cloud batch submit -t -e -r 1800 scan-%Y%m%d \"$spec\"\n")
    with pytest.raises(ValueError) as e:
        BatchSubmitCron(
            "daily", project="p", region="us-east1", job="daily-submit", trigger="daily", schedule="0 7 * * *",
            submitter={"labels": FULL, "allocationPolicy": {"labels": FULL}}, script=script, sa_email="job@p", image="img:latest",
            secret_env={}, adopt=Adopt(False),
        )
    assert (str(e.value).split(",")[0], mocks.resources) == ("cron daily: its Batch job alerts no one on failure", {})
