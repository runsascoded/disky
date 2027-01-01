"""The `cost` template's goldens for a Worker's converge (specs/slack-in-workers.md): `tests/fixtures/digest/load/cost.json`
holds a snapshots root's listing, its scans' `meta.json`s and `scan_runs` rows, and per case the month's rows as
`digest_cost.load_month` → `CostTemplate.rows_json` reads them and each style's replies (`replies_json`);
`DT_UPDATE_GOLDEN=1` rewrites it. `site/src/digest/costLoad.test.ts` must answer it exactly, so a Worker's converge
reads and posts the month the job would."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from disky_cloud import digest as E
from disky_cloud import digest_cost as DCo
from disky_cloud import digest_quota as DC

from digest_examples import GCS_EXAMPLE

GOLDEN = Path(__file__).parent / "fixtures" / "digest" / "load" / "cost.json"
TIB = 1024**4
NOW = dt.datetime(2026, 12, 3, 7, 30, tzinfo=dt.timezone.utc)


def _scans() -> list[str]:
    """Mid-October to December's 3rd, a scan a day at 07Z. 11/2: a manual 05Z scan before the scheduled 07Z one (the
    07Z sends). 11/12: one manual scan (it stands in). 11/20: two scheduled (the first sends). 12/3: only manual (no
    sender yet: the month is open)."""
    out = []
    d = dt.date(2026, 10, 15)
    while d <= dt.date(2026, 12, 3):
        if d == dt.date(2026, 11, 2):
            out += [f"{d}T0502", f"{d}T0702"]
        elif d == dt.date(2026, 11, 20):
            out += [f"{d}T0702", f"{d}T1902"]
        else:
            out.append(f"{d}T0702")
        d += dt.timedelta(days=1)
    return out


SCANS = _scans()
RUNS = [
    {"scan": "2026-11-02T0502", "trigger": "manual", "started_ts": 1793596000},
    {"scan": "2026-11-12T0702", "trigger": "manual", "started_ts": 1794467000},
    {"scan": "2026-12-03T0702", "trigger": "manual", "started_ts": 1796281000},
]


def _meta(i: int) -> dict:
    """Standard grows, Nearline shrinks, Coldline steps up on 11/16, Archive holds."""
    cb = {"1": round((900 + 1.7 * i) * TIB), "2": round(max(0.0, 120 - 0.9 * i) * TIB),
          "3": round((40 + (25 if i >= 32 else 0)) * TIB), "4": round(10 * TIB)}
    return {"total_bytes": sum(cb.values()), "total_objects": 1000 + i, "class_bytes": cb}


METAS = {s: _meta(i) for i, s in enumerate(SCANS)}
KEYS = sorted([*(f"snapshots/{s}/meta.json" for s in SCANS), "snapshots/README.md"])
#: (name, month, as_of)
CASES = [
    ("november", "2026-11", None),
    ("november-as-of-10th", "2026-11", "2026-11-10"),
    ("december-open", "2026-12", None),
    ("january-none", "2027-01", None),
]


def _expected(root: Path) -> dict:
    triggers = DC.scan_triggers(RUNS)
    tpl = E.template(GCS_EXAMPLE)
    out = []
    for name, month, as_of in CASES:
        m = DCo.load_month(str(root), dt.date.fromisoformat(f"{month}-01"), GCS_EXAMPLE.prices, triggers,
                           as_of=None if as_of is None else dt.date.fromisoformat(as_of), now=NOW)
        out.append({"name": name, "month": month, "as_of": as_of, "rows": None if m is None else tpl.rows_json(m),
                    "replies": None if m is None else {v: E.replies_json(tpl, m, v) for v in tpl.variants}})
    return {"now": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"), "cfg": E.cfg_json(GCS_EXAMPLE), "avatar_rev": E.AVATAR_REV,
            "op_sender": GCS_EXAMPLE.op_sender(), "keys": KEYS, "metas": METAS, "runs": RUNS, "triggers": triggers, "cases": out}


def build(tmp: Path) -> dict:
    root = tmp / "snapshots"
    for k in KEYS:
        p = tmp / k
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(METAS[k.split("/")[1]]) if k.endswith("meta.json") else "{}")
    return _expected(root)


def test_cost_goldens(tmp_path):
    got = build(tmp_path)
    if os.environ.get("DT_UPDATE_GOLDEN"):
        GOLDEN.write_text(json.dumps(got, indent=1, ensure_ascii=False) + "\n")
    assert json.loads(GOLDEN.read_text()) == got
