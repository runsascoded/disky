"""Every test runs as a deployment with a neutral data bucket and site
(`disky_cloud.deploy`): dt-cloud has no default of its own. A test of the unset
case removes them with `monkeypatch.delenv`. The layer-2 template and the
static-names profile start unset. The Batch region is a neutral one too (`BATCH_REGION=my-region`: no default
either), with no cross-region override. Cost labels are required (specs/done/cost-labels-required.md):
every test runs as deployment `test` (`DISKY_LABELS=app=disky,deployment=test`), never the shell's;
a test of the missing case removes or replaces it.

A test against the D1 schema takes `d1_db`: a fresh SQLite holding the branch's
schema (`site/schema.sql`), foreign keys ON (as D1 enforces them).

The engine's root (`$DISKY_ROOT`) is a throwaway dir, set before anything imports `disky` (its `config` binds
paths at import), so no test records a Scan or writes a blob in the user's `~/.config/disk-tree`."""
import sqlite3
from os import environ
from pathlib import Path
from tempfile import mkdtemp

import pytest

environ['DISKY_ROOT'] = mkdtemp(prefix='disky-test-root-')


def _cap_threads_per_worker() -> None:
    """Under pytest-xdist, each worker's DuckDB connections and pyarrow pools get the cores ÷ workers (≥ 2), so
    `-n 16` doesn't run 16 × cores threads. A connection given `threads` (a config or `SET threads`) keeps it."""
    n_workers = int(environ.get('PYTEST_XDIST_WORKER_COUNT') or 0)
    if not n_workers:
        return
    from os import cpu_count

    import duckdb
    import pyarrow

    threads = max(2, (cpu_count() or 1) // n_workers)
    pyarrow.set_cpu_count(threads)
    pyarrow.set_io_thread_count(max(threads, 2))
    connect = duckdb.connect

    def capped(database=':memory:', read_only=False, config=None, **kw):
        config = dict(config or {})
        config.setdefault('threads', threads)
        return connect(database, read_only, config, **kw)

    duckdb.connect = capped
    duckdb.execute(f'SET threads = {threads}')


_cap_threads_per_worker()

from disky_cloud.d1_schema import replay, schema_file  # noqa: E402 (after the root is set)


#: Tests per xdist group sharing one build of a module-scoped fixture (`pytest_collection_modifyitems`); `slow` ones
#: (minutes each) in pairs, apart from the rest.
XDIST_CHUNK = 16
XDIST_CHUNK_SLOW = 2


@pytest.hookimpl(tryfirst=True)  # before xdist's own, which reads the groups into the node ids
def pytest_collection_modifyitems(config, items):
    """Under `--dist loadgroup`, the tests that share a module-scoped fixture (and its params) go to one worker in
    groups of `XDIST_CHUNK`: each worker would otherwise build the fixture for itself (`test_static_drill.py`'s `world`
    takes a minute per config, and 16 workers built it 32 times); in chunks, it is built a few times, in parallel. A
    `slow` test takes minutes: those go in pairs, so no chunk holds a long run of them."""
    if not config.pluginmanager.hasplugin("xdist"):
        return
    seen: dict[tuple, int] = {}
    for item in items:
        defs = getattr(item, "_fixtureinfo", None)
        shared = sorted(n for n, fd in (defs.name2fixturedefs.items() if defs else ()) if fd and fd[-1].scope == "module")
        if not shared:
            continue
        slow = item.get_closest_marker("slow") is not None
        params = getattr(item, "callspec", None)
        key = (item.path.name, *(f"{n}={params.params[n]!r}" for n in shared if params and n in params.params), *(["slow"] if slow else []))
        i = seen[key] = seen.get(key, -1) + 1
        # no `]` in the name: xdist takes a node id's `@<group>` only after its last `]`
        name = ":".join(key).replace("[", "(").replace("]", ")")
        item.add_marker(pytest.mark.xdist_group(f"{name}#{i // (XDIST_CHUNK_SLOW if slow else XDIST_CHUNK)}"))


def tree_mem(extra_mib: int = 1024) -> str:
    """`-M` for an entry run in this process that takes `-M` over its whole process tree (`tree_mem.Budget`): this
    process's resident bytes now, plus `extra_mib`. The budget counts this process's own pages on purpose (`base`: `-M`
    sizes the box), and under xdist this process is a worker that has run other tests already, so a fixed `-M` left
    DuckDB a share that depended on the worker's history (`interval-store add -M 1GB` refused, `TooSmall`, in a worker
    at 593 MiB: 2026-12-07). Read when the entry is invoked, never at import."""
    from disky_cloud.tree_mem import own_bytes

    return f"{(own_bytes() >> 20) + extra_mib}MiB"


@pytest.fixture
def d1_db() -> sqlite3.Connection:
    return replay([schema_file().read_text()])


@pytest.fixture(autouse=True)
def _deployment_env(monkeypatch):
    monkeypatch.setenv("DATA_BUCKET", "my-data")
    monkeypatch.setenv("SITE_URL", "https://site.example.org")
    monkeypatch.setenv("DISKY_LABELS", "app=disky,deployment=test")
    monkeypatch.setenv("BATCH_REGION", "my-region")
    # Deployment config the generic code requires (no defaults): unset unless a test sets it.
    for v in ("LAYER2_PREFIX", "STATIC_NAMES_PROFILE", "STATIC_NAMES_GEN", "SCAN_RUN_ID", "SCAN_ID", "BATCH_CROSS_REGION", "LISTING_REGIONS",
              "DISKY_JOB_BACKEND"):
        monkeypatch.delenv(v, raising=False)
    # the cw digest's scan triggers come from the site (`/api/scan-runs`): none recorded, unless a test says otherwise
    from disky_cloud import digest_quota

    monkeypatch.setattr(digest_quota, "site_triggers", lambda cfg: {})
    # …and its live settings (`/api/digest-settings`): none, so the config file's stand
    from disky_cloud import digest

    monkeypatch.setattr(digest, "live_settings", lambda cfg: None)
    # …and its thread rows (`/api/digest-threads`, an admin's switch): none, so each thread keeps its live variant
    from disky_cloud import digest_switch

    monkeypatch.setattr(digest_switch, "thread_row", lambda cfg, channel, month: None)


def fake_site_render(cfg, rows: dict, month, plot_url=None, prev_url=None, next_url=None) -> dict:
    """A stand-in for the site's OP render (`POST /api/digest-op`; the site's renderer has its own goldens,
    `site/src/digest/parity.test.ts`): a line naming what it was asked to render, the previous / next thread and plot
    lines as the OP carries them, and a plot request naming the same."""
    from disky_cloud.digest import month_links

    last = rows["rows"][-1]
    upto = last.get("scan") or last["date"]
    lines = [f"<site OP: {cfg.template} {month:%Y-%m}, {len(rows['rows'])} scans to {upto}, params {cfg.params or '-'}>"]
    if links := month_links(month, prev_url, next_url):
        lines += ["", links]
    if plot_url is not None:
        lines += ["", f"![{cfg.title} — {month:%B %Y}]({plot_url})"]
    return {"text": "\n".join(lines), "image": {"site_image": cfg.template, "month": f"{month:%Y-%m}", "to": upto}}


@pytest.fixture(autouse=True)
def _site_render(request, monkeypatch):
    """The OP is the site's to render: tests get `fake_site_render`, unless marked `real_site_render`."""
    if request.node.get_closest_marker("real_site_render"):
        return
    from disky_cloud import digest, digest_quota, digest_cost

    for m in (digest, digest_quota, digest_cost):
        monkeypatch.setattr(m, "site_render", fake_site_render)


@pytest.fixture
def fake_r2(monkeypatch, tmp_path) -> Path:
    """`r2://<bucket>/<key>` resolved by `disky.blobfs` exactly as in a
    deployment (scheme → endpoint from `DISK_TREE_R2_ENDPOINT_URL` → its
    s3fs filesystem), with that filesystem swapped for a local dir: object
    `<bucket>/<key>` lives at `<returned dir>/<bucket>/<key>`. No network."""
    from fsspec.implementations.dirfs import DirFileSystem
    from fsspec.implementations.local import LocalFileSystem

    from disky import blobfs

    root = tmp_path / "r2"
    root.mkdir()
    monkeypatch.setenv(blobfs.R2_ENDPOINT_VAR, "https://acct.r2.example")
    monkeypatch.setattr(blobfs, "_known", set())

    def fake_s3fs(endpoint_url: str, profile: str | None = None) -> DirFileSystem:
        assert endpoint_url == "https://acct.r2.example"
        return DirFileSystem(path=str(root), fs=LocalFileSystem(auto_mkdir=True))

    monkeypatch.setattr(blobfs, "_s3fs", fake_s3fs)
    return root


def thrds_fake(real: type):
    """A class decorator for a test's fake of a thrds client (`real`): every method the fake defines must exist on
    `real`, and every call to it must bind to `real`'s signature for that method, so a keyword thrds renames or drops
    fails the test instead of production (thrds 0.6.0's `files=` → `images=` passed CI against a fake that still took
    `files=`)."""
    import functools
    import inspect

    def wrap(fake: type) -> type:
        for name, fn in list(vars(fake).items()):
            if name.startswith("_") or not callable(fn):
                continue
            if not hasattr(real, name):
                raise TypeError(f"{fake.__name__}.{name}: {real.__name__} has no {name}")
            sig = inspect.signature(getattr(real, name))

            def checked(self, *args, __fn=fn, __sig=sig, __name=name, **kw):
                try:
                    __sig.bind(self, *args, **kw)
                except TypeError as e:
                    raise TypeError(f"{real.__name__}.{__name}{__sig}: {e}") from None
                return __fn(self, *args, **kw)

            setattr(fake, name, functools.wraps(fn)(checked))
        return fake

    return wrap

