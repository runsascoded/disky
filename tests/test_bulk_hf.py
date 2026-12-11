"""`bulk-list hf://` over recorded Hub API responses (`tests/fixtures/hf/open-athena.json`).

The fixture holds real `open-athena` responses (recorded 2026-10-14 with a
read token; no auth material in them), trimmed: each tree cut to a few
entries, `lastCommit` cut to its date, and the totals the trim invalidates
(`usedStorage`, a bucket's `size`/`totalFiles`) recomputed over what was
kept — plus BFCL-RL's real 2,140 B residual of old versions. biotasks' tree
is split over two pages (a synthetic cursor) to exercise `Link` pagination.
The `lfs-files` and 429 responses are synthetic: the read token gets 403
from `lfs-files`, and the run never hit a 429.
Expanded tree URLs request 100 entries after a live check of that supported limit; the response bodies remain trimmed.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
from pathlib import Path

import pandas as pd
import pytest
from click.testing import CliRunner

from disk_tree.find import bulk, bulk_hf
from disk_tree.find.bulk_hf import HfClient, HfError, HfTarget, LostAccess, Response, UnitTotals, parse_hf_uri
from disk_tree.listing import HF_CLASS_IDS

FIXTURE = Path(__file__).parent / "fixtures" / "hf" / "open-athena.json"
E = bulk_hf.DEFAULT_ENDPOINT
INFO = "?expand%5B%5D=usedStorage&expand%5B%5D=private&expand%5B%5D=lastModified&expand%5B%5D=sha"
BT = "buckets/biotasks/research/17-notebook2task/2026-10-08/033b3d722c19c8b821c4f1e6789c303591954b7ac384fe5b238d6fee60e42604"
EXP75 = "models/marinfold-exp75"
BFCL = "datasets/BFCL-RL-Campaign-Artifacts-2026.10.11"
CC = "datasets/Complex-Closure-RLVR-Snowball-67B-A2B-Artifacts"


class Replay:
    """A `Transport` serving recorded responses by URL path+query, logging each request."""

    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: "list[tuple[str, dict]]" = []

    def __call__(self, url: str, headers: dict) -> Response:
        self.calls.append((url, headers))
        r = self.responses[url[len(E):]]
        body = r["body"] if isinstance(r["body"], bytes) else json.dumps(r["body"]).encode()
        return Response(r["status"], r["headers"], body)


def client(extra: "dict | None" = None, **kw) -> "tuple[HfClient, Replay]":
    responses = json.loads(FIXTURE.read_text())
    responses.update(extra or {})
    replay = Replay(responses)
    return HfClient(token="t0k", transport=replay, sleep=lambda s: None, **kw), replay


def ok(body, headers=None) -> dict:
    return {"status": 200, "headers": headers or {}, "body": body}


# ---------- URIs ----------

@pytest.mark.parametrize("uri,target", [
    ("hf://open-athena", HfTarget("open-athena")),
    ("hf://Open-Athena/", HfTarget("Open-Athena")),
    ("hf://open-athena/datasets", HfTarget("open-athena", "datasets")),
    ("hf://open-athena/buckets/biotasks", HfTarget("open-athena", "buckets", "biotasks")),
])
def test_parse_hf_uri(uri, target):
    assert parse_hf_uri(uri) == target


def test_target_prefix():
    assert [HfTarget("ns").prefix, HfTarget("ns", "models").prefix, HfTarget("ns", "models", "m").prefix] == ["", "models/", "models/m/"]


@pytest.mark.parametrize("uri", ["hf://", "hf://ns/repos/x", "hf://ns/models/a/b", "gcs://ns"])
def test_parse_hf_uri_rejects(uri):
    with pytest.raises(ValueError):
        parse_hf_uri(uri)


# ---------- listing ----------

def row(path: str, size: int, created: str, cls: str, version: "str | None") -> tuple:
    """A listing row as `bulk_hf` yields it: no generation, no CRC32C, `version` the object's content id."""
    return (path, size, created, cls, None, None, version)


#: Each object's content id: a bucket file's `xetHash`, a repo file's LFS oid, a plain git file's blob oid.
EXPECTED_ROWS = [
    row(f"{BT}/seta-cytopathology/seed/kernel-metadata.json", 280, "2026-10-08T20:38:43.528Z", "public", "bde0a0a685640540b7e88379b526ca7ce269a7984f185c0c78251f610a97f372"),
    row(f"{BT}/bix-asxl1/seed/kernel-metadata.json", 292, "2026-10-08T20:38:45.463Z", "public", "f10b546859056171375dbe97245ab6bb5875c3576ea4def0fa18f55cc36afaf5"),
    row(f"{BT}/bix-asxl1/seed/datasets/data/manifest.json", 538, "2026-10-08T20:38:45.116Z", "public", "f69f734c4f73e5b29ae8ed19db99ec8e405ee11a7471430fca375c0931cf943e"),
    row(f"{BFCL}/artifacts.tar.gz", 86937622, "2026-10-11T11:49:28.000Z", "public", "674566f5f5afa137b202b345f8a2e8ac81be9447afcf272ff2b816a816ee941f"),
    row(f"{BFCL}/.gitattributes", 2562, "2026-10-11T11:49:28.000Z", "git", "d572684bba89cc2f55e73acad69b5f6175b9b0b0"),
    row(f"{BFCL}/@history/@unlisted", 2140, "2026-10-12T19:31:09.000Z", "public", None),
    row(f"{EXP75}/prot-exp75-cv1-1_5b-e8-lr1e-3-wd0p2-v1-bc3084/checkpoints/step-35679/d/05ae5b225d9a0a196757c8aa5f5ac078", 25169920, "2026-07-19T21:12:05.000Z", "public",
        "213759a988544fe12205d16e52865ad774da33701764dcb2d5a4506b87ae8ce9"),
    row(f"{EXP75}/.gitattributes", 3899, "2026-07-19T21:12:05.000Z", "git", "c283a04a926e65e671cbb3290f5d9a5763dfa0b4"),
    row("spaces/README/.gitattributes", 1519, "2026-09-02T14:46:52.000Z", "git", "a6344aac8c09253b3b630fb776ae94478aa0275b"),
    row("spaces/README/README.md", 541, "2026-09-02T14:48:43.000Z", "git", "b1deb9aa3761d1f8cdb9296b01e33a7134c15a3a"),
]
EXPECTED_TOTALS = [
    UnitTotals("buckets/biotasks", expected=1110, listed=1110),
    UnitTotals(BFCL, expected=86939762, listed=86937622, git_bytes=2562, residual=2140),
    UnitTotals(EXP75, expected=25169920, listed=25169920, git_bytes=3899),
    UnitTotals("spaces/README", expected=0, listed=0, git_bytes=2060),
]


def test_list_namespace():
    c, replay = client()
    units = list(bulk_hf.list_hf(c, HfTarget("open-athena"), threads=2))
    assert [r for rows, _ in units for r in rows] == EXPECTED_ROWS
    assert [t for _, t in units] == EXPECTED_TOTALS
    # 4 enumerations + bucket tree (2 pages) + 3 × (info + tree)
    assert c.requests == 12
    assert {h["Authorization"] for _, h in replay.calls} == {"Bearer t0k"}


def test_bucket_uses_maximum_page_size_and_follows_server_pagination():
    c, replay = client()
    rows, totals = bulk_hf.list_bucket(c, "open-athena", "biotasks", False, 1110)
    assert (rows, totals) == (EXPECTED_ROWS[:3], EXPECTED_TOTALS[0])
    assert replay.calls == [
        (f"{E}/api/buckets/open-athena/biotasks/tree?recursive=true&limit=5000", {"Authorization": "Bearer t0k"}),
        (f"{E}/api/buckets/open-athena/biotasks/tree?limit=2&recursive=true&cursor=p2", {"Authorization": "Bearer t0k"}),
    ]


def test_repo_uses_larger_expanded_pages_and_preserves_dates():
    recorded = json.loads(FIXTURE.read_text())
    base = f"/api/datasets/open-athena/{BFCL.split('/')[1]}"
    info = base + INFO
    tree = f"{base}/tree/{recorded[info]['body']['sha']}"
    first = tree + "?recursive=true&expand=true&limit=100"
    second = tree + "?recursive=true&expand=true&limit=100&cursor=p2"
    entries = recorded[first]["body"]
    c, replay = client({
        first: ok(entries[:1], {"link": f'<{E}{second}>; rel="next"'}),
        second: ok(entries[1:]),
    })
    rows, totals = bulk_hf.list_repo(c, "datasets", "open-athena", BFCL.split("/")[1])
    assert (rows, totals) == (EXPECTED_ROWS[3:6], EXPECTED_TOTALS[1])
    assert replay.calls == [
        (f"{E}{info}", {"Authorization": "Bearer t0k"}),
        (f"{E}{first}", {"Authorization": "Bearer t0k"}),
        (f"{E}{second}", {"Authorization": "Bearer t0k"}),
    ]


def test_list_namespace_logs_progress(capsys):
    # One line per finished unit (an interval of 0), the last excepted: its totals line follows from the caller.
    c, _ = client()
    list(bulk_hf.list_hf(c, HfTarget("open-athena"), threads=1, progress_s=0))
    assert capsys.readouterr().err.split("\n") == [
        "hf://open-athena/: 4 buckets/repos",
        "hf: 1/4 buckets/repos, 6 requests, waited 0s",
        "hf: 2/4 buckets/repos, 8 requests, waited 0s",
        "hf: 3/4 buckets/repos, 10 requests, waited 0s",
        "",
    ]


def test_list_one_kind():
    c, _ = client()
    units = list(bulk_hf.list_hf(c, HfTarget("open-athena", "spaces")))
    assert [r for rows, _ in units for r in rows] == EXPECTED_ROWS[-2:]
    assert c.requests == 3


def test_list_repo_dedupes_oids_without_commit_dates():
    """Two paths share one LFS object: billed once, so the second lists at 0 B (its content id the same: a flip of which
    path carries the bytes is no rewrite); `commit_dates=False` reads the un-expanded tree and dates by `lastModified`."""
    c, _ = client()
    rows, totals = bulk_hf.list_repo(c, "datasets", "open-athena", CC.split("/")[1], commit_dates=False)
    mod = "2026-10-13T14:31:23.000Z"
    assert rows == [
        row(f"{CC}/artifacts/data/closure-near-boundary-cases-v7/validation.jsonl", 11224478, mod, "public", LFS_CC),
        row(f"{CC}/artifacts/data/closure-value-controls-cases-v5/validation.jsonl", 0, mod, "public", LFS_CC),
        row(f"{CC}/.gitattributes", 8904, mod, "git", "f19e231cc16800345707687181adf6a8807d2769"),
    ]
    assert totals == UnitTotals(CC, expected=11224478, listed=11224478, git_bytes=8904)


LFS_CC = "cc9f5622847dbfef55df012c7e77bfabeee17f9434db8e17e7b06b13e8c6cd75"
OLD = "ab" * 32


def _lfs_files_fixture() -> dict:
    tree = json.loads(FIXTURE.read_text())[f"/api/{BFCL.replace('datasets/', 'datasets/open-athena/')}/tree/b5c35eae7ca3c1f6c1ea9f8d3e52b2ee45fe67c4?recursive=true&expand=true&limit=100"]["body"]
    [cur] = [e["lfs"]["oid"] for e in tree if "lfs" in e]
    return {f"/api/datasets/open-athena/{BFCL.split('/')[1]}/lfs-files": ok([
        {"fileOid": cur, "oid": "1" * 40, "filename": "artifacts.tar.gz", "pushedAt": "2026-10-11T11:49:28.000Z", "ref": "main", "size": 86937622},
        {"fileOid": OLD, "oid": "2" * 40, "filename": "artifacts.tar.gz", "pushedAt": "2026-10-11T09:00:00.000Z", "ref": "main", "size": 2140},
    ])}


def test_list_repo_lfs_files_attributes_history():
    c, _ = client(_lfs_files_fixture())
    rows, totals = bulk_hf.list_repo(c, "datasets", "open-athena", BFCL.split("/")[1], lfs_files=True)
    assert rows == EXPECTED_ROWS[3:5] + [
        row(f"{BFCL}/@history/main/artifacts.tar.gz", 2140, "2026-10-11T09:00:00.000Z", "public", OLD),
    ]
    assert totals == UnitTotals(BFCL, expected=86939762, listed=86939762, git_bytes=2562, history=2140)


def test_list_repo_lfs_files_by_ref():
    """Old versions land under the ref they were pushed to (a branch by its name, other refs whole, none `@no-ref`);
    a ref that pushed several versions of one filename lists each under `<filename>/<oid>`. `lfs_token`, when set,
    authorizes `lfs-files` alone."""
    fx = _lfs_files_fixture()
    [path] = fx
    [cur, _] = fx[path]["body"]
    sha = lambda c: c * 64
    fx[path] = ok([
        cur,
        {"fileOid": sha("3"), "filename": "w.bin", "pushedAt": "2026-10-01T00:00:00.000Z", "ref": "refs/heads/step-100", "size": 30},
        {"fileOid": sha("4"), "filename": "w.bin", "pushedAt": "2026-10-02T00:00:00.000Z", "ref": "refs/heads/backup/pre", "size": 40},
        {"fileOid": sha("5"), "filename": "w.bin", "pushedAt": "2026-10-03T00:00:00.000Z", "ref": "refs/heads/step-200", "size": 50},
        {"fileOid": sha("6"), "filename": "w.bin", "pushedAt": "2026-10-04T00:00:00.000Z", "ref": "refs/heads/step-200", "size": 60},
        {"fileOid": sha("7"), "filename": "w.bin", "pushedAt": "2026-10-05T00:00:00.000Z", "ref": "refs/pr/3", "size": 70},
        {"fileOid": sha("8"), "filename": "w.bin", "pushedAt": "2026-10-06T00:00:00.000Z", "size": 80},
        {"fileOid": sha("3"), "filename": "w.bin", "pushedAt": "2026-10-07T00:00:00.000Z", "ref": "refs/heads/step-300", "size": 30},
    ])
    c, replay = client(fx, lfs_token="w1")
    rows, totals = bulk_hf.list_repo(c, "datasets", "open-athena", BFCL.split("/")[1], lfs_files=True)
    h = f"{BFCL}/@history"
    assert rows == EXPECTED_ROWS[3:5] + [
        row(f"{h}/step-100/w.bin", 30, "2026-10-01T00:00:00.000Z", "public", sha("3")),
        row(f"{h}/backup/pre/w.bin", 40, "2026-10-02T00:00:00.000Z", "public", sha("4")),
        row(f"{h}/step-200/w.bin/{sha('5')}", 50, "2026-10-03T00:00:00.000Z", "public", sha("5")),
        row(f"{h}/step-200/w.bin/{sha('6')}", 60, "2026-10-04T00:00:00.000Z", "public", sha("6")),
        row(f"{h}/refs/pr/3/w.bin", 70, "2026-10-05T00:00:00.000Z", "public", sha("7")),
        row(f"{h}/@no-ref/w.bin", 80, "2026-10-06T00:00:00.000Z", "public", sha("8")),
        row(f"{h}/@unlisted", 1810, "2026-10-12T19:31:09.000Z", "public", None),
    ]
    assert totals.history == 330
    auth = {(u.split("?")[0].endswith("/lfs-files"), hd["Authorization"]) for u, hd in replay.calls}
    assert auth == {(False, "Bearer t0k"), (True, "Bearer w1")}


def test_list_repo_lfs_files_forbidden():
    path = f"/api/datasets/open-athena/{BFCL.split('/')[1]}/lfs-files"
    c, _ = client({path: {"status": 403, "headers": {}, "body": {"error": "You have read access but not the required permissions for this operation"}}})
    with pytest.raises(HfError) as e:
        bulk_hf.list_repo(c, "datasets", "open-athena", BFCL.split("/")[1], lfs_files=True)
    assert (e.value.status, str(e.value)) == (
        403, f"HTTP 403 for {path} (needs a token with write access to open-athena/{BFCL.split('/')[1]}): ",
    )


def test_listing_over_used_storage_warns_without_residual(capsys):
    info_path = f"/api/models/open-athena/marinfold-exp75{INFO}"
    info = json.loads(FIXTURE.read_text())[info_path]["body"]
    c, _ = client({info_path: ok({**info, "usedStorage": 100})})
    rows, totals = bulk_hf.list_repo(c, "models", "open-athena", "marinfold-exp75")
    assert rows == EXPECTED_ROWS[6:8]
    assert totals == UnitTotals(EXP75, expected=100, listed=25169920, git_bytes=3899)
    assert capsys.readouterr().err == "WARN: hf model open-athena/marinfold-exp75: listed 25,169,920 LFS B > usedStorage 100 B\n"


# ---------- rate limiting ----------

class Clock:
    def __init__(self):
        self.t = 0.0
        self.sleeps: "list[float]" = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def test_429_honors_retry_after():
    seq = [
        Response(429, {"retry-after": "7"}, b"rate limited"),
        Response(200, {}, b'[{"id": "ns/m"}]'),
    ]
    clock = Clock()
    c = HfClient(transport=lambda url, h: seq.pop(0), sleep=clock.sleep, clock=clock)
    assert c.get_json("/api/models") == [{"id": "ns/m"}]
    assert (clock.sleeps, c.requests) == ([7.0], 2)


def test_spent_window_pauses_until_reset():
    """`RateLimit: r ≤ reserve` holds the next request until the window resets (`t` + 1 s)."""
    seq = [
        Response(200, {"ratelimit": '"api";r=2;t=40'}, b"[1]"),
        Response(200, {"ratelimit": '"api";r=999;t=300'}, b"[2]"),
        Response(200, {"ratelimit": '"api";r=998;t=299'}, b"[3]"),
    ]
    clock = Clock()
    c = HfClient(concurrency=3, transport=lambda url, h: seq.pop(0), sleep=clock.sleep, clock=clock)
    assert [c.get_json("/a"), c.get_json("/b"), c.get_json("/c")] == [[1], [2], [3]]
    assert clock.sleeps == [41.0]


def test_5xx_backs_off_then_raises():
    clock = Clock()
    c = HfClient(max_retries=3, transport=lambda url, h: Response(502, {}, b"bad gateway"), sleep=clock.sleep, clock=clock)
    with pytest.raises(HfError) as e:
        c.get_json("/x")
    assert (str(e.value), clock.sleeps, c.requests) == (f"HTTP 502 for {E}/x: bad gateway", [1.0, 2.0, 4.0], 4)


def test_connection_errors_back_off_and_retry(capsys):
    """A reset / dropped / timed-out connection (raised by the transport, no status) is retried like a 5xx: hf's first
    Nextflow scan (2026-10-17T0247) died on one `Connection reset by peer` seven minutes into the listing."""
    seq: list = [
        urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")),
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        TimeoutError("The read operation timed out"),
        Response(200, {}, b'[{"id": "ns/m"}]'),
    ]

    def transport(url, h):
        r = seq.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r

    clock = Clock()
    c = HfClient(transport=transport, sleep=clock.sleep, clock=clock)
    assert c.get_json("/api/models") == [{"id": "ns/m"}]
    assert (clock.sleeps, c.requests) == ([1.0, 2.0, 4.0], 4)
    assert capsys.readouterr().err.splitlines() == [
        f"hf: <urlopen error [Errno 104] Connection reset by peer> on {E}/api/models; retrying in 1s (1/8)",
        f"hf: Remote end closed connection without response on {E}/api/models; retrying in 2s (2/8)",
        f"hf: The read operation timed out on {E}/api/models; retrying in 4s (3/8)",
    ]


def test_connection_errors_raise_after_the_retries():
    def transport(url, h):
        raise urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))

    clock = Clock()
    c = HfClient(max_retries=2, transport=transport, sleep=clock.sleep, clock=clock)
    with pytest.raises(urllib.error.URLError):
        c.get_json("/x")
    assert (clock.sleeps, c.requests) == ([1.0, 2.0], 3)


# ---------- what the last listing had and the Hub's list now omits ----------

TWO_FACTOR = {"error": "You need to enable two-factor authentication to access resources of open-athena."}
NOT_FOUND = {"error": "Repository not found"}
BUCKET = "/api/buckets/open-athena/closed"


def refuse(status: int, body: dict) -> dict:
    return {"status": status, "headers": {}, "body": body}


def last_listing(tmp_path: Path, *units: "tuple[str, str]") -> str:
    """A completed earlier listing with one file per `(unit, class)`, beside what the fixture's Hub still lists."""
    out = tmp_path / "last"
    rows = [*EXPECTED_ROWS, *(row(f"{u}/f.bin", 80, "2026-10-01T00:00:00.000Z", cls, "v") for u, cls in units)]
    bulk._write_shard(str(out), "shard-0000", bulk.entries_to_frame("open-athena", rows, HF_CLASS_IDS))
    (out / "_SUCCESS.json").write_text("{}")
    return str(out)


def relist(tmp_path: Path, extra: dict, *units: "tuple[str, str]", uri: str = "hf://open-athena", **kw) -> "tuple[list[str] | str, Replay]":
    """List again after `last_listing(*units)`: the units listed, or the error that stopped it (with no listing left)."""
    c, replay = client(extra, **kw)
    out = tmp_path / "now"
    try:
        bulk_hf.list_hf_to_parquet(uri, str(out), threads=1, client=c, last=last_listing(tmp_path, *units))
    except (LostAccess, HfError) as e:
        assert list(out.iterdir()) == []
        return f"{type(e).__name__}: {e}", replay
    return sorted({"/".join(n.split("/")[:2]) for n in pd.read_parquet(out / "shard-0000.parquet")["name"]}), replay


UNITS = ["buckets/biotasks", BFCL, EXP75, "spaces/README"]
PRIVATE_MODEL = {"/api/models?author=open-athena&limit=1000": ok([{"id": "open-athena/marinfold-exp75", "private": True}])}


@pytest.mark.parametrize("status, body", [(403, TWO_FACTOR), (401, {"error": "Invalid username or password."})])
def test_an_omitted_bucket_the_hub_refuses_fails_the_listing(tmp_path: Path, status: int, body: dict):
    """As the Hub answers: where the org requires 2FA and the token's user has none, the bucket list is a 200 without the
    private buckets, each a 403 by name; an invalid token gets the public list, and 401 by name."""
    got, replay = relist(tmp_path, {BUCKET: refuse(status, body)}, ("buckets/closed", "private"))
    assert got == (
        "LostAccess: the Hub's list of open-athena omits 1 bucket/repo the last listing had, and refuses 1 of them to this token: "
        f"buckets/closed (HTTP {status} for {E}{BUCKET}: {json.dumps(body)})"
    )
    assert [u[len(E):] for u, _ in replay.calls] == [
        "/api/buckets/open-athena", *(f"/api/{k}?author=open-athena&limit=1000" for k in ("models", "datasets", "spaces")), BUCKET,
    ]


def test_a_refusal_names_the_first_few(tmp_path: Path):
    names = [f"private-{i}" for i in range(7)]
    got, _ = relist(tmp_path, {
        f"/api/datasets/open-athena/{n}": refuse(403, TWO_FACTOR) for n in names
    } | {BUCKET: refuse(404, NOT_FOUND)}, ("buckets/closed", "public"), *((f"datasets/{n}", "private") for n in names))
    assert got == (
        "LostAccess: the Hub's list of open-athena omits 8 buckets/repos the last listing had, and refuses 7 of them to this token: "
        "datasets/private-0, datasets/private-1, datasets/private-2, datasets/private-3, datasets/private-4, … "
        f"(HTTP 403 for {E}/api/datasets/open-athena/private-0: {json.dumps(TWO_FACTOR)})"
    )


@pytest.mark.parametrize("extra, cls", [(PRIVATE_MODEL, "private"), ({}, "public"), ({}, "git")])
def test_a_deleted_bucket_is_logged_and_the_listing_goes_on(tmp_path: Path, capsys, extra: dict, cls: str):
    """404 is a deletion when the unit was public, or when this token still sees something private in the namespace."""
    got, _ = relist(tmp_path, {**extra, BUCKET: refuse(404, NOT_FOUND)}, ("buckets/closed", cls))
    assert got == UNITS
    assert capsys.readouterr().err.splitlines()[0] == "hf: 1 bucket/repo deleted since the last listing: buckets/closed"


def test_a_404_for_private_units_fails_when_the_token_sees_nothing_private(tmp_path: Path):
    """A valid token outside the namespace's scope gets 404 for its private repos, exactly as for a deleted one."""
    got, _ = relist(tmp_path, {BUCKET: refuse(404, NOT_FOUND)}, ("buckets/closed", "private"))
    assert got == (
        "LostAccess: the Hub's list of open-athena omits 1 bucket/repo the last listing had, and answers 404 for 1 private one of them "
        "while showing this token nothing private, which a deletion and a token without access to open-athena look alike in: "
        "buckets/closed. If they were deleted, list once without `-l`"
    )


def test_a_renamed_unit_is_logged_and_an_omitted_one_still_there_is_listed(tmp_path: Path, capsys):
    got, _ = relist(tmp_path, {
        "/api/models/open-athena/old-name": ok({"id": "open-athena/marinfold-exp75", "private": False}),   # (the redirect's answer)
        BUCKET: ok({"id": "open-athena/closed", "private": True, "size": 7}),
        f"{BUCKET}/tree?recursive=true&limit=5000": ok([{"type": "file", "path": "x.bin", "size": 7, "uploadedAt": "2026-10-01T00:00:00.000Z", "xetHash": "h"}]),
    }, ("models/old-name", "public"), ("buckets/closed", "private"))
    assert got == ["buckets/biotasks", "buckets/closed", BFCL, EXP75, "spaces/README"]
    assert capsys.readouterr().err.splitlines()[:2] == [
        "WARN: hf: the Hub's list omits 1 bucket/repo it still has (listed all the same): buckets/closed",
        "hf: 1 bucket/repo renamed since the last listing: models/old-name",
    ]


def test_another_error_is_retried_then_fails(tmp_path: Path):
    got, replay = relist(tmp_path, {BUCKET: refuse(502, {"error": "bad gateway"})}, ("buckets/closed", "private"), max_retries=2)
    assert got == f'HfError: HTTP 502 for {E}{BUCKET}: {{"error": "bad gateway"}}'
    assert [u for u, _ in replay.calls].count(f"{E}{BUCKET}") == 3


def test_only_the_targets_own_units_are_asked_for(tmp_path: Path):
    """A listing narrowed to a kind or a name omits the rest of the namespace on purpose."""
    got, replay = relist(tmp_path, {}, ("buckets/closed", "private"), uri="hf://open-athena/models")
    assert got == [EXP75]
    assert BUCKET not in {u[len(E):] for u, _ in replay.calls}


def test_the_last_listing_must_be_complete(tmp_path: Path):
    last = last_listing(tmp_path)
    (tmp_path / "last/_SUCCESS.json").unlink()
    c, replay = client()
    with pytest.raises(ValueError) as e:
        bulk_hf.list_hf_to_parquet("hf://open-athena", str(tmp_path / "now"), client=c, last=last)
    assert (str(e.value), replay.calls) == (f"{last}: not a completed listing (no _SUCCESS.json)", [])


# ---------- shards + CLI ----------

def test_list_hf_to_parquet(tmp_path: Path):
    c, _ = client()
    out = tmp_path / "listing"
    assert bulk_hf.list_hf_to_parquet("hf://open-athena", str(out), threads=2, client=c) == 10
    assert sorted(p.name for p in out.iterdir()) == ["_SUCCESS.json", "shard-0000.parquet"]
    df = pd.read_parquet(out / "shard-0000.parquet")
    assert df.columns.tolist() == ["bucket", "name", "size_bytes", "created", "storage_class_id", "generation", "version"]
    assert [
        (b, n, s, c_.isoformat(), k, g, None if v is pd.NA else v) for b, n, s, c_, k, g, v in df.astype(object).itertuples(index=False)
    ] == [
        ("open-athena", n, s, pd.Timestamp(t).isoformat(), {"public": 1, "git": 6}[k], pd.NA, v)
        for n, s, t, k, _, _, v in EXPECTED_ROWS
    ]
    marker = json.loads((out / "_SUCCESS.json").read_text())
    assert {k: v for k, v in marker.items() if k not in ("started", "finished")} == {
        "bucket": "open-athena", "prefix": None, "objects": 10,
        "hf": {
            "expected": 1110 + 86939762 + 25169920, "listed": 1110 + 86937622 + 25169920,
            "git_bytes": 2562 + 3899 + 2060, "residual": 2140, "history": 0,
            "over": [], "requests": 12, "waited_s": 0.0,
        },
    }


@pytest.mark.parametrize("args", [["-a"], ["-P", "2"], ["-p", "models/"]])
def test_cli_hf_rejects_bucket_options(args, tmp_path: Path):
    from disk_tree.cli.base import cli

    r = CliRunner().invoke(cli, ["bulk-list", *args, "-o", str(tmp_path), "hf://open-athena"])
    assert (r.exit_code, str(r.exception)) == (1, "hf:// takes only -w, -x, -l, -L and -D (narrow with the URI: hf://<ns>/<kind>/<name>)")


@pytest.mark.parametrize("flag", [["-L"], ["-D"], ["-l", "last"]])
def test_cli_hf_flags_rejected_for_buckets(flag, tmp_path: Path):
    from disk_tree.cli.base import cli

    r = CliRunner().invoke(cli, ["bulk-list", *flag, "-o", str(tmp_path), "gcs://b"])
    assert (r.exit_code, str(r.exception)) == (1, "-l/--last, -L/--lfs-files and -D/--no-commit-dates apply to hf:// only")
