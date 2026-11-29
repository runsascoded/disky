"""`dt-cloud vm-bench`: VM mode (`vmd`, `?be=vm`) against the index reader (`?be=idx`) on one host, a request at a time
as a page asks it (specs/vm-pilot.md step 4, `site/functions/_lib/vmServe.ts`).

Per request (diff-bench's mix: a diff's `depth=1` and full walk at `dm=max`, the mode `vmd` draws; a map view's
`depth=1` and full `/api/subtree`) and per canvas bucket: idx and vm cold (their order alternating by request), then
both warm. A `vm` answer is cached under the idx key plus `&be=vm` and the pack's pins, so the two pins never share a
primary key on one host; a union's members `vmd` has no tenant for are answered by the index reader on both pins and do
share theirs, so a cold sample counts as cold when its primary member's `x-cache` entry is a miss.

What is timed: the Worker's `mw` (`Server-Timing`, the whole middleware) and the wall time from here; for a `vm` answer
also `vmd`'s round trip from the Worker (`<member>.vmd`), its own compute (`<member>.vmd-total`) and its answer's
bytes on that wire (`<member>.vmd-bytes`, `vmd KB`). `KB` is the Worker's answer as this client reads it (no
`Accept-Encoding`: uncompressed). What is compared:
which backend answered (`be`: `vm`, `idx`, `idx-fallback`, with `x-disky-be-note`), the totals (a diff's bytes and
objects before / after; a view's root), and the drawn sets (`drawn`): a view's named nodes `(path, bytes, objects)`, a
diff's changed rows `(path, bytes_before, bytes_after)` — how many only one side drew and how many both drew with
different numbers — beside what each set leaves out (a view's `(other)` rests, a diff's `unchanged` rows). The two
draw by different rules (`vmd`'s cell rule rounds the share to a power of 2, specs/vm-mode.md §2.2), so `vm only` is
expected; `idx only` and `differ` are not.

`-c` also asks each request kind `vmd` doesn't serve (`COVERAGE`) once on each pin and reports who answered."""
from __future__ import annotations

import csv
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from click import Choice, IntRange, argument, command, option

from . import api_names
from .diff_bench import CV, Req, random_buckets, requests_for

PINS = ("idx", "vm")


@dataclass(frozen=True)
class Answer:
    status: int
    body: dict | str
    wall: float
    timing: dict[str, float]
    be: str
    note: str
    cache: str
    size: int


def server_timing(values: list[str]) -> tuple[dict[str, float], str]:
    """Every `Server-Timing` entry's `dur` by name (all the headers' entries), and `be`'s `desc`."""
    durs: dict[str, float] = {}
    be = ""
    for part in ",".join(values).split(","):
        name, *kv = [x.strip() for x in part.split(";")]
        for x in kv:
            if x.startswith("dur="):
                durs[name] = float(x[4:])
            elif name == "be" and x.startswith("desc="):
                be = x[5:].strip('"')
    return durs, be


def fetch(host: str, route: str, q: dict, token: str) -> Answer:
    """`route` on `host` as a page asks it (Bearer `token`): its answer, `Server-Timing`, backend and cache status."""
    url = f"{host.rstrip('/') if '://' in host else 'https://' + host}{route}?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": "dt-cloud-vm-bench/1"})
    t = time.time()
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            status, raw, h = r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        status, raw, h = e.code, e.read(), e.headers
    wall = time.time() - t
    durs, be = server_timing(h.get_all("server-timing") or [])
    try:
        body: dict | str = json.loads(raw) if status == 200 else raw.decode()[:200]
    except ValueError:
        body = raw.decode()[:200]
    return Answer(status, body, wall, durs, be, h.get("x-disky-be-note") or "", h.get("x-cache") or "-", len(raw))


def tree_nodes(tree: dict, prefix: str = "") -> dict[str, tuple[int, int]]:
    """A view's drawn tree as `{path: (bytes, objects)}` (the root at `""`)."""
    out = {prefix: (tree.get("bytes"), tree.get("objects"))}
    for c in tree.get("children") or []:
        out.update(tree_nodes(c, f"{prefix}/{c['name']}" if prefix else c["name"]))
    return out


REST = "(other)"


def drawn(route: str, body: dict) -> tuple[tuple, dict[str, tuple], int]:
    """What a page draws from an answer, either backend's body alike: its totals, its set (`{key: numbers}`) and what
    the set leaves out. The set is a view's named nodes, without the `(other)` rests (whose size follows from which
    siblings each side drew), or a diff's changed rows; left out: the rests, or the diff's `unchanged` rows (`vmd`
    sends the unchanged nodes its cell rule draws, the index reader only the changed ones)."""
    if route == "/api/diff":
        d = api_names.diff(body)
        totals = tuple(d.get(k) for k in ("bytes_before", "bytes_after", "objects_before", "objects_after"))
        rows = d.get("rows") or []
        changed = {f"{r.get('store', '')}:{r['path']}": (r.get("bytes_before"), r.get("bytes_after")) for r in rows if r.get("status") != "unchanged"}
        return totals, changed, len(rows) - len(changed)
    nodes = tree_nodes(api_names.tree(body))
    named = {k: v for k, v in nodes.items() if k.rsplit("/", 1)[-1] != REST}
    return nodes[""], named, len(nodes) - len(named)


@dataclass
class Compare:
    totals_equal: bool
    only_idx: int
    only_vm: int
    both: int
    differ: int
    #: What each side's set leaves out (`drawn`): (idx, vm).
    aside: tuple[int, int] = (0, 0)
    examples: list[str] = field(default_factory=list)
    #: The index reader's tier (`tier`): a Δ diff the descent declined (anything but `descent`) is the as-of walk's, which
    #: opens every drawn directory by its larger side, so its extra rows (`idx only`) are expected there.
    idx_tier: str | None = None


def compare(route: str, idx: dict, vm: dict) -> Compare:
    ti, si, ai = drawn(route, idx)
    tv, sv, av = drawn(route, vm)
    both = si.keys() & sv.keys()
    differ = sorted(k for k in both if si[k] != sv[k])
    ex = [f"{k}: idx {si[k]} vm {sv[k]}" for k in differ[:3]] + [f"idx only {k}" for k in sorted(si.keys() - sv.keys())[:3]]
    return Compare(ti == tv, len(si.keys() - sv.keys()), len(sv.keys() - si.keys()), len(both), len(differ), (ai, av), ex, idx.get("tier"))


@dataclass(frozen=True)
class Sample:
    name: str
    kind: str
    w: int
    h: int
    pin: str
    phase: str
    status: int
    be: str
    wall: float
    mw: float | None
    vmd: float | None
    vmd_total: float | None
    #: `vmd`'s answer as sent to the Worker (`<member>.vmd-bytes`: its encoded Content-Length; gzip once vmd compresses)
    vmd_bytes: float | None
    cache: str
    size: int
    note: str


def member_timing(t: dict[str, float], suffix: str) -> float | None:
    """`<member>.<suffix>` summed over a union's members (one has a `vmd` tenant), or the bare entry."""
    xs = [v for k, v in t.items() if k == suffix or k.endswith(f".{suffix}")]
    return sum(xs) if xs else None


# Request kinds `vmd` doesn't serve (`vmServe.vmWhyNot`, `KIND_NOTES`), asked once on each pin: (name, route, params).
COVERAGE: list[tuple[str, str, dict]] = [
    ("name filter (q=)", "/api/subtree", {"q": "*.parquet"}),
    ("owner scope (o=owned)", "/api/subtree", {"o": "owned"}),
    ("lens (lens=user:me)", "/api/subtree", {"lens": "user:me"}),
    ("delta map (dm=delta)", "/api/diff", {"dm": "delta"}),
    ("size over time", "/api/series", {}),
    ("search summary", "/api/name-summary", {"name": "parquet"}),
]


def coverage(host: str, token: str, date: str, prev: str, path: str) -> list[str]:
    """Each `COVERAGE` kind asked once per pin at `path` (an owner scope or lens needs a store's folder, not a union's
    root): status, who answered, the wall time, and the note (or the 4xx's reason)."""
    out = []
    for name, route, extra in COVERAGE:
        if route == "/api/series":
            base: dict = {"cv": CV}
        elif route == "/api/name-summary":
            base = {"date": date}
        else:
            base = {"cv": CV, "path": path, "w": 1024, "h": 640} | ({"from": prev, "to": date} if route == "/api/diff" else {"date": date})
        for pin in PINS:
            a = fetch(host, route, {**base, **extra, "be": pin}, token)
            why = a.note or (a.body.strip()[:90] if isinstance(a.body, str) else "")
            out.append(f"{name:24} {pin:3} {a.status} be={a.be or '-':12} {a.wall:5.2f}s  {why}")
    return out


def run(host: str, token: str, reqs_by_canvas: list[tuple[tuple[int, int], list[Req]]]) -> tuple[list[Sample], list[tuple[Req, Compare]]]:
    samples: list[Sample] = []
    cmps: list[tuple[Req, Compare]] = []
    i = 0
    for (w, h), reqs in reqs_by_canvas:
        for r in reqs:
            order = PINS if i % 2 == 0 else PINS[::-1]
            i += 1
            got: dict[tuple[str, str], Answer] = {}
            for phase in ("cold", "warm"):
                for pin in order:
                    a = fetch(host, r.route, {**r.q, "be": pin}, token)
                    got[pin, phase] = a
                    samples.append(Sample(r.name, r.kind, w, h, pin, phase, a.status, a.be, a.wall, a.timing.get("mw"),
                                          member_timing(a.timing, "vmd"), member_timing(a.timing, "vmd-total"),
                                          member_timing(a.timing, "vmd-bytes"), a.cache, a.size, a.note))
                    if a.status != 200:
                        print(f"ERR  {r.kind} {r.name} {w}×{h} be={pin} {phase}: {a.status} {a.body}", file=sys.stderr, flush=True)
            ai, av = got["idx", "cold"], got["vm", "cold"]
            if ai.status == av.status == 200 and isinstance(ai.body, dict) and isinstance(av.body, dict):
                cmps.append((r, compare(r.route, ai.body, av.body)))
        print(f"{w}×{h}: {i} requests", file=sys.stderr, flush=True)
    return samples, cmps


def cold(s: Sample) -> bool:
    """The primary member's answer was computed, not an edge copy: `x-cache`'s first entry is a miss, or the route keeps
    no edge copy at all (no `x-cache`: a union root's diff)."""
    return s.cache.split(",")[0].strip() in ("miss", "-")


def med(xs: list[float]) -> float:
    return statistics.median(xs) if xs else float("nan")


def report(samples: list[Sample], cmps: list[tuple[Req, Compare]]) -> list[str]:
    out = [f"{'request':13} {'n':>3} {'cold mw idx':>11} {'vm':>6} {'vm/idx':>6} {'vmd rt':>6} {'vmd':>5} {'warm s idx':>10} {'vm':>6} {'KB idx':>6} {'vm':>5} {'vmd KB':>6}  answered by (vm pin)"]
    for kind in sorted({s.kind for s in samples}):
        by: dict[tuple, dict[str, Sample]] = {}
        for s in samples:
            if s.kind == kind:
                by.setdefault((s.name, s.w, s.h, s.phase), {})[s.pin] = s
        pairs = [v for (_, _, _, ph), v in by.items() if ph == "cold" and len(v) == 2
                 and all(x.status == 200 and x.mw is not None and cold(x) for x in v.values())]
        warm = [v for (_, _, _, ph), v in by.items() if ph == "warm" and len(v) == 2]
        ratios = [v["vm"].mw / v["idx"].mw for v in pairs if v["idx"].mw]
        bes: dict[str, int] = {}
        for s in samples:
            if s.kind == kind and s.pin == "vm" and s.phase == "cold":
                bes[s.be or "-"] = bes.get(s.be or "-", 0) + 1
        out.append(f"{kind:13} {len(pairs):3} {med([v['idx'].mw for v in pairs]):11.0f} {med([v['vm'].mw for v in pairs]):6.0f} "
                   f"{med(ratios):6.2f} {med([v['vm'].vmd for v in pairs if v['vm'].vmd is not None]):6.0f} "
                   f"{med([v['vm'].vmd_total for v in pairs if v['vm'].vmd_total is not None]):5.0f} "
                   f"{med([v['idx'].wall for v in warm]):10.3f} {med([v['vm'].wall for v in warm]):6.3f} "
                   f"{med([v['idx'].size / 1024 for v in pairs]):6.0f} {med([v['vm'].size / 1024 for v in pairs]):5.0f} "
                   f"{med([v['vm'].vmd_bytes / 1024 for v in pairs if v['vm'].vmd_bytes is not None]):6.0f}  "
                   + " ".join(f"{k}×{n}" for k, n in sorted(bes.items())))
    out.append("")
    out.append(f"per request, its widest canvas's counts (totals: every canvas's)")
    out.append(f"{'request':13} {'totals':>6} {'both':>6} {'idx only':>8} {'vm only':>7} {'differ':>6} {'aside idx':>9} {'vm':>5} {'idx tier':>8}  name")
    by_req: dict[tuple[str, str], list[tuple[int, Compare]]] = {}
    for r, c in cmps:
        by_req.setdefault((r.kind, r.name), []).append((int(r.q["w"]), c))
    for (kind, name), cs in by_req.items():
        c = max(cs, key=lambda x: x[0])[1]
        same = all(x.totals_equal for _, x in cs)
        out.append(f"{kind:13} {'same' if same else 'DIFFER':>6} {c.both:6} {c.only_idx:8} {c.only_vm:7} {c.differ:6} {c.aside[0]:9} {c.aside[1]:5} {c.idx_tier or '-':>8}  {name}")
        out += [f"    {e}" for e in c.examples]
    return out


def series_pass(host: str, token: str, paths: list[str]) -> tuple[list[str], int]:
    """Each path's size over time (`/api/series`, as the chart asks it), once per pin: who answered, the Worker's `mw`,
    and whether the two bodies are equal (`vmd` answers the index reader's body byte for byte); the lines and how many
    paths' bodies differ."""
    out, differ = [f"{'series path':40} {'idx ms':>6} {'vm ms':>6} {'be (vm pin)':12} body"], 0
    for path in paths:
        got = {pin: fetch(host, "/api/series", {"path": path, "be": pin}, token) for pin in PINS}
        i, v = got["idx"], got["vm"]
        same = i.status == v.status == 200 and i.body == v.body
        differ += not same
        ms = lambda a: f"{a.timing['mw']:.0f}" if "mw" in a.timing else "-"  # noqa: E731
        out.append(f"{'/' + path:40} {ms(i):>6} {ms(v):>6} {v.be or '-':12} {'same' if same else f'DIFFERS ({i.status}/{v.status})'}")
    return out, differ


@command("vm-bench")
@option("-c", "--coverage", "cov", help="Also ask the kinds vmd doesn't serve, once per pin: `TO[:FROM[:PATH]]` (scan ids; PATH a store's folder)")
@option("-H", "--height", type=IntRange(min=1), help="Canvas height with `-w` (default: each bucket's own)")
@option("-m", "--mode", type=Choice(["max", "delta"]), default="max", help="The diffs' area mode: `delta` is the page's default (the descent's rows), `max` by max(before, after)")
@option("-n", "--buckets", default=2, type=IntRange(min=1), help="Cold canvas buckets (diff-bench's: random w×h no page asks for)")
@option("-o", "--out", type=Path, help="Every sample as TSV")
@option("-s", "--series", is_flag=True, help="Also each `-v` view's path's size over time (`/api/series`), once per pin, bodies compared")
@option("-u", "--host", required=True, help="The host with VM mode on (`VMD_URL`, `VM_TENANT`, `VM_KEY`), e.g. a dev stack")
@option("-v", "--view", "views", multiple=True, help="A map view `DATE:PATH`, repeatable")
@option("-w", "--widths", help="Comma-separated canvas widths instead of `-n` random buckets")
@argument("cases", required=False)
def vm_bench_cmd(cov, height, mode, buckets, out, series, host, views, widths, cases) -> None:
    """Time CASES (diff-check's `{from, to, path}` list, inline or a file; drawn at `-m`) and `-v` views on HOST as
    `be=idx` and `be=vm`, and compare what each drew; `$SITE_TOKEN` authenticates. Exit 1 on an error, totals that
    disagree, or (`-s`) a series whose bodies differ."""
    token = os.environ["SITE_TOKEN"].strip()
    cs = json.loads(Path(cases).read_text() if Path(cases).is_file() else cases) if cases else []
    canvases = [(int(x), height or 307) for x in widths.split(",")] if widths else random_buckets(buckets)
    plan = [((w, h), requests_for(cs, list(views), w, h, mode=mode)) for w, h in canvases]
    samples, cmps = run(host, token, plan)
    if out:
        with out.open("w") as f:
            wr = csv.DictWriter(f, fieldnames=list(Sample.__dataclass_fields__), delimiter="\t")
            wr.writeheader()
            wr.writerows(asdict(s) for s in samples)
    print(f"host {host}  canvases {' '.join(f'{w}×{h}' for w, h in canvases)}  (ms: the Worker's `mw`; vmd rt: the Worker's round trip to vmd; vmd: its compute)")
    print("\n".join(report(samples, cmps)))
    if cov:
        to, prev, path = (cov.split(":", 2) + ["", ""])[:3]
        print()
        print("\n".join(coverage(host, token, to, prev or to, path)))
    series_differ = 0
    if series:
        lines, series_differ = series_pass(host, token, sorted({v.split(":", 2)[1] for v in views}))
        print()
        print("\n".join(lines))
    errors = sum(s.status != 200 for s in samples)
    bad = sum(not c.totals_equal for _, c in cmps) + series_differ
    print(f"{errors} errors, {bad} answers whose totals disagree, {sum(s.phase == 'cold' and not cold(s) for s in samples)} cold samples the edge answered (dropped)")
    sys.exit(1 if errors or bad else 0)
