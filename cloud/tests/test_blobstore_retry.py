"""`blobstore.Store`'s transfers retry a transient failure (an R2 read stalled past fsspec's socket timeout aborted
cw's 153-scan interval-store build after ~100 GB of downloads), and never retry a missing key or a refused credential."""
from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp import ClientPayloadError
from fsspec.exceptions import FSTimeoutError

from disky_cloud import blobstore
from disky_cloud.blobstore import Store


class FlakyFs:
    """`get`/`put` raise each queued error in turn, then succeed (recording the calls)."""

    def __init__(self, errors: list[BaseException]):
        self.errors = list(errors)
        self.calls: list[tuple[str, str, str]] = []

    def _go(self, op: str, a: str, b: str) -> None:
        self.calls.append((op, a, b))
        if self.errors:
            raise self.errors.pop(0)

    def get(self, rpath: str, lpath: str) -> None:
        self._go("get", rpath, lpath)
        Path(lpath).write_bytes(b"x")

    def put(self, lpath: str, rpath: str) -> None:
        self._go("put", lpath, rpath)


@pytest.fixture
def store(monkeypatch) -> Store:
    monkeypatch.setattr(blobstore, "RETRY_BASE_S", 0)
    s = Store("memory://bkt/root")
    return s


def test_get_retries_a_timeout(store: Store, tmp_path: Path):
    store.fs = FlakyFs([FSTimeoutError(), FSTimeoutError()])
    store.get("a/b.parquet", tmp_path / "b.parquet")
    assert [c[0] for c in store.fs.calls] == ["get", "get", "get"]
    assert (tmp_path / "b.parquet").read_bytes() == b"x"


def test_get_retries_a_truncated_response(
    store: Store,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(blobstore.time, "sleep", sleeps.append)
    monkeypatch.setattr(blobstore, "RETRY_BASE_S", 2)
    error = ClientPayloadError("Response payload is not completed")
    store.fs = FlakyFs([error, error])
    dst = tmp_path / "b.parquet"
    store.get("a/b.parquet", dst)
    assert store.fs.calls == [("get", "/bkt/root/a/b.parquet", str(dst))] * 3
    assert sleeps == [2, 4]
    assert dst.read_bytes() == b"x"


def test_get_exhausts_truncated_response_retries(store: Store, tmp_path: Path) -> None:
    errors = [ClientPayloadError(f"truncated attempt {i}") for i in range(blobstore.RETRIES)]
    store.fs = FlakyFs(errors)
    dst = tmp_path / "b.parquet"
    with pytest.raises(ClientPayloadError) as raised:
        store.get("a/b.parquet", dst)
    assert raised.value is errors[-1]
    assert store.fs.calls == [("get", "/bkt/root/a/b.parquet", str(dst))] * blobstore.RETRIES


def test_put_retries_a_connection_error(store: Store, tmp_path: Path):
    (tmp_path / "f").write_bytes(b"y")
    store.fs = FlakyFs([ConnectionResetError()])
    store.put(tmp_path / "f", "k")
    assert [c[0] for c in store.fs.calls] == ["put", "put"]


def test_get_gives_up_after_the_last_attempt(store: Store, tmp_path: Path):
    store.fs = FlakyFs([FSTimeoutError()] * blobstore.RETRIES)
    with pytest.raises(FSTimeoutError):
        store.get("k", tmp_path / "k")
    assert len(store.fs.calls) == blobstore.RETRIES


@pytest.mark.parametrize("e", [FileNotFoundError("k"), PermissionError("denied")])
def test_a_missing_key_or_refused_credential_is_not_retried(store: Store, tmp_path: Path, e: OSError):
    store.fs = FlakyFs([e])
    with pytest.raises(type(e)):
        store.get("k", tmp_path / "k")
    assert len(store.fs.calls) == 1


def test_mirror_recopies_a_file_the_parallel_pass_left_out_on_its_own(monkeypatch, tmp_path: Path):
    """r2 2026-11-18: one 43 MiB file timed out on every retry while 32 copies shared the link; `mirror` raised and the
    day's static-names add failed. A file the parallel pass leaves out is copied again one at a time."""
    src = tmp_path / "src"
    for rel, body in {"gen/a.parquet": b"aa", "gen/deltas/b.parquet": b"bbb"}.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_bytes(body)
    monkeypatch.setattr(blobstore, "RETRY_BASE_S", 0)
    passes: list[tuple[list[str], int]] = []
    stage = blobstore.stage_files

    def spy(root, keys, dst, *, workers=blobstore.STAGE_WORKERS, **kw):
        passes.append((sorted(keys), workers))
        return stage(root, keys, dst, workers=workers, **kw)

    get = Store.get

    def contended(self, key, dst):
        if key == "deltas/b.parquet" and passes[-1][1] > 1:
            raise FSTimeoutError()
        get(self, key, dst)

    monkeypatch.setattr(blobstore, "stage_files", spy)
    monkeypatch.setattr(Store, "get", contended)
    local = tmp_path / "local"
    listing = blobstore.mirror(Store(str(src)), "gen", local)
    assert passes == [(["a.parquet", "deltas/b.parquet"], blobstore.STAGE_WORKERS), (["deltas/b.parquet"], 1)]
    assert sorted(listing) == ["gen/a.parquet", "gen/deltas/b.parquet"]
    assert {p.relative_to(local).as_posix(): p.read_bytes() for p in local.rglob("*") if p.is_file()} == {
        "a.parquet": b"aa", "deltas/b.parquet": b"bbb",
    }


def _timeless(logs: list[str]) -> list[str]:
    """`stage_files`' lines with their timings (and which slice was slowest, where that's a race) as placeholders."""
    import re

    return [re.sub(r"slowest slice .*", "slowest slice <slice>", re.sub(r" in [\d.]+s( \([\d.,]+ MB/s\)|$)", r" in <s>\1", ln)) for ln in logs]


def _url_store(monkeypatch, name: str, bodies: dict[str, bytes]) -> Store:
    """A `memory://` store (a URL store, as R2) holding `bodies`, its files cut in 4-byte slices."""
    monkeypatch.setattr(blobstore, "STAGE_SLICE", 4)
    monkeypatch.setattr(blobstore, "RETRY_BASE_S", 0)
    src = Store(f"memory://{name}")
    for k, v in bodies.items():
        src.write_bytes(f"gen/{k}", v)
    return src


BODIES = {"a.bin": b"0123456789", "d/b.bin": b"abcde", "e.bin": b""}


def test_a_url_stores_files_stage_in_ranged_slices(monkeypatch, tmp_path: Path):
    """Off a URL store (R2, S3; `memory://` here) `stage_files` reads every file in `STAGE_SLICE` ranged slices over its
    workers, as from GCS: cw's appends onto the compacted c004 (19 and 44 files, 18 GiB) waited 29 and 36 min on one
    stream a file (2026-12-04). The bytes are the files', an empty file needs no read, and the slowest slice is named."""
    import time

    src = _url_store(monkeypatch, "stage-slices", BODIES)
    reads: list[tuple[str, int, int]] = []
    read_range = Store.read_range

    def timed(self, key, lo, hi):
        reads.append((key, lo, hi))
        if (key, lo) == ("a.bin", 4):
            time.sleep(0.2)
        return read_range(self, key, lo, hi)
    monkeypatch.setattr(Store, "read_range", timed)
    logs: list[str] = []
    dst = tmp_path / "dst"
    doc = blobstore.stage_files(src.uri("gen"), {k: len(v) for k, v in BODIES.items()}, dst, workers=3, log=logs.append)
    assert sorted(reads) == [("a.bin", 0, 4), ("a.bin", 4, 8), ("a.bin", 8, 10), ("d/b.bin", 0, 4), ("d/b.bin", 4, 5)]
    assert {p.relative_to(dst).as_posix(): p.read_bytes() for p in dst.rglob("*") if p.is_file()} == BODIES
    assert doc["slowest"]["s"] >= 0.2
    assert {**doc, "s": None, "slowest": {**doc["slowest"], "s": None}} == {
        "files": 3, "bytes": 15, "s": None, "failed": [], "slowest": {"key": "a.bin", "lo": 4, "hi": 8, "s": None}}
    assert [ln.split(" in ")[0] for ln in logs] == ["stage: slowest slice a.bin [4, 8)", "stage 3/3 files, 0.00 of 0.00 GiB"]


def test_a_failed_slice_leaves_only_its_file_out(monkeypatch, tmp_path: Path):
    """A slice failing past its retries fails its file alone (logged, its `.part` removed, read in place); the others
    stage whole."""
    src = _url_store(monkeypatch, "stage-fail", BODIES)
    tries: list[tuple[str, int]] = []
    read_range = Store.read_range

    def flaky(self, key, lo, hi):
        if (key, lo) == ("a.bin", 4):
            tries.append((key, lo))
            raise OSError("injected")
        return read_range(self, key, lo, hi)
    monkeypatch.setattr(Store, "read_range", flaky)
    logs: list[str] = []
    dst = tmp_path / "dst"
    doc = blobstore.stage_files(src.uri("gen"), {k: len(v) for k, v in BODIES.items()}, dst, workers=2, log=logs.append)
    assert ({**doc, "s": None, "slowest": None}, tries) == (
        {"files": 2, "bytes": 5, "s": None, "failed": ["a.bin"], "slowest": None}, [("a.bin", 4)] * blobstore.RETRIES)
    assert {p.relative_to(dst).as_posix(): p.read_bytes() for p in dst.rglob("*") if p.is_file()} == {"d/b.bin": b"abcde", "e.bin": b""}
    assert _timeless(logs) == ["stage: a.bin not staged (OSError: injected); read in place", "stage: slowest slice <slice>",
                               "stage 2/3 files, 0.00 of 0.00 GiB in <s> (0 MB/s) (done)"]


def test_fetch_raises_when_a_file_fails_its_lone_retry_too(monkeypatch, tmp_path: Path):
    """`fetch` (`mirror`'s, `read_tree`'s): a file the parallel pass left out is copied again alone; failing that too, it
    raises."""
    src = _url_store(monkeypatch, "fetch-fail", BODIES)
    read_range = Store.read_range
    monkeypatch.setattr(Store, "read_range", lambda self, key, lo, hi: (_ for _ in ()).throw(OSError("injected")) if key == "d/b.bin"
                        else read_range(self, key, lo, hi))
    with pytest.raises(OSError) as e:
        blobstore.fetch(src, "gen", {k: len(v) for k, v in BODIES.items()}, tmp_path / "dst", label="mirror gen", log=lambda m: None)
    assert str(e.value) == "mirror gen: 1 files not copied, e.g. d/b.bin"


def test_read_tree_stages_a_url_stores_generation_in_slices(monkeypatch, tmp_path: Path):
    """A compaction reading its generation from the store itself (`read_from="store"`, `interval-store compact`, the job
    `add -J` submits) copies through `fetch`: off R2, in ranged slices, not a stream a file."""
    from disky_cloud import append_runner as ar

    src = _url_store(monkeypatch, "read-tree", BODIES)
    reads: list[tuple[str, int, int]] = []
    read_range = Store.read_range
    monkeypatch.setattr(Store, "read_range", lambda self, key, lo, hi: (reads.append((key, lo, hi)), read_range(self, key, lo, hi))[1])
    logs: list[str] = []
    dst = tmp_path / "dst"
    doc = ar.read_tree(src, "gen", dst, keep=lambda rel: rel != "e.bin", label="compact g: read", log=logs.append)
    assert sorted(reads) == [("a.bin", 0, 4), ("a.bin", 4, 8), ("a.bin", 8, 10), ("d/b.bin", 0, 4), ("d/b.bin", 4, 5)]
    assert {p.relative_to(dst).as_posix(): p.read_bytes() for p in dst.rglob("*") if p.is_file()} == {"a.bin": BODIES["a.bin"], "d/b.bin": b"abcde"}
    assert ({**doc, "s": None}, _timeless(logs)) == (
        {"source": "memory://read-tree", "files": 2, "bytes": 15, "fetched": 15, "s": None},
        ["compact g: read: slowest slice <slice>", "compact g: read 2/2 files, 0.00 of 0.00 GiB in <s> (0 MB/s) (done)",
         "compact g: read: 2 files, 0.000 GiB from memory://read-tree (0.000 GiB fetched) in <s>"])
