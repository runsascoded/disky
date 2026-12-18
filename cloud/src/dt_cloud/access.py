"""Incremental GCS usage-log ingest (gcs:specs/access-logs-and-cost.md § Productionize).

Google delivers hourly usage CSVs *flat* under ``usage/`` in the log bucket,
with the source bucket as a filename prefix (not a directory):

    gs://<log-bucket>/usage/<bucket>_usage_<YYYY_MM_DD_HH_MM_SS>_<id>_v0

Each run, per source bucket:

1. list names past the watermark (names embed the log hour and sort
   lexicographically per bucket, so a name watermark is a time watermark);
2. chunk new CSVs into ≤ ``max_chunk_gb`` groups;
3. per chunk: stage to local disk → parse (``disk_tree.access.parsers.gcs``)
   → lossless layer-1a parquet (zstd) → layer-2a agg shard
   (``disk_tree.access.aggregate``) → upload both → advance the watermark.

Chunks are the unit of atomicity: a crash reprocesses at most one chunk, and
re-uploads land on the same object names (idempotent). Google may deliver an
hour's file late; the state keeps an ``ingested_tail`` of recently-ingested
names and each run re-lists from ``LAG_HOURS`` before the watermark, so
stragglers inside the lag window are picked up instead of skipped.

Data-bucket layout::

    access/state/.lease                 one ingest at a time (`acquire_lease`)
    access/state/<bucket>.json          watermark + ingested tail
    access/raw/<bucket>/part-<first>--<last>.parquet    layer-1a (lossless)
    access/agg/<bucket>/part-<first>--<last>.parquet    layer-2a (tree shards)
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from .resource_monitor import monitor_resources, resource_stage

err = partial(print, file=sys.stderr)



def access_log_bucket() -> str:
    """The bucket the source buckets deliver their usage logs to (`$ACCESS_LOG_BUCKET`)."""
    from .deploy import require
    return require("ACCESS_LOG_BUCKET", what="the bucket the usage logs are delivered to")


def access_buckets() -> list[str]:
    """The buckets whose usage logs are ingested (`$ACCESS_BUCKETS`, space-separated)."""
    from .deploy import words
    return words("ACCESS_BUCKETS", what="the buckets whose usage logs to ingest (or pass -b)")

# Hours of name-time overlap re-listed each run to catch late-delivered files.
LAG_HOURS = 6

_TS_RE = re.compile(r"_usage_(\d{4}_\d{2}_\d{2}_\d{2}_\d{2}_\d{2})_")


def name_ts(basename: str) -> str | None:
    """``…_usage_2026_08_13_19_00_00_<id>_v0`` → ``2026_08_13_19_00_00``."""
    m = _TS_RE.search(basename)
    return m.group(1) if m else None


def _ts_minus_hours(ts: str, hours: int) -> str:
    t = dt.datetime.strptime(ts, "%Y_%m_%d_%H_%M_%S")
    return (t - dt.timedelta(hours=hours)).strftime("%Y_%m_%d_%H_%M_%S")


@dataclass
class Chunk:
    names: list[str]  # blob names (full paths in the log bucket)
    bytes: int


def plan_chunks(names_sizes: list[tuple[str, int]], max_chunk_bytes: int) -> list[Chunk]:
    """Greedy fixed-order packing — order is the delivery (name) order, so a
    chunk is a contiguous time span and the watermark can advance per chunk."""
    chunks: list[Chunk] = []
    cur: list[str] = []
    cur_b = 0
    for name, size in names_sizes:
        if cur and cur_b + size > max_chunk_bytes:
            chunks.append(Chunk(cur, cur_b))
            cur, cur_b = [], 0
        cur.append(name)
        cur_b += size
    if cur:
        chunks.append(Chunk(cur, cur_b))
    return chunks


LEASE_TTL_HOURS = 8


def acquire_lease(client, data_bucket: str, owner: str) -> int | None:
    """Single-writer lease over the whole ingest (atomic create-if-absent).

    Two concurrent ingests would race the per-bucket watermarks and cut
    different chunk spans over the same CSVs → double-counted rows under
    different part names. The hourly poller, a scan's `access-ingest` step and
    any manual/backfill run all take this lease; a held one makes the newcomer
    skip (exit 0), and a crashed holder's lease is stolen after its TTL.
    """
    from google.api_core.exceptions import NotFound, PreconditionFailed

    blob = client.bucket(data_bucket).blob("access/state/.lease")
    body = json.dumps(
        {
            "owner": owner,
            "expires": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=LEASE_TTL_HOURS)).isoformat(
                timespec="seconds"
            ),
        }
    )
    for _ in range(2):
        try:
            blob.upload_from_string(body, content_type="application/json", if_generation_match=0)
            return blob.generation
        except PreconditionFailed:
            blob.reload()
            cur = json.loads(blob.download_as_bytes())
            if dt.datetime.fromisoformat(cur["expires"]) > dt.datetime.now(dt.timezone.utc):
                err(f"ingest lease held by {cur.get('owner')} until {cur['expires']} — skipping")
                return None
            try:  # expired: steal (generation-matched delete, then retry the create)
                blob.delete(if_generation_match=blob.generation)
            except (PreconditionFailed, NotFound):
                pass
    return None


def release_lease(client, data_bucket: str, generation: int | None = None) -> None:
    """Drop the lease: only ours (`generation`, as `acquire_lease` returned it), never one a later holder took after
    ours expired; gone already is fine."""
    from google.api_core.exceptions import NotFound, PreconditionFailed

    try:
        client.bucket(data_bucket).blob("access/state/.lease").delete(if_generation_match=generation)
    except (NotFound, PreconditionFailed):
        pass


def _state_blob(client, data_bucket: str, bucket: str):
    return client.bucket(data_bucket).blob(f"access/state/{bucket}.json")


def load_state(client, data_bucket: str, bucket: str) -> dict:
    b = _state_blob(client, data_bucket, bucket)
    if not b.exists():
        return {"watermark": None, "ingested_tail": []}
    return json.loads(b.download_as_bytes())


def save_state(client, data_bucket: str, bucket: str, watermark: str, tail: list[str]) -> None:
    _state_blob(client, data_bucket, bucket).upload_from_string(
        json.dumps(
            {
                "watermark": watermark,
                "ingested_tail": sorted(tail),
                "updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            },
            indent=2,
        )
        + "\n",
        content_type="application/json",
    )


@dataclass
class Pending:
    """One bucket's listing from ``watermark − LAG_HOURS``: the CSVs needing ingest (``todo``, names + sizes) and the
    newest delivery time over everything listed (``newest``, ingested or not; `None`: nothing listed)."""
    todo: list[tuple[str, int]]
    newest: dt.datetime | None


def list_new(client, log_bucket: str, bucket: str, state: dict) -> list[tuple[str, int]]:
    """`pending`'s ``todo``."""
    return pending(client, log_bucket, bucket, state).todo


def pending(client, log_bucket: str, bucket: str, state: dict) -> Pending:
    """Names (with sizes) needing ingest: everything past the watermark, plus any straggler inside the lag window not
    in the ingested tail; and the newest `time_created` listed.

    The watermark's own CSV stays in ``usage/`` until a later watermark sweeps it (`sweep_ingested` moves only names
    below ``watermark − LAG_HOURS``), so a bucket whose logs still arrive always lists something here: ``newest`` is
    its last delivery, the stalled-delivery check's input."""
    prefix = f"usage/{bucket}_usage_"
    wm = state.get("watermark")
    start = None
    if wm:
        wm_ts = name_ts(wm)
        if wm_ts:
            start = prefix + _ts_minus_hours(wm_ts, LAG_HOURS)
    done = set(state.get("ingested_tail") or [])
    out = []
    newest = None
    for b in client.list_blobs(log_bucket, prefix=prefix, start_offset=start):
        created = b.time_created
        if created is not None and (newest is None or created > newest):
            newest = created
        base = b.name.rsplit("/", 1)[-1]
        if base in done:
            continue
        # Remaining names are either past the watermark (new) or inside the
        # lag window but missing from the tail (a late-delivered straggler);
        # both get ingested.
        out.append((b.name, int(b.size or 0)))
    out.sort()
    return Pending(out, newest)


def sweep_ingested(
    client,
    log_bucket: str,
    bucket: str,
    watermark: str | None,
    workers: int = 16,
    lag_hours: int = LAG_HOURS,
) -> int:
    """Move fully-ingested CSVs out of ``usage/`` into ``ingested/``, where a
    7d ``matchesPrefix`` lifecycle rule deletes them (the copy resets the
    object's age clock, so that's 7 days *after conversion*, not delivery).

    Sweeps every name strictly below the lag-window floor (watermark −
    ``lag_hours``) — exactly the set ``list_new`` will never re-list, so sweep
    and ingest can never disagree about a file. A file delivered *ultra*-late
    (name-ts below the floor by the time it lands) is already permanently
    skipped by ingest; sweeping it just moves its deletion from the bucket-wide
    30d backstop to the 7d TTL. Self-healing: a crash mid-sweep leaves files in
    ``usage/`` for the next run; a crash between copy and delete just re-copies.

    ``lag_hours=0`` sweeps everything through the watermark inclusive, which is
    the cutover step to the list-based drain: the drain's work list is "in
    ``usage/`` and not yet an L0 shard", so any CSV the polled path ingested has
    to leave ``usage/`` before the drain starts, or it gets ingested a second
    time. Only safe once the polled ingest has stopped for good.

    Archive copies pin the listed source generation and use bounded retries. A source is deleted only after
    its copy succeeds, with the same generation guard; an already-deleted source generation is complete.
    """
    from concurrent.futures import ThreadPoolExecutor

    wm_ts = name_ts(watermark or "")
    if not wm_ts:
        return 0
    prefix = f"usage/{bucket}_usage_"
    # end_offset is exclusive, so lag_hours=0 needs a nudge past the watermark
    # itself; '`' is the byte just above '_', the separator that follows a stamp.
    floor = prefix + (f"{wm_ts}`" if lag_hours <= 0 else _ts_minus_hours(wm_ts, lag_hours))
    blobs = list(client.list_blobs(log_bucket, prefix=prefix, end_offset=floor))
    if not blobs:
        return 0
    from google.api_core.exceptions import NotFound
    from google.cloud.storage.retry import DEFAULT_RETRY

    bkt = client.bucket(log_bucket)

    def move(blob) -> None:
        generation = blob.generation
        if generation is None:
            raise ValueError(f"usage log has no listed generation: {blob.name}")
        base = blob.name.rsplit("/", 1)[-1]
        # A fixed source generation makes retrying this archive key content-idempotent. The SDK's default
        # conditional copy retry does not recognize `sourceGeneration`, so select its bounded retry explicitly.
        bkt.copy_blob(
            blob,
            bkt,
            f"ingested/{base}",
            source_generation=generation,
            retry=DEFAULT_RETRY,
        )
        try:
            blob.delete(if_generation_match=generation)
        except NotFound:
            # The copy succeeded; a lost delete response or another cleanup already removed this generation.
            pass

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(move, blobs))
    err(f"[{bucket}] swept {len(blobs)} ingested CSVs → ingested/ (7d TTL)")
    return len(blobs)


# Above this, upload in parallel chunks instead of one stream. The job's
# compute is us-central1 while the data bucket is us-east1, and a single
# stream over that RTT measured ~61 MB/s (3.3 GB of layer-1a took 53s, ~37%
# of total ingest wall time). Chunked upload is the standard remedy for a
# latency-bound transfer; it also helps once the buckets are colocated.
PARALLEL_UPLOAD_MIN_BYTES = 64 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 32 * 1024 * 1024


def upload_blob(blob, local: Path, workers: int = 16) -> None:
    """Upload ``local`` to ``blob``, in parallel chunks when it's big enough.

    Falls back to a single stream on any failure of the chunked path: XML
    multipart upload needs ``storage.multipartUploads.*`` and a compatible
    library version, and a slow upload beats a failed ingest.
    """
    from google.cloud.storage import transfer_manager

    size = local.stat().st_size
    if size >= PARALLEL_UPLOAD_MIN_BYTES:
        try:
            # Threads, not the default process pool: the work is socket writes
            # (concurrency over RTT is the whole point), and process workers
            # re-import __main__ in each child — fragile under a container
            # entrypoint, and it hard-fails outright when __main__ isn't a file.
            transfer_manager.upload_chunks_concurrently(
                str(local), blob, chunk_size=UPLOAD_CHUNK_BYTES, max_workers=workers,
                worker_type=transfer_manager.THREAD,
            )
            return
        except Exception as e:
            err(f"chunked upload of {blob.name} failed ({type(e).__name__}: {e}); retrying single-stream")
    blob.upload_from_filename(str(local), timeout=600)


def _span_name(first: str, last: str) -> str:
    a = name_ts(first.rsplit("/", 1)[-1]) or "unknown"
    b = name_ts(last.rsplit("/", 1)[-1]) or "unknown"
    return f"part-{a}--{b}"


def ingest_bucket(
    client,
    bucket: str,
    log_bucket: str,
    data_bucket: str,
    stage_dir: Path,
    memory_limit: str,
    max_chunk_bytes: int,
    workers: int = 16,
    max_chunks: int | None = None,
) -> dict:
    """Ingest all new usage CSVs for one source bucket. Returns stats, with ``newest_delivery`` (ISO, or `None`): the
    newest CSV delivery listed, the stalled-delivery check's input.

    Nothing pending is the hourly poller's common case: a state read and a listing or two, and no DuckDB."""
    state = load_state(client, data_bucket, bucket)
    found = pending(client, log_bucket, bucket, state)
    todo = found.todo
    newest = found.newest.isoformat(timespec="seconds") if found.newest else None
    if not todo:
        err(f"[{bucket}] up to date (watermark {state.get('watermark')})")
        sweep_ingested(client, log_bucket, bucket, state.get("watermark"), workers=workers)
        return {"bucket": bucket, "files": 0, "bytes": 0, "chunks": 0, "rows": 0, "newest_delivery": newest}

    import duckdb
    from google.cloud.storage import transfer_manager

    from disk_tree.access.aggregate import aggregate_access
    from disk_tree.access.parsers import parser_for
    from disk_tree.access.parsers.gcs import DEDUPE_WARN_FRACTION, dropped_fraction
    from disk_tree.access.read_sizes import aggregate_read_sizes

    chunks = plan_chunks(todo, max_chunk_bytes)
    if max_chunks is not None:
        chunks = chunks[:max_chunks]
    total_b = sum(c.bytes for c in chunks)
    err(f"[{bucket}] {sum(len(c.names) for c in chunks)} files / {total_b / 1e9:.1f} GB in {len(chunks)} chunk(s)")

    log_bkt = client.bucket(log_bucket)
    data_bkt = client.bucket(data_bucket)
    tail = set(state.get("ingested_tail") or [])
    watermark = state.get("watermark")
    n_rows_total = 0

    for ci, chunk in enumerate(chunks):
        resource_stage("stage-csv", bucket=bucket, chunk=ci + 1, chunks=len(chunks), input_bytes=chunk.bytes)
        csv_dir = stage_dir / bucket / "csv"
        if csv_dir.exists():
            shutil.rmtree(csv_dir)
        csv_dir.mkdir(parents=True, exist_ok=True)
        err(f"[{bucket}] chunk {ci + 1}/{len(chunks)}: {len(chunk.names)} files, {chunk.bytes / 1e9:.1f} GB — staging")
        results = transfer_manager.download_many_to_path(
            log_bkt,
            chunk.names,
            destination_directory=str(csv_dir),
            max_workers=workers,
        )
        failed = [(n, r) for n, r in zip(chunk.names, results) if isinstance(r, Exception)]
        if failed:
            for n, r in failed[:5]:
                err(f"[{bucket}] stage FAILED {n}: {r}")
            raise RuntimeError(f"{len(failed)}/{len(chunk.names)} downloads failed for {bucket}")

        span = _span_name(chunk.names[0], chunk.names[-1])
        raw_local = stage_dir / bucket / f"{span}.raw.parquet"
        agg_local = stage_dir / bucket / f"{span}.agg.parquet"
        sizes_local = stage_dir / bucket / f"{span}.sizes.parquet"
        con = duckdb.connect()
        con.execute(f"SET memory_limit = '{memory_limit}'")
        con.execute("SET preserve_insertion_order = false")
        # Half the cores: the parquet writer keeps per-thread row-group
        # buffers in flight, and 16 threads' worth blew a 24GB cap on a
        # row-heavy chunk (2026-08-23) that byte-similar chunks survived.
        con.execute(f"SET threads = {int(os.environ.get('DUCKDB_THREADS_ACCESS', max(4, (os.cpu_count() or 8) // 2)))}")
        tmp = stage_dir / bucket / ".duckdb-tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        con.execute(f"SET temp_directory = '{tmp}'")

        resource_stage("parse-csv", bucket=bucket, chunk=ci + 1, chunks=len(chunks))
        rel = parser_for("gcs")(f"{csv_dir}/usage/*", store="gcs", con=con)
        rel.write_parquet(str(raw_local), compression="zstd")
        n_rows = con.execute(f"SELECT COUNT(*) FROM read_parquet('{raw_local}')").fetchone()[0]
        n_rows_total += n_rows
        # Rows-in vs rows-out — see disk_tree.access.parsers.gcs.dropped_fraction.
        # This chunk-wide parse is the *worse* case for a bad dedupe key, since
        # duplicates are hunted across ~16 CSVs rather than within one.
        n_in, dropped = dropped_fraction(con, n_rows)
        if dropped > DEDUPE_WARN_FRACTION:
            err(
                f"[{bucket}] WARNING chunk {ci + 1}: dedupe dropped "
                f"{n_in - n_rows:,}/{n_in:,} rows ({dropped:.1%}) — expected <"
                f"{DEDUPE_WARN_FRACTION:.0%}; suspect the dedupe key, not the data"
            )
        raw_rel = f"(SELECT * FROM read_parquet('{raw_local}'))"
        resource_stage("access-aggregate", bucket=bucket, chunk=ci + 1, chunks=len(chunks), rows=n_rows)
        stats = aggregate_access(con, raw_rel, str(agg_local))
        # Layer-2b must read 1a, not 2a: 2a has already summed bytes_out across
        # requests, and the per-request size distribution can't be recovered.
        resource_stage("read-size-aggregate", bucket=bucket, chunk=ci + 1, chunks=len(chunks), rows=n_rows)
        sizes = aggregate_read_sizes(con, raw_rel, str(sizes_local))
        con.close()
        err(
            f"[{bucket}] chunk {ci + 1}: {n_rows:,} rows → {raw_local.stat().st_size / 1e9:.2f} GB raw, "
            f"{stats['paths_out']:,} paths / {stats['hours']} hour(s) agg, "
            f"{sizes['rows']:,} read-size rows / {sizes['prefixes']:,} prefixes"
        )

        # Upload both, then (and only then) advance the watermark — a crash
        # in between reprocesses this chunk onto the same object names.
        resource_stage("upload", bucket=bucket, chunk=ci + 1, chunks=len(chunks))
        for local, kind in ((raw_local, "raw"), (agg_local, "agg"), (sizes_local, "sizes")):
            blob = data_bkt.blob(f"access/{kind}/{bucket}/{span}.parquet")
            upload_blob(blob, local, workers=workers)
            local.unlink()
        shutil.rmtree(csv_dir)

        bases = [n.rsplit("/", 1)[-1] for n in chunk.names]
        watermark = max(watermark or "", *bases)
        wm_ts = name_ts(watermark)
        floor = _ts_minus_hours(wm_ts, LAG_HOURS) if wm_ts else ""
        tail |= set(bases)
        tail = {t for t in tail if (name_ts(t) or "") >= floor}
        save_state(client, data_bucket, bucket, watermark, sorted(tail))

    sweep_ingested(client, log_bucket, bucket, watermark, workers=workers)

    return {
        "bucket": bucket,
        "files": sum(len(c.names) for c in chunks),
        "bytes": total_b,
        "chunks": len(chunks),
        "rows": n_rows_total,
        "newest_delivery": newest,
    }


#: A logged bucket with no CSV delivered for this long is "stalled": its logging is off, or GCS delivery stopped.
#: GCS delivers a CSV per bucket-hour (empty hours included), ~9–16.5 h after the hour (specs/access-log-freshness.md).
STALL_HOURS = 24.0


def stalled(results: list[dict], now: dt.datetime, stall_hours: float = STALL_HOURS) -> list[str]:
    """The buckets in ``results`` (`ingest_bucket`'s stats) whose newest delivery is more than ``stall_hours`` before
    ``now``, or that list no CSV at all."""
    cut = now - dt.timedelta(hours=stall_hours)
    return [
        r["bucket"] for r in results
        if r["newest_delivery"] is None or dt.datetime.fromisoformat(r["newest_delivery"]) < cut
    ]


def _stalled_blob(client, data_bucket: str):
    return client.bucket(data_bucket).blob("access/state/stalled.json")


def newly_stalled(client, data_bucket: str, checked: list[str], late: list[str], now: dt.datetime) -> list[str]:
    """The buckets in ``late`` that weren't stalled at the previous run: the stalls to alert on, each once. The set is
    kept in ``access/state/stalled.json`` (rewritten only when it changes); a bucket not in ``checked`` keeps its
    recorded state. A bucket that stays stalled is still reported each run (`ingest`'s ``stalled``), not alerted again:
    GCS writes a usage CSV only for an hour with requests, so a quiet bucket (gcs's empty `marin-us-west1`, 2026-12-17:
    31 h between deliveries) reads as stalled until its next request, and an hourly alert repeated it every hour."""
    blob = _stalled_blob(client, data_bucket)
    prev = json.loads(blob.download_as_bytes())["stalled"] if blob.exists() else []
    cur = sorted((set(prev) - set(checked)) | set(late))
    if cur != sorted(prev):
        for b in sorted((set(prev) & set(checked)) - set(late)):
            err(f"[{b}] delivery resumed")
        blob.upload_from_string(
            json.dumps({"stalled": cur, "updated": now.isoformat(timespec="seconds")}, indent=2) + "\n",
            content_type="application/json",
        )
    return [b for b in late if b not in prev]


@monitor_resources(prefix="ACCESS_RESOURCE")
def ingest(
    buckets: tuple[str, ...],
    log_bucket: str,
    data_bucket: str,
    stage_dir: Path,
    memory_limit: str,
    max_chunk_gb: float,
    workers: int,
    max_chunks: int | None = None,
    parallel: int = 1,
    stall_hours: float = STALL_HOURS,
    now: dt.datetime | None = None,
) -> dict:
    """Every bucket's new CSVs, under the deployment's lease (`acquire_lease`).

    Returns ``{"lease": "taken" | "held", "buckets": [<ingest_bucket stats>], "stalled": [<bucket>], "newly_stalled":
    [<bucket>]}`` (``newly_stalled``: those not stalled at the previous run, `newly_stalled`). A held lease returns at
    once, the lists empty (the holder reports them): the hourly poller's overlap case.

    ``parallel`` > 1 ingests that many buckets at once (threads; each bucket's DuckDB takes ``memory_limit``, so the
    peak is ``parallel`` × it): the fan-out when a backlog builds. Buckets are independent (per-bucket state, stage
    dirs and output names), so the one lease covers them all. A failed bucket doesn't stop the others; the first
    failure is re-raised once they finish, after the lease is released."""
    import contextvars
    import signal
    import socket

    from google.cloud import storage

    client = storage.Client()
    owner = os.environ.get("BATCH_JOB_UID") or f"{socket.gethostname()}:{os.getpid()}"
    gen = acquire_lease(client, data_bucket, owner)
    if gen is None:
        return {"lease": "held", "buckets": [], "stalled": [], "newly_stalled": []}

    def one(b: str) -> dict:
        resource_stage("bucket", bucket=b)
        return ingest_bucket(
            client,
            b,
            log_bucket=log_bucket,
            data_bucket=data_bucket,
            stage_dir=stage_dir,
            memory_limit=memory_limit,
            max_chunk_bytes=int(max_chunk_gb * 1e9),
            workers=workers,
            max_chunks=max_chunks,
        )

    # A TERM (a cancelled or preempted Batch task, a Nextflow head stopping its tasks) unwinds through the `finally`
    # below, so the lease is released, not held for its TTL (gcs 2026-10-17: a stopped run's lease made the next
    # ingest skip).
    def _term(sig, frame):  # noqa: ANN001
        raise SystemExit(128 + sig)

    prev = signal.signal(signal.SIGTERM, _term)
    out: list[dict] = []
    failures: list[Exception] = []
    try:
        if parallel <= 1 or len(buckets) <= 1:
            out = [one(b) for b in buckets]
        else:
            from concurrent.futures import ThreadPoolExecutor

            pool = ThreadPoolExecutor(max_workers=parallel, thread_name_prefix="access-ingest")
            try:
                futs = [pool.submit(contextvars.copy_context().run, one, b) for b in buckets]
                for b, f in zip(buckets, futs):
                    try:
                        out.append(f.result())
                    except Exception as e:  # noqa: BLE001 — re-raised below, once every bucket has had its run
                        err(f"[{b}] ingest FAILED: {type(e).__name__}: {e}")
                        failures.append(e)
            except BaseException as e:
                # A TERM mid-fan-out: the worker threads can't be interrupted, and an interpreter exit would join them
                # (each still writing its bucket's chunk) after the lease is gone. Release, then end the process now.
                pool.shutdown(wait=False, cancel_futures=True)
                signal.signal(signal.SIGTERM, prev)
                release_lease(client, data_bucket, gen)
                os._exit(e.code if isinstance(e, SystemExit) and isinstance(e.code, int) else 1)
            pool.shutdown()
        # under the lease: the stalled set's writer is the run holding it
        now = now or dt.datetime.now(dt.timezone.utc)
        late = stalled(out, now, stall_hours)
        new = newly_stalled(client, data_bucket, [r["bucket"] for r in out], late, now)
    finally:
        signal.signal(signal.SIGTERM, prev)
        release_lease(client, data_bucket, gen)
    if failures:
        raise failures[0]
    done = [r for r in out if r["files"]]
    err(
        "access ingest done: "
        + (", ".join(f"{r['bucket']}: {r['files']}f/{r['bytes'] / 1e9:.0f}GB" for r in done) if done else "all up to date")
    )
    for r in out:
        if r["bucket"] in late:
            err(f"[{r['bucket']}] STALLED: no usage CSV delivered in {stall_hours:g} h (newest: {r['newest_delivery'] or 'none listed'})")
    return {"lease": "taken", "buckets": out, "stalled": late, "newly_stalled": new}
