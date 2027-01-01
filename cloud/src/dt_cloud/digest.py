"""The monthly usage digest engine (`dt-cloud digest`): one Slack thread (or
its Discord twin) per calendar month — an OP edited in place as scans land
(month-to-date headline, per-ISO-week bullets, a hosted plot) plus one reply
per scan or per day, each reply's arrow colour-coding its trend. Posts through
`thrds`; converge state is a per-month JSON beside the snapshots, so every run
is idempotent and an interrupted backfill resumes. The current month's OP is
pinned in the channel, taking the pin from last month's (`pin_op`).

What a deployment chooses is DATA, a :class:`DigestConfig` (a preset in
:data:`PRESETS`, overlaid by ``--config FILE``): its template, title, site,
snapshot root, state layout, plot host, bucket labels and quotas, prices.
What differs in the posts lives in two TEMPLATES — opinionated styles,
neither intrinsic to one store (their old names, ``gcs`` and ``cw``, are accepted as
aliases: :data:`TEMPLATE_ALIASES`):

- ``cost`` (`digest_cost`): a reply per day (its first scheduled scan), the headline as the sender name,
  $/mo by storage class in the body, the site's storage-class image.
- ``quota`` (`digest_quota`): a reply per UTC day in two variants (``sender``: the
  headline as the sender name, posted once from the morning scan — optionally
  preceded by a ``provisional`` reply the earlier scans edit; ``body``: bold
  in the body, edited as the day's scans land), multi-bucket `% of quota
  (free)` clauses when quotas are configured, a quota sparkline + diff
  treemap plot.

A template is a small object (`load`, `rows_json`, `units`, `provisional`,
`render_plot`; its OP is the site's, `site_render`); this module holds everything else: arrow math, formatters,
scan ids and `?d=` link tokens, Discord emoji, snapshot listing, state IO,
plot hosting (`wrangler pages deploy`), and the converge shells
(`converge_slack`, `converge_slack_now`, `converge_discord`,
`redo_replies`). Design: specs/done/digest-unification.md; history:
specs/done/slack-digest-shape-c.md, specs/cw-slack-digest.md."""
from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import sys
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field, fields, replace
from functools import partial
from math import copysign
from pathlib import Path
from typing import Any, Protocol

from . import digest_backlinks as bl
from . import emoji_vocab
from .scan_id import META_PATH, min_slug, scan_slug, scan_time, start_key, times_needed

TIB = 1024**4
GIB = 1024**3
# Weekly-halving arrow buckets: |dpct| >= THRESH[i] -> deg (i+1)*10 (capped 80).
THRESH = [0.39, 0.78, 1.5, 3.1, 6.25, 12.5, 25, 50]
MINUS = "−"  # matches the site's unicode minus
# A Slack link's ↗: the NE arrow + the text-presentation selector (U+FE0E) renders as a font glyph in link colour; a
# bare ↗ is emoji-ized by Slack into :arrow_upper_right:, which a link can't wrap
LINK_ARROW = "\u2197\ufe0e"
HOURS_PER_WEEK = 168.0
# bump when the av_deg glyphs change: Slack caches avatars per-URL at post
# time, so a stable URL serves MIXED generations after a redesign.
AVATAR_REV = 4


@dataclass(frozen=True)
class Units:
    """The digest's size unit: its ``name`` (`TiB`), ``bytes`` per unit, and the
    ``short`` suffix of the reply tail's clauses (`Ti`)."""

    name: str
    bytes: int
    short: str


# `units:` in a digest config: binary TiB (the default), decimal TB (a store billed in TB, e.g. Hugging Face), or GB (a
# store of a few TB or less, whose days wouldn't show in TB's one decimal place)
UNITS = {"TiB": Units("TiB", TIB, "Ti"), "TB": Units("TB", 10**12, "T"), "GB": Units("GB", 10**9, "G")}


# ---- config -------------------------------------------------------------------


@dataclass(frozen=True)
class QuotaChange:
    """A quota's value from ``at`` (UTC) on: ``bytes``, ``name`` and ``short`` as `Quota`'s. ``why``: what changed it
    (a grant, a contract's end), named beside the plot's line at ``at``. ``known``: when it became known (a grant's
    date), before which no reply names it in advance (a re-rendered reply never announces what nobody knew yet); None:
    always known."""

    at: dt.datetime
    bytes: int
    name: str
    short: str | None = None
    why: str | None = None
    known: dt.datetime | None = None


@dataclass(frozen=True)
class Quota:
    """A bucket's quota: ``bytes``, its long ``name`` (the OP + plot: `1 PB`)
    and an optional ``short`` label (the reply tail: `1P`; None → SI from
    ``bytes``, see `digest_quota._qlabel`). ``classes``: the storage-class ids it
    counts (`meta.json` `class_bytes`; Hugging Face's public allowance counts
    class 1, its private one class 5); empty: every byte. ``changes``: its
    schedule, in time order: from each change's ``at`` on, the quota is that
    change's value (``bytes``/``name``/``short`` here: the value before the first);
    a change still to come is a known end (a grant's) or a raise. `at` resolves
    the value a scan is measured against. ``live``: where the provider states
    the quota now, `<source>:<key>` (`QUOTA_SOURCES`; `coreweave:US-EAST-02A`), which
    `dt-cloud quota check` compares with the value in force; None: no source.
    ``icon``: a Slack emoji the OP sets before the pool's bucket name (hf: `:earth_americas:` public, `:lock:`
    private), where a bucket's quotas are pools of their own."""

    bytes: int
    name: str
    short: str | None = None
    classes: tuple[int, ...] = ()
    changes: tuple[QuotaChange, ...] = ()
    live: str | None = None
    icon: str | None = None

    def at(self, t: dt.datetime, notice: dt.timedelta | None = None) -> Quota:
        """The quota in force at ``t`` (the last change at or before it, else the first value), its ``changes`` the
        ones still to come within ``notice`` of ``t`` (None: every one) and already ``known`` at ``t``. Resolve from
        the configured quota, never from a resolved one: the earlier values are gone."""
        if not self.changes:
            return self
        cur = next((c for c in reversed(self.changes) if c.at <= t), None)
        later = tuple(c for c in self.changes
                      if c.at > t and (c.known is None or c.known <= t) and (notice is None or c.at - t <= notice))
        if cur is None:
            return replace(self, changes=later)
        return Quota(cur.bytes, cur.name, cur.short, self.classes, later, self.live, self.icon)


@dataclass(frozen=True)
class Bucket:
    """Per-bucket display config: the reply tail's short ``label`` (default:
    the bucket name) and its ``quota`` (None: the tail shows raw TiB). Buckets
    naming the same ``zone`` share one quota (a CoreWeave zone quota covers
    every bucket in the zone): they must carry equal quotas, and the tail
    renders them as one clause against it. ``path`` is the bucket's path on
    the site, its links' target (None: ``/<bucket>``, a union-of-buckets
    site's; ``""``: the site root, a single-bucket store served there).
    ``more``: further quotas, each beside ``quota`` wherever it renders (YAML:
    ``quota`` as a list), e.g. a private allowance beside a public one; the
    plot draws ``quota`` only. ``shape`` (`QUOTA_SHAPES`): the bucket's mark under
    `quota_marks: runway-hue`, its color still the runway. A zone is one pool with
    one mark, so its buckets must state the same shape, as they do its quota."""

    label: str | None = None
    quota: Quota | None = None
    zone: str | None = None
    path: str | None = None
    more: tuple[Quota, ...] = ()
    shape: str = "circle"

    @property
    def quotas(self) -> tuple[Quota, ...]:
        return (self.quota, *self.more) if self.quota else ()

    def at(self, t: dt.datetime, notice: dt.timedelta | None = None) -> Bucket:
        """This bucket with each quota as in force at ``t`` (`Quota.at`)."""
        if not any(q.changes for q in self.quotas):
            return self
        return replace(self, quota=self.quota.at(t, notice) if self.quota else None, more=tuple(q.at(t, notice) for q in self.more))


@dataclass(frozen=True)
class RunwayRules:
    """Which look-backs a pool's runway is measured over (`digest_quota._growth`: its fill rate is the fastest net fill
    per day since any of them), the quota digest's ``runway`` config block; the site's `digest/pools.ts` mirrors it.

    - ``reach_days``: every scan from the latest at or before this many days back counts.
    - ``short_days``, ``short_share``: a look-back under ``short_days`` counts only once the pool has filled at least
      ``short_share`` of what is free since it: one checkpoint's write over 6 hours isn't a trend, a quarter of the
      headroom is.
    - ``trend_share``: a look-back of ``short_days`` or more that reads a fill (the pool holds more now than at that
      scan, by any amount) counts only while the pool's recent rate is at least this share of that look-back's own rate.
      The recent rate is the larger of two: since the latest scan at least ``short_days`` back, and since the latest
      scan. So an old burst stops setting the rate, and an alert, about a day after the pool stops or slows to a trickle,
      not once it ages out of ``reach_days``, while a slow, steady climb counts however small it is beside the quota. A
      look-back that reads no fill (the pool holds as much now as then, or less) always counts, so a draining pool's
      arrow still points down. Its cost: a pool that writes in bursts with quiet days between reads as stopped between
      them, unless the next rule sees their pattern. None turns this rule (and so the next) off: every such look-back
      counts.
    - ``repeat_days``, ``repeat_share``, ``repeat_quiet``: when ``trend_share`` drops a look-back, whether the pool has
      stopped or is between bursts. Its writes are the scans of the last ``repeat_days`` that added at least
      ``repeat_share`` of what the biggest one did. With two or more, and the quiet since the last at most
      ``repeat_quiet`` times the longest gap between them (or ``short_days``, if longer), it is between bursts, and the
      scan that ended each write ``short_days`` or more back counts: the fill since an earlier burst, over the time since
      it. So one burst is no pattern, and a pool that misses its own next one has stopped. None turns it off."""
    reach_days: float = 7
    short_days: float = 1
    short_share: float = 0.25
    trend_share: float | None = 0.01
    repeat_days: float | None = 14
    repeat_share: float = 0.5
    repeat_quiet: float = 1.5

    def json(self) -> dict:
        """The fields that differ from the defaults (the site's `DigestCfg.runway`; none: absent)."""
        return {f.name: getattr(self, f.name) for f in fields(self) if getattr(self, f.name) != f.default}


def _runway_rules(d: Any) -> RunwayRules:
    """A config's ``runway`` block, validated: each key one of `RunwayRules`' fields, a number in its range."""
    d = _keys("runway", d or {}, {f.name for f in fields(RunwayRules)})
    nullable = {"trend_share", "repeat_days"}
    for k, v in d.items():
        if not (isinstance(v, (int, float)) and not isinstance(v, bool)) and not (k in nullable and v is None):
            raise ValueError(f"digest config runway.{k}: expected a number{' or null' if k in nullable else ''}, got {v!r}")
    r = RunwayRules(**d)
    if not 0 < r.short_days <= r.reach_days:
        raise ValueError(f"digest config runway: short_days {r.short_days} is not a number of days in (0, reach_days {r.reach_days}]")
    if not 0 <= r.short_share <= 1:
        raise ValueError(f"digest config runway.short_share: {r.short_share} is not a share of the free space [0, 1]")
    if r.trend_share is not None and not 0 <= r.trend_share <= 1:
        raise ValueError(f"digest config runway.trend_share: {r.trend_share} is not a share of a look-back's rate [0, 1]")
    if r.repeat_days is not None and not r.short_days <= r.repeat_days <= 30:
        raise ValueError(f"digest config runway.repeat_days: {r.repeat_days} is not a number of days in [short_days {r.short_days}, 30]")
    if not 0 < r.repeat_share <= 1:
        raise ValueError(f"digest config runway.repeat_share: {r.repeat_share} is not a share of the biggest write (0, 1]")
    if not r.repeat_quiet >= 1:
        raise ValueError(f"digest config runway.repeat_quiet: {r.repeat_quiet} is not a multiple of the longest gap (1 or more)")
    return r


@dataclass(frozen=True)
class DigestConfig:
    """Everything a deployment passes the digest; no code forks.

    ``root``/``state``/``discord_state`` are templates: ``{DATA_BUCKET}`` reads
    the env (required); ``state`` is the Slack state dir
    under the data root (``{channel}``, ``{variant}`` interpolated),
    ``discord_state`` the Discord one (``{webhook}`` = the webhook id — a
    webhook can only edit its own messages), ``discord_webhook_env`` the env
    var holding the Discord webhook URL (None: `-w` only). ``icons_dir`` is where the plot is
    rendered and `wrangler pages deploy`ed from (relative: the cwd's or the
    repo checkout's); it lands on ``plot_project``'s ``plot_branch``, served at
    ``plot_base`` unless wrangler names its deployment URL. ``primary`` +
    ``buckets`` (quota template) pick the headline bucket and label/quota each;
    ``prices`` (cost template) are $/GiB-month by storage-class id.
    ``op_icon``: the month OP's sender icon (and the quota template's day line), a URL or a
    file under ``icons_base`` (the deployment's mark, e.g. ``mark.png``); unset, 📆.
    ``units`` (quota template): `TiB` (default), `TB` or `GB`, every size the digest
    renders (text and plot). ``diff_map``: the OP's plot carries the "What changed" map, whose cells name buckets and
    folders; False: the chart alone (a channel some of whose readers can't open the site). ``provisional`` (quota ``sender``): post a day's early scans as one
    provisional reply, edited in place, replaced by the final reply when the
    day's reply scan lands (see `digest_quota`). ``alert_pct`` (quota): a quota at
    or over this percent gets a `:warning:` in the daily replies, and the
    month's thread one alert reply also sent to the channel (Slack
    `reply_broadcast`), edited as its numbers move and struck through once every
    quota is back under (`resolved_alert`: it stays, so a quote or forward of it still opens); None: neither.
    ``alert_days`` (quota): a quota within this many days of full as its `≈Nd to full` reads (its runway: the fastest
    net fill over the look-backs ``runway`` admits, `RunwayRules`, `digest_quota._growth`; rounded: `≈3d` alerts at 3,
    so under 3.5 days; over quota is 0) also raises that alert; with ``alert_pct`` set too, either does, and each pool
    appears once, with its fill and runway. None: no time-to-full trigger. ``runway`` (quota): those look-backs' rules
    (`RunwayRules`; each key optional, its default otherwise).
    ``quota_marks`` (quota replies): `warning` (the default) keeps the
    clauses in config order, `:warning:` on those at or over ``alert_pct``; `circles` sorts them fullest first and
    marks each `:red_circle:` at or over ``mark_pct`` (``alert_pct``, else 90), `:large_orange_circle:` within 10
    points below, `:large_yellow_circle:` within 40, `:large_green_circle:` under that (specs/digest-quota-pressure.md);
    `runway` keeps config order and marks each by how soon it fills at its fastest recent growth (`digest_quota._runway_mark`,
    specs/digest-runway-marks.md); `runway-hue` the same with `:runway-1:` (red) … `:runway-8:` (green)
    workspace emoji, `:runway-<shape>-N:` for a bucket with a ``shape`` (`digest_quota._runway_hue`). The OP's text and plot request are the site's (`POST /api/digest-op`,
    the renderer `/admin/slack` previews with; specs/slack-preview-page.md), under ``params`` (the site's
    `src/digest/codec` string, `''`: the defaults). ``preview``: where each Slack converge writes the month's preview bundle
    (`preview_bundle`, for the site's `/admin/slack-preview`), a dir or URL template (``{channel}``,
    ``{variant}``) in the deployment's served store; None: none written. ``pin``: the current month's OP is pinned in
    the channel and the previous month's unpinned (`pin_op`; the bot needs ``pins:write``, and ``channels:join`` when
    it isn't a member); False: neither."""

    template: str
    title: str
    site_url: str
    root: str
    state: str
    discord_state: str = "digest/discord/{webhook}"
    discord_webhook_env: str | None = None
    icons_base: str = ""
    icons_dir: str = "job/icons"
    op_icon: str = ""
    plot_project: str = ""
    plot_branch: str = "main"
    plot_base: str = ""
    variant: str = "sender"
    reply_hour: int = 12
    provisional: bool = False
    primary: str | None = None
    # quota: a reply's headline totals every bucket the scan has, not the primary's alone
    total_headline: bool = False
    # quota: a reply's pools each on their own line, not ` · `-joined
    reply_lines: bool = False
    buckets: dict[str, Bucket] = field(default_factory=dict)
    prices: dict[str, float] = field(default_factory=dict)
    units: str = "TiB"
    diff_map: bool = True
    alert_pct: float | None = None
    # quota: a pool within this many days of full (`digest_quota.Runway.days`) raises the alert too (`alert_body`)
    alert_days: float | None = None
    # quota: a pool filling within this many days gets its rate and `≈Nd to full` in the replies and the alert
    runway_text_days: float = 60
    # quota: which look-backs a pool's runway is measured over (`RunwayRules`)
    runway: RunwayRules = RunwayRules()
    # quota: a scheduled quota change (`Quota.changes`) this many days out or nearer is named in the replies and the
    # OP (`0.1T private from 2/10`), and raises the alert when the pool would be at or over `alert_pct` (else full) under it
    quota_notice_days: float = 30
    # quota: under a brief `quota_marks` (`digest_quota.BRIEF_MARKS`), a pool under this share of its quota reads as just
    # `NN% of <quota>` (no headroom) and can share a line with the other quiet ones; 0: every pool its headroom (hf)
    quiet_pct: float = 25
    quota_marks: str = "warning"
    params: str = ""
    preview: str | None = None
    pin: bool = True
    # one reply under the OP carrying its plot split in two image blocks, the chart then the diff map
    # (`/api/digest-image` ``part``), to compare with the OP's single image (`_plot_parts`); off deletes a posted one
    split_reply: bool = False
    # a line under the quota alert and each daily reply per public message elsewhere linking to or forwarding it
    # (`digest_backlinks`); searched with a user token, `$SLACK_SEARCH_TOKEN` (`search:read`)
    backlinks: bool = False

    @property
    def unit(self) -> Units:
        return UNITS[self.units]

    @property
    def mark_pct(self) -> float:
        """The share `quota_marks: circles` marks red (orange within 10 points below): ``alert_pct``, else 90."""
        return 90.0 if self.alert_pct is None else self.alert_pct

    def need(self, key: str) -> str:
        """A deployment-resource field (``icons_base``, ``plot_base``,
        ``plot_project``): its value, or an exit naming it when it's unset.
        The presets carry no deployment's hosts; the ``-C`` file sets them."""
        v = getattr(self, key)
        if not v:
            raise SystemExit(f"digest config `{key}` is unset: set it in the deployment's config file (-C)")
        return v

    def op_sender(self) -> dict[str, str]:
        """The month's OP (and the quota template's day line) sender icon: ``op_icon`` (a URL, or a file under ``icons_base``, e.g.
        the deployment's mark) as ``icon_url``, else the 📆 emoji."""
        if not self.op_icon:
            return {"icon_emoji": ":calendar:"}
        return {"icon_url": self.op_icon if "://" in self.op_icon else f"{self.need('icons_base')}/{self.op_icon}"}

    def quotas_at(self, t: dt.datetime) -> DigestConfig:
        """This config with every quota as in force at ``t`` (`Quota.at`), each one's ``changes`` those due within
        ``quota_notice_days``: what a reply or the alert at a scan at ``t`` measures against."""
        if not any(q.changes for b in self.buckets.values() for q in b.quotas):
            return self
        notice = dt.timedelta(days=self.quota_notice_days)
        return replace(self, buckets={n: b.at(t, notice) for n, b in self.buckets.items()})

    @property
    def primary_quota(self) -> Quota | None:
        b = self.buckets.get(self.primary) if self.primary else None
        return b.quota if b else None

    @property
    def primary_quotas(self) -> tuple[Quota, ...]:
        b = self.buckets.get(self.primary) if self.primary else None
        return b.quotas if b else ()

    @property
    def host(self) -> str:
        """The site's host, the plot's corner credit."""
        return self.site_url.split("://", 1)[-1].rstrip("/")

    @property
    def slug(self) -> str:
        """`GCS usage` → `gcs-usage` (the Discord plot attachment's name)."""
        return re.sub(r"\s+", "-", self.title.strip().lower())

    def resolve_root(self) -> str:
        from .deploy import data_bucket
        return self.root.format(DATA_BUCKET=data_bucket())


PRESETS: dict[str, DigestConfig] = {
    # Template shape only: a deployment's site, hosts, buckets and quotas come
    # from its config file (``-C``); an empty ``site_url`` reads ``$SITE_URL``.
    "cost": DigestConfig(
        template="cost",
        title="Storage usage",
        site_url="",
        root="gs://{DATA_BUCKET}/snapshots",
        state="digest",
        # US list $/GiB-mo by GCS storage class id (1 Standard / 2 Nearline / 3 Coldline / 4 Archive)
        prices={"1": 0.02, "2": 0.01, "3": 0.004, "4": 0.0012},
    ),
    "quota": DigestConfig(
        template="quota",
        title="Storage usage",
        site_url="",
        root="gs://{DATA_BUCKET}/snapshots",
        # keyed by channel so a staging converge never masquerades as prod, and by
        # variant so both can be staged side by side
        state="digest/{channel}/{variant}",
    ),
}

_UNITS = {"": 1, "B": 1, "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15, "KI": 2**10, "MI": 2**20, "GI": 2**30, "TI": 2**40, "PI": 2**50}


def parse_bytes(v: int | str) -> int:
    """`910 TiB` / `100Ti` / `1 PB` / `10**15`-style int → bytes."""
    if isinstance(v, int):
        return v
    m = re.fullmatch(r"\s*([\d.]+)\s*([KMGTP]i?)?B?\s*", str(v), re.I)
    if not m:
        raise ValueError(f"not a size: {v!r}")
    return round(float(m.group(1)) * _UNITS[(m.group(2) or "").upper()])


TEMPLATES = ("cost", "quota")
#: Each template's old name → its name (deployments' configs and scan profiles still pass them); every input
#: (`-T`, a config file's ``template``, `config_from_dict`) goes through `canonical_template`, so nothing past it
#: sees an alias.
TEMPLATE_ALIASES = {"gcs": "cost", "cw": "quota"}


def canonical_template(name: str) -> str:
    """``name``, or the template its old name stands for; anything else raises ``ValueError``."""
    name = TEMPLATE_ALIASES.get(name, name)
    if name not in TEMPLATES:
        raise ValueError(f"digest template {name!r} is not one of {TEMPLATES}")
    return name


QUOTA_MARKS = ("warning", "circles", "runway", "runway-hue", "arrow-chip")
#: A bucket's `runway-hue` mark (`Bucket.shape`); the site's `digest/mrkdwn.ts` draws each.
QUOTA_SHAPES = ("circle", "square", "diamond", "triangle", "star")
# the scalar fields' accepted YAML types (`buckets` / `prices` are parsed below)
_SCALAR_TYPES: dict[str, tuple[type, ...]] = {
    "template": (str,), "title": (str,), "site_url": (str,), "root": (str,), "state": (str,),
    "discord_state": (str,), "discord_webhook_env": (str, type(None)), "icons_base": (str,),
    "icons_dir": (str,), "op_icon": (str,), "plot_project": (str,), "plot_branch": (str,), "plot_base": (str,),
    "variant": (str,), "reply_hour": (int,), "provisional": (bool,), "primary": (str, type(None)),
    "units": (str,), "alert_pct": (int, float, type(None)), "alert_days": (int, float, type(None)), "runway_text_days": (int, float), "quota_notice_days": (int, float), "quiet_pct": (int, float), "quota_marks": (str,), "params": (str,),
    "preview": (str, type(None)), "pin": (bool,), "split_reply": (bool,), "backlinks": (bool,), "diff_map": (bool,),
}


def _mapping(where: str, d: Any) -> dict:
    if not isinstance(d, dict):
        raise ValueError(f"digest config {where}: expected a mapping, got {type(d).__name__}")
    return d


def _keys(where: str, d: Any, allowed: set[str], required: set[str] = frozenset()) -> dict:
    """``d`` as a mapping with only ``allowed`` keys and every ``required`` one."""
    if bad := set(_mapping(where or "file", d)) - allowed:
        raise ValueError(f"unknown digest config keys{f' in {where}' if where else ''}: {sorted(bad)}")
    if missing := required - set(d):
        raise ValueError(f"digest config {where}: missing {sorted(missing)}")
    return d


def _bucket(name: str, b: dict | None) -> Bucket:
    b = _keys(f"buckets.{name}", b or {}, {"label", "quota", "zone", "path", "shape"})
    for k in ("label", "zone", "path"):
        if b.get(k) is not None and not isinstance(b[k], str):
            raise ValueError(f"digest config buckets.{name}.{k}: expected a string, got {b[k]!r}")
    shape = b.get("shape", "circle")
    if shape not in QUOTA_SHAPES:
        raise ValueError(f"digest config buckets.{name}.shape: {shape!r} is not one of {QUOTA_SHAPES}")
    q = b.get("quota")
    if q is None:
        return Bucket(b.get("label"), zone=b.get("zone"), path=b.get("path"), shape=shape)
    qs = [_quota(f"buckets.{name}.quota[{i}]", x) for i, x in enumerate(q)] if isinstance(q, list) else [_quota(f"buckets.{name}.quota", q)]
    if not qs:
        raise ValueError(f"digest config buckets.{name}.quota: an empty list")
    if b.get("zone") is not None and (len(qs) > 1 or qs[0].classes):
        raise ValueError(f"digest config buckets.{name}: a zone's quota is one quota over every class")
    return Bucket(b.get("label"), qs[0], b.get("zone"), b.get("path"), tuple(qs[1:]), shape)


#: The live quota sources a quota's ``live`` may name (`quota_check.SOURCES` reads them).
QUOTA_SOURCES = ("coreweave",)


def _quota(where: str, q: Any) -> Quota:
    q = _keys(where, q, {"bytes", "name", "short", "classes", "changes", "live", "icon"}, {"bytes", "name"})
    if q.get("icon") is not None and not (isinstance(q["icon"], str) and re.fullmatch(r":[a-z0-9_+-]+:", q["icon"])):
        raise ValueError(f"digest config {where}.icon: expected an emoji shortcode (`:lock:`), got {q['icon']!r}")
    live = q.get("live")
    if live is not None and not (isinstance(live, str) and live.partition(":")[0] in QUOTA_SOURCES and live.partition(":")[2]):
        raise ValueError(f"digest config {where}.live: expected `<source>:<key>`, a source one of {QUOTA_SOURCES}; got {live!r}")
    cs = q.get("classes", [])
    if not isinstance(cs, list) or not all(isinstance(c, int) and not isinstance(c, bool) for c in cs):
        raise ValueError(f"digest config {where}.classes: expected a list of storage-class ids, got {cs!r}")
    ch = q.get("changes", [])
    if not isinstance(ch, list):
        raise ValueError(f"digest config {where}.changes: expected a list, got {ch!r}")
    changes = tuple(_change(f"{where}.changes[{i}]", c) for i, c in enumerate(ch))
    if any(a.at >= b.at for a, b in zip(changes, changes[1:])):
        raise ValueError(f"digest config {where}.changes: not in time order (each `at` after the one before)")
    return Quota(parse_bytes(q["bytes"]), str(q["name"]), None if q.get("short") is None else str(q["short"]), tuple(cs), changes, live,
                 q.get("icon"))


def _change(where: str, c: Any) -> QuotaChange:
    c = _keys(where, c, {"at", "bytes", "name", "short", "why", "known"}, {"at", "bytes", "name"})
    for k in ("short", "why"):
        if c.get(k) is not None and not isinstance(c[k], str):
            raise ValueError(f"digest config {where}.{k}: expected a string, got {c[k]!r}")
    if not (b := parse_bytes(c["bytes"])) > 0:
        raise ValueError(f"digest config {where}.bytes: a quota is more than 0 bytes")
    known = None if c.get("known") is None else utc_at(f"{where}.known", c["known"])
    return QuotaChange(utc_at(where, c["at"]), b, str(c["name"]), c.get("short"), c.get("why"), known)


def utc_at(where: str, v: Any) -> dt.datetime:
    """A change's ``at`` (or ``known``) as a UTC instant: a date (its midnight), a datetime (naive: UTC), or an ISO
    8601 string (`2026-12-04`, `2026-12-04T13:35Z`)."""
    if isinstance(v, dt.datetime):
        t = v
    elif isinstance(v, dt.date):
        t = dt.datetime(v.year, v.month, v.day)
    elif isinstance(v, str):
        try:
            t = dt.datetime.fromisoformat(v)
        except ValueError:
            raise ValueError(f"digest config {where if where.endswith('.known') else f'{where}.at'}: not an ISO 8601 date or time: {v!r}") from None
    else:
        raise ValueError(f"digest config {where if where.endswith('.known') else f'{where}.at'}: expected a date or time, got {v!r}")
    return t.replace(tzinfo=dt.timezone.utc) if t.tzinfo is None else t.astimezone(dt.timezone.utc)


def iso_at(t: dt.datetime) -> str:
    """A change's ``at`` as `cfg_json` writes it (the site's `Date.parse` reads it): `2026-12-04T13:35:00Z`."""
    return f"{t.astimezone(dt.timezone.utc):%Y-%m-%dT%H:%M:%S}Z"


def _check_zones(buckets: dict[str, Bucket]) -> None:
    """Buckets sharing a ``zone`` share its quota and its mark, so they must state the same ones."""
    seen: dict[str, tuple[str, Quota | None, str]] = {}
    for name, b in buckets.items():
        if b.zone is None:
            continue
        first, q, shape = seen.setdefault(b.zone, (name, b.quota, b.shape))
        if q != b.quota:
            raise ValueError(f"digest config buckets.{name}: zone {b.zone!r} quota differs from buckets.{first}'s")
        if shape != b.shape:
            raise ValueError(f"digest config buckets.{name}: zone {b.zone!r} shape differs from buckets.{first}'s")


def config_from_dict(d: dict, base: DigestConfig | None = None) -> DigestConfig:
    """A config from a parsed YAML/JSON mapping, overlaid on ``base`` (default:
    the preset its ``template`` names). ``buckets`` map names to ``{label,
    quota: {bytes, name, short, classes, changes: [{at, bytes, name, short, why, known}], live, icon}, zone, path, shape}`` (``quota`` may be a list) (``bytes`` may be `910 TiB`), ``prices``
    storage-class ids to $/GiB-month. Validated: unknown keys (at any level),
    a wrong-typed value, an unknown template or ``units``, or an out-of-range
    ``reply_hour`` raise ``ValueError``."""
    d = dict(_keys("", d, {f.name for f in fields(DigestConfig)}))
    for k, types in _SCALAR_TYPES.items():
        # bool is an int subclass; `reply_hour: true` is a typo, not hour 1
        if k in d and (not isinstance(d[k], types) or (isinstance(d[k], bool) and bool not in types)):
            want = " or ".join("null" if t is type(None) else t.__name__ for t in types)
            raise ValueError(f"digest config {k}: expected {want}, got {d[k]!r}")
    if base is None and "template" not in d:
        raise ValueError(f"digest config: no template (one of {TEMPLATES}): a deployment names its own")
    if "template" in d:
        if (name := TEMPLATE_ALIASES.get(d["template"], d["template"])) not in TEMPLATES:
            raise ValueError(f"digest config template: {d['template']!r} is not one of {TEMPLATES}")
        d["template"] = name
    if "units" in d and d["units"] not in UNITS:
        raise ValueError(f"digest config units: {d['units']!r} is not one of {tuple(UNITS)}")
    if d.get("alert_pct") is not None and not 0 < d["alert_pct"] <= 100:
        raise ValueError(f"digest config alert_pct: {d['alert_pct']} is not a percent (0–100]")
    if d.get("alert_days") is not None and not d["alert_days"] > 0:
        raise ValueError(f"digest config alert_days: {d['alert_days']} is not a positive number of days")
    if "quota_notice_days" in d and not d["quota_notice_days"] > 0:
        raise ValueError(f"digest config quota_notice_days: {d['quota_notice_days']} is not a positive number of days")
    if "quiet_pct" in d and not 0 <= d["quiet_pct"] <= 100:
        raise ValueError(f"digest config quiet_pct: {d['quiet_pct']} is not a percent [0–100]")
    if "runway_text_days" in d and not d["runway_text_days"] > 0:
        raise ValueError(f"digest config runway_text_days: {d['runway_text_days']} is not a positive number of days")
    if "quota_marks" in d and d["quota_marks"] not in QUOTA_MARKS:
        raise ValueError(f"digest config quota_marks: {d['quota_marks']!r} is not one of {QUOTA_MARKS}")
    if not 0 <= d.get("reply_hour", 0) <= 23:
        raise ValueError(f"digest config reply_hour: {d['reply_hour']} is not a UTC hour (0–23)")
    base = base or PRESETS[d["template"]]
    if "buckets" in d:
        d["buckets"] = {str(name): _bucket(name, b) for name, b in _mapping("buckets", d["buckets"] or {}).items()}
        _check_zones(d["buckets"])
    if "prices" in d:
        prices = _mapping("prices", d["prices"] or {})
        if bad := {k: v for k, v in prices.items() if not isinstance(v, (int, float)) or isinstance(v, bool)}:
            raise ValueError(f"digest config prices: expected numbers, got {bad}")
        d["prices"] = {str(k): float(v) for k, v in prices.items()}
    if "runway" in d:
        d["runway"] = _runway_rules(d["runway"])
    return replace(base, **d)


def load_config(template: str, path: str | Path | None = None) -> DigestConfig:
    """The ``template`` preset, overlaid by the YAML/JSON file at ``path``."""
    template = canonical_template(template)
    if path is None:
        return PRESETS[template]
    import yaml

    return config_from_dict({"template": template, **_mapping(str(path), yaml.safe_load(Path(path).read_text()) or {})})


#: The site's live digest settings (`GET /api/digest-settings`; specs/digest-runway-marks.md §4).
SETTINGS_PATH = "/api/digest-settings"


def with_settings(cfg: DigestConfig, settings: dict | None) -> DigestConfig:
    """``cfg`` under the site's live settings row (``{params, quota_marks, …}``; None: no row, the file's values
    stand), validated as the config file's own values are."""
    if settings is None:
        return cfg
    marks, params = settings["quota_marks"], settings["params"]
    if marks not in QUOTA_MARKS:
        raise ValueError(f"digest settings quota_marks: {marks!r} is not one of {QUOTA_MARKS}")
    return replace(cfg, quota_marks=marks, params=params)


def live_settings(cfg: DigestConfig) -> dict | None:
    """The site's live settings row for ``cfg.template`` (the admin page's `/admin/slack` edits), or None: no row, no
    `site_url` or no `$SITE_TOKEN`, or the site unreachable (warned: the config file's values are the fallback, and a
    digest in the old format beats none)."""
    from .deploy import site_token
    from .site import SiteError, get_json

    token = site_token()
    if not (cfg.site_url and token):
        return None
    try:
        doc = get_json(cfg.site_url, token, SETTINGS_PATH, {"template": cfg.template})
    except SiteError as e:
        print(f"digest: no live settings from {cfg.site_url}{SETTINGS_PATH} ({e}); using the config file's", file=sys.stderr)
        return None
    assert isinstance(doc, dict)
    return doc["settings"]


# ---- pure helpers ---------------------------------------------------------------


def deg(pct_signed: float, mult: float = 1.0) -> int:
    """Signed arrow degree for a percent change, time-normalized by ``mult``.

    Anchored on a weekly halving (deg80 ~ +/-50%/week). A daily reply passes
    ``168 / hours`` (7 for a clean 24 h), a weekly bullet ``mult=1``,
    month-to-date ``7 / days_elapsed`` -- so every arrow means the same
    underlying rate."""
    a = abs(pct_signed) * mult
    d = 0
    for i, t in enumerate(THRESH):
        if a >= t:
            d = (i + 1) * 10
    d = min(80, d)
    return -d if pct_signed < 0 else d


def _tb(v: float) -> str:
    """A signed size delta to one place, its sign the delta's: a decrease too small to show reads `−0.0`, only no change
    at all `+0.0` (gcs's −22 GiB day, 12/12, read `+0.0`). A delta already rounded to one place (a row's `dtb`) carries
    such a decrease as `-0.0`, which `copysign` reads as negative where `<` doesn't; the digits are `abs(v)`'s, never
    `+-0.0` (`-0.0 >= 0` is true: r2's weekly reply for 11/16)."""
    s = f"{abs(v):.1f}"
    return f"{MINUS}{s}" if copysign(1.0, v) < 0 else f"+{s}"


def _pct(dtb: float, tb: float) -> str:
    prev = tb - dtb
    return f"{abs(dtb / prev * 100) if prev else 0:.1f}"


def _pct_val(dtb: float, tb: float) -> float:
    prev = tb - dtb
    return dtb / prev * 100 if prev else 0.0


def _md(date: str) -> str:
    d = dt.date.fromisoformat(date[:10])  # a scan id's day (`YYYY-MM-DD[THHMM]`)
    return f"{d.month}/{d.day}"


# A scan id's UTC instant: `dt_cloud.scan_id`'s, the one definition.
scan_ts = scan_time


def _dlink(scan: str, slug: str | None = None) -> str:
    """A scan's `?d=` slug in a link: its canonical one (`slug`, from `scan_slugs`), else its minute (`scan_slug`)."""
    return slug or scan_slug(scan)


def scan_slugs(dated_meta: list[tuple[str, dict]], now: dt.datetime | None = None) -> dict[str, str]:
    """Each scan's canonical `?d=` slug among ``dated_meta``'s scans (`min_slug`: ``261008``, ``26100904``,
    ``2610091236``), as the site writes it: a date-only scan sharing its day keyed by its ``meta.started``
    (`start_key`; only those, `times_needed`, as the site reads them). ``dated_meta`` must hold every scan of each
    day it touches (`load_window`'s lead is a whole day). ``now``: default the current time."""
    scans = [s for s, _ in dated_meta]
    meta = dict(dated_meta)
    times = {s: k for s in times_needed(scans) if (k := start_key(s, meta[s].get("started")))}
    return {s: min_slug(s, scans, times, now) for s in scans}


def _span(a: dt.datetime, b: dt.datetime) -> str:
    """`?d=` look-back token for the interval a→b (`1d12h`, `7d`, `12h`),
    matching the site's `encodeSpan`."""
    # round to whole hours first so a scan that drifted a minute (00:02 →
    # 12:01) still reads `1d`, not `24h`
    hours, days = divmod(round((b - a).total_seconds() / 3600), 24)[::-1]
    return (f"{days}d" if days else "") + (f"{hours}h" if hours else "") or "0h"


#: The OP's window reaches back this many days before the latest scan (specs/digest-rolling-window.md).
WINDOW_DAYS = 30


def window_start(month: dt.date, today: dt.date) -> dt.date:
    """The first day of ``month``'s OP window: the longer of the last ``WINDOW_DAYS`` days to ``today`` (the latest
    scan's date), inclusive, and the month to date. On 11/1 it's 10/3; from the month's ``WINDOW_DAYS``-th day on,
    the month's 1st."""
    return min(month.replace(day=1), today - dt.timedelta(days=WINDOW_DAYS - 1))


def week_of(d: dt.date) -> dt.date:
    """``d``'s ISO week's Monday (a weekly summary's key)."""
    return d - dt.timedelta(days=d.weekday())


def prior_month(month: dt.date) -> dt.date:
    """The 1st of the month before ``month``'s."""
    return (month.replace(day=1) - dt.timedelta(days=1)).replace(day=1)


def next_month(month: dt.date) -> dt.date:
    """The 1st of the month after ``month``'s."""
    return (month.replace(day=28) + dt.timedelta(days=4)).replace(day=1)


def month_links(month: dt.date, prev_url: str | None, next_url: str | None) -> str:
    """The OP's line linking the previous and next months' threads (the site's `monthLinks`): ``[← October](…) ·
    [December →](…)``, either alone, or ``""``."""
    return " · ".join([*([f"[← {prior_month(month):%B}]({prev_url})"] if prev_url else []),
                       *([f"[{next_month(month):%B} →]({next_url})"] if next_url else [])])




#: The quota alert reply's sender icon (`converge_slack`).
ALERT_ICON = ":warning:"


@dataclass(frozen=True)
class Reply:
    """A reply's post parameters: ``username``/``icon_url``/``icon_emoji`` are
    fixed at post time (Slack), ``body`` is what an edit can change."""

    username: str
    body: str
    icon_url: str | None = None
    icon_emoji: str | None = None


@dataclass(frozen=True)
class Unit:
    """One reply slot in the month's thread: its state ``key`` (the UTC date),
    the ``scan`` it renders, and the rendered ``reply``."""

    key: str
    scan: str
    reply: Reply


@dataclass(frozen=True)
class DayLine:
    """One day's line in a weekly reply (`weekly_units`): its UTC ``date``, the ``scan`` it renders, the line."""

    date: dt.date
    scan: str
    line: str


def weekly_units(lines: list[DayLine], summary: Callable[[int, int], str], sender: dict[str, str]) -> list[Unit]:
    """The ``weekly`` variant's replies: one per ISO week (`week_of`; a week split by the month's ends is the part in
    the month), keyed ``wk-<its Monday>``, sent as ``wk of <M/D>`` with ``sender``'s icon. Slack edits only a reply's
    body, never its sender name or icon, so all that changes is in the body: the week so far (``summary(i, j)`` over
    ``lines[i..j]``, from its second day), then each day's line, oldest first. Its ``scan`` is the newest day's, so a
    converge edits it as each day lands."""
    weeks: OrderedDict[dt.date, list[int]] = OrderedDict()
    for i, line in enumerate(lines):
        weeks.setdefault(week_of(line.date), []).append(i)
    out = []
    for wk, idx in weeks.items():
        body = "\n".join([*([summary(idx[0], idx[-1])] if len(idx) > 1 else []), *(lines[i].line for i in idx)])
        out.append(Unit(f"wk-{wk:%Y-%m-%d}", lines[idx[-1]].scan, Reply(f"wk of {wk.month}/{wk.day}", body, **sender)))
    return out


def emoji_name(d: int) -> str:
    """Discord application-emoji name for a signed arrow degree (`emoji_vocab`'s ``trend.<d>``). Discord emoji names
    are ``[A-Za-z0-9_]`` only (no ``-``), so a negative reads ``arrow_degm30`` where the Slack custom emoji is
    ``arrow_deg-30``."""
    discord = emoji_vocab.key(f"trend.{d}").discord
    assert discord is not None
    return discord


def discordify(text: str, emoji: dict[str, str]) -> str:
    """Rewrite the vocabulary's Slack custom shortcodes in ``text`` (``:arrow_degN:``, ``:runway-N:``,
    ``:pool-chip-N-D:``) to Discord's ``<:name:id>`` form via ``emoji`` (app-emoji name -> id; uploaded by
    `dt-cloud discord-emoji`), or to the key's stock emoji where the app lacks one (`emoji_vocab.discordify`). The
    rest of the markdown (bold, italics, masked links) renders the same on both platforms."""
    return emoji_vocab.discordify(text, emoji)


# ---- templates ------------------------------------------------------------------


class PlotUnavailable(Exception):
    """A template can't draw its plot here (e.g. the site draws it, and there is no site token): fatal to a post,
    a note in a dry run, whose text needs no image."""


class Template(Protocol):
    """A digest style over one deployment's :class:`DigestConfig`.

    ``variants`` are its reply styles (the first is the default);
    ``edited_variants`` re-edit a day's reply when a later scan of it lands;
    ``track_scan`` stores each posted reply as ``{ts, scan}`` (else the bare
    ts — the cost template's existing state format). ``provisional`` is the
    still-open unit's stand-in reply (``cfg.provisional``), or None.
    ``stamp_key`` is the one reply that carries its scan's time (`_as of …_`):
    the current day's, while its day is the newest a scan has reached and the
    month is open (Ryan, 2026-11-30); None: none does."""

    cfg: DigestConfig
    variants: tuple[str, ...]
    edited_variants: tuple[str, ...]
    track_scan: bool
    #: The last day whose scans `load` sees (`scans_as_of`); None: every scan.
    as_of: dt.date | None

    def load(self, root: str, month: dt.date) -> Any | None: ...
    def n_scans(self, data: Any) -> int: ...
    def op_body(self, data: Any, month: dt.date, plot_url: str | None, prev_url: str | None = None, next_url: str | None = None) -> str: ...
    def image_request(self, data: Any, month: dt.date) -> dict: ...
    def rows_json(self, data: Any) -> dict: ...
    def reply_json(self, data: Any) -> dict | None: ...
    def units(self, data: Any, variant: str, platform: str = "slack") -> list[Unit]: ...
    def provisional(self, data: Any, variant: str) -> Unit | None: ...
    def stamp_key(self, data: Any, variant: str) -> str | None: ...
    def alert(self, data: Any) -> str | None: ...
    def alert_resolved(self, data: Any) -> str: ...
    def render_plot(self, data: Any, month: dt.date, out: Path, root: str | None = None) -> None: ...


def template(cfg: DigestConfig, as_of: dt.date | None = None) -> Template:
    """``cfg``'s template; ``as_of``: it loads only the scans through that day (`scans_as_of`, a preview)."""
    if not cfg.site_url:
        from .deploy import site_url

        cfg = replace(cfg, site_url=site_url())
    if cfg.template == "cost":
        from .digest_cost import CostTemplate

        return CostTemplate(cfg, as_of)
    if cfg.template == "quota":
        from .digest_quota import QuotaTemplate

        return QuotaTemplate(cfg, as_of)
    raise ValueError(f"unknown digest template {cfg.template!r} (cost | quota)")


# ---- IO (side-effecting) --------------------------------------------------------


def _err(*a) -> None:
    print(*a, file=sys.stderr)


def list_scans(root: str) -> list[str]:
    """The scan ids under ``root`` (one ``<id>/meta.json`` per published scan),
    sorted — ids sort chronologically. ``root``: a local dir or any URL
    `blobfs` resolves (`gs://`, `r2://`, `s3://`)."""
    from disk_tree import blobfs

    return sorted(
        m.group(1)
        for p in blobfs.glob(blobfs.join(root.rstrip("/"), "*/meta.json"))
        if (m := META_PATH.search(p))
    )


def scans_as_of(scans: list[str], as_of: dt.date | None) -> list[str]:
    """``scans`` (sorted ids) as they stood at the end of ``as_of`` (UTC): those on or before it; all when None. A
    digest rendered over them reads as it would have then (`digest -A`)."""
    return scans if as_of is None else [s for s in scans if s[:10] <= as_of.isoformat()]


def load_window(root: str, month: dt.date, scans: list[str] | None = None) -> tuple[list[tuple[str, dict]], list[tuple[str, dict]]] | None:
    """``(lead, in_month)`` ``(scan id, meta.json)`` pairs for ``month``: the
    month's scans, and ``lead`` = every scan of the last calendar day before it
    (the first delta's baseline; empty for the first month ever). None if the
    month has no scans. ``scans``: ``list_scans(root)``, if already listed."""
    scans = list_scans(root) if scans is None else scans
    pfx = f"{month:%Y-%m}-"
    in_month = [s for s in scans if s.startswith(pfx)]
    if not in_month:
        return None
    before = [s for s in scans if s < in_month[0]]
    lead = [s for s in before if s[:10] == before[-1][:10]] if before else []

    return read_metas(root, lead), read_metas(root, in_month)


def read_metas(root: str, scans: Iterable[str]) -> list[tuple[str, dict]]:
    """``(scan id, meta.json)`` for each of ``scans``, under ``root``."""
    from disk_tree import blobfs

    return [(s, json.loads(blobfs.read_text(f"{root.rstrip('/')}/{s}/meta.json"))) for s in scans]


def window_scans(scans: list[str], month: dt.date, before: str) -> list[str]:
    """The scans (sorted ids) before ``before`` (the month's lead-in) that ``month``'s OP window draws: every scan
    from the Monday of `window_start`'s week (its first weekly summary) on, after the last day's scans before that
    (the first summary's baseline), whole days; the window ends at the month's latest scan."""
    in_month = [s for s in scans if s.startswith(f"{month:%Y-%m}-")]
    if not in_month:
        return []
    mon = week_of(window_start(month, dt.date.fromisoformat(in_month[-1][:10]))).isoformat()
    older = [s for s in scans if s[:10] < mon]
    first = older[-1][:10] if older else mon
    return [s for s in scans if first <= s[:10] and s < before]


#: The preview bundle's format (`preview_bundle`; the site's `src/digest` reads it).
PREVIEW_VERSION = 1


def cfg_json(cfg: DigestConfig) -> dict:
    """The config fields the OP renders from (the site's `DigestCfg`): title, site, units, the primary and each
    bucket's label, path, quotas (each one's ``changes`` when it has any) and shape (absent: a circle), prices, ``diff_map`` (absent: on),
    ``runway_text_days`` / ``quota_notice_days`` / ``quiet_pct`` (absent: the default), and ``runway``'s non-default rules (absent: none)."""
    u = cfg.unit
    return {
        "template": cfg.template, "title": cfg.title, "site_url": cfg.site_url, "host": cfg.host,
        "unit": {"name": u.name, "bytes": u.bytes, "short": u.short}, "primary": cfg.primary,
        "buckets": {
            name: {"label": b.label, "path": b.path, "zone": b.zone,
                   "quotas": [{"bytes": q.bytes, "name": q.name, "short": q.short, "classes": list(q.classes),
                               **({"changes": [{"at": iso_at(c.at), "bytes": c.bytes, "name": c.name, "short": c.short, "why": c.why,
                                                "known": None if c.known is None else iso_at(c.known)}
                                               for c in q.changes]} if q.changes else {}),
                               **({"icon": q.icon} if q.icon else {})} for q in b.quotas],
                   **({} if b.shape == "circle" else {"shape": b.shape})}
            for name, b in cfg.buckets.items()
        },
        "prices": dict(cfg.prices), "icons_base": cfg.icons_base,
        **({} if cfg.diff_map else {"diff_map": False}),
        **({} if cfg.runway_text_days == DigestConfig.runway_text_days else {"runway_text_days": cfg.runway_text_days}),
        **({} if cfg.quota_notice_days == DigestConfig.quota_notice_days else {"quota_notice_days": cfg.quota_notice_days}),
        **({} if cfg.quiet_pct == DigestConfig.quiet_pct else {"quiet_pct": cfg.quiet_pct}),
        **({"runway": rules} if (rules := cfg.runway.json()) else {}),
    }


#: `converge_config`'s format (the site's `functions/_lib/digestConverge.ts` reads it): bump on any change of shape.
CONVERGE_CONFIG_VERSION = 1


def converge_config(tpl: Template, root: str) -> dict:
    """What a Worker's converge of this deployment's Slack thread reads (specs/slack-in-workers.md), resolved: the OP
    renderer's config (`cfg_json`) and params, the replies' (`Template.reply_json` without the month's triggers, which
    it reads from D1), and the converge's own settings (the snapshots ``root``, the state and preview templates, the
    variants, the OP's sender, pinning). The site's `DIGEST_CONFIG` var holds it, `dt-cloud digest-config` prints it, and
    a test checks the two agree. What a Worker doesn't converge yet (the split reply, Discord) is carried as is: the
    Worker refuses a config using it, by name."""
    cfg = tpl.cfg
    reply = {"quota_marks": cfg.quota_marks, "total_headline": cfg.total_headline, **({"reply_lines": True} if cfg.reply_lines else {}),
             "reply_hour": cfg.reply_hour, "provisional": cfg.provisional, "alert_pct": cfg.alert_pct,
             **({} if cfg.alert_days is None else {"alert_days": cfg.alert_days}), "op_sender": cfg.op_sender()}
    if cfg.template == "quota":
        from .digest_quota import AVATAR_REV

        reply["avatar_rev"] = AVATAR_REV
    return {
        "version": CONVERGE_CONFIG_VERSION, "template": cfg.template, "cfg": cfg_json(cfg), "params": cfg.params, "reply": reply,
        "root": root, "state": cfg.state, "preview": cfg.preview, "variant": cfg.variant, "variants": list(tpl.variants),
        "edited_variants": list(tpl.edited_variants), "track_scan": tpl.track_scan, "pin": cfg.pin, "split_reply": cfg.split_reply,
        # the site's converge refuses a config it can't carry out (`unsupported`, `digestConverge.ts`) rather than drop it
        "backlinks": cfg.backlinks,
        "discord": cfg.discord_webhook_env is not None, "title": cfg.title, "op_sender": cfg.op_sender(),
        # the Discord twin's state dir (`state_path`, keyed by the webhook's id), where there is one
        **({"discord_state": cfg.discord_state} if cfg.discord_webhook_env is not None else {}),
    }


def site_render(cfg: DigestConfig, rows: dict, month: dt.date, plot_url: str | None = None, prev_url: str | None = None,
                next_url: str | None = None) -> dict:
    """`POST /api/digest-op`: the month's OP ``text`` and plot ``image`` request, rendered by the site from ``rows``
    (`Template.rows_json`) under ``cfg.params``, with the previous and next months' threads linked (`month_links`), as
    the job (`$SITE_TOKEN`). Without the token (a checkout's dry run), the same renderer runs here (`local_op`)."""
    from .deploy import site_token
    from .site import post_json

    body = {"month": f"{month:%Y-%m}", "rows": rows, "cfg": cfg_json(cfg), "params": cfg.params,
            "plot_url": plot_url, "prev_url": prev_url, "next_url": next_url}
    if token := site_token():
        return json.loads(post_json(cfg.site_url, token, "/api/digest-op", body))
    if (site := checkout_site()) is None:
        raise SystemExit("digest: the OP is rendered by the site, which needs the site token ($SITE_TOKEN), or a checkout's "
                         "site/ with its node_modules to render it here")
    _err("digest: no site token: the OP rendered here (site/scripts/digest-op.ts)")
    return local_op(site, body)


def checkout_site() -> Path | None:
    """This checkout's `site/`, when its `node_modules` has the esbuild `local_op` bundles with; None in an image."""
    site = Path(__file__).resolve().parents[3] / "site"
    return site if (site / "node_modules" / ".bin" / "esbuild").exists() else None


def local_op(site: Path, body: dict) -> dict:
    """`site_render`'s request run by `site/scripts/digest-op.ts` (`src/digest/op`, the renderer `/api/digest-op` runs),
    bundled by ``site``'s esbuild, under node: ``{text, image}``. A refused request or a failed bundle exits."""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        js = Path(d) / "digest-op.mjs"
        subprocess.run([str(site / "node_modules" / ".bin" / "esbuild"), str(site / "scripts" / "digest-op.ts"), "--bundle",
                        "--platform=node", "--format=esm", f"--outfile={js}", "--log-level=warning"], check=True)
        r = subprocess.run(["node", str(js)], input=json.dumps(body), capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"digest: the local OP renderer failed (exit {r.returncode}): {r.stderr.strip()}")
    return json.loads(r.stdout)


def preview_bundle(tpl: Template, data: Any, month: dt.date, *, op: str, plot_url: str | None, prev_url: str | None,
                   channel: str, variant: str, op_ts: str | None = None, permalink: str | None = None,
                   next_url: str | None = None) -> dict:
    """The month's OP as posted, with what it was rendered from (specs/slack-preview-page.md): the config's display
    fields, the window's rows (`Template.rows_json`), the OP text and the plot's `/api/digest-image` request, the
    replies (`replies_json`) and what they were rendered under (`Template.reply_json`), and the thread. The site re-renders the rows under other params beside it."""
    return {
        "version": PREVIEW_VERSION, "month": f"{month:%Y-%m}", "channel": channel, "variant": variant,
        "posted_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "op_ts": op_ts, "permalink": permalink, "plot_url": plot_url, "prev_url": prev_url, "next_url": next_url,
        "cfg": cfg_json(tpl.cfg), "rows": tpl.rows_json(data), "params": tpl.cfg.params, "op": op,
        "image": tpl.image_request(data, month), "replies": replies_json(tpl, data, variant), "reply": tpl.reply_json(data),
    }


def _write_preview(cfg: DigestConfig, bundle: dict) -> str:
    """``bundle`` at its key under ``cfg.preview``; returns where."""
    from disk_tree import blobfs

    out = f"{cfg.need('preview').format(channel=bundle['channel'], variant=bundle['variant']).rstrip('/')}/{bundle['month']}.json"
    if not blobfs.is_url(out):
        Path(out).parent.mkdir(parents=True, exist_ok=True)
    blobfs.write_text(out, json.dumps(bundle, indent=1))
    _err(f"digest: preview bundle → {out}")
    return out


def preview_only(tpl: Template, root: str, month: dt.date, key: str, variant: str | None = None) -> str:
    """Only the month's preview bundle, under the channel key ``key``, for `/admin/slack`'s thread selector: a look at
    a config or renderer change before anything is posted. No Slack client exists here and no plot is hosted (the OP has
    no image line, `op_ts` and `permalink` are None: the page reads that as never posted). ``key`` is a lowercase slug,
    which no Slack channel id is, so a run can't replace the bundle of a channel's real thread. Returns where."""
    if not re.fullmatch(r"[a-z][a-z0-9-]*", key):
        raise SystemExit(f"digest: preview key {key!r}: a lowercase slug, never a channel id")
    variant = variant or tpl.variants[0]
    data = tpl.load(root, month)
    if not data:
        raise SystemExit(f"digest: no scans for {month:%Y-%m}")
    return _write_preview(tpl.cfg, preview_bundle(tpl, data, month, op=tpl.op_body(data, month, None), plot_url=None, prev_url=None,
                                                  channel=key, variant=variant))


def replies_json(tpl: Template, data: Any, variant: str) -> list[dict]:
    """The month's replies as the converge posts them (each day's, then the open day's provisional one when the config
    posts one), newest first:
    `{key, scan, username, body, icon_url, icon_emoji}`, for the preview page."""
    open_ = tpl.provisional(data, variant) if tpl.cfg.provisional else None
    units = [*tpl.units(data, variant), *([open_] if open_ else [])]
    return [{"key": u.key, "scan": u.scan, "username": u.reply.username, "body": u.reply.body, "icon_url": u.reply.icon_url,
             "icon_emoji": u.reply.icon_emoji} for u in reversed(units)]


def state_path(root: str, month: dt.date, state_dir: str) -> str:
    """The converge-state JSON for one month's thread: ``<data
    root>/<state_dir>/<YYYY-MM>.json``, beside ``root``'s `snapshots/`."""
    base = root.rsplit("/snapshots", 1)[0]
    return f"{base}/{state_dir}/{month:%Y-%m}.json"


def load_state(path: str) -> dict:
    """A month's converge state (a local path or a `blobfs` URL); `{}` before
    the first converge."""
    from disk_tree import blobfs

    try:
        return json.loads(blobfs.read_text(path))
    except (FileNotFoundError, OSError):
        return {}


def save_state(path: str, state: dict) -> None:
    from disk_tree import blobfs

    if not blobfs.is_url(path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    blobfs.write_text(path, json.dumps(state, indent=2))


def failed_op_path(state_path: str) -> str:
    """Where the OP Slack last refused is kept: beside the month's state, ``<YYYY-MM>.failed-op.md``."""
    return state_path.removesuffix(".json") + ".failed-op.md"


def keep_refused(path: str, body: str, e: Exception) -> None:
    """The OP ``body`` Slack refused (``e``) written to ``path`` and named on stderr with its length, so whoever reads
    the failure has what was sent, not a re-render of it (cw 2026-11-28: `msg_too_long`, a 4,022-char text)."""
    from disk_tree import blobfs

    if not blobfs.is_url(path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    blobfs.write_text(path, body)
    _err(f"digest: Slack refused the OP ({type(e).__name__}: {e}); the {len(body):,}-char body it was sent → {path}")


# ---- a thread's per-variant states (specs/digest-thread-variant.md) ----------------


class ThreadConflict(RuntimeError):
    """A month with two live variant states: refused, never resolved by guessing."""


def per_variant(cfg: DigestConfig) -> bool:
    """Whether ``cfg``'s thread state is kept per variant (`state` names ``{variant}``), so a thread can switch."""
    return "{variant}" in cfg.state


def thread_states(cfg: DigestConfig, root: str, month: dt.date, channel: str, variants: Iterable[str]) -> dict[str, tuple[str, dict]]:
    """``month``'s converge states in ``channel``, by variant (``path``, ``state``): only those that exist. A config
    whose state isn't per variant has one, under the variant it records (else the first of ``variants``)."""
    variants = list(dict.fromkeys(variants))
    if not per_variant(cfg):
        path = state_path(root, month, cfg.state.format(channel=channel, variant=variants[0]))
        return {s.get("variant", variants[0]): (path, s)} if (s := load_state(path)) else {}
    out = {}
    for v in variants:
        path = state_path(root, month, cfg.state.format(channel=channel, variant=v))
        if s := load_state(path):
            out[v] = (path, s)
    return out


def live_of(states: dict[str, tuple[str, dict]]) -> str | None:
    """The live variant of a month's ``states``: the one with an OP that isn't retiring or retired (``retired_for``).
    A state mid-switch (``switching_from`` names another live one) isn't live yet. None: no thread. Two: `ThreadConflict`."""
    live = {v for v, (_, s) in states.items() if s.get("op_ts") and not s.get("retired_for")}
    live -= {v for v in live if states[v][1].get("switching_from") in live}
    if len(live) > 1:
        raise ThreadConflict(f"digest: {' and '.join(f'{v} ({states[v][0]})' for v in sorted(live))} are both live; "
                             "retire one by hand (`retired_for`) before converging")
    return next(iter(live), None)


def live_state(cfg: DigestConfig, root: str, month: dt.date, channel: str, variants: Iterable[str]) -> tuple[str, str, dict] | None:
    """``month``'s live thread in ``channel``: (variant, state path, state), or None."""
    states = thread_states(cfg, root, month, channel, variants)
    v = live_of(states)
    return (v, *states[v]) if v else None


def _wait_reachable(url: str, timeout: float = 90, interval: float = 3) -> None:
    """Block until ``url`` serves 200 (Pages CDN propagation after a deploy)."""
    import time
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "gcs-usage-digest/1.0"})
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                if r.status == 200:
                    return
        except Exception:
            pass
        time.sleep(interval)
    _err(f"digest: WARN {url} not reachable after {timeout:.0f}s — posting anyway")


#: Seconds before a message Slack refused over its image is sent again (three tries in all), as the site's converge
#: waits (`slackJobs.IMAGE_RETRY_MS`).
IMAGE_WAITS = (5, 20)


def send_image(send: Callable[[], Any], url: str | None) -> Any:
    """``send()``, the post or edit of a message showing the image(s) at ``url``, again after each of `IMAGE_WAITS` when
    Slack refuses it with `invalid_blocks`. Slack fetches an image block's URL during the call and refuses the whole
    message when that fails or outlasts its wait, whatever `_wait_reachable` saw from here (r2 2026-12-09T2118, through
    the site's converge). A malformed message gets the same code, so the last refusal is logged with the URL and raised."""
    from .slack_api import error_code

    for attempt, wait in enumerate((*IMAGE_WAITS, None), 1):
        try:
            return send()
        except RuntimeError as e:
            if url is None or error_code(e) != "invalid_blocks":
                raise
            _err(f"digest: {e}: image {url} (refused {attempt} of {len(IMAGE_WAITS) + 1} tries)" + (f": sent again in {wait} s" if wait else ""))
            if wait is None:
                raise
        time.sleep(wait)


#: Seconds before each retry of a failed `wrangler pages deploy` (three attempts in all).
PAGES_DEPLOY_WAITS = (10, 30)


def pages_deploy(icons_dir: Path, project: str, branch: str) -> str | None:
    """`wrangler pages deploy` ``icons_dir`` (the CORS `_headers` + the fresh
    plot) to ``project``'s ``branch``; needs CLOUDFLARE_* + wrangler. Returns
    the deployment-specific URL (served instantly), which the OP image uses to
    avoid racing alias propagation (→ Slack `invalid_blocks`)."""
    import shutil
    import subprocess

    if not project:
        raise SystemExit("digest config `plot_project` is unset: set it in the deployment's config file (-C)")
    # The job image installs wrangler globally (`npm install -g`) but has
    # no `npx` shim, so prefer the binary; `npx` only serves a laptop run.
    wrangler = [shutil.which("wrangler")] if shutil.which("wrangler") else ["npx", "wrangler"] if shutil.which("npx") else None
    if wrangler is None:
        raise SystemExit("digest: neither `wrangler` nor `npx` on PATH — can't publish the plot")
    cmd = [*wrangler, "pages", "deploy", str(icons_dir), "--project-name", project, "--branch", branch, "--commit-dirty=true"]
    # A deploy is a fresh preview deployment each time, so a retry is safe. Each failure's wrangler
    # output goes to the log: captured and dropped, a failed deploy left no cause to read.
    for attempt, wait in enumerate((*PAGES_DEPLOY_WAITS, None), 1):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            break
        _err(f"digest: wrangler pages deploy exited {r.returncode} (attempt {attempt})\n{r.stdout}{r.stderr}")
        if wait is None:
            raise subprocess.CalledProcessError(r.returncode, cmd, r.stdout, r.stderr)
        time.sleep(wait)
    _err(r.stdout)
    m = re.search(rf"https://[a-z0-9]+\.{re.escape(project)}\.pages\.dev", r.stdout + r.stderr)
    return m.group(0) if m else None


def _record(tpl: Template, ts: str, scan: str, variant: str | None = None) -> str | dict:
    """A posted reply's state: ``{ts, scan}`` when the template tracks scans or edits this variant's replies, else the ts."""
    return {"ts": ts, "scan": scan} if tpl.track_scan or variant in tpl.edited_variants else ts


def _ts(rec: str | dict) -> str:
    return rec["ts"] if isinstance(rec, dict) else rec


def _op_render(tpl: Template, data, root: str, month: dt.date, state: dict, client, channel: str, variant: str, icons_dir,
               deploy_plot) -> tuple[str, str, str | None, list[tuple[str, str]] | None]:
    """The OP's body, plot URL, previous-month link and the split reply's images (`_plot_parts`: ``(alt, url)`` for the
    chart and the map, else None), the next month's thread linked once the state records it (``next_url``, `relink`): renders + hosts the plot (``icons_dir``; ``deploy_plot(local, basename)`` publishes
    the directory and returns the host serving it, None → ``cfg.plot_base``), recording its name in
    ``state["plot_name"]``. Without ``icons_dir`` nothing is rendered: the URL names the state's plot on ``plot_base``,
    and there are no parts."""
    cfg = tpl.cfg
    plot_name = state.get("plot_name") or f"plot-{secrets.token_hex(16)}.png"
    base = cfg.need("plot_base")
    parts: list[Path] | None = None
    if icons_dir is not None:
        local = Path(icons_dir) / plot_name
        tpl.render_plot(data, month, local, root)
        if cfg.split_reply:
            parts = _plot_parts(tpl, data, month, local)
        if deploy_plot is not None:
            # the deployment-specific host serves the just-uploaded plot
            # immediately (no alias propagation race → no invalid_blocks)
            dep = deploy_plot(local, plot_name)
            if dep:
                base = dep
    v = int(dt.datetime.now(dt.timezone.utc).timestamp())
    plot_url = f"{base}/{plot_name}?v={v}"
    state["plot_name"] = plot_name
    split = None if parts is None else [(_plot_alt(cfg, month, p), f"{base}/{p.name}?v={v}") for p in parts]
    # A just-deployed Pages asset isn't instantly served at an alias; if we post
    # before it propagates, Slack's image-block validation 500s the whole message
    # with `invalid_blocks`. Poll until the URL is live (or give up + warn).
    if icons_dir is not None and deploy_plot is not None:
        for url in [plot_url, *(u for _, u in split or [])]:
            _wait_reachable(url)
    # the previous month's thread, linked from the OP: its live state in any variant, so a month that changed style
    # (r2's November `sender`, December `weekly`) still links back, as its pin does
    prev_op = _prev_op(cfg, root, month, channel, variant, tpl.variants)
    prev_url = client.permalink(prev_op) if prev_op else None
    return tpl.op_body(data, month, plot_url, prev_url, state.get("next_url")), plot_url, prev_url, split


#: The plot's parts (`/api/digest-image` ``part``), in the split reply's order, and each one's alt-text suffix.
PLOT_PARTS = {"chart": "chart", "map": "what changed"}

#: The split reply's text, above its two images.
SPLIT_TEXT = "Same plot as two images: chart, then what changed"


def _plot_parts(tpl: Template, data, month: dt.date, whole: Path) -> list[Path] | None:
    """The plot's chart and its diff map as two files beside ``whole`` (``<stem>-chart.png``, ``<stem>-map.png``), each
    drawn by the site (`/api/digest-image` ``part``), for the split reply (``cfg.split_reply``). None, and no reply, when
    the plot has no map (its request no ``diff``); with a warning when the site predates ``part`` (its answer names no
    ``X-Digest-Part``) or drawing a part fails: the OP's own plot is drawn either way."""
    from .deploy import site_token
    from .site import post_json

    try:
        req = tpl.image_request(data, month)
        if not req.get("diff"):
            return None
        out = []
        for part in PLOT_PARTS:
            got: dict = {}
            png = post_json(tpl.cfg.site_url, site_token(), "/api/digest-image", {**req, "part": part}, headers=got)
            if got.get("x-digest-part") != part:
                _err("digest: WARN the site draws no plot parts (no `part` support yet); no split reply")
                return None
            path = whole.with_name(f"{whole.stem}-{part}.png")
            path.write_bytes(png)
            out.append(path)
        return out
    except Exception as e:  # noqa: BLE001 — the split reply is a comparison: the OP's own plot is already drawn
        _err(f"digest: WARN could not draw the plot's parts ({type(e).__name__}: {e}); no split reply")
        return None


def _plot_alt(cfg: DigestConfig, month: dt.date, part: Path) -> str:
    """A part's alt text: the OP's title, and which part it is (`PLOT_PARTS`)."""
    return f"{cfg.title} — {month:%B %Y} ({PLOT_PARTS[part.stem.rsplit('-', 1)[-1]]})"


def split_body(images: list[tuple[str, str]]) -> str:
    """The split reply: `SPLIT_TEXT`, then each ``(alt, url)`` as a trailing image line (thrds lifts each into a Block
    Kit ``image`` block, in order)."""
    return "\n\n".join([SPLIT_TEXT, *(f"![{alt}]({url})" for alt, url in images)])


def _split_reply(cfg: DigestConfig, month: dt.date, client, state: dict, op_ts: str, split: list[tuple[str, str]]) -> bool:
    """Post the split reply under the OP once (as the OP's sender), recording its ts in ``state["split_reply"]``, or edit
    it to ``split``'s fresh URLs; True when it was posted. Not a unit: never in ``posted`` or redone; `_drop_split_reply`
    deletes it once ``split_reply`` is off."""
    body = split_body(split)
    urls = ", ".join(url for _, url in split)
    have = state.get("split_reply")
    if have:
        send_image(lambda: client.edit(have, body), urls)
        _err(f"digest: edited split reply {have}")
        return False
    state["split_reply"] = send_image(
        lambda: client.post(body, thread_id=op_ts, username=f"{cfg.title} — {month:%B %Y}", **cfg.op_sender()), urls).id
    _err(f"digest: posted split reply {state['split_reply']}")
    return True


def _drop_split_reply(client, state: dict) -> bool:
    """Delete the split reply an earlier run posted (``split_reply`` since turned off) and forget it, also when it's
    already gone (Slack's ``message_not_found``); True when one was recorded."""
    have = state.pop("split_reply", None)
    if not have:
        return False
    try:
        client.delete(have, orphans_ok=True)
    except RuntimeError as e:
        # someone already deleted it by hand (r2 and hf did, 11-21): the state this function converges to
        if "message_not_found" not in str(e):
            raise
        _err(f"digest: split reply {have} already deleted")
        return True
    _err(f"digest: deleted split reply {have} (split_reply off)")
    return True


def _prev_op(cfg: DigestConfig, root: str, month: dt.date, channel: str, variant: str, variants: Iterable[str] = ()) -> str | None:
    """The previous month's OP ts in ``channel`` (its live state, of ``variant`` or any of ``variants``), or None:
    never posted."""
    live = live_state(cfg, root, prior_month(month), channel, [variant, *variants])
    return live[2].get("op_ts") if live else None


def pin_op(client, channel: str, state: dict, op_ts: str, prev_op: str | None) -> bool:
    """Pin the month's OP (``op_ts``) in ``channel`` and unpin the previous month's (``prev_op``), then record
    ``state["pinned"]``; True when that changed the state. A no-op once ``op_ts`` is recorded. ``not_in_channel``
    joins the channel once and pins again. Any failure (a missing ``pins:write`` / ``channels:join`` scope, a private
    channel the bot isn't in, Slack down) never fails the digest: one warning naming Slack's error, nothing recorded,
    and the next run retries (a pin already in place, or an unpin of a message no longer pinned, is not an error)."""
    from . import slack_api

    if state.get("pinned") == op_ts:
        return False
    try:
        try:
            slack_api.pin(client, channel, op_ts)
        except RuntimeError as e:
            if slack_api.error_code(e) != "not_in_channel":
                raise
            slack_api.join(client, channel)
            slack_api.pin(client, channel, op_ts)
        if prev_op:
            slack_api.unpin(client, channel, prev_op)
    except Exception as e:  # noqa: BLE001 — a pin is a convenience: the thread is converged either way
        _err(f"digest: WARN could not pin the OP {op_ts}: {slack_api.error_code(e) or e} (retried next run)")
        return False
    state["pinned"] = op_ts
    _err(f"digest: pinned the OP {op_ts}" + (f", unpinned {prev_op}" if prev_op else ""))
    return True


#: A month link as Slack stores an OP's text (`month_links` through thrds's `to_slack`): `<url|← October>`, `<url|December →>`.
_WIRE_MONTH = r"<[^|>\n]+\|(?:← [A-Z][a-z]+|[A-Z][a-z]+ →)>"
#: The OP's month-link line: nothing but month links, ` · `-separated.
_WIRE_MONTHS_LINE = re.compile(rf"{_WIRE_MONTH}(?: · {_WIRE_MONTH})*")
#: The same links ending a line after a space: an OP's plain `text` as Slack stores it can have its newlines flattened to
#: spaces, which leaves the month-link line at the end of one long line.
_WIRE_MONTHS_TAIL = re.compile(rf"(?<= ){_WIRE_MONTH}(?: · {_WIRE_MONTH})*$")
#: The fields Slack adds to an image block when it stores one (thrds's `rewrite._IMAGE_ADDED`), left out of an edit.
_IMAGE_ADDED = frozenset({"image_width", "image_height", "image_bytes", "fallback", "is_animated"})


def relink_text(wire: str, line: str) -> str:
    """``wire`` (an OP's text as Slack stores it) with its month-link line (its last) replaced by ``line`` (wire form;
    ``""`` drops it and the blank line before it), else ``line`` appended after a blank line, where the OP renders it
    (after the weekly lines; the plot line is lifted into an image block). A text whose newlines Slack flattened to
    spaces has its links at the end of its last line, replaced there. Nothing else changes."""
    lines = wire.split("\n")
    at = [i for i, s in enumerate(lines) if _WIRE_MONTHS_LINE.fullmatch(s)]
    if at:
        i = at[-1]
        if line:
            lines[i] = line
        else:
            del lines[i]
            if i and not lines[i - 1]:
                del lines[i - 1]
        return "\n".join(lines)
    # Flattened (newlines as spaces): the links end the last nonblank line
    last = max((i for i, s in enumerate(lines) if s.strip()), default=None)
    if last is not None and (m := _WIRE_MONTHS_TAIL.search(lines[last].rstrip())):
        head = lines[last].rstrip()[:m.start()]
        lines[last] = f"{head}{line}" if line else head.rstrip()
        return "\n".join(lines)
    return f"{wire.rstrip(chr(10))}\n\n{line}" if line else wire


def relink_desired(found: Any, line: str):
    """A thrds rewrite ``Desired`` for an OP as read from Slack (``found``: `thrds.rewrite.Found`): its text, and its
    last mrkdwn section's, relinked (`relink_text`). An OP over a section's limit is several sections (thrds's
    `section_blocks`, split at paragraph breaks), and its month-link line, the last paragraph, is in the last one; an
    earlier section's month-link line (where a relink of the first section only left one) is dropped. When the line
    would take the last section past `SLACK_SECTION_LIMIT`, it goes in a section of its own after it. Every other block
    as stored, an image's Slack-added fields left out. An OP whose blocks are only Slack's own rendering of its text is
    text only."""
    from thrds.rewrite import Desired
    from thrds.slack import SLACK_SECTION_LIMIT

    def mrkdwn(b: dict) -> bool:
        t = b.get("text")
        return b.get("type") == "section" and isinstance(t, dict) and t.get("type") == "mrkdwn"

    text = relink_text(found.text, line)
    if not found.blocks or all(b.get("type") == "rich_text" for b in found.blocks):
        return Desired(text)
    last = max((i for i, b in enumerate(found.blocks) if mrkdwn(b)), default=None)
    blocks = []
    for i, b in enumerate(found.blocks):
        if mrkdwn(b):
            t = b["text"]
            linked = relink_text(t["text"], line if i == last else "")
            if len(linked) > SLACK_SECTION_LIMIT:
                blocks += [{**b, "text": {**t, "text": relink_text(t["text"], "")}}, {"type": "section", "text": {"type": "mrkdwn", "text": line}}]
                continue
            b = {**b, "text": {**t, "text": linked}}
        elif b.get("type") == "image":
            b = {k: v for k, v in b.items() if k not in _IMAGE_ADDED}
        blocks.append(b)
    return Desired(text, blocks=blocks)


@dataclass(frozen=True)
class Relink:
    """One month's OP to relink: its state (at ``path``) and the ``prev_url`` / ``next_url`` its line should link."""
    month: dt.date
    path: str
    state: dict
    prev_url: str | None
    next_url: str | None

    @property
    def line(self) -> str:
        """The month-link line in Slack's wire form."""
        from thrds.mrkdwn import to_slack

        return to_slack(month_links(self.month, self.prev_url, self.next_url))


def state_months(root: str, state_dir: str) -> list[dt.date]:
    """Every month with a converge state under ``state_dir`` (`state_path`'s ``<YYYY-MM>.json``), sorted."""
    from disk_tree import blobfs

    base = state_path(root, dt.date(2000, 1, 1), state_dir).rsplit("/", 1)[0]
    names = (p.rsplit("/", 1)[-1] for p in blobfs.glob(f"{base}/*.json"))
    return sorted(dt.date.fromisoformat(f"{m.group(1)}-01") for n in names if (m := re.fullmatch(r"(\d{4}-\d{2})\.json", n)))


def relinks(cfg: DigestConfig, root: str, months: Iterable[dt.date], client, channel: str, variant: str, variants: Iterable[str] = ()) -> list[Relink]:
    """Of ``months``, those with an OP in ``channel`` (their live state's ``op_ts``, of ``variant`` or any of
    ``variants``: a thread switched between variants links as one) whose state doesn't yet record the month links it
    should carry: ``prev_url`` / ``next_url``, the permalinks of the previous and next months' OPs (None: that month has
    none). A month whose state records both is done: no Slack read."""
    variants = [variant, *variants]

    def url(m: dt.date) -> str | None:
        live = live_state(cfg, root, m, channel, variants)
        ts = live[2].get("op_ts") if live else None
        return client.permalink(ts) if ts else None

    out = []
    for m in sorted(set(months)):
        live = live_state(cfg, root, m, channel, variants)
        if not live or not live[2].get("op_ts"):
            continue
        _, path, state = live
        prev_url, next_url = url(prior_month(m)), url(next_month(m))
        if "prev_url" in state and "next_url" in state and (state["prev_url"], state["next_url"]) == (prev_url, next_url):
            continue
        out.append(Relink(m, path, state, prev_url, next_url))
    return out


def relink(cfg: DigestConfig, root: str, months: Iterable[dt.date], client, channel: str, variant: str, *,
           dry_run: bool = False, variants: Iterable[str] = ()) -> tuple[list[Relink], Any, Any]:
    """Rewrite the month-link line (`month_links`: ``← October · December →``) of each of ``months``' OPs in
    ``channel`` that doesn't carry its links yet (`relinks`), and only that line: each OP is read from Slack and its
    stored text edited in place (`relink_desired`), never re-rendered, so a past month's figures stay as posted. A
    thrds rewrite plan (`thrds.rewrite.plan`) over those OPs, applied unless ``dry_run``; each month whose edit lands
    (or whose OP already shows it) records ``prev_url`` / ``next_url`` in its state, so a re-run reads and edits
    nothing. Returns the months planned, the plan, and the apply report (None on a dry run or with nothing to do)."""
    from thrds.rewrite import Kind, Plan, Status, apply, find_ids, plan

    todo = relinks(cfg, root, months, client, channel, variant, variants)
    if not todo:
        return [], Plan([]), None
    by_ts = {r.state["op_ts"]: r for r in todo}
    p = plan(find_ids(client, list(by_ts)), lambda f: relink_desired(f, by_ts[f.ts].line))
    if dry_run:
        return todo, p, None
    report = apply(p, client, dry_run=False)
    shown = {a.ts for a in p.actions if a.kind is Kind.NOOP} | {o.ts for o in report.outcomes if o.status in (Status.DONE, Status.ALREADY)}
    for ts, r in by_ts.items():
        if ts in shown:
            r.state.update(prev_url=r.prev_url, next_url=r.next_url)
            save_state(r.path, r.state)
            _err(f"digest: relinked {r.month:%Y-%m}'s OP {ts}")
            continue
        why = [f"{a.kind.value}: {a.reason}" for a in p.actions if a.ts == ts and a.reason]
        why += [o.status.value + (f" ({o.error})" if o.error else "") for o in report.outcomes if o.ts == ts]
        _err(f"digest: WARN {r.month:%Y-%m}'s OP {ts} not relinked: {'; '.join(why) or 'not planned'}")
    return todo, p, report


def link_prev(cfg: DigestConfig, root: str, month: dt.date, client, channel: str, variant: str, variants: Iterable[str] = ()) -> None:
    """The previous month's OP links forward to ``month``'s, once ``month``'s is posted (`relink`: its link line edited
    in place). A convenience: any failure (a token that can't read history, Slack down) is one warning, and the next run
    retries."""
    prev = prior_month(month)
    try:
        relink(cfg, root, [prev], client, channel, variant, variants=variants)
    except Exception as e:  # noqa: BLE001 — the thread is converged either way; `digest-relink` repairs it too
        _err(f"digest: WARN could not link {prev:%Y-%m}'s OP to {month:%Y-%m}'s: {type(e).__name__}: {e} (retried next run)")


def resolved_alert(body: str, note: str) -> str:
    """A resolved quota alert's text: its last body struck through (Slack's `~…~`, a line at a time: a strike can't span
    lines), then `note` (when it resolved)."""
    struck = "\n".join(f"~{ln}~" if ln.strip() else ln for ln in body.split("\n"))
    return f"{struck}\n{note}"


def converge_slack(tpl: Template, root: str, month: dt.date, client, channel: str, variant: str | None = None, *, icons_dir=None, deploy_plot=None, reply_delay: float = 0.0, edit_replies: bool = False, current: bool = False,
                   backlinks: bl.Finder | None = None) -> dict:
    """Converge the month's Slack thread: render+host the plot, post/edit the
    OP, then per reply unit post it if none exists — or, on an edited variant,
    edit it when a later scan has landed. Then the provisional reply
    (``cfg.provisional``): delete every one whose unit is no longer open
    (its final reply just posted, or a delete that failed last run), and
    post the open unit's — or edit it when a later scan has landed. Persist
    and return state; the provisional's ``{ts, scan}`` lives under
    ``state["provisional"][<key>]`` (absent when there is none), so a re-run
    edits rather than duplicates.

    ``icons_dir`` is where to write the PNG; ``deploy_plot(local, basename)``
    publishes it and returns the host serving it (None → ``cfg.plot_base``).
    ``reply_delay`` sleeps between new replies (>0 for a spaced backfill, so
    Slack doesn't collapse same-sender chrome). ``edit_replies`` re-edits every
    already-posted reply to its current body (a format change's backfill; the
    sender variant's name and avatar are fixed at post time, so only its body
    changes). ``current``: ``month`` is the current UTC month, whose OP takes
    the channel's pin from the previous month's (`pin_op`, unless ``cfg.pin``
    is off); the caller says so, so a backfill or a closing re-converge of an
    older month never moves the pin. ``client`` is a thrds ``SlackClient`` (or
    a fake). ``backlinks`` (`digest_backlinks.Finder`): the replies and the quota alert
    that public messages elsewhere link to or forward gain a line per such
    message (`_backlinks`), kept in ``state["backlinks"]``."""
    import time

    cfg = tpl.cfg
    variant = variant or tpl.variants[0]
    data = tpl.load(root, month)
    if not data:
        _err(f"digest: no scans for {month:%Y-%m}")
        return {}
    path = state_path(root, month, cfg.state.format(channel=channel, variant=variant))
    state = load_state(path)

    body, plot_url, prev_url, split = _op_render(tpl, data, root, month, state, client, channel, variant, icons_dir, deploy_plot)
    if len(tpl.variants) > 1:
        state["variant"] = variant
    op_ts = state.get("op_ts")
    try:
        if op_ts:
            send_image(lambda: client.edit(op_ts, body), plot_url)
            _err(f"digest: edited OP {op_ts} ({tpl.n_scans(data)} scans)")
        else:
            op_ts = send_image(lambda: client.post(body, username=f"{cfg.title} — {month:%B %Y}", **cfg.op_sender()), plot_url).id
            state["op_ts"] = op_ts
            _err(f"digest: posted OP {op_ts}")
    except Exception as e:
        keep_refused(failed_op_path(path), body, e)
        raise
    if current and cfg.pin and pin_op(client, channel, state, op_ts, _prev_op(cfg, root, month, channel, variant, tpl.variants)):
        save_state(path, state)
    if current:
        save_state(path, state)  # the OP's ts, which `link_prev` reads back
        link_prev(cfg, root, month, client, channel, variant, tpl.variants)
    if split and _split_reply(cfg, month, client, state, op_ts, split):
        save_state(path, state)
    if not cfg.split_reply and _drop_split_reply(client, state):
        save_state(path, state)
    if cfg.preview:
        _write_preview(cfg, preview_bundle(tpl, data, month, op=body, plot_url=plot_url, prev_url=prev_url, channel=channel,
                                           variant=variant, op_ts=op_ts, permalink=client.permalink(op_ts),
                                           next_url=state.get("next_url")))

    posted = state.setdefault("posted", {})
    links, fresh = _backlinks(backlinks, state, channel, month)
    done: set[str] = set()

    def edit(ts: str, text: str) -> None:
        # a reply's or the alert's edit, its backlinks under it
        client.edit(ts, bl.decorate(text, links.get(ts)))
        done.add(ts)

    new = 0
    units = tpl.units(data, variant)
    stamp = tpl.stamp_key(data, variant)
    old, edited = state.get("stamped"), set()
    for u in units:
        r = u.reply
        have = posted.get(u.key)
        if have is None:
            if new and reply_delay:
                time.sleep(reply_delay)
            rm = client.post(r.body, thread_id=op_ts, username=r.username, icon_url=r.icon_url, icon_emoji=r.icon_emoji)
            posted[u.key] = _record(tpl, rm.id, u.scan, variant)
            if u.key == stamp:
                state["stamped"] = u.key
            new += 1
            save_state(path, state)   # persist after each → a spaced backfill is resumable
            _err(f"digest: reply {u.key} ({u.scan}) -> {rm.id}")
        elif edit_replies or (variant in tpl.edited_variants and (have.get("scan") if isinstance(have, dict) else None) != u.scan):
            edit(_ts(have), r.body)
            if isinstance(have, dict):
                have["scan"] = u.scan
            if u.key == stamp:
                state["stamped"] = u.key
            edited.add(u.key)
            save_state(path, state)
            _err(f"digest: edited reply {u.key} -> {u.scan}")
    # the reply that carried the stamp, once a later day is the current one (or the month closed): its time dropped,
    # unless this run already rewrote it
    if old is not None and old != stamp:
        u = next((u for u in units if u.key == old), None)
        if u is not None and old in posted and old not in edited:
            edit(_ts(posted[old]), u.reply.body)
            _err(f"digest: unstamped reply {old}")
        if state.get("stamped") == old:
            del state["stamped"]
        save_state(path, state)

    open_ = tpl.provisional(data, variant) if cfg.provisional else None
    provs = state.setdefault("provisional", {})
    for key in [k for k in provs if open_ is None or k != open_.key]:
        try:
            client.delete(provs[key]["ts"], orphans_ok=True)
        except Exception as e:  # noqa: BLE001 — the next run retries; a lingering provisional reads `so far`
            _err(f"digest: WARN could not delete provisional reply {key}: {e}")
            continue
        del provs[key]
        save_state(path, state)
        _err(f"digest: deleted provisional reply {key}")
    if open_ is not None:
        have = provs.get(open_.key)
        r = open_.reply
        if have is None:
            rm = client.post(r.body, thread_id=op_ts, username=r.username, icon_url=r.icon_url, icon_emoji=r.icon_emoji)
            provs[open_.key] = {"ts": rm.id, "scan": open_.scan}
            save_state(path, state)
            _err(f"digest: provisional reply {open_.key} ({open_.scan}) -> {rm.id}")
        elif have["scan"] != open_.scan:
            client.edit(have["ts"], r.body)
            have["scan"] = open_.scan
            save_state(path, state)
            _err(f"digest: edited provisional reply {open_.key} -> {open_.scan}")
    if not provs:
        state.pop("provisional")

    # The quota alert: one reply, also in the channel, while any quota is at or over `alert_pct` or within `alert_days`
    # of full. Slack can't take a reply back out of the channel, and a deleted one breaks every quote and forward of it
    # ("This link opens a message … that's been deleted"), so a resolved alert stays, struck through, with when it
    # resolved (`resolved_alert`; its ts kept in ``resolved_alerts``, for later backlinks); a later alert is a new reply.
    text, have = tpl.alert(data), state.get("alert")
    if text is None and have is not None:
        resolved = resolved_alert(have["body"], tpl.alert_resolved(data))
        try:
            edit(have["ts"], resolved)
        except Exception as e:  # noqa: BLE001 — the next run retries; a lingering alert names its scan
            _err(f"digest: WARN could not mark the quota alert resolved: {e}")
        else:
            del state["alert"]
            state.setdefault("resolved_alerts", []).append(have["ts"])
            save_state(path, state)
            _err("digest: marked the quota alert resolved (every quota back under, or its month closed)")
    elif text is not None and have is None:
        rm = client.post(text, thread_id=op_ts, broadcast=True, username=f"{cfg.title}: quota alert", icon_emoji=ALERT_ICON)
        state["alert"] = {"ts": rm.id, "body": text}
        save_state(path, state)
        _err(f"digest: posted the quota alert -> {rm.id}")
    elif text is not None and have["body"] != text:
        edit(have["ts"], text)
        have["body"] = text
        save_state(path, state)
        _err("digest: edited the quota alert")

    # the messages whose backlinks grew that no edit above carried them to, as Slack stores them; a backlink is kept once
    # a message shows it
    _keep_backlinks(state, links, (fresh & done) | _rewrite_backlinks(client, channel, {ts: links[ts] for ts in fresh - done}))

    save_state(path, state)
    return state


def apply_backlinks(tpl: Template, root: str, month: dt.date, client, channel: str, variant: str, finder: bl.Finder) -> list[str]:
    """The backlinks pass alone over ``month``'s thread (a closed one, which no converge revisits): each reply or quota
    alert whose backlinks grew gets them, as Slack stores it (`_rewrite_backlinks`), nothing else touched. Returns the ts
    edited."""
    path = state_path(root, month, tpl.cfg.state.format(channel=channel, variant=variant))
    state = load_state(path)
    if not state.get("op_ts"):
        return []
    links, fresh = _backlinks(finder, state, channel, month)
    shown = _rewrite_backlinks(client, channel, {ts: links[ts] for ts in fresh})
    if shown:
        _keep_backlinks(state, links, shown)
        save_state(path, state)
    return sorted(shown)


def _rewrite_backlinks(client, channel: str, todo: dict[str, list[dict]]) -> set[str]:
    """Each message of ``todo`` (ts → its backlinks) read from Slack and its backlink lines rewritten in the text Slack
    stores (`digest_backlinks.desired`), never re-rendered: a thrds rewrite plan, applied. The ts that show them now
    (written, or already showing them). A message gone, or a failed read or write, is a warning: backlinks are a
    decoration, and the next run tries again."""
    from thrds.rewrite import Kind, Status, apply, find_ids, plan

    found = []
    for ts in sorted(todo):
        try:
            found += find_ids(client, [ts], channel)
        except Exception as e:  # noqa: BLE001 — that message's backlinks wait; the others go on
            _err(f"digest: WARN backlinks: can't read {ts}: {type(e).__name__}: {e}")
    if not found:
        return set()
    p = plan(found, lambda f: bl.desired(f, todo[f.ts]))
    try:
        report = apply(p, client, dry_run=False)
    except Exception as e:  # noqa: BLE001 — the next run tries again
        _err(f"digest: WARN backlinks not written: {type(e).__name__}: {e}")
        return set()
    shown = {a.ts for a in p.actions if a.kind is Kind.NOOP} | {o.ts for o in report.outcomes if o.status in (Status.DONE, Status.ALREADY)}
    outcomes = {o.ts: o for o in report.outcomes}
    for a in p.actions:
        if a.ts not in shown:
            o = outcomes.get(a.ts)
            why = a.reason or (o and o.status.value + (f": {o.error}" if o.error else ""))
            _err(f"digest: WARN backlinks not added under {a.ts}: {a.kind.value}" + (f" ({why})" if why else ""))
    return shown


def _keep_backlinks(state: dict, links: dict[str, list[dict]], shown: Iterable[str]) -> None:
    """Record the backlinks the messages ``shown`` now carry."""
    for ts in sorted(shown):
        state.setdefault("backlinks", {})[ts] = links[ts]
        _err(f"digest: backlinks on {ts}: {len(links[ts])}")


def _backlinks(finder: bl.Finder | None, state: dict, channel: str, month: dt.date) -> tuple[dict[str, list[dict]], set[str]]:
    """The thread's backlinks (``state["backlinks"]``) with what ``finder`` finds now for its posted replies and quota
    alerts (live and resolved), and the ts whose lists grew. A failed search, or a channel given by name rather than
    id, finds nothing: backlinks are a decoration, and the converge goes on."""
    links = dict(state.get("backlinks") or {})
    if finder is None:
        return links, set()
    if not re.fullmatch(r"[CG][A-Z0-9]{6,}", channel):
        _err(f"digest: WARN backlinks need the channel's id, not {channel!r}: not searched")
        return links, set()
    targets = ({_ts(r) for r in (state.get("posted") or {}).values()} | set(state.get("resolved_alerts") or ())
               | ({state["alert"]["ts"]} if state.get("alert") else set()))
    if not targets:
        return links, set()
    try:
        found = finder.find(channel, targets, month - dt.timedelta(days=1))
    except Exception as e:  # noqa: BLE001 — the thread converges without new backlinks; the next run searches again
        _err(f"digest: WARN backlink search failed: {type(e).__name__}: {e}")
        return links, set()
    fresh = set()
    for ts, bs in found.items():
        merged = bl.merge(links.get(ts, ()), bs)
        if merged != links.get(ts):
            links[ts] = merged
            fresh.add(ts)
    return links, fresh



@dataclass(frozen=True)
class Change:
    """One message ``apply_slack`` re-renders: ``what`` (`op`, or the reply's UTC day), its ``ts``, the new ``body``."""
    what: str
    ts: str
    body: str


def apply_slack(tpl: Template, root: str, month: dt.date, client, channel: str, variant: str | None = None, *, op: bool = False,
                days: Collection[str] = (), icons_dir=None, deploy_plot=None, dry_run: bool = False, host: bool = False) -> list[Change]:
    """Re-apply exactly the selected, already-posted messages of the month's thread to their current rendering: the
    OP (``op``: its plot re-rendered and hosted too) and the replies of ``days`` (UTC dates; a sender-variant reply
    keeps its name and avatar). Nothing else is touched: no new reply, no provisional reply, no alert, no plot unless
    ``op``. A selected day without a posted reply is skipped (and logged). ``dry_run``: render and return the changes,
    edit nothing, host nothing, save no state. ``host`` (with ``dry_run``): the OP's plot is still rendered and hosted,
    so a rewrite plan's OP edit (`rewrite_plan`) names an image that's served: the deployment-specific URL of a Pages
    deployment of its own, which a plan that's never applied leaves unused (the config's ``plot_branch`` alias does
    move to it, as a converge's would). Returns the changes, in thread order."""
    cfg = tpl.cfg
    variant = variant or tpl.variants[0]
    data = tpl.load(root, month)
    if not data:
        raise SystemExit(f"digest: no scans for {month:%Y-%m}")
    path = state_path(root, month, cfg.state.format(channel=channel, variant=variant))
    state = load_state(path)
    out: list[Change] = []
    plot_url: str | None = None
    if op:
        if not state.get("op_ts"):
            raise SystemExit(f"digest: {month:%Y-%m} has no OP in {channel} yet (converge posts it)")
        hosted = host or not dry_run
        body, plot_url, _, _ = _op_render(tpl, data, root, month, state, client, channel, variant,
                                   icons_dir if hosted else None, deploy_plot if hosted else None)
        out.append(Change("op", state["op_ts"], body))
    want = set(days)
    posted = state.get("posted", {})
    units = {u.key: u for u in tpl.units(data, variant)}
    for day in sorted(want):
        u, have = units.get(day), posted.get(day)
        if u is None or have is None:
            _err(f"digest: {day}: no posted reply in {month:%Y-%m}'s thread; skipped")
            continue
        out.append(Change(day, _ts(have), bl.decorate(u.reply.body, state.get("backlinks", {}).get(_ts(have)))))
    if dry_run:
        return out
    for c in out:
        send_image(partial(client.edit, c.ts, c.body), plot_url if c.what == "op" else None)
        if c.what != "op" and isinstance(posted[c.what], dict):
            posted[c.what]["scan"] = units[c.what].scan
        _err(f"digest: edited {'OP' if c.what == 'op' else 'reply ' + c.what} {c.ts}")
    if out:
        save_state(path, state)
    return out


def edit_desired(body: str):
    """``body`` (the digest's markdown) as `SlackClient.edit(ts, body)` sends it, as a thrds rewrite ``Desired``: the
    trailing `![alt](url)` lines lifted to image blocks under the converted text's sections (`section_blocks`: one, or
    several split at blank lines past Slack's 3,000-char section limit), else the text alone
    (an edit then clears the blocks, as `edit` does). The sender is left unset, so the message keeps its own: a
    sender-variant reply plans as an ``edit``, never a ``repost``."""
    from thrds.imageblock import bust_token, is_upload_ref, split_trailing_images, to_block
    from thrds.mrkdwn import to_slack
    from thrds.rewrite import Desired
    from thrds.slack import section_blocks

    text, refs = split_trailing_images(body)
    wire = to_slack(text)
    if not refs:
        return Desired(wire)
    if any(is_upload_ref(r) for r in refs):
        raise ValueError("digest: a rewrite plan can't carry an image to upload; the digest's images are hosted URLs")
    if not wire.strip():
        raise ValueError("digest: a body with image blocks needs text above them")
    token = bust_token()
    return Desired(wire, blocks=[*section_blocks(wire), *(to_block(r, token) for r in refs)])


def rewrite_plan(found: Iterable[Any], changes: Iterable[Change], have: Collection[str] | None = None):
    """The thrds bulk-rewrite plan (`thrds.rewrite.Plan`) of an `apply_slack` dry run's ``changes``: each change's
    message, as read from Slack (``found``: `thrds.rewrite.find_ids` over the changes' ts), planned to its new body
    (`edit_desired`) after the emoji fallback the live client applies (`emoji_vocab.fallback` over the workspace's custom
    emoji, ``have``; None: unknown, as written), so an applied plan posts what a converge would; a found message
    without a change is skipped. The site's `/admin/slack` reviews it and applies a selection
    (`/api/digest-reapply/<job>/apply`)."""
    from thrds.rewrite import Skip, plan

    from .emoji_vocab import fallback

    want = {c.ts: edit_desired(fallback(c.body, have)) for c in changes}
    return plan(found, lambda f: keep_live_images(want[f.ts], f.content.blocks) if f.ts in want else Skip("not selected"))


def keep_live_images(desired: Any, live_blocks: list[dict] | None):
    """``desired`` with each image block's URL replaced by the live message's for the same file: the digest's images are
    named by their content (the plot's hash is in its name), but each render hosts them on a new Pages deployment with
    a fresh cache-buster, so an unchanged image would otherwise plan as an edit. Matched by the URL path's last segment;
    an image the live message doesn't carry keeps its new URL."""
    from urllib.parse import urlsplit

    from thrds.rewrite import Desired

    if not desired.blocks or not live_blocks:
        return desired
    name = lambda url: urlsplit(url).path.rsplit("/", 1)[-1]  # noqa: E731
    live = {name(b["image_url"]): b["image_url"] for b in live_blocks if b.get("type") == "image" and b.get("image_url")}
    blocks = [{**b, "image_url": live[name(b["image_url"])]} if b.get("type") == "image" and b.get("image_url") and name(b["image_url"]) in live else b
              for b in desired.blocks]
    return Desired(desired.text, blocks=blocks, sender=desired.sender)


def write_plan(path: str, p: Any) -> None:
    """A rewrite plan's JSON at ``path`` (a local path, or a `blobfs` URL), as `Plan.save` writes it."""
    from disk_tree import blobfs

    if not blobfs.is_url(path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    blobfs.write_text(path, json.dumps(p.to_json(), indent=2, ensure_ascii=False) + "\n")


def day_range(spec: str) -> list[str]:
    """`A..B` (inclusive ISO dates) → every UTC date in it, or a single `A`."""
    a, sep, b = spec.partition("..")
    lo, hi = dt.date.fromisoformat(a), dt.date.fromisoformat(b if sep else a)
    if hi < lo:
        raise ValueError(f"day range {spec!r}: {hi} is before {lo}")
    return [(lo + dt.timedelta(days=i)).isoformat() for i in range((hi - lo).days + 1)]

def converge_slack_now(tpl: Template, root: str, month: dt.date, client, channel: str, variant: str | None = None, **kw) -> dict:
    """The scheduled run's converge: ``month``'s thread (the current one,
    whose OP it pins: ``current``), after first re-converging the PREVIOUS
    month's if its state still holds a provisional reply. That happens when a
    month's last day never got its reply scan: only a scan after the month
    (this month's first) lets the stand-in rule give that day a final reply,
    and only then can the provisional go. Idempotent like `converge_slack`;
    ``kw`` passes through."""
    variant = variant or tpl.variants[0]
    close_previous(tpl, root, month, client, channel, variant, **kw)
    return converge_slack(tpl, root, month, client, channel, variant, current=True, **kw)


def close_previous(tpl: Template, root: str, month: dt.date, client, channel: str, variant: str | None = None, **kw) -> None:
    """Re-converge the month before ``month`` under its live variant (``variant`` or another of the template's: a
    switched thread) when its state still holds a provisional reply or a quota alert (`converge_slack_now`); else, with
    ``kw``'s ``backlinks``, add the backlinks its messages gained since (`apply_backlinks`): links to a month's last
    replies come after it closes."""
    prev = (month - dt.timedelta(days=1)).replace(day=1)
    live = live_state(tpl.cfg, root, prev, channel, [variant or tpl.variants[0], *tpl.variants])
    if live is None:
        return
    prev_variant, _, prev_state = live
    if prev_state.get("provisional") or prev_state.get("alert"):
        _err(f"digest: {prev:%Y-%m} still has a {'provisional reply' if prev_state.get('provisional') else 'quota alert'} — closing it first")
        converge_slack(tpl, root, prev, client, channel, prev_variant, **kw)
    elif (finder := kw.get("backlinks")) is not None and (edited := apply_backlinks(tpl, root, prev, client, channel, prev_variant, finder)):
        _err(f"digest: {prev:%Y-%m}: backlinks added under {len(edited)} message(s)")


def redo_replies(tpl: Template, root: str, month: dt.date, client, channel: str, variant: str | None = None, *, since: dt.date | None = None, icons_dir=None, deploy_plot=None, reply_delay: float = 0.0, for_real: bool = False) -> dict:
    """Re-post the month's replies under the CURRENT unit rule and retire the
    old ones (a rule change, e.g. evening→morning scan). Post-new-then-delete-
    old on purpose: no empty-thread window, and the old block vanishes at
    once. No strike/edit step — the headline lives in the sender name, which
    `chat.update` can't touch, so a strike would look broken.

    ``since`` redoes only the days from it on. An earlier day keeps its posted
    reply, re-keyed to the current unit's key (the record under that exact key,
    else under the unit's scan, else the day's earliest key); the day's other replies (an old rule's extras)
    stay in the thread and move to the state's ``extra`` (never edited; a later redo over their days deletes
    them, as an unrestricted one does all). A unit with no reply that day is
    posted by the converge, after the redone days.

    Dry-run (default) returns the plan — ``old`` replies (key, record), ``new``
    (key, scan, headline), ``rekey`` (current key, old key) and ``left`` (old
    keys kept in the thread, as ``extra``) — and posts nothing. ``for_real``: the old
    ts list is stashed in the state as ``stale`` first, ``posted`` is
    cleared, the normal converge appends the new replies to the same thread,
    and only if every post succeeded are the stale ts deleted (a failed
    delete is logged and left for a re-run — a leftover old reply is
    harmless); a failed post stops before any delete, ``stale`` persisted."""
    variant = variant or tpl.variants[0]
    data = tpl.load(root, month)
    if not data:
        _err(f"digest: no scans for {month:%Y-%m}")
        return {}
    path = state_path(root, month, tpl.cfg.state.format(channel=channel, variant=variant))
    state = load_state(path)
    plan, kept = _redo_plan(tpl.units(data, variant), _replies(state), since, lambda r: r.username if variant == "sender" else r.body)
    if not for_real:
        return plan
    if not state.get("op_ts"):
        raise SystemExit(f"digest: no OP for {month:%Y-%m} in {channel} — nothing to re-thread under")
    _stash(state, plan, kept)
    save_state(path, state)
    state = converge_slack(tpl, root, month, client, channel, variant, icons_dir=icons_dir, deploy_plot=deploy_plot, reply_delay=reply_delay)
    _delete_stale(state, lambda ts: client.delete(ts, orphans_ok=True))
    save_state(path, state)
    return state


def _redo_plan(units: Iterable[Any], posted: dict[str, Any], since: dt.date | None, headline) -> tuple[dict, dict[str, Any]]:
    """A redo's plan over a thread's ``posted`` replies and the current ``units``
    (see `redo_replies`): ``old`` (key, record) to delete, ``new`` (key, scan,
    ``headline(reply)``) to post, ``rekey`` (current key, old key) and ``left``
    (old keys the state keeps as ``extra``) for the days before ``since``; and the
    re-keyed records the state keeps."""
    cut = since.isoformat() if since else ""
    units = list(units)
    old = [(k, e) for k, e in posted.items() if k[:10] >= cut]
    new = [(u.key, u.scan, headline(u.reply)) for u in units if u.key[:10] >= cut]
    kept: dict[str, Any] = {}
    rekey = []
    for u in units:
        if u.key[:10] >= cut:
            continue
        day = sorted((k for k in posted if k[:10] == u.key[:10]), key=lambda k: (k != u.key, k != u.scan, k))
        if day:
            kept[u.key] = posted[day[0]]
            rekey.append((u.key, day[0]))
    used = {k for _, k in rekey}
    left = [k for k in posted if k[:10] < cut and k not in used]
    return {"old": old, "new": new, "rekey": rekey, "left": left}, kept


def _replies(state: dict) -> dict[str, Any]:
    """Every reply a thread's state tracks: ``posted`` and an earlier ``since`` redo's ``extra``."""
    return {**state.get("extra", {}), **state.get("posted", {})}


def _stash(state: dict, plan: dict, kept: dict[str, Any]) -> None:
    """A redo's first write: the old replies' ids queued as ``stale``, ``posted`` = the kept ones, ``extra`` = the
    left ones (still in the thread)."""
    replies = _replies(state)
    state["stale"] = [_ts(e) for _, e in plan["old"]] + state.get("stale", [])
    state["posted"] = kept
    state.pop("extra", None)
    if plan["left"]:
        state["extra"] = {k: replies[k] for k in plan["left"]}


def _delete_stale(state: dict, delete) -> None:
    """A redo's last step, once every new reply posted: delete the ``stale`` ids; a failed delete is logged and kept
    for a re-run (an old reply lingering is harmless)."""
    failed = []
    for ts in state.pop("stale", []):
        try:
            delete(ts)
            _err(f"digest: deleted old reply {ts}")
        except Exception as e:  # noqa: BLE001 — leave it for a re-run; an old reply lingering is harmless
            _err(f"digest: WARN could not delete old reply {ts}: {e}")
            failed.append(ts)
    if failed:
        state["stale"] = failed


def converge_discord(tpl: Template, data: Any, month: dt.date, state: dict, *, hook, bot, emoji: dict[str, str], plot, save=None, edit_replies: bool = False, reply_hook=None) -> dict:
    """Bring one month's Discord thread to the desired state; returns ``state``.

    The Slack thread's shape on Discord's split transports: the OP is a
    *webhook* message (custom sender = month title + calendar avatar; the plot
    rides along as a file attachment, re-uploaded on every edit) that the
    *bot* then opens a thread off (webhooks can't); each not-yet-posted unit
    becomes a webhook reply into that thread under its sender + avatar.
    Discord groups consecutive messages by *displayed* sender and every
    headline differs, so replies need no spacing (Slack needs ~5 min).

    ``hook``/``bot`` are thrds's `DiscordWebhookClient`/`DiscordClient` (or
    fakes), ``emoji`` maps app-emoji names to ids, ``save(state)`` persists
    after each step so an interrupted run resumes without duplicates.
    ``edit_replies`` re-edits every already-posted reply to its current body
    (a backfill after a format change) through ``reply_hook``, a webhook client
    bound to the thread — a webhook edit inside a thread must carry the thread
    id, which the OP-level ``hook`` doesn't."""
    from thrds import Image

    save = save or (lambda s: None)
    title = f"{tpl.cfg.title} — {month:%B %Y}"
    body = discordify(tpl.op_body(data, month, None), emoji)
    op_id = state.get("op_id")
    if op_id:
        hook.edit(op_id, body, images=[Image(path=plot)])
        _err(f"digest: edited OP {op_id} ({tpl.n_scans(data)} scans)")
    else:
        op_id = hook.post(body, username=title, icon_url=tpl.cfg.op_sender().get("icon_url") or f"{tpl.cfg.need('icons_base')}/calendar.png?v=2", images=[Image(path=plot)]).id
        state["op_id"] = op_id
        state["thread_id"] = bot.create_thread(op_id, title)
        save(state)
        _err(f"digest: posted OP {op_id}, thread {state['thread_id']}")
    thread_id = state["thread_id"]
    posted = state.setdefault("posted", {})
    for u in tpl.units(data, tpl.variants[0], "discord"):
        r = u.reply
        if u.key in posted:
            if edit_replies:
                reply_hook.edit(_ts(posted[u.key]), r.body)
                _err(f"digest: re-edited reply {u.key} ({_ts(posted[u.key])})")
            continue
        posted[u.key] = _record(tpl, hook.post(r.body, thread_id=thread_id, username=r.username, icon_url=r.icon_url).id, u.scan)
        save(state)
        _err(f"digest: reply {u.key} -> {_ts(posted[u.key])}")
    save(state)
    return state


def redo_discord(tpl: Template, data: Any, month: dt.date, state: dict, *, since: dt.date | None = None, for_real: bool = False, hook, reply_hook, bot, emoji: dict[str, str], plot, save=None) -> dict:
    """`redo_replies` on the Discord thread: the same plan (dry-run returns it),
    then the kept replies re-keyed, the new ones posted by `converge_discord`
    and, only once all posted, the old ones deleted through ``reply_hook`` (the
    thread-bound webhook client; a webhook deletes only its own messages)."""
    save = save or (lambda s: None)
    plan, kept = _redo_plan(tpl.units(data, tpl.variants[0], "discord"), _replies(state), since, lambda r: r.username)
    if not for_real:
        return plan
    if not state.get("thread_id"):
        raise SystemExit(f"digest: no Discord thread for {month:%Y-%m} — nothing to re-thread under")
    _stash(state, plan, kept)
    save(state)
    state = converge_discord(tpl, data, month, state, hook=hook, bot=bot, emoji=emoji, plot=plot, save=save)
    _delete_stale(state, reply_hook.delete)
    save(state)
    return state


def post_digest_discord(tpl: Template, root: str, month: dt.date, webhook: str, bot_token: str, plot_dir=None, edit_replies: bool = False, redo: bool = False, since: dt.date | None = None, for_real: bool = False) -> dict:
    """`converge_discord` (``redo``: `redo_discord`) against real Discord: resolve the webhook's channel,
    load that webhook's month state, render the plot, converge, persist. There
    is no plot-hosting step — the PNG is an attachment."""
    import tempfile

    from thrds.discord import NO_MENTIONS, DiscordClient, DiscordWebhookClient

    from . import discord_api

    data = tpl.load(root, month)
    if not data:
        _err(f"digest: no scans for {month:%Y-%m}")
        return {}
    info = discord_api.webhook_info(webhook)
    channel, key = info["channel_id"], info["id"]
    path = state_path(root, month, tpl.cfg.discord_state.format(webhook=key))
    state = load_state(path)
    plot = Path(plot_dir or tempfile.gettempdir()) / f"{tpl.cfg.slug}-{month:%Y-%m}.png"
    tpl.render_plot(data, month, plot, root)
    thread_id = state.get("thread_id")
    clients = dict(
        hook=DiscordWebhookClient(webhook, suppress_embeds=True, allowed_mentions=NO_MENTIONS),
        reply_hook=DiscordWebhookClient(webhook, thread_id, suppress_embeds=True, allowed_mentions=NO_MENTIONS) if thread_id else None,
        bot=DiscordClient(bot_token, channel),
        emoji=discord_api.app_emojis(bot_token),
        plot=plot,
        save=lambda s: save_state(path, s),
    )
    if redo:
        return redo_discord(tpl, data, month, state, since=since, for_real=for_real, **clients)
    return converge_discord(tpl, data, month, state, edit_replies=edit_replies, **clients)


def backlinks_preview(tpl: Template, root: str, month: dt.date, channel: str, variant: str, finder: bl.Finder | None) -> str:
    """The month's thread's backlinks as a converge would leave them (`_backlinks` over its state), as text: each reply
    or quota alert that has any, a line per backlink, `+` on those this run would add. Reads Slack's search; edits and
    saves nothing."""
    state = load_state(state_path(root, month, tpl.cfg.state.format(channel=channel, variant=variant)))
    links, fresh = _backlinks(finder, state, channel, month)
    what = {_ts(r): f"reply {k}" for k, r in (state.get("posted") or {}).items()}
    what.update({ts: "resolved quota alert" for ts in state.get("resolved_alerts") or ()})
    if state.get("alert"):
        what[state["alert"]["ts"]] = "quota alert"
    shown = state.get("backlinks") or {}
    lines = [f"--- backlinks: {len(fresh)} message(s) gain lines ---"]
    for ts in sorted(links):
        have = {d["ts"] for d in shown.get(ts, ())}
        lines.append(f"{what.get(ts, 'message')} {ts}")
        lines += [f"  {' ' if d['ts'] in have else '+'} {bl.Backlink.from_json(d).line()}" for d in links[ts]]
    return "\n".join(lines)


def dry_run(tpl: Template, root: str, month: dt.date, variant: str | None = None, plot_dir=None) -> str:
    """Render the plot (into ``plot_dir``, default the temp dir; skipped with a note when the template can't draw it
    here, `PlotUnavailable`) and return the OP (the previous month's thread linked as `<prev-thread>`) + every reply (+ the open day's provisional reply, last) as text;
    posts and hosts nothing."""
    import tempfile

    variant = variant or tpl.variants[0]
    data = tpl.load(root, month)
    if not data:
        raise SystemExit(f"digest: no scans for {month:%Y-%m}")
    out = Path(plot_dir or tempfile.gettempdir()) / f"{tpl.cfg.slug}-{month:%Y%m}.png"
    try:
        tpl.render_plot(data, month, out, root)
        _err(f"rendered plot → {out}")
    except PlotUnavailable as e:
        _err(f"plot not rendered: {e}")
    lines = [tpl.op_body(data, month, "<plot-url>", "<prev-thread>"), "", f"--- replies ({variant}: username | body | icon) ---"]
    open_ = tpl.provisional(data, variant) if tpl.cfg.provisional else None
    for u in tpl.units(data, variant) + ([open_] if open_ else []):
        r = u.reply
        lines.append(f"{r.username} | {r.body} | {(r.icon_url or r.icon_emoji or '').split('/')[-1]}")
    if (alert := tpl.alert(data)) is not None:
        lines.append(f"{tpl.cfg.title}: quota alert | {alert} | {ALERT_ICON} (also sent to the channel)")
    return "\n".join(lines)
