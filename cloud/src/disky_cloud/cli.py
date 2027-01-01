"""``dt-cloud`` CLI: the cloud overlay's commands (scans, the path store and its indexes, the site's
data, attribution, sweeps, the digest)."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from functools import partial, wraps
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
from click import BadParameter, Choice, Context, File, IntRange, UsageError, argument, group, option, pass_context

from .identity import IDENTITIES_ENV, load_identities
from .deploy import data_bucket, layer2_prefix as resolve_layer2, site_token, site_url as resolve_site_url
from .secrets import env_secret, secret
from .index_footer import INDEX_VARIANTS
from .prefixes import load_prefix_map
from .scan_id import scan_id_option, snapshot_scans

# gcsfs ≥ 2026.8.1's adaptive prefetcher hangs a process at exit when a read handle outlives fsspec's loop (see
# `disky.blobfs`, which opts out the same way); `access attribute` failing on 2026-11-19 then hung its scan step 7 h
os.environ.setdefault("USE_EXPERIMENTAL_ADAPTIVE_PREFETCHING", "false")

err = partial(print, file=sys.stderr)


err = partial(print, file=sys.stderr)


def _connect() -> "duckdb.DuckDBPyConnection":
    """DuckDB with a hard memory cap — unbounded defaults (80% of RAM) have
    wedged the 61GB work node when combined with pandas-side structures."""
    con = duckdb.connect()
    con.execute(f"SET memory_limit='{os.environ.get('DUCKDB_MEM', '24GB')}'")
    con.execute("SET threads=8")
    return con


@group()
def main() -> None:
    """Cloud storage usage: scans, indexes, attribution and reporting over a deployment's buckets."""


def _hard_exit() -> None:
    """Exit without interpreter teardown. The batch commands that stream GCS
    parquet through gcsfs hung at exit once (2026-09-08: last line printed,
    0% CPU for an hour) — fsspec's event loop being finalized while a file
    object's `__del__` still needs it. Every file is closed explicitly now;
    this is the guarantee."""
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)

err = partial(print, file=sys.stderr)


err = partial(print, file=sys.stderr)


@main.command("wandb-attr")
@option("-i", "--identities", "identities_path", envvar=IDENTITIES_ENV, required=True, help=f"identities.yaml path or URL (${IDENTITIES_ENV}): the deployment's roster, kept outside the repo")
@option("-l", "--listing", "listings", required=True, multiple=True, help="Listing parquet glob(s): scan_gcs or SII inventory schema; repeatable — earlier sources win per bucket")
@option("-o", "--out", required=True, type=Path, help="Output parquet path for wandb attribution rows")
@option("-p", "--run-root", "run_roots", multiple=True, default=("checkpoints",), help="Top-level dir holding run-named dirs (repeatable; default `checkpoints`)")
@option("-r", "--runs", "runs_path", required=True, type=Path, help="wandb-mine output parquet")
def wandb_attr(
    identities_path: str,
    listings: tuple[str, ...],
    out: Path,
    run_roots: tuple[str, ...],
    runs_path: Path,
) -> None:
    """Attribution rows from W&B runs: run-name ↔ dirs under the run roots (`-p`) + writer-path configs."""
    from .wandb_signal import run_name_rows, writer_path_rows

    identities = load_identities(identities_path)
    asof = dt.date.today()
    runs = pd.read_parquet(runs_path)
    err(f"{len(runs)} mined runs")
    con = _connect()
    from disky.listing import prepare_listing

    src = prepare_listing(con, listings)
    # Run-named dirs live at level 2 (<root>/<run>/) but also deeper under
    # namespace dirs — <root>/<ns>/<run>/, even <root>/<ns>/<ns>/<run>/ — so
    # emit levels 2-4 as (parent, leaf).
    roots = " OR ".join("name LIKE '" + r.strip("/").replace("'", "''") + "/%'" for r in run_roots)
    run_dirs = con.execute(
        f"""
        WITH l AS (
          SELECT DISTINCT bucket,
            regexp_extract(name, '^([^/]+)/', 1) AS d1,
            regexp_extract(name, '^[^/]+/([^/]+)/', 1) AS d2,
            regexp_extract(name, '^[^/]+/[^/]+/([^/]+)/', 1) AS d3,
            regexp_extract(name, '^[^/]+/[^/]+/[^/]+/([^/]+)/', 1) AS d4
          FROM {src}
          WHERE ({roots})
        )
        SELECT DISTINCT bucket, d1 AS parent, d2 AS leaf FROM l WHERE d2 IS NOT NULL
        UNION
        SELECT DISTINCT bucket, d1 || '/' || d2 AS parent, d3 AS leaf FROM l WHERE d3 IS NOT NULL
        UNION
        SELECT DISTINCT bucket, d1 || '/' || d2 || '/' || d3 AS parent, d4 AS leaf FROM l WHERE d4 IS NOT NULL
        """
    ).df()
    err(f"{len(run_dirs)} level-2/3/4 dirs under {', '.join(run_roots)}")
    rows = run_name_rows(runs, run_dirs, identities, asof) + writer_path_rows(runs, identities, asof)
    table = pd.DataFrame([asdict(row) for row in rows])
    out.parent.mkdir(parents=True, exist_ok=True)
    table.to_parquet(out, index=False)
    by_source = Counter(row.source for row in rows)
    err(f"wrote {len(rows)} attribution rows to {out}: {dict(by_source)}")


@main.command("attr-report")
@option("-a", "--attribution", "attributions", required=True, multiple=True, help="Attribution parquet(s); repeatable, concatenated")
@option("-i", "--identities", "identities_path", envvar=IDENTITIES_ENV, required=True, help=f"identities.yaml path or URL (${IDENTITIES_ENV}): the deployment's roster, kept outside the repo")
@option("-l", "--listing", "listings", required=True, multiple=True, help="Listing parquet glob(s): scan_gcs or SII inventory schema; repeatable — earlier sources win per bucket")
@option("-n", "--top", default=30, help="Rows in the per-user table")
@option("-u", "--user", "owner_user", default=None, help="Print this user's prefixes (inferred ownership, by bytes)")
def attr_report(
    attributions: tuple[str, ...],
    identities_path: str,
    listings: tuple[str, ...],
    top: int,
    owner_user: str | None,
) -> None:
    """Join listing × attribution (deepest-prefix-wins) → per-user bytes + coverage.

    Users are re-resolved against the *current* identities.yaml, so alias
    curation takes effect without rebuilding attribution parquets.
    """
    identities = load_identities(identities_path)
    con = _connect()
    from disky.listing import prepare_listing

    src = prepare_listing(con, listings)
    by_prefix = load_prefix_map(con, attributions, identities, src)

    dirs = con.execute(
        "SELECT bucket || '/' || CASE WHEN name LIKE '%/%' THEN regexp_replace(name, '/[^/]*$', '') ELSE '' END AS dir,"
        " sum(size_bytes) AS bytes, count(*) AS objects"
        f" FROM {src} GROUP BY dir"
    ).df()
    err(f"{len(dirs)} distinct dirs")

    from collections import defaultdict

    per_user: dict[str | None, list] = defaultdict(lambda: [0, 0])
    per_source: dict[str, list] = defaultdict(lambda: [0, 0])
    owned: dict[str, list] = defaultdict(lambda: [0, 0])  # attributed-ancestor prefix -> [bytes, objects] for --user
    cache: dict[str, tuple | None] = {}
    prefix_of: dict[str, str] = {}  # dir_key -> matched attribution prefix (only tracked when --user)

    def deepest(dir_key: str) -> tuple | None:
        """Attribution of the deepest attributed ancestor of gs-less 'bucket/a/b'."""
        hit = cache.get(dir_key)
        if hit is not None or dir_key in cache:
            return hit
        probe = dir_key
        chopped = []
        result = None
        while True:
            row = by_prefix.get(f"gs://{probe}/")
            if row is not None:
                result = row
                break
            if "/" not in probe:
                break
            chopped.append(probe)
            probe = probe.rsplit("/", 1)[0]
        for key in chopped:
            cache[key] = result
            if result is not None:
                prefix_of[key] = f"gs://{probe}/"
        cache[dir_key] = result
        if result is not None:
            prefix_of[dir_key] = f"gs://{probe}/"
        return result

    total_bytes = int(dirs["bytes"].sum())
    for dir_key, nbytes, objects in zip(dirs["dir"], dirs["bytes"], dirs["objects"]):
        row = deepest(dir_key)
        user, source = row if row else (None, "none")
        per_user[user][0] += int(nbytes)
        per_user[user][1] += int(objects)
        per_source[source][0] += int(nbytes)
        per_source[source][1] += int(objects)
        if owner_user is not None and user == owner_user:
            c = owned[prefix_of[dir_key]]
            c[0] += int(nbytes)
            c[1] += int(objects)

    print("== coverage by source ==")
    for source, (nbytes, objects) in sorted(per_source.items(), key=lambda kv: -kv[1][0]):
        print(f"{source:>16}  {nbytes/1e12:10.2f} TB  {objects:>12,} objects  {100*nbytes/total_bytes:5.1f}%")

    print(f"\n== top {top} users by bytes ('-' = nobody) ==")
    rows = sorted(per_user.items(), key=lambda kv: -kv[1][0])[:top]
    for user, (nbytes, objects) in rows:
        print(f"{user or '-':>24}  {nbytes/1e12:10.3f} TB  {objects:>12,} objects")

    if owner_user is not None:
        print(f"\n== owned prefixes: {owner_user} ({len(owned)} prefixes) ==")
        for prefix, (nbytes, objects) in sorted(owned.items(), key=lambda kv: -kv[1][0]):
            print(f"{nbytes/1e9:12.2f} GB  {objects:>10,} objects  {prefix}")


@main.command()
@option("-a", "--attribution", "attributions", required=True, multiple=True, help="Attribution parquet(s); repeatable, concatenated")
@option("-d", "--depth", default=2, help="Prefix depth for the gap rollup (name components after bucket)")
@option("-i", "--identities", "identities_path", envvar=IDENTITIES_ENV, required=True, help=f"identities.yaml path or URL (${IDENTITIES_ENV}): the deployment's roster, kept outside the repo")
@option("-l", "--listing", "listings", required=True, multiple=True, help="Listing parquet glob(s): scan_gcs or SII inventory schema; repeatable — earlier sources win per bucket")
@option("-n", "--top", default=40, help="Rows in the gap table")
def gaps(
    attributions: tuple[str, ...],
    depth: int,
    identities_path: str,
    listings: tuple[str, ...],
    top: int,
) -> None:
    """Largest *unattributed* prefixes at a given depth — the targeting list for
    new signals and `prefix_owners` curation."""
    identities = load_identities(identities_path)
    con = _connect()
    from disky.listing import prepare_listing

    src = prepare_listing(con, listings)
    by_prefix = load_prefix_map(con, attributions, identities, src)

    dirs = con.execute(
        "SELECT bucket || '/' || CASE WHEN name LIKE '%/%' THEN regexp_replace(name, '/[^/]*$', '') ELSE '' END AS dir,"
        " sum(size_bytes) AS bytes, count(*) AS objects"
        f" FROM {src} GROUP BY dir"
    ).df()
    err(f"{len(dirs)} distinct dirs")

    from collections import defaultdict

    cache: dict[str, bool] = {}

    def attributed(dir_key: str) -> bool:
        hit = cache.get(dir_key)
        if hit is not None:
            return hit
        probe = dir_key
        chopped = []
        result = False
        while True:
            if f"gs://{probe}/" in by_prefix:
                result = True
                break
            if "/" not in probe:
                break
            chopped.append(probe)
            probe = probe.rsplit("/", 1)[0]
        for key in chopped:
            cache[key] = result
        cache[dir_key] = result
        return result

    gap: dict[str, list] = defaultdict(lambda: [0, 0])
    total_gap = 0
    for dir_key, nbytes, objects in zip(dirs["dir"], dirs["bytes"], dirs["objects"]):
        if attributed(dir_key):
            continue
        total_gap += int(nbytes)
        head = "/".join(dir_key.split("/")[: depth + 1])  # bucket + depth components
        g = gap[head]
        g[0] += int(nbytes)
        g[1] += int(objects)

    print(f"== top {top} unattributed prefixes at depth {depth} ({total_gap/1e12:.1f} TB total gap) ==")
    for head, (nbytes, objects) in sorted(gap.items(), key=lambda kv: -kv[1][0])[:top]:
        print(f"{nbytes/1e12:9.3f} TB  {objects:>12,} objects  gs://{head}/")


@main.command("wandb-mine")
@option("-e", "--entity", "raw_entities", envvar="WANDB_ENTITY", multiple=True, required=True, help="W&B entity to mine (repeatable or comma-separated; default $WANDB_ENTITY)")
@option("-E", "--print-edges", is_flag=True, help="Print bisection-tree edges (consecutive pairs are --since/--until ranges for parallel workers) and exit")
@option("-j", "--jobs", default=1, help="Concurrent (project, window) mining tasks — network-bound threads; ~8 is safe per API key")
@option("-M", "--no-merge", is_flag=True, help="Skip the final concat (parallel range-workers; run once without to merge)")
@option("-o", "--out", "out_path", type=Path, default=Path("tmp/wandb-runs.parquet"), help="Output parquet")
@option("-p", "--project-filter", default=None, help="Substring filter on project names")
@option("-s", "--since", default=None, help="Window start, with -u (a bisection-tree edge; see -E); default every window up to now")
@option("-u", "--until", default=None, help="Window end, with -s (a bisection-tree edge; see -E)")
def wandb_mine(
    raw_entities: tuple[str, ...],
    print_edges: bool,
    jobs: int,
    no_merge: bool,
    out_path: Path,
    project_filter: str | None,
    since: str | None,
    until: str | None,
) -> None:
    """Mine W&B run metadata (identity + config gs:// paths) for attribution."""
    from .wandb_mine import mine_entities, window_edges

    if print_edges:
        for edge in window_edges():
            print(edge)
        return
    if (since is None) != (until is None):
        raise UsageError("-s/--since and -u/--until go together")
    entities = list(dict.fromkeys(e.strip() for raw in raw_entities for e in raw.split(",") if e.strip()))
    mine_entities(
        entities,
        out_path,
        project_filter,
        since=since,
        until=until,
        merge=not no_merge,
        jobs=jobs,
    )


@main.command("path-index")
@option("-a", "--attribution", "attributions", multiple=True, help="Attribution parquet(s); adds per-node user overlays")
@option("-c", "--dir-cache", "dir_cache", type=Path, default=None, help="Layer-2 cache dir (dir-stats/age-days parquet): attribution-independent rollups reused by re-attribution runs — see gcs:specs/dir-agg-cache.md")
@option("-d", "--asof", required=True, callback=scan_id_option, help="Scan id the listing came from (YYYY-MM-DD or YYYY-MM-DDTHHMM)")
@option("-G", "--generation", is_flag=True, envvar="PATH_INDEX_GENERATION", show_envvar=True, help="Carry each object's native version (the listing's `generation`, GCS) as the store's last column, NULL on dirs; opt-in per deployment (gcs), absent otherwise. The interval store built over such sorts carries it per object version (`interval-store backfill-generation`, specs/lean-scans.md §3.1)")
@option("-i", "--identities", "identities_path", envvar=IDENTITIES_ENV, default=None, help=f"identities.yaml path or URL, needed with -a (${IDENTITIES_ENV}): the deployment's roster, kept outside the repo")
@option("-l", "--listing", "listings", required=True, multiple=True, help="Listing parquet glob(s): scan_gcs or SII inventory schema; repeatable — earlier sources win per bucket")
@option("-o", "--out", "out_dir", type=Path, default=None, help="Output dir for JSON files [default: site/public/data/<asof>]")
@option("-O", "--path-only", is_flag=True, help="With -P: only the `path` sort, no `bysize`, `-by-user` copies or `.groups.*` sidecars (the input the interval store and static name index append from; specs/lean-scans.md §1.1). Refused with -S, -u")
@option("-p", "--part", "part_bucket", default=None, help="One part of a sharded index (`index_parts`): only this bucket's objects (`-K`: only those in a key range), written beside -P for `path-index-merge` (sorts without sidecars, `part.json`, `roots.parquet`, `age.parquet`, `pfx.parquet`); nothing under -o. Refused with -S (the merge writes the search sidecars)")
@option("-K", "--key-range", default=None, help="With -p: only the objects whose first key segment is in LO:HI (`[LO, HI)`; an empty side is open): one of a big bucket's parts")
@option("-r", "--row-group-rows", default=None, type=int, help="Parquet row-group size for the store's sorts (default 8192 — the reader decodes ~one group per depth of a drilled subtree, so 32768 pushed small drills past its decode cap; specs/done/path-store.md §1.6)")
@option("-S", "--search", is_flag=True, help="Also write the search sidecars beside the `path` sort (`path-index.{rows,trigrams,rows-search}.parquet`: the filter view's segment-name index, specs/done/path-store-search.md); upload them with the generation dir")
@option("-u", "--user-sort-tiers", default=None, help="Only these sorts get a `-by-user` copy, comma-separated (`bysize`: the copy a lens view reads; default every sort)")
@option("-U", "--no-user-sorts", "user_sorts", is_flag=True, flag_value=False, default=True, help="Skip every `-by-user` sort copy (a lens then reads the mixed-user sorts, filtered per row — fine below the root, too wide at a user's root view; see -u)")
@option("-V", "--object-version", is_flag=True, help="Carry opaque object versions (R2/S3 ETags or exact decimal GCS generations) as a string `version`, NULL on dirs; requires a version-aware interval generation")
@option("-P", "--path-index", "path_index", type=Path, default=None, help="Write the path store here (`<dir>/path-index.parquet`, the `path` sort; `path-index-bysize.parquet` and the by-user copies land beside it — specs/done/path-store.md §4.3)")
@option("-x", "--access", "access", multiple=True, help="Access-log layer-2a agg parquet glob(s); adds per-node last-read ('a') for the read-recency lens")
def build_path_index(
    attributions: tuple[str, ...],
    dir_cache: Path | None,
    asof: str,
    generation: bool,
    object_version: bool,
    identities_path: str | None,
    listings: tuple[str, ...],
    out_dir: Path | None,
    path_only: bool,
    part_bucket: str | None,
    key_range: str | None,
    path_index: Path | None,
    row_group_rows: int | None,
    search: bool,
    user_sort_tiers: str | None,
    user_sorts: bool,
    access: tuple[str, ...],
) -> None:
    """Generate a dated site-data snapshot (tree/age/meta JSONs) from a listing.

    Snapshots live at site/public/data/<asof>/; the sibling scans.json index
    (scan ids, newest first — the site's scan dropdown) is refreshed afterwards.
    """
    import json

    from .index_parts import Part, parse_range
    from .viz import write_path_index

    if path_only and (search or user_sort_tiers or path_index is None):
        raise UsageError("-O/--path-only: needs -P, and cuts the `path` sort alone (no -S search sidecars, no -u by-user copies)")
    if key_range and not part_bucket:
        raise UsageError("-K/--key-range: only with -p")
    if part_bucket:
        if search or path_index is None or out_dir is not None:
            raise UsageError("-p/--part: writes beside -P (needed), no -o snapshot, no -S search sidecars (`path-index-merge -S` writes them)")
        try:
            part = Part(part_bucket, *(parse_range(key_range) if key_range else (None, None)))
        except ValueError as e:
            raise UsageError(str(e))
        partial = write_path_index(
            listings, path_index.parent, asof, attributions, identities_path, access=access, dir_cache=dir_cache, path_index=path_index,
            user_sorts=user_sorts, row_group_rows=row_group_rows, generation=generation, object_version=object_version, path_only=path_only, part=part,
            user_sort_tiers=tuple(t for t in user_sort_tiers.split(",") if t) if user_sort_tiers else None,
        )
        err(f"wrote part {part.id} beside {path_index} ({partial['total_bytes']/1e12:.1f} TB, {partial['total_objects']:,} objects)")
        return
    if out_dir is None:
        out_dir = Path("site/public/data") / asof
    meta = write_path_index(
        listings, out_dir, asof, attributions, identities_path, access=access, dir_cache=dir_cache, path_index=path_index,
        user_sorts=user_sorts, row_group_rows=row_group_rows, search=search, generation=generation, object_version=object_version, path_only=path_only,
        user_sort_tiers=tuple(t for t in user_sort_tiers.split(",") if t) if user_sort_tiers else None,
    )
    err(f"wrote {out_dir}/: age.json meta.json ({meta['total_bytes']/1e12:.0f} TB, {meta['total_objects']:,} objects)")
    data_root = out_dir.parent
    dates = snapshot_scans(data_root)
    if dates:
        (data_root / "scans.json").write_text(json.dumps(dates) + "\n")
        err(f"scans.json: {dates}")


@main.command("path-index-merge")
@option("-j", "--procs", type=int, default=None, help="Sorts merged at once, one process each (default: every sort)")
@option("-o", "--out", "out_dir", type=Path, required=True, help="Output dir for the snapshot JSONs (age.json, meta.json)")
@option("-P", "--path-index", "path_index", type=Path, required=True, help="The merged store's `path` sort (`<dir>/path-index.parquet`); the other sorts, their `.groups.*` sidecars and `attr.tsv` land beside it")
@option("-S", "--search", is_flag=True, help="Also write the search sidecars beside the merged `path` sort (as `path-index -S`)")
@argument("parts", nargs=-1, required=True, type=Path)
def path_index_merge(procs: int | None, out_dir: Path, path_index: Path, search: bool, parts: tuple[Path, ...]) -> None:
    """Merge a sharded scan's parts (PARTS: the dirs `path-index -p` wrote) into exactly what one `path-index` pass over
    all their listings writes: each sort k-way merged by its own key into the same row groups and bytes, a key-range
    split bucket's root recomputed from its parts', the sidecars, `attr.tsv` and the snapshot JSONs (`index_parts`)."""
    from .index_parts import merge_path_index

    meta = merge_path_index(parts, out_dir, path_index, search=search, procs=procs)
    err(f"wrote {out_dir}/: age.json meta.json ({meta['total_bytes']/1e12:.0f} TB, {meta['total_objects']:,} objects) from {len(parts)} parts")


@main.command()
@option("-o", "--out", "out_root", type=Path, required=True, help="Local root; objects land at <out>/<bucket>/<object name>")
@option("-w", "--workers", default=16, help="Concurrent downloads")
@argument("globs", nargs=-1, required=True)
def stage(out_root: Path, workers: int, globs: tuple[str, ...]) -> None:
    """Stage /gcs/<bucket>/<pattern> globs onto local disk (parallel download).

    gcsfuse reads are slow (~20-50 MB/s) and path-index makes several passes over
    its inputs; staging to local NVMe first makes those passes local-speed.
    Already-staged files (same size) are skipped, so re-runs are idempotent.
    """
    from .stage import stage_globs

    stage_globs(globs, out_root, workers)


@main.command()
@option("-i", "--identities", "identities_path", envvar=IDENTITIES_ENV, required=True, help=f"identities.yaml path or URL (${IDENTITIES_ENV}): the deployment's roster, kept outside the repo")
@option("-o", "--out", type=Path, default=None, help="Write rules JSON (users/aliases/prefix_owners + notes) for the site")
def rules(identities_path: str, out: Path | None) -> None:
    """Validate identities.yaml; optionally export it as site JSON.

    Checks alias collisions/shadowing and prefix_owners rows
    referencing unknown users or malformed/duplicate prefixes. Exits nonzero
    on findings (JSON is still written, so the site shows current state).
    """
    import json

    from .rules import export_rules

    payload, findings = export_rules(identities_path)
    for finding in findings:
        err(f"FINDING: {finding}")
    err(f"{len(payload['users'])} users, {len(payload['prefix_owners'])} prefix rules, {len(findings)} findings")
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=1) + "\n")
        err(f"wrote {out}")
    if findings:
        raise SystemExit(1)


# --- index tiers + their D1 footers (specs/done/view-serving.md, ported from gcs) ---


@main.command("staged-card")
@option("-t", "--token", default=None, help="Bearer token: the grant the site names as `STAGED_CARD_GRANT` (default: $SITE_TOKEN)")
@option("-u", "--url", default=None, help="Site base URL (default: $SITE_URL)")
def staged_card(token: str | None, url: str | None) -> None:
    """Re-render the staged plan's Slack card at the newest scan, in place. Posts nothing new."""
    from .site import SiteError, creds, post_json

    base, tok = creds(token, url)
    if not tok:
        raise SystemExit("staged-card: no token (-t or $SITE_TOKEN)")
    try:
        result = json.loads(post_json(base, tok, "/api/plans/staged/card", {}))
    except SiteError as e:
        raise SystemExit(f"staged-card: {e}") from e
    err(f"staged-card: {'edited' if result['refreshed'] else 'nothing to edit'}")


@main.command()
@option("-d", "--date", default=None, help="Scan slug: YYMMDD[HH[MM]] or YYYY-MM-DD[THH[MM]] — the latest scan it names; one naming none fails (default: latest from scans.json)")
@option("-f", "--max-age-days", default=2, type=int, help="Freshness: latest scan must be within this many days")
@option("-j", "--json", "as_json", is_flag=True, help="Emit machine-readable JSON to stdout")
@option("-s", "--subdir", default=None, help="Snapshot subdir under /data/ (default: $SNAPSHOTS_SUBDIR; `cw` for the CoreWeave deployment, empty for the default store)")
@option("-t", "--token", default=None, help="Bearer token (default: $SITE_TOKEN)")
@option("-u", "--url", default=None, help="Site base URL (default: $SITE_URL)")
def healthcheck(date: str | None, max_age_days: int, as_json: bool, subdir: str | None, token: str | None, url: str | None) -> None:
    """Live-site health: is the latest scan actually *servable* end-to-end?

    Catches failures where the data pipeline succeeds but the site can't serve
    the scan — e.g. a path-index footer that never synced to D1, so the site
    footer-parses and 1102s (the 2026-08-31 /users outage). Checks scan
    freshness, subtree (the D1-index serving path), and the published data
    JSONs. Exits nonzero if any check fails — wire it into a cron /
    post-snapshot gate.
    """
    from .healthcheck import as_dict, run_checks
    from .site import creds

    base, tok = creds(token, url)
    sub = subdir if subdir is not None else os.environ.get("SNAPSHOTS_SUBDIR", "")
    resolved, checks = run_checks(base, tok, date, max_age_days=max_age_days, subdir=sub)
    err(f"healthcheck {base} @ {resolved or '?'}")
    for c in checks:
        err(f"  {'✓' if c.ok else '✗'} {c.name:<16} {c.detail}")
    n_ok = sum(c.ok for c in checks)
    ok = n_ok == len(checks)
    err(f"{'PASS' if ok else 'FAIL'} ({n_ok}/{len(checks)})")
    if as_json:
        print(json.dumps(as_dict(resolved, checks), indent=2))
    if not ok:
        raise SystemExit(1)


@main.command()
@option("-a", "--against", default=None, help="Exact-request mode: compare complete JSON responses against this base URL using the same viewer credential")
@option("-b", "--budget", default=None, type=float, help="Fail a scenario whose slowest request exceeds this many seconds")
@option("-c", "--cold", is_flag=True, help="Key subtree and diff reads past the edge cache (a random `minArea` ≈ the default), to measure uncached cost")
@option("-d", "--date", default=None, help="Query-set mode: the scan to query (default: the truth set's)")
@option("-i", "--unindexed", default=None, help="The run's static-names step was skipped, for this reason (its phase record's; the scan step passes it): a `scan-not-indexed` search refusal is SKIPPED for it, not failed")
@option("-j", "--json", "as_json", is_flag=True, help="Emit the run record (every request) as JSON to stdout")
@option("-k", "--only", multiple=True, help="Query-set mode: run only these query ids (repeatable)")
@option("-o", "--out", default=None, help="Write the run record to this path or prefix (`…/` or `gs://…/` → `<prefix><ts>.json`)")
@option("-q", "--hit", default=None, help="Filter term the filter-hit scenario searches for (default: the largest bucket's largest child)")
@option("-Q", "--queries", default=None, help="Query-set mode: a query set (YAML, local or gs://; `disky_cloud.bench.queryset`) to score against `-T`")
@option("-R", "--request", "requests", multiple=True, help="Replay an exact relative /api/ GET (repeatable); skips automatic scenario discovery and retains detailed server timings/error excerpts")
@option("-r", "--repeat", default=1, type=int, help="Query-set mode: requests per query × view (the first decides the verdict; timings are medians)")
@option("-s", "--subdir", default=None, help="Snapshot subdir under /data/ (default: $SNAPSHOTS_SUBDIR)")
@option("-S", "--serial", is_flag=True, help="Send each scenario's requests one at a time (default: concurrently, as a page load does)")
@option("-t", "--token", default=None, help="Bearer token (default: $SITE_TOKEN; none for a public deployment like r2.rbw.sh)")
@option("-T", "--truth", default=None, help="Query-set mode: the ground truth (`dt-cloud bench-truth -o`'s dir or gs:// prefix)")
@option("-u", "--url", default=None, help="Site base URL (default: $SITE_URL)")
@option("-x", "--param", "params", multiple=True, help="Query-set mode: extra query params for every request, e.g. `ps=iv` (repeatable)")
def probe(against: str | None, budget: float | None, cold: bool, date: str | None, unindexed: str | None, as_json: bool, only: tuple[str, ...], out: str | None, hit: str | None, queries: str | None, requests: tuple[str, ...], repeat: int, subdir: str | None, serial: bool, token: str | None, truth: str | None, url: str | None, params: tuple[str, ...]) -> None:
    """Replay the site's page loads (root, largest bucket, a matching and a
    non-matching path filter) against a live deployment.

    Each scenario's API requests go out concurrently, like the browser's, and
    each response's status, wall time, edge-cache tier and server time is
    recorded. Exits nonzero on any HTTP error except the site's explicit view refusal (409), on transport failure, or a scenario
    over `--budget`). `-i REASON`: a `scan-not-indexed` search refusal is skipped (counted and named apart, never a
    pass), for a run whose static-names step was skipped; without it, that refusal is a failure. `-o` keeps the record, so a prefix of runs is a latency
    time series.

    Query-set mode (`-Q queries.yml -T <truth>`): every query × view root of
    the set goes to `/api/subtree?q=…&full=1`, one request at a time, and is
    scored against the ground truth: the match-root set, the net totals, and
    the `partial` / `approximate` flags (an inexact answer must carry one; an
    unflagged inexact answer is a FAIL). Prints a table; exits nonzero on any
    FAIL or error.
    """
    import fsspec

    import random

    from .probe import Targets, cold_min_area, compare_requests, http_fetch, record, request_paths, resolve_targets, run, scenarios, summarize, summary_line
    from .site import creds

    base, tok = creds(token, url)
    if against and not requests:
        raise UsageError("--against requires exact --request paths")
    if (queries or truth) and unindexed:
        raise UsageError("--unindexed applies to page-load and exact-request modes, not query-set mode")
    if requests and (queries or truth or params or only or repeat != 1 or hit or subdir):
        raise UsageError("exact-request mode cannot combine with query-set or automatic scenario options")
    if queries or truth:
        if not (queries and truth):
            raise UsageError("query-set mode needs both -Q and -T")
        from .bench import queryset, score as bs

        cases = queryset.load(queries)
        if only:
            unknown = set(only) - {c.id for c in cases}
            if unknown:
                raise UsageError(f"unknown query ids: {sorted(unknown)}")
            cases = [c for c in cases if c.id in only]
        tr = bs.Truth(truth)
        day = date or tr.summary["date"]
        engine = bs.SubtreeEngine(http_fetch(base, tok, timeout=300), day, params="&".join(params), cold=cold)
        err(f"probe -Q {base} @ {day}: {len(cases)} queries, {sum(len(c.views) for c in cases)} views{'; cold' if cold else ''}{f'; {params}' if params else ''}")
        err(bs.HEADER)
        scores = bs.run(engine, cases, tr, repeat=repeat, log=err)
        tally = bs.tally(scores)
        err("  ".join(f"{k}: {v}" for k, v in sorted(tally.items())))
        rec = bs.record(base, engine, day, truth, scores, cold=cold, repeat=repeat)
        if out:
            path = f"{out}{rec['ts']}.json" if out.endswith("/") else out
            with fsspec.open(path, "w") as fh:
                json.dump(rec, fh)
            err(f"wrote {path}")
        if as_json:
            print(json.dumps(rec, indent=2))
        if tally.get("FAIL") or tally.get("error"):
            raise SystemExit(1)
        return
    sub = subdir if subdir is not None else os.environ.get("SNAPSHOTS_SUBDIR", "")
    fetch = http_fetch(base, tok)
    min_area = cold_min_area(random.Random()) if cold else ""
    if requests:
        try:
            paths = request_paths(requests, min_area)
        except ValueError as exc:
            raise UsageError(str(exc)) from exc
        t = Targets(date or "", None, "", "")
        cases = {"requests": paths}
        err(f"probe {base}: {len(paths)} exact requests{'; cold subtree/diff keys' if cold else ''}")
    else:
        t = resolve_targets(fetch, sub, hit)
        cases = scenarios(t, min_area)
        err(f"probe {base} @ {t.date} (vs {t.prev}; bucket {t.bucket}; filter hit {t.hit!r}{'; cold' if cold else ''})")
    comparison = None
    if against:
        results, before, parity = compare_requests(fetch, http_fetch(against, tok), paths, parallel=not serial)
        comparison = {"base": against, "results": [asdict(r) for r in before], "parity": parity}
    else:
        results = run(fetch, cases, parallel=not serial, unindexed=unindexed)
    ok, lines = summarize(results, round(budget * 1000) if budget is not None else None)
    if comparison:
        ok = ok and all(p["equal"] for p in comparison["parity"])
        err(f"complete JSON parity: {sum(p['equal'] for p in comparison['parity'])}/{len(paths)} against {against}")
    for line in lines:
        err(line)
    err(f"{'PASS' if ok else 'FAIL'}: {summary_line(results)}")
    rec = {**record(base, t, results), "cold": cold}
    if comparison:
        rec["comparison"] = comparison
    if out:
        path = f"{out}{rec['ts']}.json" if out.endswith("/") else out
        with fsspec.open(path, "w") as fh:
            json.dump(rec, fh)
        err(f"wrote {path}")
    if as_json:
        print(json.dumps(rec, indent=2))
    if not ok:
        raise SystemExit(1)


@main.command("probe-report")
@option("-n", "--last", default=14, type=int, help="The newest N records (default 14)")
@argument("prefix")
def probe_report(last: int, prefix: str) -> None:
    """Cold latency over time from the scan step's probe records (`probe -c -o PREFIX`, e.g.
    `gs://<data bucket>/probes/`): one row per request (`<scenario> <endpoint>[ d1][ full]`), the newest LAST records'
    browser ms as columns (a scan's id heads its column; `-` where it didn't run or failed), then the median."""
    from statistics import median

    import fsspec

    from .probe import history

    fs, root = fsspec.core.url_to_fs(prefix)
    proto = "" if fs.protocol in ("file", ("file", "local")) else f"{fs.protocol if isinstance(fs.protocol, str) else fs.protocol[0]}://"
    paths = sorted(fs.glob(f"{root.rstrip('/')}/*.json"))[-last:]
    if not paths:
        raise SystemExit(f"probe-report: no records under {prefix}")
    records = []
    for p in paths:
        with fsspec.open(f"{proto}{p}") as fh:
            records.append(json.load(fh))
    scans, rows = history(records)
    width = max(len(k) for k in rows)
    print(f"{'request':{width}}  " + "  ".join(f"{s[5:15]:>10}" for s in scans) + f"  {'median':>7}")
    for label, xs in rows.items():
        got = [x for x in xs if x is not None]
        print(f"{label:{width}}  " + "  ".join(f"{x if x is not None else '-':>10}" for x in xs) + f"  {int(median(got)) if got else '-':>7}")


@main.command("session-latency")
@option("-c", "--config", default=None, type=Path, help="The site's wrangler config (default: `site/wrangler.toml`)")
@option("-d", "--d1", "d1", required=True, help="The deployment's D1 (read-only `wrangler d1 execute --remote`, run from site/)")
@option("-n", "--days", default=7, type=int, help="The window: batches received in the last N days (default 7)")
@option("-r", "--route", default=None, help="One route (`/api/series`): its numbers per UTC day instead of every route's")
def session_latency(config: Path | None, d1: str, days: int, route: str | None) -> None:
    """What people waited for the API: the session log's answered requests (browser wall ms, `@open-athena/auth`'s
    `api` events), per route (count, p50, p90, max; most requested first) or, with `-r`, that route per day."""
    from .d1_schema import site_dir
    from .session_latency import fetch_batches, render, samples, table

    ss = samples(fetch_batches(d1, days, config=config, site=site_dir()))
    if route:
        ss = [s for s in ss if s.route == route]
    if not ss:
        raise SystemExit(f"session-latency: no answered requests{f' to {route}' if route else ''} in the last {days} days")
    for line in render(table(ss, by="day" if route else "route"), "day" if route else "route"):
        print(line)


@main.command("bench-truth")
@option("-a", "--append", is_flag=True, help="Add to (or replace queries in) an existing truth set at `-o` instead of rewriting its summary")
@option("-c", "--check", multiple=True, help="Also compute these query ids by a full `path` scan and compare (repeatable)")
@option("-k", "--only", multiple=True, help="Only these query ids (repeatable; with `-a`, to add queries to a set)")
@option("-m", "--mem", default="100GB", help="DuckDB memory limit")
@option("-N", "--no-names", is_flag=True, help="Scan for every query (don't use the generation's v1 names file)")
@option("-o", "--out", required=True, help="Output dir or gs:// prefix: `<id>.json` per query + `summary.json`")
@option("-s", "--stage", type=Path, default=None, help="Copy gs:// inputs here first (parallel ranged GETs; phase 0: copy, don't mount)")
@option("-t", "--threads", default=16, type=int, help="DuckDB threads")
@option("-T", "--tmp", "tmp_dir", default=None, help="DuckDB spill dir")
@argument("queries")
@argument("gen")
def bench_truth(append: bool, check: tuple[str, ...], only: tuple[str, ...], mem: str, no_names: bool, out: str, stage: Path | None, threads: int, tmp_dir: str | None, queries: str, gen: str) -> None:
    """Ground truth for a filter-bench query set over one index generation
    (GEN: its dir, local or gs://, holding `path-index.parquet` and, for the
    names-first method, the v1 `path-index.names.parquet`).

    For each query × view root: the match roots (count, md5 of the sorted
    list, and the list with each root's net totals when ≤ 50k), the outermost
    excluded paths, and the net totals — the Worker's filter semantics
    (specs/done/path-store-search.md §1). Heavy: run it on a VM beside the data
    (specs/done/filter-query-service.md §6 phase 1).
    """
    import time as _time

    import fsspec

    from .bench import queryset, truth as bt

    cases = queryset.load(queries)
    unknown = (set(check) | set(only)) - {c.id for c in cases}
    if unknown:
        raise UsageError(f"unknown query ids: {sorted(unknown)}")
    if only:
        cases = [c for c in cases if c.id in only]
    g = gen.rstrip("/")
    names = None if no_names else f"{g}/path-index.names.parquet"
    if names and not fsspec.core.url_to_fs(names)[0].exists(names):
        err(f"no names file at {names}: scanning for every query")
        names = None
    path_file = f"{g}/path-index.parquet"
    if stage:
        path_file = bt.local_or_download(path_file, stage / "path-index.parquet")
        names = names and bt.local_or_download(names, stage / "path-index.names.parquet")
    con = bt.connect(threads, mem, tmp_dir)
    t0 = _time.monotonic()
    truths = bt.compute(cases, path_file, names, list(check), con)
    m = re.search(r"(\d{4}-\d{2}-\d{2})", gen)
    meta = {"date": m.group(1) if m else None, "gen": gen, "ts": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "s": round(_time.monotonic() - t0, 1), "threads": threads, "queries_file": queries}
    bt.write(truths, out, meta, append=append)
    bad = [t.id for t in truths if t.check and not t.check["identical"]]
    err(f"wrote {out} ({len(truths)} queries, {meta['s']}s){f'; CHECK MISMATCH: {bad}' if bad else ''}")
    if bad:
        raise SystemExit(1)


def bucket_sources(specs: tuple[str, ...], default_bucket: str) -> list[tuple[str, str]]:
    """`<bucket>=<layer-2 parquet>` pairs → [(bucket, path)]; a bare path is
    ``default_bucket``'s (the single-bucket form)."""
    out: list[tuple[str, str]] = []
    for s in specs:
        bucket, eq, path = s.partition("=")
        out.append((bucket, path) if eq else (default_bucket, s))
    return out


def size_option(ctx: Context, param, value: str | None) -> int | None:  # noqa: ANN001 — a click callback
    """A size option's bytes (`64MiB`, `1 GB`, an integer); None when unset."""
    from .digest import parse_bytes

    try:
        return None if value is None else parse_bytes(value)
    except ValueError as e:
        raise BadParameter(str(e)) from None


@main.command("index-write")
@option("-A", "--age-only", is_flag=True, help="Only the age pyramid — skip the store's sorts (a ladder-only backfill; sync with `index-sync -A`, the sort pointers keep their generation)")
@option("-b", "--bucket", default=None, help="Bucket a bare (no `<bucket>=`) layer-2 argument describes (default $SWEEP_BUCKET)")
@option("-F", "--age-floor", default=None, callback=size_option, help="The age pyramid's per-path floor (`64MiB`): paths holding less carry no age rows. Default: the nearest power of two to the scan's total, over 2^24, which doubles or halves as the total moves")
@option("-m", "--mem", default="8GB", help="DuckDB memory limit")
@option("-o", "--out", "out_dir", type=Path, required=True, help="Output dir: path-index.parquet + path-index-bysize.parquet (+ .groups.json sidecars) + age-pyramid-*.parquet")
@option("-r", "--row-group-rows", default=8192, type=int, help="Parquet row-group size for the sorts — the range-read unit and the D1 footer's row count per sort (default 8192; a gcs-sized fleet uses 32768, specs/done/path-store.md §1.6)")
@option("-S", "--search", is_flag=True, help="Also write the search sidecars beside the `path` sort (`path-index.{rows,trigrams,rows-search}.parquet`, specs/done/path-store-search.md)")
@option("-t", "--threads", default=8, type=int, help="DuckDB threads")
@option("-T", "--tmp", "tmp_dir", type=Path, default=None, help="DuckDB spill dir (default: <out>/.duckdb-tmp)")
@argument("sources", nargs=-1, required=True)
def index_write(age_only: bool, bucket: str | None, age_floor: int | None, mem: str, out_dir: Path, row_group_rows: int, search: bool, threads: int, tmp_dir: Path | None, sources: tuple[str, ...]) -> None:
    """Write the scan's path store from its layer-2 parquet(s) — SOURCES are
    `<bucket>=<l2.parquet>` pairs, one per bucket of the scan (a bare path is
    `-b`'s bucket): every row (objects and dirs), bucket-prefixed, in the
    layer-2's column names, cut by the engine into the `path` sort
    (`path-index.parquet`, `(depth, path)`) and the `bysize` sort
    (`path-index-bysize.parquet`, `(⌊log2 size⌋ desc, path)`), 8k-row groups,
    footer sidecars beside them, plus the age pyramid (specs/done/path-store.md
    §4.2). `index-sync` then publishes their footers to D1."""
    from .index import write_index
    from .sweep import sweep_bucket

    bare = any("=" not in s for s in sources)
    s = write_index(
        bucket_sources(sources, bucket or (sweep_bucket() if bare else "")), out_dir,
        mem=mem, threads=threads, tmp_dir=tmp_dir, age_only=age_only, age_floor=age_floor, row_group_rows=row_group_rows, search=search,
    )
    if age_only:
        err(f"index-write: age pyramid only — floor {s['pyramid']['floor']}, {len(s['pyramid']['bins'])} tiers over {s['buckets']}")
    else:
        err(f"index-write: {s['rows']:,} rows over {s['buckets']}; sorts {s['sorts']}")
    print(json.dumps(s))


@main.command("age-pyramid")
@option("-c", "--check", is_flag=True, help="Then check each tier against the path sort's dated files (depth-1 totals above the tier's floor, the root's); exit 1 on a mismatch")
@option("-F", "--age-floor", default=None, callback=size_option, help="The age pyramid's per-path floor (`64MiB`): paths holding less carry no age rows. Default: the nearest power of two to the scan's total, over 2^24, which doubles or halves as the total moves")
@option("-m", "--mem", default=None, help="DuckDB memory limit (default DuckDB's)")
@option("-o", "--out", "out_dir", type=Path, required=True, help="Output dir: `age-pyramid-<bin>.parquet` per bin")
@option("-t", "--threads", default=None, type=int, help="DuckDB threads (default DuckDB's)")
@argument("path_sort", type=Path)
def age_pyramid(check: bool, age_floor: int | None, mem: str | None, out_dir: Path, threads: int | None, path_sort: Path) -> None:
    """The age chart's tiers (`age-pyramid-<bin>.parquet`, specs/done/age-index.md) from a scan's `path` sort
    (`path-index.parquet`: what `path-index -P` writes, which has none), for `index-sync` to publish beside it (`index-write`
    writes them itself, from the layer-2s). Prints the summary as JSON."""
    from .index_verify import Mismatch, build_age_pyramid

    try:
        s = build_age_pyramid(path_sort, out_dir, mem=mem, threads=threads, check=check, floor=age_floor)
    except Mismatch as e:
        err(f"age-pyramid: {e}")
        raise SystemExit(1) from None
    err(f"age-pyramid: floor {s['floor']}, {len(s['bins'])} tiers → {out_dir}{' (checked)' if check else ''}")
    print(json.dumps(s))


@main.command("index-verify")
@option("-b", "--bucket", "buckets", multiple=True, required=True, help="A bucket of the scan (repeatable): every listed bucket must be one, and each one's totals are reported (0 when empty)")
@option("-d", "--date", "scan", required=True, callback=scan_id_option, help="The scan id (recorded in the report)")
@option("-g", "--gen", default=None, help="The index generation (recorded in the report)")
@option("-l", "--listing", "listings", multiple=True, required=True, help="The scan's listing parquet glob(s) (repeatable): `bucket, size_bytes, created`")
@option("-m", "--mem", default=None, help="DuckDB memory limit (default DuckDB's)")
@option("-o", "--out", type=Path, default=None, help="Write the report here (`verification.json`); always printed")
@option("-s", "--snapshots", type=Path, required=True, help="The scan's snapshot dir (`path-index -o`): `meta.json`, `age.json`")
@option("-t", "--threads", default=None, type=int, help="DuckDB threads (default DuckDB's)")
@argument("path_sort", type=Path)
def index_verify(buckets: tuple[str, ...], scan: str, gen: str | None, listings: tuple[str, ...], mem: str | None, out: Path | None,
                 snapshots: Path, threads: int | None, path_sort: Path) -> None:
    """Check a scan's index against the listings it was built from (`index_verify.verify_index`): per-bucket and total
    bytes / objects in the `path` sort and the snapshot's `meta.json`, the `age.json` histogram, and (where written
    beside the sort) the age pyramids and the `bysize` sort. Exit 1 on the first mismatch, writing nothing."""
    from .index_verify import Mismatch, verify_index

    try:
        report = verify_index(path_sort, listings, snapshots, buckets, scan=scan, gen=gen, mem=mem, threads=threads)
    except Mismatch as e:
        err(f"index-verify {scan}: {e}")
        raise SystemExit(1) from None
    text = json.dumps(report, indent=2) + "\n"
    if out:
        out.write_text(text)
    err(f"index-verify {scan}: {report['totals']['objects']:,} objects, {report['totals']['bytes']:,} B over {len(buckets)} buckets: ok")
    print(text, end="")


@main.command("index-recut")
@option("-c", "--check", is_flag=True, help="Then check the re-cut `bysize`'s root and depth-1 views against per-path sums over the `path` sort (`bysize_check`), printed as `check` in the JSON; exit 1 unless every view is exact")
@option("-m", "--mem", default="8GB", help="DuckDB memory limit")
@option("-p", "--threads", default=8, type=int, help="DuckDB threads")
@option("-r", "--row-group-rows", default=8192, type=int, help="Parquet row-group size of the re-cut sorts (default 8192, the store's)")
@option("-t", "--tier", "tiers", multiple=True, default=("bysize",), type=Choice(["path", "bysize"]), help="Sorts to re-cut (repeatable; default `bysize`)")
@option("-W", "--work", type=Path, required=True, help="Local work dir (created; must not exist): the source copy, the cut, DuckDB's spill")
@argument("src")
@argument("out")
def index_recut(check: bool, mem: str, threads: int, row_group_rows: int, tiers: tuple[str, ...], work: Path, src: str, out: str) -> None:
    """Re-cut a published store generation's sorts from its `path` sort: SRC is
    the generation dir holding `path-index.parquet`, OUT a new generation dir
    (local or a URL, e.g. `gs://<bucket>/listing/<scan>/index/<gen>`) that
    must not hold the sorts yet — nothing published is overwritten. Writes
    each sort under its served name with its `.groups.json` and
    `.groups.parquet`; `index-sync -v <variant> -g <gen>` then points the scan
    at it (spec `bysize-path-total.md`: a labeled `bysize` keyed on the
    path's total)."""
    from .index import recut_sorts

    sorts = recut_sorts(src, out, tiers=tiers, work=work, mem=mem, threads=threads, row_group_rows=row_group_rows)
    res: dict = {"src": src, "out": out, "sorts": sorts}
    ok = True
    if check:
        from .bysize_check import check_views

        con = duckdb.connect()
        con.execute(f"SET memory_limit='{mem}'; SET threads={threads}; SET temp_directory='{work / '.duckdb-tmp'}'")
        checks = check_views(str(work / "src.parquet"), str(work / "out" / "path-index-bysize.parquet"), con=con)
        res["check"] = [{**asdict(c), "exact": c.exact} for c in checks]
        for c in checks:
            err(f"check {c.path or '(root)'}: thr {c.thr:,.0f}; {c.equal}/{c.ref_paths} paths exact (candidate {c.cand_paths}); per-slice: {c.slice_short} short + {c.slice_missing} missing, {c.slice_missing_bytes:,} B; {c.groups} groups / {c.rows:,} rows")
        ok = all(c.exact for c in checks)
    print(json.dumps(res))
    if not ok:
        raise SystemExit(1)


@main.command("over-time-groups")
@option("-b", "--bucket", envvar="DATA_BUCKET", default=None, help="Data bucket whose Batch mount (/gcs/<bucket>) is the default -p; default $DATA_BUCKET")
@option("-c", "--check", "check_gid", default=None, help="Rebuild this sealed group (its last scan id) under -o and compare it with the published one, row for row; publish and sync nothing (exit 1 if they differ)")
@option("-g", "--gen", required=True, help="Generation id for the published index dirs (the run's, e.g. the job's $GEN)")
@option("-I", "--interval-store", default=None, help="Store to reconstruct retired scans from (default: primary's data root; secondary stores must name their own)")
@option("-K", "--group-size", default=None, type=int, help="Scans per sealed group (default: disky_cloud.overtime.OVER_TIME_GROUP_SIZE)")
@option("-l", "--layer2-prefix", default=None, help="Layer-2 dir template with `{scan}` (default $LAYER2_PREFIX; one of the two is required)")
@option("-m", "--mem", default="8GB", help="DuckDB memory limit")
@option("-n", "--dry-run", is_flag=True, help="Print the groups that would be built; write nothing")
@option("-o", "--out", "out_dir", type=Path, required=True, help="Work dir for the group builds")
@option("-p", "--publish-root", default=None, help="Where the published dirs live: a local/mounted dir or an fsspec URL (`r2://<bucket>`, `s3://…`, `gs://…`; default /gcs/<bucket>, the Batch mount); groups land at <root>/<layer2>/index/<gen>/")
@option("-r", "--data-root", default=None, help="Root the D1 `path` pointer dirs resolve against, a dir or URL like -p (default: the publish root)")
@option("-s", "--store", default="primary", help="The store these index rows belong to (specs/done/multi-store.md): `primary` (default) or a secondary store's `STORES_JSON` key")
@option("-t", "--threads", default=8, type=int, help="DuckDB threads")
@option("-T", "--tmp", "tmp_dir", type=Path, default=None, help="DuckDB spill dir (default: <out>/.duckdb-tmp)")
def over_time_groups(
    bucket: str | None,
    check_gid: str | None,
    gen: str,
    interval_store: str | None,
    group_size: int | None,
    layer2_prefix: str | None,
    mem: str,
    dry_run: bool,
    out_dir: Path,
    publish_root: str | None,
    data_root: str | None,
    store: str,
    threads: int,
    tmp_dir: Path | None,
) -> None:
    """Seal the next over-time groups (specs/done/obs-axis-indexing.md Phase 1, the
    capped-K shape): partition every scan with a synced `path` index into fixed
    K-scan groups, oldest first, and for each group not yet in the manifest
    build its over-time MS, publish it under the group's LAST scan's layer-2 dir
    (`<layer2>/index/<gen>/over-time.parquet` + scans sidecar), sync the footer
    (`index_schema`/`index_row_groups` as variant `over-time`) and, last, write
    the `pyramid_multiscans` row the site routes by. Idempotent: sealed groups
    never change, so a re-run only appends. Prints `{"groups": [<gid>, …]}` for
    the caller to `publish-r2` each new group's scan dir. The < K tail is served
    by `/api/series`'s per-scan fallback.

    Both roots may be URLs (`blobfs`): the scans' sorts are read in place
    (streamed through a registered `pyarrow` dataset, so `r2://` takes its
    endpoint and profile from `blobfs`, not a DuckDB secret), and each group
    is uploaded beside its last scan's layer 2."""
    import time

    import pyarrow.parquet as pq
    from disky import blobfs

    from .index_footer import index_dir, sync_d1, synced_variants
    from .overtime import OVER_TIME_FILE, OVER_TIME_GROUP_SIZE, OVER_TIME_SCANS, OVER_TIME_VARIANT, group_sources, multiscan_row, sealed_groups, sync_manifest, synced_groups, write_over_time_index

    K = group_size or OVER_TIME_GROUP_SIZE
    l2 = resolve_layer2(layer2_prefix, "-l/--layer2-prefix")
    if publish_root is None and bucket is None:
        raise UsageError("need -p (the publish root) or -b/$DATA_BUCKET (its Batch mount)")
    root = (publish_root or f"/gcs/{bucket}").rstrip("/")
    data = (data_root or root).rstrip("/")
    dates = sorted({d for d, v in synced_variants(store=store) if v == "path"})
    done = synced_groups(store=store)
    todo = [g for g in sealed_groups(dates, K) if g[-1] not in done]
    err(f"over-time-groups: {len(dates)} indexed scans → {len(sealed_groups(dates, K))} sealed groups of {K}, {len(done)} in the manifest, {len(todo)} to build")
    if check_gid is not None:
        todo = [g for g in sealed_groups(dates, K) if g[-1] == check_gid and check_gid in done]
        if not todo:
            raise UsageError(f"-c {check_gid}: not the last scan of a sealed group in the manifest")
    if dry_run:
        for g in todo:
            err(f"  would build {g[-1]}: {g[0]}..{g[-1]} ({len(g)} scans)")
        print(json.dumps({"groups": [g[-1] for g in todo], "dry_run": True}))
        return
    built: list[str] = []
    for g in todo:
        gid = g[-1]
        t0 = time.time()
        paths: list[tuple[str, str]] = []
        for d in g:
            dir_ = index_dir(d, "path", store=store)
            if dir_ is None:
                raise SystemExit(f"over-time-groups: no `path` pointer for {d} (group {gid})")
            paths.append((d, f"{data}/{dir_}/path-index.parquet"))
        pairs = group_sources(paths, out_dir / gid, interval_store=interval_store or (data if store == "primary" else None), mem=mem, threads=threads)
        summ = write_over_time_index(pairs, out_dir / gid, mem=mem, threads=threads, tmp_dir=tmp_dir)
        if check_gid is not None:
            pub = index_dir(gid, OVER_TIME_VARIANT, store=store)
            if pub is None:
                raise SystemExit(f"over-time-groups: -c {gid}: no `{OVER_TIME_VARIANT}` pointer")
            ours = pq.read_table(summ["file"])
            theirs = blobfs.read_table(f"{root}/{pub}/{OVER_TIME_FILE}")
            scans_pub = f"{root}/{pub}/{OVER_TIME_SCANS}"
            if blobfs.is_url(scans_pub):
                with blobfs.open_read(scans_pub) as f:
                    published_scans = f.read()
            else:
                published_scans = Path(scans_pub).read_bytes()
            same = ours.equals(theirs) and Path(summ["scans_file"]).read_bytes() == published_scans
            err(f"over-time-groups: -c {gid}: {ours.num_rows:,} rows rebuilt in {time.time() - t0:.0f}s, "
                f"published {theirs.num_rows:,}: {'equal' if same else 'DIFFERENT'}")
            print(json.dumps({"group": gid, "equal": same, "rows": ours.num_rows, "published_rows": theirs.num_rows, "seconds": round(time.time() - t0)}))
            if not same:
                raise SystemExit(1)
            return
        key = f"{l2.format(scan=gid).rstrip('/')}/index/{gen}"
        dest = f"{root}/{key}"
        for f in (summ["file"], summ["scans_file"]):
            blobfs.put(f, f"{dest}/{Path(f).name}")
        n = sync_d1(gid, f"{dest}/{Path(summ['file']).name}", variant="over-time", gen=gen, key=key, store=store)
        sync_manifest(multiscan_row(g, written_at_ms=int(time.time() * 1000), store=store))
        err(f"over-time-groups: sealed {gid} ({g[0]}..{gid}, {len(g)} scans, {summ['rows']:,} intervals, {n} row groups) → {key}")
        built.append(gid)
    print(json.dumps({"groups": built}))


@main.command("churn")
@option("-c", "--column", "columns", multiple=True, help="Only compare these value columns (repeatable; default: every non-key column both files share)")
@option("-m", "--mem", default="8GB", help="DuckDB memory limit")
@option("-o", "--out", "out_dir", type=Path, default=None, help="Also write the delta (`delta.parquet`, `delta-objects.parquet`) here and report its bytes")
@option("-t", "--threads", default=4, type=int, help="DuckDB threads")
@option("-T", "--tmp", "tmp_dir", type=Path, default=None, help="DuckDB spill dir (default: DuckDB's)")
@argument("a")
@argument("b")
def churn_cmd(columns: tuple[str, ...], mem: str, out_dir: Path | None, threads: int, tmp_dir: Path | None, a: str, b: str) -> None:
    """Rows added / removed / changed from scan A to scan B (specs/storage-consolidation.md
    phase 3): A and B are two `path` sorts (or layer-2s) — local paths; stage
    remote ones first. Keyed `(depth, path)` (+ an owner label both carry),
    joined one depth at a time; counts per `kind` and per changed column, as
    JSON on stdout."""
    from .churn import scan_churn

    con = duckdb.connect()
    con.execute(f"SET memory_limit='{mem}'; SET threads={threads}")
    if tmp_dir is not None:
        con.execute(f"SET temp_directory='{tmp_dir}'")
    print(json.dumps(scan_churn(a, b, out_dir=out_dir, columns=list(columns) or None, con=con), indent=1))


@main.command("over-time-churn")
@argument("groups", nargs=-1, required=True)
def over_time_churn_cmd(groups: tuple[str, ...]) -> None:
    """Per-scan dir churn (changed / added / removed paths at each scan boundary)
    of sealed over-time groups (`over-time.parquet`, local paths), as JSON lines
    on stdout — one object per group."""
    from .churn import group_churn

    con = _connect()
    for g in groups:
        print(json.dumps({"group": g, **group_churn(g, con=con)}))


@main.command("index-sync")
@option("-A", "--age-only", is_flag=True, help="Only the age-pyramid variants (a ladder-only backfill; the other variants keep their pointer)")
@option("-b", "--bucket", envvar="DATA_BUCKET", default=None, help="Root holding the index tiers, when -d is absent: an fsspec URL (`r2://<bucket>`, `s3://…`, `gs://…`), a local/mounted dir, or a bare name (a GCS bucket); default $DATA_BUCKET")
@option("-d", "--dir", "listing_dir", default=None, help="Dir holding the parquets: local/mounted, or an fsspec URL (`r2://<bucket>/<key>`, `gs://…`); default <bucket>/<key>")
@option("-F", "--sorts-only", is_flag=True, help="Only the store's sorts (path, bysize, and their by-user copies where written)")
@option("-g", "--gen", required=True, help="Generation stamp these files belong to (the run's GEN; `legacy` for a pre-generation layout)")
@option("-k", "--key", required=True, help="Bucket-relative dir the parquets live under — what the site reads (the deployment's layout, e.g. `<layer-2>/index/<gen>`)")
@option("-L", "--local", is_flag=True, help="Write to the local wrangler D1 instead of --remote")
@option("-m", "--meta", default=None, help="The scan's snapshot `meta.json` (local path or URL): its `started` is recorded on each pointer (`index_schema.started`, the scan picker's time for a date-only id). Absent, or a meta without one: the pointers keep the start they hold")
@option("-M", "--snapshots", default=None, help="The store's snapshot dir (local path or URL): `-m` defaults to `<dir>/<DATE>/meta.json`, and after the pointers every other date-only scan of the store still without a start takes its own meta's (the backfill, folded into each sync; one D1 read once filled)")
@option("-p", "--pointer-only", is_flag=True, help="Only flip the pointers, after `-r` staged the rows: refuses (exit 1, nothing flipped) unless every present variant's rows in D1 match its footer; a variant already pointed at this generation is a no-op")
@option("-r", "--rows-only", is_flag=True, help="Only upload the row groups (+ the cold footer files), tagged with the generation — invisible until `-p` flips the pointers. Re-runnable (rows are INSERT OR REPLACE)")
@option("-R", "--no-d1-rows", is_flag=True, help="Write no row group to D1: the rows half writes only the cold footer files (`.groups.parquet`/`.json`), and the pointer flips once D1 holds none of the generation's rows and its cold footer all of them (specs/lean-scans.md §1.4). The site plans such a generation from its cold footer: for a store whose reads the interval store serves")
@option("-s", "--store", default="primary", help="The store these index rows belong to (specs/done/multi-store.md): `primary` (default) or a secondary store's `STORES_JSON` key")
@option("-v", "--variant", "variants", multiple=True, type=Choice(list(INDEX_VARIANTS)), help="Only sync these variants (default: all)")
@argument("date", callback=scan_id_option)
def index_sync(
    age_only: bool,
    bucket: str | None,
    listing_dir: str | None,
    sorts_only: bool,
    gen: str,
    key: str,
    local: bool,
    meta: str | None,
    snapshots: str | None,
    pointer_only: bool,
    rows_only: bool,
    no_d1_rows: bool,
    store: str,
    variants: tuple[str, ...],
    date: str,
) -> None:
    """Publish a scan's index-tier footers to D1 (index_row_groups + the
    index_schema pointer) — one generation of files under one bucket dir.
    Per variant the row groups land first, tagged with the generation, and the
    pointer (gen, dir) flips last, so the site moves from the previous complete
    generation to this one with no window (specs/done/view-serving.md). Needs
    CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID in the env. `--store` files
    the rows under a secondary store (variants recorded as
    `<store>:<variant>`, the `store` column set — needs the store migration;
    specs/done/multi-store.md). The default, the primary, writes exactly the
    pre-stores SQL.

    The two halves can run apart (a job uploads the rows while other steps
    still run, and lists the scan later): `-r` uploads the rows only — no
    reader sees them, every D1 read names the pointer's generation — and `-p`
    flips the pointers only, once it has checked every present variant's
    rows are complete (count and rg range against the footer), all variants
    before any flip. Between the two, nothing may gc this date's rows (an
    `index-gc` of the same scan, or a REPROC's sync of another generation):
    `-p` would refuse, and `-r` must run again.

    `-m <meta.json>` records the scan's `started` on each pointer
    (`index_schema.started`, which the site's scan picker reads); without it a
    re-sync keeps the start a pointer already holds. `-M <snapshot dir>` does
    the same from `<dir>/<DATE>/meta.json`, then fills every other date-only
    scan of the store still without a start from its own meta there (so a job
    passing `-M` needs no separate backfill; `index-started` prints one).

    `-R` keeps the row groups out of D1 (each one a few D1 row writes, then as
    many deletes when retention retires it): the cold footer files and the
    pointer only. For a store the site serves from the interval store, where
    the per-scan sorts are read only as a fallback (specs/lean-scans.md §1.4)."""
    from disky import blobfs

    from .index_footer import (
        SORT_VARIANTS,
        IncompleteGeneration,
        bucket_base,
        check_flip,
        check_store,
        exists,
        fill_starts,
        flip_d1,
        groups_parquet_path,
        meta_started,
        not_uploaded,
        sync_d1,
    )

    try:
        check_store(store)
    except ValueError as e:
        raise UsageError(str(e)) from None
    if listing_dir is None and bucket is None:
        raise UsageError("need -d (the generation dir) or -b/$DATA_BUCKET (its root)")
    if rows_only and pointer_only:
        raise UsageError("-r and -p are the two halves of one sync: pass at most one (neither = both, rows then pointer)")
    if local and (rows_only or pointer_only or no_d1_rows):
        raise UsageError("-r/-p/-R run against the remote D1 only")
    if (meta or snapshots) and rows_only:
        raise UsageError("-m/-M record starts on the pointers, which -r doesn't write (pass them to the -p half)")
    if snapshots and local:
        raise UsageError("-M fills starts on the remote D1 only")
    if snapshots and not meta:
        own = f"{snapshots.rstrip('/')}/{date}/meta.json"
        meta = own if blobfs.exists(own) else None
    started = meta_started(meta) if meta else None

    base = listing_dir or f"{bucket_base(bucket).rstrip('/')}/{key}"
    todo = variants or tuple(INDEX_VARIANTS)
    if sorts_only:
        todo = tuple(v for v in todo if v in SORT_VARIANTS)
    if age_only:
        todo = tuple(v for v in todo if v.startswith("age-pyramid"))
    # A generation holds only some variants (`path-index` writes no age
    # pyramid or over-time tier; by-user sorts only where the scan attributes
    # ownership; a generation before the store has no `bysize`); an absent
    # file is skipped, not fatal — otherwise every variant after it in
    # `INDEX_VARIANTS` order went unsynced.
    skipped = []
    present = []
    for variant in todo:
        path = f"{base}/{INDEX_VARIANTS[variant]}"
        if exists(path):
            present.append((variant, path))
        else:
            skipped.append(variant)
    pre = f"index-sync: {'' if store == 'primary' else f'[{store}] '}{date}"
    # The pointers name `key` under the bucket the site reads; footers read from a local `-d` say nothing about
    # what is there. Never list a generation that isn't uploaded (a dry run's local tiers listed in a prod D1 500'd
    # its newest scan): with a local `-d`, the bucket must hold each present variant at `key`.
    remote = None
    if not local and not rows_only and listing_dir is not None and not blobfs.is_url(listing_dir) and present:
        if bucket is None:
            raise UsageError("-d is a local dir: pass -b (the root the site reads) so index-sync can check the generation is uploaded there before listing it")
        remote = f"{bucket_base(bucket).rstrip('/')}/{key}"
        missing = not_uploaded(remote, [INDEX_VARIANTS[v] for v, _ in present])
        if missing:
            err(f"index-sync: refusing to list {date} gen {gen}: not uploaded under {remote}: {', '.join(missing)}")
            raise SystemExit(1)
    if no_d1_rows and not pointer_only:
        for variant, path in present:
            n = sync_d1(date, path, variant=variant, gen=gen, key=key, store=store, rows_only=True, d1_rows=False)
            if rows_only:
                err(f"{pre} [{variant}] gen {gen} @ {key} — {n} row groups in the cold footer only, pointer not flipped")
    # Without D1 rows the site plans from the cold footer: it must be where the site reads, not only in a local `-d`.
    if no_d1_rows and remote is not None:
        missing = not_uploaded(remote, [groups_parquet_path(INDEX_VARIANTS[v]) for v, _ in present])
        if missing:
            err(f"index-sync: refusing to list {date} gen {gen}: not uploaded under {remote}: {', '.join(missing)}")
            raise SystemExit(1)
    if pointer_only or (no_d1_rows and not rows_only):
        try:
            flips = [check_flip(date, path, variant=variant, gen=gen, key=key, store=store, started=started, d1_rows=not no_d1_rows) for variant, path in present]
        except IncompleteGeneration as e:
            err(f"index-sync: refusing to flip any pointer — {e}")
            raise SystemExit(1) from None
        cold = ", cold footer only" if no_d1_rows else ""
        for f in flips:
            flipped = flip_d1(f)
            err(f"{pre} [{f.variant}] gen {gen} @ {key} — {'pointer flipped' if flipped else 'already pointed'} ({f.n} row groups{cold})")
    elif not no_d1_rows:
        for variant, path in present:
            n = sync_d1(date, path, variant=variant, gen=gen, key=key, remote=not local, store=store, rows_only=rows_only, started=started)
            err(f"{pre} [{variant}] gen {gen} @ {key} — {n} row groups ({'local' if local else 'remote'}){', pointer not flipped' if rows_only else ''}")
    if skipped:
        err(f"index-sync: {date} gen {gen} @ {key} — skipped {len(skipped)} absent variant(s): {', '.join(skipped)}")
    if not present:
        err(f"index-sync: no variant file under {base}")
        raise SystemExit(1)
    if snapshots:
        filled = fill_starts(snapshots, store)
        if filled:
            err(f"index-sync: {'' if store == 'primary' else f'[{store}] '}filled `started` on {len(filled)} earlier scan(s): {', '.join(d for d, _ in filled)}")


@main.command("index-started")
@option("-s", "--store", default="primary", help="The D1 store the scans' pointers belong to: `primary` (default) or a secondary store's `STORES_JSON` key")
@argument("snapshots")
def index_started(store: str, snapshots: str) -> None:
    """Print the SQL that backfills `index_schema.started` (the scan picker's
    start time for a date-only id) from each `<scan id>/meta.json` under
    SNAPSHOTS (a local dir or fsspec URL, e.g. `r2://<bucket>/snapshots/<store
    dir>`): one `UPDATE` per scan whose meta has a `started`, on the store's
    `path` pointer, only where none is recorded. Writes nothing itself: run the
    output with `wrangler d1 execute <db> --remote --file <out.sql>`. A scan
    without a D1 pointer matches no row (a no-op)."""
    from .index_footer import check_store, snapshot_starts, started_sql

    try:
        check_store(store)
    except ValueError as e:
        raise UsageError(str(e)) from None
    starts = snapshot_starts(snapshots)
    known = [(scan, started) for scan, started in starts if started is not None]
    for scan, started in known:
        print(started_sql(scan, started, store))
    missing = [scan for scan, started in starts if started is None]
    err(f"index-started: {len(starts)} scans under {snapshots}, {len(known)} with a start{f'; none for {len(missing)}: ' + ', '.join(missing) if missing else ''}")


@main.command("index-gc")
@option("-b", "--base", envvar="DATA_BUCKET", default=None, help="Where the pointers' dirs live, for -r's cold-footer check: the data bucket (default $DATA_BUCKET), a mounted dir, or an fsspec URL (`r2://bucket`)")
@option("-F", "--files", "targets", multiple=True, help="Also delete the files of generation dirs no pointer names (repeatable): `gs://<bucket>` (the scan store), `r2` (the R2 serving bucket: `$R2_BUCKET`, via publish-r2's `R2_*` env), `r2://<bucket>` (same creds), another fsspec URL (`s3://<bucket>`) or a local/mounted dir (`/…`, `./…`). Only under scans with a `path` pointer; never a pointed dir; never one younger than -m")
@option("-m", "--min-age", default="2d", help="-F's grace period: a generation whose newest object is younger is kept, so an in-flight reindex is never raced; e.g. 36h, 2d (default)")
@option("-n", "--dry-run", is_flag=True, help="Print what would go (D1 rows counted; generation dirs per store with bytes, and totals); delete nothing")
@option("-r", "--retain", type=int, default=None, help="Retention: also retire the store sorts' row groups of every scan older than the newest N whose `.groups.parquet` exists (their pointers stay; the reader range-reads that cold footer instead). A variant without one keeps its rows (warned): backfill it with `index-blob`")
@option("-R", "--no-rows", is_flag=True, help="Skip the D1 row sweep (e.g. an -F pass over every scan after the job's per-scan row sweep)")
@option("-s", "--store", default="primary", help="The store these index rows belong to (specs/done/multi-store.md): `primary` (default) or a secondary store's `STORES_JSON` key")
@option("-w", "--workers", default=8, type=int, help="-F: concurrent listings (default 8)")
@argument("dates", nargs=-1)
def index_gc(
    base: str,
    targets: tuple[str, ...],
    min_age: str,
    dry_run: bool,
    retain: int | None,
    no_rows: bool,
    store: str,
    workers: int,
    dates: tuple[str, ...],
) -> None:
    """Delete row groups of index generations no pointer names — a REPROC's
    previous generation, or a sync that died before flipping. All synced
    scans by default; DATES to restrict. With -r, the retention pass too.

    With -F, also those generations' files (`<layer-2>/index/<gen>/`) in each
    target store (`disky_cloud.gen_gc`): dirs no `index_schema` row names, under
    scans that have a `path` pointer, older than -m. E.g. the backlog over
    every scan, GCS + R2, dry run first:

        dt-cloud index-gc -R -n -F gs://$DATA_BUCKET -F r2
    """
    import time

    from .gen_gc import open_store, parse_age, sweep
    from .index_footer import d1_variant, gc_d1, pointers, retire_d1, synced_variants

    if dry_run and retain is not None:
        raise UsageError("-n covers the row sweep and -F, not -r")
    try:
        grace = parse_age(min_age)
    except ValueError as e:
        raise UsageError(str(e)) from None
    stores = [open_store(t) for t in targets]
    if not no_rows:
        todo = dates or sorted({d for d, _ in synced_variants(store=store)})
        for d in todo:
            n = gc_d1(d, store=store, dry_run=dry_run)
            err(f"index-gc: {d} — {n} stale row groups {'would be ' if dry_run else ''}deleted")
    if stores:
        sweep(
            pointers(), stores,
            now=time.time(), min_age=grace, dry_run=dry_run, reread=pointers,
            path_variant=d1_variant("path", store), dates=dates or None, workers=workers,
        )
    if retain is not None:
        retired, skipped = retire_d1(retain, store=store, base=base or data_bucket())
        for d, v, n in retired:
            err(f"index-gc: retired {d} [{v}] — {n} row groups (its .groups.parquet serves it now)")
        for d, v, missing in skipped:
            err(f"index-gc: WARNING kept {d} [{v}] in D1 — no cold footer at {missing} (backfill: dt-cloud index-blob -P {d})")


@main.command("footer-evict")
@option("-A", "--adopt", is_flag=True, help="First track the store sorts synced before the footer LRU (rows in D1, no `footer_cache` entry, cold footer present) as hot, read today: one GROUP BY over their rows — run once after the migration")
@option("-b", "--base", envvar="DATA_BUCKET", default=None, help="-A's cold-footer check: where the pointers' dirs live (default $DATA_BUCKET), a mounted dir, or an fsspec URL (`r2://bucket`)")
@option("-B", "--max-rows", type=int, envvar="FOOTER_CACHE_MAX_ROWS", default=None, help="The budget: the most `index_row_groups` rows the hot entries keep (default $FOOTER_CACHE_MAX_ROWS, else 1,000,000)")
@option("-g", "--grace", type=int, default=None, help="Seconds an evicted entry keeps its rows (readers' handles outlive a demotion by ≤ 60 s); default 120")
@option("-n", "--dry-run", is_flag=True, help="Report what one pass would demote and delete; write nothing")
@option("-s", "--store", default="primary", help="-A: the store whose sorts to adopt (`primary`, or a `STORES_JSON` key); eviction spans every store")
@option("-W", "--no-wait", is_flag=True, help="One pass only: demote, and delete what earlier passes demoted (the admin route's `POST /api/footer-cache`); default waits out the grace and deletes this pass's too")
@option("-y", "--max-bytes", type=int, envvar="FOOTER_CACHE_MAX_BYTES", default=None, help="…and the most bytes (text columns + 64 per row; default $FOOTER_CACHE_MAX_BYTES, else no byte cap)")
def footer_evict(
    adopt: bool,
    base: str | None,
    max_rows: int | None,
    grace: int | None,
    dry_run: bool,
    store: str,
    no_wait: bool,
    max_bytes: int | None,
) -> None:
    """Evict the footer LRU (specs/done/footer-lru.md) down to its budget: the
    least recently read `hot` entries (scan, sort, generation) are demoted —
    readers serve their cold `.groups.parquet` from then on, and a later read
    refills them — and their `index_row_groups` rows deleted once the grace
    has passed. The same pass as the site's `POST /api/footer-cache`; what a
    scan job runs after `index-sync` (in place of `index-gc -r N`). Needs the
    D1 migration `0022_footer_cache.sql`."""
    import time

    from . import index_footer as F

    rows = F.DEFAULT_MAX_ROWS if max_rows is None else max_rows
    grace_s = F.EVICT_GRACE_S if grace is None else grace
    if adopt:
        if dry_run:
            raise UsageError("-A writes (it tracks entries); run it without -n")
        adopted, skipped = F.adopt(store=store, base=base or data_bucket())
        for e in adopted:
            err(f"footer-evict: adopted {e.date} [{e.variant}] gen {e.gen} — {e.rows} rows")
        for d, v, missing in skipped:
            err(f"footer-evict: WARNING left {d} [{v}] untracked — no cold footer at {missing}")

    def report(ev: F.Eviction) -> None:
        n, r, b = ev.hot
        err(f"footer-evict: {n} hot entries, {r} rows, {b} bytes (budget {rows} rows{'' if max_bytes is None else f', {max_bytes} bytes'})")
        for e in ev.demoted:
            err(f"footer-evict: {'would demote' if dry_run else 'demoted'} {e.date} [{e.variant}] gen {e.gen} — {e.rows} rows, last read day {e.last_access_day}")
        for e in ev.deleted:
            err(f"footer-evict: {'would delete' if dry_run else 'deleted'} {e.date} [{e.variant}] gen {e.gen} — {e.rows} rows")

    ev = F.evict(rows, max_bytes, grace=grace_s, dry_run=dry_run)
    report(ev)
    if ev.demoted and not (dry_run or no_wait):
        err(f"footer-evict: waiting {grace_s}s for readers' handles before deleting the demoted rows")
        time.sleep(grace_s)
        report(F.evict(rows, max_bytes, grace=grace_s))


@main.command("index-dir")
@option("-s", "--store", default="primary", help="The store these index rows belong to (specs/done/multi-store.md): `primary` (default) or a secondary store's `STORES_JSON` key")
@option("-v", "--variant", default="path", type=Choice(list(INDEX_VARIANTS)), help="Which variant's dir")
@argument("date", callback=scan_id_option)
def index_dir_cmd(store: str, variant: str, date: str) -> None:
    """Print the bucket-relative dir holding a scan's index variant (the D1
    pointer). Exits 1, printing nothing, when that (date, variant) was never
    synced."""
    from .index_footer import index_dir

    d = index_dir(date, variant, store=store)
    if d is None:
        raise SystemExit(1)
    print(d)


@main.group("cost-labels", invoke_without_command=True)
@option("-c", "--component", help="This job's `component` label (scan, listing, static-names, sweep, …); required unless a subcommand runs")
@option("-j", "--json", "as_json", is_flag=True, help="A JSON object (default: `k=v,…`, for gcloud's `--labels` / `--update-labels`)")
@pass_context
def cost_labels_cmd(ctx: Context, component: str | None, as_json: bool) -> None:
    """Print the cost-attribution labels: `$DISKY_LABELS` (`app`, `deployment` required) plus `component`.

    For shell submitters and `gcloud … --update-labels` (specs/done/cost-labels.md, specs/done/cost-labels-required.md);
    `audit` finds Batch spend that carries none."""
    if ctx.invoked_subcommand is not None:
        return
    from .cost_labels import render

    print(render(component, "json" if as_json else "gcloud"))


@cost_labels_cmd.command("audit")
@option("-d", "--days", type=int, default=7, show_default=True, help="The window: cost lines whose usage started in the last DAYS days")
@option("-p", "--project", help="The project the BigQuery job runs (and bills) in (default: `$GCP_PROJECT` / ADC's)")
@option("-t", "--table", "billing_table", required=True, help="The billing export table, `project.dataset.table` (`gcp_billing_export_v1_…`)")
def cost_labels_audit(days: int, project: str | None, billing_table: str) -> None:
    """Batch VMs no deployment owns: the window's Compute Engine cost lines with a `batch-job-id` label but no `deployment`.

    Read-only BigQuery over the billing export. Prints `job_id  first_day  $net` per job (net = cost + credits) and a
    total, and exits 1 if there are any; nothing, exit 0, when every Batch VM in the window is labelled."""
    from .cost_labels import audit_lines, audit_sql, query_rows
    from .gcp import gcp_project

    lines = audit_lines(query_rows(audit_sql(billing_table, days), project or gcp_project()))
    for line in lines:
        print(line)
    if lines:
        err(f"cost-labels audit: {len(lines) - 1} Batch jobs in the last {days} days carry no `deployment` label")
        raise SystemExit(1)


@main.group("batch")
def batch_group() -> None:
    """Batch jobs from shell: submitted through the same labelled choke point as dt-cloud's own (`batch.submit_job`)."""


@batch_group.command("submit")
@option("-b", "--bucket", "buckets", multiple=True, help="A bucket the job reads or writes by URL (repeatable): region-checked like the ones it mounts")
@option("-c", "--component", required=True, help="The job's `component` cost label (e.g. `race`, `analysis`, `access`)")
@option("-e", "--exists-ok", is_flag=True, help="A job already named JOB_ID (409) counts as submitted: its name is printed, exit 0")
@option("-L", "--region", help="Batch region (default: `$BATCH_REGION`; there is no other)")
@option("-p", "--project", help="GCP project (default: `$GCP_PROJECT` / ADC's)")
@option("-r", "--retry-for", type=float, default=0, help="Retry a 429, a 5xx or a connection failure with exponential backoff for up to this many seconds, then exit 1 (needs -e)")
@option("-t", "--time-id", is_flag=True, help="JOB_ID is a strftime template over the current UTC time (e.g. `scan-%Y%m%d`: one job per UTC day)")
@option("-w", "--waited", is_flag=True, help="The caller (or the person running it) waits on the job's end and reports its failure; without it the job is detached, and must alert through its own Batch events (notifications + an `events` label)")
@option("-X", "--cross-region", is_flag=True, help="Submit a job that runs outside the region of a bucket it mounts or names (`-b`); also `$BATCH_CROSS_REGION=1`")
@argument("job_id")
@argument("spec_file", type=File("r"))
def batch_submit(
    buckets: tuple[str, ...],
    component: str,
    exists_ok: bool,
    region: str | None,
    project: str | None,
    retry_for: float,
    time_id: bool,
    waited: bool,
    cross_region: bool,
    job_id: str,
    spec_file,
) -> None:
    """Submit SPEC_FILE (a Batch job's JSON, `-` = stdin) as JOB_ID, labelled from `$DISKY_LABELS` + `-c` (and
    `$SCAN_RUN_ID` / `$SCAN_ID` when set) on the job and its allocation policy, `$DISKY_LABELS` forwarded into its tasks'
    env. Deployment scripts and ad-hoc jobs (races, analysis) submit through it, never gcloud's own submit: a spec
    missing a required label is refused (`batch.submit_job`). Prints the job's name.

    The region is `-L`, else `$BATCH_REGION`: with neither, an error (there is no default). A job whose VMs run outside
    the location of a bucket it mounts (gcsfuse volumes) or names (`-b`) is refused (`batch.check_region`: its reads and
    writes there are billed as inter-region transfer) unless `-X`; a bucket whose location can't be read is noted on
    stderr and not checked.

    A job is detached unless `-w` says the caller, or the person running it, waits on its end: a detached job's failure
    reaches someone only through its own Batch events (`batch.unalerted`: `notifications` publishing `JOB_STATE_CHANGED`
    to the deployment's events topic, and an `events: alert` label; a scan head, component `scan`, needs only the
    notifications), and one without them is refused (`batch.Unalerted`).

    An idempotent submit (a scheduled one): `-t` names the job for its period (`batch.job_id_at`), `-e` counts that job
    already existing as done, and `-r` retries transient failures, which the id makes safe: a retry after an answer lost
    once Batch created the job meets that job (409), never starts a second. A repeated trigger in the same period is a
    no-op the same way."""
    from .batch import SubmitFailed, job_id_at, submit_job
    from .cost_labels import label_batch_spec
    from .deploy import batch_region

    if retry_for and not exists_ok:
        raise UsageError("-r/--retry-for needs -e/--exists-ok: without it, a retry after a lost answer fails on the job it created")
    if time_id:
        try:
            job_id = job_id_at(job_id, dt.datetime.now(dt.timezone.utc))
        except ValueError as e:
            raise UsageError(str(e)) from e
    spec = label_batch_spec(json.load(spec_file), component)
    try:
        print(submit_job(spec, job_id, batch_region(region, "pass -L/--region"), project, waited=waited, buckets=buckets,
                         cross_region=cross_region or None, exists_ok=exists_ok, retry_for=retry_for))
    except SubmitFailed as e:
        print(e, file=sys.stderr)
        raise SystemExit(1) from e


@main.command("labels")
@option("-a", "--attribution", "attributions", multiple=True, help="Attribution parquet(s) (as `path-index -a`)")
@option("-i", "--identities", "identities_path", envvar=IDENTITIES_ENV, default=None, help=f"identities.yaml path or URL, needed with -a (${IDENTITIES_ENV}): the deployment's roster, kept outside the repo")
@option("-l", "--listing", "listings", required=True, multiple=True, help="Listing parquet glob(s) — path-glob rules expand against their dirs")
@option("-o", "--out", "out_dir", type=Path, required=True, help="Output dir: one labels-<bucket>.parquet per bucket")
def labels(attributions: tuple[str, ...], identities_path: str | None, listings: tuple[str, ...], out_dir: Path) -> None:
    """Export mgu's attribution as DT label tables — `(prefix, usr)` per bucket,
    prefix relative to the bucket — for `disk-tree import -e duckdb -L
    labels-<bucket>.parquet -c usr` (spec specs/done/mgu-scale-unification.md §B): the
    same prefix map `path-index` attributes with, so the two cascades can be
    compared slice for slice."""
    import duckdb

    from .viz import write_labels

    con = duckdb.connect()
    for bucket, n in write_labels(con, listings, attributions, identities_path, out_dir).items():
        err(f"labels: {bucket}: {n} prefixes → {out_dir / f'labels-{bucket}.parquet'}")


@main.command("index-blob")
@option("-a", "--all", "all_dates", is_flag=True, help="Every scan with a synced pointer (instead of DATES)")
@option("-b", "--bucket", envvar="DATA_BUCKET", required=True, help="Data bucket holding the index tiers; default $DATA_BUCKET")
@option("-d", "--dir", "listing_dir", default=None, help="Local/mounted/gs:// dir holding the parquets (default: gs://<bucket>/<key>); one DATE only")
@option("-g", "--gen", default=None, help="Generation the files belong to: `{gen}` in -k (needs -k); default: each variant's D1 pointer dir")
@option("-J", "--from-json", is_flag=True, help="Build the .groups.parquet from the .groups.json already beside the tier, not the tier's own footer (implies -P)")
@option("-k", "--key", default=None, help="Bucket-relative dir template the parquets live under, `{date}` = the scan id, `{gen}` = -g (the deployment's layout, e.g. `<prefix>/{date}/index/{gen}`); default: each variant's D1 pointer dir")
@option("-n", "--dry-run", is_flag=True, help="Print what would be written; write nothing")
@option("-P", "--parquet-only", is_flag=True, help="Only the cold footer tier (`.groups.parquet`); leave the .groups.json as it is")
@option("-s", "--store", default="primary", help="The store whose pointers name the dirs (no -g): `primary` (default) or a secondary store's `STORES_JSON` key")
@option("-S", "--sorts-only", is_flag=True, help="Only the store's sorts (`SORT_VARIANTS`: what `index-gc -r` retires)")
@option("-v", "--variant", "variants", multiple=True, type=Choice(list(INDEX_VARIANTS)), help="Only these variants (default: all)")
@argument("dates", nargs=-1)
def index_blob(
    all_dates: bool,
    bucket: str,
    listing_dir: str | None,
    gen: str | None,
    from_json: bool,
    key: str | None,
    dry_run: bool,
    parquet_only: bool,
    store: str,
    sorts_only: bool,
    variants: tuple[str, ...],
    dates: tuple[str, ...],
) -> None:
    """Write each tier's footer sidecars beside its parquet — the cold footer
    tier `<tier>.groups.parquet` and the `<tier>.groups.json` blob, the rows
    `index-sync` puts in D1. The backfill for generations synced before
    `index-sync` wrote them: `index-gc -r` retires a scan's rows from D1 only
    once its `.groups.parquet` exists, and the site then range-reads it
    (specs/done/path-store.md §1.6). E.g. before lowering retention on gcs:

        dt-cloud index-blob -a -S -P

    Each variant's dir comes from `-d`/`-k`/`-g`, else its D1 pointer; an
    absent tier (a deployment writes only some variants) is skipped."""
    from .index_footer import SORT_VARIANTS, exists, extract, groups_parquet_path, index_dir, read_groups_blob, synced_variants, write_groups_blob, write_groups_parquet

    if all_dates == bool(dates):
        raise UsageError("give DATES or -a, not both")
    if listing_dir and (all_dates or len(dates) > 1):
        raise UsageError("-d names one scan's dir: one DATE only")
    if gen is not None and key is None:
        raise UsageError("-g needs -k: the bucket-relative dir is the deployment's layout (no default)")
    if key is not None and "{gen}" in key and gen is None:
        raise UsageError("-k names `{gen}`: pass -g")
    by_pointer = not (listing_dir or gen is not None or key is not None)
    synced = synced_variants(store=store) if all_dates or by_pointer else []
    todo_dates = sorted({d for d, _ in synced}) if all_dates else list(dates)
    todo_vars = variants or tuple(INDEX_VARIANTS)
    if sorts_only:
        todo_vars = tuple(v for v in todo_vars if v in SORT_VARIANTS)
    have = set(synced)
    for date in todo_dates:
        for variant in todo_vars:
            if listing_dir:
                base = listing_dir
            elif key is not None:
                base = f"gs://{bucket}/{key.format(date=date, gen=gen)}"
            else:
                if (date, variant) not in have:
                    continue
                k = index_dir(date, variant, store=store)
                if k is None:
                    continue
                base = f"gs://{bucket}/{k}"
            path = f"{base}/{INDEX_VARIANTS[variant]}"
            if not exists(path):
                err(f"index-blob: {date} [{variant}] no tier at {path}; skipped")
                continue
            if dry_run:
                err(f"index-blob: {date} [{variant}] would write {groups_parquet_path(path)}{'' if parquet_only or from_json else ' + .groups.json'}")
                continue
            schema, rows = read_groups_blob(path) if from_json else extract(path)
            out, n = write_groups_parquet(path, schema, rows)
            err(f"index-blob: {date} [{variant}] {len(rows)} groups → {out} ({n:,} B)")
            if not (parquet_only or from_json):
                out, n = write_groups_blob(path, schema, rows)
                err(f"index-blob: {date} [{variant}] {len(rows)} groups → {out} ({n:,} B)")


@main.command("index-extras")
@option("-a", "--attribution", "attributions", multiple=True, required=True, help="Attribution parquet(s) (as `path-index -a`)")
@option("-i", "--identities", "identities_path", envvar=IDENTITIES_ENV, required=True, help=f"identities.yaml path or URL (${IDENTITIES_ENV}): the deployment's roster, kept outside the repo")
@option("-o", "--out", "out_dir", type=Path, default=None, help="Where to write attr.tsv (default: beside the index)")
@option("-P", "--path-index", "path_index", type=Path, required=True, help="Floor-free path-index.parquet of the scan (every dir is a row)")
@argument("date")
def index_extras(attributions: tuple[str, ...], identities_path: str, out_dir: Path | None, path_index: Path, date: str) -> None:
    """Backfill a scan's provenance sidecar (`attr.tsv`) from its floor-free
    path index + attribution parquets: each attributing prefix's user /
    source / evidence. `path-index` writes the same file for a fresh scan."""
    import duckdb

    from .extras import write_extras
    from .viz import prefix_labels

    con = duckdb.connect()
    src = f"read_parquet('{path_index}')"
    con.execute(f"CREATE TEMP VIEW idx_dirs AS SELECT DISTINCT path AS fp FROM {src}")
    # Path-glob rules expand against `(bucket, name)` dirs — from the index's own paths.
    con.execute(
        "CREATE TEMP VIEW listing_dirs AS SELECT split_part(fp, '/', 1) AS bucket,"
        " CASE WHEN position('/' IN fp) > 0 THEN substr(fp, position('/' IN fp) + 1) END AS name FROM idx_dirs"
    )
    pfx_df = prefix_labels(con, attributions, identities_path, "listing_dirs")
    counts = write_extras(pfx_df, out_dir or path_index.parent)
    err(f"index-extras {date}: {json.dumps(counts)}")


@main.command("warm-cache")
@option("-b", "--be", "backends", multiple=True, type=Choice(["idx", "vm"]), default=("idx",), show_default=True, help="Backend(s) to warm: `idx` (the index reader, a page's default) and/or `vm` (`?be=vm`: `vmd`'s answers, cached under their own keys; a site without VM mode serves the index reader's instead)")
@option("-d", "--date", help="Scan to warm (default: latest under --root)")
@option("-j", "--jobs", default=4, type=int, help="Concurrent requests (default 4)")
@option("-n", "--dry-run", is_flag=True, help="Print the request paths; fetch nothing")
@option("-r", "--root", help="Snapshots root: a dir or URL (`r2://<bucket>/snapshots`, `gs://…`); default gs://$DATA_BUCKET/snapshots[/$SNAPSHOTS_SUBDIR]")
@option("-S", "--series-only", is_flag=True, help="Only each path's size-over-time series (`/api/series`): what a new interval-store run makes cold, warmed as it lands")
@option("-t", "--token", help="Site read token (default $SITE_TOKEN)")
@option("-u", "--url", "site_url", default=None, help="Site base (default $SITE_URL)")
@option("-v", "--vm-wait", type=int, default=0, help="With `-b vm`: first wait up to this many seconds for the site to answer the scan from `vmd` (its pack sync pulls a new pack every ~10 min); VM answers aren't warmed when it doesn't (exit 0), nor at once on a site without VM mode")
@option("-W", "--widths", default="512,1280,1536,1792,1920", help="Canvas widths to warm (the client sends ceil(innerWidth/128)*128; default = phone + common laptops)")
def warm_cache(backends: tuple[str, ...], date: str | None, jobs: int, dry_run: bool, root: str | None, series_only: bool, token: str | None, site_url: str | None, vm_wait: int, widths: str) -> None:
    """Warm the site's subtree + diff caches for a scan: replay the home
    page's default requests (the subtree, the diff span chips 1d/3d/7d/14d/30d
    and the previous-scan pair: each one's first paint, `depth=1`, and its full
    read, exactly as the page sends them) at the common canvas
    widths, so the first viewer anywhere gets a cache hit (colo cache + global
    KV). Exits nonzero for failed requests; explicit view refusals (409) are reported separately. The pipeline may
    continue with a failed warm-up phase, since the view can be computed on demand."""
    from . import warm as wm

    # Deployment config: SITE_URL, DATA_BUCKET, SNAPSHOTS_SUBDIR (the job exports them).
    site_url = resolve_site_url(site_url)
    root = root or f"gs://{data_bucket()}/snapshots" + (f"/{os.environ['SNAPSHOTS_SUBDIR'].strip('/')}" if os.environ.get('SNAPSHOTS_SUBDIR') else '')
    dates = wm.scan_dates(root)
    if not dates:
        raise SystemExit("warm-cache: no scans under root")
    date = date or dates[-1]
    if date not in dates:
        raise SystemExit(f"warm-cache: {date} is not a published scan")
    # Auth: an agent bearer token (`-t` / SITE_TOKEN — the app gate), or a
    # Cloudflare Access service-token pair (CF_ACCESS_CLIENT_ID/SECRET — a
    # whole-host edge-gated deployment). Same request either way.
    def auth() -> dict[str, str]:
        tok = site_token(token)
        cid, csec = env_secret("CF_ACCESS_CLIENT_ID"), env_secret("CF_ACCESS_CLIENT_SECRET")
        if tok:
            return {"Authorization": f"Bearer {tok}"}
        if cid and csec:
            return {"CF-Access-Client-Id": cid, "CF-Access-Client-Secret": csec}
        raise SystemExit("warm-cache: need SITE_TOKEN (or -t), or CF_ACCESS_CLIENT_ID + CF_ACCESS_CLIENT_SECRET")

    headers: dict[str, str] | None = None
    targets = wm.env_paths()
    if targets is None:
        # No `WARM_PATHS`: the root + its top level, as the site lists them.
        headers = auth()
        targets = wm.top_paths(site_url, headers, date)
    paths = [wm.series_url(t) for t in targets] if series_only else wm.plan(date, dates, targets, tuple(int(w) for w in widths.split(",")))
    if dry_run:
        for p in wm.for_backends(paths, backends):
            print(p)
        return
    headers = headers or auth()
    if "vm" in backends and vm_wait > 0:
        why = wm.wait_vm(lambda: wm.vm_probe(site_url, headers, date), vm_wait)
        if why:
            err(f"warm-cache: not warming VM answers for {date}: {why}")
            backends = tuple(b for b in backends if b != "vm")
            if not backends:
                return
    paths = wm.for_backends(paths, backends)
    res = wm.warm(site_url, headers, paths, jobs=jobs)
    err(wm.summary(res, date))
    if any(status not in (200, 409) for _, status, _, _ in res):
        raise SystemExit(1)


@main.group()
def lifecycle() -> None:
    """Bucket lifecycle rules as a tracked file: `pull` (live → JSON), `diff`
    (file vs live), `push` (file → bucket, whole-config write + read-back
    verification), `gc-rule` (print the S3 bucket-wide noncurrent-version GC
    rule to add to a file). `gs://<bucket>` reads GCS (ADC: the job SA, or
    your gcloud application-default login); a bare name is S3 / CAIOS with the
    keys from the env (see `sweep`). Several `-b` → one JSON map keyed by
    bucket, the per-scan snapshot shape."""


def _lifecycle_clients(buckets: tuple[str, ...], endpoint: str | None = None):
    """The S3 and/or GCS client the given bucket URIs need (`None` for a cloud
    none of them name), so one `pull` can snapshot a mixed set. `endpoint`: the S3
    buckets' (default `$SWEEP_S3_ENDPOINT`)."""
    from .lifecycle import is_gcs

    gcs = s3 = None
    if any(is_gcs(b) for b in buckets):
        from google.cloud import storage

        gcs = storage.Client()
    if any(not is_gcs(b) for b in buckets):
        from .sweep import s3_client

        s3 = s3_client(endpoint)
    return s3, gcs


_LC_BUCKET = option("-b", "--bucket", "buckets", multiple=True, help="`gs://<bucket>` (GCS) or a bare S3 bucket name; repeatable (default $SWEEP_BUCKET)")


def _lc_buckets(buckets: tuple[str, ...]) -> tuple[str, ...]:
    if buckets:
        return buckets
    from .sweep import sweep_bucket

    return (sweep_bucket(),)


@lifecycle.command("pull")
@_LC_BUCKET
@option("-E", "--endpoint", help="The S3 buckets' endpoint (default $SWEEP_S3_ENDPOINT)")
@option("-k", "--keep-going", is_flag=True, help="A bucket whose rules can't be read (e.g. no `storage.buckets.get`) is reported and left out, instead of failing the whole pull — for the job's fleet snapshot")
@option("-o", "--out", type=Path, help="Write here instead of stdout")
def lifecycle_pull(buckets: tuple[str, ...], endpoint: str | None, keep_going: bool, out: Path | None) -> None:
    """One bucket → the bare rule list; several → `{<bucket>: rules}` in this order."""
    from .lifecycle import dump, dump_map, pull_any, pull_many

    buckets = _lc_buckets(buckets)
    s3, gcs = _lifecycle_clients(buckets, endpoint)
    if len(buckets) == 1:
        text = dump(pull_any(buckets[0], s3=s3, gcs=gcs), bucket=buckets[0])
    else:
        text = dump_map(pull_many(list(buckets), s3=s3, gcs=gcs, keep_going=keep_going))
    if out is None:
        sys.stdout.write(text)
    else:
        out.write_text(text)
        err(f"lifecycle: {', '.join(buckets)} → {out}")


@lifecycle.command("diff")
@_LC_BUCKET
@argument("path", type=Path)
def lifecycle_diff(buckets: tuple[str, ...], path: Path) -> None:
    """Exit 1 when PATH (intended) differs from the live rules of the one -b bucket."""
    from .lifecycle import diff_any, load, pull_any

    (bucket,) = _lc_buckets(buckets)
    s3, gcs = _lifecycle_clients((bucket,))
    d = diff_any(bucket, load(str(path)), pull_any(bucket, s3=s3, gcs=gcs))
    print(json.dumps(d))
    if any(d.values()):
        sys.exit(1)


@lifecycle.command("push")
@_LC_BUCKET
@option("-n", "--dry-run", is_flag=True, help="Print the diff that would be applied; touch nothing")
@argument("path", type=Path)
def lifecycle_push(buckets: tuple[str, ...], dry_run: bool, path: Path) -> None:
    """Replace the one -b bucket's lifecycle configuration with PATH (read back + verified)."""
    from .lifecycle import diff_any, load, pull_any, push_any

    (bucket,) = _lc_buckets(buckets)
    s3, gcs = _lifecycle_clients((bucket,))
    intended = load(str(path))
    base = pull_any(bucket, s3=s3, gcs=gcs)
    d = diff_any(bucket, intended, base)
    if not any(d.values()):
        err(f"lifecycle: {bucket} already matches {path}")
        return
    err(f"lifecycle: {'would apply' if dry_run else 'applying'} to {bucket}: {json.dumps(d)}")
    if dry_run:
        return
    live = push_any(bucket, intended, base=base, s3=s3, gcs=gcs)  # refuses if live moved since the diff
    err(f"lifecycle: {bucket} now has {len(live)} rule(s), verified")


@lifecycle.command("gc-rule")
@option("-d", "--days", default=1, help="NoncurrentDays (1 while versioning is off; the undo window when it's on)")
@option("-p", "--prefix", default="", help="Scope (default: whole bucket)")
def lifecycle_gc_rule(days: int, prefix: str) -> None:
    from .lifecycle import gc_rule

    print(json.dumps(gc_rule(days, prefix), indent=2))


@main.group("plan-sweep")
def plan_sweep() -> None:
    """Plan-first deletion on CoreWeave: build manifests from a plan and execute them (boto3/CAIOS)."""


from .sweep_analysis import analyze_preserved_cmd
plan_sweep.add_command(analyze_preserved_cmd)


@plan_sweep.command("manifest")
@option("-d", "--date", required=True, help="Scan id (SNAP_ID) whose layer-2 parquet to pin")
@option("-I", "--interval-store", envvar="SWEEP_INTERVAL_STORE", help="Review source for retired scan files (default $R2_ARCHIVE, else the data store)")
@option("-l", "--l2", "l2_path", help="Layer-2 parquet path (default: /gcs/<data>/cw-l2/<date>/<bucket>.parquet)")
@option("-o", "--out", required=True, help="Output dir for manifest/ + plan-summary.json")
@argument("plan_path")
def plan_sweep_manifest(date: str, interval_store: str | None, l2_path: str | None, out: str, plan_path: str) -> None:
    """Expand a curated PLAN (json) into an object-level deletion manifest.

    Deletes nothing; reads the pinned layer-2 parquet and writes
    manifest/<bucket>.parquet + plan-summary.json under --out. An item staged
    as of another scan (plan.json `as_of`) keeps only the keys that scan's
    layer-2 (`cw-l2/<scan>/<bucket>.parquet`) has with the same mtime."""
    import json

    from .sweep import build_manifest, load_plan

    plan = load_plan(plan_path)

    def l2_for(scan: str) -> str:
        from disky import blobfs
        from .sweep_source import review_source

        root = f"/gcs/{data_bucket()}"
        path = f"{root}/cw-l2/{scan}/{plan.bucket}.parquet"
        if blobfs.exists(path):
            return path
        err(f"manifest: {scan} layer-2 retired; reconstructing the selected objects from the interval store")
        prefixes = plan.sweep if scan == date else [p for p in plan.sweep if plan.as_of.get(p) == scan]
        exact = plan.objects if scan == date else [p for p in plan.objects if plan.as_of.get(p) == scan]
        return review_source(interval_store or os.environ.get("R2_ARCHIVE") or root, scan, plan.bucket, prefixes, exact,
                             Path(out) / "review" / f"{scan}.parquet")

    # Items staged as of another scan are checked against that scan's layer-2.
    summary = build_manifest(l2_path or l2_for(date), plan, out, date=date, l2_for=l2_for)
    err(f"manifest: {summary['objects']} objects, {summary['bytes']} bytes -> {summary['manifest']}")
    print(json.dumps(summary))


@plan_sweep.command("execute")
@option("-r", "--for-real", is_flag=True, help="Actually delete (may be permanent); default is a dry run")
@option("-s", "--min-soft-delete-days", default=0, type=IntRange(0, 90), help="Refuse --for-real on a bucket retaining deleted data for less (versioning + a noncurrent rule); 0 requires nothing")
@option("-w", "--delete-workers", default=None, type=IntRange(1, 128), help="DeleteObjects calls in flight (default `sweep.DELETE_WORKERS`)")
@argument("run_dir")
def plan_sweep_execute(for_real: bool, min_soft_delete_days: int, delete_workers: int | None, run_dir: str) -> None:
    """Execute the manifest under RUN_DIR against an S3-style store (boto3).

    Default is a dry run (touches nothing). `--for-real` deletes reviewed keys
    whose (size, mtime) still match. With no `-s` minimum, bucket versioning is
    not required and deletions may be permanent."""
    import json

    from .sweep import execute_plan

    s = execute_plan(run_dir, for_real=for_real, min_soft_delete_days=min_soft_delete_days,
                     **({"delete_workers": delete_workers} if delete_workers else {}))
    err(
        f"{'REAL' if for_real else 'DRY'}: {s['deleted_objects']} objs / {s['deleted_bytes']} bytes; "
        f"gone {s['skipped_gone']} overwritten {s['skipped_overwritten']} "
        f"drift {s['drift_new']} failed {s['delete_failed']}"
    )
    print(json.dumps(s))
    if s["delete_failed"]:
        raise SystemExit(1)


@plan_sweep.command("undo")
@option("-n", "--dry-run", is_flag=True, help="Report what would be restored without touching anything")
@option("-p", "--prefix", "prefixes", multiple=True, help="Restrict undo to keys under this prefix (repeatable)")
@argument("run_dir")
def plan_sweep_undo(dry_run: bool, prefixes: tuple[str, ...], run_dir: str) -> None:
    """Undo a real run under RUN_DIR: remove its delete markers. Must run before
    `purge`. Exits 1 unless every logged key is live again (a key the bucket didn't
    retain is `unrecoverable`)."""
    import json

    from .sweep import undo_run

    s = undo_run(run_dir, prefixes=list(prefixes) or None, dry_run=dry_run)
    err(f"{'DRY ' if dry_run else ''}undo: restored {s['restored']} (failed {s['restore_failed']}, already live {s['already_live']}, unrecoverable {s['unrecoverable']})")
    print(json.dumps(s))
    if s["restore_failed"] or s["unrecoverable"]:
        raise SystemExit(1)


@plan_sweep.command("purge")
@option("-n", "--dry-run", is_flag=True, help="Report what would be purged without touching anything")
@argument("run_dir")
def plan_sweep_purge(dry_run: bool, run_dir: str) -> None:
    """Permanently drop the versions a real run's delete left behind under RUN_DIR
    — the irreversible space-reclaim stage, after the undo hold. A logged key that
    is live now is left whole. Exits 1 if any version couldn't be dropped."""
    import json

    from .sweep import purge_run

    s = purge_run(run_dir, dry_run=dry_run)
    err(f"{'DRY ' if dry_run else ''}purge: {s['purged_versions']} versions / {s['purged_bytes']} bytes (failed {s['purge_failed']}, live keys skipped {s['skipped_live']})")
    print(json.dumps(s))
    if s["purge_failed"]:
        raise SystemExit(1)


@plan_sweep.command("canary")
@option("-b", "--bucket", required=True, help="The bucket to probe (its own fresh `<prefix>/<run>/` keys only)")
@option("-p", "--prefix", default="disky-canary/conditional-delete", help="Where the run's keys go")
def plan_sweep_canary(bucket: str, prefix: str) -> None:
    """Does the sweep's S3 store (`$SWEEP_S3_ENDPOINT`) enforce a delete's ETag precondition, on `DeleteObject`
    (`If-Match`) and per item on `DeleteObjects` (single-part and multipart ETags on each, and a stale item beside a current one
    in one call)? Writes, overwrites and deletes only its own keys, then removes every version of them
    (`sweep_canary.py`). Prints the JSON summary; exit 0 when every probe is enforced, 1 when any isn't."""
    import json

    from .sweep import s3_client
    from .sweep_canary import conditional_delete_canary

    s = conditional_delete_canary(s3_client(), bucket, prefix)
    for p in s["probes"]:
        err(f"{p['kind']}: stale ETag → {p['stale']} ({'object kept' if p['survived_stale'] else 'object DELETED'}); current ETag → {p['current']} · {'ENFORCED' if p['enforced'] else 'NOT ENFORCED'}")
    err(f"cleanup: {s['cleaned']} versions removed under {s['prefix']}, {s['left']} keys left")
    print(json.dumps(s))
    if not all(p["enforced"] for p in s["probes"]):
        raise SystemExit(1)


@main.group()
def sweep() -> None:
    """The GCS executor's phases — manifest / execute / undo (specs/done/staged-delete.md)."""


@sweep.command("sync-progress")
@option("-i", "--interval", default=0, type=int, help="Repeat until the job ends (≥30 seconds); default backfills once")
@option("-o", "--sql-output", default=None, help="Export INSERT SQL instead of writing D1 (for local browser verification)")
@argument("job_name")
def sweep_sync_progress(interval: int, sql_output: str | None, job_name: str) -> None:
    """Backfill/tail a recorded Batch run's task-log progress into D1."""
    from .sweep_progress import sync_progress

    sync_progress(job_name, interval, sql_output)


def _failure_recorded(step: str, out_param: str = "out") -> Callable:
    """A failed step's reason in `<out>/failure.json`, then the failure as it was. A run refused before `record_run_start` has
    no `deletion_runs` row, and Batch's own event only says "exit code 1": `/api/sweep/jobs` reads this for the row's "why" and
    the Slack thread (`sweepFailure.ts`). A step killed from outside (out of memory, a pre-emption) leaves none."""
    def decorate(fn: Callable) -> Callable:
        @wraps(fn)
        def run(**kwargs: Any) -> None:
            try:
                fn(**kwargs)
            except Exception as error:
                _write_failure(kwargs[out_param], step, error)
                raise
            except SystemExit as error:
                if error.code not in (None, 0):
                    _write_failure(kwargs[out_param], step, error.code)
                raise
        return run
    return decorate


def _write_failure(out: str | None, step: str, reason: object) -> None:
    """Best effort: never masks the failure being reported."""
    import fsspec

    if out is None:
        return
    try:
        fs, path = fsspec.core.url_to_fs(out)
        fs.makedirs(path, exist_ok=True)
        with fs.open(f"{path}/failure.json", "w") as fh:
            json.dump({"step": step, "reason": str(reason)[:2000], "ts": int(dt.datetime.now(dt.timezone.utc).timestamp())}, fh)
    except Exception as error:
        err(f"WARN: couldn't write {out}/failure.json: {error}")


def _start_recorded(record: Callable[[], str], for_real: bool) -> str | None:
    """The run's `deletion_runs` row, before its first delete. A real run refuses without one: `sweepReflect` closes a failed
    job with no row as a run that deleted nothing, which must never be said of one that did. A dry run has nothing to misreport."""
    try:
        return record()
    except Exception as error:
        if for_real:
            raise RuntimeError(f"real run refused before any delete: couldn't record its start in D1: {error}") from error
        err(f"WARN: deletion-run start record failed: {error}")
        return None


@sweep.command("manifest")
@option("-b", "--bucket", "only_buckets", multiple=True, help="Only these buckets (default: every bucket the plan names)")
@option("-d", "--date", required=True, help="Scan date whose listing to plan from (pinned)")
@option("-g", "--iv-gen", default=None, help="The interval store's generation an `as_of` hold reads (default its current)")
@option("-H", "--holds", type=Choice(["auto", "listing", "store"]), default="auto", show_default=True, help="Where an `as_of` scan's object identities come from: its raw listing, the interval store (-i), or the listing when it is there and the store otherwise")
@option("-i", "--interval-store", default=None, help="The interval store (a dir or URL, the readers' INDEX_R2 root) that answers for an `as_of` scan whose listing is gone (specs/lean-scans.md §3.1)")
@option("-j", "--workers", default=0, type=int, help="Concurrent listing shards (default 2 × CPUs, ≤ 64)")
@option("-o", "--out", default=None, help="Output dir (default gs://$DATA_BUCKET/sweep/<date>-p<plan_id>)")
@option("-p", "--plan", "plan_path", required=True, help="The dispatched plan.json (path or gs:// URL): its items are the delete set, and the buckets are the plan's (∩ -b)")
@option("-r", "--root", default=None, help="Listing root (gs:// or local mount; default gs://$DATA_BUCKET)")
@_failure_recorded("manifest")
def sweep_manifest(only_buckets: tuple[str, ...], date: str, iv_gen: str | None, holds: str, interval_store: str | None, workers: int, out: str | None,
                   plan_path: str, root: str | None) -> None:
    """Object-level manifest of a staged plan (specs/done/staged-delete.md): scan
    the pinned listing (every shard in parallel, row groups outside the staged
    prefixes pruned — `sweep_manifest.py`) and write per-bucket parquets of the
    ELIGIBLE keys — every key under a staged prefix — plus a category summary.
    The plan is the whole intent: nothing carves out. An item staged as of
    another scan (plan.json `as_of`) keeps only the keys that scan's listing
    has with the same generation (else `created`); the rest are counted as
    `skipped_after_as_of`. A scan whose listing is gone answers from the
    interval store (`-i`: the versions live at it, with their `generation`).
    Pure read + artifact write — deletes nothing."""
    import time

    import fsspec

    from .staged_plan import CATEGORIES, load_plan
    from .sweep_manifest import HoldSource, build_manifests

    if holds == "store" and interval_store is None:
        raise SystemExit("-H store needs the interval store (-i)")
    sp = load_plan(plan_path)
    buckets = [b for b in sp.buckets if not only_buckets or b in only_buckets]
    if not buckets:
        raise SystemExit(f"no plan bucket among -b {', '.join(only_buckets)} (plan {sp.plan_id} names {', '.join(sp.buckets)})")
    root = root or f"gs://{data_bucket()}"
    out = out or f"gs://{data_bucket()}/sweep/{date}-p{sp.plan_id}"
    err(f"sweep manifest: scan {date} from plan {sp.plan_id} ({sp.name!r}) → {out}"
        + f" · {sum(len(sp.sweep.get(b, ())) for b in buckets)} staged prefix(es)"
        + f" + {sum(len(sp.objects.get(b, ())) for b in buckets)} exact object(s) on {', '.join(buckets)}")
    # The staged prefixes are the run's bands: `sweep execute` lists one
    # segment below each and accounts per band, so every `deletion_bands` row
    # is one staged item.
    summary: dict = {
        "date": date, "plan_id": sp.plan_id, "plan_name": sp.name,
        "approved": [a for b in buckets for a in sp.bands(b)],
        # exact items (specs/done/file-assign.md): each matches its one key only,
        # and is its own band in the executor's accounting (absent when none,
        # so a prefix-only plan's summary is what it always was)
        **({"approved_objects": objs} if (objs := [a for b in buckets for a in sp.exact(b)]) else {}),
        # items staged as of another scan: their objects must be unchanged
        # in that scan too (else `skipped_after_as_of`)
        "as_of": {f"gs://{b}/{rel}": scan for b in buckets for rel, scan in sorted(sp.as_of.get(b, {}).items()) if scan != date},
        "buckets": {},
    }

    t0 = time.monotonic()
    summary["buckets"] = build_manifests(
        root, date, {b: sp.sweep.get(b, ()) for b in buckets}, out, workers=workers or None, as_of=sp.as_of,
        objects_by_bucket={b: sp.objects[b] for b in buckets if b in sp.objects},
        hold_source=HoldSource(holds, interval_store, iv_gen),
    )
    err(f"manifest: {time.monotonic() - t0:.0f}s")

    tot = {c: [0, 0] for c in CATEGORIES}
    for b in summary["buckets"].values():
        for c in CATEGORIES:
            if c in b:
                tot[c][0] += b[c]["bytes"]
                tot[c][1] += b[c]["objects"]
    summary["total"] = {c: {"bytes": v[0], "objects": v[1]} for c, v in tot.items() if v[1]}
    with fsspec.open(f"{out}/plan-summary.json", "w") as fh:
        json.dump(summary, fh, indent=2)
    err("\ntotals by category:")
    for c, (b, o) in tot.items():
        if o:
            err(f"  {c:16s} {b / 1e12:10.2f} TB  {o:>13,} objects")
    err(f"\nwrote {out}/plan-summary.json")
    _hard_exit()


@sweep.command("reuse-manifest")
@option("-b", "--bucket", "only_buckets", multiple=True, help="Exact reviewed bucket cut")
@option("-d", "--date", required=True, help="Pinned scan date")
@option("-o", "--out", required=True, help="New run directory; manifests must not exist")
@option("-p", "--plan", "plan_path", required=True, help="The new dispatch's plan.json")
@argument("source")
def sweep_reuse_manifest(
    only_buckets: tuple[str, ...],
    date: str,
    out: str,
    plan_path: str,
    source: str,
) -> None:
    """Reuse an identical completed DR's manifest; never delete anything."""
    from .sweep_reuse import reuse_manifest

    summary = reuse_manifest(source, plan_path, date, out, only_buckets)
    err(f"reused reviewed manifest from {source} → {out} ({len(summary['buckets'])} buckets)")
    print(json.dumps(summary, indent=2))
    _hard_exit()


@sweep.command("execute")
@option("-b", "--bucket", "only_buckets", multiple=True, help="Only these buckets")
@option("-D", "--drift", type=Choice(["skip", "proceed"]), default="skip", help="Dirs that gained new keys since the scan: skip (default) or proceed (manifest keys only — new keys always survive)")
@option("-m", "--max-root-objects", default=250_000, type=int, help="Split listing roots above this many manifest objects when safe")
@option("-s", "--min-soft-delete-days", default=7, type=IntRange(0, 90), help="Refuse --for-real on a bucket retaining soft deletes for less; 0 allows soft delete off, whose deletes are permanent")
@option("-w", "--workers", default=0, type=int, help="Concurrent directory re-lists (default 2 × CPUs, ≤ 16)")
@option("-W", "--delete-workers", default=32, type=int, help="Concurrent delete batches (100 objects each), shared by every re-list")
@option("--for-real", is_flag=True, help="Actually delete (default: dry-run writes would-delete/)")
@option("--no-record", is_flag=True, help="Skip the D1 deletion_runs/bands record (recorded by default)")
@argument("plan_dir")
@_failure_recorded("execute", "plan_dir")
def sweep_execute(only_buckets: tuple[str, ...], drift: str, max_root_objects: int, min_soft_delete_days: int, delete_workers: int, workers: int, for_real: bool, no_record: bool, plan_dir: str) -> None:
    """Execute (default: DRY-RUN) a `sweep manifest` plan: fresh re-list per
    eligible dir, generation-matched deletes of manifest∩live keys whose
    timeCreated is unchanged. The plan is the whole intent: nothing is
    re-classified. `--for-real` additionally requires `-s` days (default 7) of
    soft delete on every bucket; the run records the minimum it ran under."""
    import fsspec

    from .sweep_exec import DELETE_ATTEMPTS, execute_plan

    DELETE_ATTEMPTS_NOTE = f"{DELETE_ATTEMPTS} attempts"
    with fsspec.open(f"{plan_dir}/plan-summary.json") as fh:
        plan_summary = json.load(fh)
    err(f"execute {'FOR REAL' if for_real else '(dry-run)'} plan {plan_summary['plan_id']} ({plan_summary.get('plan_name')!r})")

    started = int(dt.datetime.now(dt.timezone.utc).timestamp())
    actor = os.environ.get("USER", "?")
    progress_run_id = None
    if not no_record:
        # The run's D1 row goes in now (finished NULL) so /staged lists it while
        # the re-list runs — hours, on the big bands; completed at the end.
        from .sweep_exec import record_run_start
        progress_run_id = _start_recorded(lambda: record_run_start(plan_summary, plan_dir, actor=actor, started_ts=started, for_real=for_real, buckets=only_buckets, min_soft_delete_days=min_soft_delete_days), for_real)
        if progress_run_id is not None:
            err(f"recorded deletion run {progress_run_id} (in progress)")
    # A clean stop: `sweep stop PLAN` drops PLAN/STOP (polled every 10 s), or
    # SIGTERM — roots not yet started are left for a re-run, everything done
    # is logged and recorded, and the job ends red (exit 130).
    import signal
    import threading
    from .sweep_exec import stop_file_watch
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    stop_file_watch(plan_dir, stop)

    def progress(snapshot: dict) -> None:
        from .sweep_progress import sample, write_samples

        if progress_run_id is not None:
            write_samples(progress_run_id, [sample(snapshot)])

    summary = execute_plan(
        plan_dir,
        for_real=for_real,
        only_buckets=only_buckets,
        drift=drift,
        workers=workers,
        delete_workers=delete_workers,
        max_root_objects=max_root_objects,
        min_soft_delete_days=min_soft_delete_days,
        stop=stop,
        on_progress=progress if not no_record else None,
    )
    finished = int(dt.datetime.now(dt.timezone.utc).timestamp())
    total = sum(b.get("delete_bytes", 0) for b in summary["buckets"].values())
    err(f"\n{'deleted' if for_real else 'would delete'}: {total / 1e12:.2f} TB total")
    failed = {b: v["failed_dirs"] for b, v in summary["buckets"].items() if v.get("failed_dirs")}
    if not no_record:
        from .sweep_exec import narrowest_retention, record_run
        # The undo deadline follows the narrowest window actually measured on
        # the buckets the run deleted from (the guard already refused anything under `-s`); none at 0.
        narrowest = narrowest_retention(summary["buckets"].values())
        try:
            run_id = record_run(summary, summary["_plan"], actor=actor, started_ts=started, finished_ts=finished, soft_delete_days=min_soft_delete_days if narrowest is None else narrowest, min_soft_delete_days=min_soft_delete_days)
            err(f"recorded deletion run {run_id}")
        except Exception as e:  # recording must never mask a completed run
            err(f"WARN: deletion-run record failed: {e}")
    if stop.is_set():
        skipped = sum(v.get("interrupted", {}).get("roots_skipped", 0) for v in summary["buckets"].values())
        err(f"STOPPED: {skipped:,} listing root(s) not started — re-run the plan to finish (done keys resolve as skipped_gone)")
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(130)
    if failed:
        # Logged and recorded above; the job still ends red so nobody reads
        # "succeeded" over deletes GCS never answered for.
        n = sum(d["objects"] for ds in failed.values() for d in ds)
        err(f"ERROR: {n:,} delete(s) in {sum(map(len, failed.values())):,} dir(s) got no definitive answer after {DELETE_ATTEMPTS_NOTE} — see `failed_dirs` in the summary; a re-run settles them (already-gone → skipped_gone)")
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(2)
    _hard_exit()


@sweep.command("batch-manifest")
@option("-b", "--bucket", "only_buckets", multiple=True, help="Only these buckets")
@argument("plan_dir")
def sweep_batch_manifest(only_buckets: tuple[str, ...], plan_dir: str) -> None:
    """Freeze a completed DR's delete decisions as generation-pinned CSVs."""
    from .sweep_batch import build_batch_manifests

    summary = build_batch_manifests(plan_dir, only_buckets=only_buckets)
    print(json.dumps(summary, indent=2))


@sweep.command("benchmark")
@option("-b", "--bucket", required=True, help="One target bucket from the plan")
@option("-j", "--workers", multiple=True, type=int, default=(8, 16, 32, 64), help="Listing concurrency to measure; repeatable")
@option("-m", "--max-root-objects", default=250_000, type=int, help="Executor root-splitting threshold")
@option("-n", "--roots", default=128, type=int, help="Representative listing roots to benchmark")
@option("-o", "--out", default=None, help="Optional JSON result path or URL")
@option("-r", "--max-results-per-root", default=50_000, type=int, help="Cap objects read from each root per trial")
@argument("plan_dir")
def sweep_benchmark(
    bucket: str,
    workers: tuple[int, ...],
    max_root_objects: int,
    roots: int,
    out: str | None,
    max_results_per_root: int,
    plan_dir: str,
) -> None:
    """Read-only cloud benchmark of the executor's real listing roots."""
    import fsspec

    from .sweep_benchmark import benchmark_listings

    result = benchmark_listings(
        plan_dir,
        bucket,
        workers=workers,
        roots=roots,
        max_root_objects=max_root_objects,
        max_results_per_root=max_results_per_root,
    )
    payload = json.dumps(result, indent=2)
    if out:
        with fsspec.open(out, "w") as fh:
            fh.write(payload + "\n")
        err(f"wrote {out}")
    print(payload)


@sweep.command("profile")
@option("-b", "--bucket", required=True, help="One reviewed target bucket")
@option("-g", "--groups", default=4, type=int, help="Spread manifest row groups to sample")
@option("-j", "--workers", default=4, type=int, help="Executor listing workers")
@option("-n", "--rows", default=10_000, type=int, help="Maximum manifest rows per sampled group")
@option("-o", "--out", "artifact_out", default=None, help="Empty diagnostic artifact directory or gs:// URL (includes remote log I/O)")
@option("-w", "--work-dir", required=True, help="Empty local directory for diagnostic artifacts and pstats")
@argument("plan_dir")
def sweep_profile(
    bucket: str,
    groups: int,
    workers: int,
    rows: int,
    artifact_out: str | None,
    work_dir: str,
    plan_dir: str,
) -> None:
    """Bounded dry-only executor profile; no deletes, no D1 writes."""
    from .sweep_profile import profile_executor

    print(json.dumps(profile_executor(plan_dir, bucket, work_dir, groups, rows, workers, artifact_out=artifact_out), indent=2))
    _hard_exit()


@sweep.command("benchmark-manifest")
@option("-b", "--bucket", required=True, help="One staged bucket")
@option("-d", "--date", required=True, help="Pinned listing date")
@option("-j", "--workers", default=4, type=int, help="Concurrent shards")
@option("-n", "--shards", default=4, type=int, help="Largest input shards to sample")
@option("-o", "--out", required=True, help="Empty diagnostic artifact directory or gs:// URL")
@option("-p", "--plan", "plan_path", required=True, help="Reviewed plan.json")
@option("-r", "--root", required=True, help="Listing store root")
@option("-w", "--work-dir", required=True, help="Empty local directory for staged input shards")
def sweep_benchmark_manifest(
    bucket: str,
    date: str,
    workers: int,
    shards: int,
    out: str,
    plan_path: str,
    root: str,
    work_dir: str,
) -> None:
    """Bounded manifest I/O benchmark, with exact row equality checks."""
    from .sweep_manifest_benchmark import benchmark_manifest_io

    result = benchmark_manifest_io(root, date, plan_path, bucket, out, work_dir, shards, workers)
    print(json.dumps(result, indent=2))
    _hard_exit()


@sweep.command("benchmark-delete")
@option("-j", "--workers", default=16, type=int, help="Scratch upload/delete workers (1..64)")
@option("-m", "--method", "methods", multiple=True, type=Choice(["xml", "json", "gcloud", "reviewed", "reviewed-warm"]), help="Methods to compare; reviewed-warm benchmarks the journal pipeline at an 8k/s scratch ceiling")
@option("-n", "--objects", default=10_000, type=int, help="New one-byte scratch objects per method (1..100000)")
@option("-s", "--verified-soft-delete-days", default=None, type=int, help="Scratch-only retention already verified by an admin; for job identities lacking bucket metadata access")
@argument("target")
def sweep_benchmark_delete(workers: int, methods: tuple[str, ...], objects: int, verified_soft_delete_days: int | None, target: str) -> None:
    """Create and delete bounded synthetic scratch data; never production data.

    TARGET must be gs://<bucket>/sweep/smoke-tests/delete-<unique-id>, outside
    `PROTECTED_BUCKETS` (comma-separated globs; required, '' for none).
    It must be empty and the bucket must retain soft deletes for seven days.
    """
    from .sweep_delete_benchmark import benchmark_deletes

    print(json.dumps(benchmark_deletes(target, objects, workers, methods or ("xml", "json", "gcloud"), verified_soft_delete_days=verified_soft_delete_days), indent=2))
    _hard_exit()


def _execute_generations(
    execute: Callable[..., dict],
    bucket_workers: int,
    only_buckets: tuple[str, ...],
    pacing: str,
    backend: str,
    workers: int,
    out: str,
    plan_path: str,
    max_rate: int,
    min_soft_delete_days: int,
    work_dir: str,
    exclude_runs: tuple[str, ...],
    for_real: bool,
    no_record: bool,
    source: str,
) -> None:
    """`execute-reviewed` / `execute-manifest`: run `execute` over SOURCE, recording the run in D1."""
    import signal
    import threading
    from .sweep_exec import narrowest_retention, record_run, record_run_start, stop_file_watch

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    stop_file_watch(out, stop)
    started = int(dt.datetime.now(dt.timezone.utc).timestamp())
    actor = os.environ.get("USER", "?")

    progress_run_id = None

    def prepared(plan: dict, soft_delete_days: int | None) -> None:
        nonlocal progress_run_id
        if for_real and not no_record:
            progress_run_id = _start_recorded(lambda: record_run_start(plan, out, actor, started, for_real, only_buckets, min_soft_delete_days, soft_delete_days), for_real)

    def progress(snapshot: dict) -> None:
        from .sweep_progress import sample, write_samples

        if progress_run_id is not None:
            write_samples(progress_run_id, [sample(snapshot)])

    summary = execute(source, plan_path, out, work_dir, for_real, only_buckets, backend, workers, max_rate, stop, on_prepared=prepared, bucket_workers=bucket_workers, exclude_runs=exclude_runs, on_progress=progress if not no_record else None, pacing=pacing, min_soft_delete_days=min_soft_delete_days)
    if for_real and not no_record:
        narrowest = narrowest_retention(summary["buckets"].values())
        try:
            record_run(summary, summary["_plan"], actor, started, int(dt.datetime.now(dt.timezone.utc).timestamp()), min_soft_delete_days if narrowest is None else narrowest, min_soft_delete_days)
        except Exception as error:
            err(f"WARN: deletion-run final record failed: {error}")
    failed = any(entry.get("failed_dirs") or entry.get("error") for entry in summary["buckets"].values())
    print(json.dumps({key: value for key, value in summary.items() if key != "_plan"}, indent=2))
    if stop.is_set() or failed:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(130 if stop.is_set() else 2)
    _hard_exit()


def _generation_options(source: str) -> Callable:
    """The options `execute-reviewed` and `execute-manifest` share: how to delete, whichever SOURCE says what."""
    def decorate(fn: Callable) -> Callable:
        for decorator in reversed((
            option("-B", "--bucket-workers", default=6, type=int, help="Concurrent buckets (1..6), sharing the delete-worker pool"),
            option("-b", "--bucket", "only_buckets", multiple=True, help=f"Subset of the {source}'s buckets"),
            option("-c", "--pacing", type=Choice(["guided", "adaptive"]), default="guided", help="Per-bucket feedback pacing; guided retains the GCS 2x/20m envelope, adaptive probes 25%/healthy minute"),
            option("-e", "--backend", type=Choice(["xml", "json"]), default="xml", help="Generation-addressed delete backend"),
            option("-j", "--workers", default=16, type=int, help="Concurrent full batches (1..64)"),
            option("-o", "--out", required=True, help="New output run directory for progress and undo records"),
            option("-p", "--plan", "plan_path", required=True, help=f"Current staged plan.json; must exactly match the {source}'s items"),
            option("-r", "--max-rate", default=8000, type=int, help="Per-bucket attempted-object/s ceiling, including retries; starts at ≤1000"),
            option("-s", "--min-soft-delete-days", default=7, type=IntRange(0, 90), help="Refuse --for-real on a bucket retaining soft deletes for less; 0 allows soft delete off, whose deletes are permanent"),
            option("-w", "--work-dir", required=True, help=f"Empty local directory for the pinned {source} cache"),
            option("-x", "--exclude-run", "exclude_runs", multiple=True, help="Subtract this drained run's reconciled settled identities; include its full resume chain"),
            option("--for-real", is_flag=True, help=f"Delete the {source}'s generations; default validates and writes a dry log"),
            option("--no-record", is_flag=True, help="Skip D1 run/band records (scratch only)"),
            argument("source"),
        )):
            fn = decorator(fn)
        return fn
    return decorate


@sweep.command("execute-reviewed")
@_generation_options("reviewed DR")
@_failure_recorded("execute-reviewed")
def sweep_execute_reviewed(**kwargs: Any) -> None:
    """Stream a completed DR's exact generations; no fresh relist/drift audit.

    Full pinned-log preflight, deletes recoverable for each bucket's retention
    (`-s`), bounded batches, progress, and per-object undo records. This is the web dispatch of a real run with a
    dry run of exactly its items.
    """
    from .sweep_reviewed import execute_reviewed

    _execute_generations(execute_reviewed, **kwargs)


@sweep.command("execute-manifest")
@_generation_options("manifest")
@_failure_recorded("execute-manifest")
def sweep_execute_manifest(**kwargs: Any) -> None:
    """Stream SOURCE's (a `sweep manifest` output dir) exact generations; no dry run, relist or drift audit.

    `execute-reviewed`'s executor, over the generations the manifest read from
    its scan's listing: every row is checked first (pinned artifact, a positive
    generation, under a staged item, totals, no identity twice), then the
    buckets' permissions and soft-delete retention. A zero or negative
    generation refuses the whole run. A null one is logged per object as
    `skipped_no_generation`, not deleted, and counted in the summary (a manifest
    of only those refuses). Only named generations are deleted, so a key written
    beside a manifest key survives, and its directory is still swept (no
    whole-dir drift skip). This is the web dispatch of a real run with no dry
    run of exactly its items.
    """
    from .sweep_reviewed import execute_manifest

    _execute_generations(execute_manifest, **kwargs)


@sweep.command("batch-submit")
@option("-b", "--bucket", "only_buckets", multiple=True, help="Only these buckets")
@option("--for-real", is_flag=True, help="Actually delete; default submits a managed dry run")
@option("-p", "--project", default=None, help="Job project (default $GCP_PROJECT / ADC project)")
@argument("plan_dir")
def sweep_batch_submit(only_buckets: tuple[str, ...], for_real: bool, project: str | None, plan_dir: str) -> None:
    """Submit generation-pinned Storage Batch Operations jobs, dry by default."""
    from .sweep_batch import submit_batch_jobs

    result = submit_batch_jobs(plan_dir, dry_run=not for_real, only_buckets=only_buckets, project=project)
    print(json.dumps(result, indent=2))


@sweep.command("wait-drained")
@option("-t", "--timeout", default=7200, type=int, help="Maximum seconds to wait; timeout never starts deletion")
@argument("run")
def sweep_wait_drained(timeout: int, run: str) -> None:
    """Handoff barrier: require STOP, wait for the old delete pool's final summary."""
    from .sweep_job import wait_drained

    summary = wait_drained(run, timeout)
    counts = Counter()
    for bucket in summary["buckets"].values():
        counts.update(bucket.get("decisions", {}))
    print(json.dumps({"drained": run, "decisions": dict(counts)}))
    _hard_exit()


@sweep.command("stop")
@argument("plan_dir")
def sweep_stop(plan_dir: str) -> None:
    """Ask a running `sweep execute` on PLAN_DIR to stop cleanly: drops
    PLAN_DIR/STOP, which the executor polls every 10 s — roots not yet
    started are left for a re-run, everything done is logged and recorded."""
    import fsspec
    with fsspec.open(f"{plan_dir}/STOP", "w") as fh:
        fh.write(dt.datetime.now(dt.timezone.utc).isoformat())
    err(f"wrote {plan_dir}/STOP")
    _hard_exit()


@sweep.command("record")
@argument("run_dir")
def sweep_record(run_dir: str) -> None:
    """Re-record a finished run's per-prefix bands from RUN_DIR's summary
    (`deleted-summary.json`, else `would-delete-summary.json`) onto its
    `deletion_runs` row (found by `log_dir`). For a run whose final record
    failed after the deletes were done; idempotent."""
    import fsspec
    from .index_footer import _creds, _d1_query, _q
    from .sweep_exec import record_bands

    run_dir = run_dir.rstrip("/")
    fs, _ = fsspec.core.url_to_fs(run_dir)
    names = [n for n in ("deleted", "would-delete") if fs.exists(f"{run_dir}/{n}-summary.json")]
    if not names:
        raise SystemExit(f"no deleted-/would-delete-summary.json under {run_dir}")
    with fs.open(f"{run_dir}/{names[0]}-summary.json") as fh:
        summary = json.load(fh)
    tok, acct = _creds()
    runs = _d1_query(f"SELECT run_id FROM deletion_runs WHERE log_dir = {_q(run_dir)}", acct, tok)
    if len(runs) != 1:
        raise SystemExit(f"expected one deletion_runs row with log_dir {run_dir}, found {len(runs)}")
    run_id = runs[0]["run_id"]
    n = record_bands(run_id, summary)
    err(f"recorded {n:,} bands for {run_id}")


@sweep.command("recovery-check")
@option("-l", "--limit", default=1, type=int, help="Soft-deleted samples per prefix (1–100; not a full inventory)")
@argument("prefixes", nargs=-1, required=True)
def sweep_recovery_check(limit: int, prefixes: tuple[str, ...]) -> None:
    """Read-only, bounded inspection of recoverable generations and their expiry."""
    from .sweep_recovery import recovery_sample
    for prefix in prefixes:
        print(json.dumps(recovery_sample(prefix, limit)))


@sweep.command("undo")
@option("-b", "--bucket", "only_buckets", multiple=True, help="Only these buckets")
@option("-B", "--bulk", is_flag=True, help="Restore whole logged dirs with `objects.bulkRestore`, each gated by an exactness precheck (dirs failing it, and anything left unrestored, go per-object)")
@option("-n", "--dry-run", is_flag=True, help="List what would be restored; call nothing (with -B: run the precheck, report bulk vs per-object)")
@option("-o", "--bulk-ops", default=4, type=int, help="Concurrent bulk-restore operations (-B)")
@option("-p", "--prefix", "prefixes", multiple=True, help="Only objects under these prefixes (gs://bucket/dir/); default: everything the run deleted")
@option("-w", "--workers", default=16, type=int, help="Concurrent restore calls (and, with -B, precheck/verify listings)")
@option("--no-record", is_flag=True, help="Skip the D1 undo_state / undone_objects update")
@argument("run")
def sweep_undo(only_buckets: tuple[str, ...], bulk: bool, dry_run: bool, bulk_ops: int, prefixes: tuple[str, ...], workers: int, no_record: bool, run: str) -> None:
    """Restore what a real run deleted, from its `deleted/` logs — the
    soft-delete restore of exactly the logged generations, valid until the
    run's recorded `undo_deadline`; none for a run that recorded soft delete off
    on a bucket (`soft_delete_days` 0) or required none and recorded no retention (a killed `sweep execute -s 0`), but `-b`
    names the buckets that kept theirs. Actual retention starts per object at
    deletion, so that record is not an object-level guarantee. RUN is the D1
    run id (`<scan>-p<plan_id>/<utc stamp>`, as /staged lists it) or the run's
    gs:// log dir. Re-runnable: names already live again are left alone. A run
    with no `deleted-summary.json` (killed) restores what its uploaded parts
    name, and says its log may be partial; `undo_state` then stays `partial`.
    Refuses a bucket whose soft delete is off now (asked of GCS: it restores
    nothing from one), naming the run's buckets that still have it for `-b`.

    The run's row is written as restores settle (`sweep_exec.UndoRecord`):
    `undone_objects` per band, `undo_state` `partial` from the first name
    live again, `full` once all are. An undo refused, or dead before it
    restored anything, leaves the row as it was.

    `-B` restores per directory with GCS bulk restore, filtered to the run's
    deletion window (the D1 row's started/finished times, else the log dir's
    final `progress/<bucket>.json`); a dir goes bulk only when every object
    soft-deleted under it in that window is in the run's log (see
    `sweep_exec.undo_run`)."""
    from .index_footer import _creds, _d1_query, _q
    from .sweep_exec import UndoRecord, undo_run

    row = None
    try:
        tok, acct = _creds()
        rows = _d1_query(
            "SELECT * FROM deletion_runs "
            f"WHERE run_id = {_q(run)} OR log_dir = {_q(run)}", acct, tok,
        )
        row = rows[0] if rows else None
    except Exception as e:
        if not run.startswith("gs://"):
            raise SystemExit(f"D1 lookup failed and RUN is not a gs:// log dir: {e}")
        err(f"WARN: D1 lookup failed ({e}); proceeding on the log dir alone (no deadline check, no record)")
    if row is None and not run.startswith("gs://"):
        raise SystemExit(f"no deletion run {run!r} in D1 (see /staged for run ids)")
    if row is not None and row["mode"] != "real":
        raise SystemExit(f"{row['run_id']} was a dry run — nothing to undo")
    if row is not None and row.get("soft_delete_days") == 0 and not only_buckets:
        raise SystemExit(
            f"{row['run_id']}: no undo: a bucket in this run had soft delete off, so its deletes are permanent. "
            "Name the buckets that retained theirs with -b (their retention: the run's `deleted-summary.json`)"
        )
    # A killed `sweep execute -s 0`: it never wrote what it measured (`sweepReflect` closes it with no deadline), and undo would run unchecked.
    if row is not None and row.get("soft_delete_days") is None and row.get("min_soft_delete_days") == 0 and not only_buckets:
        raise SystemExit(
            f"{row['run_id']}: no undo promised: it required no soft delete and recorded no retention, so treat its deletes as permanent. "
            "Name the buckets to try with -b"
        )
    log_dir = row["log_dir"] if row is not None else run
    deadline = row.get("undo_deadline") if row is not None else None
    if row is not None:
        err(f"undo {row['run_id']}: {row['deleted_objects']:,} deleted objects, undo_state={row['undo_state']}, "
            f"window until {dt.datetime.fromtimestamp(deadline, dt.timezone.utc):%Y-%m-%d %H:%MZ}" if deadline else f"undo {row['run_id']}")
    window = (int(row["started_ts"]), int(row["finished_ts"])) if row is not None and row.get("started_ts") and row.get("finished_ts") else None
    # Written as restores settle, and only then: a refusal below, or a death before the first restore, leaves the row as it is.
    record = UndoRecord(row["run_id"]) if row is not None and not no_record and not dry_run else None
    summary = undo_run(
        log_dir, only_buckets=only_buckets, prefixes=prefixes, dry_run=dry_run, workers=workers, deadline=deadline,
        bulk=bulk, window=window, bulk_ops=bulk_ops, progress=record,
    )
    if record is not None:
        try:
            state = record.finish(summary, int(row["deleted_objects"] or 0))
            err(f"recorded undo_state={state}" if state else f"nothing this run deleted is live again: undo_state stays {row['undo_state']}")
        except Exception as e:  # recording must never mask a completed undo
            err(f"WARN: undo record failed: {e}")
    _hard_exit()


@main.group()
def access() -> None:
    """Access-log ingest and provider diagnostics."""


@access.command("r2-status")
@option("-a", "--account", envvar="CLOUDFLARE_ACCOUNT_ID", required=True, help="Cloudflare account ID")
@option("-b", "--bucket", required=True, help="Private collector archive bucket")
def access_r2_status(
    account: str,
    bucket: str,
) -> None:
    """Read collector watermarks and the last published run's budget/errors, without raw events or archive listing."""
    from .r2_access import collector_status

    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if not token:
        raise UsageError("set CLOUDFLARE_API_TOKEN with R2 archive read permission")
    try:
        result = collector_status(account, token, bucket)
    except (ValueError, RuntimeError) as exc:
        raise UsageError(str(exc)) from exc
    print(json.dumps(result, sort_keys=True))


@access.command("r2-query")
@option("-a", "--account", envvar="CLOUDFLARE_ACCOUNT_ID", required=True, help="Cloudflare account ID")
@option("-b", "--bucket", required=True, help="Source R2 bucket")
@option("-f", "--from", "start", required=True, help="Inclusive query start, ISO timestamp with timezone")
@option("-l", "--limit", default=100, type=int, help="Bounded diagnostic sample size (1–2000)")
@option("-o", "--output", type=Path, help="Save private provider response to this local file")
@option("-t", "--to", "end", required=True, help="Exclusive query end, ISO timestamp with timezone")
def access_r2_query(
    account: str,
    bucket: str,
    start: str,
    limit: int,
    output: Path | None,
    end: str,
) -> None:
    """Query a bounded sample; NOT a complete daily export or watermark.

    Requires $CF_OBSERVABILITY_TOKEN (or $CLOUDFLARE_API_TOKEN) with Workers
    Observability Write permission.
    Responses may contain private object keys, IPs and actor identities.
    """
    from .r2_access import query_body, query_events

    token = os.environ.get("CF_OBSERVABILITY_TOKEN") or os.environ.get("CLOUDFLARE_API_TOKEN")
    if not token:
        raise UsageError("set CF_OBSERVABILITY_TOKEN (Workers Observability Write)")
    try:
        response = query_events(account, token, query_body(bucket, start, end, limit=limit))
    except (ValueError, RuntimeError) as exc:
        raise UsageError(str(exc)) from exc
    payload = json.dumps(response, indent=2) + "\n"
    if output is None:
        print(payload, end="")
    else:
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(payload)
        print(f"saved bounded provider response to {output}; no ingest watermark advanced", file=sys.stderr)


@access.command("r2-export")
@option("-a", "--account", envvar="CLOUDFLARE_ACCOUNT_ID", required=True, help="Cloudflare account ID")
@option("-b", "--bucket", required=True, help="Source R2 bucket")
@option("-f", "--from", "start", required=True, help="Inclusive query start, ISO timestamp with timezone")
@option("-l", "--limit", default=2000, type=int, help="Events per cursor page (1–2000)")
@option("-n", "--max-pages", default=20, type=int, help="Refuse export if this page cap is reached")
@option("-o", "--output", type=Path, required=True, help="New private archive file; existing files refused")
@option("-t", "--to", "end", required=True, help="Exclusive query end, ISO timestamp with timezone")
def access_r2_export(
    account: str,
    bucket: str,
    start: str,
    limit: int,
    max_pages: int,
    output: Path,
    end: str,
) -> None:
    """Drain `[from, to)` into a private archive; print only a summary.

    Refuses query-sampled or incomplete queries. After the drain, a weighted
    count reports `capture_sampling`: `unsampled` (every row weight 1 and the
    count equals the drained events), `sampled` (provider ingestion sampling)
    or `inconsistent` (e.g. a late delivery). Query exhaustion does not prove
    complete provider delivery. No ingest watermark is advanced.
    """
    from .r2_access import calculation_body, capture_sampling, export_window, query_body, query_events

    token = os.environ.get("CF_OBSERVABILITY_TOKEN") or os.environ.get("CLOUDFLARE_API_TOKEN")
    if not token:
        raise UsageError("set CF_OBSERVABILITY_TOKEN (Workers Observability Write)")
    if output.exists():
        raise UsageError("output already exists; use a new archive path")
    try:
        archive = export_window(
            query_body(bucket, start, end, limit=limit),
            fetch=lambda body: query_events(account, token, body),
            max_pages=max_pages,
        )
        calculation = query_events(account, token, calculation_body(bucket, start, end))
        archive["summary"].update(capture_sampling(calculation, archive["summary"]["events"]))
    except (ValueError, RuntimeError) as exc:
        raise UsageError(str(exc)) from exc
    archive["calculation"] = calculation
    archive["account"] = account
    # Exclusive create prevents overwriting a concurrent collector's output.
    # A later scheduled collector must publish this before its own watermark.
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(archive, stream, indent=2)
        stream.write("\n")
    print(json.dumps(archive["summary"], sort_keys=True))


#: `r2_state_inputs`: aggregates fetched at once, and state reads before a missing aggregate is an error.
R2_AGG_WORKERS = 16
R2_STATE_READS = 5


def r2_state_inputs(
    state: str,
    before: dt.datetime,
    stage: Path,
    read: Callable[[str], bytes] | None = None,
    select: Callable[[dict], list[str]] | None = None,
) -> list[str]:
    """The current aggregates `state` (the collector archive's `state.json`, a path or URL) names for the hours before
    `before` (`parsers.r2.state_aggs`), copied from beside it into `stage`; their local paths. The collector publishes a
    new state, then deletes the aggregates it superseded, so a key gone under this read means a newer state already
    names its replacement: re-read it and fetch what's new. The result is exactly one state's aggregates."""
    from disky import blobfs
    from disky.access.parsers.r2 import state_aggs

    def read_blob(path: str) -> bytes:
        with blobfs.open_read(path) if blobfs.is_url(path) else open(path, "rb") as f:
            return f.read()

    read = read or read_blob
    root = state.rsplit("/", 1)[0] if blobfs.is_url(state) else str(Path(state).parent)

    def fetch(key: str) -> str | None:
        """Copies `key` into `stage`; returns it if the archive no longer has it."""
        try:
            data = read(blobfs.join(root, key))
        except FileNotFoundError:
            return key
        local = stage / key
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)
        return None

    fetched: set[str] = set()
    gone: list[str] = []
    for _ in range(R2_STATE_READS):
        snapshot = json.loads(read(state))
        keys = select(snapshot) if select else state_aggs(snapshot, before)
        with ThreadPoolExecutor(R2_AGG_WORKERS) as pool:
            gone = [key for key in pool.map(fetch, [k for k in keys if k not in fetched]) if key]
        fetched |= set(keys) - set(gone)
        if not gone:
            err(f"r2-agg: {len(keys)} hour aggregate(s) from {state}")
            return [str(stage / key) for key in keys]
        err(f"r2-agg: {len(gone)} aggregate(s) superseded during the read (first: {gone[0]}); re-reading {state}")
    raise FileNotFoundError(f"r2-agg: {len(gone)} aggregate(s) {state} still names are missing after {R2_STATE_READS} reads (first: {gone[0]})")


@access.command("r2-agg")
@option("-d", "--asof", required=True, callback=scan_id_option, help="Scan id: requests at or after its instant are cut (the scan sees reads before it)")
@option("-o", "--out", "out", type=Path, required=True, help="Layer-2a agg parquet to write (`path-index -x`'s input)")
@option("-s", "--state", help="The collector archive's `state.json` (a path or URL, e.g. `r2://<archive>/state.json`): read the current aggregate of every hour it names before the scan, fetched from beside it, instead of INPUTS")
@argument("inputs", nargs=-1)
def access_r2_agg(
    asof: str,
    out: Path,
    state: str | None,
    inputs: tuple[str, ...],
) -> None:
    """Aggregate the R2 collector's hour files into layer-2a: the private per-hour aggregates the archive's
    `state.json` names (`-s`), or INPUTS, globs of either those or the public per-hour files
    (`<bucket>/<YYYY-MM-DD>/<HH>.json`).

    The files carry per-(object key, action) counts and minute-truncated last-request times per UTC hour (no
    requester identity, no per-request events); see `disky.access.parsers.r2`, whose as-of rule keeps a row
    only when its last request's minute ends by the scan's instant. Each output row's `sampled` says its hour's
    capture undercounts requests. Prints the aggregate's stats and the hours' captures as JSON; with no request
    before the scan's instant it writes nothing (`rows_in` 0).
    """
    import duckdb

    from disky.access.aggregate import aggregate_access_leaf
    from disky.access.parsers.r2 import hours, parse

    from .scan_id import scan_time

    if bool(state) == bool(inputs):
        raise UsageError("pass exactly one of -s/--state and INPUTS")
    cut = scan_time(asof)
    if state:
        from tempfile import TemporaryDirectory

        stage = TemporaryDirectory(prefix="r2-agg-")
        inputs = tuple(r2_state_inputs(state, cut, Path(stage.name)))
        if not inputs:
            err(f"r2-agg: {state} names no hour before {cut.isoformat()}; {out} not written")
            print(json.dumps({"captures": {}, "hours": 0, "paths_out": 0, "rows_in": 0, "total_bytes_out": 0}, sort_keys=True))
            return
    con = duckdb.connect()
    con.register("r2_leaf", parse(list(inputs), con=con, as_of=cut))
    captures = dict(hours(list(inputs), con).filter(f"hour < TIMESTAMP '{cut.replace(tzinfo=None).isoformat()}'").aggregate("capture, count(*)").fetchall())
    before = con.execute("SELECT COALESCE(sum(n_ops), 0) FROM r2_leaf").fetchone()[0]
    if not before:
        # Nothing requested before the scan's instant (a new collector): no aggregate, and no read lens yet.
        err(f"r2-agg: no requests before {cut.isoformat()}; {out} not written")
        print(json.dumps({"captures": captures, "hours": 0, "paths_out": 0, "rows_in": 0, "total_bytes_out": 0}, sort_keys=True))
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    stats = aggregate_access_leaf(con, "(SELECT * FROM r2_leaf)", str(out), as_of=cut)
    print(json.dumps({"captures": captures, **stats}, sort_keys=True))


@access.command("ingest")
@option("-b", "--bucket", "buckets", multiple=True, help="Source buckets (default: $ACCESS_BUCKETS, space-separated)")
@option("-c", "--max-chunk-gb", default=32.0, help="Max staged CSV bytes per processing chunk")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", required=True, help="Output/state bucket; default $DATA_BUCKET")
@option("-j", "--json", "as_json", is_flag=True, help="Print the run's summary as JSON on stdout: `lease` (taken | held), `buckets` (per-bucket stats, `newest_delivery`), `stalled`, `newly_stalled`")
@option("-l", "--log-bucket", default=None, help="Usage-log delivery bucket (default: $ACCESS_LOG_BUCKET)")
@option("-M", "--memory-limit", default=None, help="DuckDB memory limit, per bucket in flight (default: $DUCKDB_MEM or 8GB)")
@option("-n", "--max-chunks", default=None, type=int, help="Stop after N chunks per bucket (smoke runs)")
@option("-P", "--parallel", default=1, help="Buckets ingested at once (the fan-out when a backlog builds; memory is N × -M)")
@option("-s", "--stage-dir", type=Path, default=None, help="Local staging dir (default: $STAGE_DIR or /tmp, + /access-stage)")
@option("-t", "--stall-hours", default=24.0, help="A bucket with no CSV delivered for this long is reported stalled")
@option("-w", "--workers", default=16, help="Concurrent CSV downloads")
@option("-x", "--stall-exit", is_flag=True, help="Exit 3 when a bucket newly stalls: stalled now, not at the previous run (after the ingest; for an alerting caller, which so alerts once a stall)")
def access_ingest(
    buckets: tuple[str, ...],
    max_chunk_gb: float,
    data_bucket: str,
    as_json: bool,
    log_bucket: str | None,
    memory_limit: str | None,
    max_chunks: int | None,
    parallel: int,
    stage_dir: Path | None,
    stall_hours: float,
    workers: int,
    stall_exit: bool,
) -> None:
    """Incrementally ingest new usage CSVs → layer-1a/2a parquet in the data bucket.

    Safe to run hourly (specs/access-log-freshness.md §A): one run at a time per deployment (the lease
    `access/state/.lease`; a held lease logs its holder and exits 0), and nothing pending past the watermarks
    exits after a listing per bucket. Every run reports stalled buckets (no CSV delivered in `-t` hours: logging off,
    delivery stopped, or no requests: GCS writes a CSV only for an hour with some); `-x` exits 3 when one newly stalls
    (`access.newly_stalled`), so a stall alerts once, not every run it lasts."""
    from .access import access_buckets, access_log_bucket, ingest

    summary = ingest(
        buckets=buckets or access_buckets(),
        log_bucket=log_bucket or access_log_bucket(),
        data_bucket=data_bucket,
        stage_dir=(stage_dir or Path(os.environ.get("STAGE_DIR") or "/tmp") / "access-stage"),
        memory_limit=memory_limit or os.environ.get("DUCKDB_MEM_ACCESS") or "8GB",
        max_chunk_gb=max_chunk_gb,
        workers=workers,
        max_chunks=max_chunks,
        parallel=parallel,
        stall_hours=stall_hours,
    )
    if as_json:
        print(json.dumps(summary, indent=2))
    if stall_exit and summary["newly_stalled"]:
        sys.exit(3)


@access.command("sweep")
@option("-b", "--bucket", "buckets", multiple=True, help="Source buckets (default: $ACCESS_BUCKETS, space-separated)")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", required=True, help="State bucket holding the watermarks; default $DATA_BUCKET")
@option("-l", "--log-bucket", default=None, help="Usage-log delivery bucket (default: $ACCESS_LOG_BUCKET)")
@option("-T", "--through-watermark", is_flag=True, help="Sweep through the watermark itself, not watermark − lag")
@option("-w", "--workers", default=16, help="Concurrent copy+delete pairs")
def access_sweep(
    buckets: tuple[str, ...],
    data_bucket: str,
    log_bucket: str | None,
    through_watermark: bool,
    workers: int,
) -> None:
    """Move already-ingested CSVs out of `usage/` into `ingested/` (7d TTL).

    The polled `ingest` does this itself at the end of each run, but only up to
    watermark − 6h, leaving the lag window in place for late deliveries.

    `-T` sweeps the lag window too, which is the one-shot cutover step to the
    list-based drain: the drain treats anything left in `usage/` as un-ingested,
    so the polled path's residue has to be cleared first. Run it only after the
    polled ingest has been switched off for good.
    """
    from google.cloud import storage

    from .access import LAG_HOURS, access_buckets, access_log_bucket, load_state, sweep_ingested

    client = storage.Client()
    total = 0
    for b in buckets or access_buckets():
        state = load_state(client, data_bucket, b)
        total += sweep_ingested(
            client, log_bucket or access_log_bucket(), b, state.get("watermark"),
            workers=workers, lag_hours=0 if through_watermark else LAG_HOURS,
        )
    err(f"sweep: {total} CSV(s) moved to ingested/")


@access.command("status")
@option("-b", "--bucket", "buckets", multiple=True, help="Source buckets (default: $ACCESS_BUCKETS, space-separated)")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", required=True, help="Output/state bucket; default $DATA_BUCKET")
@option("-l", "--log-bucket", default=None, help="Usage-log delivery bucket (default: $ACCESS_LOG_BUCKET)")
def access_status(buckets: tuple[str, ...], data_bucket: str, log_bucket: str | None) -> None:
    """Per-bucket watermark vs delivered backlog (files/bytes awaiting ingest)."""
    from google.cloud import storage

    from .access import access_buckets, access_log_bucket, list_new, load_state

    client = storage.Client()
    for b in buckets or access_buckets():
        state = load_state(client, data_bucket, b)
        todo = list_new(client, log_bucket or access_log_bucket(), b, state)
        n_bytes = sum(s for _, s in todo)
        print(
            f"{b:22s}  watermark={state.get('watermark') or '(none)'}  "
            f"backlog={len(todo)} files / {n_bytes / 1e9:.1f} GB"
        )


@access.command("requesters")
@option("-D", "--depth", type=int, default=2, show_default=True, help="Path segments kept as each row's prefix")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", default=None, help="The access store's bucket (`gs://<it>/access`); default $DATA_BUCKET")
@option("-H", "--hourly", is_flag=True, help="Per UTC hour too (an `hour` column), into `<root>/requesters-hourly` by default: what joins a requester IP to the host and job behind it at the time")
@option("-M", "--mem", default=None, help="DuckDB memory limit (e.g. 48GB)")
@option("-o", "--out", default=None, help="Output dir or URL (default: `<root>/requesters`, or `requesters-hourly` with -H); one `<day>.parquet` per day")
@option("-p", "--threads", type=int, default=None, help="DuckDB threads")
@option("-r", "--root", default=None, help="The access store (a dir or `gs://` URL holding `raw/`); default `gs://$DATA_BUCKET/access`")
@option("-s", "--skip-existing", is_flag=True, help="Leave a day whose `<day>.parquet` was written from the raw parts there now (one the access ingest has added to since is rolled again)")
@argument("days", nargs=-1, required=True)
def access_requesters(depth: int, data_bucket: str | None, hourly: bool, mem: str | None, out: str | None, threads: int | None, root: str | None, skip_existing: bool, days: tuple[str, ...]) -> None:
    """Who made each day's requests: layer-1a rolled up per day × bucket × operation × client × requester × path prefix
    (`access_requesters.py`), one `<day>.parquet` per DAY (YYYY-MM-DD, UTC) under `-o`. Prints each day's row count."""
    import datetime as dt

    from .access_requesters import day_parts, part_key, raw_parts, rollup_day, written_parts

    if not root:
        if not data_bucket:
            raise SystemExit("access requesters: -r or -d/$DATA_BUCKET")
        root = f"gs://{data_bucket}/access"
    out = (out or f"{root.rstrip('/')}/requesters{'-hourly' if hourly else ''}").rstrip("/")
    if not out.startswith("gs://"):
        Path(out).mkdir(parents=True, exist_ok=True)
    names = raw_parts(root)
    for d in days:
        day = dt.date.fromisoformat(d)
        dest = f"{out}/{day.isoformat()}.parquet"
        if skip_existing and written_parts(dest) == sorted(part_key(f) for f in day_parts(names, day)):
            err(f"requesters {day}: {dest} already written from these raw parts")
            continue
        print(f"{day}\t{rollup_day(root, day, dest, depth, mem, threads, names, hourly)}")


@access.command("hosts")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", default=None, help="The access store's bucket; default $DATA_BUCKET")
@option("-n", "--dry-run", is_flag=True, help="Print the snapshot's row counts; write nothing")
@option("-o", "--out", default=None, help="Output root (default `gs://$DATA_BUCKET/access/hosts`); the snapshot lands at `<out>/<day>/<HH>.parquet`")
@option("-p", "--project", "projects", multiple=True, envvar="ACCESS_HOSTS_PROJECTS", help="A project whose VMs read the buckets (repeatable; default $ACCESS_HOSTS_PROJECTS, space-separated)")
def access_hosts(data_bucket: str | None, dry_run: bool, out: str | None, projects: tuple[str, ...]) -> None:
    """Snapshot the VMs behind the buckets' requests (`access_hosts.py`): each project's TPU nodes and Compute instances
    with their internal and external IPs, which only the live APIs report, so a requester IP can later be joined to the
    VM it was at the time (`specs/access-job-attribution.md`). Prints the path and rows by kind."""
    from collections import Counter

    from .access_hosts import snapshot, write

    projects = tuple(p for ps in projects for p in ps.split())
    if not projects:
        raise SystemExit("access hosts: -p or $ACCESS_HOSTS_PROJECTS")
    table = snapshot(list(projects))
    kinds = Counter(table.column("kind").to_pylist())
    summary = " ".join(f"{k}={n}" for k, n in sorted(kinds.items()))
    if dry_run:
        print(f"(dry run) {table.num_rows} rows: {summary}")
        return
    if not out:
        if not data_bucket:
            raise SystemExit("access hosts: -o or -d/$DATA_BUCKET")
        out = f"gs://{data_bucket}/access/hosts"
    print(f"{write(table, out)}\t{table.num_rows} rows: {summary}")


@access.command("attribute")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", default=None, help="The access store's bucket; default $DATA_BUCKET")
@option("-r", "--root", default=None, help="The access store's root (default `gs://$DATA_BUCKET/access`)")
@option("-s", "--skip-unchanged", is_flag=True, help="Leave a day already attributed from the same inputs")
@argument("days", nargs=-1, required=True)
def access_attribute_cmd(data_bucket: str | None, root: str | None, skip_unchanged: bool, days: tuple[str, ...]) -> None:
    """Attribute each of DAYS' (YYYY-MM-DD) requests to the jobs that made them (`access_attribute.py`): the hourly
    rollup ⋈ host snapshots (requester IP → VM) ⋈ job tables (VM → tasks, split by samples), into
    `<root>/attributed/<day>.parquet`; `access readers -r <root>/attributed -b owner,job` reads it. One JSON line per
    day (`status`: written | unchanged | no-rollup, and each `via`'s share of the requests)."""
    import datetime as dt

    from .access_attribute import attribute_day

    if not root:
        if not data_bucket:
            raise SystemExit("access attribute: -r or -d/$DATA_BUCKET")
        root = f"gs://{data_bucket}/access"
    for d in days:
        print(json.dumps(attribute_day(root, dt.date.fromisoformat(d), skip_unchanged=skip_unchanged)), flush=True)


@access.command("jobs")
@option("-a", "--service-account", envvar="JOB_SA", default=None, help="The job's service account (default $JOB_SA)")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", default=None, help="The access store's bucket; default $DATA_BUCKET")
@option("-e", "--env", "env_items", multiple=True, help="K=V into the job's environment (repeatable)")
@option("-i", "--image", required=True, help="The deployment's job-table image (entrypoint takes `-o ROOT DAY…`)")
@option("-L", "--region", envvar="BATCH_REGION", default=None, help="The job's region (default $BATCH_REGION)")
@option("-m", "--machine", default=None, help="Machine type (default `access_jobs.MACHINE`)")
@option("-n", "--dry-run", is_flag=True, help="Print the missing days, the job id and its spec; submit nothing")
@option("-P", "--project", envvar="GCP_PROJECT", default=None, help="The job's project (default $GCP_PROJECT)")
@option("-r", "--root", default=None, help="Output root (default `gs://$DATA_BUCKET/access/jobs`): `<root>/<day>/{workers,tasks}.parquet`")
@option("-s", "--secret", "secret_items", multiple=True, help="VAR=SECRET (a Secret Manager secret in the project) into the job (repeatable)")
@option("-S", "--no-spot", is_flag=True, help="A standard VM, not spot")
@option("-t", "--events-topic", help="The deployment's Batch events topic (projects/<p>/topics/<t>): the job publishes its end there, labelled `events: alert`, so its failure alerts")
@option("-X", "--cross-region", is_flag=True, help="Allow the root's bucket outside the job's region")
@argument("days", nargs=-1, required=True)
def access_jobs_cmd(service_account: str | None, data_bucket: str | None, env_items: tuple[str, ...], image: str,
                    region: str | None, machine: str | None, dry_run: bool, project: str | None, root: str | None,
                    secret_items: tuple[str, ...], no_spot: bool, events_topic: str | None, cross_region: bool,
                    days: tuple[str, ...]) -> None:
    """Submit the deployment's job-table image (`access_jobs.py`) as its own Batch job for those of DAYS (YYYY-MM-DD)
    not yet written: each day's hourly workers (internal address) and tasks, the VM → job leg of attributing requests
    (`specs/access-job-attribution.md`). Not waited on; none missing, no job. Exit 3 when a day other than the newest is
    still missing: an earlier run's job failed or left it (it is resubmitted here)."""
    import datetime as dt

    from .access_jobs import MACHINE, submit
    from .vm_pack import pairs

    for d in days:
        dt.date.fromisoformat(d)
    if not root:
        if not data_bucket:
            raise SystemExit("access jobs: -r or -d/$DATA_BUCKET")
        root = f"gs://{data_bucket}/access/jobs"
    missing = [k for k, v in (("-a/$JOB_SA", service_account), ("-L/$BATCH_REGION", region), ("-P/$GCP_PROJECT", project)) if not v]
    if missing and not dry_run:
        raise SystemExit(f"access jobs: need {', '.join(missing)}")
    out = submit(root, days, image=image, service_account=service_account or "", region=region or "", project=project or "",
                 machine=machine or MACHINE, spot=not no_spot, env=pairs(env_items, "-e"), secrets=pairs(secret_items, "-s"),
                 cross_region=cross_region, events_topic=events_topic, dry_run=dry_run)
    print(json.dumps(out, indent=2 if dry_run else None))
    if out["overdue"]:
        err(f"access jobs: {', '.join(out['overdue'])} still missing (an earlier job failed or left them uncovered)")
        sys.exit(3)


@access.command("readers")
@option("-b", "--by", default="client,bucket,prefix", show_default=True, help="Group by these rollup columns (comma-separated)")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", default=None, help="The access store's bucket; default $DATA_BUCKET")
@option("-f", "--from", "from_", default=None, help="First day (YYYY-MM-DD; default: the newest rollup's day)")
@option("-j", "--json", "as_json", is_flag=True, help="JSON instead of a table")
@option("-n", "--top", type=int, default=15, show_default=True, help="Groups shown; the rest as one row")
@option("-r", "--root", default=None, help="The rollups' dir or `gs://` URL (default `gs://$DATA_BUCKET/access/requesters`)")
@option("-t", "--to", default=None, help="Last day (default: the newest rollup's day)")
def access_readers(by: str, data_bucket: str | None, from_: str | None, as_json: bool, top: int, root: str | None, to: str | None) -> None:
    """Who made the requests over a range of `access requesters` rollups: requests per day by Class A (listings,
    writes) and Class B (reads), and an estimated cost at list prices (`PRICE_PER_M`), top groups first."""
    import json as _json

    from .access_requesters import PRICE_PER_M, readers

    if not root:
        if not data_bucket:
            raise SystemExit("access readers: -r or -d/$DATA_BUCKET")
        root = f"gs://{data_bucket}/access/requesters"
    root = root.rstrip("/")
    if root.startswith("gs://"):
        import gcsfs

        names = sorted(f"gs://{p}" for p in gcsfs.GCSFileSystem().glob(f"{root.removeprefix('gs://')}/*.parquet"))
    else:
        names = sorted(str(p) for p in Path(root).glob("*.parquet"))
    day_of = {n: n.rsplit("/", 1)[-1].removesuffix(".parquet") for n in names}
    if not names:
        raise SystemExit(f"access readers: no rollups under {root}")
    last = max(day_of.values())
    lo, hi = from_ or (to or last), to or last
    files = [n for n in names if lo <= day_of[n] <= hi]
    out = readers(files, tuple(b.strip() for b in by.split(",") if b.strip()), top)
    if as_json:
        print(_json.dumps({**out, "from": lo, "to": hi, "prices_per_m": PRICE_PER_M}, default=str))
        return
    print(f"{lo} … {hi} ({out['days']} days with rollups); per day; $ at list prices (A ${PRICE_PER_M['A']}/M, B ${PRICE_PER_M['B']}/M)")
    cols = out["by"]
    w = [max(len(c), *(len(str(r[c])[:60]) for r in out["rows"])) for c in cols]
    print("  ".join(f"{c:{n}}" for c, n in zip(cols, w)) + f"  {'A M/d':>8}  {'B M/d':>8}  {'$/d':>7}")
    for r in [*out["rows"], {**{c: "" for c in cols[1:]}, cols[0]: "total", **out["total"]}]:
        print("  ".join(f"{str(r[c])[:60]:{n}}" for c, n in zip(cols, w)) + f"  {r['a_per_day'] / 1e6:8.2f}  {r['b_per_day'] / 1e6:8.1f}  {r['usd_per_day']:7.0f}")


@main.group()
def egress() -> None:
    """The bytes VMs send out of the cloud, per host and hour, and the jobs that sent them (`egress.py`, specs/vm-egress.md)."""


def _egress_root(root: str | None, data_bucket: str | None, cmd: str, sub: str = "egress") -> str:
    if root:
        return root
    if not data_bucket:
        raise SystemExit(f"egress {cmd}: -r or -d/$DATA_BUCKET")
    return f"gs://{data_bucket}/{sub}"


@egress.command("hosts")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", default=None, help="The data bucket; default $DATA_BUCKET")
@option("-p", "--project", "projects", multiple=True, required=True, help="A project whose VMs' egress to read (repeatable)")
@option("-r", "--root", default=None, help="The egress store's root (default `gs://$DATA_BUCKET/egress`)")
@option("-s", "--skip-written", is_flag=True, help="Leave a day already written")
@argument("days", nargs=-1, required=True)
def egress_hosts_cmd(data_bucket: str | None, projects: tuple[str, ...], root: str | None, skip_written: bool, days: tuple[str, ...]) -> None:
    """Each of DAYS' (YYYY-MM-DD) egress to external addresses per instance, hour and remote country, from Monitoring's
    `vm_flow` in each `-p` project, every instance named from its `uptime` series, into `<root>/hosts/<day>.parquet`.
    A day that ended less than `egress.LAG` ago isn't read (`incomplete`); a read still short after retries exits 1.
    One JSON line per day (`status`: written | exists | incomplete)."""
    import datetime as dt

    from .egress import hosts_day

    root = _egress_root(root, data_bucket, "hosts")
    for d in days:
        print(json.dumps(hosts_day(root, dt.date.fromisoformat(d), projects, skip_written=skip_written)), flush=True)


@egress.command("attribute")
@option("-d", "--data-bucket", envvar="DATA_BUCKET", default=None, help="The data bucket; default $DATA_BUCKET")
@option("-j", "--jobs", "jobs_root", default=None, help="The job tables' root (`access jobs`; default `gs://$DATA_BUCKET/access/jobs`)")
@option("-r", "--root", default=None, help="The egress store's root (default `gs://$DATA_BUCKET/egress`)")
@option("-s", "--skip-unchanged", is_flag=True, help="Leave a day already attributed from the same inputs")
@argument("days", nargs=-1, required=True)
def egress_attribute_cmd(data_bucket: str | None, jobs_root: str | None, root: str | None, skip_unchanged: bool, days: tuple[str, ...]) -> None:
    """Attribute each of DAYS' (YYYY-MM-DD) hosts (`egress hosts`) to the jobs on them: host → that hour's workers →
    their tasks, split by samples (the job tables, `access jobs`), into `<root>/attributed/<day>.parquet`, bytes
    conserved. A day without job tables yet is written `no-roster`, and redone (`-s`) once they land. One JSON line
    per day (`status`: written | unchanged | no-hosts, and each `via`'s share of the bytes)."""
    import datetime as dt

    from .egress import attribute_day

    root = _egress_root(root, data_bucket, "attribute")
    jobs_root = jobs_root or _egress_root(None, data_bucket, "attribute", "access/jobs")
    for d in days:
        print(json.dumps(attribute_day(root, jobs_root, dt.date.fromisoformat(d), skip_unchanged=skip_unchanged)), flush=True)


@main.group()
def job() -> None:
    """Read-only ops for the daily snapshot Batch job (status/logs/watch/metrics), in `$BATCH_REGION`."""


def _resolve_job(name: str) -> dict:
    from .gcp import batch_job, batch_jobs

    if name in ("", "latest"):
        jobs = batch_jobs()
        if not jobs:
            raise SystemExit("no Batch jobs found")
        return jobs[0]
    return batch_job(name)


@job.command("status")
@option("-n", "--limit", default=8, help="Jobs to list")
@argument("name", required=False)
def job_status(limit: int, name: str | None) -> None:
    """List recent Batch jobs, or one job's state + status events."""
    import json

    from .gcp import batch_jobs

    if name is None:
        for j in batch_jobs()[:limit]:
            print(f"{j['name'].rsplit('/', 1)[-1]}  {j['status'].get('state', '?'):22} {j.get('createTime', '')}")
        return
    j = _resolve_job(name)
    print(f"{j['name'].rsplit('/', 1)[-1]}  {j['status'].get('state', '?')}  uid={j.get('uid')}")
    for e in j["status"].get("statusEvents", []):
        print(f"  {e.get('eventTime', '')[11:19]} {e.get('type', ''):16} {e.get('description', '')[:200]}")
    if rund := j["status"].get("runDuration"):
        print(f"  runDuration: {rund}")
    env = j["taskGroups"][0]["taskSpec"].get("environment", {}).get("variables", {})
    print(f"  env: {json.dumps(env)}")


@job.command("logs")
@option("-a", "--asc", is_flag=True, help="Oldest first (default: newest first)")
@option("-g", "--grep", default=None, help="Regex filter on textPayload (server-side)")
@option("-k", "--key-markers", is_flag=True, help="Only [rss]/stage/WARN/DONE/error marker lines")
@option("-n", "--limit", default=40, help="Max entries")
@argument("name", required=False)
def job_logs(asc: bool, grep: str | None, key_markers: bool, limit: int, name: str | None) -> None:
    """Container stdout for a Batch job (batch_task_logs; agent noise excluded)."""
    from .gcp import log_entries, task_log_filter, task_log_resource

    j = _resolve_job(name or "latest")
    if key_markers:
        grep = r"\[rss\]|stage |WARN|SNAPSHOT-JOB-DONE|Deployment complete|reusing|objects listed|Error|Killed|Traceback"
    for e in log_entries(task_log_filter(j["uid"], grep), limit=limit, asc=asc, resource=task_log_resource()):
        message = e.get("textPayload") or e.get("jsonPayload", {}).get("message", "")
        print(f"{e.get('timestamp', '')[:19]} {message.rstrip()}")


@job.command("watch")
@option("-i", "--interval", default=90, help="Poll interval (seconds)")
@option("-L", "--no-logs", is_flag=True, help="Watch Batch state only (does not require Logging viewer permissions)")
@argument("name", required=False)
def job_watch(interval: int, no_logs: bool, name: str | None) -> None:
    """Poll a Batch job to terminal state, then print its key log markers."""
    import time
    from datetime import datetime, timezone

    j = _resolve_job(name or "latest")
    short = j["name"].rsplit("/", 1)[-1]
    err(f"watching {short} (uid={j['uid']})")
    while True:
        state = _resolve_job(short)["status"].get("state", "?")
        err(f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} {state}")
        if state in ("SUCCEEDED", "FAILED", "CANCELLED", "DELETION_IN_PROGRESS"):
            break
        time.sleep(interval)
    if not no_logs:
        ctx = Context(job_logs)
        ctx.invoke(job_logs, asc=True, grep=None, key_markers=True, limit=60, name=short)
    if state != "SUCCEEDED":
        raise SystemExit(1)


@job.command("submit-listing")
@option("-b", "--bucket", "buckets", multiple=True, help="Bucket(s) to list [default: $FLEET_BUCKETS, space-separated]")
@option("-d", "--date", "date", required=True, callback=scan_id_option, help="Scan id (YYYY-MM-DD or YYYY-MM-DDTHHMM) — output goes to listing/<id>/<bucket>/")
@option("-L", "--legacy-weights", "legacy", multiple=True, help="`<bucket>=<subdir>`: also take that bucket's chunk weights from an older listing layout under the data bucket (`<subdir>/*`), after its DIY listings; repeatable")
@option("-m", "--machine", default="n2-standard-32", help="Machine type per task")
@option("-P", "--procs", default=24, help="bulk-list worker processes per task")
@option("-w", "--workers", "threads", default=10, help="Concurrent prefix streams per process")
@option("-W", "--wait", "wait", is_flag=True, help="Block until the job reaches a terminal state")
@option("-X", "--cross-region", is_flag=True, help="Submit a job that runs outside the region of a bucket it mounts (the data bucket, the listed ones); also `$BATCH_CROSS_REGION=1`")
def job_submit_listing(
    buckets: tuple[str, ...],
    date: str,
    legacy: tuple[str, ...],
    machine: str,
    procs: int,
    threads: int,
    wait: bool,
    cross_region: bool,
) -> None:
    """Submit the DIY fleet-listing Batch job (one task per bucket; one job per
    region: a bucket's in `$LISTING_REGIONS`, else `$BATCH_REGION`). Runs as
    `$JOB_SA` from `$JOB_IMAGE` in `$GCP_PROJECT`, writing under `$DATA_BUCKET`.

    Tasks reuse completed listings (``-x reuse``), so re-submitting for the
    same date only re-lists buckets that haven't finished — safe to retry.

    A job mounts the data bucket and the buckets it lists: one that runs outside
    any of their regions is refused (`batch.check_region`) unless `-X`.
    """
    from .batch import fleet_buckets, listing_job_spec, listing_regions, submit_job, wait_jobs
    from .deploy import batch_region

    bkts = list(buckets) or fleet_buckets()
    old = dict(spec.split("=", 1) for spec in legacy)
    regions = listing_regions()
    by_region: dict[str, list[str]] = {}
    for b in bkts:
        by_region.setdefault(batch_region(regions.get(b), f"name {b}'s region in $LISTING_REGIONS"), []).append(b)
    jobs = []
    for region, rb in by_region.items():
        spec = listing_job_spec(date, rb, machine=machine, procs=procs, threads=threads, region=region, legacy=old)
        name = submit_job(spec, region=region, waited=wait, cross_region=cross_region or None)
        err(f"submitted {name} [{region}]: {len(rb)} bucket task(s) on {machine}")
        print(name)
        jobs.append((name, region))
    if wait:
        states = wait_jobs(jobs, log=err)
        if bad := {n: s for n, s in states.items() if s != "SUCCEEDED"}:
            raise SystemExit(f"listing job(s) failed: {bad}")


@job.command("submit-reviewed")
@option("-B", "--bucket-workers", default=6, type=int, help="Concurrent buckets, sharing the XML-worker pool")
@option("-a", "--after-run", default=None, help="Wait for this stopped executor to drain before starting XML")
@option("-b", "--bucket", "buckets", multiple=True, help="Subset of reviewed buckets")
@option("-c", "--pacing", type=Choice(["guided", "adaptive"]), default="guided", help="Per-bucket feedback policy (adaptive is the faster opt-in probe)")
@option("-i", "--image", required=True, help="Executor image pinned by @sha256 digest")
@option("-j", "--workers", default=32, type=int, help="Concurrent XML batches")
@option("-n", "--name", required=True, help="New Batch job ID")
@option("-o", "--out", required=True, help="New run output directory")
@option("-p", "--plan", required=True, help="Snapshot of current staged plan")
@option("-r", "--max-rate", default=8000, type=int, help="Per-bucket object/s ceiling")
@option("-s", "--min-soft-delete-days", default=None, type=IntRange(0, 90), help="`sweep execute-reviewed -s` (unset: its default, 7, and no flag, for an image from before it)")
@option("-t", "--template", required=True, type=Path, help="Described prior Batch job JSON; reuse deployment settings")
@option("-x", "--exclude-run", "exclude_runs", multiple=True, help="Exclude reconciled settled identities from a drained run")
@option("--for-real", is_flag=True, help="Actually delete reviewed generations (default validates only)")
@option("--submit", is_flag=True, help="Submit to Batch; default prints the spec for review")
@argument("source")
def job_submit_reviewed(
    bucket_workers: int,
    after_run: str | None,
    buckets: tuple[str, ...],
    pacing: str,
    image: str,
    workers: int,
    name: str,
    out: str,
    plan: str,
    max_rate: int,
    min_soft_delete_days: int | None,
    template: Path,
    exclude_runs: tuple[str, ...],
    for_real: bool,
    submit: bool,
    source: str,
) -> None:
    """Explicit XML dispatch; callers must stop any overlapping old executor. Nothing waits on the job: it publishes its
    end to the events topic its template's job did (the site's sweep jobs name `BATCH_EVENTS_TOPIC`), labelled `events:
    alert`. Its env is the template's, so a template naming `SITE_REFRESH` (the site's sweep jobs, beside that topic)
    has its end read through that route (`batch_events.site_refresh`: the run reflected, its result posted to the plan's
    thread); one without, `batch_events.catch_all` alerts on its failure. A template naming no topic submits with a note
    (`batch.unalerted`)."""
    from .append_runner import ALERT
    from .batch import submit_job
    from .interval_append import with_events
    from .sweep_job import reviewed_job_spec

    described = json.loads(template.read_text())
    spec = reviewed_job_spec(described, source, plan, out, image, workers, max_rate, for_real, buckets, after_run, bucket_workers=bucket_workers, exclude_runs=exclude_runs, pacing=pacing, min_soft_delete_days=min_soft_delete_days)
    if topic := next((n.get("pubsubTopic") for n in described.get("notifications") or [] if n.get("pubsubTopic")), None):
        spec = with_events(spec, topic, ALERT, None)
    if not re.fullmatch(r"gcs-sweep-(real|dry)-\d{8}-\d{6}z", name):
        raise UsageError("job name must use the site's gcs-sweep-(real|dry)-YYYYMMDD-HHMMSSz format")
    expected = f"gs://{spec['taskGroups'][0]['taskSpec']['environment']['variables']['DATA_BUCKET']}/sweep/runs/{name}"
    if out != expected:
        raise UsageError(f"output must match the job's canonical run directory: {expected}")
    if ("-real-" in name) != for_real:
        raise UsageError("job name mode must match --for-real")
    if submit:
        region = spec["allocationPolicy"]["location"]["allowedLocations"][0].removeprefix("regions/")
        print(submit_job(spec, name, region, waited=False))
    else:
        print(json.dumps(spec, indent=2))


@job.command("metrics")
@option("-m", "--metric", type=Choice(["cpu", "net", "disk"]), default="cpu", help="Metric to show")
@option("-n", "--minutes", default=30, help="Lookback window")
@argument("name", required=False)
def job_metrics(metric: str, minutes: int, name: str | None) -> None:
    """VM utilization for a Batch job (finds the instance via agent logs)."""
    from .gcp import METRICS, job_instance_id, vm_metric

    j = _resolve_job(name or "latest")
    inst = job_instance_id(j["uid"])
    if not inst:
        raise SystemExit(f"no instance found in agent logs for {j['uid']} (job not started yet?)")
    unit = METRICS[metric][2]
    terminal = j["status"].get("state") in ("SUCCEEDED", "FAILED")
    span = dict(start=j.get("createTime"), end=j.get("updateTime")) if terminal else {}
    for t, v in vm_metric(inst, metric, minutes, **span):
        print(f"{t[:19]} {v:8.1f} {unit}")


@main.group()
def sii() -> None:
    """Read-only Storage Insights inventory-report ops."""


@sii.command("status")
@option("-b", "--bucket", "buckets", multiple=True, help="Bucket(s) to check [default: $SII_BUCKETS, space-separated]")
def sii_status(buckets: tuple[str, ...]) -> None:
    """Per-bucket SII health: report config, latest generated report, and which
    days' shards have actually landed in gs://<bucket>/inventory-reports/."""
    import re as _re
    from collections import defaultdict

    from google.cloud import storage

    from .gcp import sii_report_configs, sii_report_details

    from .deploy import words

    client = storage.Client()
    for b in buckets or words("SII_BUCKETS", what="the buckets with Storage Insights reports (or pass -b)"):
        # The report configs live per location (`us-east1`, `eu`, …): the bucket's own.
        location = client.get_bucket(b).location.lower()
        print(f"== {b}")
        cfgs = [
            c
            for c in sii_report_configs(location)
            if c.get("objectMetadataReportOptions", {}).get("storageFilters", {}).get("bucket") == b
        ]
        if not cfgs:
            print("  NO report config")
            continue
        for c in cfgs:
            details = sii_report_details(c["name"])
            freq = c.get("frequencyOptions", {}).get("frequency", "?")
            print(f"  config {c['name'].rsplit('/', 1)[-1][:8]}… ({freq}); {len(details)} reports generated")
            for r in details[:2]:
                m = r.get("reportMetrics", {})
                print(
                    f"    {r.get('snapshotTime', '')[:16]} records={int(m.get('processedRecordsCount', 0)):,}"
                    f" shards={r.get('shardsCount', '?')}"
                )
        by_day: dict[str, list] = defaultdict(list)
        for blob in client.list_blobs(b, prefix="inventory-reports/"):
            if blob.name.endswith(".parquet") and (m := _re.search(r"_(\d{4}-\d{2}-\d{2})T", blob.name)):
                by_day[m.group(1)].append(blob)
        for day in sorted(by_day, reverse=True)[:3]:
            blobs = by_day[day]
            latest = max(x.time_created for x in blobs)
            print(f"    landed {day}: {len(blobs)} shards ({sum(x.size for x in blobs) / 1e9:.1f} GB, written {latest:%m-%d %H:%M}Z)")


@main.command("export")
@option("-d", "--date", default=None, help="Scan date YYYY-MM-DD[THHMM] (default: the newest in the store's scans.json)")
@option("-e", "--executor", default=None, type=Choice(["sweep", "plan-sweep"]), help="`runs` only: the site's executor route family (`Store.executor`: gcs `sweep`, cw `plan-sweep`)")
@option("-l", "--list", "list_sources", is_flag=True, help="Print the sources and their columns, and exit")
@option("-o", "--out", default="-", help="CSV output path (default: stdout)")
@option("-s", "--subdir", default=None, help="Snapshot subdir under /data/ for scans.json (default: $SNAPSHOTS_SUBDIR; `cw` on cw-s3)")
@option("-t", "--token", default=None, help="Bearer token (default: $SITE_TOKEN)")
@option("-u", "--url", default=None, help="Site base URL (default: $SITE_URL)")
@option("-U", "--unit", default="B", type=Choice(["B", "GiB", "TiB"]), help="Byte columns as raw bytes (default) or rounded GiB / TiB, header `<col> (<unit>)`")
@argument("source", required=False)
def export_cmd(date: str | None, executor: str | None, list_sources: bool, out: str, subdir: str | None, token: str | None, url: str | None, unit: str, source: str | None) -> None:
    """Export one named SOURCE from the live site API as a CSV with a fixed
    column contract (`--list` shows them) — the input `sheet-push -k` mirrors
    into a Google Sheet tab. See specs/done/sheet-mirror.md."""
    from .sheet_mirror import ExportArgs, export, list_sources as sources_lines, write_csv  # noqa: PLC0415
    from .site import creds, get_json  # noqa: PLC0415

    if list_sources:
        print("\n".join(sources_lines()))
        return
    if not source:
        raise SystemExit("export: SOURCE required (see `dt-cloud export --list`)")
    base, tok = creds(token, url)
    if not tok:
        raise SystemExit("export: no token (-t or $SITE_TOKEN)")
    args = ExportArgs(date=date, executor=executor, subdir=subdir if subdir is not None else (env_secret("SNAPSHOTS_SUBDIR") or ""), unit=unit)
    columns, rows = export(source, lambda path, params: get_json(base, tok, path, params), args)
    if out == "-":
        write_csv(columns, rows, sys.stdout)
    else:
        with open(out, "w", newline="") as fh:
            write_csv(columns, rows, fh)
    err(f"{source}: {len(rows)} rows → {out}")


@main.command("sheet-push")
@option("-c", "--create", is_flag=True, help="create the tab if the sheet has none by that title (header row frozen + bold, columns sized to the first fill)")
@option("-D", "--disclaimer", help="static footer text 2 rows below the table; a '; last change <ts>' stamp is appended that only advances when data changes")
@option("-I", "--impersonate", help="service-account email to impersonate for Sheets auth (needs Token Creator); default is ambient ADC")
@option("-k", "--key", default=None, help="stable row identity column: existing rows keep their order, new keys append, removed keys clear (compacted on an otherwise-unchanged run); default positional")
@option("-n", "--dry-run", is_flag=True, help="parse + summarize, don't touch the sheet")
@option("-w", "--worksheet", required=True, help="tab to sync, by title (never the first tab by default: the sheet may hold human-authored tabs)")
@argument("sheet_id")
@argument("csv_path", default="-")
def sheet_push(create: bool, disclaimer: str | None, impersonate: str | None, key: str | None, dry_run: bool, worksheet: str, sheet_id: str, csv_path: str) -> None:
    """Push a CSV (header + rows, e.g. from `export`) into one named tab of a
    Google Sheet — the generic CSV → tab writer behind the sheet mirror.

    Syncs ONE named tab in place (`-w <title>`); other tabs (derived views
    people add) are untouched. Writes only the cells whose value actually
    changed (diffing the tab's current contents, numerically where possible),
    so Google's Version History highlights just the real deltas — and
    formatting / frozen rows survive. With `-k <column>` the diff is by key,
    not position: an added row is one new row at the end, a removed row one
    cleared row (holes are compacted on a later run whose data is otherwise
    unchanged). `-D` writes an "auto-synced" footer two rows below the table,
    whose "last change" stamp only advances when data moves — so a no-op run
    writes nothing. Idempotent.

    Auth is Application Default Credentials: the job's GCP service account in
    Cloud Run, or your `gcloud auth application-default` locally. The sheet
    must be shared (Editor) with that identity, and the Sheets API enabled in
    the project. `-c` creates a missing tab (appended last, header frozen).

        dt-cloud export owners -o owners.csv && dt-cloud sheet-push -k user -w 'Storage by user' <id> owners.csv
    """
    import csv
    import datetime
    import io as _io

    from .sheet_mirror import plan_sheet, push  # noqa: PLC0415

    text = sys.stdin.read() if csv_path == "-" else Path(csv_path).read_text()
    rows = [r for r in csv.reader(_io.StringIO(text)) if r]
    if not rows:
        raise SystemExit("expected a CSV with at least a header row, got nothing")
    if key and key not in rows[0]:
        raise SystemExit(f"-k {key!r} is not a column of {rows[0]}")
    err(f"{len(rows) - 1} rows → sheet {sheet_id} tab '{worksheet}'{f' by {key!r}' if key else ''}")
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if dry_run:
        plan_sheet([], rows, now, key=key, disclaimer=disclaimer)  # validates keys (dupes/empties)
        err("dry-run — not writing")
        return

    import google.auth  # noqa: PLC0415 — optional (sheets extra), imported on use
    import gspread  # noqa: PLC0415

    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    if impersonate:
        from google.auth import impersonated_credentials  # noqa: PLC0415
        source, _ = google.auth.default()
        creds = impersonated_credentials.Credentials(
            source_credentials=source, target_principal=impersonate, target_scopes=scopes,
        )
    else:
        creds, _ = google.auth.default(scopes=scopes)
    sheet = gspread.authorize(creds).open_by_key(sheet_id)
    created = False
    try:
        ws = sheet.worksheet(worksheet)
    except gspread.WorksheetNotFound:
        if not create:
            raise SystemExit(f"sheet {sheet_id} has no tab {worksheet!r} (-c creates it)") from None
        ws = sheet.add_worksheet(worksheet, rows=len(rows) + 10, cols=len(rows[0]))
        ws.freeze(rows=1)
        ws.format("1:1", {"textFormat": {"bold": True}})
        created = True
        err(f"created tab '{worksheet}'")
    plan = push(ws, rows, now, key=key, disclaimer=disclaimer, cell=gspread.Cell)
    if created:
        # Width from the table only (auto-resize would stretch column A to the
        # footer); set once, so later width tweaks by people stick.
        sheet.batch_update({"requests": [
            {"updateDimensionProperties": {
                "range": {"sheetId": ws.id, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
                "properties": {"pixelSize": 7 * max(len(r[i]) for r in rows if i < len(r)) + 24},
                "fields": "pixelSize",
            }}
            for i in range(len(rows[0]))
        ]})
    verb = "changed" if plan.data_changed else ("unchanged, compacted" if plan.compacted else "unchanged")
    holes = f", {plan.holes} cleared row(s) held for compaction" if plan.holes else ""
    err(f"synced '{ws.title}': {len(plan.cells)} cell(s) written ({plan.data_rows} data rows, data {verb}{holes})")


@main.group("sheet-mirror")
def sheet_mirror() -> None:
    """A deployment's `sheet-mirror.yml` → what `deploy/sheet-mirror/` runs."""


@sheet_mirror.command("env")
@argument("config")
def sheet_mirror_env(config: str) -> None:
    """Print the deploy variables (SITE, TOKEN_SECRET, SCHEDULE, PROJECT,
    REGION, SA, JOB, TRIGGER, IMAGE) as shell-quoted `KEY=value` lines, for
    `build.sh` / `deploy.sh` to `eval`. CONFIG is a path, or `-` for stdin."""
    from .sheet_mirror import env_lines, read_config  # noqa: PLC0415

    print("\n".join(env_lines(read_config(config))))


@sheet_mirror.command("render")
@argument("config")
def sheet_mirror_render(config: str) -> None:
    """Print CONFIG with every `${NAME}` substituted from the environment, as
    YAML — validated first; an unset NAME is an error. `deploy.sh` bakes this
    into the job, so an id kept out of the repo (e.g. `sheet: ${GCS_SHEET_ID}`,
    set in an untracked `.envrc`) reaches the job but never git."""
    from .sheet_mirror import render_config  # noqa: PLC0415
    print(render_config(sys.stdin.read() if config == "-" else Path(config).read_text()), end="")


@sheet_mirror.command("plan")
@argument("config")
def sheet_mirror_plan(config: str) -> None:
    """Validate CONFIG and print one line per mirror — shell-quoted
    `source= site= subdir= sheet= tab= key= footer= executor= unit=` assignments —
    for `sync.sh` to `eval` in its loop. CONFIG is a path, or `-` for stdin."""
    from .sheet_mirror import plan_lines, read_config  # noqa: PLC0415

    print("\n".join(plan_lines(read_config(config))))


@main.command("cascade-a2a")
@option("-b", "--bucket", required=True, help="Bucket the DT tier was imported as (its rows are relative to it)")
@option("-i", "--index", "index_path", required=True, help="mgu floor-free path-index parquet (`path, depth, usr, b, o, wts, wb, c2, c3, c4, a`)")
@option("-j", "--json", "as_json", is_flag=True, help="Machine-readable report on stdout")
@option("-n", "--top", default=10, help="Examples per mismatch class")
@argument("dirs_tier")
def cascade_a2a(bucket: str, index_path: str, as_json: bool, top: int, dirs_tier: str) -> None:
    """The A.3 gate (spec specs/done/mgu-scale-unification.md): DT's `import -e duckdb
    --label usr` dirs tier against mgu's path index for one bucket, joined on
    `(path, usr)` — rows only one side has, and per-column disagreements
    (`b`↔`size`, `o`↔`n_files`, `c2..c4`↔`sum_storage_class_id_*`,
    `wts/wb`↔`mtime_mean`). Exit 1 on any difference."""
    from .cascade_a2a import compare, render

    report = compare(bucket, index_path, dirs_tier, top)
    print(json.dumps(report, indent=1, default=str) if as_json else render(report))
    if not report["ok"]:
        raise SystemExit(1)


def _icons_dir(rel: str = "job/icons", config: Path | None = None) -> Path:
    """``rel`` (e.g. `job/icons`) in every layout: beside the digest config's repo root (`/app/job/digest.yml` →
    `/app/job/icons`: a Nextflow step runs in its task work dir, not /app, so the cwd misses it — hf, 2026-10-17),
    the cwd (the one-VM job, cwd=/app), or the repo checkout (…/parents[3]/job/icons)."""
    cands = (*([config.resolve().parent.parent / rel] if config else []), Path.cwd() / rel, Path(__file__).resolve().parents[3] / rel)
    return next((c for c in cands if c.exists()), cands[-1])


def _backlink_finder(bot_token: str | None, channel: str):
    """The digest's backlink search (`digest_backlinks.Finder`): one search a run with the user token
    $SLACK_SEARCH_TOKEN (a bot token can't search); with ``bot_token``, authors named and the bot's own messages left
    out. None, with a warning, without the search token."""
    search_token = secret(None, "SLACK_SEARCH_TOKEN")
    if not search_token:
        err("digest: WARN `backlinks` is on but SLACK_SEARCH_TOKEN is unset: not searched")
        return None
    from thrds.slack import SlackClient

    from . import digest_backlinks as bl

    if not bot_token:
        return bl.Finder(bl.searcher(search_token))
    bot = SlackClient(bot_token, channel)
    return bl.Finder(bl.searcher(search_token), bl.namer(bot), skip_users=(bot.bot_ids[0],))


def _digest_options(template_default: str):
    """`digest`'s options; `cw-digest` is the same command defaulting to `-T quota`."""
    opts = [
        option("-A", "--as-of", "as_of", help="With -n or -W: render as if the latest scan were the last one on or before this day (YYYY-MM-DD; the month: its month, unless -m), e.g. a new month's first OP before it's posted"),
        option("-b", "--bot-token", help="Discord bot token: opens the month's thread + resolves app emoji (default $DISCORD_BOT_TOKEN; with -P discord)"),
        option("-c", "--channel", help="Slack channel id (default $SLACK_CHANNEL)"),
        option("-C", "--config", "config_path", type=Path, help="YAML/JSON DigestConfig overlaid on the template's preset (title, site, root, state, plot host, buckets/quotas, prices…; see specs/done/digest-unification.md)"),
        option("-d", "--reply", "reply_days", multiple=True, help="Re-apply only this day's already-posted reply (YYYY-MM-DD; repeatable) to its current rendering, touching nothing else: no new replies, no provisional reply, no alert, no plot (Slack; `-n` prints the edits)"),
        option("-D", "--reply-delay", "reply_delay", default=0.0, type=float, help="Seconds to sleep between replies (e.g. 305 for a spaced Slack backfill so per-reply sender chrome survives; Discord needs none)"),
        option("-E", "--edit-replies", is_flag=True, help="Re-edit every already-posted reply to its current body (backfill after a format change; a Slack sender-variant reply keeps its name + avatar)"),
        option("-F", "--for-real", is_flag=True, help="With --redo-replies: actually post the new replies and delete the old ones (default: print the plan)"),
        option("-H", "--reply-hour", type=int, default=None, help="quota template: UTC hour the sender variant's daily reply is taken from — the day's first scan at/after it (default 12 → the 12:01Z morning scan, 8:01 am ET; the day's other scans still feed the OP + plot, and with the config's `provisional: true` its earlier ones post a provisional reply)"),
        option("-i", "--icons-dir", type=Path, default=None, help="Where the plot PNG is written + deployed from (default the config's `icons_dir`: job/icons, job/icons-cw)"),
        option("-j", "--plan", "plan_path", help="With -n and -o/-d/-y: also write the selected edits as a thrds bulk-rewrite plan (JSON) to this path or URL, for review and apply on /admin/slack; the OP's plot is hosted, so its planned edit names a served image"),
        option("-L", "--file-settings", is_flag=True, help="Use the config file's `params` / `quota_marks`, not the site's live settings (`/api/digest-settings`, edited on /admin/slack; the default when the site has a row)"),
        option("-m", "--month", help="Month YYYY-MM (default: current UTC month)"),
        option("-n", "--dry-run", is_flag=True, help="Render the plot + print OP/replies; post & host nothing"),
        option("-o", "--op", "op_only", is_flag=True, help="Re-apply only the OP (its plot re-rendered and hosted) to its current rendering, touching no reply (Slack; with -d/-y, those replies too; `-n` prints the edits)"),
        option("-p", "--params", "params_override", default=None, help="The OP's site-renderer params (the site's codec string, e.g. `qh,pp`) for this run, over the live settings and the file"),
        option("-P", "--platform", type=Choice(["slack", "discord"]), default="slack", help="Which thread to converge (default slack)"),
        option("-q", "--quota-marks", "marks_override", type=Choice(["warning", "circles", "runway", "runway-hue"]), default=None, help="The replies' quota marks for this run, over the live settings and the file"),
        option("-r", "--root", help="Snapshots root: a dir or URL (`r2://<bucket>/snapshots`, `gs://…`; the month's state lives beside it); default the config's `root` (presets: gs://$DATA_BUCKET/snapshots)"),
        option("-R", "--redo-replies", is_flag=True, help="Re-post the month's replies under the current day rule, then delete the old ones (Slack, or Discord with -P discord; dry-run unless --for-real)"),
        option("-s", "--since", help="With --redo-replies: redo only the days from this one (YYYY-MM-DD) on; earlier days keep their replies, re-keyed to the current rule (a day's extra replies stay in the thread)"),
        option("-t", "--token", help="Slack bot token (default $SLACK_BOT_TOKEN)"),
        option("-T", "--template", type=Choice(["cost", "quota", "gcs", "cw"]), default=template_default, help=f"Post style + preset config (default {template_default}): cost = a reply per day, $/mo by storage class, class mosaic; quota = a reply per day, % of quota per bucket, quota sparkline + diff treemap (old names: gcs = cost, cw = quota)"),
        option("-u", "--url", "site_url", default=None, help="Site base for links (default the config's `site_url`, else $SITE_URL)"),
        option("-V", "--variant", type=Choice(["sender", "body", "weekly"]), default=None, help="Reply style: headline as the sender name, posted once from the day's morning scan (sender, default); quota template: bold in the body, edited as the day's scans land (body); a reply per week, `wk of M/D`, the week so far then a line per day, edited as each day lands (weekly)"),
        option("-y", "--replies", "reply_range", help="Re-apply only the already-posted replies of this inclusive day range (`A..B`, YYYY-MM-DD) to their current rendering, as -d/--reply"),
        option("-w", "--webhook", help="Discord webhook URL in the digest channel (default $<config discord_webhook_env>: gcs $DISCORD_GCS_USAGE_WEBHOOK, cw none; with -P discord)"),
        option("-W", "--preview-only", "preview_key", help="Write only the month's preview bundle under this channel key (a lowercase slug, listed in /admin/slack's thread selector): no Slack client, no plot hosted, nothing posted or edited"),
    ]

    def deco(f):
        for o in reversed(opts):
            f = o(f)
        return f
    return deco


def _digest(
    as_of: str | None,
    bot_token: str | None,
    channel: str | None,
    config_path: Path | None,
    reply_days: tuple[str, ...],
    reply_delay: float,
    edit_replies: bool,
    for_real: bool,
    reply_hour: int | None,
    icons_dir: Path | None,
    plan_path: str | None,
    file_settings: bool,
    month: str | None,
    dry_run: bool,
    op_only: bool,
    params_override: str | None,
    platform: str,
    marks_override: str | None,
    root: str | None,
    redo_replies: bool,
    since: str | None,
    token: str | None,
    template: str,
    site_url: str | None,
    variant: str | None,
    webhook: str | None,
    preview_key: str | None,
    reply_range: str | None,
) -> None:
    from dataclasses import replace

    from . import digest as dg
    from . import digest_switch as ds
    from .append_runner import Busy

    cfg = dg.load_config(template, config_path)
    cfg = replace(cfg, site_url=site_url or cfg.site_url, reply_hour=cfg.reply_hour if reply_hour is None else reply_hour)
    settings = None if file_settings else dg.live_settings(cfg)
    cfg = dg.with_settings(cfg, settings)
    cfg = dg.with_settings(cfg, {"params": cfg.params if params_override is None else params_override,
                                 "quota_marks": marks_override or cfg.quota_marks})
    err(f"digest: quota_marks {cfg.quota_marks}, params {cfg.params!r}")
    as_of_d = dt.date.fromisoformat(as_of) if as_of else None
    tpl = dg.template(cfg, as_of_d)
    this_month = dt.datetime.now(dt.timezone.utc).date().replace(day=1)
    m = dt.datetime.strptime(month, "%Y-%m").date() if month else as_of_d.replace(day=1) if as_of_d else this_month
    root = root or cfg.resolve_root()
    channel = channel or os.environ.get("SLACK_CHANNEL")
    # the thread's variant (specs/digest-thread-variant.md): -V, else an admin's switch (the site's `digest_threads` row),
    # else the live thread's, else the deployment default (the live settings' `variant`), else the config file's
    states, live, row = {}, None, None
    threaded = platform == "slack" and bool(channel) and dg.per_variant(cfg) and not (as_of_d or preview_key)
    if threaded:
        states = dg.thread_states(cfg, root, m, channel, tpl.variants)
        try:
            live = dg.live_of(states)
        except dg.ThreadConflict as e:
            raise SystemExit(str(e)) from None
        row = ds.thread_row(cfg, channel, m)
    override = variant
    variant = ds.desired_variant(override=override, row=row, live=live, default=(settings or {}).get("variant"), file=cfg.variant)
    if variant not in tpl.variants:
        raise SystemExit(f"digest: the {cfg.template} template has no {variant!r} variant ({' | '.join(tpl.variants)})")
    switch = live is not None and variant != live

    since_d = dt.date.fromisoformat(since) if since else None
    if since_d and not redo_replies:
        raise UsageError("-s/--since applies to -R/--redo-replies")
    days = [d for spec in reply_days for d in dg.day_range(spec)] + (dg.day_range(reply_range) if reply_range else [])
    selected = op_only or bool(days)
    if as_of_d and (selected or not (dry_run or preview_key)):
        raise UsageError("-A/--as-of previews (with -n or -W), never posts or edits (not with -o, -d or -y)")
    if selected and (edit_replies or redo_replies or platform != "slack"):
        raise UsageError("-o/--op, -d/--reply and -y/--replies re-apply Slack messages on their own (not with -E, -R or -P discord)")
    if plan_path and not (dry_run and (selected or (override and not (edit_replies or redo_replies)))):
        raise UsageError("-j/--plan writes a dry run's edits (-n with -o, -d or -y)")
    if preview_key:
        if selected or dry_run or edit_replies or redo_replies or platform != "slack":
            raise UsageError("-W/--preview-only writes only the bundle (not with -n, -o, -d, -y, -E, -R or -P discord)")
        dg.preview_only(tpl, root, m, preview_key, variant)
        return
    if dry_run and not selected:
        if switch:
            # the thread read once (the people's replies it would move, what deleted replies lose) with the bot token, and
            # each deleted reply's links searched with a user token (`SLACK_SEARCH_TOKEN`, `search:read`), when there are
            from thrds.slack import SlackClient

            bot = secret(token, "SLACK_BOT_TOKEN")
            plan = ds.switch_plan(tpl, root, m, channel, states, live, variant, client=SlackClient(bot, channel) if bot else None,
                                  search=ds.link_search(secret(None, "SLACK_SEARCH_TOKEN")))
            print(ds.format_switch_plan(plan))
            if plan_path:
                ds.write_switch_plan(plan_path, plan)
                print(f"switch plan: {len(plan['post'])} to post, {len(plan['delete'])} to delete -> {plan_path}")
            return
        print(dg.dry_run(tpl, root, m, variant))
        if cfg.backlinks and channel and platform == "slack" and not as_of_d:
            print(dg.backlinks_preview(tpl, root, m, channel, variant, _backlink_finder(secret(token, "SLACK_BOT_TOKEN"), channel)))
        if plan_path:
            print(f"switch plan: none, {m:%Y-%m}'s thread is " + (f"already {live}" if live else "not posted yet") + "; nothing written")
        return

    if platform == "discord":
        webhook = secret(webhook, cfg.discord_webhook_env) if cfg.discord_webhook_env else webhook
        bot_token = secret(bot_token, "DISCORD_BOT_TOKEN")
        if not (webhook and bot_token):
            raise SystemExit(f"digest: -P discord needs {cfg.discord_webhook_env or 'a webhook (-w)'} + DISCORD_BOT_TOKEN (or -w/-b)")
        plan = dg.post_digest_discord(tpl, root, m, webhook, bot_token, edit_replies=edit_replies, redo=redo_replies, since=since_d, for_real=for_real)
        if redo_replies and not for_real:
            _print_redo_plan(plan, f"{m:%Y-%m} on Discord", since_d)
            return
        err(f"digest: {'re-threaded' if redo_replies else 'converged'} {m:%Y-%m} (discord)" + (f", {len(plan['stale'])} old left undeleted" if plan.get("stale") else ""))
        return
    token = secret(token, "SLACK_BOT_TOKEN")
    if not (channel and token):
        raise SystemExit("digest: need SLACK_BOT_TOKEN + SLACK_CHANNEL (or -t/-c)")
    from thrds.slack import SlackClient

    from .emoji_vocab import with_fallback

    # the workspace's custom emoji are read once, at the first write: a disky emoji it lacks is posted as its stock one
    client = with_fallback(SlackClient(token, channel), "digest")
    icons = icons_dir or _icons_dir(cfg.icons_dir, config_path)

    def deploy(local: Path, name: str) -> str | None:
        # publish the icons dir (incl. the freshly-rendered plot) to the
        # config's Pages project + branch — cw's is a preview branch, never the
        # production branch whose root alias serves the arrow avatars
        return dg.pages_deploy(icons, cfg.plot_project, cfg.plot_branch)

    if selected:
        # re-applying edits the thread's messages as they are: the live variant's, unless -V names another
        variant = override or live or variant
        changes = dg.apply_slack(tpl, root, m, client, channel, variant, op=op_only, days=days, icons_dir=icons, deploy_plot=deploy,
                                 dry_run=dry_run, host=bool(plan_path))
        if dry_run:
            print(f"digest {m:%Y-%m} in {channel} ({variant}): {len(changes)} to edit; dry-run, nothing edited")
            for c in changes:
                print(f"  {'OP' if c.what == 'op' else c.what}  ts={c.ts}")
                print("\n".join(f"    {line}" for line in c.body.split("\n")))
            if plan_path:
                from thrds.rewrite import find_ids

                rp = dg.rewrite_plan(find_ids(client, [c.ts for c in changes]), changes, have=client.have)
                dg.write_plan(plan_path, rp)
                print(f"plan: {rp.summary() or 'nothing found'} -> {plan_path}")
        else:
            err(f"digest: re-applied {len(changes)} message(s) in {m:%Y-%m}'s thread ({variant})")
        return
    if redo_replies:
        # rule change: re-post every reply under the current day rule, then retire the old ones
        if for_real:
            try:
                with ds.thread_lease(cfg, root, m, channel):
                    plan = dg.redo_replies(tpl, root, m, client, channel, variant, since=since_d, icons_dir=icons, deploy_plot=deploy,
                                           reply_delay=reply_delay, for_real=True)
            except Busy as e:
                err(f"digest: busy, nothing re-threaded: {e}")
                raise SystemExit(1) from None
        else:
            plan = dg.redo_replies(tpl, root, m, client, channel, variant, since=since_d, icons_dir=icons, deploy_plot=deploy, reply_delay=reply_delay)
        if for_real:
            err(f"digest: re-threaded {m:%Y-%m} ({variant}): {len(plan.get('posted', {}))} replies" + (f", {len(plan['stale'])} old left undeleted" if plan.get("stale") else ""))
            return
        _print_redo_plan(plan, f"{m:%Y-%m} in {channel} ({variant})", since_d)
        return
    # the scheduled run (no -m) also closes the previous month's thread if its last day's provisional reply is still up,
    # and pins this month's OP; an explicit -m pins only when it names the current month. Under the month's thread lease:
    # a switch from /admin/slack and the scheduled run never converge one thread at once
    kw = dict(icons_dir=icons, deploy_plot=deploy, reply_delay=reply_delay, edit_replies=edit_replies)
    if cfg.backlinks:
        kw["backlinks"] = _backlink_finder(token, channel)
    try:
        with ds.thread_lease(cfg, root, m, channel):
            if not month:
                dg.close_previous(tpl, root, m, client, channel, variant, **kw)
            if threaded:
                ds.converge_thread(tpl, root, m, client, channel, variant, row=row, current=not month or m == this_month, **kw)
            else:
                dg.converge_slack(tpl, root, m, client, channel, variant, current=not month or m == this_month, **kw)
    except Busy as e:
        err(f"digest: busy, {m:%Y-%m} not converged (the next run does): {e}")
        return
    except ds.SwitchRefused as e:
        err(str(e))
        raise SystemExit(1) from None
    err(f"digest: converged {m:%Y-%m} ({cfg.template}, {variant})")


def _print_redo_plan(plan: dict, where: str, since: dt.date | None) -> None:
    old = {day: e for day, e in plan["old"]}
    print(f"digest --redo-replies {where}; dry-run — -F/--for-real applies:")
    print(f"  old replies to delete: {len(plan['old'])}")
    for day, e in plan["old"]:
        print(f"    {day}  {e['scan'] if isinstance(e, dict) else day}  ts={e['ts'] if isinstance(e, dict) else e}")
    print(f"  new replies to post: {len(plan['new'])}")
    for day, scan, head in plan["new"]:
        same = "  (same scan as the old reply)" if isinstance(old.get(day), dict) and old[day]["scan"] == scan else ""
        print(f"    {day}  {scan}  {head!r}{same}")
    if since:
        print(f"  kept before {since} (re-keyed): {len(plan['rekey'])}")
        for key, was in plan["rekey"]:
            print(f"    {key}" + (f"  <- {was}" if was != key else ""))
        print(f"  left in the thread, kept as `extra`: {len(plan['left'])}")
        for key in plan["left"]:
            print(f"    {key}")


@main.command()
@_digest_options("cost")
def digest(**kw) -> None:
    """Converge the monthly digest thread: an OP (month-to-date headline,
    per-week bullets, plot) edited in place + one reply per UTC day, in Slack (default) or its Discord twin (`-P discord`:
    webhook OP with the plot attached, bot-opened thread, webhook replies).
    State beside the snapshots, per the config's `state`/`discord_state`
    (cost: digest/<YYYY-MM>.json; quota: digest/<channel>/<variant>/<YYYY-MM>.json).
    See specs/done/digest-unification.md."""
    _digest(**kw)


@main.command("cw-digest")
@_digest_options("quota")
def cw_digest(**kw) -> None:
    """`digest -T quota` (kept so the cw job's invocation is unchanged)."""
    _digest(**kw)


def _month_range(spec: str) -> list[dt.date]:
    """`A..B` (inclusive `YYYY-MM`s) → each month's 1st, or a single `A`."""
    a, sep, b = spec.partition("..")
    lo, hi = (dt.datetime.strptime(s, "%Y-%m").date() for s in (a, b if sep else a))
    if hi < lo:
        raise UsageError(f"month range {spec!r}: {b} is before {a}")
    out = [lo]
    while out[-1] < hi:
        out.append((out[-1].replace(day=28) + dt.timedelta(days=4)).replace(day=1))
    return out


@main.command("digest-config")
@option("-C", "--config", "config_path", type=Path, help="The deployment's digest config (as `digest -C`)")
@option("-r", "--root", help="Snapshots root (default the config's `root`)")
@option("-T", "--template", type=Choice(["cost", "quota", "gcs", "cw"]), default="cost", help="The digest's template + preset config, as `digest -T`")
def digest_config(config_path: Path | None, root: str | None, template: str) -> None:
    """Print the converge config a Worker's digest converge reads (`digest.converge_config`, specs/slack-in-workers.md):
    the site's `DIGEST_CONFIG` var is this, one line of JSON."""
    import json

    from . import digest as dg

    cfg = dg.load_config(template, config_path)
    print(json.dumps(dg.converge_config(dg.template(cfg), root or cfg.root), separators=(",", ":")))


@main.command("digest-cfn")
@option("-m", "--month", help="The month to converge (YYYY-MM; default the current UTC one, the scheduled run's)")
@option("-n", "--max-steps", type=int, default=100, help="Give up after this many steps (default 100)")
@option("-u", "--url", help="The site (default $SITE_URL); a dev stack in shadow mode converges without writing")
@option("-w", "--max-wait", type=float, default=120, help="Longest wait for a step Slack asked to come back later (seconds, default 120)")
def digest_cfn(month: str | None, max_steps: int, url: str | None, max_wait: float) -> None:
    """Drive the site's digest converge (specs/slack-in-workers.md): `POST /api/digest/converge` as the job's grant
    (`$SITE_TOKEN`, named by the site's `DIGEST_CFN_GRANT`), one step a request, until its job is done. Exit 0 when done,
    1 when it failed (its error printed) or ran out of steps. A shadow job's report (its audit) is printed."""
    import json
    import time

    from .deploy import site_token
    from .site import SiteError, post_json

    base = url or os.environ.get("SITE_URL")
    token = site_token()
    if not (base and token):
        raise SystemExit("digest-cfn: need $SITE_URL (or -u) and $SITE_TOKEN")
    body = {"month": month} if month else {}
    for i in range(max_steps):
        try:
            job = json.loads(post_json(base, token, "/api/digest/converge", body))["job"]
        except SiteError as e:
            raise SystemExit(f"digest-cfn: {e}") from e
        err(f"digest-cfn: {job['id']} step {job['steps']}: {job['state']} ({job['calls']} Slack calls){': ' + job['error'] if job.get('error') else ''}")
        if job["state"] == "done":
            if job["shadow"]:
                report = job.get("report") or {}
                audit = report.get("audit", [])
                bad = [a for a in audit if a["same"] in ("differs", False)]
                slugs = sum(a["same"] == "slugs" for a in audit)
                print(f"shadow {report.get('month')} ({report.get('variant')}): {len(audit) - len(bad)}/{len(audit)} messages as rendered"
                      + (f" ({slugs} up to their links' slug forms)" if slugs else "") + "; "
                      f"{len(report.get('writes', []))} writes it would make"
                      + ("" if report.get("create_only_refused") is None else f"; the store refused a create-only write over a record: {report['create_only_refused']}"))
                for a in bad:
                    print(f"  differs: {a['what']} {a['ts']}\n    live: {a.get('live')!r}\n    want: {a.get('want')!r}")
            return
        if job["state"] == "failed":
            raise SystemExit(f"digest-cfn: {job['id']} failed: {job.get('error')}")
        if job.get("retry_at"):
            time.sleep(min(max_wait, max(0.0, job["retry_at"] / 1000 - time.time())))
    raise SystemExit(f"digest-cfn: not done after {max_steps} steps")


@main.command("digest-relink")
@option("-c", "--channel", help="Slack channel id (default $SLACK_CHANNEL)")
@option("-C", "--config", "config_path", type=Path, help="The deployment's digest config (as `digest -C`): where the threads' states live")
@option("-j", "--plan", "plan_path", help="With -n: also write the edits as a thrds bulk-rewrite plan (JSON) to this path or URL")
@option("-m", "--months", "month_spec", help="Month range `A..B` (YYYY-MM, inclusive) or one month (default: every month with a thread state)")
@option("-n", "--dry-run", is_flag=True, help="Print each OP's before/after diff; edit and record nothing")
@option("-r", "--root", help="Snapshots root (default the config's `root`); the threads' states live beside it")
@option("-t", "--token", help="Slack bot token (default $SLACK_BOT_TOKEN)")
@option("-T", "--template", type=Choice(["cost", "quota", "gcs", "cw"]), default="cost", help="The digest's template + preset config, as `digest -T` (default cost; quota for a `cw-digest` deployment)")
@option("-V", "--variant", type=Choice(["sender", "body", "weekly"]), default=None, help="The threads' variant where a month has no live state of another (default the config's)")
def digest_relink(
    channel: str | None,
    config_path: Path | None,
    plan_path: str | None,
    month_spec: str | None,
    dry_run: bool,
    root: str | None,
    token: str | None,
    template: str,
    variant: str | None,
) -> None:
    """Link each month's digest OP to the previous and next months' threads (`← October · December →`, a side left out
    where that month has no OP): only that line of each OP is rewritten, in the text Slack stores, never re-rendered,
    so past months' figures stay as posted. Each month whose OP carries its links records `prev_url` / `next_url` in
    its thread state; a re-run reads and edits nothing. The scheduled run does the same for the previous month once a
    new month's OP is posted; this backfills existing threads."""
    from thrds.slack import SlackClient

    from . import digest as dg

    if plan_path and not dry_run:
        raise UsageError("-j/--plan writes a dry run's edits (with -n)")
    cfg = dg.load_config(template, config_path)
    variant = variant or cfg.variant
    root = root or cfg.resolve_root()
    channel = channel or os.environ.get("SLACK_CHANNEL")
    token = secret(token, "SLACK_BOT_TOKEN")
    if not (channel and token):
        raise SystemExit("digest-relink: need SLACK_BOT_TOKEN + SLACK_CHANNEL (or -t/-c)")
    # a thread switched between variants (specs/digest-thread-variant.md) is linked through its live state, whichever
    variants = dg.template(cfg).variants if dg.per_variant(cfg) else ()
    months = _month_range(month_spec) if month_spec else sorted({m for v in (variant, *variants)
                                                                 for m in dg.state_months(root, cfg.state.format(channel=channel, variant=v))})
    todo, plan, report = dg.relink(cfg, root, months, SlackClient(token, channel), channel, variant, dry_run=dry_run, variants=variants)
    print(f"digest-relink {channel} ({variant}): {len(months)} month(s), {len(todo)} to relink"
          + (f"; plan: {plan.summary()}" if todo else ""))
    if dry_run:
        months_of = {r.state["op_ts"]: r.month for r in todo}
        for a in plan.actions:
            print(f"{months_of[a.ts]:%Y-%m}  OP {a.ts}  {a.kind.value}" + (f": {a.reason}" if a.reason else ""))
            if a.writes:
                print(a.diff())
        if plan_path:
            dg.write_plan(plan_path, plan)
            print(f"plan -> {plan_path}")
        return
    if report is not None:
        print(f"applied: {report.summary()}")
        if any(o.status.value not in ("done", "already") for o in report.outcomes) or any(a.kind.value == "blocked" for a in plan.actions):
            raise SystemExit(1)




@main.group("quota")
def _quota() -> None:
    """A digest config's quotas against where their providers state them (`quota_check`)."""


@_quota.command("check")
@option("-a", "--at", "at", help="Check the quotas in force at this ISO 8601 time (default now)")
@option("-C", "--config", "config_path", type=Path, required=True, help="The deployment's digest config (`job/digest.yml`)")
@option("-j", "--json", "as_json", is_flag=True, help="JSON rows, not the table")
def _quota_check(at: str | None, config_path: Path, as_json: bool) -> None:
    """Each quota in the config against its live source (`live: <source>:<key>`; `coreweave` reads
    `$COREWEAVE_API_TOKEN`): its value in force now (`changes`), the source's, `ok` / `drift` / `missing` /
    `unreadable` / `no source` (a quota naming none: Hugging Face serves no quota API), and its next scheduled
    change. Read-only. Exit 1 on a drift or a quota the source no longer states, 3 when a source couldn't be read
    (and nothing drifted), else 0."""
    from . import digest as dg
    from .quota_check import check, exit_code, rows_json, table

    cfg = dg.load_config("quota", config_path)
    now = dg.utc_at("--at", at) if at else dt.datetime.now(dt.timezone.utc)
    rows = check(cfg, now)
    sys.stdout.write(rows_json(rows) if as_json else table(rows, cfg))
    for r in rows:
        if r.status in ("drift", "missing", "unreadable"):
            err(f"quota check: {r.pool} {r.quota}: {r.status}{f' ({r.detail})' if r.detail else ''}")
    sys.exit(exit_code(rows))


@_quota.command("snapshot")
@option("-C", "--config", "config_path", type=Path, required=True, help="The deployment's digest config (`job/digest.yml`)")
@option("-j", "--json", "as_json", is_flag=True, help="The JSON document, not the table")
@option("-o", "--out", "outs", multiple=True, help="Write `<OUT>/<scan>.json` and `<OUT>/latest.json` (a dir or URL; repeatable). The scan step writes under `<data>/snapshots/quotas` and the R2 archive's")
@option("-r", "--root", help="The snapshots root the scans' `meta.json`s are under (default the config's `root`)")
@option("-s", "--scan", help="The scan to measure at (default the newest under the root)")
def _quota_snapshot(config_path: Path, as_json: bool, outs: tuple[str, ...], root: str | None, scan: str | None) -> None:
    """Every pool the config declares, measured at one scan as the digest measures it (`quota_snapshot`,
    specs/fleet-quotas.md): used bytes, the quota in force then and its next known change, growth per day and the
    runway. What `/api/quotas` serves and the fleet reads. `-o`: also written there (`latest.json` moves only forward)."""
    from . import digest as dg
    from . import quota_snapshot as QS

    cfg = dg.load_config("quota", config_path)
    doc = QS.snapshot(cfg, QS.history(root or cfg.resolve_root(), cfg, scan))
    for o in outs:
        moved = QS.write(doc, o)
        err(f"quota snapshot: {o.rstrip('/')}/{doc['scan']}.json{'' if moved else ' (latest.json names a later scan: left)'}")
    sys.stdout.write(json.dumps(doc, indent=1) + "\n" if as_json else QS.table(doc))


@main.group("emoji")
def _emoji() -> None:
    """disky's emoji vocabulary (`emoji_vocab`, specs/emoji-vocabulary.md): its TS table, the `disky` pack's images,
    and which of them a Slack workspace lacks."""


@_emoji.command("vocab")
def _emoji_vocab() -> None:
    """Print the vocabulary as JSON for the TS side: `packages/pages-kit/src/emoji/vocab.json` is this output
    (`dt-cloud emoji vocab > packages/pages-kit/src/emoji/vocab.json` after changing a key; a test compares them)."""
    from .emoji_vocab import vocab_json

    sys.stdout.write(vocab_json())


def _emoji_keys(keys: tuple[str, ...], keys_file) -> list[str]:
    """`-k` keys plus `-K` file's (the first tab-separated column of each nonblank line: `emoji check`'s output)."""
    return [*keys, *(line.split("\t")[0].strip() for line in (keys_file or []) if line.strip())]


@_emoji.command("build")
@option("-a", "--all", "everything", is_flag=True, help="Also the keys no writer produces today (a shrinking pool's chip in a color it can't have)")
@option("-k", "--key", "keys", multiple=True, help="A key or a family prefix (`trend`, `runway.star`, `pool.3`); repeatable; default the whole pack")
@option("-K", "--keys-file", type=File("r"), help="Keys, one a line (first tab-separated column; `-` stdin): `dt-cloud emoji check | dt-cloud emoji build -o DIR -K -`")
@option("-o", "--out", type=Path, required=True, help="Dir to write `<name>.png` into: only the emoji, named so Slack's upload fills in each name")
@option("-p", "--pack", default="disky", help="The pack (default disky)")
@option("-s", "--sheet", type=Path, help="Also write a contact sheet PNG here (light and dark rows), outside -o")
def _emoji_build(everything: bool, keys: tuple[str, ...], keys_file, out: Path, pack: str, sheet: Path | None) -> None:
    """Render the pack's custom emoji (128 px, transparent, at most 128 KB each: Slack's limits): the trend arrows
    (`arrow_degN`), runway colors (`runway-N`, `runway-<shape>-N`) and arrow chips (`pool-chip-N-D`). Needs Pillow
    (the `emoji` extra)."""
    from .emoji_draw import build
    from .emoji_vocab import selected

    want = _emoji_keys(keys, keys_file)
    if keys_file is not None and not want:
        err("emoji build: no keys given (nothing missing?); nothing written")
        return
    chosen = selected(want, pack, everything)
    if want and not chosen:
        raise SystemExit(f"emoji build: no {pack} emoji under {', '.join(want)}")
    paths = build(chosen, out, sheet)
    err(f"emoji build: {len(paths)} emoji in {out}" + (f", sheet {sheet}" if sheet else ""))


@_emoji.command("check")
@option("-a", "--all", "everything", is_flag=True, help="Also the keys no writer produces today")
@option("-k", "--key", "keys", multiple=True, help="A key or a family prefix (`trend`, `runway`, `pool`); repeatable; default the whole pack")
@option("-p", "--pack", default="disky", help="The pack (default disky)")
@option("-t", "--token", help="Slack bot token with `emoji:read` (default $SLACK_BOT_TOKEN)")
def _emoji_check(everything: bool, keys: tuple[str, ...], pack: str, token: str | None) -> None:
    """Which of the pack's custom emoji the token's Slack workspace lacks: one `<key>\t:<name>:` line each on stdout
    (what `emoji build -K -` reads), the workspace and a count on stderr. Exit 0 when it has them all, 1 when any are
    missing (posts show those as their stock emoji), 3 when the workspace's emoji can't be read."""
    from thrds.slack import SlackClient

    from .emoji_vocab import missing, selected

    token = secret(token, "SLACK_BOT_TOKEN")
    if not token:
        raise SystemExit("emoji check: need SLACK_BOT_TOKEN (or -t)")
    client = SlackClient(token=token, channel="")
    try:
        who = client._request("auth.test")
        have = set(client.fetch_workspace_emoji())
    except Exception as e:  # noqa: BLE001 — reported, exit 3: no answer either way
        print(f"emoji check: can't read the workspace's emoji ({type(e).__name__}: {e})", file=sys.stderr)
        sys.exit(3)
    chosen = selected(keys, pack, everything)
    lacking = missing(chosen, have)
    for k in lacking:
        print(f"{k.key}\t:{k.custom}:")
    print(f"emoji check: {who.get('team', '?')} ({who.get('url', '?')}): {len(lacking)} of {len(chosen)} {pack} emoji missing", file=sys.stderr)
    sys.exit(1 if lacking else 0)


@main.command("discord-emoji")
@option("-b", "--bot-token", help="Discord bot token (default $DISCORD_BOT_TOKEN)")
@option("-i", "--icons", type=Path, help="Dir of the pack's PNGs, each named for its Slack emoji (`dt-cloud emoji build -o DIR`; default job/icons/arrows, the trend arrows)")
@option("-n", "--dry-run", is_flag=True, help="Say what would be uploaded; upload nothing")
def discord_emoji(bot_token: str | None, icons: Path | None, dry_run: bool) -> None:
    """Upload the emoji vocabulary's images in ``-i`` (`emoji_vocab`: `<custom>.png`, e.g. `arrow_deg-30.png`,
    `runway-3.png`, `pool-chip-8-40.png`) as application emoji on the bot, each under its Discord name (Discord names
    allow no `-`: `arrow_degm30`, `runway_3`, `pool_chip_8_40`), so `digest -P discord` renders them as `<:name:id>`;
    one the app lacks is posted as its stock emoji. Idempotent: names already on the app are kept. Prints `name id` for
    the whole set on stdout."""
    from . import discord_api as api
    from .emoji_vocab import BY_CUSTOM

    bot_token = secret(bot_token, "DISCORD_BOT_TOKEN")
    if not bot_token:
        raise SystemExit("discord-emoji: need DISCORD_BOT_TOKEN (or -b)")
    icons = icons or _icons_dir() / "arrows"
    glyphs = {k.discord: p for p in sorted(icons.glob("*.png")) if (k := BY_CUSTOM.get(p.stem)) and k.discord}
    if not glyphs:
        raise SystemExit(f"discord-emoji: no vocabulary emoji (`<custom name>.png`) under {icons}")
    app = api.app_id(bot_token)
    have = api.app_emojis(bot_token, app)
    for name, p in glyphs.items():
        if name in have:
            continue
        if dry_run:
            err(f"would upload {name} <- {p.name}")
            continue
        have[name] = api.upload_app_emoji(bot_token, app, name, p)
        err(f"uploaded {name} <- {p.name}")
    for name in sorted(have):
        print(name, have[name])


@main.command("discord-webhook")
@option("-b", "--bot-token", help="Discord bot token (default $DISCORD_BOT_TOKEN)")
@option("-c", "--channel", required=True, help="Channel id, or `#name` resolved in --guild")
@option("-g", "--guild", help="Guild id for a `#name` channel (default $DISCORD_GUILD)")
@option("-N", "--name", default="GCS usage", help="Webhook name (default 'GCS usage')")
def discord_webhook(bot_token: str | None, channel: str, guild: str | None, name: str) -> None:
    """Create (or reuse, by name) a webhook owned by the bot's application in a
    channel, and print its URL on stdout. App-owned matters: Discord renders the
    bot's application emoji (`discord-emoji`) only from the bot or a webhook the
    bot owns — through a user-created webhook `<:name:id>` silently degrades to
    `:name:`. Needs Manage Webhooks on the channel. The URL embeds a secret:
    redirect stdout into a secret store or a 0600 file, never a log."""
    from . import discord_api as api

    bot_token = secret(bot_token, "DISCORD_BOT_TOKEN")
    if not bot_token:
        raise SystemExit("discord-webhook: need DISCORD_BOT_TOKEN (or -b)")
    if channel.startswith("#"):
        guild = guild or os.environ.get("DISCORD_GUILD")
        if not guild:
            raise SystemExit("discord-webhook: a `#name` channel needs -g/--guild (or $DISCORD_GUILD)")
        chans = api.guild_channels(bot_token, guild)
        if channel[1:] not in chans:
            raise SystemExit(f"discord-webhook: no text channel {channel} in guild {guild}")
        channel = chans[channel[1:]]
    app = api.app_id(bot_token)
    mine = [h for h in api.channel_webhooks(bot_token, channel) if h.get("application_id") == app and h["name"] == name]
    if mine:
        hook = mine[0]
        err(f"discord-webhook: reusing app-owned webhook {hook['id']} ({name!r}) in channel {channel}")
    else:
        hook = api.create_webhook(bot_token, channel, name)
        err(f"discord-webhook: created app-owned webhook {hook['id']} ({name!r}) in channel {channel}")
    print(api.webhook_url(hook))


@main.command("fetch-listing")
@option("-o", "--out", required=True, type=Path, help="Local dir to copy the listing into")
@argument("src")
def fetch_listing_cmd(out: Path, src: str) -> None:
    """Copy an existing listing (SRC: a URL or dir of `*.parquet` shards + `_SUCCESS.json`) into OUT, the marker last.

    The scan pipeline's `list` for a source that adopts its listing (`sources[].listing`, e.g. a laptop capture) instead
    of listing a bucket. `r2://` reads through `$DISKY_R2_ENDPOINT_URL`. Refuses SRC without `_SUCCESS.json`."""
    from .listing_fetch import fetch_listing

    try:
        names = fetch_listing(src, out)
    except FileNotFoundError as e:
        raise UsageError(str(e)) from e
    err(f"fetch-listing: {len(names)} shards {src} → {out}")


@main.command("publish-r2")
@option("-a", "--all-gens", is_flag=True, help="Copy every `index/<gen>/` under the scan, pointed or not (no D1 read); default: only the generations a D1 `index_schema` row names")
@option("-b", "--bucket", "src_bucket", default=None, help="Source scan store: a GCS bucket, or an absolute local dir (the local executor's data store) (default $DATA_BUCKET)")
@option("-l", "--layer2", default=None, help="Layer-2 dir template, `{scan}` = the scan id (default $LAYER2_PREFIX; one of the two is required)")
@option("-L", "--no-listings", is_flag=True, help="Leave the canonical per-bucket listings (`<layer-2 dir>/<bucket>.parquet`) in GCS only; copy the tiers + snapshot JSONs")
@option("-n", "--dry-run", is_flag=True, help="List the keys that would be copied; copy nothing")
@option("-p", "--prefix", "prefixes", multiple=True, help="Key prefix to publish (repeatable; default: the scan's served subset — snapshots/<subdir>/<scan>/ + the layer-2 dir)")
@option("-R", "--require-key", "required", multiple=True, help="Required source key (repeatable): refuse before copying if absent, and verify its R2 size/md5 before success")
@option("-s", "--subdir", default=None, help="Snapshots subdir of this store (default $SNAPSHOTS_SUBDIR, else none)")
@option("-S", "--small", is_flag=True, help="Only the small files the site reads beside the path store (its `SERVED_R2`): the snapshot JSONs, each generation's extras sidecars (`attr.tsv{,.idx.json}`) and age pyramids; no sort, listing or rollup")
@option("-w", "--workers", default=8, type=int, help="Concurrent HEADs/uploads (default 8)")
@argument("scan")
def publish_r2(
    all_gens: bool,
    src_bucket: str | None,
    layer2: str | None,
    no_listings: bool,
    dry_run: bool,
    prefixes: tuple[str, ...],
    required: tuple[str, ...],
    subdir: str | None,
    small: bool,
    workers: int,
    scan: str,
) -> None:
    """Copy one scan's served artifacts GCS → R2.

    The final "publish to the serving cloud" stage of an ingest that builds
    against GCS: snapshot JSONs + the layer-2 dir (`index/<gen>/` tiers,
    `.groups.json` manifests, age pyramids; on cw also the canonical parquets).
    Idempotent — same size + md5 already in R2 is skipped — so it doubles as
    the backfill over old scans. R2 via the env: R2_ENDPOINT, R2_BUCKET,
    R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY (`s3` extra).

    Only the generations D1 points at are copied (the site reads no other),
    so a reindex's superseded `index/<gen>/` never reaches R2; that reads D1
    (`D1_DB_ID` + `CLOUDFLARE_API_TOKEN`/`CLOUDFLARE_ACCOUNT_ID`). `-a`
    copies every generation without it.

    `-S`: a deployment whose path store is served from R2 already (the
    interval store) publishes just the small files its pages read beside it:
    `publish-r2 -S -a <scan>` before `index-sync` lists the scan, and
    `publish-r2 -a -p snapshots/rules.json <scan>` for the registry.
    """
    from . import publish as pub

    l2 = resolve_layer2(layer2, "-l/--layer2")
    pointed = None
    if not all_gens:
        from .index_footer import pointers

        pointed = {d for _, _, d in pointers()}
    pub.publish(
        scan,
        src_bucket=src_bucket or data_bucket(),
        prefixes=list(prefixes) or None,
        subdir=pub.SNAPSHOTS_SUBDIR if subdir is None else subdir,
        layer2=l2,
        dry_run=dry_run,
        workers=workers,
        listings=not no_listings,
        pointed=pointed,
        small=small,
        required=required,
    )


from .static_append import cli as _static_append  # noqa: E402
from .static_catalog import cli as _static_catalog  # noqa: E402
from .static_drill import cli as _static_drill  # noqa: E402
from .static_runner import add_cmd as _static_runs_add, check_priors_cmd as _static_runs_check_priors, lag_cmd as _static_runs_lag, merge_cmd as _static_runs_merge  # noqa: E402
from .static_runner import adopt_cmd as _static_runs_adopt, r2_cmd as _static_runs_r2  # noqa: E402
from .static_merge import carry_cmd as _static_runs_carry  # noqa: E402
from .static_names import cli as _static_names  # noqa: E402
from .static_roots import cli as _static_roots  # noqa: E402
from .static_anchors import cli as _static_anchors  # noqa: E402
from .static_local import add_cmd as _static_local_add, build_cmd as _static_local_build  # noqa: E402

_static_names.add_command(_static_catalog)
_static_append.add_command(_static_drill)
_static_append.add_command(_static_runs_add)
_static_append.add_command(_static_runs_merge)
_static_append.add_command(_static_runs_adopt)
_static_append.add_command(_static_runs_lag)
_static_append.add_command(_static_runs_check_priors)
_static_append.add_command(_static_runs_r2)
_static_append.add_command(_static_runs_carry)
_static_names.add_command(_static_append)
_static_names.add_command(_static_roots)
_static_names.add_command(_static_anchors)
_static_names.add_command(_static_local_build)
_static_names.add_command(_static_local_add)
from .static_compact import compact_cmd as _static_compact  # noqa: E402
_static_names.add_command(_static_compact)
from .static_compact_verify import verify_compaction_cmd as _static_verify_compaction  # noqa: E402
_static_names.add_command(_static_verify_compaction)
main.add_command(_static_names)

from .diff_check import diff_check_cmd as _diff_check  # noqa: E402
main.add_command(_diff_check)
from .diff_bench import diff_bench_cmd as _diff_bench  # noqa: E402
main.add_command(_diff_bench)
from .vm_bench import vm_bench_cmd as _vm_bench  # noqa: E402
main.add_command(_vm_bench)
from .vm_pack import cli as _vm_pack  # noqa: E402
main.add_command(_vm_pack)
from .interval_store import cli as _interval_store  # noqa: E402
from .interval_append import append_cmd as _interval_append, cli as _interval_runs, deferral_cmd as _interval_deferral, merge_cmd as _interval_merge  # noqa: E402
from .interval_local import add_cmd as _interval_local_add, build_cmd as _interval_local_build, compact_cmd as _interval_local_compact, current_cmd as _interval_local_current, mirror_cmd as _interval_local_mirror, prune_cmd as _interval_local_prune  # noqa: E402
from .interval_export import export_cmd as _interval_export  # noqa: E402
from .interval_compact_verify import verify_compaction_cmd as _interval_verify_compaction  # noqa: E402
from .interval_backfill import backfill_cmd as _interval_backfill  # noqa: E402
from .interval_churn import backfill_cmd as _interval_backfill_churn  # noqa: E402
from .interval_level import backfill_cmd as _interval_backfill_level  # noqa: E402
from .interval_identity import migrate_cmd as _interval_identity  # noqa: E402
from .interval_backfill import verify_generation_cmd as _interval_verify_generation  # noqa: E402
from .interval_attribution import backfill_attribution_cmd as _interval_backfill_attribution, convert_cmd as _interval_attribution_convert  # noqa: E402
from .layout_sim import layout_sim_cmd as _interval_layout_sim  # noqa: E402
from .level_sim import level_sim_cmd as _interval_level_sim  # noqa: E402

_interval_store.add_command(_interval_local_build)
_interval_store.add_command(_interval_local_add)
_interval_store.add_command(_interval_local_compact)
_interval_store.add_command(_interval_local_current)
_interval_store.add_command(_interval_local_mirror)
_interval_store.add_command(_interval_local_prune)
_interval_store.add_command(_interval_verify_compaction)
_interval_store.add_command(_interval_export)
_interval_store.add_command(_interval_backfill)
_interval_store.add_command(_interval_backfill_churn)
_interval_store.add_command(_interval_backfill_level)
_interval_store.add_command(_interval_identity)
_interval_store.add_command(_interval_verify_generation)
_interval_store.add_command(_interval_backfill_attribution)
_interval_store.add_command(_interval_attribution_convert)
_interval_store.add_command(_interval_append)
_interval_store.add_command(_interval_merge)
_interval_store.add_command(_interval_deferral)
_interval_store.add_command(_interval_runs)
_interval_store.add_command(_interval_layout_sim)
_interval_store.add_command(_interval_level_sim)
main.add_command(_interval_store)

from .age_store import age_store_cmd as _age_store  # noqa: E402
main.add_command(_age_store)

from .scan_runs import cli as _scan_runs  # noqa: E402

main.add_command(_scan_runs)
from .scan_cost import cost_cmd as _scan_cost  # noqa: E402

_scan_runs.add_command(_scan_cost)
from .scan_tasks import task_cmd as _scan_task  # noqa: E402

_scan_runs.add_command(_scan_task)
from .scan_rerun import rerun_cmd as _scan_rerun  # noqa: E402

_scan_runs.add_command(_scan_rerun)

from .scan_started import stamp_started as _stamp_started  # noqa: E402

main.add_command(_stamp_started)

from .job_token import cli as _job_token  # noqa: E402

main.add_command(_job_token)

from .d1_schema import cli as _d1_schema  # noqa: E402

main.add_command(_d1_schema)

from .admins import cli as _admins  # noqa: E402

main.add_command(_admins)

from .non_live import non_live_cmd as _non_live  # noqa: E402

main.add_command(_non_live)

from .dups import dups_cmd as _dups  # noqa: E402

main.add_command(_dups)

from .l2_listing import l2_listing_cmd as _l2_listing  # noqa: E402

main.add_command(_l2_listing)

from .store_gen_gc import store_gc_cmd as _store_gc  # noqa: E402
from .store_audit import store_audit_cmd as _store_audit  # noqa: E402
main.add_command(_store_audit)

main.add_command(_store_gc)

from .generation_gc import command_cmd as _generation_gc  # noqa: E402

main.add_command(_generation_gc)
from .r2_copy_probe import command_cmd as _r2_copy_probe  # noqa: E402

main.add_command(_r2_copy_probe)


@main.group("secrets")
def _secrets() -> None:
    """Secret Manager values for a step's environment."""


@_secrets.command("exec")
@option("-f", "--files", is_flag=True, help="Read each secret from this job's Iris secret bundle (`$RIGGING_SECRETS_DIR`, else `/run/rigging/secrets`), not Secret Manager")
@option("-p", "--project", help="GCP project the bare secret names are in (default: `$GCP_PROJECT`, else ADC's)")
@option("-s", "--secret", "bindings", multiple=True, help="ENV=SECRET[@VERSION] (repeatable): set ENV from the secret when it is unset")
@argument("cmd", nargs=-1, required=True)
def _secrets_exec(files: bool, project: str | None, bindings: tuple[str, ...], cmd: tuple[str, ...]) -> None:
    """Run CMD with each `-s` secret in its environment, fetched as the caller's credentials (a Batch VM's service
    account). Values never reach argv, logs or a task's work dir (unlike Nextflow's `secret` store, which writes
    them into `.command.run`); already-set variables are kept, so a job spec's `secretVariables` still win.

    `-f` (a scan task on Iris, specs/cw2.md §2.3): each SECRET is a file the head delivered with the task's job, and
    sets ENV whether or not it is set (a child job inherits its parent's env; the binding is the task's own)."""
    env = dict(os.environ)
    if files:
        from .secrets import resolve_bundle

        try:
            env.update(resolve_bundle(list(bindings), env))
        except (LookupError, ValueError) as e:
            raise SystemExit(f"secrets exec: {e}")
    elif bindings:
        from .gcp import gcp_project, session
        from .secrets import resolve

        env.update(resolve(list(bindings), project or gcp_project(), session(), env))
    os.execvpe(cmd[0], list(cmd), env)


@main.command("batch-cancel")
@option("-l", "--label", "labels", multiple=True, required=True, help="KEY=VALUE (repeatable): cancel only jobs carrying every one")
@option("-n", "--dry-run", is_flag=True, help="List the live jobs that match; cancel none")
@option("-r", "--region", default=None, help="Batch region (default `$BATCH_REGION`; there is no other)")
def _batch_cancel(labels: tuple[str, ...], dry_run: bool, region: str | None) -> None:
    """Cancel (delete) every live Batch job carrying all of the `-l` labels, e.g. a killed Nextflow head's leftover
    tasks (`-l nf-session=<id>`). Prints each job's name."""
    from .batch import cancel_labelled
    from .deploy import batch_region

    want = {}
    for l in labels:
        k, sep, v = l.partition("=")
        if not sep or not k:
            raise UsageError(f"label must be KEY=VALUE: {l!r}")
        want[k] = v
    for n in cancel_labelled(want, region=batch_region(region, "pass -r/--region"), dry_run=dry_run, log=err):
        print(n)


@main.group("scan")
def _scan() -> None:
    """A scan as a Nextflow DAG (specs/pipelines-everywhere.md): `head` runs it, each task runs one `step`."""


@_scan.command("step")
@option("-p", "--profile", "profile_path", default=None, help="The deployment's scan profile YAML (default `$DT_SCAN_PROFILE_JSON`, as the head passes it, else `$DT_SCAN_PROFILE`)")
@argument("name")
@argument("arg", required=False)
def _scan_step(profile_path: str | None, name: str, arg: str | None) -> None:
    """Run scan step NAME (ARG: `list`'s source URI) for the scan `$SNAP_ID` / `$GEN` / `$DT_JOB_START` the head
    stamped, recording its phases into the run `$DT_RUN_ID`. Idempotent: done work is skipped. Steps:
    `disky_cloud.scan_steps.STEPS`."""
    from .image_sha import log_job_stamp
    from .scan_steps import run_step

    log_job_stamp(f"scan step {name}")
    sys.exit(run_step(name, arg, profile_path=profile_path))


@_scan.command("steps")
def _scan_steps() -> None:
    """Print the soft steps' failure table as JSON (`scan_steps.failure_table`): per step, what its failure `leaves`
    short, whether it is a `side` step (the scan's data and serving are whole without it), whether a later run
    `converges` it and whether it `checks` (a check: nothing redoes it, a later run's passes or doesn't). /scans
    classifies a succeeded run's failed phases by it: `site/src/scanSteps.json` is this output
    (`dt-cloud scan steps > site/src/scanSteps.json` after changing a step's failure fields; a test compares them)."""
    from .scan_steps import failure_json

    sys.stdout.write(failure_json())


@_scan.command("head")
@option("-F", "--fresh", is_flag=True, help="Run every task with Nextflow's cache off (each step still skips what its own outputs say is done): after a cached task's output was lost")
@option("-n", "--dry-run", is_flag=True, help="Write the params, executor config and history line; print the Nextflow command; run nothing")
@option("-N", "--nf-dir", type=Path, default=None, help="Where `scan.nf` + `base.config` are (default `$DT_NF_DIR`, else `job/nf`)")
@option("-o", "--only", multiple=True, help="Run only this step's calls (repeatable; `scan steps` names the steps): the DAG cut to them, their deps taken as done. A failed step re-run once its cause is fixed, for the scan `$SNAP_ID` / `$GEN` / `$DT_JOB_START` name; unrecorded (specs/scan-step-rerun.md)")
@option("-R", "--reproc", is_flag=True, help="Re-aggregate from the archived listings / layer-2s: skip `list`, run from `index` (REPROC=1: unrecorded, no serving side effects)")
@option("-w", "--launch-dir", type=Path, default=None, help="Nextflow's launch dir (default: the profile's `work` for the local executor, else `$TMPDIR/nf-<scan>`)")
@argument("profile_path", type=Path)
def _scan_head(fresh: bool, dry_run: bool, nf_dir: Path | None, only: tuple[str, ...], reproc: bool, launch_dir: Path | None,
               profile_path: Path) -> None:
    """Run one scan of the deployment PROFILE_PATH describes (`job/profiles/<deployment>.yml`) through
    `job/nf/scan.nf`: `$SNAP_ID` / `$GEN` / `$DT_JOB_START` when set (resuming that scan's session), else stamped now."""
    from .image_sha import log_job_stamp
    from .scan_head import head

    log_job_stamp("scan head")
    nf = nf_dir or Path(os.environ.get("DT_NF_DIR") or "job/nf")
    sys.exit(head(profile_path, nf.absolute(), launch_dir, reproc=reproc, fresh=fresh, dry_run=dry_run, only=only))


from .scan_retire import retire_cmd as _scan_retire  # noqa: E402

_scan.add_command(_scan_retire)

from .scan_box import cli as _scan_box  # noqa: E402

_scan.add_command(_scan_box)

from .job_backend import cli as _local_job  # noqa: E402

main.add_command(_local_job)


from .cf_usage import cli as _cf_usage, generations_cli as _cf_generations  # noqa: E402

main.add_command(_cf_usage)
main.add_command(_cf_generations)

from .deploy_cost import cost_cmd as _deploy_cost  # noqa: E402

main.add_command(_deploy_cost)

from .fleet_status import fleet_status_cmd as _fleet_status  # noqa: E402

main.add_command(_fleet_status)

from .soft_delete import soft_delete_cmd as _soft_delete  # noqa: E402

main.add_command(_soft_delete)

from .image_sha import image_sha_cmd as _image_sha  # noqa: E402

main.add_command(_image_sha)

from .image_build import cli as _image_build  # noqa: E402

main.add_command(_image_build)

from .monitoring_relay import cli as _monitoring_relay  # noqa: E402

main.add_command(_monitoring_relay)

from .batch_events import cli as _batch_events  # noqa: E402

main.add_command(_batch_events)

from .eligibility_census import eligibility_census_cmd as _eligibility_census  # noqa: E402

main.add_command(_eligibility_census)

from .r2_checkpoint import receipt_cmd as _r2_receipt, sync_cmd as _r2_sync  # noqa: E402
from .age_bench import age_bench_cmd as _age_bench  # noqa: E402

access.add_command(_r2_sync)
access.add_command(_r2_receipt)
main.add_command(_age_bench)

from .history_jobs import cli as _history  # noqa: E402

main.add_command(_history)

from .accepted_issues import cli as _issues  # noqa: E402

main.add_command(_issues)

if __name__ == "__main__":
    main()
