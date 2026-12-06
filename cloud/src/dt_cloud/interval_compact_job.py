"""A due interval-store compaction as its own Batch job, for the one-machine path (`interval-store add -J PROFILE`).

The one-machine `add` compacts in its own process when the policy fires: on cw that held the scan's interval step for an
hour every 32nd scan, its time growing with the store toward the step's timeout. With `-J`, `add` appends and carries as
before, then hands the compaction to the staged path's machinery:

- the job: `append_runner.job_spec`'s (stage `compact`: STANDARD, `LONG_RUN_S`; the profile's machine and local SSD for
  that stage; the R2 copy's credentials when the store is on R2), labelled `upkeep: fold`, its run recorded on `/scans`
  (`append_runner.record_job_env`), and with the profile's `events_topic` its end posted to `batch-events serve`
  (`events: alert`: a failed compaction is an alert of its own, the scan isn't failed by it);
- its task: `interval-store compact` (`interval_local.compact_cmd`): `append_runner.run_compaction` over the store,
  the generation mirrored onto the job's disk, `compact_store`'s publish and its superseded rule, the predecessors' prune;
- the compaction lease (`append_runner.compaction_lease`), here beside the store (`<store>/interval-store/
  compacting.lease.json`; the staged path keeps it in its scratch bucket): written for the job before it is submitted
  (`holder` its id, `COMPACT_START_S` to start, released early when Batch says the job ended), adopted by the job, held
  until it publishes. `add -J` exits `COMPACTING` without appending while a live compaction holds it, as the staged
  append waits (`Runner.wait_compaction`): the deferred scans go in with the next `add`, onto the successor.

One job per generation and newest manifest (`job_id`): a resubmit meets the job already there (409), and the lease
refuses a second while one is live. Opt-in per deployment (`options.interval-store.compact_job` in its scan profile);
without `-J`, `add` compacts in place as before.
"""
from __future__ import annotations

import json
import os
import shlex
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from . import append_runner as ar
from .blobstore import gs_bucket, scheme, store_url
from .interval_store import PREFIX
from .static_names import err
from .static_profile import Profile, from_mapping

#: The jobs' cost label and `batch-events` component (`interval_append.COMPONENT`'s).
COMPONENT = "interval-store"
#: The job's Batch `stage` label: the staged path's compaction stage (STANDARD, `LONG_RUN_S`; `machines` / `ssd_gbs` key).
STAGE = "compact"
#: Over the profile's `image`: the scan's own (`$JOB_IMAGE`, digest-pinned), so the job runs the code that appended.
IMAGE_ENV = "INTERVAL_STORE_IMAGE"
#: Where `add -J` writes what it did about a due compaction (`submit`'s record), for the scan step's note.
OUT_ENV = "DT_COMPACT_OUT"
#: The job's work dir (its local SSD).
WORK = "/stage/iv"
#: How long a submit is retried through 429s, 5xx and dropped connections (`batch.submit_job`'s `retry_for`).
SUBMIT_RETRY_S = 300
#: What the job's profile must name.
REQUIRED = ("name", "project", "region", "image", "sa", "bucket")
#: `add -J`'s exit status when the scans are appended and published but the due compaction's job couldn't be submitted
#: (`submit`'s `error`): not a failed append; the next `add -J` that finds it due submits it.
NOT_SUBMITTED = 7


def lease_url(store_root: str) -> str:
    """The compaction lease beside the store: `<store>/interval-store/compacting.lease.json`."""
    return f"{store_url(store_root).rstrip('/')}/{PREFIX}/{ar.COMPACT_LEASE}"


def lease(store_root: str) -> ar.LeaseFile:
    """`lease_url`'s `LeaseFile` (`append_runner.lease_file`: GCS, R2 / S3, or a local path)."""
    return ar.lease_file(lease_url(store_root))


def load(path: str, environ: Mapping[str, str] | None = None) -> Profile:
    """The job's profile: a JSON file of `static_profile.Profile` fields: `name` (the deployment, in the job id),
    `project`, `region`, `image`, `sa`, `bucket` (and `scratch`: the GCS buckets its task mounts, read-only; their
    region is checked against the job's), `machine` / `ssd_gb` (or `machines` / `ssd_gbs` `compact`), `compact_jobs`
    (`-j`), for an R2 store `r2_bucket` / `r2_secrets` (/ `r2_sa`), `record_secrets`, `events_topic`. `$INTERVAL_STORE_IMAGE`
    (in `environ`) over its `image`."""
    env = os.environ if environ is None else environ
    p = from_mapping(json.loads(Path(path).read_text()))
    if image := (env.get(IMAGE_ENV) or "").strip():
        p = replace(p, image=image)
    if missing := [f for f in REQUIRED if getattr(p, f) in (None, "", ())]:
        raise SystemExit(f"interval store: the compaction job's profile {path} names no {', '.join(missing)}")
    for f in ("bucket", "scratch"):
        if getattr(p, f) and gs_bucket(getattr(p, f)) is None:
            raise SystemExit(f"interval store: the compaction job mounts GCS buckets; its profile's {f} {getattr(p, f)!r} isn't one")
    return p


def job_id(deployment: str, gen: str, manifest: str) -> str:
    """`iv-compact-<deployment>-<gen>-<manifest stem>` (`batch.stable_job_id`): one job per generation and newest manifest."""
    from .batch import stable_job_id

    stem = manifest.rsplit("/", 1)[-1].removesuffix(".json")
    return stable_job_id(f"iv-compact-{deployment}-{gen}-{stem}")


def command(p: Profile, store_root: str, gen: str, *, policy: ar.Policy, force: bool, grace_s: float, rg_rows: int) -> str:
    """The task: `interval-store compact` over `store_root`'s generation `gen`, on the job's disk, its DuckDB sized to the
    stage's machine (`duckdb_args`). An R2 store's endpoint and key reach blobfs (and the lease's boto3) from the R2
    copy's env (`job_spec`'s `r2`)."""
    args = ["dt-cloud", "interval-store", "compact", "-o", store_root, "-g", gen, "-C", str(policy), "-G", str(int(grace_s)),
            "-j", str(p.compact_jobs), "-r", str(rg_rows), "-w", WORK, *(["-K"] if force else []), *ar.duckdb_args(p.machine_for(STAGE))]
    r2 = ('export DISKY_R2_ENDPOINT_URL="$R2_ENDPOINT" AWS_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID" '
          'AWS_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY" AWS_DEFAULT_REGION=auto; ') if scheme(store_url(store_root)) == "r2" else ""
    return f"set -euo pipefail; {r2}mkdir -p {WORK} && dt-cloud image-sha >&2 && exec {shlex.join(args)}"


def job_spec(p: Profile, jid: str, store_root: str, gen: str, *, policy: ar.Policy, force: bool, grace_s: float, rg_rows: int,
             environ: Mapping[str, str], log: Callable[[str], None] = err) -> dict:
    """The compaction's Batch job: the staged path's (`append_runner.job_spec`, stage `compact`), `upkeep: fold`, its
    run's record (`record_job_env`), and with `events_topic` its end to `batch-events serve` as an alert."""
    from .interval_append import with_events

    r2 = scheme(store_url(store_root)) == "r2"
    p = replace(p, gen=gen)  # the job's `gen` label: the generation it compacts (`batch-events`' alert names it)
    spec = ar.job_spec(p, jid, 1, [command(p, store_root, gen, policy=policy, force=force, grace_s=grace_s, rg_rows=rg_rows)],
                       stage=STAGE, purpose="interval-store", component=COMPONENT, scratch=bool(p.scratch), r2=r2)
    spec = ar.record_job_env(p, jid, ar.upkeep(spec, "fold"), environ, log)
    return with_events(spec, p.events_topic, ar.ALERT, None) if p.events_topic else spec


def submit(p: Profile, store_root: str, gen: str, manifest: str, why: str, *, policy: ar.Policy, force: bool = False,
           grace_s: float = ar.GRACE_S, rg_rows: int, environ: Mapping[str, str] | None = None,
           now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), ended: Callable[[str, str], str | None] | None = None,
           backend=None, log: Callable[[str], None] = err) -> dict:
    """Submit generation `gen`'s compaction (`why`: the policy's reason; `manifest`: its newest) as its own job,
    not waited on. The compaction lease is written for the job first (as the staged path's `compact_stage` does): none
    is submitted while a live compaction holds it. Returns `{job, region, gen, manifest, why}` with `submitted` (the
    job, or one of its id already there), else `held` (who holds the lease) or `error` (the backend refused it, or kept
    failing past `SUBMIT_RETRY_S`: the lease released, so the next due append submits it)."""
    from .job_backend import resolve

    environ = dict(os.environ if environ is None else environ)
    jid = job_id(p.name, gen, manifest)
    spec = job_spec(p, jid, store_root, gen, policy=policy, force=force, grace_s=grace_s, rg_rows=rg_rows, environ=environ, log=log)
    out = {"job": jid, "region": p.region, "gen": gen, "manifest": manifest, "why": why}
    take = ar.CoordinatorLease(lease(store_root), holder=jid, now=now, ttl_s=ar.COMPACT_START_S, extra=ar.compaction_extra(gen),
                               what="compaction lease", log=log, region=p.region, ended=ended or ar.job_ended(p.project), fallback_region=p.region)
    try:
        take.take()
    except ar.Busy as e:
        log(f"compact {gen}: {e}: not submitting another")
        return {**out, "submitted": False, "held": ar.busy_record(e)}
    buckets = [b for b in (gs_bucket(p.bucket), gs_bucket(p.scratch) if p.scratch else None) if b]
    try:
        # not waited on: its failure alerts only through the profile's `events_topic` (`job_spec`)
        (backend or resolve(region=p.region, project=p.project)).submit(spec, jid, waited=False, buckets=buckets, exists_ok=True,
                                                                        retry_for=SUBMIT_RETRY_S)
    except BaseException as e:
        # no job will adopt it: appends would wait out its `COMPACT_START_S` (`compaction_holds` asks no backend)
        take.release()
        if not isinstance(e, Exception):
            raise
        log(f"compact {gen}: job {jid} not submitted ({type(e).__name__}: {e}); the next due append submits it")
        return {**out, "submitted": False, "error": f"{type(e).__name__}: {e}"}
    log(f"compact {gen}: job {jid} [{p.region}] submitted ({why}); it holds the compaction lease until it publishes {ar.next_gen(gen)}")
    return {**out, "submitted": True}


def write_out(doc: dict, environ: Mapping[str, str] | None = None) -> None:
    """`doc` (`submit`'s) to `$DT_COMPACT_OUT`, when set: the scan step's note names the job."""
    if out := (os.environ if environ is None else environ).get(OUT_ENV):
        Path(out).write_text(json.dumps(doc) + "\n")
