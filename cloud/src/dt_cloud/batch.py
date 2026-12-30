"""GCP Batch job specs + submit/wait for the DIY fleet-listing fan-out.

DIY mode lists all buckets ourselves instead of depending on SII reports
(whose generation times scatter 02:26-13:00 UTC, lag ~30h on day one, and are
plain unavailable in us-central2). Buckets are embarrassingly parallel — one
Batch *task* per bucket (``BATCH_TASK_INDEX`` picks from the bucket list), so
fleet wall-clock ~= the slowest bucket. Within a bucket, ``bulk-list``'s
own procs x threads prefix streams do the scaling.
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from typing import Callable, Mapping, Sequence

from .cost_labels import check_spec, label_batch_spec
from .deploy import batch_region, data_bucket as env_data_bucket, env, require, words
from .gcp import RETRY_STATUS, batch_job, gcp_project, session, transient


def fleet_buckets() -> list[str]:
    """The buckets the listing covers (`$FLEET_BUCKETS`, space-separated), when
    `submit-listing` names none with `-b`."""
    return words("FLEET_BUCKETS", what="the buckets to list (or pass -b per bucket)")


def listing_regions() -> dict[str, str]:
    """`{bucket: region}` (`$LISTING_REGIONS`, JSON): list a bucket from a VM near
    it. Cross-ocean list pages pay full RTT per page (a European bucket listed
    from another continent measured ~10x slower than same-continent). A bucket
    it doesn't name is listed from `$BATCH_REGION` (`deploy.batch_region`)."""
    return json.loads(env("LISTING_REGIONS") or "{}")


def job_sa() -> str:
    """The service account the listing job runs as (`$JOB_SA`)."""
    return require("JOB_SA", what="the service account the listing job runs as")


def job_image() -> str:
    """The listing job's container image (`$JOB_IMAGE`)."""
    return require("JOB_IMAGE", what="the listing job's container image")


def listing_dir(data_bucket: str, date: str, bucket: str) -> str:
    """Canonical per-bucket listing location (DIY layout)."""
    return f"{data_bucket}/listing/{date}/{bucket}"


def listing_job_spec(
    date: str,
    buckets: Sequence[str],
    data_bucket: str | None = None,
    machine: str = "n2-standard-32",
    procs: int = 24,
    threads: int = 10,
    region: str | None = None,
    legacy: Mapping[str, str] | None = None,
    image: str | None = None,
    service_account: str | None = None,
) -> dict:
    """One task per bucket; each runs ``disk-tree bulk-list`` straight to gs://.

    Chunk weights come from, in order: the newest prior completed listing of
    the bucket (DIY layout, then any ``legacy`` dir named for that bucket:
    ``{bucket: <subdir of the data bucket>}``), else the bucket's newest SII
    inventory report — unweighted chunks let one worker draw a 100M-object
    prefix and straggle for hours. The data bucket and the job's buckets are
    FUSE-mounted (the buckets read-only, for the weights scan); object pages
    stream via the API and shards write via gs://.
    """
    data_bucket, region = data_bucket or env_data_bucket(), batch_region(region)
    legacy = dict(legacy or {})
    old_dirs = "".join(f" /gcs/{data_bucket}/{sub}/*" for sub in legacy.values())
    old_cases = "".join(f' */{sub}/*) [ "$b" = {b} ] || continue;;' for b, sub in legacy.items())
    script = f"""#!/usr/bin/env bash
set -euxo pipefail
BUCKETS=({" ".join(buckets)})
b=${{BUCKETS[$BATCH_TASK_INDEX]}}
W=()
for d in $(ls -d /gcs/{data_bucket}/listing/*/$b{old_dirs} 2>/dev/null | sort -r); do
  case "$d" in */listing/{date}/$b) continue;;{old_cases} esac
  if [ -f "$d/_SUCCESS.json" ]; then W=(-W "$d/*.parquet"); break; fi
done
if [ ${{#W[@]}} -eq 0 ]; then
  sii=$(ls "/gcs/$b/inventory-reports/" 2>/dev/null | grep -oE '[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}' | sort -ru | head -1)
  [ -n "$sii" ] && W=(-W "/gcs/$b/inventory-reports/*_${{sii}}T*_*.parquet")
fi
disk-tree bulk-list "gcs://$b" -o "gs://{listing_dir(data_bucket, date, "$b")}" -P {procs} -w {threads} -x reuse "${{W[@]}}"
"""
    mounts = [(data_bucket, "rw")] + [(b, "ro") for b in buckets]
    # Size the task request off the machine, not a constant: a hardcoded
    # cpuMilli that exceeds the chosen machine's vCPUs is a hard 400 from Batch
    # ("machine_type cannot satisfy compute_resource"). Leave 2 vCPU for the
    # agent; listing is CPU-bound so memory can be generous-but-modest.
    vcpus = int(machine.rsplit("-", 1)[-1])
    return label_batch_spec({
        "taskGroups": [
            {
                "taskCount": len(buckets),
                "parallelism": len(buckets),
                "taskSpec": {
                    "runnables": [
                        {
                            "container": {
                                "imageUri": image or job_image(),
                                "entrypoint": "/bin/bash",
                                "commands": ["-c", script],
                                "volumes": [f"/mnt/disks/gcs/{b}:/gcs/{b}:{m}" for b, m in mounts],
                            }
                        }
                    ],
                    "computeResource": {"cpuMilli": (vcpus - 2) * 1000, "memoryMib": vcpus * 1500},
                    "maxRetryCount": 1,
                    "maxRunDuration": "14400s",
                    "volumes": [
                        {
                            "gcs": {"remotePath": b},
                            "mountPath": f"/mnt/disks/gcs/{b}",
                            "mountOptions": ["--implicit-dirs"],
                        }
                        for b, _ in mounts
                    ],
                },
            }
        ],
        "allocationPolicy": {
            "instances": [{"policy": {"machineType": machine, "bootDisk": {"type": "pd-balanced", "sizeGb": "50"}}}],
            "serviceAccount": {"email": service_account or job_sa()},
            "location": {"allowedLocations": [f"regions/{region}"]},
        },
        "logsPolicy": {"destination": "CLOUD_LOGGING"},
    }, "listing", scan_id=date)


#: A multi-region bucket location → the prefix of the regions inside it. By name, so by continent: `US` is every `us-*`
#: region; `EU` takes every `europe-*` one (London and Zurich too, which the EU multi-region stores nothing in); the
#: `northamerica-*` / `southamerica-*` regions are in none.
MULTI_REGIONS = {"US": "us-", "EU": "europe-", "ASIA": "asia-"}
#: A predefined dual-region location → its two regions (a configurable one names its own: `customPlacementConfig`).
DUAL_REGIONS = {
    "ASIA1": ("asia-northeast1", "asia-northeast2"),
    "EUR4": ("europe-north1", "europe-west4"),
    "EUR5": ("europe-west1", "europe-west2"),
    "EUR7": ("europe-west2", "europe-west3"),
    "EUR8": ("europe-west3", "europe-west6"),
    "NAM4": ("us-central1", "us-east1"),
}
#: `$BATCH_CROSS_REGION=1`: `submit_job`'s `cross_region` for a submitter with no flag of its own (the static-names and
#: interval-store runners, `scan-run task`).
CROSS_REGION_ENV = "BATCH_CROSS_REGION"
#: `$BATCH_BOOT_IMAGE`: the VM image (`batch-debian`, `batch-cos`, an image URL) `submit_job` gives every instance
#: policy that names none (`with_boot_image`). Unset, Batch picks (`batch-cos`), but for a policy with more than one
#: local SSD (`ARRAY_BOOT_IMAGE`). A pin for when Batch's default breaks something: its COS build 18867.757.30
#: (2026-12-18) lacks `/sbin/mdadm`, so a job asking for more than one local SSD gets no array, its disk unmounted (on
#: COS, `/tmp` stays a RAM tmpfs), and Batch's mount step succeeds.
BOOT_IMAGE_ENV = "BATCH_BOOT_IMAGE"
#: The image `submit_job` gives an instance policy asking for more than one local SSD that names no image, when
#: `$BATCH_BOOT_IMAGE` doesn't either (`with_array_boot_image`): Debian's installs `mdadm` at startup, so the SSDs become
#: the array the job asked for. Without it, a submitter whose env lacked the pin (cw's static-names catch-up coordinator,
#: a Cloud Scheduler body, 2026-12-30) booted COS, and its stages ran out of space on `/stage` (ENOSPC) hours later.
ARRAY_BOOT_IMAGE = "batch-debian"


def with_boot_image(spec: dict, image: str | None) -> dict:
    """`spec` with `image` as the boot disk image of each instance policy that names none (an instance template's own
    is left alone), and `$BATCH_BOOT_IMAGE` in each task group's env (unless it sets its own), so the jobs it submits
    (a compaction's fan-out helpers) are pinned as it is. A copy; `spec` itself is unchanged. No image: `spec` as is."""
    if not image:
        return spec
    out = json.loads(json.dumps(spec))
    for inst in (out.get("allocationPolicy") or {}).get("instances") or []:
        if "policy" not in inst and "instanceTemplate" in inst:
            continue
        boot = inst.setdefault("policy", {}).setdefault("bootDisk", {})
        if not boot.get("image"):
            boot["image"] = image
    for group in out.get("taskGroups") or []:
        group.setdefault("taskSpec", {}).setdefault("environment", {}).setdefault("variables", {}).setdefault(BOOT_IMAGE_ENV, image)
    return out

def local_ssds(policy: Mapping) -> int:
    """How many local SSDs an instance policy asks for (its `local-ssd` disks' GB over `LOCAL_SSD_GB`)."""
    from .scan_profile import LOCAL_SSD_GB

    return sum(int(d["newDisk"]["sizeGb"]) for d in policy.get("disks") or [] if (d.get("newDisk") or {}).get("type") == "local-ssd") // LOCAL_SSD_GB


def with_array_boot_image(spec: dict) -> tuple[dict, int]:
    """`spec` with `ARRAY_BOOT_IMAGE` as the boot disk image of each instance policy that asks for more than one local
    SSD and names no image, and how many it set. A copy when any; else `spec` itself."""
    policies = [inst["policy"] for inst in (spec.get("allocationPolicy") or {}).get("instances") or [] if "policy" in inst]
    if not any(local_ssds(p) > 1 and not (p.get("bootDisk") or {}).get("image") for p in policies):
        return spec, 0
    out = json.loads(json.dumps(spec))
    n = 0
    for inst in out["allocationPolicy"]["instances"]:
        policy = inst.get("policy")
        if policy is not None and local_ssds(policy) > 1 and not (policy.get("bootDisk") or {}).get("image"):
            policy.setdefault("bootDisk", {})["image"] = ARRAY_BOOT_IMAGE
            n += 1
    return out, n


_LOCATIONS: dict[str, dict | str] = {}


class CrossRegion(ValueError):
    """A Batch job would run outside the region of a bucket it mounts or names (`check_region`)."""


def bucket_location(bucket: str) -> dict | str:
    """`bucket`'s `location`, `locationType` and `customPlacementConfig` (`buckets.get`), or why they can't be read
    (`HTTP <status>`: no `storage.buckets.get` there, or no such bucket). One GET per bucket per process."""
    if bucket not in _LOCATIONS:
        r = session().get(f"https://storage.googleapis.com/storage/v1/b/{bucket}", params={"fields": "location,locationType,customPlacementConfig"})
        _LOCATIONS[bucket] = r.json() if r.status_code == 200 else f"HTTP {r.status_code}"
    return _LOCATIONS[bucket]


def in_location(region: str, location: Mapping) -> bool | None:
    """Whether a VM in `region` is inside a bucket's `location` (`bucket_location`): the region itself; one of a
    dual-region's two (`DUAL_REGIONS`, or its `customPlacementConfig.dataLocations`); any region of a multi-region's
    continent (`MULTI_REGIONS`). None: a multi- or dual-region code neither table knows."""
    if placed := (location.get("customPlacementConfig") or {}).get("dataLocations"):
        return region in {r.lower() for r in placed}
    code = location["location"].upper()
    if code in DUAL_REGIONS:
        return region in DUAL_REGIONS[code]
    if code in MULTI_REGIONS:
        return region.startswith(MULTI_REGIONS[code])
    return None if location.get("locationType") in ("multi-region", "dual-region") else region == code.lower()


def job_regions(spec: Mapping, region: str) -> list[str]:
    """The regions a job's VMs may run in: its `allocationPolicy.location.allowedLocations` (`regions/<r>`, or a
    `zones/<r>-<z>`'s region), else the `region` it is submitted to."""
    allowed = ((spec.get("allocationPolicy") or {}).get("location") or {}).get("allowedLocations") or []
    regions = [name.rsplit("-", 1)[0] if kind == "zones" else name for kind, _, name in (a.partition("/") for a in allowed)]
    return list(dict.fromkeys(regions)) or [region]


def mounted_buckets(spec: Mapping) -> list[str]:
    """The buckets a job's tasks mount by gcsfuse (`taskSpec.volumes[].gcs.remotePath`, a bucket or `<bucket>/<dir>`)."""
    return list(dict.fromkeys(v["gcs"]["remotePath"].split("/", 1)[0] for g in spec.get("taskGroups", [])
                              for v in g.get("taskSpec", {}).get("volumes", []) if v.get("gcs", {}).get("remotePath")))


def check_region(spec: Mapping, region: str, buckets: Sequence[str] = (), what: str = "Batch job") -> list[str]:
    """Refuse (`CrossRegion`) a job whose VMs (`job_regions`) run outside the location of a bucket it mounts
    (`mounted_buckets`) or that its submitter names (`buckets`): every byte it reads or writes there is billed as
    inter-region transfer. Returns a note per bucket it could not check (its location unreadable, or a location code
    `in_location` doesn't know). A bucket the job reaches only by URL, unnamed by its submitter, is not seen."""
    regions, notes, far = job_regions(spec, region), [], []
    for b in dict.fromkeys([*mounted_buckets(spec), *buckets]):
        location = bucket_location(b)
        if isinstance(location, str):
            notes.append(f"{what}: bucket {b}: location unreadable ({location}); its region is not checked")
            continue
        inside = [in_location(r, location) for r in regions]
        if None in inside:
            notes.append(f"{what}: bucket {b}: location {location['location']} ({location.get('locationType')}) is not one this check knows; its region is not checked")
        elif not all(inside):
            placed = (location.get("customPlacementConfig") or {}).get("dataLocations")
            far.append(f"{b} ({'+'.join(placed) if placed else location['location']})")
    if far:
        raise CrossRegion(f"{what} in {', '.join(regions)}: not in the region of its bucket(s) {', '.join(far)}. Run it beside them, or pass "
                          f"-X/--cross-region (or export {CROSS_REGION_ENV}=1) to submit it and pay for the transfer")
    return notes


#: Batch's rule for a job id (`jobs.create`'s `job_id`): at most 63 characters, a lowercase letter first, then lowercase
#: letters, digits and `-`, never ending in `-`.
JOB_ID_RE = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
#: A retried submit's first wait and its cap (each wait doubles the last), and each attempt's (connect, read) timeout,
#: in seconds.
RETRY_FIRST_S, RETRY_CAP_S, ATTEMPT_TIMEOUT_S = 5.0, 300.0, (10, 60)


class SubmitFailed(RuntimeError):
    """A retried submit (`submit_job`'s `retry_for`) still failing when its window ran out."""


def check_job_id(job_id: str) -> str:
    """`job_id`, or a `ValueError` naming Batch's rule (`JOB_ID_RE`): Batch refuses any other id with a 400, which no
    retry fixes."""
    if not JOB_ID_RE.fullmatch(job_id):
        raise ValueError(f"Batch job id {job_id!r}: at most 63 characters, a lowercase letter first, then lowercase letters, "
                         "digits and '-', not ending in '-'")
    return job_id


def stable_job_id(raw: str) -> str:
    """`raw` (e.g. `<component>-<deployment>-<gen>-<manifest>`) as a Batch id: lowercased, each run of other characters a
    `-`; past 63 characters cut, with 8 hex of the whole of `raw`'s sha256, so two long ids still differ. One id per
    thing a job makes: a resubmit (a resumed run, a retried step) meets the job already there (409, `exists_ok`)."""
    import hashlib

    raw = raw.lower()
    jid = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", raw)).strip("-")
    if len(jid) > 63:
        jid = f"{jid[:54].rstrip('-')}-{hashlib.sha256(raw.encode()).hexdigest()[:8]}"
    return check_job_id(jid)


def job_id_at(template: str, when: datetime) -> str:
    """`template` as a `strftime` format over `when` in UTC, checked (`check_job_id`): e.g. `scan-%Y%m%d` names one job
    per UTC day, so every attempt to submit that day's job, a retry's or a repeated trigger's, names the same one."""
    return check_job_id(when.astimezone(timezone.utc).strftime(template))


def check_local_ssd(spec: Mapping, what: str = "Batch job") -> None:
    """Refuse a spec whose instance policy asks for local SSD its machine can't take (`scan_profile.local_ssd_problem`:
    not whole SSDs, or a count GCE refuses for that machine). GCE refuses one only when it schedules the job, after the
    caller has waited on it (cw's drill: an n2-highmem-32 with 2 SSDs; `vm-pack`'s n2-highmem-16 with 1; 2026-11-26)."""
    from .scan_profile import local_ssd_problem

    for inst in (spec.get("allocationPolicy") or {}).get("instances") or []:
        policy = inst.get("policy") or {}
        gb = sum(int(d["newDisk"]["sizeGb"]) for d in policy.get("disks") or [] if (d.get("newDisk") or {}).get("type") == "local-ssd")
        if gb and (why := local_ssd_problem(policy.get("machineType", ""), gb)):
            raise ValueError(f"{what}: {why}")


#: A scan head's `component`: its end reaches `batch-events serve` as a scan's (`batch_events.scan_ended`: its run
#: reconciled, its thread converged), so its Batch notification alone is how it alerts (`unalerted`).
SCAN_COMPONENT = "scan"


class Unalerted(ValueError):
    """A Batch job nothing waits on (`submit_job`'s `waited=False`) whose failure would reach no one (`unalerted`)."""


def unalerted(spec: Mapping) -> str | None:
    """What keeps a job's failure from alerting anyone when nothing waits on its end, else None. Alerting takes both:
    - a `notifications` entry publishing its `JOB_STATE_CHANGED` to a Pub/Sub topic (`pubsubTopic`): the deployment's
      events topic, pushed to `dt-cloud batch-events serve` (infra `BatchEvents`), and
    - an `events` label (`append_runner.EVENTS_LABEL`) of `alert` or `catch-up`, on whose failure `batch_events`
      alerts (a compaction's own words, else its catch-all, `batch_events.catch_all`).
    A scan head (component `scan`) needs only the first: `batch_events.scan_ended` records its end."""
    from .append_runner import ALERT, CATCH_UP, EVENTS_LABEL

    labels = spec.get("labels") or {}
    missing = []
    if not any(n.get("pubsubTopic") and (n.get("message") or {}).get("type") == "JOB_STATE_CHANGED" for n in spec.get("notifications") or []):
        missing.append("Batch notifications (JOB_STATE_CHANGED to the events topic)")
    if labels.get("component") != SCAN_COMPONENT and labels.get(EVENTS_LABEL) not in (ALERT, CATCH_UP):
        missing.append(f"an `{EVENTS_LABEL}` label (`{ALERT}` or `{CATCH_UP}`)")
    return " and ".join(missing) or None


def submit_job(spec: dict, job_id: str | None = None, region: str | None = None, project: str | None = None, *,
               waited: bool, buckets: Sequence[str] = (), cross_region: bool | None = None, exists_ok: bool = False,
               retry_for: float = 0, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic) -> str:
    """POST a Batch job (in `region`, default `$BATCH_REGION`; in `project`, default `gcp_project()`); returns its short
    name (server-generated if no id).

    The one place dt-cloud creates a Batch job (`tests/test_cost_labels.py` greps for others), so the refusals are
    here, before the POST: a spec missing a required cost label on the job or its allocation policy
    (`cost_labels.check_spec`), local SSD its machine can't take (`check_local_ssd`), a job nothing waits on whose
    failure would alert no one (`Unalerted`, below), and a job outside the region of the buckets it mounts or `buckets` names (`check_region`;
    its notes go to stderr) unless `cross_region` (default `$BATCH_CROSS_REGION`) says so. `$BATCH_BOOT_IMAGE` set, an
    instance policy naming no boot image gets it (`with_boot_image`); unset, one asking for more than one local SSD gets
    `ARRAY_BOOT_IMAGE` (`with_array_boot_image`).

    `waited`, which every caller states: whether the caller (or the person running it) waits on the job's end, and so
    fails or alerts itself when the job does. A job nothing waits on (detached) alerts only through its own Batch events
    (`unalerted`), and one that can't is refused (cw's search coordinator failed seven times unseen, 2026-12-05).

    `exists_ok`: a job already named `job_id` (409) counts as submitted, and its name is returned. `retry_for` (seconds;
    needs a `job_id` and `exists_ok`): a 429 or 5xx (`RETRY_STATUS`) or a connection failure is tried again, after
    `RETRY_FIRST_S`, each wait doubling up to `RETRY_CAP_S`, until that long has passed; then `SubmitFailed`. The id is
    what makes a retry safe: an attempt whose answer was lost after Batch created the job meets that job on the next
    one (409), never starts a second. Each retried attempt is bounded (`ATTEMPT_TIMEOUT_S`). Any other refusal is raised
    at once."""
    what = f"Batch job {job_id or '(unnamed)'}"
    if retry_for and not (job_id and exists_ok):
        raise ValueError(f"{what}: a retried submit needs a job id and exists_ok: without them, a retry after a lost answer starts a second job")
    check_spec(spec, what)
    check_local_ssd(spec, what)
    spec = with_boot_image(spec, env(BOOT_IMAGE_ENV))
    spec, arrays = with_array_boot_image(spec)
    if arrays:
        print(f"note: {what}: {ARRAY_BOOT_IMAGE} for {arrays} instance polic{'y' if arrays == 1 else 'ies'} with more than one local "
              f"SSD and no boot image (Batch's COS has no mdadm; ${BOOT_IMAGE_ENV} unset)", file=sys.stderr)
    if not waited and (missing := unalerted(spec)):
        raise Unalerted(f"{what}: detached, and its failure would alert no one: it lacks {missing}. Pass waited (`dt-cloud batch "
                        "submit -w`) when a caller or a person waits on its end; else give it Batch notifications to the "
                        "deployment's events topic and an `events: alert` label (`batch_events.catch_all` alerts on its failure)")
    region = batch_region(region)
    if cross_region is None:
        cross_region = env(CROSS_REGION_ENV) == "1"
    if not cross_region:
        for note in check_region(spec, region, buckets, what):
            print(f"note: {note}", file=sys.stderr)
    url = f"https://batch.googleapis.com/v1/projects/{project or gcp_project()}/locations/{region}/jobs"
    params = {"job_id": job_id} if job_id else None
    bounded = {"timeout": ATTEMPT_TIMEOUT_S} if retry_for else {}
    deadline, wait, attempt = clock() + retry_for, RETRY_FIRST_S, 0
    while True:
        attempt += 1
        try:
            r = session().post(url, json=spec, params=params, **bounded)
        except Exception as e:  # noqa: BLE001 — only a transient failure of a retried submit is caught
            if not (retry_for and transient(e)):
                raise
            failure = f"{type(e).__name__}: {e}"
        else:
            if exists_ok and r.status_code == 409:
                print(f"note: {what} already exists: counted as submitted", file=sys.stderr)
                return job_id
            if not (retry_for and r.status_code in RETRY_STATUS):
                r.raise_for_status()
                return r.json()["name"].rsplit("/", 1)[-1]
            failure = f"HTTP {r.status_code}"
        left = deadline - clock()
        if left <= 0:
            raise SubmitFailed(f"{what}: submit failed {attempt} times over {retry_for:g}s; the last: {failure}")
        pause = min(wait, left)
        print(f"note: {what}: attempt {attempt} failed ({failure}); retrying in {pause:g}s", file=sys.stderr)
        sleep(pause)
        wait = min(wait * 2, RETRY_CAP_S)


def wait_jobs(jobs: Sequence[tuple[str, str]], interval: int = 60, log=None, clock: Callable[[], float] = time.monotonic) -> dict[str, str]:
    """Poll (name, region) Batch jobs to terminal states; returns name -> state. Each poll's state line
    (`job_watch.JobWatch`: state, time in it, tasks done) is logged and is the process's liveness detail while it
    waits (`heartbeat.set_wait`)."""
    from .heartbeat import set_wait
    from .job_watch import JobWatch, task_counts

    states: dict[str, str] = {}
    watches = {name: JobWatch(name, clock=clock) for name, _ in jobs}
    try:
        while len(states) < len(jobs):
            for name, region in jobs:
                if name in states:
                    continue
                st = batch_job(name, region=region)["status"]
                state = st.get("state", "?")
                line = watches[name].observe(state, task_counts(st.get("taskGroups") or {}))
                set_wait(name, line)
                if log:
                    log(f"[{region}] {line}")
                if state in ("SUCCEEDED", "FAILED", "DELETION_IN_PROGRESS"):
                    states[name] = state
                    set_wait(name, None)
            if len(states) < len(jobs):
                time.sleep(interval)
    finally:
        for name, _ in jobs:
            set_wait(name, None)
    return states


LIVE_STATES = ("QUEUED", "SCHEDULED", "RUNNING")


def live_labelled(jobs: Sequence[Mapping], labels: Mapping[str, str]) -> list[str]:
    """The short names of ``jobs`` carrying every one of ``labels`` and not yet in a terminal state."""
    return [j["name"].rsplit("/", 1)[-1] for j in jobs
            if j.get("status", {}).get("state") in LIVE_STATES
            and all(j.get("labels", {}).get(k) == v for k, v in labels.items())]


def cancel_job(name: str, *, region: str | None = None, project: str | None = None) -> None:
    """Delete (= cancel) the Batch job `name` in `region` (default `$BATCH_REGION`) / `project` (default `gcp_project()`)."""
    region, project = batch_region(region), project or gcp_project()
    r = session().delete(f"https://batch.googleapis.com/v1/projects/{project}/locations/{region}/jobs/{name}")
    r.raise_for_status()


def cancel_labelled(labels: Mapping[str, str], *, region: str | None = None, dry_run: bool = False, log=None) -> list[str]:
    """Delete (= cancel) every live Batch job in ``region`` (default ``$BATCH_REGION``) carrying all of ``labels``;
    returns their names. A driver killed mid-submit leaves jobs it never saw submitted: a run's own label finds them (a
    Nextflow head's session)."""
    from .gcp import batch_jobs

    region, project = batch_region(region), gcp_project()
    names = live_labelled(batch_jobs(project, region), labels)
    for n in names:
        if log:
            log(f"{'would cancel' if dry_run else 'cancelling'} {n}")
        if not dry_run:
            cancel_job(n, region=region, project=project)
    return names
