"""Mine the W&B API for run metadata used in storage attribution.

One row per run across every project of an entity: identity (username +
display name), timestamps, and any ``gs://`` paths found in the run config
(with the config key that held them, so writer-ish keys — ``output_path``,
``save_*`` — can be distinguished from reader keys like ``checkpoint_path``).

Requires ``WANDB_API_KEY`` (read from the environment by the wandb SDK) and
the ``wandb`` extra (``uv sync --extra wandb``).
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

err = partial(print, file=sys.stderr)

_GS_RE = re.compile(r"gs://[a-zA-Z0-9._-]+/[^\s\"'`,)}\]]*")


def _gs_paths(obj, key: str = "") -> list[tuple[str, str]]:
    """(config_key, gs_path) pairs anywhere in a nested config value."""
    out: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.extend(_gs_paths(v, k))
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out.extend(_gs_paths(v, key))
    elif isinstance(obj, str) and "gs://" in obj:
        out.extend((key, m) for m in _GS_RE.findall(obj))
    return out


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)


# wandb's Runs paginator retains every fetched Run (config included) for the
# lifetime of the collection — a project with tens of thousands of large-config
# runs OOMs the process (observed twice on the `marin` project, wedging a 61GB
# node). Bound memory by time-bisecting any window with more runs than this:
# each window is a fresh Runs object that goes out of scope after collection.
WINDOW_MAX_RUNS = 2000

# Windows are fixed intervals of run creation time, so a part's name means the
# same window in every mine and on every machine: blocks of ``BLOCK`` from
# ``ROOT_SINCE`` (the first ends 2030-03-20), each halved while it holds more
# than ``WINDOW_MAX_RUNS`` runs. A mine covers every block that has begun, so
# there is no end date to move.
ROOT_SINCE = "2019-01-01T00:00:00"
BLOCK = timedelta(days=4096)

# A part is final once it was mined this long after its window ended: no run
# created later can fall inside the window. Earlier, it's re-mined.
CLOSE_GRACE = timedelta(hours=1)

# Parquet metadata key: when a part's query ran (the mine's start, UTC).
MINED_AT = b"disky.mined_at"


def _utc(ts: str) -> datetime:
    t = datetime.fromisoformat(ts)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _mid(lo: str, hi: str) -> str:
    t0, t1 = datetime.fromisoformat(lo), datetime.fromisoformat(hi)
    return (t0 + (t1 - t0) / 2).isoformat(timespec="seconds")


def root_windows(now: datetime) -> list[tuple[str, str]]:
    """The blocks that have begun by ``now``, oldest first."""
    out = []
    lo = _utc(ROOT_SINCE)
    while lo < now:
        out.append((_iso(lo), _iso(lo + BLOCK)))
        lo += BLOCK
    return out


def window_edges(depth: int = 4, now: datetime | None = None) -> list[str]:
    """The bisection-tree edges at ``depth`` across every begun block:
    consecutive pairs are ``--since/--until`` ranges for parallel workers,
    whose part names match any other mine's."""
    edges: list[str] = []
    for lo, hi in root_windows(now or datetime.now(timezone.utc)):
        level = [lo, hi]
        for _ in range(depth):
            out = [level[0]]
            for a, b in zip(level, level[1:]):
                out += [_mid(a, b), b]
            level = out
        edges += level[1:] if edges else level
    return edges


def _is_closed(part: Path, hi: str) -> bool:
    """Whether ``part`` already holds every run its window ever will: its
    recorded mine time is ``CLOSE_GRACE`` past ``hi``. A part without one
    (copied in from elsewhere, or from before parts recorded it) is open."""
    if not part.exists():
        return False
    mined_at = (pq.read_schema(part).metadata or {}).get(MINED_AT)
    return mined_at is not None and _utc(mined_at.decode()) >= _utc(hi) + CLOSE_GRACE


def _write_part(part: Path, rows: list[dict], mined_at: datetime) -> None:
    """Write ``rows`` stamped with their mine time, through a temp file, so an
    interrupted mine never leaves a partial part behind."""
    table = pa.Table.from_pandas(pd.DataFrame(rows), preserve_index=False)
    meta = {**(table.schema.metadata or {}), MINED_AT: mined_at.isoformat().encode()}
    tmp = part.with_name(part.name + ".tmp")
    pq.write_table(table.replace_schema_metadata(meta), tmp)
    tmp.replace(part)


def _row_of(entity: str, proj: str, run) -> dict:
    try:
        user = run.user.username if run.user else None
        display = getattr(run.user, "name", None) if run.user else None
    except Exception:
        user, display = None, None
    try:
        cfg = {k: v for k, v in run.config.items()} if run.config else {}
    except Exception:
        cfg = {}
    paths = _gs_paths(cfg)
    return {
        "entity": entity,
        "project": proj,
        "run_id": run.id,
        "name": run.name,
        "user": user,
        "display_name": display,
        "state": run.state,
        "created_at": str(getattr(run, "created_at", "") or ""),
        "gs_paths": json.dumps(paths) if paths else None,
    }



def _mine_window(
    entity: str,
    proj: str,
    lo: str,
    hi: str,
    parts_dir: Path,
    now: datetime,
    depth: int = 0,
    spawn=None,
) -> int:
    """Mine runs created in [lo, hi); bisect when the window is too big.

    A window that hasn't begun by ``now`` is skipped, and a closed part
    (``_is_closed``) is kept; anything else is queried again, so runs created
    since the last mine land in their window's part.

    Each *leaf* window gets a fresh ``wandb.Api()`` (the SDK accumulates
    tens of GB of internal state across queries on a shared Api — observed
    wedging the work node three times on the ``marin`` project) and writes
    its own part file, so restarts skip completed windows.

    ``spawn(lo, hi, depth)``, when given, receives the two halves of an
    oversized window instead of recursing — the parallel miner points it at
    the shared thread pool, so one dense project fans out across workers.
    """
    import wandb

    if _utc(lo) >= now:
        return 0
    part = parts_dir / f"{_safe(proj)}__{_safe(lo)}__{_safe(hi)}.parquet"
    if _is_closed(part, hi):
        err(f"  window [{lo} .. {hi}): closed, skipping", flush=True)
        return 0

    filters = {"$and": [{"createdAt": {"$gte": lo}}, {"createdAt": {"$lt": hi}}]}
    api = wandb.Api(timeout=60)
    runs = api.runs(f"{entity}/{proj}", filters=filters, per_page=500)
    n = len(runs)  # count query; does not fetch run payloads
    if n > WINDOW_MAX_RUNS and depth < 20:
        mid = _mid(lo, hi)
        if lo < mid < hi:
            del runs, api
            # A part mined while the window was smaller is superseded by its halves'.
            part.unlink(missing_ok=True)
            if spawn is not None:
                spawn(lo, mid, depth + 1)
                spawn(mid, hi, depth + 1)
                return 0
            total = _mine_window(entity, proj, lo, mid, parts_dir, now, depth + 1)
            total += _mine_window(entity, proj, mid, hi, parts_dir, now, depth + 1)
            return total
        # window no longer splittable (timestamp collision); fall through and fetch
    rows = [_row_of(entity, proj, run) for run in runs]
    _write_part(part, rows, now)
    if n:
        err(f"  window [{lo} .. {hi}): {n} runs", flush=True)
    return n


def _mine_entity_parts(
    entity: str,
    parts_dir: Path,
    windows: list[tuple[str, str]],
    now: datetime,
    project_filter: str | None = None,
    jobs: int = 1,
) -> int:
    """Mine ``windows`` of every project of ``entity`` into parts under ``parts_dir``."""
    from concurrent.futures import ThreadPoolExecutor

    import wandb

    # The projects listing can silently truncate (observed: 15 of 205 projects,
    # which made a range worker skip the biggest project entirely). Take the
    # longest of a few attempts and warn when they disagree.
    attempts = []
    for _ in range(3):
        api = wandb.Api(timeout=60)
        attempts.append([p.name for p in api.projects(entity)])
        if len(attempts) > 1 and len(attempts[-1]) == len(attempts[-2]):
            break
    projects = max(attempts, key=len)
    if any(len(a) != len(projects) for a in attempts):
        err(f"WARNING: unstable project listing ({[len(a) for a in attempts]}); using longest", flush=True)
    if project_filter:
        projects = [p for p in projects if project_filter in p]
    err(f"{len(projects)} projects under {entity} [{windows[0][0]} .. {windows[-1][1]})", flush=True)

    parts_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    if jobs > 1:
        # Work-queue over (project, window) tasks: an oversized window enqueues
        # its halves via `spawn` and returns, so no task ever waits on another
        # (deadlock-free with a bounded pool) and one dense project fans out
        # across all workers. `total` += is CPython-atomic enough for progress.
        from concurrent.futures import wait as fwait
        from threading import Lock

        futures: set = set()
        flock = Lock()
        pool = ThreadPoolExecutor(max_workers=jobs)

        def submit(proj: str, lo: str, hi: str, depth: int = 0) -> None:
            def work() -> None:
                nonlocal total
                try:
                    total += _mine_window(
                        entity, proj, lo, hi, parts_dir, now, depth,
                        spawn=lambda a, b, d: submit(proj, a, b, d),
                    )
                except Exception as e:
                    err(f"  {entity}/{proj} [{lo} .. {hi}): FAILED {type(e).__name__}: {e}", flush=True)
            with flock:
                futures.add(pool.submit(work))

        for proj in projects:
            for lo, hi in windows:
                submit(proj, lo, hi)
        while True:
            with flock:
                pending = {f for f in futures if not f.done()}
            if not pending:
                break
            fwait(pending)
        pool.shutdown()
        err(f"parallel mine done for {entity}: {total} new runs across {len(projects)} projects", flush=True)
    else:
        for i, proj in enumerate(projects, 1):
            try:
                n = sum(_mine_window(entity, proj, lo, hi, parts_dir, now) for lo, hi in windows)
            except Exception as e:
                err(f"  {entity}/{proj}: FAILED {type(e).__name__}: {e}", flush=True)
                continue
            total += n
            err(f"[{i}/{len(projects)}] {entity}/{proj}: {n} runs ({total} new so far)", flush=True)
    return total


def mine_entities(
    entities: Sequence[str],
    out_path: Path,
    project_filter: str | None = None,
    since: str | None = None,
    until: str | None = None,
    merge: bool = True,
    jobs: int = 1,
    now: datetime | None = None,
) -> pd.DataFrame:
    """Mine every project of each of ``entities`` into ``out_path``.

    Incremental/resumable: work lands as parquet parts under
    ``<out_path stem>-parts/<entity>/``, one per project and window, each
    stamped with its mine time. A re-run keeps closed parts and re-mines the
    rest (an interrupt loses at most the in-flight windows,
    ≤``WINDOW_MAX_RUNS`` runs each); the final ``out_path`` is the
    concatenation of the entities' parts, deduplicated on
    ``(entity, project, run_id)``.

    Parallelism (network-bound, so threads): ``jobs`` mines that many
    windows concurrently — each leaf window already uses its own
    ``wandb.Api``, so tasks share nothing. W&B rate limits are per API key;
    a single key sustains ~8 workers comfortably (the serial miner is
    latency-bound, nowhere near quota). For multi-*machine* runs, give each
    worker a ``since``/``until`` pair of consecutive ``window_edges()`` and a
    shared parts dir; run once more with neither to fill gaps + merge.
    """
    if (since is None) != (until is None):
        raise ValueError("since and until go together")
    unique_entities = list(dict.fromkeys(e.strip() for e in entities if e and e.strip()))
    if not unique_entities:
        raise ValueError("at least one W&B entity is required")
    now = now or datetime.now(timezone.utc)
    windows = [(since, until)] if since and until else root_windows(now)

    parts_root = out_path.parent / (out_path.stem + "-parts")
    legacy = sorted(parts_root.glob("*.parquet"))
    if legacy:
        err(f"ignoring {len(legacy)} parts in {parts_root} from before per-entity dirs (no entity column)", flush=True)
    total = sum(
        _mine_entity_parts(entity, parts_root / _safe(entity), windows, now, project_filter, jobs)
        for entity in unique_entities
    )

    if not merge:
        err(f"worker done ({total} runs); skipping merge", flush=True)
        return pd.DataFrame()
    parts = [p for entity in unique_entities for p in sorted((parts_root / _safe(entity)).glob("*.parquet"))]
    frames = [f for f in (pd.read_parquet(p) for p in parts) if len(f)]
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if len(df):
        df = df.drop_duplicates(subset=["entity", "project", "run_id"], ignore_index=True)
    df.to_parquet(out_path, index=False)
    err(f"wrote {len(df)} runs to {out_path} (from {len(parts)} part files)", flush=True)
    return df
