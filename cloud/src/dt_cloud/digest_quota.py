"""The `quota` digest template: a reply per UTC day, quota headroom per bucket.

The scan covers every bucket of a store (specs/done/cw-multi-bucket.md); the
headline, deltas and quota line are the PRIMARY bucket's (``cfg.primary``,
read from `meta.buckets[<primary>]` when the scan has it, else the flat
totals, which were the primary's), the others ride along. The OP: month-to-
date headline (`· NN% of <quota>` when the primary has one, ` · <bucket> <N>
TiB (Δ)` per other bucket; sizes in ``cfg.units``, TiB or decimal TB) beside the last 30 days' change, per-ISO-week
bullets over the OP's window (the longer of the last 30 days and the month to date, specs/digest-rolling-window.md),
the previous month's thread, and a quota sparkline + diff treemap over the window (drawn by the site:
`POST /api/digest-image`). ONE REPLY PER UTC DAY, Δ over the prior
day's reply scan, the arrow normalised to the real interval; its tail is a
linked `[<label>](<over-time>): NN.N% of <quota> (<free> Ti free)` clause per
bucket (`cfg.buckets`; a bucket without a quota shows raw TiB; buckets sharing
a `zone` collapse into one clause against the zone's quota). `quota_marks: circles`
sorts the clauses fullest first and leads each with a 🔴 / 🟠 / 🟡 / 🟢 by its share (`_mark`).

Two reply VARIANTS because Slack fixes a message's username + icon at post
time (`chat.update` can't change them):
- ``sender``: the headline IS the sender name, the arrow the avatar. Posted
  once, from the day's MORNING scan — the first at/after ``cfg.reply_hour``
  UTC (12:01Z = 8:01 am ET, the same calendar date in both zones) — with a
  ~24 h delta to the prior day's reply scan; the day's other scans only
  re-converge the OP + plot.
- ``body``: the headline is bold body text under a static sender/avatar, so
  the day's reply is EDITED whenever a later scan of the day lands — text and
  sparkline agree intra-day (at the cost of the first edits' Δ spanning less than
  a day until the day's last scan makes it ~24 h).

``cfg.provisional`` (``sender`` only): a day's scans BEFORE its reply scan
(at a 6 h cadence and ``reply_hour`` 12: the 00Z and 06Z scans) post one
PROVISIONAL reply for that UTC date — a fixed neutral sender (`10/3 · so
far`) and icon, the latest numbers in the body, edited by each later early
scan — which the engine deletes once the day's final reply posts, so a
finished thread reads exactly as without it. Scans after the reply scan
(18Z) belong to no provisional: the day has its final reply, and the next
date's provisional starts with that date's first scan. ``body`` replies are
already edited intra-day, so they never have one.

Content + deltas: specs/cw-slack-digest.md; the engine: `digest`."""
from __future__ import annotations

import datetime as dt
import json
import math
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import quote

from . import emoji_vocab as V

from .digest import (
    AVATAR_REV, HOURS_PER_WEEK, LINK_ARROW, TIB, UNITS, DayLine, DigestConfig, PlotUnavailable, Quota, Reply, RunwayRules, Unit,
    Units,
    _dlink, _err, _md, _pct, _pct_val, _span, _tb, deg, list_scans, load_window, read_metas, site_render,
    scan_slugs, scan_ts, scans_as_of, weekly_units, window_scans, window_start,
)

VARIANTS = ("sender", "body", "weekly")
# a provisional reply's avatar: neutral (no trend), and fixed at post time like its sender
PROVISIONAL_ICON = ":hourglass_flowing_sand:"


def _quota(tb: float, q: Quota | None, u: Units = UNITS["TiB"]) -> str:
    """` · NN.N% of <quota>` for a total in ``u``; `''` without a quota."""
    return f" · {tb / (q.bytes / u.bytes) * 100:.1f}% of {q.name}" if q else ""


def _scoped(tb: float, classes: dict[int, float] | None, q: Quota) -> float:
    """What ``q`` counts of a scan whose total is ``tb`` and per-class sizes ``classes`` (both in the digest's
    units): its ``classes``' sum, or the total for a quota over every class."""
    if not q.classes:
        return tb
    if classes is None:
        raise ValueError(f"quota {q.name!r} counts storage classes {list(q.classes)}, but the scan's meta.json has no class_bytes")
    return sum(classes.get(c, 0.0) for c in q.classes)




def _qlabel(b: int) -> str:
    """SI quota label: 1 PB → `1P`, 100 TB → `100T`."""
    return f"{b / 10**15:g}P" if b >= 10**15 else f"{b / 10**12:g}T"


#: What `encodeURIComponent` leaves unescaped beyond `quote`'s own (`_.-~`), so a `?g=` matches the site's `diffUrl`.
URI_SAFE = "!*'()"


def _diff_url(scan: str, since: dt.datetime | None, site_url: str, bucket: str = "", slug: str | None = None,
              group: str | None = None) -> str:
    """The dashboard's over-time view (optionally scoped to ``bucket``, or at the root to bucket ``group``: `?g=`)
    pinned to ``scan`` (by ``slug``, its canonical slug, else its minute), looking back to ``since`` (None: the baked
    previous scan). The site's `digest/common.ts` `diffUrl`."""
    span = f"-{_span(since, scan_ts(scan))}" if since is not None else ""
    g = f"&g={quote(group, safe=URI_SAFE)}" if group else ""
    return f"{site_url}/{bucket}?d={_dlink(scan, slug)}{span}{g}#over-time"


def _pool_url(g: list[str], scan: str, since: dt.datetime | None, cfg: DigestConfig, slug: str | None = None) -> str:
    """A pool's over-time view since ``since``: a zone's (buckets sharing a ``zone``) at the root as its bucket group
    (a zone's name is its site group's, `?g=`), a lone bucket's at its site ``path``."""
    b = cfg.buckets.get(g[0])
    if len(g) > 1 and b is not None and b.zone:
        return _diff_url(scan, since, cfg.site_url, slug=slug, group=b.zone)
    return _diff_url(scan, since, cfg.site_url, g[0] if b is None or b.path is None else b.path, slug)


def _bucket_link(bucket: str, scan: str, since: dt.datetime | None, cfg: DigestConfig, slug: str | None = None) -> str:
    """`[<label>](<over-time url>)` for one bucket (at its site ``path``, default ``/<bucket>``)."""
    b = cfg.buckets.get(bucket)
    path = bucket if b is None or b.path is None else b.path
    return f"[{(b.label if b else None) or bucket}]({_diff_url(scan, since, cfg.site_url, path, slug)})"


#: The `quota_marks` whose clauses are brief (a pool under `DigestConfig.quiet_pct`: `NN% of <quota>`, no headroom) and
#: marked by a circle.
BRIEF_MARKS = ("circles", "runway", "runway-hue", "arrow-chip")


def _brief(cfg: DigestConfig) -> float | None:
    """The share under which a clause is brief: ``quiet_pct`` under a `BRIEF_MARKS` style, else None (never)."""
    return cfg.quiet_pct if cfg.quota_marks in BRIEF_MARKS else None
#: The `quota_marks` that mark each pool by its runway, in config order.
RUNWAY_MARKS = ("runway", "runway-hue", "arrow-chip")


def _notice(q: Quota) -> str:
    """A resolved quota's next change (`DigestConfig.quotas_at` keeps those due within ``quota_notice_days``), as a
    clause names it: `0.1T private from 2/10`; `''` when none is due."""
    if not q.changes:
        return ""
    c = q.changes[0]
    return f"{c.short or _qlabel(c.bytes)} from {c.at.month}/{c.at.day}"


def _quota_clause(tb: float, q: Quota, u: Units = UNITS["TiB"], quiet: float | None = None) -> str:
    """`NN.N% of <quota> (<n> Ti free)` (`over` past the quota); under ``quiet`` percent (`_brief`), just `NN% of
    <quota>`. A change due soon (`_notice`) closes the parenthesis: `(<n> Ti free; 0.1T private from 2/10)`, or opens
    one after a brief share."""
    qt = q.bytes / u.bytes
    pct = tb / qt * 100
    n = _notice(q)
    if quiet is not None and pct < quiet:
        return f"{pct:.0f}% of {q.short or _qlabel(q.bytes)}" + (f" ({n})" if n else "")
    room = f"{qt - tb:,.1f} {u.short} free" if tb <= qt else f"{tb - qt:,.1f} {u.short} over"
    return f"{pct:.1f}% of {q.short or _qlabel(q.bytes)} ({room}{f'; {n}' if n else ''})"


def _bucket_clause(bucket: str, tb: float, scan: str, since: dt.datetime | None, cfg: DigestConfig, slug: str | None = None,
                   classes: dict[int, float] | None = None) -> str:
    """`[<label>](<over-time url>): NN.N% of <quota> (<free> Ti free)` for one
    bucket (`, `-joined per quota, each over its own ``classes``); a bucket
    with no known quota renders its raw TiB."""
    b = cfg.buckets.get(bucket)
    qs = b.quotas if b else ()
    link = _bucket_link(bucket, scan, since, cfg, slug)
    if not qs:
        return f"{link}: {tb:,.0f} {cfg.unit.short}"
    return f"{link}: " + ", ".join(_quota_clause(_scoped(tb, classes, q), q, cfg.unit, _brief(cfg)) for q in qs)


def _zone_clause(members: list[tuple[str, float]], scan: str, since: dt.datetime | None, cfg: DigestConfig, slug: str | None = None) -> str:
    """Buckets sharing a zone quota as one clause: `[<a>](…) 82 + [<b>](…) 3 Ti:
    NN.N% of <quota> (<free> Ti free)` — the free figure is the zone's. A member that rounds to 0 isn't listed
    (`shown_members`); with one listed (or none), the clause reads as that bucket's (its link, the zone's numbers)."""
    q = cfg.buckets[members[0][0]].quota
    total = sum(tb for _, tb in members)
    shown = shown_members(members)
    if len(shown) <= 1:
        link = _bucket_link((shown or members)[0][0], scan, since, cfg, slug)
        return f"{link}: " + (_quota_clause(total, q, cfg.unit, _brief(cfg)) if q else f"{total:,.0f} {cfg.unit.short}")
    parts = " + ".join(f"{_bucket_link(b, scan, since, cfg, slug)} {tb:,.0f}" for b, tb in shown)
    return f"{parts} {cfg.unit.short}" + (f": {_quota_clause(total, q, cfg.unit, _brief(cfg))}" if q else "")


def shown_members(members: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """A zone's members a line lists: those holding at least what rounds to 1 of the unit (Ryan, 2026-11-30: cw's
    `marinfold 0` beside `rno2a 54`). One that grows past it is listed again."""
    return [(b, tb) for b, tb in members if f"{tb:,.0f}" not in ("0", "-0")]


def _tail_sep(cfg: DigestConfig) -> str:
    """Between a reply's pools, and before them when its headline is in the body (`reply_lines`: each on its own line)."""
    return "\n" if cfg.reply_lines else " · "


def _compact_quiet_lines(rows: list[tuple[str, bool]]) -> list[str]:
    """The low-info rows (``True``) share one line, at the first one's position, each keeping its own link and quota
    clause; a lone one keeps its line."""
    quiet = [text for text, yes in rows if yes]
    if len(quiet) < 2:
        return [text for text, _ in rows]
    out = []
    emitted = False
    for text, yes in rows:
        if not yes:
            out.append(text)
        elif not emitted:
            out.append(" · ".join(quiet))
            emitted = True
    return out


def _pool_change(day: DayRow, q: Quota) -> float | None:
    """What ``q``'s pool gained since the prior day's reply scan; None without one, or without its per-class sizes."""
    p = day.prev
    if p is None or (q.classes and p.classes is None):
        return None
    return _scoped(day.tb, day.classes, q) - _scoped(p.tb, p.classes, q)


def _change(d: float | None) -> str:
    """` (+3.7)` (`_tb`), as the OP's pool line shows its change; '' for none, or one too small to show."""
    return "" if d is None or abs(d) < 0.05 else f" ({_tb(d)})"


def _stamp(scan: str, day: bool = True) -> str:
    """When ``scan`` ran, as a message says it: `11/29 12:03Z` (``day`` False: `12:03Z`), or its date alone when that is
    all its id holds (`11/29`): a date-only scan ran at some time that day, not at its midnight."""
    md = _md(scan[:10])
    return md if len(scan) == 10 else f"{md} " * day + f"{scan_ts(scan):%H:%M}Z"


def _tail(day: DayRow, cfg: DigestConfig) -> str:
    """The daily reply's per-bucket tail: the primary then each extra bucket as
    a linked `% of quota (free)` clause, joined by `_tail_sep`. Buckets sharing a
    ``zone`` collapse into one clause at the first one's position. A store of
    one configured bucket (hf: the whole org) drops the label, which would only
    repeat the store: its clause, then a trailing `[↗︎]` over-time link (`LINK_ARROW`). Under `RUNWAY_MARKS` each of
    its quotas is a pool of its own (hf: public, private), as the OP's pool line reads: its mark, size and change since
    the prior reply scan (`_pool_change`), brief clause and runway, joined by `_tail_sep`.
    Each quota is the one in force at the day's scan (`DigestConfig.quotas_at`)."""
    cfg = cfg.quotas_at(scan_ts(day.scan))
    if len(cfg.buckets) <= 1 and not day.extra:
        b = cfg.buckets.get(cfg.primary)
        qs = b.quotas if b else ()
        # no primary (the store as one total): the site's root
        link = _diff_url(day.scan, day.since, cfg.site_url, (cfg.primary or "") if b is None or b.path is None else b.path, day.slug)
        if qs and b is not None and cfg.quota_marks in RUNWAY_MARKS:
            rows = []
            for q in qs:
                v = _scoped(day.tb, day.classes, q)
                r = _quota_runway([cfg.primary], day, q, cfg)
                fill = v / (q.bytes / cfg.unit.bytes) * 100
                url = _pool_url([cfg.primary], day.scan, r.since, cfg, day.slug) if r.since else None
                tail = _runway_text(r, cfg, url)
                change = _change(_pool_change(day, q))
                rows.append((f"{_pool_mark(r, fill, b.shape, cfg)} {v:,.0f} {cfg.unit.short}{change} · "
                             f"{_quota_clause(v, q, cfg.unit, quiet=cfg.quiet_pct)}{tail}",
                             fill < cfg.quiet_pct and not tail and not change))
            body = _tail_sep(cfg).join(_compact_quiet_lines(rows) if cfg.reply_lines else [text for text, _ in rows])
        else:
            body = ", ".join(_quota_clause(_scoped(day.tb, day.classes, q), q, cfg.unit) for q in qs) if qs else "" if cfg.primary is None else f"{day.tb:,.0f} {cfg.unit.short}"
        # no primary: nothing to add to the headline, which has the whole store's size
        return f"{body} [{LINK_ARROW}]({link})".lstrip()
    cs = list(zip(_clauses(day, cfg), _groups(day, cfg)))
    if cfg.quota_marks == "circles":
        cs.sort(key=lambda x: -1.0 if x[0][1] is None else -x[0][1])
    lines = []
    for (c, fill, over, r, shape), group in cs:
        if cfg.quota_marks in RUNWAY_MARKS:
            url = _pool_url([b for b, _ in group], day.scan, r.since, cfg, day.slug) if r is not None and r.since else None
            text = f"{_pool_mark(r, fill, shape, cfg)} {c}{_runway_text(r, cfg, url)}" if fill is not None else c
        else:
            mark = _mark(fill, over, cfg)
            text = f"{mark} {c}" if mark else c
        # low-info: the line says only a size or a brief `NN%` (no headroom, no runway), whatever the bytes behind it
        quiet = not over and (fill is None or fill < cfg.quiet_pct) and not (r and _runway_text(r, cfg))
        lines.append((text, quiet))
    return _tail_sep(cfg).join(_compact_quiet_lines(lines) if cfg.reply_lines else [text for text, _ in lines])



#: Marks a quota clause at or over `alert_pct` (`quota_marks: warning`). The alert reply's body has no leading one: its
#: sender icon is already `digest.ALERT_ICON`.
ALERT_MARK = ":warning:"
#: `quota_marks: circles`, every pool one: red at or over `mark_pct`, orange within `ORANGE_PTS` below it, yellow
#: within `YELLOW_PTS`, green under that (the site's `digest/pools.ts` `mark`).
#: The vocabulary's stock runway circles (`emoji_vocab`: steps 1, 3, 5 and 8 are red, orange, yellow and green).
RED_MARK, ORANGE_MARK, YELLOW_MARK, GREEN_MARK = (V.key(f"runway.{n}").code for n in (1, 3, 5, 8))
ORANGE_PTS, YELLOW_PTS = 10, 40


def _mark(fill: float | None, over: bool, cfg: DigestConfig) -> str | None:
    """A clause's mark: `:warning:` when over ``alert_pct`` (`quota_marks: warning`), or a circle by its fill
    (`circles`); None unmarked or without a quota."""
    if cfg.quota_marks != "circles":
        return ALERT_MARK if over else None
    if fill is None:
        return None
    red = min(cfg.mark_pct, 100)
    return (RED_MARK if fill >= red else ORANGE_MARK if fill >= cfg.mark_pct - ORANGE_PTS
            else YELLOW_MARK if fill >= cfg.mark_pct - YELLOW_PTS else GREEN_MARK)


#: `quota_marks: runway` (specs/digest-runway-marks.md §2; the site's `digest/pools.ts` mirrors these names and rules):
#: growth is the fastest net fill over the look-backs the config's `RunwayRules` admit (`_growth`).
#: 🔴 under `RUNWAY_RED_D` days to full (or over quota), 🟠 under `RUNWAY_ORANGE_D` (or at least `RUNWAY_FULL_PCT` full),
#: 🟡 under `RUNWAY_YELLOW_D`, 🟢 otherwise; a clause under `DigestConfig.runway_text_days` (default 60) also shows its
#: rate and runway.
RUNWAY_RED_D, RUNWAY_ORANGE_D, RUNWAY_YELLOW_D = 3, 14, 30
RUNWAY_FULL_PCT = 95


@dataclass(frozen=True)
class Runway:
    """A quota group's runway at a scan: ``days`` to full at ``growth`` (its unit per day; None: no earlier scan in
    reach), ``math.inf`` when not growing, 0 when at or over quota. ``used``: what its quota counts now, set by a
    group's reading (`_group_runway`). ``span``: the look-back ``growth`` was measured over (`_span`: `12h`, `3d`,
    `1d6h`), ``since`` the scan it was measured from (the `over …` link's start)."""
    days: float
    growth: float | None
    used: float = 0.0
    span: str | None = None
    since: dt.datetime | None = None


def _hours(a: dt.datetime, b: dt.datetime) -> int:
    """The look-back a→b in whole hours, rounded as `_span` rounds it (a scan that drifted a minute still reads `1d`)."""
    return round((b - a).total_seconds() / 3600)


def _bursts(hist: list[tuple[dt.datetime, float]], t: dt.datetime, v: float, rules: RunwayRules) -> list[tuple[dt.datetime, float]]:
    """The ``hist`` points, ``short_days`` or more before ``t``, that ended a write of a pool between bursts
    (`RunwayRules.repeat_days`); none when the rule is off, the pool made fewer than two comparable writes, or it has been
    quiet past its own pace."""
    if rules.repeat_days is None:
        return []
    pts = [(ts, x) for ts, x in hist if t - dt.timedelta(days=rules.repeat_days + 1) <= ts < t]
    old = [ts for ts, _ in pts if ts <= t - dt.timedelta(days=rules.repeat_days)]
    pts = [p for p in pts if not old or p[0] >= old[-1]] + [(t, v)]
    added = [(b, b[1] - a[1]) for a, b in zip(pts, pts[1:])]
    biggest = max((x for _, x in added), default=0.0)
    ends = [p for p, x in added if x > 0 and x >= rules.repeat_share * biggest]
    gaps = [_hours(a[0], b[0]) for a, b in zip(ends, ends[1:])]
    short_h = 24 * rules.short_days
    if not gaps or _hours(ends[-1][0], t) > max(short_h, rules.repeat_quiet * max(gaps)):
        return []
    return [p for p in ends if _hours(p[0], t) >= short_h]


def _growth(hist: list[tuple[dt.datetime, float]], t: dt.datetime, v: float, free: float,
            rules: RunwayRules = RunwayRules()) -> tuple[float, str, dt.datetime] | None:
    """The fastest net fill per day reaching ``v`` at ``t`` from an earlier ``hist`` point (in order), the look-back it
    spans (`_span`) and the point. Of the points in the ``rules.reach_days + 1`` days before ``t``, every one from the
    latest at or before ``reach_days`` back on counts (all of them when none is that old), except that:
    - one under ``short_days`` back (`_hours`) counts only when the fill since it is at least ``short_share`` of
      ``free`` (what the quota has left at ``t``);
    - one ``short_days`` or more back that reads a fill counts only while the pool's recent rate, the larger of its rate
      since the latest such point and since its latest scan, is at least ``trend_share`` of that point's own rate (None:
      always). One that reads none (flat, or draining: its arrow points down) counts as ever.
    When that last rule drops a point, the pool has stopped or is between bursts: if its earlier ones make a pattern, the
    points that ended them (`_bursts`) count too, where they read a fill.
    None when no point counts. A tie names the longest look-back."""
    every = hist
    hist = [(ts, x) for ts, x in hist if t - dt.timedelta(days=rules.reach_days + 1) <= ts < t]
    old = [ts for ts, _ in hist if ts <= t - dt.timedelta(days=rules.reach_days)]
    short_h = 24 * rules.short_days

    def per_day(ts0: dt.datetime, v0: float) -> float:
        return (v - v0) / ((t - ts0).total_seconds() / 86400)

    longs = [p for p in hist if _hours(p[0], t) >= short_h]
    recent = max(per_day(*longs[-1]), per_day(*hist[-1])) if longs else 0.0
    best, dropped = None, False
    for ts0, v0 in hist:
        if old and ts0 < old[-1]:
            continue
        rate = per_day(ts0, v0)
        if _hours(ts0, t) < short_h:
            if v - v0 < rules.short_share * free:
                continue
        elif v > v0 and rules.trend_share is not None and recent < rules.trend_share * rate:
            dropped = True
            continue
        if best is None or rate > best[0]:
            best = (rate, _span(ts0, t), ts0)
    for ts0, v0 in _bursts(every, t, v, rules) if dropped else ():
        rate = per_day(ts0, v0)
        if v > v0 and (best is None or rate > best[0]):
            best = (rate, _span(ts0, t), ts0)
    return best


def _runway(free: float, growth: tuple[float, str, dt.datetime] | None) -> Runway:
    rate, span, since = growth if growth is not None else (None, None, None)
    if free <= 0:
        return Runway(0.0, rate, span=span, since=since)
    return Runway(free / rate if rate is not None and rate > 0 else math.inf, rate, span=span, since=since)


def _runway_mark(r: Runway, fill: float) -> str:
    """A pool's circle by its runway (`RUNWAY_*`)."""
    if r.days < RUNWAY_RED_D:
        return RED_MARK
    if r.days < RUNWAY_ORANGE_D or fill >= RUNWAY_FULL_PCT:
        return ORANGE_MARK
    return YELLOW_MARK if r.days < RUNWAY_YELLOW_D else GREEN_MARK


#: `quota_marks: runway-hue` (specs/digest-runway-marks.md §3): the workspace emoji `:runway-1:` (red) … `:runway-8:`
#: (green), the step one more than the number of these cut points (days to full) the runway reaches: under 1.8 days
#: (or over quota) 1, 60 days or more (or not filling) 8; log-spaced, 60^(k/7). The names carry no thresholds, so
#: these can move without re-uploading the emoji. A pool ≥ `RUNWAY_FULL_PCT` full is never calmer than
#: `RUNWAY_HUE_FULL_N` (the site's `digest/pools.ts` mirrors all three). A pool with a shape (`Bucket.shape`) gets
#: `:runway-<shape>-N:`, the same step in the same color; a circle keeps the plain `:runway-N:`.
RUNWAY_HUE_D = (1.8, 3, 6, 10, 19, 33, 60)
RUNWAY_HUE_FULL_N = 3


def _runway_hue(r: Runway, fill: float, shape: str = "circle") -> str:
    """A pool's `:runway-N:` / `:runway-<shape>-N:` by its runway (`RUNWAY_HUE_*`) and shape."""
    return V.runway(_hue_step(r, fill), shape)


def _hue_step(r: Runway, fill: float) -> int:
    """A pool's runway color, 1 (red) … 8."""
    n = 1 + sum(r.days >= c for c in RUNWAY_HUE_D)
    return min(n, RUNWAY_HUE_FULL_N) if fill >= RUNWAY_FULL_PCT else n


def _pool_chip(r: Runway, fill: float) -> str:
    """`quota_marks: arrow-chip`: the workspace emoji `:pool-chip-N-D:`, a white arrow at the pool's weekly growth rate (as the
    trend arrows' scale reads a percent) on a rounded square in its runway color."""
    d = deg(r.growth / r.used * 100 if r.growth is not None and r.used > 0 else 0, 7)
    return V.pool_chip(_hue_step(r, fill), d)


def _pool_mark(r: Runway, fill: float, shape: str, cfg: DigestConfig) -> str:
    """A pool's mark under `RUNWAY_MARKS`."""
    if cfg.quota_marks == "arrow-chip":
        return _pool_chip(r, fill)
    return _runway_hue(r, fill, shape) if cfg.quota_marks == "runway-hue" else _runway_mark(r, fill)


def _runway_text(r: Runway, cfg: DigestConfig, url: str | None = None) -> str:
    """`, +4.1 Ti/d over 3d, ≈8d to full` for a pool filling within ``cfg.runway_text_days`` days: its rate, the look-back
    that rate was measured over (`Runway.span`; `[over 3d](url)` with the pool's ``url`` over that look-back), and
    its runway (commas: ` · ` separates the pools); `''` otherwise (flat, shrinking, far off, or already over: its
    clause says so)."""
    if not 0 < r.days < cfg.runway_text_days or r.growth is None:
        return ""
    days = "<1d" if r.days < 1 else f"{shown_days(r.days)}d"
    over = "" if r.span is None else f" [over {r.span}]({url})" if url else f" over {r.span}"
    return f", +{r.growth:.1f} {cfg.unit.short}/d{over}, ≈{days} to full"


def _group_used(g: list[str], s: Scan | DayRow, q: Quota, cfg: DigestConfig) -> float:
    """What quota ``q`` counts of group ``g`` (bucket names) at scan / day ``s``: a zone's buckets summed (raw sizes,
    as `_zone_clause`), a lone bucket over ``q``'s classes (the primary's; the others' raw)."""
    def size(b: str) -> float:
        return s.tb if b == cfg.primary else s.extra.get(b, 0.0)
    if len(g) > 1:
        return sum(size(b) for b in g)
    return _scoped(s.tb, s.classes, q) if g[0] == cfg.primary else size(g[0])


def _group_runway(g: list[str], day: DayRow, cfg: DigestConfig) -> Runway | None:
    """The group's shortest runway over its quotas (a zone: the zone's), from ``day.hist``; None without a quota."""
    qs = (cfg.buckets[g[0]].quota,) if len(g) > 1 else (cfg.buckets[g[0]].quotas if g[0] in cfg.buckets else ())
    qs = tuple(q for q in qs if q is not None)
    if not qs:
        return None
    return min((_quota_runway(g, day, q, cfg) for q in qs), key=lambda r: r.days)


def _quota_runway(g: list[str], day: DayRow, q: Quota, cfg: DigestConfig) -> Runway:
    """Group ``g``'s runway against one quota ``q``, from ``day.hist``."""
    v = _group_used(g, day, q, cfg)
    hist = [(scan_ts(x.scan), _group_used(g, x, q, cfg)) for x in day.hist if x.scan < day.scan]
    free = q.bytes / cfg.unit.bytes - v
    return replace(_runway(free, _growth(hist, scan_ts(day.scan), v, free, cfg.runway)), used=v)


def _groups(day: DayRow, cfg: DigestConfig) -> list[list[tuple[str, float]]]:
    """The day's buckets (the primary first, then the extras in meta order) grouped by quota: buckets sharing a
    ``zone`` are one group, at the first one's position; every other bucket is its own."""
    groups: dict[str, list[tuple[str, float]]] = {}
    for b, tb in [(cfg.primary, day.tb), *day.extra.items()]:
        z = cfg.buckets[b].zone if b in cfg.buckets else None
        groups.setdefault(f"zone:{z}" if z else f"bucket:{b}", []).append((b, tb))
    return list(groups.values())


def _fill(g: list[tuple[str, float]], day: DayRow, cfg: DigestConfig) -> float | None:
    """A group's fullest quota, in percent (each quota over its own classes; a zone's over its buckets' sum); None
    without a quota."""
    if len(g) > 1:
        q = cfg.buckets[g[0][0]].quota
        return sum(tb for _, tb in g) / (q.bytes / cfg.unit.bytes) * 100 if q else None
    name, tb = g[0]
    b = cfg.buckets.get(name)
    classes = day.classes if name == cfg.primary else None
    return max((_scoped(tb, classes, q) / (q.bytes / cfg.unit.bytes) * 100 for q in b.quotas), default=None) if b else None


def _fill_after(g: list[tuple[str, float]], day: DayRow, cfg: DigestConfig) -> float | None:
    """A group's fullest share under its quotas' next changes (a resolved config's, `DigestConfig.quotas_at`: those due
    within ``quota_notice_days``); None when none is due."""
    if len(g) > 1:
        q = cfg.buckets[g[0][0]].quota
        return sum(tb for _, tb in g) / (q.changes[0].bytes / cfg.unit.bytes) * 100 if q and q.changes else None
    name, tb = g[0]
    b = cfg.buckets.get(name)
    classes = day.classes if name == cfg.primary else None
    return max((_scoped(tb, classes, q) / (q.changes[0].bytes / cfg.unit.bytes) * 100 for q in (b.quotas if b else ()) if q.changes),
               default=None)


def _clauses(day: DayRow, cfg: DigestConfig, runway: bool = False) -> list[tuple[str, float | None, bool, Runway | None, str]]:
    """Each group's clause (`_bucket_clause` / `_zone_clause`), its fill (`_fill`), whether that is at or over
    ``cfg.alert_pct``, its runway (`quota_marks: runway`, or ``runway``: the alert's, under any marks; else None), and its shape (`Bucket.shape`: a zone's members
    all state the same one; a bucket the config doesn't name has no quota, so no mark, and reads as a circle)."""
    out = []
    for g in _groups(day, cfg):
        clause = (_bucket_clause(*g[0], day.scan, day.since, cfg, day.slug, day.classes if g[0][0] == cfg.primary else None)
                  if len(g) == 1 else _zone_clause(g, day.scan, day.since, cfg, day.slug))
        fill = _fill(g, day, cfg)
        r = _group_runway([b for b, _ in g], day, cfg) if runway or cfg.quota_marks in RUNWAY_MARKS else None
        b = cfg.buckets.get(g[0][0])
        out.append((clause, fill, cfg.alert_pct is not None and fill is not None and fill >= cfg.alert_pct, r, b.shape if b else "circle"))
    return out


def shown_days(days: float) -> float:
    """A runway's days as the replies show them (`_runway_text`'s `≈Nd`): rounded (half to even, as `{:.0f}`), 0 under a
    day (`<1d`); not filling (`math.inf`) as is."""
    return days if not math.isfinite(days) else 0 if days < 1 else round(days)


def _alerting(fill: float | None, r: Runway | None, cfg: DigestConfig, after: float | None = None) -> bool:
    """Whether a quota group raises the quota alert: at or over ``cfg.alert_pct``, or within ``cfg.alert_days`` of full
    as the replies show its runway (`shown_days`: `≈3d` alerts at 3, so anything under 3.5 days; `_group_runway`: over
    quota is 0 days, not filling never), or ``after`` (`_fill_after`: its share under a quota change due within
    ``quota_notice_days``) at or over ``cfg.alert_pct`` (unset: 100)."""
    return ((cfg.alert_pct is not None and fill is not None and fill >= cfg.alert_pct)
            or (cfg.alert_days is not None and r is not None and shown_days(r.days) <= cfg.alert_days)
            or (after is not None and after >= (100 if cfg.alert_pct is None else cfg.alert_pct)))


def alert_body(month: Month, cfg: DigestConfig) -> str | None:
    """The quota alert reply's body: every group at or over ``cfg.alert_pct``, within ``cfg.alert_days`` of full, or
    facing a quota change it would be over (`_alerting`) as of the month's latest scan (its quotas as then in force), once each, with its runway as the replies show it (`_runway_text`: rate,
    look-back window, days to full; none when flat, far off or already over, which its clause says), else None (no
    threshold, none raising it, or a closed month: the next month's thread carries it)."""
    if (cfg.alert_pct is None and cfg.alert_days is None) or month.closed:
        return None
    last = month.rows[-1]
    day = _row(last.date, last, None, seen=month.pre + month.lead + month.rows)
    cfg = cfg.quotas_at(scan_ts(day.scan))
    over = [(c + (_runway_text(r, cfg, _pool_url([b for b, _ in g], day.scan, r.since, cfg, day.slug) if r.since else None) if r else ""), f)
            for (c, f, _, r, _), g in zip(_clauses(day, cfg, runway=True), _groups(day, cfg))
            if _alerting(f, r, cfg, _fill_after(g, day, cfg))]
    if cfg.quota_marks == "circles":
        over.sort(key=lambda c: -c[1])
    over = [c for c, _ in over]
    if not over:
        return None
    return f"**Quota alert**: {' · '.join(over)} · _as of {_stamp(last.scan)}_"


def _days(n: float) -> str:
    return f"{n:g} day{'' if n == 1 else 's'}"


def resolved_note(month: Month, cfg: DigestConfig) -> str:
    """The line a resolved quota alert gains (`digest.resolved_alert`): why (every quota back under ``cfg.alert_pct``
    and more than ``cfg.alert_days`` from full, whichever are set; or the month closed: its next thread carries any
    alert), then the scan it resolved at, as the alert's own line ends (`· _as of 11/30 12:03Z_`). Never a colon after
    the time: Slack reads `12:03Z: …`'s `:03Z:` as an emoji shortcode (a blank box on mobile, cw 2026-11-30)."""
    last = month.rows[-1] if month.rows else None
    when = f" · _as of {_stamp(last.scan)}_" if last else ""
    under = [*([f"back under {cfg.alert_pct:g}%"] if cfg.alert_pct is not None else []),
             *([f"more than {_days(cfg.alert_days)} from full"] if cfg.alert_days is not None else [])]
    why = "the month closed; its next thread carries any alert" if month.closed else f"every quota is {' and '.join(under)}"
    return f":white_check_mark: Resolved: {why}{when}" if when else f":white_check_mark: Resolved: {why}."


@dataclass(frozen=True)
class Scan:
    """One scan's row: total (TiB, or the config's `units`) + object count, with deltas vs. the previous
    scan (``dtb``/``dobjs``/``hours`` are ``None`` only if no prior scan)."""

    scan: str
    tb: float
    objs: int
    dtb: float | None
    dobjs: int | None
    hours: float | None
    # the non-primary buckets' TiB (`meta.buckets` minus the primary), in
    # meta order; empty on single-bucket scans
    extra: dict[str, float] = field(default_factory=dict)
    # its canonical `?d=` slug (`scan_slugs`); None: its minute
    slug: str | None = field(default=None, compare=False)
    # the primary's per-storage-class sizes (`class_bytes`, unrounded, in the digest's units); None: the meta has none
    classes: dict[int, float] | None = field(default=None, compare=False)
    # what started it (its first run's `scan_runs.trigger`, `scan_triggers`); None: unrecorded
    trigger: str | None = field(default=None, compare=False)

    @property
    def date(self) -> str:
        return self.scan[:10]

    def replyable(self, reply_hour: int) -> bool:
        """Can be its day's `sender` reply scan: from ``reply_hour`` UTC on, and not manual (a hand-run scan only
        stands in, `day_rows`; for one without a recorded trigger the clock alone decides)."""
        return scan_ts(self.scan).hour >= reply_hour and self.trigger != "manual"


def primary_totals(m: dict, primary: str, unit: int = TIB) -> tuple[int, int, dict[str, float]]:
    """A meta.json's ``(total_bytes, total_objects, extra)`` for the digest:
    the primary bucket's totals from ``buckets`` when present (else the flat
    totals), ``extra`` = the other buckets' sizes in ``unit`` bytes (TiB)."""
    bk = m.get("buckets") or {}
    if primary in bk:
        p = bk[primary]
        return int(p["total_bytes"]), int(p["total_objects"]), {b: v["total_bytes"] / unit for b, v in bk.items() if b != primary}
    return int(m["total_bytes"]), int(m["total_objects"]), {}


def primary_classes(m: dict, primary: str, unit: int = TIB) -> dict[int, float] | None:
    """A meta.json's per-storage-class sizes (``class_bytes``, in ``unit`` bytes) for the primary bucket: its
    ``buckets`` entry's when the meta has one, else the flat ones; None when they're absent."""
    bk = m.get("buckets") or {}
    cb = bk[primary].get("class_bytes") if primary in bk else m.get("class_bytes")
    return None if cb is None else {int(c): b / unit for c, b in cb.items()}


def rows_from_meta(dated_meta: list[tuple[str, dict]], primary: str, now: dt.datetime | None = None, unit: int = TIB,
                   triggers: Mapping[str, str] | None = None) -> list[Scan]:
    """Build ``Scan`` rows from ``(scan_id, meta.json)`` pairs in scan order, each with its canonical slug
    (`scan_slugs`, as of ``now``) and its trigger (``triggers``, `scan_triggers`); sizes in ``unit`` bytes (TiB)."""
    out: list[Scan] = []
    slugs = scan_slugs(dated_meta, now)
    ptb = pobjs = pts = None
    for scan, m in dated_meta:
        ts = scan_ts(scan)
        b, objs, extra = primary_totals(m, primary, unit)
        tb = b / unit
        out.append(
            Scan(
                scan=scan,
                tb=round(tb, 1),
                objs=objs,
                dtb=round(tb - ptb, 1) if ptb is not None else None,
                dobjs=objs - pobjs if pobjs is not None else None,
                hours=(ts - pts).total_seconds() / 3600 if pts is not None else None,
                extra={k: round(v, 1) for k, v in extra.items()},
                slug=slugs[scan],
                classes=primary_classes(m, primary, unit),
                trigger=(triggers or {}).get(scan),
            )
        )
        ptb, pobjs, pts = tb, objs, ts
    return out


def _dextra(cur: Scan, prev: Scan | None) -> dict[str, float | None]:
    """Per extra bucket, Δ TiB vs ``prev`` (None when ``prev`` lacks it)."""
    return {b: round(tb - prev.extra[b], 1) if prev and b in prev.extra else None for b, tb in cur.extra.items()}


@dataclass(frozen=True)
class Month:
    """A month's scans: ``rows`` (in-month, chronological) and ``lead`` (every
    scan of the last calendar day before the month — the baseline for the
    first delta of either reply variant; empty for the first month ever)."""

    lead: list[Scan]
    rows: list[Scan]
    # a scan exists AFTER the month: its last day is over, so `sender`'s
    # stand-in rule applies to it too (a month converged once it has ended)
    closed: bool = False
    # the OP window's scans before ``lead`` (`window_scans`): its earlier weekly summaries, look-back figure and plot
    pre: list[Scan] = field(default_factory=list)

    def window(self, m: dt.date) -> tuple[dt.date, list[Scan]]:
        """The OP window's first day (`window_start`, to the latest scan) and every scan this holds, in order."""
        return window_start(m, dt.date.fromisoformat(self.rows[-1].date)), self.pre + self.lead + self.rows

    def back(self, m: dt.date) -> Scan:
        """The window's baseline (its look-back figure's, its plot's first point, its diff map's start): the last scan
        before its first day, else the earliest this holds (a store younger than the window)."""
        start, seen = self.window(m)
        before = [r for r in seen if r.date < start.isoformat()]
        return before[-1] if before else seen[0]

    @property
    def base(self) -> Scan:
        """Month-to-date / first-week baseline: the last pre-month scan, else
        the month's first scan (a zero-length month-to-date)."""
        return self.lead[-1] if self.lead else self.rows[0]


@dataclass(frozen=True)
class DayRow:
    """One UTC day's reply: its ``scan`` (the day's first scan for the
    ``sender`` variant, last for ``body``) and the delta to the prior day's
    reply scan (``None`` fields = no prior)."""

    date: str
    scan: str
    tb: float
    dtb: float | None
    hours: float | None
    since: dt.datetime | None  # the prior reply scan's instant (the diff link's look-back)
    extra: dict[str, float] = field(default_factory=dict)  # the other buckets' TiB
    dextra: dict[str, float | None] = field(default_factory=dict)  # …and Δ vs the prior reply scan
    provisional: bool = False  # `sender`: the day's latest scan before its reply scan has landed
    slug: str | None = field(default=None, compare=False)  # `scan`'s canonical `?d=` slug; None: its minute
    classes: dict[int, float] | None = field(default=None, compare=False)  # `scan`'s primary per class (`Scan.classes`)
    # the scans up to and including `scan`, its runway's history (`_growth` keeps those within its look-back)
    hist: tuple[Scan, ...] = field(default=(), compare=False)
    # the prior day's reply scan (each pool's change, `_pool_change`); None: none
    prev: Scan | None = field(default=None, compare=False)


def day_rows(month: Month, variant: str, reply_hour: int, provisional: bool = False) -> list[DayRow]:
    """One ``DayRow`` per in-month UTC day that has its reply scan.

    ``sender``: the day's first scan at/after ``reply_hour`` UTC that wasn't
    started by hand (`Scan.replyable`: the morning cron scan; posted once,
    never edited). A day whose morning scan hasn't landed yet has no row — unless a later day has already started (or the month
    is ``closed``), in which case the day's LAST scan stands in, so a missed
    12:01Z scan still yields exactly one reply per day; ``provisional``
    gives that still-open day (only ever the last) a ``provisional`` row
    over its latest scan instead. ``body``: the day's LAST scan so far (the
    reply is re-edited as the day's scans land)."""
    if variant not in VARIANTS:
        raise ValueError(f"variant must be one of {VARIANTS}, not {variant!r}")
    seen = month.pre + month.lead + month.rows
    days: OrderedDict[str, list[Scan]] = OrderedDict()
    for r in month.lead + month.rows:
        days.setdefault(r.date, []).append(r)
    out: list[DayRow] = []
    prev: Scan | None = None
    for i, (date, rs) in enumerate(days.items()):
        if variant == "body":
            s = rs[-1]
        else:
            later = i + 1 < len(days) or month.closed  # some scan of a later day exists
            s = next((r for r in rs if r.replyable(reply_hour)), rs[-1] if later else None)
            if s is None:
                if provisional and date >= month.rows[0].date:
                    # the day's morning scan is still to come: its numbers so far
                    out.append(_row(date, rs[-1], prev, provisional=True, seen=seen))
                continue
        if date >= month.rows[0].date:
            out.append(_row(date, s, prev, seen=seen))
        prev = s
    return out


def _row(date: str, s: Scan, prev: Scan | None, provisional: bool = False, seen: list[Scan] | tuple[Scan, ...] = ()) -> DayRow:
    """``date``'s reply over scan ``s``, Δ vs ``prev`` (the prior day's reply scan); ``seen`` (chronological) gives
    its runway history."""
    return DayRow(
        hist=tuple(x for x in seen if x.scan <= s.scan),
        date=date,
        scan=s.scan,
        tb=s.tb,
        dtb=round(s.tb - prev.tb, 1) if prev else None,
        hours=(scan_ts(s.scan) - scan_ts(prev.scan)).total_seconds() / 3600 if prev else None,
        since=scan_ts(prev.scan) if prev else None,
        extra=s.extra,
        dextra=_dextra(s, prev),
        provisional=provisional,
        slug=s.slug,
        classes=s.classes,
        prev=prev,
    )



def _headline(day: DayRow, cfg: DigestConfig) -> tuple[float, float]:
    """A reply's headline size and change: the primary's, or (`total_headline`) every bucket's, a bucket with no
    earlier scan adding to the size but not the change, as the OP's `layout: pools` totals."""
    if not cfg.total_headline:
        return day.tb, 0.0 if day.dtb is None else day.dtb  # a rounded decrease's `-0.0` kept (`_tb`)
    moved = (day.dtb or 0) + sum(v for v in day.dextra.values() if v is not None)
    return round(day.tb + sum(day.extra.values()), 1), round(moved, 1)


def as_of(day: DayRow) -> str:
    """A day's reply's last line: the scan its numbers are from (`_as of 11/29 12:03Z_`, the OP's stamp), so a reply read
    beside the OP's later numbers says which scan it is (Ryan, 2026-11-29)."""
    return f"\n_as of {_stamp(day.scan)}_"


def reply(day: DayRow, variant: str, cfg: DigestConfig, stamp: bool = True) -> Reply:
    """One day's reply. ``sender``: headline as the sender name (plain text --
    Slack renders no links/emoji/markdown there), trend-arrow avatar, the
    per-bucket tail as the body. ``body``: everything in the body under the
    static ``cfg.title`` sender, headline bold, arrow as the leading emoji.
    Either ends with its scan's time (`as_of`; ``stamp`` off: a weekly reply's
    day line, `day_line`). The arrow projects the day's Δ% over its real
    interval to a weekly rate. A ``provisional`` day (``sender``) keeps a fixed
    sender + neutral icon — both outlive every edit — and carries the numbers
    so far, as of its latest scan, in the body."""
    tb, dtb = _headline(day, cfg)
    mult = HOURS_PER_WEEK / day.hours if day.hours else 7.0
    d = deg(_pct_val(dtb, tb), mult)
    size = f"{tb:,.0f} {cfg.unit.name} ({_tb(dtb)}, {_pct(dtb, tb)}%)"
    # Each bucket as a linked `% of quota (free)` clause (the bucket names are
    # the over-time links; one bucket alone gets a trailing ↗ instead).
    tail = _tail(day, cfg)
    if day.provisional:
        url = _diff_url(day.scan, day.since, cfg.site_url, slug=day.slug)
        return Reply(f"{_md(day.date)} · so far", f"{V.trend(d)} **{size}** · [as of {_stamp(day.scan, day=False)}]({url}){_tail_sep(cfg)}{tail}", icon_emoji=PROVISIONAL_ICON)
    foot = as_of(day) if stamp else ""
    if variant == "sender":
        return Reply(f"{_md(day.date)} — {size}", tail + foot, icon_url=f"{cfg.need('icons_base')}/arrows/av_deg{d}.png?v={AVATAR_REV}")
    if variant == "body":
        url = _diff_url(day.scan, day.since, cfg.site_url, slug=day.slug)
        return Reply(cfg.title, f"{V.trend(d)} [{_md(day.date)}]({url}) — **{size}**{_tail_sep(cfg)}{tail}{foot}", **cfg.op_sender())
    raise ValueError(f"variant must be one of {VARIANTS}, not {variant!r}")


def day_line(day: DayRow, cfg: DigestConfig) -> DayLine:
    """``day``'s line in a weekly reply: the ``body`` variant's text over the ``sender`` variant's day (its morning
    scan, so each day's change is the daily reply's)."""
    return DayLine(dt.date.fromisoformat(day.date), day.scan, reply(day, "body", cfg, stamp=False).body)


def week_summary(days: list[DayRow], cfg: DigestConfig) -> str:
    """A weekly reply's first line: the week so far over ``days``, its arrow at the week's rate."""
    tb = _headline(days[-1], cfg)[0]
    dtb = round(sum(_headline(d, cfg)[1] for d in days), 1)
    hours = sum(d.hours or 24 for d in days)
    d = deg(_pct_val(dtb, tb), HOURS_PER_WEEK / hours)
    return f"{V.trend(d)} *week:* **{_tb(dtb)} {cfg.unit.name} ({_pct(dtb, tb)}%)**"


def scan_triggers(runs: Iterable[Mapping]) -> dict[str, str]:
    """Each scan's trigger: its first run's (by start; a hand resume of a cron scan doesn't make it manual), from
    `scan_runs` rows. A scan whose first run recorded none is absent."""
    first: dict[str, Mapping] = {}
    for r in sorted(runs, key=lambda r: (r.get("started_ts") is None, r.get("started_ts") or 0)):
        first.setdefault(r["scan"], r)
    return {s: r["trigger"] for s, r in first.items() if r.get("trigger")}


def site_triggers(cfg: DigestConfig) -> dict[str, str]:
    """`scan_triggers` over the site's `/api/scan-runs` (the primary store's runs), as the job (`$SITE_TOKEN`); {} with
    no token (a note on stderr: replies go by the clock) or a site without run records."""
    from .deploy import site_token
    from .site import get_json

    token = site_token()
    if not token:
        _err("digest: no site token ($SITE_TOKEN): no scan triggers, replies go by the clock")
        return {}
    res = get_json(cfg.site_url, token, "/api/scan-runs")
    return scan_triggers(s["run"] for s in res["runs"]) if res.get("configured") else {}


def load_month(root: str, month: dt.date, primary: str, unit: int = TIB, triggers: Mapping[str, str] | None = None,
               as_of: dt.date | None = None, now: dt.datetime | None = None) -> Month | None:
    """The month's scans from ``root`` (``gs://<bucket>/snapshots/cw``), sizes in ``unit`` bytes, each with its trigger
    (``triggers``), with ``lead`` = every scan of the last calendar day before it, ``pre`` = the OP window's scans
    before that (`window_scans`), ``closed`` once a later month's scan exists; ``as_of``: only the scans through that
    day (`scans_as_of`); ``now``: the slugs' clock (`scan_slugs`; default the current time). None if the month has no
    scans."""
    scans = scans_as_of(list_scans(root), as_of)
    w = load_window(root, month, scans)
    if w is None:
        return None
    lead, in_month = w
    pre = read_metas(root, window_scans(scans, month, (lead or in_month)[0][0]))
    rows = rows_from_meta(pre + lead + in_month, primary, now=now, unit=unit, triggers=triggers)
    n, k = len(pre), len(pre) + len(lead)
    return Month(lead=rows[n:k], rows=rows[k:], closed=scans[-1] > in_month[-1][0], pre=rows[:n])


def primary_node(tree: dict, primary: str) -> dict:
    """The primary bucket's node of a scan's `tree.json` (`{n: <store label>,
    …, c: [<bucket>…]}`): by name, else the first child (single-bucket scans
    named the bucket after the layer-2 file)."""
    return next((c for c in tree["c"] if c["n"] == primary), tree["c"][0])


def load_tree(root: str, scan: str, primary: str) -> dict:
    """The primary bucket's node of a scan's `tree.json` (`<root>/<scan>/tree.json`)."""
    from disk_tree import blobfs

    return primary_node(json.loads(blobfs.read_text(f"{root.rstrip('/')}/{scan}/tree.json")), primary)



class QuotaTemplate:
    """The `quota` template over a :class:`DigestConfig` (see `digest.Template`)."""

    variants = VARIANTS
    edited_variants = ("body", "weekly")
    track_scan = True

    def __init__(self, cfg: DigestConfig, as_of: dt.date | None = None):
        self.cfg = cfg
        self.as_of = as_of

    def load(self, root: str, month: dt.date) -> Month | None:
        return load_month(root, month, self.cfg.primary, self.cfg.unit.bytes, site_triggers(self.cfg), self.as_of)

    def n_scans(self, month: Month) -> int:
        return len(month.rows)

    def op_body(self, month: Month, m: dt.date, plot_url: str | None, prev_url: str | None = None, next_url: str | None = None) -> str:
        return site_render(self.cfg, self.rows_json(month), m, plot_url, prev_url, next_url)["text"]

    def image_request(self, month: Month, m: dt.date) -> dict:
        return site_render(self.cfg, self.rows_json(month), m)["image"]

    def rows_json(self, month: Month) -> dict:
        """The month's scans as the site's renderer reads them (`src/digest/quota.ts` `QuotaRows`)."""
        def scan(r: Scan) -> dict:
            return {"scan": r.scan, "slug": r.slug, "tb": r.tb, "extra": r.extra, "classes": None if r.classes is None else {str(c): v for c, v in r.classes.items()},
                    "objs": r.objs}

        return {"template": "quota", "closed": month.closed, "pre": [scan(r) for r in month.pre],
                "lead": [scan(r) for r in month.lead], "rows": [scan(r) for r in month.rows]}

    def reply_json(self, month: Month) -> dict:
        """What the replies render under, beyond `cfg_json` and `rows_json` (`src/digest/quotaReply.ts` `ReplyCfg`)."""
        c = self.cfg
        triggers = {r.scan: r.trigger for r in month.pre + month.lead + month.rows if r.trigger}
        return {"quota_marks": c.quota_marks, "total_headline": c.total_headline, **({"reply_lines": True} if c.reply_lines else {}), "reply_hour": c.reply_hour, "provisional": c.provisional,
                "alert_pct": c.alert_pct, **({} if c.alert_days is None else {"alert_days": c.alert_days}), "op_sender": c.op_sender(),
                "avatar_rev": AVATAR_REV, "triggers": triggers}

    def units(self, month: Month, variant: str, platform: str = "slack") -> list[Unit]:
        if variant == "weekly":
            # the `sender` variant's days (each its morning scan, the day the daily replies and the site's `?d=` links
            # date a change by), each rendered as the `body` variant's line
            days = day_rows(month, "sender", self.cfg.reply_hour)
            return weekly_units([day_line(d, self.cfg) for d in days], lambda i, j: week_summary(days[i:j + 1], self.cfg), self.cfg.op_sender())
        stamp = self.stamp_key(month, variant) if platform == "slack" else None
        return [Unit(day.date, day.scan, reply(day, variant, self.cfg, stamp=day.date == stamp)) for day in day_rows(month, variant, self.cfg.reply_hour)]

    def stamp_key(self, month: Month, variant: str) -> str | None:
        """The one day reply that ends with its scan's time (`as_of`): the newest scan's day's, while the month is open
        (Ryan, 2026-11-30: the stamp says which scan a day still under way reads; a later day's first scan, or the
        month's close, takes it off). A weekly reply's day lines never carry it."""
        return None if variant == "weekly" or month.closed or not month.rows else month.rows[-1].date

    def alert(self, month: Month) -> str | None:
        return alert_body(month, self.cfg)

    def alert_resolved(self, month: Month) -> str:
        return resolved_note(month, self.cfg)

    def provisional(self, month: Month, variant: str) -> Unit | None:
        """The still-open day's provisional reply (``sender`` only), else None."""
        if variant != "sender":
            return None
        rows = day_rows(month, variant, self.cfg.reply_hour, provisional=True)
        day = rows[-1] if rows and rows[-1].provisional else None
        return Unit(day.date, day.scan, reply(day, variant, self.cfg)) if day else None

    def render_plot(self, month: Month, m: dt.date, out: Path, root: str | None = None) -> None:
        """The OP's image, drawn by the site (`POST /api/digest-image`): the month's usage line against the quota,
        over the in-app diff map of the headline interval (the lead-in scan → the latest). Authenticated as the job
        (`$SITE_TOKEN`); ``root`` is unused (the site reads the diff from its own index)."""
        from .deploy import site_token
        from .site import post_json

        token = site_token()
        if not token:
            raise PlotUnavailable("digest image: no site token ($SITE_TOKEN)")
        Path(out).write_bytes(post_json(self.cfg.site_url, token, "/api/digest-image", self.image_request(month, m)))
