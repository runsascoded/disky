"""Hugging Face plug-in for ``disk-tree bulk-list``: a namespace's storage as one listing.

``hf://<namespace>`` lists an org's (or user's) Storage Buckets and its model,
dataset and space repos into canonical layer-1 shards (``bucket`` = the
namespace), so the namespace aggregates and renders like any bucket.
``hf://<namespace>/<kind>`` narrows to one kind and
``hf://<namespace>/<kind>/<name>`` to one bucket or repo; the URI path is
exactly the listing prefix it covers.

**Path layout** (``name`` column, under ``bucket = <namespace>``)::

    buckets/<bucket>/<path>                    every file in a Storage Bucket
    models/<repo>/<path>                       the default branch's current tree
    datasets/<repo>/<path>                     (likewise; spaces/ too)
    <kind>/<repo>/@history/<ref>/<filename>    an LFS object the current tree no
                                               longer references, under the ref it was
                                               pushed to (`lfs_files` mode; + `/<oid>`
                                               when that ref pushed several versions)
    <kind>/<repo>/@history/@unlisted           the rest of the repo's billed bytes

**Totals match billing.** HF bills a repo's ``usedStorage``: every LFS/Xet
object it stores, across all refs and history, each once — plain git blobs
(READMEs, small JSON) count 0. So a repo's rows are its current tree (git
files at their real size but in their own class, ``git``; LFS files
deduplicated by oid: a second path pointing at an already-listed object
lists at size 0), plus old versions:

- ``lfs_files=True``: ``GET /api/<kind>/<id>/lfs-files`` lists every stored
  LFS object, unreferenced ones included, with its pushed-at time and the ref
  it was pushed to; those the current tree doesn't reference land under
  ``@history/<ref>/<filename>`` (a branch by its name, ``refs/heads/`` dropped;
  any other ref whole, e.g. ``refs/pr/3``; none: ``@no-ref``), so a repo that
  keeps a branch per checkpoint shows one folder per checkpoint. A ref that
  pushed several versions of one filename lists each as
  ``<filename>/<oid>``. The endpoint needs **write** access to the repo (a
  read token gets 403); ``HF_LFS_TOKEN``, when set, is used for it alone.
- Always: whatever ``usedStorage`` still exceeds the listed LFS bytes by
  (other branches, PR refs, old versions without ``lfs_files``) is one
  ``@history/@unlisted`` row, so the repo's LFS rows sum to ``usedStorage``
  exactly. A listing that *exceeds* it (``usedStorage`` is recomputed
  asynchronously after a push) only warns.

A bucket's rows sum to its ``size`` (the tree is flat and versionless); a
mismatch warns.

**Lost access.** The Hub's lists answer 200 with whatever the token may see: an
invalid or unscoped token gets the public ones, and a member without the 2FA
the org requires still gets the private repos' names but not its private
buckets. With ``last`` (``-l``), each bucket or repo the last listing had that
the lists now omit is asked for by name before anything is listed
(:func:`check_omitted`), so lost access fails the listing and a deletion doesn't.

**Columns.** ``created`` is a repo file's last-commit date
(``expand=true`` with explicit 100-entry pages, rather than the 50-entry
default; ``commit_dates=False`` uses the repo's ``lastModified`` instead,
at 1000 entries per tree page), an old version's
``pushedAt``, the residual's repo ``lastModified`` (an upper bound on its
bytes' age), and a bucket file's ``uploadedAt`` (falling back to its
``mtime``). ``storage_class_id`` is the billing class, per
:data:`~disk_tree.listing.HF_CLASS_IDS`: public 1, private 5, unbilled git
files 6 — so every non-6 byte is a billed byte. ``generation`` is NULL;
``version`` is the object's content id, so a rewrite is told by more than
its size (specs/done/change-metrics.md §10): a repo file's LFS ``oid`` (SHA-256),
else its ``xetHash``, else (a plain git file) the tree entry's git blob
``oid``; a bucket file's ``xetHash``; an old version's LFS oid. The
``@unlisted`` residual has none.

**Rate limits.** The Hub answers with ``RateLimit: "api";r=<left>;t=<secs>``;
the quota depends on the authenticated account's plan. The client follows
the returned remaining count and reset time, keeps ``concurrency`` requests
in flight (≈8 drew 429s), stops issuing
while the window is nearly spent until it resets, and retries 429 / 5xx
honoring ``Retry-After``, and a reset / dropped / timed-out connection like a
5xx. A 1000-request / 300 s quota bounds throughput at ~3.3 req/s.

Auth: ``HF_TOKEN`` (a read token sees private repos and buckets; none lists
public ones only); ``HF_LFS_TOKEN`` (optional) for ``lfs-files`` only. ``HF_ENDPOINT`` overrides ``https://huggingface.co``.
No request writes to the Hub.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional
from urllib.parse import quote, urlencode

from disk_tree.listing import HF_CLASS_IDS


def err(*args) -> None:
    print(*args, file=sys.stderr)  # resolved per call, so capture (pytest `capsys`) sees it


DEFAULT_ENDPOINT = "https://huggingface.co"
REPO_KINDS = ("models", "datasets", "spaces")
KINDS = ("buckets", *REPO_KINDS)
HISTORY_DIR = "@history"
UNLISTED = "@unlisted"
# Hub OpenAPI: bucket tree pages default to 1000, with a maximum of 5000. Repos have separate limits.
BUCKET_PAGE_SIZE = 5000
# Expanded repo trees accept 100 entries: live checks preserve all file dates; 101 is refused.
EXPANDED_REPO_PAGE_SIZE = 100


# --- URIs --------------------------------------------------------------------

@dataclass(frozen=True)
class HfTarget:
    """What an ``hf://`` URI covers: a namespace, optionally one kind, optionally one name."""
    namespace: str
    kind: Optional[str] = None
    name: Optional[str] = None

    @property
    def prefix(self) -> str:
        """The listing prefix the target covers (``''`` for a whole namespace)."""
        return "".join(f"{p}/" for p in (self.kind, self.name) if p)


def parse_hf_uri(uri: str) -> HfTarget:
    """``hf://<ns>[/<kind>[/<name>]]`` → :class:`HfTarget` (case preserved)."""
    if not uri.startswith("hf://"):
        raise ValueError(f"not an hf:// URI: {uri!r}")
    parts = [p for p in uri[len("hf://"):].split("/") if p]
    if not parts or len(parts) > 3:
        raise ValueError(f"expected hf://<namespace>[/<kind>[/<name>]]; got {uri!r}")
    namespace, *rest = parts
    kind = rest[0] if rest else None
    if kind is not None and kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r} in {uri!r}; expected one of {', '.join(KINDS)}")
    return HfTarget(namespace, kind, rest[1] if len(rest) > 1 else None)


# --- HTTP --------------------------------------------------------------------

@dataclass
class Response:
    status: int
    headers: "dict[str, str]"  # lower-cased names
    body: bytes


Transport = Callable[[str, "dict[str, str]"], Response]


def urllib_transport(url: str, headers: "dict[str, str]") -> Response:
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return Response(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
    except urllib.error.HTTPError as e:
        return Response(e.code, {k.lower(): v for k, v in e.headers.items()}, e.read())


_LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?')
_RATELIMIT = re.compile(r"\br=(\d+)\b.*?\bt=(\d+)\b")


class HfError(RuntimeError):
    def __init__(self, status: int, url: str, body: bytes):
        self.status = status
        super().__init__(f"HTTP {status} for {url}: {body[:300].decode(errors='replace')}")


class LostAccess(RuntimeError):
    """The token no longer sees buckets / repos the last listing had: what it lists now would read as a drop."""


@dataclass
class HfClient:
    """Rate-limited, paginating GET-only client for the Hub API.

    ``transport``, ``sleep`` and ``clock`` are injectable so tests replay
    recorded responses without a network or real waits.
    """
    token: Optional[str] = None
    lfs_token: Optional[str] = None  # `lfs-files`' (write-scoped) token, when it isn't `token`
    endpoint: str = DEFAULT_ENDPOINT
    concurrency: int = 4
    max_retries: int = 8
    # Stop issuing once the window has this few requests left; in-flight
    # requests (≤ concurrency) still land inside it.
    reserve: Optional[int] = None
    transport: Transport = urllib_transport
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    requests: int = 0
    waited: float = 0.0
    _slots: threading.Semaphore = field(init=False, repr=False)
    _lock: threading.Lock = field(init=False, repr=False)
    _resume_at: float = field(init=False, default=0.0, repr=False)

    def __post_init__(self):
        self._slots = threading.Semaphore(self.concurrency)
        self._lock = threading.Lock()
        if self.reserve is None:
            self.reserve = self.concurrency

    def _url(self, path_or_url: str, params: "Optional[list[tuple[str, str]]]" = None) -> str:
        url = path_or_url if "://" in path_or_url else f"{self.endpoint}{path_or_url}"
        return f"{url}?{urlencode(params)}" if params else url

    def _pause(self, seconds: float) -> None:
        """Hold every thread's next request for ``seconds`` (window spent / 429)."""
        with self._lock:
            self._resume_at = max(self._resume_at, self.clock() + seconds)

    def _wait_turn(self) -> None:
        while True:
            with self._lock:
                delay = self._resume_at - self.clock()
            if delay <= 0:
                return
            self.waited += delay
            self.sleep(delay)

    def get(self, url: str, token: Optional[str] = None) -> Response:
        token = token or self.token
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        for attempt in range(self.max_retries + 1):
            self._wait_turn()
            try:
                with self._slots:
                    r = self.transport(url, headers)
            except (OSError, http.client.HTTPException) as e:
                # A reset, dropped or timed-out connection (`URLError`, `RemoteDisconnected`, `TimeoutError`,
                # `IncompleteRead`): no status to read, retried like a 5xx.
                with self._lock:
                    self.requests += 1
                if attempt == self.max_retries:
                    raise
                delay = float(min(2 ** attempt, 60))
                err(f"hf: {e} on {url}; retrying in {delay:g}s ({attempt + 1}/{self.max_retries})")
                self._pause(delay)
                continue
            with self._lock:
                self.requests += 1
            m = _RATELIMIT.search(r.headers.get("ratelimit", ""))
            if m and int(m.group(1)) <= (self.concurrency if self.reserve is None else self.reserve):
                self._pause(int(m.group(2)) + 1)
            if r.status == 429 or r.status >= 500:
                if attempt == self.max_retries:
                    break
                retry_after = r.headers.get("retry-after")
                if retry_after is not None and retry_after.isdigit():
                    delay = float(retry_after)
                elif m and r.status == 429:
                    delay = float(int(m.group(2)) + 1)
                else:
                    delay = float(min(2 ** attempt, 60))
                err(f"hf: HTTP {r.status} on {url}; retrying in {delay:g}s ({attempt + 1}/{self.max_retries})")
                self._pause(delay)
                continue
            break
        if r.status != 200:
            raise HfError(r.status, url, r.body)
        return r

    def get_json(self, path: str, params: "Optional[list[tuple[str, str]]]" = None):
        return json.loads(self.get(self._url(path, params)).body)

    def paginate(
        self,
        path: str,
        params: "Optional[list[tuple[str, str]]]" = None,
        token: Optional[str] = None,
    ) -> Iterator[dict]:
        """Every item of a ``Link: <…>; rel="next"``-paginated JSON array."""
        url: Optional[str] = self._url(path, params)
        while url is not None:
            r = self.get(url, token)
            yield from json.loads(r.body)
            m = _LINK_NEXT.search(r.headers.get("link", ""))
            url = m.group(1) if m else None


# --- listing -----------------------------------------------------------------

_SHA256 = re.compile(r"[0-9a-f]{64}")


def _lfs_sha256(o: dict) -> str:
    """An ``lfs-files`` item's SHA-256 (the tree's ``lfs.oid``). The item carries
    both ``fileOid`` and ``oid`` and huggingface_hub's docs leave which one is
    the SHA-256 ambiguous, so take whichever has its shape."""
    for k in ("fileOid", "oid"):
        v = o.get(k)
        if isinstance(v, str) and _SHA256.fullmatch(v):
            return v
    raise ValueError(f"lfs-files item without a SHA-256 oid: {o}")


NO_REF = "@no-ref"


def _ref_dir(ref: Optional[str]) -> str:
    """An ``lfs-files`` item's ref as its ``@history`` folder: a branch by its name, any other ref whole."""
    if not ref:
        return NO_REF
    return ref.removeprefix("refs/heads/")


def _row(path: str, size: int, created: Optional[str], cls: str, version: Optional[str]) -> tuple:
    """A listing row (`bulk.entries_to_frame`'s seven fields): no GCS generation, no CRC32C, ``version`` the content id."""
    return (path, size, created, cls, None, None, version)


def _visibility(private: Optional[bool]) -> str:
    return "private" if private else "public"


@dataclass
class UnitTotals:
    """One bucket's or repo's reconciliation: what the Hub bills vs what was listed."""
    unit: str             # e.g. `datasets/foo`
    expected: int         # bucket `size` / repo `usedStorage`
    listed: int           # listed bytes the expectation covers (bucket: all; repo: LFS)
    git_bytes: int = 0    # repo: current-tree non-LFS bytes (listed, not billed)
    residual: int = 0     # repo: the `@history/@unlisted` row's size
    history: int = 0      # repo: `@history/<filename>/<oid>` bytes (lfs_files mode)


def list_bucket(client: HfClient, namespace: str, name: str, private: Optional[bool], size: Optional[int]) -> "tuple[list, UnitTotals]":
    rows = []
    cls = _visibility(private)
    for e in client.paginate(f"/api/buckets/{namespace}/{quote(name)}/tree", [("recursive", "true"), ("limit", str(BUCKET_PAGE_SIZE))]):
        if e["type"] != "file":
            continue
        rows.append(_row(f"buckets/{name}/{e['path']}", int(e["size"]), e.get("uploadedAt") or e.get("mtime"), cls, e.get("xetHash")))
    listed = sum(r[1] for r in rows)
    totals = UnitTotals(f"buckets/{name}", expected=listed if size is None else int(size), listed=listed)
    if totals.expected != listed:
        err(f"WARN: hf bucket {namespace}/{name}: listed {listed:,} B, API size {totals.expected:,} B")
    return rows, totals


def list_repo(
    client: HfClient,
    kind: str,
    namespace: str,
    name: str,
    lfs_files: bool = False,
    commit_dates: bool = True,
) -> "tuple[list, UnitTotals]":
    repo_id = f"{namespace}/{name}"
    base = f"/api/{kind}/{namespace}/{quote(name)}"
    info = client.get_json(base, [
        ("expand[]", "usedStorage"), ("expand[]", "private"),
        ("expand[]", "lastModified"), ("expand[]", "sha"),
    ])
    cls = _visibility(info.get("private"))
    modified = info.get("lastModified")
    unit = f"{kind}/{name}"
    rows = []
    oids: "set[str]" = set()
    lfs_bytes = git_bytes = 0
    if info.get("sha"):  # an empty repo has no commit to list
        params = [("recursive", "true")] + (
            [("expand", "true"), ("limit", str(EXPANDED_REPO_PAGE_SIZE))] if commit_dates else []
        )
        for e in client.paginate(f"{base}/tree/{info['sha']}", params):
            if e["type"] != "file":
                continue
            created = (e.get("lastCommit") or {}).get("date") or modified
            size = int(e["size"])
            oid = (e.get("lfs") or {}).get("oid") or e.get("xetHash")
            file_cls = cls
            if oid is None:
                git_bytes += size
                file_cls = "git"
            elif oid in oids:
                size = 0  # stored (and billed) once; the first path listed carries it
            else:
                oids.add(oid)
                lfs_bytes += size
            rows.append(_row(f"{unit}/{e['path']}", size, created, file_cls, oid or e.get("oid")))
    history = 0
    if lfs_files:
        try:
            objects = list(client.paginate(f"{base}/lfs-files", token=client.lfs_token))
        except HfError as e:
            if e.status == 403:
                raise HfError(403, f"{base}/lfs-files (needs a token with write access to {repo_id})", b"") from e
            raise
        old = []
        for o in objects:
            oid = _lfs_sha256(o)
            if oid in oids:
                continue
            oids.add(oid)
            history += int(o["size"])
            filename = (o.get("filename") or "").strip("/") or "?"
            old.append((f"{unit}/{HISTORY_DIR}/{_ref_dir(o.get('ref'))}/{filename}", oid, int(o["size"]), o.get("pushedAt")))
        versions = Counter(path for path, *_ in old)
        for path, oid, size, pushed in old:
            rows.append(_row(f"{path}/{oid}" if versions[path] > 1 else path, size, pushed, cls, oid))
    used = int(info.get("usedStorage") or 0)
    residual = used - lfs_bytes - history
    if residual > 0:
        rows.append(_row(f"{unit}/{HISTORY_DIR}/{UNLISTED}", residual, modified, cls, None))
    elif residual < 0:
        err(f"WARN: hf {kind[:-1]} {repo_id}: listed {lfs_bytes + history:,} LFS B > usedStorage {used:,} B")
    totals = UnitTotals(unit, expected=used, listed=lfs_bytes + history, git_bytes=git_bytes, residual=max(residual, 0), history=history)
    return rows, totals


@dataclass(frozen=True)
class Unit:
    kind: str
    name: str
    private: Optional[bool] = None
    size: Optional[int] = None  # buckets: the API's total


def enumerate_units(client: HfClient, target: HfTarget) -> "list[Unit]":
    """Every bucket / repo the target covers that the token may see, sorted by (kind, name)."""
    ns = target.namespace
    kinds = [target.kind] if target.kind else list(KINDS)
    units = []
    for kind in kinds:
        if kind == "buckets":
            if target.name:
                b = client.get_json(f"/api/buckets/{ns}/{quote(target.name)}")
                units.append(Unit(kind, target.name, b.get("private"), b.get("size")))
                continue
            for b in client.paginate(f"/api/buckets/{ns}"):
                units.append(Unit(kind, b["id"].split("/", 1)[1], b.get("private"), b.get("size")))
        elif target.name:
            units.append(Unit(kind, target.name))
        else:
            for r in client.paginate(f"/api/{kind}", [("author", ns), ("limit", "1000")]):
                units.append(Unit(kind, r["id"].split("/", 1)[1], r.get("private")))
    return sorted(units, key=lambda u: (u.kind, u.name))


def listed_units(listing: str) -> "dict[str, bool]":
    """The buckets / repos (``<kind>/<name>``) with files in a completed listing, each with whether it was private."""
    import fsspec
    import pyarrow.parquet as pq

    from disk_tree.find.bulk import SUCCESS_MARKER

    fs, root = fsspec.core.url_to_fs(listing)
    if not fs.exists(f"{root}/{SUCCESS_MARKER}"):
        raise ValueError(f"{listing}: not a completed listing (no {SUCCESS_MARKER})")
    units: "dict[str, bool]" = {}
    for path in sorted(fs.glob(f"{root}/*.parquet")):
        with fs.open(path) as f:
            for batch in pq.ParquetFile(f).iter_batches(columns=["name", "storage_class_id"]):
                for name, cls in zip(*(c.to_pylist() for c in batch.columns)):
                    unit = "/".join(name.split("/", 2)[:2])
                    units[unit] = units.get(unit, False) or cls == HF_CLASS_IDS["private"]
    return units


def _some(names: "list[str]", n: int = 5) -> str:
    return ", ".join(names[:n]) + (", …" if len(names) > n else "")


def _count(n: int) -> str:
    return f"{n:,} bucket/repo" if n == 1 else f"{n:,} buckets/repos"


def check_omitted(client: HfClient, target: HfTarget, units: "list[Unit]", last: "dict[str, bool]", threads: int = 4) -> "list[Unit]":
    """``units``, once each bucket / repo of the ``last`` listing (:func:`listed_units`) that they omit is accounted for.

    The Hub's lists answer 200 with what the token may see, so lost access looks like a deletion. Each omitted unit is
    asked for by name: 401 / 403 is lost access (:class:`LostAccess`); 404 is a deletion, or a private unit the token may
    not see, so for one that was private it counts as a deletion only while the token still lists something private;
    another name's answer is a rename; and one still there is added to the units. Any other error raises."""
    ns = target.namespace
    have = {f"{u.kind}/{u.name}" for u in units}
    omitted = sorted(u for u in last if u not in have and f"{u}/".startswith(target.prefix))

    def ask(unit: str) -> "dict | HfError":
        kind, name = unit.split("/", 1)
        try:
            return client.get_json(f"/api/{kind}/{ns}/{quote(name)}")
        except HfError as e:
            if e.status not in (401, 403, 404):
                raise
            return e

    with ThreadPoolExecutor(max(threads, 1)) as ex:
        answers = dict(zip(omitted, ex.map(ask, omitted)))
    sees_private = any(u.private for u in units)
    refused = [u for u, a in answers.items() if isinstance(a, HfError) and a.status != 404]
    absent = [u for u, a in answers.items() if isinstance(a, HfError) and a.status == 404]
    hidden = [] if sees_private else [u for u in absent if last[u]]
    omits = f"the Hub's list of {ns} omits {_count(len(omitted))} the last listing had, and"
    if refused:
        raise LostAccess(f"{omits} refuses {len(refused):,} of them to this token: {_some(refused)} ({answers[refused[0]]})")
    if hidden:
        raise LostAccess(
            f"{omits} answers 404 for {len(hidden):,} private one{'' if len(hidden) == 1 else 's'} of them while showing this token "
            f"nothing private, which a deletion and a token without access to {ns} look alike in: {_some(hidden)}. "
            "If they were deleted, list once without `-l`"
        )
    there = {u: a for u, a in answers.items() if not isinstance(a, HfError)}
    still = [u for u, a in there.items() if a["id"].lower() == f"{ns}/{u.split('/', 1)[1]}".lower()]
    renamed = [u for u in there if u not in still]
    if still:
        err(f"WARN: hf: the Hub's list omits {_count(len(still))} it still has (listed all the same): {_some(still)}")
    if renamed:
        err(f"hf: {_count(len(renamed))} renamed since the last listing: {_some(renamed)}")
    if absent:
        err(f"hf: {_count(len(absent))} deleted since the last listing: {_some(absent)}")
    added = [Unit(kind, name, there[u].get("private"), there[u].get("size")) for u in still for kind, name in [u.split("/", 1)]]
    return sorted([*units, *added], key=lambda u: (u.kind, u.name))


def list_hf(
    client: HfClient,
    target: HfTarget,
    lfs_files: bool = False,
    commit_dates: bool = True,
    threads: int = 4,
    progress_s: float = 60,
    last: "Optional[dict[str, bool]]" = None,
) -> "Iterator[tuple[list, UnitTotals]]":
    """``(rows, totals)`` per bucket / repo, units fetched ``threads`` at a time
    (the client still bounds requests in flight), yielded in (kind, name) order.
    A progress line at most every ``progress_s`` seconds: a rate-bound listing
    otherwise says nothing for its whole run. ``last``: the last listing's units,
    none of which may go missing unexplained (:func:`check_omitted`)."""
    units = enumerate_units(client, target)
    if last is not None:
        units = check_omitted(client, target, units, last, threads)
    err(f"hf://{target.namespace}/{target.prefix}: {len(units)} buckets/repos")
    lock = threading.Lock()
    done, logged = 0, time.monotonic()

    def listed(u: Unit):
        if u.kind == "buckets":
            return list_bucket(client, target.namespace, u.name, u.private, u.size)
        return list_repo(client, u.kind, target.namespace, u.name, lfs_files=lfs_files, commit_dates=commit_dates)

    def one(u: Unit):
        nonlocal done, logged
        res = listed(u)
        with lock:
            done += 1
            now = time.monotonic()
            if done < len(units) and now - logged >= progress_s:
                err(f"hf: {done}/{len(units)} buckets/repos, {client.requests:,} requests, waited {client.waited:.0f}s")
                logged = now
        return res

    with ThreadPoolExecutor(max(threads, 1)) as ex:
        yield from ex.map(one, units)


def list_hf_to_parquet(
    uri: str,
    out_dir: str,
    threads: int = 4,
    exists: str = "error",
    lfs_files: bool = False,
    commit_dates: bool = True,
    client: Optional[HfClient] = None,
    last: Optional[str] = None,
) -> int:
    """List ``hf://…`` into canonical listing shards + ``_SUCCESS.json`` at ``out_dir``.

    The marker carries the reconciliation totals (``expected`` = Σ bucket
    ``size`` + Σ repo ``usedStorage``, i.e. the billing page's total) and the
    request count. ``last``: the last completed listing's dir; a bucket or repo
    it had that the token no longer sees fails this one (:func:`check_omitted`).
    Returns the object count.
    """
    import fsspec

    from disk_tree.find.bulk import (
        ROWS_PER_SHARD, SUCCESS_MARKER, _write_shard, entries_to_frame, resolve_existing, utc_now,
    )

    target = parse_hf_uri(uri)
    last_units = None if last is None else listed_units(last)
    out_fs, out_root = fsspec.core.url_to_fs(out_dir)
    out_fs.makedirs(out_root, exist_ok=True)
    reused = resolve_existing(out_fs, out_root, exists)
    if reused is not None:
        return int(reused["objects"])
    if client is None:
        token = os.environ.get("HF_TOKEN")
        if not token:
            err("WARN: no HF_TOKEN; listing public buckets/repos only")
        client = HfClient(token=token, lfs_token=os.environ.get("HF_LFS_TOKEN") or None, endpoint=os.environ.get("HF_ENDPOINT", DEFAULT_ENDPOINT), concurrency=threads)
    started = utc_now()
    t0 = time.monotonic()

    bucket = target.namespace
    buffer: list = []
    n_shards = total = 0
    sums = {"expected": 0, "listed": 0, "git_bytes": 0, "residual": 0, "history": 0}
    over: "list[str]" = []

    def flush():
        nonlocal n_shards, buffer
        if buffer or n_shards == 0:
            _write_shard(out_dir, f"shard-{n_shards:04d}", entries_to_frame(bucket, buffer, HF_CLASS_IDS))
            n_shards += 1
            buffer = []

    for rows, t in list_hf(client, target, lfs_files=lfs_files, commit_dates=commit_dates, threads=threads, last=last_units):
        buffer.extend(rows)
        total += len(rows)
        for k in sums:
            sums[k] += getattr(t, k)
        if t.listed > t.expected:
            over.append(t.unit)
        if len(buffer) >= ROWS_PER_SHARD:
            flush()
    flush()
    elapsed = time.monotonic() - t0
    out_fs.pipe(
        f"{out_root}/{SUCCESS_MARKER}",
        json.dumps({
            "bucket": bucket, "prefix": target.prefix or None, "objects": total,
            "started": started, "finished": utc_now(),
            "hf": {**sums, "over": over, "requests": client.requests, "waited_s": round(client.waited, 1)},
        }).encode(),
    )
    err(
        f"hf://{bucket}/{target.prefix}: {total:,} objects, {sums['expected']:,} B billed"
        f" ({sums['listed']:,} listed LFS/bucket + {sums['residual']:,} @unlisted; +{sums['git_bytes']:,} git B)"
        f" in {client.requests:,} requests, {elapsed:.0f}s → {out_dir}"
    )
    return total
