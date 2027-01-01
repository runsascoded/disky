"""The digest replies' goldens: each case under `tests/fixtures/digest/replies/` holds a month's `cfg`, `rows` and
`reply` as the preview bundle carries them and the replies the job renders from them, with the month's quota alert body
and its resolved note (`DT_UPDATE_GOLDEN=1` rewrites them), which `site/src/digest/replyParity.test.ts` must answer
byte for byte."""
from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from disky_cloud import digest as E
from disky_cloud import digest_quota as DC

from digest_examples import CW_EXAMPLE

TIB = 1024**4
GOLDEN = Path(__file__).parent / "fixtures" / "digest" / "replies"
ZONE = E.Quota(100 * TIB, "100 TiB", "100Ti")
CFG = replace(CW_EXAMPLE, provisional=True, alert_pct=90, op_icon="mark.png", buckets={
    "main-data": E.Bucket("main", E.Quota(910 * TIB, "1 PB", "1P")),
    "hot-data": E.Bucket("hot", E.Quota(100 * TIB, "100 TiB", "100Ti"), shape="square"),
    "z-a": E.Bucket("za", ZONE, "z8", shape="star"),
    "z-b": E.Bucket("zb", ZONE, "z8", shape="star"),
})
SOLO = replace(CW_EXAMPLE, buckets={"main-data": E.Bucket("main", E.Quota(910 * TIB, "1 PB", "1P"))})
#: The whole store as one total, no primary bucket: its link is the site's root
TOTAL = replace(CW_EXAMPLE, primary=None, buckets={})
#: A store whose scan ids are dates, over `alert_pct`: no stamp (a reply's, the provisional one's, the alert's) says a time
DATES = replace(SOLO, provisional=True, alert_pct=90, buckets={"main-data": E.Bucket("main", E.Quota(760 * TIB, "760 TiB", "760Ti"))})
#: One bucket, a quota per storage class (hf: public 1, private 5; 6 in neither), each its own pool under runway marks
CLASSES = replace(CW_EXAMPLE, quota_marks="arrow-chip", reply_lines=True, buckets={"main-data": E.Bucket(
    "main", E.Quota(910 * TIB, "910 TiB public", "910Ti public", (1,)), more=(E.Quota(50 * TIB, "50 TiB private", "50Ti private", (5,)),))})
#: CLASSES with the private quota on a schedule: raised on 11/2, falling on 11/20 (within `quota_notice_days` all month):
#: each reply against its scan's quota, the next change named in each private clause, and the alert on the fall
SCHEDULED = replace(CLASSES, alert_pct=90, buckets={"main-data": E.Bucket(
    "main", E.Quota(910 * TIB, "910 TiB public", "910Ti public", (1,)), more=(E.Quota(50 * TIB, "50 TiB private", "50Ti private", (5,), (
        E.QuotaChange(dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc), 200 * TIB, "200 TiB private", "200Ti private", "a grant"),
        E.QuotaChange(dt.datetime(2026, 11, 20, tzinfo=dt.timezone.utc), 30 * TIB, "30 TiB private", "30Ti private", "the grant ends"),
    )),))})
#: CLASSES with room to spare (hf's 526T private): the private pool under `quiet_pct`'s default 25%, so brief, unless
#: `quiet_pct: 0` gives it its headroom
ROOMY = replace(CLASSES, buckets={"main-data": E.Bucket(
    "main", E.Quota(910 * TIB, "910 TiB public", "910Ti public", (1,)), more=(E.Quota(500 * TIB, "500 TiB private", "500Ti private", (5,)),))})
ROOMY_LOUD = replace(ROOMY, quiet_pct=0)
#: A scan a day at 00, 06, 12 and 18Z from 10/28 to 11/5's 06Z: November's reply scans, its open day's provisional one;
#: 11/2's 12Z is by hand, so its 18Z replies; 11/3 has no scan past 06Z, which stands in; `new-data` joins on 11/4.
SCANS = [f"{d}T{h}01" for d in (f"2026-{m}" for m in ("10-28", "10-29", "10-30", "10-31", "11-01", "11-02", "11-03", "11-04"))
         for h in ("00", "06", "12", "18") if not (d == "2026-11-03" and h in ("12", "18"))] + ["2026-11-05T0001", "2026-11-05T0601"]
TRIGGERS = {"2026-11-02T1201": "manual"}


def _meta(i: int, scan: str) -> dict:
    sizes = {"main-data": 700 + 2.5 * i, "hot-data": 99.2 + 0.1 * (i % 9), "z-a": max(0.0, 60 - 2.25 * i), "z-b": 3 + 1.5 * i}
    if scan >= "2026-11-04":
        sizes["new-data"] = 4.25
    return {"total_bytes": round(sum(sizes.values()) * TIB), "total_objects": 1,
            "buckets": {b: {"total_bytes": round(v * TIB), "total_objects": 1} for b, v in sizes.items()}}


def _classes(i: int) -> dict:
    """The private pool fills fast enough to show its runway; the public one doesn't."""
    cb = {"1": round((600 + 0.5 * i) * TIB), "5": round((20 + 0.75 * i) * TIB), "6": TIB}
    return {"total_bytes": sum(cb.values()), "total_objects": 1, "class_bytes": cb}


def _month(primary: str | None, solo: bool = False, closed: bool = False, classes: bool = False, dates: bool = False) -> DC.Month:
    metas = [(s[:10] if dates else s, _classes(i) if classes else {"total_bytes": round((700 + 2.5 * i) * TIB), "total_objects": 1} if solo else _meta(i, s))
             for i, s in enumerate(SCANS) if not dates or s[11:13] == "00"]
    rows = DC.rows_from_meta(metas, primary, now=dt.datetime(2026, 11, 5, 7, tzinfo=dt.timezone.utc), triggers=TRIGGERS)
    pre = [r for r in rows if r.date < "2026-10-31"]
    lead = [r for r in rows if r.date == "2026-10-31"]
    return DC.Month(lead=lead, rows=[r for r in rows if r.date >= "2026-11-01"], closed=closed, pre=pre)


CASES = {
    **{f"{m}-sender": (replace(CFG, quota_marks=m), "sender", False) for m in ("warning", "circles", "runway", "runway-hue")},
    "runway-total-sender": (replace(CFG, quota_marks="runway", total_headline=True), "sender", False),
    "runway-closed-sender": (replace(CFG, quota_marks="runway"), "sender", True),
    "warning-body": (CFG, "body", False),
    "solo-sender": (SOLO, "sender", False),
    "classes-chip-sender": (CLASSES, "sender", False),
    "classes-schedule-sender": (SCHEDULED, "sender", False),
    "classes-roomy-sender": (ROOMY, "sender", False),
    "classes-roomy-loud-sender": (ROOMY_LOUD, "sender", False),
    # the weekly style (r2's): a reply a week under the OP's sender, each day's `body` line over the `sender` day
    "warning-weekly": (CFG, "weekly", False),
    "runway-total-weekly": (replace(CFG, quota_marks="runway", total_headline=True), "weekly", True),
    "solo-weekly": (SOLO, "weekly", False),
    "dates-sender": (DATES, "sender", False),
    "total-only-sender": (TOTAL, "sender", False),
    "total-only-weekly": (TOTAL, "weekly", False),
    # the quota alert over two pools (`circles`: fullest first), one of them filling within `runway_text_days`
    "alert-circles-sender": (replace(CFG, quota_marks="circles", alert_pct=80), "sender", False),
    # time to full alone (cw's): only the pool within `alert_days` of full at its fastest fill (`_growth`)
    "alert-days-chip-sender": (replace(CFG, quota_marks="arrow-chip", alert_pct=None, alert_days=3), "sender", False),
    # both: one pool at or over `alert_pct`, one within `alert_days` of full (and over it too), each once
    "alert-both-sender": (replace(CFG, quota_marks="runway", alert_pct=85, alert_days=3), "sender", False),
    # the runway's rules from the config (`RunwayRules`): a 3-day reach, look-backs under 12 hours needing half the free
    # space, and longer ones counting only while the pool's recent rate is at least half theirs
    "runway-rules-sender": (replace(CFG, quota_marks="runway", alert_days=3, runway=E.RunwayRules(
        reach_days=3, short_days=0.5, short_share=0.5, trend_share=0.5)), "sender", False),
}


def golden(name: str) -> dict:
    cfg, variant, closed = CASES[name]
    data = _month(cfg.primary, solo=cfg in (SOLO, TOTAL, DATES), dates=cfg is DATES, closed=closed, classes=cfg in (CLASSES, SCHEDULED, ROOMY, ROOMY_LOUD))
    tpl = E.template(cfg)
    # the quota alert's body and its resolved note (`converge_slack`); no note without a threshold on an open month
    resolved = tpl.alert_resolved(data) if cfg.alert_pct is not None or cfg.alert_days is not None or closed else None
    return json.loads(json.dumps({"cfg": E.cfg_json(cfg), "rows": tpl.rows_json(data), "reply": tpl.reply_json(data), "variant": variant,
                                  "replies": E.replies_json(tpl, data, variant), "alert": tpl.alert(data), "resolved": resolved}))


@pytest.mark.parametrize("name", CASES)
def test_reply_golden(name: str):
    path = GOLDEN / f"{name}.json"
    actual = golden(name)
    if os.environ.get("DT_UPDATE_GOLDEN"):
        path.write_text(json.dumps(actual, indent=1, ensure_ascii=False) + "\n")
    assert json.loads(path.read_text()) == actual


def test_every_golden_is_a_case():
    assert sorted(p.stem for p in GOLDEN.glob("*.json")) == sorted(CASES)
