"""`dt-cloud vm-pack` (specs/vm-mode.md §6): the mirror, the pack, the pointer, idempotence, pruning; and the
`vm-pack` scan step's command."""
import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from disky_cloud import vm_pack as V

GEN = "2026-10-09b.g3.c001"


def store(root: Path, manifests: dict[str, list[str]]) -> Path:
    """An interval store with `CURRENT.json` → GEN, its base sort, and `manifests` (`{name: [run keys]}`)."""
    g = root / "interval-store" / GEN
    (g / "served").mkdir(parents=True)
    (root / "interval-store/CURRENT.json").write_text(json.dumps({"gen": GEN}))
    (g / "scans.json").write_text("{}")
    (g / "served/path.parquet").write_text("base")
    (g / "manifests").mkdir()
    for name, runs in manifests.items():
        (g / "manifests" / name).write_text(json.dumps({"runs": [{"key": k} for k in runs]}))
        for k in runs:
            (g / k / "served").mkdir(parents=True, exist_ok=True)
            (g / k / "served/path.parquet").write_text(k)
    return root


@pytest.fixture
def fsb(tmp_path) -> str:
    """A stand-in `fsb pack-slim GEN -o FILE`: records the mirrored files, writes a pack naming them, prints its JSON."""
    p = tmp_path / "fsb"
    p.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path
gen, out = Path(sys.argv[2]), sys.argv[4]
files = sorted(str(f.relative_to(gen)) for f in gen.rglob("*") if f.is_file())
Path(out).write_text(json.dumps(files))
print(json.dumps({"bytes": 1, "scans": 3, "load": {"peak_rss_gb": 1.5}}))
""")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_build_mirrors_the_newest_manifest_and_publishes(tmp_path, fsb):
    root = store(tmp_path / "s", {"2026-11-12T0702.json": ["deltas/a"], "2026-11-13T1734.json": ["deltas/a"],
                                  "2026-11-13T1734.m001.json": ["deltas/a_b", "deltas/c"]})
    doc = V.build(str(root), tmp_path / "w", fsb)
    key = f"vm-pack/{GEN}/2026-11-13T1734.m001.fsb"
    assert {k: doc[k] for k in ("gen", "manifest", "key", "scans", "peak_rss_gb")} == {
        "gen": GEN, "manifest": "2026-11-13T1734.m001.json", "key": key, "scans": 3, "peak_rss_gb": 1.5}
    # Exactly what fsb reads: the newest manifest's runs, not the older manifests'.
    assert json.loads((root / key).read_text()) == [
        "deltas/a_b/served/path.parquet", "deltas/c/served/path.parquet", "manifests/2026-11-13T1734.m001.json", "scans.json", "served/path.parquet"]
    assert json.loads((root / V.POINTER).read_text()) == doc
    assert sorted(p.name for p in (tmp_path / "w").iterdir()) == ["gen"]
    # Again: the pointer already names this generation and manifest.
    assert V.build(str(root), tmp_path / "w", fsb) == {**doc, "skipped": True}


@pytest.mark.parametrize("cols, given, arg", [
    ({2: "nearline_bytes", 3: "coldline_bytes", 4: "archive_bytes"}, None, "2=nearline_bytes,3=coldline_bytes,4=archive_bytes"),
    ({6: "git_bytes", 5: "private_bytes"}, None, "5=private_bytes,6=git_bytes"),
    ({2: "c2", 3: "c3", 4: "c4"}, None, "2=c2,3=c3,4=c4"),
    ({}, None, ""),
    ({2: "c2", 3: "c3", 4: "c4"}, "5=private_bytes,6=git_bytes", "5=private_bytes,6=git_bytes"),
    ({2: "c2", 3: "c3", 4: "c4"}, "", ""),
], ids=["gcs", "hf", "default", "none", "given", "given-none"])
def test_build_names_the_stores_class_columns(tmp_path, monkeypatch, cols, given, arg):
    """`fsb pack-slim -C`: the deployment's `interval_store.CLASS_COLS`, by class id, unless `build` is given the
    store's (`vm-pack build -C`: a shared box's checkout packing another deployment's store; specs/vm-mode.md §6.1)."""
    from disky_cloud import interval_store as ist
    monkeypatch.setattr(ist, "CLASS_COLS", cols)
    p = tmp_path / "fsb"
    p.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path
Path(sys.argv[4]).write_text("pack")
Path(sys.argv[4] + ".argv").write_text(json.dumps(sys.argv[1:]))
print(json.dumps({"bytes": 1, "scans": 3}))
""")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    root = store(tmp_path / "s", {"2026-11-13T1734.json": []})
    V.build(str(root), tmp_path / "w", str(p), classes=given)
    w = tmp_path / "w"
    assert json.loads((w / "pack.fsb.argv").read_text()) == ["pack-slim", str(w / "gen" / GEN), "-o", str(w / "pack.fsb"), "-C", arg]


def test_build_prunes_beyond_keep(tmp_path, fsb):
    root = store(tmp_path / "s", {"2026-11-12T0702.json": []})
    m = root / "interval-store" / GEN / "manifests"
    keys = []
    for i, name in enumerate(["2026-11-13T0702.json", "2026-11-14T0702.json", "2026-11-15T0702.json"]):
        (m / name).write_text(json.dumps({"runs": []}))
        keys.append(V.build(str(root), tmp_path / "w", fsb, keep=2)["key"])
        os.utime(root / keys[-1], (1000 + i, 1000 + i))
    assert sorted(str(p.relative_to(root)) for p in (root / "vm-pack").rglob("*.fsb")) == keys[1:]


def test_build_superseded_leaves_the_pointer(tmp_path, fsb, monkeypatch):
    """A manifest newer than the one packed lands while it packs (an overlapping job): the pack is written, but the
    pointer stays as it was and nothing is pruned (the newer job publishes)."""
    root = store(tmp_path / "s", {"2026-11-13T0702.json": []})
    first = V.build(str(root), tmp_path / "w", fsb, keep=1)
    (root / "interval-store" / GEN / "manifests/2026-11-14T0702.json").write_text(json.dumps({"runs": []}))
    seen = iter([(GEN, "2026-11-14T0702.json"), (GEN, "2026-11-15T0702.json")])
    monkeypatch.setattr(V, "newest", lambda s: next(seen))
    doc = V.build(str(root), tmp_path / "w", fsb, keep=1)
    assert (doc["key"], doc["superseded"]) == (f"vm-pack/{GEN}/2026-11-14T0702.fsb", True)
    assert json.loads((root / V.POINTER).read_text()) == first
    assert sorted(str(p.relative_to(root)) for p in (root / "vm-pack").rglob("*.fsb")) == [first["key"], doc["key"]]


def test_build_without_a_generation(tmp_path, fsb):
    (tmp_path / "s").mkdir()
    with pytest.raises(FileNotFoundError) as e:
        V.build(str(tmp_path / "s"), tmp_path / "w", fsb)
    assert str(e.value) == f"{tmp_path}/s/interval-store: no CURRENT.json"


def test_pull_mirrors_the_pointers_pack_once(tmp_path, fsb):
    root = store(tmp_path / "s", {"2026-11-13T0702.json": ["deltas/a"]})
    dest = tmp_path / "packs/t"
    assert V.pull(str(root), dest) == {"state": "none"}
    assert not dest.exists()
    doc = V.build(str(root), tmp_path / "w", fsb)
    got = V.pull(str(root), dest)
    assert ({k: v for k, v in got.items() if k != "pull_s"}, sorted(p.name for p in dest.iterdir())) == (
        {**doc, "state": "pulled"}, ["current.fsb", "current.json"])
    assert (dest / "current.fsb").read_bytes() == (root / doc["key"]).read_bytes()
    assert json.loads((dest / "current.json").read_text()) == doc
    assert V.pull(str(root), dest) == {**doc, "state": "current"}
    # A newer manifest's pack replaces it in place.
    (root / "interval-store" / GEN / "manifests/2026-11-14T0702.json").write_text(json.dumps({"runs": []}))
    newer = V.build(str(root), tmp_path / "w", fsb)
    assert V.pull(str(root), dest)["state"] == "pulled"
    assert ((dest / "current.fsb").read_bytes(), json.loads((dest / "current.json").read_text())) == (
        (root / newer["key"]).read_bytes(), newer)


def test_pull_refuses_a_pack_its_pointer_doesnt_name(tmp_path, fsb):
    """A checksum mismatch leaves the pack being served (and its pointer) as they were, and no temporary file."""
    root = store(tmp_path / "s", {"2026-11-13T0702.json": []})
    dest = tmp_path / "packs/t"
    first = V.build(str(root), tmp_path / "w", fsb)
    V.pull(str(root), dest)
    (root / "interval-store" / GEN / "manifests/2026-11-14T0702.json").write_text(json.dumps({"runs": []}))
    newer = V.build(str(root), tmp_path / "w", fsb)
    (root / newer["key"]).write_text("corrupt")
    with pytest.raises(ValueError) as e:
        V.pull(str(root), dest)
    bad = hashlib.sha256(b"corrupt").hexdigest()
    assert str(e.value) == f"{root}/{newer['key']}: sha256 {bad} differs from vm-pack/CURRENT.json's {newer['sha256']}"
    assert (sorted(p.name for p in dest.iterdir()), json.loads((dest / "current.json").read_text())) == (
        ["current.fsb", "current.json"], first)


def pack_bytes(version: int, body: bytes = b"") -> bytes:
    """A pack file's first bytes as `fsb` writes them (`pack.rs`): magic, the header's length, the header."""
    h = json.dumps({"version": version, "kind": "slim", "meta": {}, "sections": []}).encode()
    return V.MAGIC + len(h).to_bytes(8, "little") + h + body


@pytest.fixture
def fsb2(tmp_path) -> str:
    """`fsb` at pack format 2: `pack-slim` writes a pack of that format (its header, then the mirrored files) and says
    so; `pack-format` prints 2. `$FSB_WRITES` makes it write another format (a binary out of step with its pointer)."""
    p = tmp_path / "fsb2"
    p.write_text(f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if sys.argv[1] == "pack-format":
    print(2)
    sys.exit(0)
gen, out = Path(sys.argv[2]), sys.argv[4]
files = sorted(str(f.relative_to(gen)) for f in gen.rglob("*") if f.is_file())
h = json.dumps({{"version": int(os.environ.get("FSB_WRITES", "2")), "kind": "slim", "meta": {{}}, "sections": []}}).encode()
Path(out).write_bytes({V.MAGIC!r} + len(h).to_bytes(8, "little") + h + json.dumps(files).encode())
print(json.dumps({{"bytes": 1, "format": 2, "scans": 3}}))
""")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_pack_and_reader_formats(tmp_path, fsb2):
    """A pack's format is its header's `version`; the reader's, what `fsb pack-format` says (an `fsb` without the
    command, from before format 2: 1)."""
    (tmp_path / "a.fsb").write_bytes(pack_bytes(2, b"\0" * 64))
    (tmp_path / "b.fsb").write_bytes(b"not a pack, but long enough")
    with pytest.raises(ValueError) as e:
        V.pack_format(tmp_path / "b.fsb")
    old = tmp_path / "fsb-old"
    old.write_text("#!/bin/sh\necho 'usage: fsb load|plan|run|bench|synth … (see src/main.rs)' >&2\nexit 1\n")
    old.chmod(old.stat().st_mode | stat.S_IEXEC)
    assert (V.pack_format(tmp_path / "a.fsb"), str(e.value), V.reader_format(fsb2), V.reader_format(str(old))) == (
        2, f"{tmp_path}/b.fsb: not a pack file", 2, 1)


def test_build_records_the_pack_format(tmp_path, fsb, fsb2):
    """The pointer says the pack's format: what `fsb pack-slim` reports, 1 from an `fsb` that reports none (before 2)."""
    root = store(tmp_path / "s", {"2026-11-13T0702.json": []})
    assert V.build(str(root), tmp_path / "w", fsb)["format"] == 1
    doc = V.build(str(root), tmp_path / "w", fsb2, force=True)
    assert (doc["format"], json.loads((root / V.POINTER).read_text())["format"], V.pack_format(root / doc["key"])) == (2, 2, 2)


def test_pull_takes_only_the_format_vmd_reads(tmp_path, fsb2, monkeypatch):
    """A pointer naming another format than this host's `vmd` reads isn't pulled (nothing fetched), nor is a pack whose
    own header says another (its pointer out of step with it); the held pack stays as it was. A pointer without a
    format names a format-1 pack."""
    root = store(tmp_path / "s", {"2026-11-13T0702.json": []})
    dest = tmp_path / "packs/t"
    first = V.build(str(root), tmp_path / "w", fsb2)
    got = V.pull(str(root), dest, reads=2)
    assert ({k: v for k, v in got.items() if k != "pull_s"}, V.pack_format(dest / "current.fsb")) == ({**first, "state": "pulled"}, 2)
    held = (dest / "current.fsb").read_bytes()

    def refused(reads: int) -> str:
        with pytest.raises(V.PackFormatError) as e:
            V.pull(str(root), dest, reads=reads)
        assert ((dest / "current.fsb").read_bytes(), json.loads((dest / "current.json").read_text()), sorted(p.name for p in dest.iterdir())) == (
            held, first, ["current.fsb", "current.json"])
        return str(e.value)

    # A vmd of format 1 (a box not yet rebuilt): the held pack is the pointer's, but not one it reads.
    assert refused(1) == f"{root}/{first['key']}: pack format 2, this host's vmd reads 1: not pulled ({dest}/current.fsb left as it is)"
    # A newer pack whose header says format 1 though its pointer says 2: fetched, checked, refused.
    (root / "interval-store" / GEN / "manifests/2026-11-14T0702.json").write_text(json.dumps({"runs": []}))
    monkeypatch.setenv("FSB_WRITES", "1")
    newer = V.build(str(root), tmp_path / "w", fsb2)
    assert refused(2) == f"{root}/{newer['key']}: pack format 1, this host's vmd reads 2: not pulled ({dest}/current.fsb left as it is)"
    # A pointer from before formats were recorded names a format-1 pack.
    (root / V.POINTER).write_text(json.dumps({k: v for k, v in newer.items() if k != "format"}))
    assert refused(2) == f"{root}/{newer['key']}: pack format 1, this host's vmd reads 2: not pulled ({dest}/current.fsb left as it is)"


def test_pull_cli_asks_fsb_which_format(tmp_path, fsb2):
    """`vm-pack pull` holds the pack to the format `fsb pack-format` says (`-f`), or to `-p`'s."""
    from click.testing import CliRunner

    root = store(tmp_path / "s", {"2026-11-13T0702.json": []})
    doc = V.build(str(root), tmp_path / "w", fsb2)
    r = CliRunner().invoke(V.cli, ["pull", "-o", str(root), "-d", str(tmp_path / "p"), "-f", fsb2])
    got = json.loads(r.output)
    assert (r.exit_code, {k: v for k, v in got.items() if k != "pull_s"}) == (0, {**doc, "state": "pulled"})
    r = CliRunner().invoke(V.cli, ["pull", "-o", str(root), "-d", str(tmp_path / "p"), "-p", "1"])
    assert (r.exit_code, type(r.exception), str(r.exception)) == (
        1, V.PackFormatError, f"{root}/{doc['key']}: pack format 2, this host's vmd reads 1: not pulled ({tmp_path}/p/current.fsb left as it is)")


LABELS = {"DISKY_LABELS": "app=disky,deployment=d1", "SCAN_ID": "2026-11-13T1734"}
COST = {"app": "disky", "deployment": "d1", "component": "vm-pack", "scan_id": "2026-11-13t1734"}
JOB = dict(image="r/img@sha256:ab", service_account="sa@p.iam", region="us-east1", project="p")


def test_job_id_names_the_pack():
    assert [V.job_id("gcs", GEN, "2026-11-13T1734.m001.json"), V.job_id("r2-demo", "g1", None),
            V.job_id("deployment-with-a-long-name", GEN, "2026-11-13T1734.m001.json")] == [
        "vm-pack-gcs-2026-10-09b-g3-c001-2026-11-13t1734-m001",
        "vm-pack-r2-demo-g1-base",
        "vm-pack-deployment-with-a-long-name-2026-10-09b-g3-c00-b627e80d",
    ]


def test_job_spec_defaults_spot_highmem_on_local_ssd():
    assert V.job_spec("gs://packs/x", gen=GEN, environ=LABELS, **JOB) == {
        "taskGroups": [{"taskCount": 1, "taskSpec": {
            "runnables": [{"container": {
                "imageUri": "r/img@sha256:ab", "entrypoint": "bash",
                "commands": ["-c", "dt-cloud image-sha >&2; exec dt-cloud vm-pack build -o gs://packs/x -w /stage/vm-pack -k 2"],
                "volumes": ["/mnt/disks/stage:/stage:rw"]}}],
            "environment": {"variables": LABELS},
            "computeResource": {"cpuMilli": 16000, "memoryMib": 123200},
            "maxRetryCount": 2,
            "maxRunDuration": "14400s",
            "volumes": [{"deviceName": "stage", "mountPath": "/mnt/disks/stage"}],
        }}],
        "allocationPolicy": {
            "instances": [{"policy": {"machineType": "n2-highmem-16", "provisioningModel": "SPOT",
                                      "bootDisk": {"type": "pd-balanced", "sizeGb": "100"},
                                      "disks": [{"newDisk": {"type": "local-ssd", "sizeGb": "750"}, "deviceName": "stage"}]}}],
            "serviceAccount": {"email": "sa@p.iam"},
            "location": {"allowedLocations": ["regions/us-east1"]},
            "labels": COST,
        },
        "labels": {"purpose": "vm-pack", "gen": "2026-10-09b-g3-c001", **COST},
        "logsPolicy": {"destination": "CLOUD_LOGGING"},
    }


def test_job_spec_standard_boot_disk_env_and_secrets():
    s = V.job_spec("s3://cw-store", gen=GEN, machine="e2-standard-8", spot=False, ssd_gb=0, keep=3,
                   env={"AWS_ENDPOINT_URL": "https://e.example"},
                   secrets={"AWS_SECRET_ACCESS_KEY": "cw-key", "X": "projects/q/secrets/x/versions/2"}, environ=LABELS, **JOB)
    task, policy = s["taskGroups"][0]["taskSpec"], s["allocationPolicy"]["instances"][0]["policy"]
    assert (task["runnables"], task["environment"], task["computeResource"], task["maxRetryCount"], sorted(task), policy) == (
        [{"container": {"imageUri": "r/img@sha256:ab", "entrypoint": "bash",
                        "commands": ["-c", "dt-cloud image-sha >&2; exec dt-cloud vm-pack build -o s3://cw-store -w /tmp/vm-pack -k 3"]}}],
        {"variables": {"AWS_ENDPOINT_URL": "https://e.example", **LABELS},
         "secretVariables": {"AWS_SECRET_ACCESS_KEY": "projects/p/secrets/cw-key/versions/latest", "X": "projects/q/secrets/x/versions/2"}},
        {"cpuMilli": 8000, "memoryMib": 29600},
        0,
        ["computeResource", "environment", "maxRetryCount", "maxRunDuration", "runnables"],
        {"machineType": "e2-standard-8", "provisioningModel": "STANDARD", "bootDisk": {"type": "pd-balanced", "sizeGb": "100"}},
    )
    with pytest.raises(ValueError) as e:
        V.job_spec("gs://x", gen=GEN, machine="n2-custom-8-65536", environ=LABELS, **JOB)
    assert str(e.value) == "machine n2-custom-8-65536: name its memory (memory_mib); known families: highmem, standard, highcpu"
    assert V.job_spec("gs://x", gen=GEN, machine="n2-custom-8-65536", memory_mib=60000, environ=LABELS, **JOB)[
        "taskGroups"][0]["taskSpec"]["computeResource"] == {"cpuMilli": 8000, "memoryMib": 60000}


def test_submit_once_per_pack(tmp_path, monkeypatch):
    """A job per generation and manifest through `batch.submit_job` (its id idempotent, retried, not waited on); none
    once the pointer names them; `dry_run` submits nothing."""
    from disky_cloud import batch

    calls = []
    monkeypatch.setattr(batch, "submit_job", lambda spec, jid, region, project, **kw: calls.append((spec, jid, region, project, kw)) or jid)
    root = store(tmp_path / "s", {"2026-11-13T1734.m001.json": []})
    jid = "vm-pack-d1-2026-10-09b-g3-c001-2026-11-13t1734-m001"
    spec = V.job_spec(str(root), gen=GEN, environ=LABELS, **JOB)
    head = {"job": jid, "region": "us-east1", "gen": GEN, "manifest": "2026-11-13T1734.m001.json"}
    assert V.submit(str(root), dry_run=True, environ=LABELS, **JOB) == {**head, "spec": spec}
    assert calls == []
    assert V.submit(str(root), cross_region=True, environ=LABELS, **JOB) == {**head, "submitted": True}
    assert calls == [(spec, jid, "us-east1", "p", {"waited": False, "buckets": [], "cross_region": True, "exists_ok": True, "retry_for": 300})]
    pointer = {"gen": GEN, "manifest": "2026-11-13T1734.m001.json", "key": "k"}
    (root / V.POINTER).parent.mkdir()
    (root / V.POINTER).write_text(json.dumps(pointer))
    assert V.submit(str(root), environ=LABELS, **JOB) == {**pointer, "skipped": True}
    assert len(calls) == 1
    assert [V.gcs_bucket(r) for r in ("gs://b/p", "packs", "s3://b", "r2://b", "/a/dir")] == ["b", "packs", None, None, None]


def test_a_pack_job_naming_the_events_topic_alerts_on_its_failure(tmp_path):
    """Nothing waits on it: with `events_topic` its end publishes there, labelled `events: alert` (`batch_events.catch_all`)."""
    topic = "projects/p/topics/d-scan-events"
    root = store(tmp_path / "s", {"2026-11-13T1734.m001.json": []})
    spec = V.job_spec(str(root), gen=GEN, environ=LABELS, **JOB)
    out = V.submit(str(root), dry_run=True, events_topic=topic, environ=LABELS, **JOB)["spec"]
    assert (out["labels"], out["notifications"], {k: v for k, v in out.items() if k not in ("labels", "notifications")}) == (
        {**spec["labels"], "events": "alert"}, [{"pubsubTopic": topic, "message": {"type": "JOB_STATE_CHANGED"}}],
        {k: v for k, v in spec.items() if k != "labels"})


def test_submit_args():
    assert V.submit_args({}) == []
    assert V.submit_args({"image": "i", "service_account": "sa", "region": "r", "project": "p", "machine": "m", "ssd_gb": 0,
                          "memory_mib": 9, "spot": False, "cross_region": True, "env": {"B": "2", "A": "1"},
                          "secrets": {"S": "s"}, "events_topic": "projects/p/topics/t"}) == [
        "-i", "i", "-a", "sa", "-L", "r", "-P", "p", "-m", "m", "-d", "0", "-M", "9", "-t", "projects/p/topics/t", "-S", "-X",
        "-e", "A=1", "-e", "B=2", "-s", "S=s"]
    assert V.submit_args({"spot": True, "cross_region": False}) == []
    with pytest.raises(ValueError) as e:
        V.submit_args({"mem": 1})
    assert str(e.value) == ("options.vm-pack.batch: unknown mem (known: image, service_account, region, project, machine, spot, "
                            "ssd_gb, memory_mib, env, secrets, cross_region, events_topic)")
