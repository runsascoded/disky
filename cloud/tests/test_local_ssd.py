"""A stage's local SSD fits its machine: GCE takes only some counts per N2 size, and refuses any other when it
schedules the job (cw's drill on an n2-highmem-32 with 2 SSDs, 2026-11-26), so a static-names profile refuses the
pair when it loads."""
import pytest

from disky_cloud.scan_profile import local_ssd_counts, local_ssd_problem
from disky_cloud.static_profile import from_mapping


def test_n2_counts_by_vcpus():
    assert [local_ssd_counts(m) for m in ("n2-highmem-4", "n2-highmem-16", "n2-highmem-32", "n2-highmem-48", "n2-standard-128")] == [
        (1, 2, 4, 8, 16, 24), (2, 4, 8, 16, 24), (4, 8, 16, 24), (8, 16, 24), (16, 24),
    ]
    assert [local_ssd_counts(m) for m in ("e2-standard-4", "c3-highmem-44")] == [None, None]


def test_problem_names_the_sizes_the_machine_takes():
    assert [local_ssd_problem(m, gb) for m, gb in (
        ("n2-highmem-16", 750), ("n2-highmem-32", 1500), ("n2-highmem-48", 3000), ("e2-standard-4", 750),
    )] == [None, None, None, None]
    assert [local_ssd_problem(m, gb) for m, gb in (("n2-highmem-32", 750), ("n2-highmem-16", 500))] == [
        "n2-highmem-32 takes 4, 8, 16, 24 local SSDs (1500, 3000, 6000, 9000 GB), not 2 (750 GB)",
        "500 GB of local SSD is not a multiple of 375",
    ]


def test_profile_refuses_a_stage_its_machine_cant_hold():
    base = {"machine": "n2-highmem-16", "ssd_gb": 750}
    assert from_mapping({**base, "machines": {"drill": "n2-highmem-32"}, "ssd_gbs": {"drill": 1500}}).ssd_for("drill") == 1500
    with pytest.raises(SystemExit) as e:
        from_mapping({**base, "machines": {"drill": "n2-highmem-32"}})
    assert str(e.value) == ("static names profile: stage drill (machines / ssd_gbs): "
                            "n2-highmem-32 takes 4, 8, 16, 24 local SSDs (1500, 3000, 6000, 9000 GB), not 2 (750 GB)")
    with pytest.raises(SystemExit) as e:
        from_mapping({"machine": "n2-highmem-48", "ssd_gb": 750})
    assert str(e.value) == ("static names profile: machine / ssd_gb: "
                            "n2-highmem-48 takes 8, 16, 24 local SSDs (3000, 6000, 9000 GB), not 2 (750 GB)")


def _spec(machine: str, *sizes: int) -> dict:
    disks = [{"newDisk": {"type": "local-ssd", "sizeGb": str(gb)}, "deviceName": f"d{i}"} for i, gb in enumerate(sizes)]
    return {"allocationPolicy": {"instances": [{"policy": {"machineType": machine, "bootDisk": {"type": "pd-balanced", "sizeGb": "100"}, "disks": disks}}]}}


def test_every_batch_submit_checks_its_local_ssd_against_its_machine(monkeypatch):
    """`batch.check_local_ssd` in `submit_job`: `vm-pack`'s n2-highmem-16 with 1 SSD (2026-11-26) is refused before the POST,
    as any submitter's; a pair GCE takes, a family not tabled, and a spec without local SSD pass."""
    from disky_cloud import batch

    assert [batch.check_local_ssd(s) for s in (
        _spec("n2-highmem-16", 750), _spec("n2-highmem-32", 750, 750), _spec("e2-standard-4", 375), _spec("n2-highmem-16"), {},
    )] == [None] * 5
    with pytest.raises(ValueError) as e:
        batch.check_local_ssd(_spec("n2-highmem-16", 375), "Batch job vm-pack-x")
    assert str(e.value) == "Batch job vm-pack-x: n2-highmem-16 takes 2, 4, 8, 16, 24 local SSDs (750, 1500, 3000, 6000, 9000 GB), not 1 (375 GB)"
    monkeypatch.setattr(batch, "check_spec", lambda spec, what: None)
    monkeypatch.setattr(batch, "session", lambda: pytest.fail("posted"))
    with pytest.raises(ValueError) as e:
        batch.submit_job(_spec("n2-highmem-32", 375, 375), "drill-1", "us-east1", "p", waited=True)
    assert str(e.value) == "Batch job drill-1: n2-highmem-32 takes 4, 8, 16, 24 local SSDs (1500, 3000, 6000, 9000 GB), not 2 (750 GB)"


def test_boot_image_pins_each_policy_that_names_none():
    """`$BATCH_BOOT_IMAGE` (`batch.with_boot_image`): Batch's COS build 18867.757.30 (2026-12-18) has no `/sbin/mdadm`,
    so a job with more than one local SSD gets no array and its `/tmp` stays a RAM tmpfs. The pin goes on each instance
    policy without an image of its own (one that names one keeps it; an instance template is left alone), on a copy."""
    from disky_cloud.batch import with_boot_image

    spec = _spec("n2-highmem-32", 1500)
    spec["allocationPolicy"]["instances"] += [
        {"policy": {"machineType": "e2-standard-2", "bootDisk": {"image": "batch-cos"}}},
        {"policy": {"machineType": "e2-standard-2"}},
        {"instanceTemplate": "t"},
    ]
    assert with_boot_image(spec, None) is spec
    assert [inst.get("policy", {}).get("bootDisk") for inst in with_boot_image(spec, "batch-debian")["allocationPolicy"]["instances"]] == [
        {"type": "pd-balanced", "sizeGb": "100", "image": "batch-debian"},
        {"image": "batch-cos"},
        {"image": "batch-debian"},
        None,
    ]
    assert spec["allocationPolicy"]["instances"][0]["policy"]["bootDisk"] == {"type": "pd-balanced", "sizeGb": "100"}


def test_boot_image_reaches_the_jobs_a_job_submits():
    """The pin also goes into each task group's env, so a job's own submits (a static-names compaction's fan-out
    helpers, built from its profile with an env of their own) are pinned as it is; a group that sets one keeps it."""
    from disky_cloud.batch import with_boot_image

    spec = {**_spec("n2-highmem-32", 1500), "taskGroups": [
        {"taskSpec": {"environment": {"variables": {"STATIC_NAMES_BUCKET": "b"}}}},
        {"taskSpec": {"environment": {"variables": {"BATCH_BOOT_IMAGE": "batch-cos"}}}},
        {"taskSpec": {}},
    ]}
    assert [g["taskSpec"]["environment"]["variables"] for g in with_boot_image(spec, "batch-debian")["taskGroups"]] == [
        {"STATIC_NAMES_BUCKET": "b", "BATCH_BOOT_IMAGE": "batch-debian"},
        {"BATCH_BOOT_IMAGE": "batch-cos"},
        {"BATCH_BOOT_IMAGE": "batch-debian"},
    ]
    assert spec["taskGroups"][2] == {"taskSpec": {}}


def test_submit_posts_the_pinned_boot_image(monkeypatch):
    from disky_cloud import batch

    posted = []

    class Session:
        def post(self, url, json, params, **kw):
            posted.append(json)
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self: None,
                                  "json": lambda self: {"name": "projects/p/locations/us-east1/jobs/drill-1"}})()

    monkeypatch.setattr(batch, "check_spec", lambda spec, what: None)
    monkeypatch.setattr(batch, "check_region", lambda spec, region, buckets, what: [])
    monkeypatch.setattr(batch, "session", Session)
    monkeypatch.setenv("BATCH_BOOT_IMAGE", "batch-debian")
    assert batch.submit_job(_spec("n2-highmem-32", 1500), "drill-1", "us-east1", "p", waited=True) == "drill-1"
    monkeypatch.setenv("BATCH_BOOT_IMAGE", "batch-cos")
    batch.submit_job(_spec("n2-highmem-32", 1500), "drill-2", "us-east1", "p", waited=True)
    monkeypatch.delenv("BATCH_BOOT_IMAGE")
    batch.submit_job(_spec("n2-highmem-4", 375), "drill-3", "us-east1", "p", waited=True)
    batch.submit_job(_spec("e2-standard-4"), "drill-4", "us-east1", "p", waited=True)
    assert [p["allocationPolicy"]["instances"][0]["policy"]["bootDisk"] for p in posted] == [
        {"type": "pd-balanced", "sizeGb": "100", "image": "batch-debian"},
        {"type": "pd-balanced", "sizeGb": "100", "image": "batch-cos"},
        {"type": "pd-balanced", "sizeGb": "100"},
        {"type": "pd-balanced", "sizeGb": "100"},
    ]


def test_more_than_one_local_ssd_gets_debian_with_no_pin(monkeypatch, capsys):
    """`batch.with_array_boot_image` in `submit_job`: a policy asking for more than one local SSD that names no image
    boots `batch-debian` when `$BATCH_BOOT_IMAGE` is unset too, since COS has no mdadm to make the array. cw's
    static-names catch-up coordinator (a Cloud Scheduler body without the pin, 2026-12-30) booted COS, and its stages ran
    out of space on `/stage`. A policy with one SSD, or one naming its own image, is left as it is."""
    from disky_cloud import batch

    posted = []

    class Session:
        def post(self, url, json, params, **kw):
            posted.append(json)
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self: None,
                                  "json": lambda self: {"name": "projects/p/locations/us-east1/jobs/x"}})()

    monkeypatch.setattr(batch, "check_spec", lambda spec, what: None)
    monkeypatch.setattr(batch, "check_region", lambda spec, region, buckets, what: [])
    monkeypatch.setattr(batch, "session", Session)
    monkeypatch.delenv("BATCH_BOOT_IMAGE", raising=False)
    spec = _spec("n2-highmem-16", 750)
    spec["allocationPolicy"]["instances"] += [
        {"policy": {"machineType": "n2-highmem-16", "bootDisk": {"image": "batch-cos"},
                    "disks": [{"newDisk": {"type": "local-ssd", "sizeGb": "750"}, "deviceName": "stage"}]}},
        {"policy": {"machineType": "n2-highmem-4", "disks": [{"newDisk": {"type": "local-ssd", "sizeGb": "375"}, "deviceName": "stage"}]}},
        {"policy": {"machineType": "n2-highmem-32", "disks": [{"newDisk": {"type": "local-ssd", "sizeGb": "1500"}, "deviceName": "stage"}]}},
        {"instanceTemplate": "t"},
    ]
    assert batch.submit_job(spec, "sn-stage-1", "us-east1", "p", waited=True) == "x"
    assert [inst.get("policy", {}).get("bootDisk") for inst in posted[0]["allocationPolicy"]["instances"]] == [
        {"type": "pd-balanced", "sizeGb": "100", "image": "batch-debian"},
        {"image": "batch-cos"},
        None,
        {"image": "batch-debian"},
        None,
    ]
    assert spec["allocationPolicy"]["instances"][0]["policy"]["bootDisk"] == {"type": "pd-balanced", "sizeGb": "100"}
    assert "taskGroups" not in posted[0]
    assert capsys.readouterr().err.splitlines() == [
        "note: Batch job sn-stage-1: batch-debian for 2 instance policies with more than one local SSD and no boot image "
        "(Batch's COS has no mdadm; $BATCH_BOOT_IMAGE unset)",
    ]
