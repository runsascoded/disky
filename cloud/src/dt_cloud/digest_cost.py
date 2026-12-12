"""The `cost` digest template: a reply per day, cost by storage class.

A day's reply is over its sender scan (`senders`): its first scan not started by hand (`Scan.trigger`, the site's
`digest_quota.site_triggers`); a manual scan stands in only for a day without one, once a later day has a scan (or the
month is over). Deltas run sender to sender.

Each reply's SENDER is the scan's size headline (date · TiB · Δ), its BODY the
$/mo (priced from the scan's storage-class bytes, ``cfg.prices``) + a linked
arrow to the day's diff, its avatar the colour-coded trend arrow
(`av_deg{N}.png?v=REV`). The OP: month-to-date headline beside the last 30 days' change, per-ISO-week bullets
(TiB + $/mo) over its window (the longer of the last 30 days and the month to date, specs/digest-rolling-window.md),
the previous month's thread, and a storage-class image over the window drawn by the site (`POST /api/digest-image`,
`kind: tiers`, with the month-to-date diff map).
Scan ids are `YYYY-MM-DD` or sub-daily `YYYY-MM-DDTHHMM` (UTC): a day may hold
several scans, its sender's link its own (specs/done/scan-ids-not-dates.md);
meta.json carries `total_bytes` + `class_bytes`. Design + rationale: specs/done/slack-digest-shape-c.md; the
engine: `digest`."""
from __future__ import annotations

import datetime as dt
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import emoji_vocab as V
from .digest import (
    AVATAR_REV, GIB, LINK_ARROW, MINUS, TIB, DayLine, DigestConfig, PlotUnavailable, Reply, Unit, _dlink, _pct, _pct_val, _tb,
    deg, list_scans, load_window, read_metas, scan_slugs, scan_ts, scans_as_of, site_render, weekly_units, window_scans,
    window_start,
)


def _usd(v: float) -> str:
    return ("+$" if v >= 0 else f"{MINUS}$") + f"{abs(v):,}"


@dataclass(frozen=True)
class Scan:
    """One scan's row: TiB total + per-class TiB + $/mo, with deltas vs. the
    previous scan (``dtb``/``dcost`` are ``None`` only if no prior scan)."""

    date: str  # the scan id (`YYYY-MM-DD[THHMM]`), not necessarily a bare date
    tb: float
    cost: int
    dtb: float | None
    dcost: int | None
    std: float
    near: float
    cold: float
    arch: float
    # the previous scan's id (the delta's baseline); None only if no prior scan
    prev: str | None = None
    # its canonical `?d=` slug (`scan_slugs`); None: its minute
    slug: str | None = field(default=None, compare=False)

    @property
    def day(self) -> dt.date:
        return dt.date.fromisoformat(self.date[:10])


@dataclass(frozen=True)
class Month:
    """A month's per-day rows (``rows``, each a reply) and the OP window's days before it (``pre``, `window_scans`:
    its earlier weekly summaries, look-back figure and plot; the first's delta over the day before)."""

    rows: list[Scan]
    pre: list[Scan] = field(default_factory=list)

    def window(self, month: dt.date) -> tuple[dt.date, list[Scan]]:
        """The OP window's first day (`window_start`, to the latest row) and every row this holds, in order."""
        return window_start(month, self.rows[-1].day), self.pre + self.rows

    def back(self, month: dt.date) -> tuple[float, str]:
        """The window's baseline (its look-back figure's, its diff map's start), as ``(TiB, scan id)``: the last row
        before its first day, else the earliest row's own baseline (a store younger than the window)."""
        start, seen = self.window(month)
        before = [r for r in seen if r.day < start]
        if before:
            return before[-1].tb, before[-1].date
        return seen[0].tb - (seen[0].dtb or 0), seen[0].prev or seen[0].date


def _cost(class_bytes: dict, prices: dict[str, float]) -> float:
    return sum(class_bytes.get(c, 0) / GIB * prices[c] for c in prices)


def rows_from_meta(dated_meta: list[tuple[str, dict]], prices: dict[str, float], now: dt.datetime | None = None,
                   slugs: Mapping[str, str] | None = None) -> list[Scan]:
    """Build ``Scan`` rows from ``(date, meta.json)`` pairs in date order, each with its canonical slug
    (``slugs``; default `scan_slugs` over the pairs, as of ``now``).

    The first pair seeds the delta for the second; callers pass one scan of
    lead-in before the window they want, then slice it off."""
    out: list[Scan] = []
    ptb = pcost = prev = None
    slugs = scan_slugs(dated_meta, now) if slugs is None else slugs
    for date, m in dated_meta:
        tb = m["total_bytes"] / TIB
        cb = m["class_bytes"]
        cost = round(_cost(cb, prices))
        out.append(
            Scan(
                date=date,
                tb=round(tb, 1),
                cost=cost,
                dtb=round(tb - ptb, 1) if ptb is not None else None,
                dcost=cost - pcost if pcost is not None else None,
                std=round(cb.get("1", 0) / TIB, 1),
                near=round(cb.get("2", 0) / TIB, 1),
                cold=round(cb.get("3", 0) / TIB, 1),
                arch=round(cb.get("4", 0) / TIB, 1),
                prev=prev,
                slug=slugs[date],
            )
        )
        ptb, pcost, prev = tb, cost, date
    return out




def senders(scans: list[str], triggers: Mapping[str, str], closed: bool = False) -> list[str]:
    """Each day's sender among ``scans`` (sorted ids): its first scan whose trigger (``triggers``, `scan_triggers`) isn't
    `manual` (unrecorded counts as scheduled); a day with only manual scans its last, once a later day has a scan or
    the month is ``closed`` (until then the day has none: its scheduled scan may yet land)."""
    days: OrderedDict[str, list[str]] = OrderedDict()
    for s in scans:
        days.setdefault(s[:10], []).append(s)
    out = []
    for i, ss in enumerate(days.values()):
        if (s := next((s for s in ss if triggers.get(s) != "manual"), None)) is not None:
            out.append(s)
        elif i + 1 < len(days) or closed:
            out.append(ss[-1])
    return out


def reply(r: Scan, cfg: DigestConfig, platform: str = "slack") -> Reply:
    """One day's reply, over its sender scan ``r``.

    Style B, mobile-first: the SENDER is the size headline (bold, plain text --
    Slack renders no links/emoji/markdown there), sized to not wrap on a phone;
    the BODY is one line: the cost + a link to the day's Diff section at EOL.
    The link text is per platform: Slack renders the bare ↗︎ glyph
    fine, Discord's is too small to notice, so there it reads "view →"
    (picked from a dozen candidates on 2026-09-15).
    The avatar is the day's colour-coded trend arrow (URL carries AVATAR_REV --
    Slack caches avatars per-URL, so glyph redesigns must bust it)."""
    d = r.day
    dtb = 0.0 if r.dtb is None else r.dtb  # `or 0` would drop a rounded decrease's `-0.0` (`_tb`)
    dcost = r.dcost or 0
    sender = f"{d.month}/{d.day} — {r.tb:,.0f} TiB ({_tb(dtb)}, {_pct(dtb, r.tb)}%)"
    url = f"{cfg.site_url}/?d={_dlink(r.date, r.slug)}#diff"
    link = f"· [view →]({url})" if platform == "discord" else f"[{LINK_ARROW}]({url})"
    body = f"${r.cost:,}/mo ({_usd(dcost)}) {link}"
    avatar = f"{cfg.need('icons_base')}/arrows/av_deg{_deg(r)}.png?v={AVATAR_REV}"
    return Reply(sender, body, icon_url=avatar)


def _hours(r: Scan) -> float:
    """``r``'s interval from the scan before it, in hours (24 when either id has no time: a daily scan keeps the fixed
    day even across a missed one)."""
    return (scan_ts(r.date) - scan_ts(r.prev)).total_seconds() / 3600 if r.prev and "T" in r.date + r.prev else 24


def _deg(r: Scan) -> int:
    """``r``'s trend arrow: its Δ% projected over its real interval to a weekly rate (a day: ×7)."""
    hours = _hours(r)
    return deg(_pct_val(r.dtb or 0, r.tb), 168 / hours if hours > 0 else 7)


def day_line(r: Scan, cfg: DigestConfig) -> DayLine:
    """``r``'s line in a weekly reply: its arrow, its day linked to its diff, the size and $/mo with their changes."""
    d, dtb, dcost = r.day, 0.0 if r.dtb is None else r.dtb, r.dcost or 0
    url = f"{cfg.site_url}/?d={_dlink(r.date, r.slug)}#diff"
    return DayLine(d, r.date, f"{V.trend(_deg(r))} [{d.month}/{d.day}]({url}) — **{r.tb:,.0f} TiB** ({_tb(dtb)}, "
                              f"{_pct(dtb, r.tb)}%) · ${r.cost:,}/mo ({_usd(dcost)})")


def week_summary(rows: list[Scan]) -> str:
    """A weekly reply's first line: the week so far over ``rows`` (its days), its arrow at the week's rate."""
    tb = rows[-1].tb
    dtb, dcost = round(sum(r.dtb or 0 for r in rows), 1), sum(r.dcost or 0 for r in rows)
    hours = sum(_hours(r) for r in rows)
    d = deg(_pct_val(dtb, tb), 168 / hours if hours > 0 else 1)
    return f"{V.trend(d)} *week:* **{_tb(dtb)} TiB ({_pct(dtb, tb)}%)** · {_usd(dcost)}/mo"


def load_month(root: str, month: dt.date, prices: dict[str, float], triggers: Mapping[str, str] | None = None,
               as_of: dt.date | None = None, now: dt.datetime | None = None) -> Month | None:
    """Per-day ``Scan`` rows for ``month`` (UTC), over each day's sender (`senders`, by ``triggers``), from ``root``'s
    snapshots (``gs://<bucket>/snapshots``: one ``<id>/meta.json`` per scan), each delta vs. the day before's sender,
    and the OP window's days before it (``pre``, `window_scans`); the earliest day's seeds the first delta and is
    sliced off; ``as_of``: only the scans through that day (`scans_as_of`); ``now``: the slugs' clock (`scan_slugs`;
    default the current time). None if the month has no scans."""
    scans = scans_as_of(list_scans(root), as_of)
    w = load_window(root, month, scans)
    if w is None:
        return None
    lead, in_month = w
    pairs = read_metas(root, window_scans(scans, month, (lead or in_month)[0][0])) + lead + in_month
    keep = set(senders([s for s, _ in pairs], triggers or {}, closed=scans[-1] > in_month[-1][0]))
    rows = rows_from_meta([p for p in pairs if p[0] in keep], prices, slugs=scan_slugs(pairs, now))
    n_before = len([s for s, _ in pairs[: len(pairs) - len(in_month)] if s in keep])
    # the earliest day only seeds the next one's delta
    return Month(rows=rows[n_before:], pre=rows[1:n_before])


class CostTemplate:
    """The `cost` template over a :class:`DigestConfig` (see `digest.Template`)."""

    variants = ("sender", "weekly")
    edited_variants = ("weekly",)
    track_scan = False

    def __init__(self, cfg: DigestConfig, as_of: dt.date | None = None):
        self.cfg = cfg
        self.as_of = as_of

    def load(self, root: str, month: dt.date) -> Month | None:
        from . import digest_quota

        return load_month(root, month, self.cfg.prices, digest_quota.site_triggers(self.cfg), self.as_of)

    def n_scans(self, data: Month) -> int:
        return len(data.rows)

    def op_body(self, data: Month, month: dt.date, plot_url: str | None, prev_url: str | None = None, next_url: str | None = None) -> str:
        return site_render(self.cfg, self.rows_json(data), month, plot_url, prev_url, next_url)["text"]

    def image_request(self, data: Month, month: dt.date) -> dict:
        return site_render(self.cfg, self.rows_json(data), month)["image"]

    def reply_json(self, data: Month) -> None:
        """The site doesn't re-render this template's replies."""
        return None

    def rows_json(self, data: Month) -> dict:
        """The month's rows as the site's renderer reads them (`src/digest/cost.ts` `CostRows`)."""
        def row(r: Scan) -> dict:
            return {"date": r.date, "slug": r.slug, "tb": r.tb, "cost": r.cost, "dtb": r.dtb, "dcost": r.dcost,
                    "std": r.std, "near": r.near, "cold": r.cold, "arch": r.arch, "prev": r.prev}

        return {"template": "cost", "pre": [row(r) for r in data.pre], "rows": [row(r) for r in data.rows]}

    def units(self, data: Month, variant: str, platform: str = "slack") -> list[Unit]:
        if variant == "weekly":
            rows = data.rows
            return weekly_units([day_line(r, self.cfg) for r in rows], lambda i, j: week_summary(rows[i:j + 1]), self.cfg.op_sender())
        return [Unit(r.date[:10], r.date, reply(r, self.cfg, platform)) for r in data.rows]

    def provisional(self, data: Month, variant: str) -> None:
        """A day's reply is posted once its sender is known: never provisional."""
        return None

    def stamp_key(self, data: Month, variant: str) -> None:
        """No reply carries its scan's time: a deployment scanning once a day never reads a reply behind its OP."""
        return None

    def alert_resolved(self, data: Month) -> str:
        return ":white_check_mark: Resolved."

    def alert(self, data: Month) -> None:
        """No quotas: never a quota alert."""
        return None

    def render_plot(self, data: Month, month: dt.date, out: Path, root: str | None = None) -> None:
        """The OP's image, drawn by the site (`POST /api/digest-image`, `kind: tiers`): the month's total line over
        its stacked storage classes. Authenticated as the job (`$SITE_TOKEN`); ``root`` is unused."""
        from .deploy import site_token
        from .site import post_json

        token = site_token()
        if not token:
            raise PlotUnavailable("digest image: no site token ($SITE_TOKEN)")
        Path(out).write_bytes(post_json(self.cfg.site_url, token, "/api/digest-image", self.image_request(data, month)))
