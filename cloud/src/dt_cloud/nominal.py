"""Nominal scan threads (specs/done/nominal-run-threads.md): each run's reply, posted ⏳ when it starts and edited to
its outcome once the authoritative run record has finished; in a quiet clean thread (`Config.quiet`), no per-run
replies, only the head and one rolling reply edited in place. Each post's sender (`Config.sender`: a fixed name and
icon) says what it is: a thread's kind, a run's outcome, the rolling reply (specs/done/scan-thread-senders.md).
`Config.monthly` replaces those status threads with one thread per UTC month (`converge_monthly`,
specs/admin-monthly-thread.md).

The site's run summaries are the outcome oracle. A renewed object-generation lease serializes writers; a
persisted send intent and owned Slack message metadata recover a post whose response/state write was lost.
Existing threads can be adopted without changing or deleting their replies. Nothing posts unless configured.
"""
from __future__ import annotations

import json
import math
import re
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote, unquote, urlencode, urlparse
from uuid import NAMESPACE_URL, uuid5

from . import emoji_vocab as V
from . import slack_api
from .scan_id import scan_time
from .scan_runs import TRIGGER_BY_RE

if TYPE_CHECKING:
    from .scan_runs import JobRun, Sink


GROUPS = ('clean', 'color', 'signature')

#: Each run outcome's emoji (`Config.emoji` overrides any): `clean`; `known`, a clean run but for issues an acceptance
#: covers (specs/accepted-issues.md: ☑️, "fine, apart from what's already known"); `issues`, a run that succeeded with
#: phase issues (a step failed, skipped or behind, the scan published: the fleet strip's ⚠️); `failed`, any other
#: finished run that isn't clean; `running`, a live run's reply; `cancelled`, a run stopped on purpose (`counted`: in no
#: streak)
EMOJI = {o: V.stock(f'run.{o}') for o in V.OUTCOMES}
#: An `emoji` override: a Slack `:name:` code, or emoji characters (nothing Slack reads as markup)
EMOJI_RE = re.compile(r":[a-z0-9_+'-]{1,100}:|[^\x00-\x7f]{1,16}")
#: Each sender's stock icon (`icon_emoji`, which takes only `:name:` codes): the outcomes' (`EMOJI`). The quiet clean
#: thread's rolling reply (`runs`) has none: it posts under the app's own icon
ICON: dict[str, str | None] = {**{o: V.key(f'run.{o}').code for o in V.OUTCOMES}, 'runs': None}
#: The emoji characters an `emoji` override may be that have an icon: their Slack codes (variation selectors dropped).
#: Any other character keeps its kind's stock icon; give the override as a `:name:` code to move it into the icon.
CODES = {'✅': ':white_check_mark:', '✔': ':heavy_check_mark:', '☑': ':ballot_box_with_check:', '🟢': ':large_green_circle:',
         '⚠': ':warning:', '🟡': ':large_yellow_circle:', '🟠': ':large_orange_circle:', '❌': ':x:', '🔴': ':red_circle:',
         '💥': ':boom:', '⏳': ':hourglass_flowing_sand:', '⌛': ':hourglass:', '🔄': ':arrows_counterclockwise:',
         '🚫': ':no_entry_sign:', '⏹': ':black_square_for_stop:', '🛑': ':octagonal_sign:', '🧾': ':receipt:'}
#: A fixed sender's word in its name (`<title> · <word>`): a thread head's kind (its opening run's outcome: a failed run's
#: thread is `failing`), and the quiet clean thread's rolling reply. A run's reply is named by the run (`run_sender`).
WORDS = {'clean': 'clean', 'issues': 'phase issues', 'failed': 'failing', 'runs': 'runs'}
#: A run's trigger as a `badges` template names it
TRIGGERS = {'schedule': 'schedule', 'manual': 'manual', None: 'unknown'}
#: Slack's longest sender name
USERNAME_MAX = 80
#: A `section` message's `text` (the notification and search fallback; the blocks carry the body): `chat.update` refuses
#: one near 4,000 characters (`msg_too_long`), though `chat.postMessage` takes 40,000 (gcs's W47 reply, 30 runs and 4
#: failure links, 2026-11-26)
FALLBACK_MAX = 3000


@dataclass(frozen=True)
class Config:
    state: str
    site: str
    channel: str
    title: str
    store: str = "primary"
    kind: str = "scan"
    adopt_parent: str | None = None
    site_token_secret: str | None = None
    #: How runs group into threads (`GROUPS`): `color` (the default) threads consecutive clean runs and consecutive
    #: failed runs, each run of a color its own thread; `clean` threads only clean runs, a failure closing the thread
    #: (its alert posts top-level); `signature` threads consecutive failed runs only while they fail the same way (the
    #: failed phase, or the phases with issues). Under `color` and `signature` the thread is the failure's report: a
    #: run's `fail` alerts defer to it (`defers_failures`), and post top-level only if the run isn't a reply in a
    #: failure thread once the report has run; the alerts its steps posted while it ran are folded into its reply
    #: (`fold`), each left as a one-line pointer to it.
    group: str = "color"
    #: The stores the head summarizes (`stores_text`), as `{label: store}`: each one's size, object count and change over
    #: the last week, linked to its page. Empty: no store lines.
    stores: tuple[tuple[str, str], ...] = ()
    #: Pin the open thread's head in the channel, unpinning the head it replaced (`pin_head`; the bot's `pins:write`,
    #: `channels:join`).
    pin: bool = False
    #: Keep the channel's canvas as the deployment's status page (`canvas_text`; the bot's `canvases:write`).
    canvas: bool = False
    #: Outcome emoji overrides, as `{outcome: emoji}` over `EMOJI` (`mark`)
    emoji: tuple[tuple[str, str], ...] = ()
    #: Quiet clean threads (Ryan, 2026-11-21: Slack notifies only when something is wrong): while the open thread is a
    #: clean streak, a run posts no reply and no ⏳ reply; the head and one rolling reply (`trail`: the thread's latest
    #: runs, and the ones going now) are edited in place, which notifies nobody. A run that isn't clean posts as ever,
    #: opening or continuing its failure thread. Off: a reply per run, as before.
    quiet: bool = True
    #: Status as the sender (specs/done/scan-thread-senders.md): each post carries a name and icon saying what it is,
    #: which `chat.update` can't change: a thread's head its kind (`sender`: `<title> · clean` ✅, `· failing` ❌), the
    #: rolling reply `<title> · runs` (the app's icon), a run's reply its own line (`run_sender`: `<stamp> · <duration> · <outcome>`,
    #: the outcome's icon) over its record link (`record`). So a head's text drops its leading status emoji and title; a
    #: run's ⏳ reply, when the run ends, is deleted and posted again under its outcome. Off: every post the app's, each
    #: saying its status in its text.
    senders: bool = True
    #: Sender icon images over the stock emoji (`ICON`), as `{kind: https URL}` (`kind` an outcome or `runs`); Slack
    #: fetches each, so it must be public (the deployment's `icons_base`, say).
    icons: tuple[tuple[str, str], ...] = ()
    #: A run reply's icon image (`run_sender`): an https URL template over `{outcome}` (`grade`, or `running`) and
    #: `{trigger}` (`TRIGGERS`), the outcome with the trigger as a corner badge (`…/run-{outcome}-{trigger}.png`: ❌ + ⏰
    #: for a failed scheduled run). Public, as `icons`. Unset: the outcome's icon alone (`icons`, else its emoji).
    badges: str | None = None
    #: The deployment's status card (open question #87, `specs/disky-oa-dev.md`) as an image under an open thread's head
    #: (`with_card`): the site draws it (`GET /api/scan-runs/card-url` signs a `/og/deploy.png` URL for a week), the
    #: same card the fleet posts under its own post. A site without the route, or any failure to get a URL, posts the
    #: head without it. Off: never asked.
    card: bool = True
    #: The card's dot (`#rrggbb`): the deployment's colour in the fleet's `FLEET_JSON`; unset, the site's grey.
    color: str | None = None
    #: One thread per UTC month (specs/admin-monthly-thread.md, `converge_monthly`) in place of the status threads: an
    #: opening post the site renders (`POST /api/scan-runs/month-op`), one rolling runs reply per ISO week, and a reply
    #: of its own for each failed run or run with issues, also sent to the channel. A deployment's first monthly report
    #: is its cutover (`cutover`). Off: the status threads, as before.
    monthly: bool = False
    #: Clear what the month thread used to leave (specs/admin-channel-issues.md, irreversible): each open month's old
    #: failure replies, their lines read into their weeks' replies first, then deleted (with their channel copies), and
    #: once, the channel's old `↪` pointers. Off: they stay, each old reply still linked from its run's line.
    cleanup: bool = False

    def __post_init__(self) -> None:
        if not self.site.startswith("https://") or urlparse(self.site).query or urlparse(self.site).fragment:
            raise ValueError("nominal.site: an HTTPS site URL without query or fragment")
        if not re.fullmatch(r"[CG][A-Z0-9]+", self.channel):
            raise ValueError("nominal.channel: a Slack channel ID")
        if "://" in self.state and not self.state.startswith("gs://"):
            raise ValueError("nominal.state: a GCS URL or local directory (generation lease required)")
        if not self.state or not self.title or not self.store or not self.kind:
            raise ValueError("nominal: state, title, store and kind must be nonempty")
        if self.group not in GROUPS:
            raise ValueError(f"nominal.group: one of {', '.join(GROUPS)}")
        if any(not label or not store for label, store in self.stores):
            raise ValueError("nominal.stores: nonempty labels and store names")
        if any(k not in EMOJI for k, _ in self.emoji):
            raise ValueError(f"nominal.emoji: keys among {', '.join(EMOJI)}")
        if any(not isinstance(v, str) or not EMOJI_RE.fullmatch(v) for _, v in self.emoji):
            raise ValueError("nominal.emoji: a Slack :name: code or emoji characters")
        if type(self.quiet) is not bool:
            raise ValueError("nominal.quiet: true or false")
        if type(self.senders) is not bool:
            raise ValueError("nominal.senders: true or false")
        if any(k not in ICON for k, _ in self.icons):
            raise ValueError(f"nominal.icons: keys among {', '.join(ICON)}")
        if any(not isinstance(v, str) or not v.startswith('https://') or any(c in v for c in '<>| \n') for _, v in self.icons):
            raise ValueError("nominal.icons: public HTTPS image URLs")
        if self.badges is not None:
            try:
                ok = isinstance(self.badges, str) and self.badges.startswith('https://') and not any(c in self.badges for c in '<>| \n')
                ok = ok and self.badges.format(outcome='o', trigger='t') != self.badges
            except (KeyError, IndexError, ValueError):
                ok = False
            if not ok:
                raise ValueError("nominal.badges: an HTTPS URL template over {outcome} and {trigger}")
        if type(self.card) is not bool:
            raise ValueError("nominal.card: true or false")
        if self.color is not None and not (isinstance(self.color, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', self.color)):
            raise ValueError("nominal.color: #rrggbb")
        if type(self.monthly) is not bool:
            raise ValueError("nominal.monthly: true or false")
        if type(self.cleanup) is not bool:
            raise ValueError("nominal.cleanup: true or false")

    def mark(self, outcome: str) -> str:
        """An outcome's emoji (`EMOJI`, overridden by `emoji`)."""
        return dict(self.emoji).get(outcome) or EMOJI[outcome]

    def icon(self, kind: str) -> str | None:
        """A sender's `icon_emoji`: its `emoji` override as a Slack code (`CODES`), else its stock one (`ICON`; None:
        the app's icon)."""
        mark = dict(self.emoji).get(kind)
        if mark and mark.startswith(':'):
            return mark
        return (CODES.get(mark.replace('\ufe0f', '')) if mark else None) or ICON[kind]

    def avatar(self, kind: str) -> dict[str, str]:
        """A sender's icon: its `icons` image, else its emoji (`icon`), else none (the app's icon)."""
        if url := dict(self.icons).get(kind):
            return {'icon_url': url}
        code = self.icon(kind)
        return {'icon_emoji': code} if code else {}

    def sender(self, kind: str) -> dict[str, str] | None:
        """A fixed sender (`senders`; None when off), for a post whose text changes and whose kind doesn't: a thread's
        head (`clean`, `issues`, `failed`: the run that opened it) or the rolling reply (`runs`). Its name
        `<title> · <word>` (`WORDS`), clipped to Slack's 80 characters, and its kind's icon (`avatar`)."""
        if not self.senders:
            return None
        word = WORDS[kind]
        name = f"{self.title} · {word}"
        if len(name) > USERNAME_MAX:
            name = self.title[:USERNAME_MAX - len(word) - 4] + f"… · {word}"
        return {'username': name, **self.avatar(kind)}

    @property
    def namespace(self) -> str:
        return f"{self.site.rstrip('/')}|{self.store}|{self.kind}|{self.channel}"

    @property
    def scans(self) -> str:
        return self.site.rstrip('/') + (f"/{quote(self.store, safe='')}" if self.store != "primary" else "") + "/scans"

    def link(self, run: dict) -> str:
        return f"{self.scans}/{quote(run['run_id'], safe='')}"

    def page(self, store: str) -> str:
        return self.site.rstrip('/') + ('/' if store == 'primary' else f"/{quote(store, safe='')}")


def config(raw: Mapping) -> Config:
    raw = dict(raw)
    for k in ('stores', 'emoji', 'icons'):
        if isinstance(raw.get(k), Mapping):
            raw[k] = tuple(raw[k].items())
    return Config(**raw)


def ordered(doc: dict, cfg: Config) -> list[dict]:
    if doc.get("configured") is not True:
        raise ValueError("nominal: the run ledger is not configured")
    rows = [r for r in doc["runs"] if r["run"]["store"] == cfg.store and r["run"]["kind"] == cfg.kind and not r["run"]["parent"]]
    if len({r['run']['run_id'] for r in rows}) != len(rows):
        raise ValueError("nominal: duplicate run IDs")
    for row in rows:
        if "phase_issues" not in row or not isinstance(row["phase_issues"], list):
            raise ValueError("nominal: missing phase-issue evidence")
        if row['run']['started_ts'] is None:
            raise ValueError("nominal: a run has no start time")
    return sorted(rows, key=lambda r: (r['run']['started_ts'], r['run']['run_id']), reverse=True)


def live(row: dict) -> bool:
    """A run still going: recorded running, or not yet finalized. Its outcome isn't known, so it never counts."""
    return row['run']['status'] == 'running' or row['run']['finished_ts'] is None


def cancelled(row: dict) -> bool:
    """A run stopped on purpose (`scan_runs.STATUSES`): no outcome of the deployment's, so it neither extends a clean
    streak nor breaks one, nor joins a failure thread. Its ⏳ reply, if it had one, is edited to say so (🚫)."""
    return row['run']['status'] == 'cancelled'


def counted(row: dict) -> bool:
    """A run the threads are decided by: finished (not `live`) and not `cancelled`."""
    return not live(row) and not cancelled(row)


#: Phase issues that leave a run clean: a `deferred` append (a compaction held the interval store; a later run's append
#: takes the scan, and its step alerts once per episode when one doesn't: `scan_steps.interval_store`). The site's
#: `scanRunsModel` `DEFERRED`.
TOLERATED = ('deferred',)


def issues(row: dict) -> list[dict]:
    """A run's phase issues that count against it: not `TOLERATED`, and none an acceptance covers (`known`)."""
    return [i for i in row['phase_issues'] if i.get('outcome') not in TOLERATED and not i.get('accepted')]


def known(row: dict) -> list[dict]:
    """A run's phase issues an acceptance covers (specs/accepted-issues.md: the site marks each `accepted: {id, since, why,
    ref, by}`): they count as `TOLERATED` ones do, and a run they leave clean grades `known`."""
    return [i for i in row['phase_issues'] if i.get('outcome') not in TOLERATED and i.get('accepted')]


def deferred(row: dict) -> str:
    """A clean run's `TOLERATED` issues, as ` · deferred: <phases>` (else nothing), for its reply and its sender."""
    phases = sorted({str(i.get('phase')) for i in row['phase_issues'] if i.get('outcome') in TOLERATED})
    return f" · deferred: {', '.join(phases)}" if phases else ''


def clean(row: dict) -> bool:
    """A run that succeeded with no phase issue that counts (`issues`): it graded `clean` or `known`, and either keeps a
    clean streak and thread."""
    # A later recovery does not rewrite a historically partial run into a clean run; a deferred append was never a failure.
    return row['run']['status'] == 'succeeded' and row['run']['finished_ts'] is not None and not issues(row)


def grade(row: dict) -> str:
    """A finished run's outcome (`EMOJI`'s keys): `clean`, `known` (clean but for accepted issues), `issues` (it
    succeeded, with phase issues), `cancelled`, else `failed`."""
    if clean(row):
        return 'known' if known(row) else 'clean'
    if cancelled(row):
        return 'cancelled'
    run = row['run']
    return 'issues' if run['status'] == 'succeeded' and run['finished_ts'] is not None and issues(row) else 'failed'


def streak(rows: list[dict]) -> tuple[list[dict], dict | None]:
    result: list[dict] = []
    for row in rows:
        if not clean(row):
            return result, row
        result.append(row)
    return result, None


def signature(row: dict) -> str:
    """How a non-clean run failed, for `signature` grouping: the phase it failed in (`failed:<phase>`), else the phases
    its issues name (`issues:<a>,<b>`), else its status. Error text is left out: it carries times, ids and sizes that
    differ between runs failing the same way."""
    run = row['run']
    if run['status'] == 'failed':
        return f"failed:{run.get('failed_phase') or ''}"
    if issues(row):
        return 'issues:' + ','.join(sorted({str(i.get('phase')) for i in issues(row)}))
    return run['status']


def key(cfg: Config, row: dict) -> str | None:
    """A run's thread key: `clean`, the failure thread it joins, or None (no thread: `clean` grouping's failures)."""
    if clean(row):
        return 'clean'
    return None if cfg.group == 'clean' else 'fail' if cfg.group == 'color' else 'fail:' + signature(row)


def segment(cfg: Config, rows: list[dict]) -> tuple[str | None, list[dict], dict | None]:
    """The newest runs sharing the head's thread key, and the run before them (None: the history's start)."""
    head = key(cfg, rows[0]) if rows else None
    if head is None:
        return None, [], rows[0] if rows else None
    out: list[dict] = []
    for row in rows:
        if key(cfg, row) != head:
            return head, out, row
        out.append(row)
    return head, out, None


#: An error in a reply: one line, clipped, with nothing Slack reads as a link, mention or code span
_MARKUP = str.maketrans({'<': '‹', '>': '›', '`': "'", '\n': ' ', '\r': ' '})


def short(row: dict) -> str:
    """A finished unclean run's outcome in a few words: `failed in <phase>`, `cancelled`, `phase issues: <phases>`, else
    its status (`describe` without a failure's error)."""
    run = row['run']
    if run['status'] == 'failed':
        return 'failed' + (f" in {run['failed_phase']}" if run.get('failed_phase') else '')
    if run['status'] == 'cancelled':
        return 'cancelled'
    if issues(row):
        return 'phase issues: ' + ', '.join(sorted({str(i.get('phase')) for i in issues(row)}))
    return str(run['status'])


def detail(row: dict) -> str:
    """A failed run's recorded error, one line, clipped, with no markup (`_MARKUP`); else nothing."""
    if row['run']['status'] != 'failed':
        return ''
    error = ' '.join(str(row['run'].get('error') or '').translate(_MARKUP).split())
    return error if len(error) <= 160 else error[:159] + '…'


def describe(row: dict) -> str:
    """A finished unclean run's outcome and why (`short`, then a failure's error)."""
    return short(row) + (f": {d}" if (d := detail(row)) else '')


def plural(n: int, word: str) -> str:
    return f"{n} {word}" + ('' if n == 1 else 's')


def stamp(row: dict) -> str:
    return datetime.fromtimestamp(row['run']['started_ts'], timezone.utc).strftime('%m/%d %H:%MZ')


#: A reply's trigger, beside its ✅: the deployment's cron, a hand submit (the site's "Run a scan" or a CLI execute; who,
#: named after the duration when recorded: `scan_runs.trigger_by`), or a deployment that doesn't state its triggers. The
#: parent's run mix spells them out.
#: A manual run's starter's own Slack emoji (`trigger_emoji`: `/api/scan-runs?emoji=1` asks OA's broker) replaces 👤 and their address
SLACK_EMOJI_RE = re.compile(r":[a-z0-9_+'-]{1,100}:")
TRIGGER_EMOJI = {t: V.key(f'trigger.{t or "unknown"}').code for t in ('schedule', 'manual', None)}


def faces(rows: list[dict], have: set[str] | None) -> list[dict]:
    """``rows`` with each starter's own emoji (`trigger_emoji`, OA's broker's) dropped where the posting workspace
    (``have``: its custom emoji names) lacks it, so `starter` shows 👤 and their address there instead of the raw
    ``:name:``; ``rows`` as they are when the workspace is unknown (None)."""
    if have is None:
        return rows
    return [{**r, 'run': {k: v for k, v in r['run'].items() if k != 'trigger_emoji'}}
            if (f := r['run'].get('trigger_emoji')) and f.strip(':') not in have else r for r in rows]


def starter(row: dict) -> tuple[str, str | None]:
    """A run's trigger emoji (a manual run's starter's own when known), and who started it when that is recorded and
    their emoji isn't shown."""
    by = row['run'].get('trigger_by') if row['run']['trigger'] == 'manual' else None
    by = by if by and TRIGGER_BY_RE.fullmatch(by) else None  # never markup into mrkdwn, whatever a row holds
    face = row['run'].get('trigger_emoji') if by else None
    face = face if face and SLACK_EMOJI_RE.fullmatch(face) else None
    return face or TRIGGER_EMOJI[row['run']['trigger']], None if face else by


def hm(seconds: float) -> str:
    """A duration: under an hour in minutes and seconds (`9m 22s`), from an hour in hours and minutes, to the nearest
    minute, a half up (`1h 55m`; as pages-kit's `took`): seconds don't matter at that length."""
    if seconds < 3600:
        return f"{int(seconds) // 60}m {int(seconds) % 60:02d}s"
    h, m = divmod(math.floor(seconds / 60 + 0.5), 60)
    return f"{h}h {m}m"


def took(row: dict) -> str:
    """A run's duration (`1h 56m`, `9m 22s`), or `duration unknown`."""
    seconds = row.get('secs')
    return 'duration unknown' if seconds is None else hm(seconds)


def reply(cfg: Config, row: dict) -> str:
    """A run's line in its thread: its outcome's emoji (`grade`: ✅, ☑️, ⚠️ or ❌), the trigger (`starter`), its time
    linked to its record, the duration, who started it, and an unclean run's reason."""
    duration = took(row)
    emoji, by = starter(row)
    ok = clean(row)
    return (f"{cfg.mark(grade(row))} {emoji} [{stamp(row)}]({cfg.link(row['run'])}) · {duration}" + (f" · {by}" if by else "")
            + (deferred(row) if ok else f" · {describe(row)}"))


def si(n: float, sign: bool = False) -> str:
    """Bytes at three significant figures in the site's SI units (`289 T`, `46.8 G`, `440 M`); `sign`: `+`/`−` first."""
    head = ('+' if n >= 0 else '−') if sign else ('-' if n < 0 else '')
    n = abs(n)
    for div, unit in ((1e15, 'P'), (1e12, 'T'), (1e9, 'G'), (1e6, 'M'), (1e3, 'K')):
        if n >= div:
            v = n / div
            return f"{head}{v:.{0 if v >= 100 else 1 if v >= 10 else 2}f} {unit}"
    return f"{head}{int(n)} B"


def outcome(row: dict, duration: bool = True) -> str:
    """A finished run's duration, cost and output (its generated files' size and change), as far as recorded."""
    seconds = row.get('secs') if duration else None
    parts = [] if seconds is None else [hm(seconds)]
    if row.get('cost_usd') is not None:
        parts.append(f"${row['cost_usd']:.2f}")
    if row.get('out_bytes') is not None:
        delta = row.get('delta_bytes')
        parts.append(f"output {si(row['out_bytes'])}" + ('' if delta is None else f" ({si(delta, sign=True)})"))
    return ' · '.join(parts)


WEEK = 7 * 86400


def series_ts(date: str) -> float:
    """A series point's scan id as a timestamp; a date-only id (a deployment's first scans) is its midnight."""
    return scan_time(date).timestamp()


def store_line(cfg: Config, label: str, store: str, series: dict | int) -> str:
    """One store's line: its size and objects at its newest scan and the change since the newest scan at least a week
    before (`over Nd`, N the span); `series` is its `/api/series` body, or the HTTP status that failed to read it."""
    head = f"[{label}]({cfg.page(store)})"
    if isinstance(series, int):
        return f"{head}: size unavailable (HTTP {series})."
    points = series.get('points') or []
    if not points:
        return f"{head}: no scans yet."
    last = points[-1]
    text = f"{head}: {si(last['bytes'])} · {last['objects']:,} objects"
    end = series_ts(last['date'])
    before = [p for p in points if series_ts(p['date']) <= end - WEEK]
    if before:
        days = round((end - series_ts(before[-1]['date'])) / 86400)
        text += f" · {si(last['bytes'] - before[-1]['bytes'], sign=True)} over {days}d"
    return text + '.'


def stores_text(cfg: Config, series: Mapping[str, dict | int]) -> str:
    """The head's store lines (`Config.stores`), each its own paragraph, or nothing."""
    return ''.join(store_line(cfg, label, store, series[store]) + '\n\n' for label, store in cfg.stores)


def running(cfg: Config, row: dict) -> str:
    """A live run's reply, posted when it starts, and edited to its `reply` when it ends (with `Config.senders`, deleted
    and posted again: `run_post`)."""
    emoji, by = starter(row)
    return f"{cfg.mark('running')} {emoji} [{stamp(row)}]({cfg.link(row['run'])}) · running" + (f" · {by}" if by else "")


#: A sender name's outcome word (`run_sender`); the phases and error go in the reply's text (`record`)
OUTCOME_WORD = {'failed': 'failed', 'issues': 'phase issues', 'cancelled': 'cancelled', 'known': 'known issues'}


def section_texts(wire: str) -> list[str]:
    """`wire` (Slack mrkdwn) as its `section` blocks' texts, at most 3,000 characters each: thrds' `section_blocks`, one
    block, else split at its blank lines, and a paragraph past the limit at its line breaks (`lines=True`: nominal keeps
    its bodies and only ever writes them whole). A body with detail lines (`DETAIL`, a week's: `week_text`) is cut only
    before a line that isn't one, so each run's lines share its section: Slack sets sections apart with a gap, which
    left a run's last `↳` lines reading as if under none (gcs's week of 12/07, twice). A line and its detail lines past
    the limit alone are split at their lines."""
    from thrds.slack import SLACK_SECTION_LIMIT, section_blocks

    def split(text: str) -> list[str]:
        return [b['text']['text'] for b in section_blocks(text, lines=True)]

    if len(wire) <= SLACK_SECTION_LIMIT or f"\n{DETAIL}" not in wire:
        return split(wire)
    groups: list[str] = []
    for line in wire.split('\n'):
        if groups and line.startswith(DETAIL):
            groups[-1] += '\n' + line
        else:
            groups.append(line)
    out: list[str] = []
    for g in groups:
        if out and len(out[-1]) + 1 + len(g) <= SLACK_SECTION_LIMIT:
            out[-1] += '\n' + g
        else:
            out += split(g) if len(g) > SLACK_SECTION_LIMIT else [g]
    return [t for c in out if (t := c.strip('\n'))]


def expanded_sections(wire: str) -> list[dict]:
    """`wire` (Slack mrkdwn) as `section` blocks (`section_texts`), each `expand`ed: Slack otherwise folds a section after
    about five lines behind "Show more", so a week's runs reply showed its first five runs, then the next section's
    first five (Ryan, 2026-11-26)."""
    return [{'type': 'section', 'text': {'type': 'mrkdwn', 'text': t}, 'expand': True} for t in section_texts(wire)]


def fallback_text(wire: str, limit: int = FALLBACK_MAX) -> str:
    """`wire` as a `section` message's `text`: whole within `limit` characters, else its lines up to the last that fits
    (a line past `limit` cut there), then `…` (`FALLBACK_MAX`)."""
    if len(wire) <= limit:
        return wire
    head = wire[:limit - 2]
    cut = head.rfind('\n')
    return (head[:cut] if cut > 0 else head) + '\n…'


def run_sender(cfg: Config, row: dict, live: bool = False) -> dict[str, str]:
    """A run reply's sender (Ryan, 2026-11-22): its line's facts as the name, `<stamp> · <duration> · <outcome>`
    (`OUTCOME_WORD`; a live run's `<stamp> · running`), clipped (…) to Slack's 80 characters; its icon the outcome, with
    the trigger as a corner badge where `badges` names images, else the outcome's icon alone (`avatar`). The failed
    phase and the phases with issues are in the text (`record`): Slack's client cuts a long name well short of 80."""
    outcome = 'running' if live else grade(row)
    head = f"{stamp(row)} · " + ('' if live else f"{took(row)} · ")
    what = 'running' if live else OUTCOME_WORD.get(outcome, 'clean') + deferred(row) if clean(row) else OUTCOME_WORD[outcome]
    if len(head + what) > USERNAME_MAX:
        what = what[:USERNAME_MAX - len(head) - 1] + '…'
    icon = ({'icon_url': cfg.badges.format(outcome=outcome, trigger=TRIGGERS[row['run']['trigger']])} if cfg.badges
            else cfg.avatar(outcome))
    return {'username': head + what, **icon}


def record(cfg: Config, row: dict) -> str:
    """A run reply's text under its sender (`run_sender`, which says when, how long and how it ended): the trigger
    (`starter`) and its scan record's link, who started it, and a failed or issues run's `describe` (the failed phase and
    its error, or the phases with issues) when that says more than the sender's word."""
    emoji, by = starter(row)
    return (f"{emoji} [record]({cfg.link(row['run'])})" + (f" · {by}" if by else '')
            + (f" · {d}" if not live(row) and (g := grade(row)) in OWN_REPLY and (d := describe(row)) != OUTCOME_WORD[g] else ''))


def run_post(cfg: Config, row: dict) -> tuple[str, dict[str, str] | None]:
    """A run's reply as posted, `(text, sender)`: with `Config.senders`, `record` under `run_sender`; else its line
    (`reply`, or a live run's `running`) as the app."""
    if cfg.senders:
        return record(cfg, row), run_sender(cfg, row, live(row))
    return (running if live(row) else reply)(cfg, row), None


def running_now(cfg: Config, live_rows: list[dict] | None) -> str:
    """A thread head's line for the runs going now (oldest first), or nothing."""
    if not live_rows:
        return ''
    return 'Running now: ' + ', '.join(f"[{stamp(r)}]({cfg.link(r['run'])})" for r in reversed(live_rows)) + '.\n\n'


def parent(
    cfg: Config,
    good: list[dict],
    boundary: dict | None,
    live_rows: list[dict] | None = None,
    stores: str = '',
    quiet: bool = False,
    bare: bool = False,
    prev: str | None = None,
) -> str:
    """The thread's head: a clean thread's streak (under the latest run's mark: ✅, or ☑️ when it was `known`), or a
    failure thread's (`failed`), naming the runs going now, with the latest run's outcome, the deployment's store lines
    (`stores_text`) and the thread before it (`prev`, a permalink: `previous`). `quiet`: its runs are listed in one
    rolling reply (`trail`), not a reply each. `bare`: no leading emoji and title, which its sender says (`lead`)."""
    if good and not clean(good[0]):
        return failed(cfg, good, boundary, live_rows, stores, bare, prev)
    window = good[:10]
    counts = {k: sum(r['run']['trigger'] == k for r in window) for k in ('schedule', 'manual', None)}
    mix = f"{counts['schedule']} scheduled / {counts['manual']} manual" + (f" / {counts[None]} unknown" if counts[None] else '')
    since = stamp(good[-1])
    qualifier = '' if boundary else 'at least '
    after = f" after [{boundary['run']['scan']}]({cfg.link(boundary['run'])})" if boundary else ' (available run history)'
    return (f"{lead(cfg, cfg.mark(grade(good[0])), bare)}{qualifier}{len(good)} consecutive clean run{'' if len(good) == 1 else 's'}**\n\n"
            f"Since {since}{after}{previous(prev)}.\n\n"
            f"Latest completed: [{stamp(good[0])}]({cfg.link(good[0]['run'])})" + (f" · {done}" if (done := outcome(good[0])) else '') + ".\n\n"
            f"{stores}"
            f"{running_now(cfg, live_rows)}"
            f"Latest {plural(len(window), 'run')}: {mix}. "
            + ("One reply lists the runs, each linking its scan record." if quiet else "Each reply links its scan record.")
            + f" [All scans]({cfg.scans}).")


def trail(cfg: Config, runs: list[dict], live_rows: list[dict] | None = None) -> str:
    """A quiet clean thread's one rolling reply: its newest ten runs' lines (`reply`), oldest first, then the runs going
    now (`running`); edited in place as runs start and end. `runs` newest first."""
    lines = [reply(cfg, r) for r in reversed(runs[:10])] + [running(cfg, r) for r in reversed(live_rows or [])]
    return '\n'.join(lines)


def unclean(cfg: Config, runs: list[dict], qualifier: str = '') -> tuple[str, str]:
    """A run of unclean runs' emoji and words: ⚠️ `N consecutive runs with phase issues` when every one succeeded with
    issues, else ❌ `N consecutive failed runs` (`runs failed or with phase issues` when they mix)."""
    grades = {grade(r) for r in runs}
    n, s = len(runs), '' if len(runs) == 1 else 's'
    if grades == {'issues'}:
        return cfg.mark('issues'), f"{qualifier}{n} consecutive run{s} with phase issues"
    return cfg.mark('failed'), f"{qualifier}{n} consecutive " + (f"run{s} failed or with phase issues" if 'issues' in grades else f"failed run{s}")


def previous(prev: str | None) -> str:
    """A head's link to the thread before it, after its "Since …"."""
    return f" · [previous thread]({prev})" if prev else ''


def lead(cfg: Config, mark: str, bare: bool) -> str:
    """A head's first line up to its words: its emoji and the title, or (`bare`: posted with a sender, which says them)
    only the bold's start."""
    return '**' if bare else f"{mark} **{cfg.title}: "


def failed(
    cfg: Config,
    bad: list[dict],
    boundary: dict | None,
    live_rows: list[dict] | None = None,
    stores: str = '',
    bare: bool = False,
    prev: str | None = None,
) -> str:
    """A failure thread's head (`unclean`): how many runs in a row failed or had phase issues (under `signature`, the
    same way), since when and after which run (the last clean one, or the last that failed differently), and the newest
    one's reason."""
    qualifier = '' if boundary else 'at least '
    how = ''
    if cfg.group == 'signature':
        run = bad[0]['run']
        how = f" in {run['failed_phase']}" if run['status'] == 'failed' and run.get('failed_phase') else ''
    mark, words = unclean(cfg, bad, qualifier)
    after = (f" after [{boundary['run']['scan']}]({cfg.link(boundary['run'])})" + (' (clean)' if clean(boundary) else f" ({describe(boundary)})")
             if boundary else ' (available run history)')
    return (f"{lead(cfg, mark, bare)}{words}{how}**\n\n"
            f"Since {stamp(bad[-1])}{after}{previous(prev)}.\n\n"
            f"Latest: [{stamp(bad[0])}]({cfg.link(bad[0]['run'])}): {describe(bad[0])}.\n\n"
            f"{stores}"
            f"{running_now(cfg, live_rows)}"
            f"Each reply links its scan record. [All scans]({cfg.scans}).")


def closed_runs(rows: list[dict], stop: dict, boundary_id: str | None) -> tuple[list[dict], dict | None]:
    """A closing thread's runs (newest first: those older than `stop`, back to its recorded boundary) and that
    boundary's row (None when run history no longer reaches it)."""
    ids = [r['run']['run_id'] for r in rows]
    start = ids.index(stop['run']['run_id']) + 1 if stop['run']['run_id'] in ids else 0
    end = ids.index(boundary_id) if boundary_id in ids else len(rows)
    return rows[start:end], (rows[end] if end < len(rows) else None)


def closed_head(
    cfg: Config,
    was: str,
    old: tuple[list[dict], dict | None],
    stop: dict,
    reason: str,
    bare: bool = False,
) -> str:
    """A closed thread's head: how many runs it held, since when, its newest, and the run that ended it (`bare`: as
    `parent`'s)."""
    runs, boundary = old
    if not runs:
        kind, mark = ('clean-run', cfg.mark('clean')) if was == 'clean' else ('failure', cfg.mark('failed'))
        return f"{lead(cfg, mark, bare)}{kind} sequence ended**\n\n[{stamp(stop)}]({cfg.link(stop['run'])}): {reason}. [All scans]({cfg.scans})."
    qualifier = '' if boundary else 'at least '
    after = f" after [{boundary['run']['scan']}]({cfg.link(boundary['run'])})" if boundary else ' (available run history)'
    mark, words = ((cfg.mark('clean'), f"{qualifier}{len(runs)} consecutive clean run{'' if len(runs) == 1 else 's'}") if was == 'clean'
                   else unclean(cfg, runs, qualifier))
    return (f"{lead(cfg, mark, bare)}{words} (ended)**\n\n"
            f"Since {stamp(runs[-1])}{after}; last [{stamp(runs[0])}]({cfg.link(runs[0]['run'])}).\n\n"
            f"Ended by [{stamp(stop)}]({cfg.link(stop['run'])}): {reason}. [All scans]({cfg.scans}).")


#: Slack's longest `section` text beside an image block (thrds lifts a trailing `![alt](url)` line into one and refuses a
#: longer body): a head past it posts without its card. Less a margin for markdown → mrkdwn and emoji fallbacks.
CARD_BODY_MAX = 3000 - 100
#: A signed card URL as `/api/scan-runs/card-url` answers it: the site's own `/og/deploy.png`, nothing an image line or
#: Slack would read as markup.
CARD_URL_RE = r'/og/deploy\.png\?[A-Za-z0-9._~%=&+-]+'


def card_query(cfg: Config) -> dict[str, str]:
    """`/api/scan-runs/card-url`'s params: the thread's store and the card's colour."""
    return {'store': cfg.store, **({'color': cfg.color.lstrip('#')} if cfg.color else {})}


def card_url(cfg: Config, status: int, body: bytes) -> str | None:
    """The card's signed URL from `/api/scan-runs/card-url`'s answer (`status`, `body`), or None when there is none to
    post: the route missing (a site before it: 404), unconfigured (503), failing, or answering anything but one of the
    site's `/og/deploy.png` URLs. Why is logged; the head posts without its card."""
    if status != 200:
        print(f'nominal: no status card (card-url HTTP {status})', file=sys.stderr)
        return None
    try:
        url = json.loads(body)['url']
    except (ValueError, KeyError, TypeError) as e:
        print(f'nominal: no status card (card-url answered {type(e).__name__})', file=sys.stderr)
        return None
    return signed_card(cfg, url, 'card-url')


def signed_card(cfg: Config, url: object, route: str) -> str | None:
    """`url` when it is one of the site's signed `/og/deploy.png` URLs (`CARD_URL_RE`), else None (logged, naming the
    `route` that answered it)."""
    if not isinstance(url, str) or not re.fullmatch(re.escape(cfg.site.rstrip('/')) + CARD_URL_RE, url):
        print(f'nominal: no status card ({route} answered another URL)', file=sys.stderr)
        return None
    return url


def with_card(cfg: Config, body: str, url: str | None, row: dict) -> str:
    """An open thread's head with the status card under it (`url`, `card_url`'s; None: as it is), as a trailing image
    line, which thrds posts as a Slack `image` block, its alt text naming the deployment and the head's latest run
    (`row`). A closed head (`closed_head`) carries none: its URL would expire under it. A body too long to sit beside an
    image (`CARD_BODY_MAX`) posts without it."""
    if not url or len(body) > CARD_BODY_MAX:
        return body
    alt = re.sub(r'[\[\]\n]', '', f"{cfg.title} status card: its latest scan runs by step and 30 days of size, cost and run time, as of the {stamp(row)} run")
    return f"{body}\n\n![{alt}]({url})"


def next_thread(cfg: Config, body: str, url: str) -> str:
    """A closed head (`closed_head`) whose "Ended by …" line links the thread after it (`url`, a permalink)."""
    tail = f". [All scans]({cfg.scans})."
    if not body.endswith(tail):
        raise ValueError("nominal: a closed head without its All scans link")
    return body[:-len(tail)] + f" · [next thread]({url})" + tail


#: A folded alert's text starts with this; it is never folded again.
FOLDED = '↪'


def is_folded(text: str) -> bool:
    """A folded alert's pointer: its text starts with `FOLDED`, which Slack stores as its code."""
    return text.startswith((FOLDED, ':arrow_right_hook:'))


def alert_lines(alert: dict) -> tuple[str, list[str]]:
    """A run's top-level alert as its title ('' when its sender says it, `push.Notice.sender`) and its lines (each step's
    message, with its own links, e.g. a busy skip's lease holder, then its task logs), in the thread's markdown: from its
    `disky_alert` metadata (`push.Notice.group`), else parsed from an ungrouped alert's text."""
    payload = alert.get('metadata', {}).get('event_payload') or {}
    if alert.get('metadata', {}).get('event_type') == 'disky_alert' and payload.get('lines'):
        def links(line: dict) -> list[tuple[str, str]]:
            return [(label, url) for label, url in line.get('links') or []] + ([(line.get('url_title') or 'logs', line['url'])] if line.get('url') else [])
        return '' if payload.get('sender') else payload['title'], [line['message'] + ''.join(f" · [{label}]({url})" for label, url in links(line)) for line in payload['lines']]
    head, *rest = alert['text'].split('\n')
    if not re.fullmatch(r'\*.+\*', head):
        head, rest = '', [head, *rest]
    logs = ''
    if rest and rest[-1].startswith('<'):
        hit = re.search(r'<([^|>]+)\|task logs>', rest.pop())
        logs = f" · [task logs]({hit.group(1)})" if hit else ''
    return head.strip('*'), [' '.join(rest) + logs] if rest else []


def alert_kind(alert: dict) -> str | None:
    """A run's top-level alert's outcome kind, which its icon shows for good: `failed` for a `fail` one, `issues` for a
    warning; None when its metadata doesn't say."""
    priority = ((alert.get('metadata') or {}).get('event_payload') or {}).get('priority')
    return None if priority is None else 'failed' if priority >= 1 else 'issues'


def pointer(title: str, where: str | None) -> str:
    """The `↪` line an alert with replies of its own becomes: its title (unless its sender says it), then the link where
    its lines went (None: unknown)."""
    return f"{FOLDED} " + ': '.join(x for x in (title, f'in the {where}' if where else '') if x).rstrip()


def fold(cfg: Config, slack: Transport, row: dict) -> tuple[list[dict], str]:
    """A run's unfolded top-level alerts, and the lines they add to its reply in a failure thread."""
    found = [a for a in slack.alert_messages(cfg.link(row['run']), row['run']['started_ts']) if not is_folded(a['text'])]
    return found, ''.join(f"\n{line}" for a in found for line in alert_lines(a)[1])


def folded(slack: Transport, alerts: list[dict], reply_ts: str, where: str = 'failure thread') -> None:
    """Each folded alert deleted: the reply now carries its lines, and a pointer left in its place only cluttered the
    channel (Ryan, 2026-11-29). One with replies of its own stays, as a pointer to that reply (`where`: what that is
    called), so its thread keeps its head."""
    link = None
    for a in alerts:
        if a.get('replies'):
            link = link or slack.permalink(reply_ts)
            with suppress(Gone):
                slack.edit(a['ts'], pointer(alert_lines(a)[0], f'[{where}]({link})'))
        else:
            slack.delete(a['ts'])


def issue_keys(row: dict) -> list[str]:
    """A non-clean run's channel issues (specs/admin-channel-issues.md), by phase: the phase it failed in, then each
    phase with issues that neither a `recovery` nor a `passing` run has since cleared."""
    run = row['run']
    keys = [run.get('failed_phase') or 'run'] if run['status'] == 'failed' else []
    for p in sorted({str(i.get('phase')) for i in issues(row) if not i.get('recovery') and not i.get('passing')}):
        if p not in keys:
            keys.append(p)
    return keys


def known_keys(row: dict, keys: Iterable[str] = ()) -> dict[str, dict]:
    """A run's accepted issues (`known`) that no `recovery` or `passing` run has cleared, by phase, each with the
    acceptance covering it (its `accepted`); none of `keys` (the run's open issues: `issue_keys`)."""
    out: dict[str, dict] = {}
    for i in sorted(known(row), key=lambda i: str(i.get('phase'))):
        if not i.get('recovery') and not i.get('passing') and (p := str(i.get('phase'))) not in keys:
            out.setdefault(p, i['accepted'])
    return out


def open_issues(done: list[dict]) -> dict[str, dict]:
    """The issues still open after the newest of `done` (counted runs, oldest first), as `{phase: {first, latest, runs,
    accepted}}` in the order they opened: a run that succeeded (a clean one too) closes those it doesn't carry; a run that
    failed outright closes none (it never reached them). An accepted issue (`known_keys`) stays open, its `accepted` the
    acceptance covering it in its latest run (None: open as ever), so a `known` run keeps it: only the phase working
    again closes it, as that ends its acceptance (specs/accepted-issues.md)."""
    out: dict[str, dict] = {}
    for r in done:
        keys = issue_keys(r)
        accepted = known_keys(r, keys)
        if r['run']['status'] == 'succeeded':
            for k in [k for k in out if k not in keys and k not in accepted]:
                del out[k]
        for k in [*keys, *accepted]:
            o = out.get(k)
            out[k] = {'first': o['first'] if o else r, 'latest': r, 'runs': (o['runs'] if o else 0) + 1, 'accepted': accepted.get(k)}
    return out


def clipped(text: object) -> str:
    """Free text in a line: one line, at most 160 characters, with no markup (`_MARKUP`)."""
    one = ' '.join(str(text or '').translate(_MARKUP).split())
    return one if len(one) <= 160 else one[:159] + '…'


def issue_what(row: dict, key: str) -> str:
    """What a run's issue `key` was: `failed: <error>` for the phase it failed in, else that phase issue's outcome and
    its detail or reason."""
    run = row['run']
    if run['status'] == 'failed' and (run.get('failed_phase') or 'run') == key:
        return 'failed' + (f": {d}" if (d := detail(row)) else '')
    i = next((i for i in [*issues(row), *known(row)] if str(i.get('phase')) == key), {})
    more = i.get('detail') or i.get('reason')
    return str(i.get('outcome') or 'issue') + (f": {clipped(more)}" if more else '')


def issue_kind(row: dict, key: str) -> str:
    """An issue's outcome kind (its sender and emoji) in its latest run: `failed` for the phase that run failed in, else
    `issues`, whatever became of the run (a step that only warned isn't what failed it)."""
    run = row['run']
    return 'failed' if run['status'] == 'failed' and (run.get('failed_phase') or 'run') == key else 'issues'


def issue_text(cfg: Config, key: str, o: dict, lines: list[str], url: str | None) -> str:
    """An open issue's channel message: the phase and what went wrong in its latest run, since which run and over how
    many (the latest linked), a link to the latest run's week's reply (`url`, its details), then that run's detail
    lines about it. Its sender says the deployment and the kind (`Config.senders`; off, its first line does)."""
    first, latest, n = o['first'], o['latest'], o['runs']
    name = f"**{key}**" if cfg.senders else f"{cfg.mark(issue_kind(latest, key))} **{cfg.title}: {key}**"
    head = (f"{name} {issue_what(latest, key)} · "
            f"since [{stamp(first)}]({cfg.link(first['run'])}) · {plural(n, 'run')}"
            + (f", latest [{stamp(latest)}]({cfg.link(latest['run'])})" if n > 1 else '')
            + (f" · [details]({url})" if url else ''))
    return '\n'.join([head, *lines])


def issue_lines(
    lines: list[str],
    key: str,
    keys: Iterable[str] = (),
) -> list[str]:
    """A run's detail lines about issue `key` (each step's alert line starts with its phase), else those about none of
    the other open issues (`keys`), each line once: one phase's alert never repeats under every other issue (cw's
    2026-12-08 scan put its `bucket-check` line, twice, under each `list <bucket>` issue)."""
    own = [line for line in lines if line.startswith(key)] or [
        line for line in lines if not any(line.startswith(k) for k in keys if k != key)
    ]
    return list(dict.fromkeys(own))


def op_issues(cfg: Config, want: Mapping[str, dict], have: Mapping[str, dict], accepted: Iterable[Mapping] = ()) -> str:
    """The open issues' lines above the month's OP, each linking its channel message, then the open acceptances' (a
    `known_line` per group: specs/accepted-issues.md, in place of their issues' Open lines), then a blank line; else
    nothing."""
    lines = [f"{cfg.mark(issue_kind(o['latest'], k))} Open: [{k}]({have[k]['url']}) {issue_what(o['latest'], k)} · since "
             f"{stamp(o['first'])} ({plural(o['runs'], 'run')})" for k, o in want.items() if not o.get('accepted') and have.get(k, {}).get('url')]
    lines += [known_line(cfg, phases, a, have) for phases, a in grouped(x for x in accepted if x.get('ended') is None)]
    return '\n'.join(lines) + '\n\n' if lines else ''


def resolved_issue(cfg: Config, body: str, row: dict | None, again: bool = False) -> str:
    """An issue's message once it resolves, when it has replies of its own (so its thread keeps its head): its first
    line struck, then the run it resolved at; an accepted issue's (`again`), the run its phase worked again at."""
    return (f"~{body.split(chr(10))[0]}~\n{EMOJI['clean']} " + ('working again since' if again else 'resolved')
            + (f" [{stamp(row)}]({cfg.link(row['run'])})" if row else ''))


# ── Accepted issues (specs/accepted-issues.md): a known gap shown once, as a range ──────────────────────────────────


def acceptances(doc: Mapping) -> list[dict]:
    """`/api/scan-runs`' acceptances (its top-level `accepted`: every row of the store, `{id, phase, since, why, ref,
    by, created, ended, ended_run, ended_by}`), oldest first; none from a site before them."""
    rows = doc.get('accepted') or []
    if not isinstance(rows, list) or any(not isinstance(a, Mapping) or not isinstance(a.get('id'), int) or not a.get('phase')
                                         or not isinstance(a.get('since'), (int, float)) for a in rows):
        raise ValueError('nominal: malformed acceptances')
    return sorted(rows, key=lambda a: (a['since'], a['id']))


def day(ts: float) -> str:
    """A date as `nominal` writes it beside its `stamp`s: `12/09` (UTC)."""
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%m/%d')


def who(by: object) -> str | None:
    """Who, as a line shows them: an address as its local part (`ryan`), a grant as its name; None when not given."""
    if not by:
        return None
    return clipped(str(by).split('@', 1)[0] if '@' in str(by) else by)


#: An acceptance's `ref` that is a URL, linked; anything else (a spec path) is shown as code
REF_URL_RE = re.compile(r"https?://[^\s<>()|\[\]`]+")


def ref_text(ref: object) -> str:
    """An acceptance's `ref` after its why, as ` (<ref>)`: a URL linked under itself less its scheme (clipped), else
    the text as code (`specs/x.md`); nothing when there's none."""
    if not ref:
        return ''
    if REF_URL_RE.fullmatch(str(ref)):
        label = str(ref).split('://', 1)[1]
        return f" ([{label if len(label) <= 60 else label[:59] + '…'}]({ref}))"
    return f" (`{clipped(ref)}`)"


def because(a: Mapping, verb: str = 'accepted ') -> str:
    """An acceptance's why and ref, then who accepted it when (` · <why> (<ref>) · accepted by ryan 12/21`; `verb` leads
    the last part)."""
    by = who(a.get('by'))
    when = (f"by {by}" if by else 'on') + (f" {day(a['created'])}" if a.get('created') is not None else '')
    return f" · {clipped(a.get('why'))}{ref_text(a.get('ref'))} · {verb}{when}"


def grouped(rows: Iterable[Mapping]) -> list[tuple[list[str], Mapping]]:
    """Acceptances that read as one line: those sharing a since-date, why, ref, accepter and the day they were accepted,
    as `(phases, the first of them)`, by since."""
    out: dict[tuple, tuple[list[str], Mapping]] = {}
    for a in sorted(rows, key=lambda a: (a['since'], str(a['phase']))):
        k = (day(a['since']), a.get('why'), a.get('ref'), a.get('by'), day(a['created']) if a.get('created') is not None else None)
        out.setdefault(k, ([], a))[0].append(str(a['phase']))
    return list(out.values())


def known_line(cfg: Config, phases: list[str], a: Mapping, have: Mapping[str, dict]) -> str:
    """The month OP's line for a group of open acceptances (`grouped`), each phase linking its channel message where it
    has one: `☑️ Known since 12/09: bucket-check, lifecycle, soft-delete · <why> (<ref>) · accepted by ryan 12/21`."""
    names = ', '.join(f"[{p}]({have[p]['url']})" if have.get(p, {}).get('url') else p for p in phases)
    return f"{cfg.mark('known')} Known since {day(a['since'])}: {names}{because(a)}"


def known_issue_text(cfg: Config, key: str, o: dict, lines: list[str], a: Mapping) -> str:
    """An accepted issue's channel message (`o['accepted']`, the acceptance `a` covering it): ☑️, the phase and what went
    wrong when it opened, since when it's known and why, then the lines it had. Nothing in it changes with a run (no run
    count, no latest run), so it's edited once, into this form, and stays while the acceptance does."""
    name = f"**{key}**" if cfg.senders else f"**{cfg.title}: {key}**"
    return '\n'.join([f"{cfg.mark('known')} {name} {issue_what(o['first'], key)} · known since {day(a['since'])}{because(a)}", *lines])


def acceptance_marks(cfg: Config, accepted: Iterable[Mapping], rows: Iterable[dict]) -> dict[str, list[str]]:
    """The week replies' lines where an acceptance starts or ends (specs/accepted-issues.md §3), as `{run_id: [line]}`:
    the lines a week's reply writes before that run's line (`week_text`). An end goes before the run its phase worked
    again in (`✅ soft-delete working again`), or one ended by hand before the first run from then (`ℹ️ soft-delete no
    longer accepted · ended by ryan 12/23`); a start before the first run from its since (`☑️ accepted: bucket-check,
    lifecycle · <why> (<ref>) · by ryan 12/21`, `grouped`). One from before the earliest of `rows` has no line: its week
    isn't among them."""
    chrono = sorted(rows, key=lambda r: (r['run']['started_ts'], r['run']['run_id']))
    ids = {r['run']['run_id'] for r in chrono}

    def first_at(t: float) -> str | None:
        if not chrono or t < chrono[0]['run']['started_ts']:
            return None
        return next((r['run']['run_id'] for r in chrono if r['run']['started_ts'] >= t), None)

    accepted = list(accepted)
    out: dict[str, list[str]] = {}
    again: dict[str, list[str]] = {}
    dropped: dict[tuple[str, str | None, str], list[str]] = {}
    for a in sorted(accepted, key=lambda a: str(a['phase'])):
        if a.get('ended') is None:
            continue
        if a.get('ended_run') in ids:
            again.setdefault(a['ended_run'], []).append(str(a['phase']))
        elif (rid := first_at(a['ended'])) is not None:
            if a.get('ended_run'):
                again.setdefault(rid, []).append(str(a['phase']))
            else:
                dropped.setdefault((rid, who(a.get('ended_by')), day(a['ended'])), []).append(str(a['phase']))
    for rid, phases in again.items():
        out.setdefault(rid, []).append(f"{cfg.mark('clean')} {', '.join(phases)} working again")
    for (rid, by, when), phases in dropped.items():
        out.setdefault(rid, []).append(f"{NOTE} {', '.join(phases)} no longer accepted · ended" + (f" by {by}" if by else '') + f" {when}")
    starts: dict[str, list[Mapping]] = {}
    for a in accepted:
        if (rid := first_at(a['since'])) is not None:
            starts.setdefault(rid, []).append(a)
    for rid, group in starts.items():
        out.setdefault(rid, []).extend(f"{cfg.mark('known')} accepted: {', '.join(phases)}{because(a, '')}" for phases, a in grouped(group))
    return out


def reply_lines(message: dict | None) -> list[str]:
    """A month thread's old failure reply's detail lines (its folded alerts', after its record line), as markdown; none
    for a reply that's gone. The migration's (specs/admin-channel-issues.md)."""
    if not message:
        return []
    from thrds.mrkdwn import to_markdown

    # Its section blocks keep its lines; Slack stores a block message's `text` with them run together
    sections = [b['text']['text'] for b in message.get('blocks') or [] if b.get('type') == 'section' and (b.get('text') or {}).get('text')]
    wire = '\n'.join(sections) if sections else message.get('text') or ''
    return [line for line in to_markdown(wire).split('\n')[1:] if line.strip()]


def missing(good: list[dict], posted: dict) -> list[dict]:
    known = next((i for i, row in enumerate(good) if row['run']['run_id'] in posted), None)
    return good[:known] if known is not None else good[:10]


class Gone(RuntimeError):
    """An edit of a message that is no longer in Slack (deleted by hand, or by the alert writer)."""


class Transport(Protocol):
    @property
    def have(self) -> set[str] | None:
        """The workspace's custom emoji names (None: unknown), for `faces`; read-only (`Slack` reads them once)."""
        ...

    def messages(self, parent: str) -> list[dict]:
        """A thread's messages, its head first; none when the head is gone."""
        ...

    def owns(self, message: dict) -> bool: ...
    def find(self, operation: str, parent: str | None, since: float) -> str | None: ...
    def post(self, body: str, parent: str | None, operation: str, sender: Mapping[str, str] | None = None) -> str: ...
    def post_sections(self, body: str, parent: str | None, operation: str, sender: Mapping[str, str] | None = None,
                      broadcast: bool = False) -> str: ...
    def edit(self, ts: str, body: str, operation: str | None = None) -> None:
        """Replace a message's text; with `operation`, also its metadata by `post`'s, so a run's alert taken over as an
        issue's post is no longer the run's alert to `push.slack`, which would add to it or delete it. `Gone` when the
        message is."""
        ...

    def edit_sections(self, ts: str, body: str) -> None: ...
    def delete(self, ts: str) -> None: ...
    def alert(self, link: str, since: float) -> str | None: ...
    def alert_messages(self, link: str, since: float) -> list[dict]: ...
    def folded_pointers(self) -> list[dict]: ...
    def permalink(self, ts: str) -> str: ...
    def join(self) -> None: ...
    def pin(self, ts: str) -> None: ...
    def unpin(self, ts: str) -> None: ...
    def canvas_create(self, body: str, title: str) -> str: ...
    def canvas_edit(self, canvas: str, body: str) -> bool: ...
    def canvas_rename(self, canvas: str, title: str) -> bool: ...


@contextmanager
def or_gone() -> Iterator[None]:
    """Slack's `message_not_found` from an edit, as `Gone`."""
    try:
        yield
    except RuntimeError as e:
        if slack_api.error_code(e) == 'message_not_found':
            raise Gone(str(e)) from e
        raise


class Slack:
    """Use thrds for formatting, sends, edits and transport retries; paginate recovery reads explicitly."""

    def __init__(self, token: str, channel: str):
        from thrds import SlackClient

        self.client = SlackClient(token=token, channel=channel)

    @property
    def have(self) -> set[str] | None:
        """The workspace's custom emoji names, read once, at first use (`emoji_vocab.workspace_custom`); None when
        unreadable."""
        if '_have' not in vars(self):
            self._have = V.workspace_custom(self.client, 'nominal')
        return self._have

    def owns(self, message: dict) -> bool:
        """Ours by the bot's user or bot id, never its name: a post with a sender (`Config.sender`) is a `bot_message`
        under that post's own `username`, with no `user`, but the bot's `bot_id`."""
        return any(message.get(k) == v for k, v in zip(('user', 'bot_id'), self.client.bot_ids) if v)

    def _read(self, parent: str | None, since: float | None = None) -> list[dict]:
        args = {'channel': self.client.channel, 'limit': 100, 'include_all_metadata': True}
        if parent:
            args['ts'] = parent
        if since is not None:
            args['oldest'] = str(since)
        out = []
        while True:
            result = self.client._request('conversations.replies' if parent else 'conversations.history', args, method='GET')
            out.extend(result.get('messages', []))
            cursor = result.get('response_metadata', {}).get('next_cursor')
            if not cursor:
                return out
            args['cursor'] = cursor

    def messages(self, parent: str) -> list[dict]:
        try:
            return self._read(parent)
        except RuntimeError as e:
            if slack_api.error_code(e) == 'thread_not_found':
                return []
            raise

    def find(self, operation: str, parent: str | None, since: float) -> str | None:
        matches = [m['ts'] for m in self._read(parent, since) if self.owns(m) and
                   m.get('metadata', {}).get('event_payload', {}).get('operation') == operation]
        if len(matches) > 1:
            raise ValueError('nominal: multiple messages for one send intent')
        return matches[0] if matches else None

    def post(self, body: str, parent: str | None, operation: str, sender: Mapping[str, str] | None = None) -> str:
        """Post `body` (in `parent`'s thread) under `sender` (`Config.sender`: `username` and `icon_emoji` or `icon_url`,
        fixed once posted; the bot's `chat:write.customize`), else as the app."""
        # A vocabulary custom emoji the workspace lacks goes out as its stock one (`emoji_vocab.fallback`), before the
        # metadata is keyed by the text. thrds' own sync uses this metadata seam around post(). The payload contains no
        # credentials.
        body = V.fallback(body, self.have)
        previous = self.client._metadata_by_content
        self.client._metadata_by_content = {body: self._metadata(operation)}
        try:
            return self.client.post(body, thread_id=parent, **dict(sender or {})).id
        finally:
            self.client._metadata_by_content = previous

    @staticmethod
    def _metadata(operation: str) -> dict:
        return {'event_type': 'disky_nominal', 'event_payload': {'operation': operation}}

    def edit(self, ts: str, body: str, operation: str | None = None) -> None:
        with or_gone():
            self.client.edit(ts, V.fallback(body, self.have), **({'metadata': self._metadata(operation)} if operation else {}))

    def _sections(self, body: str) -> dict:
        """`body` (markdown, converted as thrds converts a post, a missing vocabulary emoji as its stock one) as one
        message's `section` blocks (`expanded_sections`); its first lines as the notification fallback (`fallback_text`)."""
        from thrds.mrkdwn import to_slack

        wire = to_slack(V.fallback(body, self.have))
        unfurl = not getattr(self.client, '_suppress_unfurls', False)
        return {'channel': self.client.channel, 'text': fallback_text(wire), 'unfurl_links': unfurl, 'unfurl_media': unfurl,
                'blocks': expanded_sections(wire)}

    def post_sections(self, body: str, parent: str | None, operation: str, sender: Mapping[str, str] | None = None,
                      broadcast: bool = False) -> str:
        """One message of `section` blocks (`_sections`: a body past a section's 3,000 characters in several), with
        `post`'s metadata and sender; `broadcast`: a reply also sent to the channel (`reply_broadcast`)."""
        data = {**self._sections(body), **dict(sender or {}), 'metadata': self._metadata(operation)}
        if parent:
            data['thread_ts'] = parent
            if broadcast:
                data['reply_broadcast'] = True
        return self.client._request('chat.postMessage', data)['ts']

    def edit_sections(self, ts: str, body: str) -> None:
        """Replace a `post_sections` message's sections (an edit keeps its sender, metadata and broadcast)."""
        with or_gone():
            self.client._request('chat.update', {**self._sections(body), 'ts': ts})

    def delete(self, ts: str) -> None:
        """Delete our message (a reply with no replies of its own leaves no tombstone); one already gone is not an
        error, so a report interrupted after it deleted can delete again."""
        slack_api.call_ok(self.client, 'chat.delete', {'channel': self.client.channel, 'ts': ts}, 'message_not_found')

    def alert_messages(self, link: str, since: float) -> list[dict]:
        """Our top-level messages since `since` linking `link` (a run's alerts, when they went to this channel), oldest
        first, each `{ts, text, metadata, replies}` (`replies`: its thread's reply count); never a thread's own head
        (`disky_nominal` metadata), which links runs too."""
        hits = [m for m in self._read(None, since) if self.owns(m) and m.get('thread_ts', m['ts']) == m['ts'] and link in m.get('text', '')
                and (m.get('metadata') or {}).get('event_type') != 'disky_nominal']
        return [{'ts': m['ts'], 'text': m.get('text', ''), 'metadata': m.get('metadata') or {}, 'replies': int(m.get('reply_count') or 0)}
                for m in sorted(hits, key=lambda m: float(m['ts']))]

    def folded_pointers(self) -> list[dict]:
        """Our top-level `↪` pointers (folded alerts, as the month thread used to leave them), oldest first, each `{ts,
        replies}`: the channel's whole history, read once (`sweep_folded`)."""
        hits = [m for m in self._read(None) if self.owns(m) and m.get('thread_ts', m['ts']) == m['ts'] and is_folded(m.get('text', ''))]
        return [{'ts': m['ts'], 'replies': int(m.get('reply_count') or 0)} for m in sorted(hits, key=lambda m: float(m['ts']))]

    def alert(self, link: str, since: float) -> str | None:
        """The first top-level message of ours since `since` linking `link`: a run's `fail` alert, when it went to this
        channel."""
        hits = self.alert_messages(link, since)
        return hits[0]['ts'] if hits else None

    def permalink(self, ts: str) -> str:
        return self.client._request('chat.getPermalink', {'channel': self.client.channel, 'message_ts': ts}, method='GET')['permalink']

    def _ok(self, method: str, args: dict, *benign: str) -> dict:
        """A call whose listed errors mean the change is already in place."""
        return slack_api.call_ok(self.client, method, args, *benign)

    def join(self) -> None:
        slack_api.join(self.client, self.client.channel)

    def pin(self, ts: str) -> None:
        slack_api.pin(self.client, self.client.channel, ts)

    def unpin(self, ts: str) -> None:
        slack_api.unpin(self.client, self.client.channel, ts)

    def canvas_create(self, body: str, title: str) -> str:
        content = {'type': 'markdown', 'markdown': body}
        try:
            return self.client._request('conversations.canvases.create', {
                'channel_id': self.client.channel, 'title': title, 'document_content': content})['canvas_id']
        except RuntimeError as e:
            if slack_api.error_code(e) != 'channel_canvas_already_exists':
                raise
        info = self.client._request('conversations.info', {'channel': self.client.channel}, method='GET')
        canvas = info['channel']['properties']['canvas']['file_id']
        if not self.canvas_edit(canvas, body) or not self.canvas_rename(canvas, title):
            raise RuntimeError('nominal: the channel names a canvas that no longer exists')
        return canvas

    def canvas_edit(self, canvas: str, body: str) -> bool:
        """Replace the canvas's content; False when the canvas is gone (deleted)."""
        return bool(self._ok('canvases.edit', {'canvas_id': canvas, 'changes': [
            {'operation': 'replace', 'document_content': {'type': 'markdown', 'markdown': body}}]}, 'canvas_not_found', 'canvas_deleted'))

    def canvas_rename(self, canvas: str, title: str) -> bool:
        """Set the canvas's title (its channel tab's label); False when the canvas is gone."""
        return bool(self._ok('canvases.edit', {'canvas_id': canvas, 'changes': [
            {'operation': 'rename', 'title_content': {'type': 'markdown', 'markdown': title}}]}, 'canvas_not_found', 'canvas_deleted'))


class DryRun:
    """A `Transport` that reads through `real` and records each write instead of making it (`run`'s `dry_run`): what a
    report would do now, against the channel as it stands. A post's ts is `dry<n>`, a thread with none of its own."""

    def __init__(self, real: Transport):
        self.real = real
        self.writes: list[tuple[str, str, str | None, str | None]] = []
        self._n = 0

    @property
    def have(self) -> set[str] | None:
        return self.real.have

    def _record(self, kind: str, ts: str, parent: str | None = None, body: str | None = None) -> str:
        self.writes.append((kind, ts, parent, body))
        return ts

    def _new(self) -> str:
        self._n += 1
        return f'dry{self._n}'

    def messages(self, parent: str) -> list[dict]:
        return [] if parent.startswith('dry') else self.real.messages(parent)

    def owns(self, message: dict) -> bool:
        return self.real.owns(message)

    def find(self, operation: str, parent: str | None, since: float) -> str | None:
        return self.real.find(operation, parent, since)

    def post(self, body: str, parent: str | None, operation: str, sender: Mapping[str, str] | None = None) -> str:
        return self._record('post', self._new(), parent, body)

    def post_sections(self, body: str, parent: str | None, operation: str, sender: Mapping[str, str] | None = None,
                      broadcast: bool = False) -> str:
        return self._record('post', self._new(), parent, body)

    def edit(self, ts: str, body: str, operation: str | None = None) -> None:
        self._record('edit', ts, None, body)

    def edit_sections(self, ts: str, body: str) -> None:
        self._record('edit', ts, None, body)

    def delete(self, ts: str) -> None:
        self._record('delete', ts)

    def alert(self, link: str, since: float) -> str | None:
        return self.real.alert(link, since)

    def alert_messages(self, link: str, since: float) -> list[dict]:
        return self.real.alert_messages(link, since)

    def folded_pointers(self) -> list[dict]:
        return self.real.folded_pointers()

    def permalink(self, ts: str) -> str:
        return f'https://dry/{ts}' if ts.startswith('dry') else self.real.permalink(ts)

    def join(self) -> None:
        self._record('join', '')

    def pin(self, ts: str) -> None:
        self._record('pin', ts)

    def unpin(self, ts: str) -> None:
        self._record('unpin', ts)

    def canvas_create(self, body: str, title: str) -> str:
        return self._record('canvas', self._new(), None, body)

    def canvas_edit(self, canvas: str, body: str) -> bool:
        self._record('canvas', canvas, None, body)
        return True

    def canvas_rename(self, canvas: str, title: str) -> bool:
        self._record('canvas', canvas, None, title)
        return True


def dry_text(before: dict, writes: list[tuple[str, str, str | None, str | None]]) -> str:
    """A dry run's writes (`DryRun.writes`), a line each: `delete TS`, `edit TS`, `post TS under PARENT`; an edit of a
    message the state holds the text of (a week's reply, an OP less its card line, an issue) followed by its changed
    lines (`- old`, `+ new`), any other post or edit by its text."""
    known: dict[str, str] = {}
    ops: set[str] = set()
    for ms in (before.get('months') or {}).values():
        known.update({ts: ms['week_bodies'][wk] for wk, ts in (ms.get('weeks') or {}).items() if wk in (ms.get('week_bodies') or {})})
        if ms.get('op_ts') and ms.get('op_text') is not None:
            known[ms['op_ts']] = ms['op_text']
            ops.add(ms['op_ts'])
    known.update({v['ts']: v['body'] for v in (before.get('issues') or {}).values() if v.get('body') is not None})
    counts: dict[str, int] = {}
    out: list[str] = []
    for kind, ts, parent, body in writes:
        counts[kind] = counts.get(kind, 0) + 1
        out.append(f"{kind} {ts}" + (f" under {parent}" if parent else ''))
        if body is None:
            continue
        # an OP's stored text is without its card line (`with_card`)
        new = (_CARD_LINE.sub('', body) if ts in ops else body).split('\n')
        if kind == 'edit' and ts in known:
            old = known[ts].split('\n')
            out += [f"  - {line}" for line in old if line not in new] + [f"  + {line}" for line in new if line not in old]
        else:
            out += [f"  {line}" for line in new]
    head = f"nominal (dry run): {plural(len(writes), 'write')}" + (f" ({', '.join(f'{n} {k}' for k, n in counts.items())})" if counts else '')
    return '\n'.join([head, *out])


#: State that outlives a thread: the pinned head (unpinned once a new head is pinned), the channel canvas, and the run
#: links still to write (`relink`)
KEPT = ('pinned', 'canvas', 'canvas_body', 'canvas_title', 'relink')
#: The most run links `relink` holds unwritten (a report without a database writes none)
RELINK_MAX = 10


def pin_head(state: dict, slack: Transport, save: Callable[[dict], None]) -> None:
    """Pin the open thread's head, then unpin the head it replaced; a closed thread's head is unpinned at once (the
    channel then pins nothing until the next thread opens). Idempotent: a head already pinned, or one no longer
    pinned (unpinned by hand, or deleted), is not an error."""
    was = state.get('pinned')
    if state.get('closed'):
        if was:
            slack.join()
            slack.unpin(was)
            del state['pinned']
            save(state)
        return
    move_pin(state, slack, save, state.get('parent'))


def move_pin(state: dict, slack: Transport, save: Callable[[dict], None], head: str | None) -> None:
    """Pin `head`, then unpin what was pinned before it (`state['pinned']`), and record it; nothing when it is already
    pinned (or there is none to pin)."""
    was = state.get('pinned')
    if not head or head == was:
        return
    slack.join()
    slack.pin(head)
    if was:
        slack.unpin(was)
    state['pinned'] = head
    save(state)


def phases(row: dict, n: int = 5) -> str:
    """A run's `n` longest phases, longest first (`list marin-na 9m 22s`)."""
    spans = sorted((s for s in row.get('spans') or [] if s.get('end') is not None and s.get('start') is not None),
                   key=lambda s: (s['start'] - s['end'], s['phase']))[:n]
    return ' · '.join(f"{s['phase']} {hm(s['end'] - s['start'])}" for s in spans)


def status(cfg: Config, done: list[dict]) -> str:
    """The deployment's state in a line: an open thread's headline (its streak), else the newest counted run's failure
    (`counted`: a cancelled run is no state of the deployment's)."""
    done = [r for r in done if counted(r)]
    _, good, boundary = segment(cfg, done)
    if good:
        return parent(cfg, good, boundary).split('\n', 1)[0].replace('**', '')
    return f"{cfg.mark(grade(done[0]))} {cfg.title}: latest run {describe(done[0])}" if done else f"{cfg.title}: no finished runs yet"


def canvas_text(cfg: Config, rows: list[dict], thread: str | None, series: Mapping[str, dict | int]) -> str:
    """The channel canvas: the deployment's `status`, each store, the latest finished run's outcome and longest phases,
    the last ten finished runs, and the site's pages. `rows` newest first; `thread` the open thread head's permalink.
    Its Updated line is the newest finished run's end, so the text is a function of the runs and a report with nothing
    new leaves it as it was (`write_canvas` then writes nothing)."""
    done = [r for r in rows if not live(r)]
    title = status(cfg, done)
    at = max((r['run']['finished_ts'] for r in done), default=None)
    out = [f"{title}" + (f" · [thread]({thread})" if thread else '')
           + (f"\n\nUpdated {datetime.fromtimestamp(at, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}." if at is not None else '')]
    if cfg.stores:
        out += ['## Stores', '\n'.join(f"- {store_line(cfg, label, store, series[store])}" for label, store in cfg.stores)]
    if done:
        latest = done[0]
        line = f"{reply(cfg, latest)}" + (f" · {o}" if (o := outcome(latest, duration=False)) else '')
        out += ['## Latest run', line + (f"\n\nLongest phases: {p}" if (p := phases(latest)) else '')]
        out += ['## Recent runs', '\n'.join(f"- {reply(cfg, r)}" + (f" · ${r['cost_usd']:.2f}" if r.get('cost_usd') is not None else '')
                                              for r in done[:10])]
    site = cfg.site.rstrip('/')
    out += ['## Pages', f"[All scans]({cfg.scans}) · [Health]({site}/health)"
            + ''.join(f" · [{label}]({cfg.page(store)})" for label, store in cfg.stores)]
    return '\n\n'.join(out) + '\n'


def write_canvas(state: dict, slack: Transport, body: str, title: str, save: Callable[[dict], None]) -> None:
    """Create the channel's canvas titled `title` (its tab's label), or replace its content when the body changed and
    its title when that did; nothing when neither changed."""
    if state.get('canvas_body') == body and state.get('canvas_title') == title:
        return
    slack.join()
    # A canvas deleted by hand is created again rather than failing every later report
    if not state.get('canvas') or not slack.canvas_edit(state['canvas'], body) or (
            state.get('canvas_title') != title and not slack.canvas_rename(state['canvas'], title)):
        state['canvas'] = slack.canvas_create(body, title)
    state['canvas_body'], state['canvas_title'] = body, title
    save(state)


def link_threads(state: dict, slack: Transport, write: Callable[[list[tuple[str, str]]], None], save: Callable[[dict], None]) -> None:
    """Each run's reply in the open thread (its outcome reply, else its ⏳ one) as `(run_id, permalink)`, given to `write`
    (`scan_runs.thread_url`) once per reply: `linked` remembers the reply each run was last written with, so a report
    asks Slack only for replies new since the last. A failed write leaves `linked` alone, to be retried next report.
    With senders: the run that opened the thread by changing its kind (`opener`) links its head, and a run whose ⏳
    reply was deleted with no reply in a thread (`relink`: its 🚫 reply, or its top-level alert) links that, once."""
    replies = {rid: r['ts'] for rid, r in (state.get('running') or {}).items()}
    replies.update(state.get('posted') or {})
    if state.get('opener') in replies and state.get('parent'):
        replies[state['opener']] = state['parent']
    relink = state.get('relink') or {}
    linked = state.get('linked') or {}
    todo = {rid: ts for rid, ts in {**replies, **relink}.items() if linked.get(rid) != ts}
    if not todo:
        if relink:
            del state['relink']
            save(state)
        return
    # A quiet thread's runs share its rolling reply: one permalink each reply
    urls = {ts: slack.permalink(ts) for ts in dict.fromkeys(todo.values())}
    write([(rid, urls[ts]) for rid, ts in todo.items()])
    state['linked'] = {**{rid: ts for rid, ts in linked.items() if rid in replies}, **{rid: ts for rid, ts in todo.items() if rid in replies}}
    state.pop('relink', None)
    save(state)


def adopt(cfg: Config, rows: list[dict], slack: Transport) -> dict:
    if not cfg.adopt_parent:
        raise ValueError('nominal: no parent configured for adoption')
    messages = slack.messages(cfg.adopt_parent)
    if not messages or messages[0]['ts'] != cfg.adopt_parent or not slack.owns(messages[0]):
        raise ValueError('nominal: adopted parent is missing or belongs to another sender')
    pattern = re.compile(re.escape(cfg.scans) + r'/([^>|)\s]+)')
    ids = {r['run']['run_id']: i for i, r in enumerate(rows)}
    latest_line = next((line for line in messages[0].get('text', '').splitlines() if re.match(r'Latest(?: completed)?:', line)), '')
    root = pattern.search(latest_line)
    if not root or unquote(root[1]) not in ids:
        raise ValueError('nominal: adopted parent has no covered run link')
    good, boundary = streak(rows[ids[unquote(root[1])]:])
    if not good:
        raise ValueError('nominal: adopted parent does not describe a clean streak')
    posted = {}
    for m in messages[1:]:
        match = pattern.search(m.get('text', ''))
        if not slack.owns(m) or not match:
            continue
        rid = unquote(match[1])
        if rid in posted:
            raise ValueError('nominal: duplicate owned run replies in adopted thread')
        posted[rid] = m['ts']
    return {'namespace': cfg.namespace, 'boundary': boundary['run']['run_id'] if boundary else None,
            'parent': cfg.adopt_parent, 'posted': posted}


def recover(state: dict, slack: Transport, check: Callable[[], None], persist: Callable[[], None],
            received: Callable[[dict, str], None]) -> None:
    """A persisted send intent (`pending`) whose answer was lost: found by its metadata and given to `received`; else
    kept, and this raises."""
    if pending := state.get('pending'):
        # An empty history page is not evidence that a timed-out send failed. Keep the intent until a receipt
        # is found; bounded polling ends in an explicit operator state, never an automatic second send. Later
        # invocations still check once, so eventual visibility can recover it without manual edits.
        attempts = 1 if state.get('operator_required') else 3
        for attempt in range(attempts):
            check()
            found = slack.find(pending['operation'], pending['parent'], pending['since'])
            if found:
                received(pending, found)
                break
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
        else:
            state['operator_required'] = pending['operation']
            persist()
            raise RuntimeError(f"nominal: send remains ambiguous ({pending['operation']}); inspect Slack and the persisted intent; no resend attempted")


def converge(
    cfg: Config,
    rows: list[dict],
    state: dict,
    slack: Transport,
    save: Callable[[dict], None],
    check: Callable[[], None],
    now: Callable[[], float] = time.time,
    stores: str = '',
    card: str | None = None,
) -> dict:
    """Caller holds the generation lease. Persist every send intent and returned/recovered message ID. `card`: the status
    card's URL (`card_url`), under an open head (`with_card`)."""
    if state.get('namespace') != cfg.namespace:
        raise ValueError('nominal: state belongs to another site/store/channel')

    def persist() -> None:
        check()
        save(state)

    def relinked(rid: str, ts: str) -> None:
        links = state.setdefault('relink', {})
        links.pop(rid, None)
        links[rid] = ts
        while len(links) > RELINK_MAX:
            links.pop(next(iter(links)))

    def received(pending: dict, ts: str) -> None:
        if pending['key'] == 'parent':
            state.update(parent=ts, parent_body=pending['body'])
            if pending.get('sender'):
                # Its sender names the thread, so its text is `bare`; a head posted without one keeps its full text
                state['head_sender'] = pending['sender']['username']
        elif pending['key'] == 'rolling':
            # The sender it was posted under (None: the app's), which `chat.update` can't change: see `rolling_retired`
            state.update(rolling=ts, rolling_body=pending['body'], rolling_sender=pending.get('sender'))
        elif pending['key'].startswith('running:'):
            state.setdefault('running', {})[pending['key'].removeprefix('running:')] = {'ts': ts, 'parent': pending['parent']}
        elif pending['key'].startswith('cancelled:'):
            rid = pending['key'].removeprefix('cancelled:')
            state.get('running', {}).pop(rid, None)
            relinked(rid, ts)
        else:
            state.setdefault('posted', {})[pending['key']] = ts
        state.pop('pending', None)
        state.pop('operator_required', None)
        persist()

    def send(key: str, body: str, root: str | None, scope: str | None, sender: Mapping[str, str] | None = None) -> None:
        operation = str(uuid5(NAMESPACE_URL, f'{cfg.namespace}|{scope}|{key}'))
        pending = {'key': key, 'body': body, 'parent': root, 'operation': operation, 'since': now() - 1,
                   **({'sender': dict(sender)} if sender else {})}
        state['pending'] = pending
        persist()
        check()
        received(pending, slack.post(body, root, operation, sender))

    recover(state, slack, check, persist, received)
    # The thread is decided by counted runs only (`counted`); a live run gets a ⏳ reply in the open thread (`running`),
    # which becomes its reply there when it ends in that thread, else is edited where it stands, linking where it was
    # reported. A cancelled run's ⏳ reply becomes its 🚫 reply where it stands; it joins no thread. With senders a
    # reply's icon can't change: an ended run's ⏳ reply is deleted, then its reply posted with its outcome's sender in
    # the same thread (in another thread, nothing more: the run is the new thread's). Every delete and post here runs
    # under the caller's lease (the job's own report and `batch-events`' converge alike), and a delete repeated after an
    # interrupted report finds nothing (`Slack.delete`), so no ⏳ reply is posted again twice.
    live_rows = [r for r in rows if live(r)]
    stopped = [r for r in rows if not live(r) and cancelled(r)]
    rows = [r for r in rows if counted(r)]
    waiting: dict = dict(state.get('running') or {})
    for row in sorted(stopped, key=lambda r: r['run']['started_ts']):
        rid = row['run']['run_id']
        if rid in waiting and cfg.senders:
            check()
            slack.delete(waiting[rid]['ts'])
            text, sender = run_post(cfg, row)
            send('cancelled:' + rid, text, waiting.pop(rid)['parent'], 'cancelled', sender)
        elif rid in waiting:
            check()
            slack.edit(waiting.pop(rid)['ts'], reply(cfg, row))
            state.get('running', {}).pop(rid, None)
            persist()
    if not rows:
        return state
    head, good, boundary = segment(cfg, rows)
    boundary_id = boundary['run']['run_id'] if boundary else None
    was = state.get('key', 'clean')
    if good and boundary is None and state.get('parent') and state.get('boundary') is not None:
        raise ValueError('nominal: run history no longer covers the recorded streak boundary')
    if state.get('parent') and (not good or was != head or state.get('boundary') != boundary_id):
        if not state.get('closed'):
            # What ended the thread: the run after its newest reply (else, as before replies existed, the boundary)
            newest = next((i for i, r in enumerate(rows) if r['run']['run_id'] in state.get('posted', {})), None)
            stop = rows[newest - 1] if newest else boundary or rows[0]
            if was == 'clean':
                reason = 'phase issues' if stop['run']['status'] == 'succeeded' and issues(stop) else stop['run']['status']
            else:
                reason = 'clean' if clean(stop) else describe(stop)
            old = closed_runs(rows, stop, state.get('boundary'))
            body = closed_head(cfg, was, old, stop, reason, bare=bool(state.get('head_sender')))
            check()
            slack.edit(state['parent'], body)
            state.update(closed=True, closed_body=body)
            persist()
            if state.get('rolling'):
                # A quiet thread's rolling reply ends as its runs and the one that ended it, with no runs going
                final = trail(cfg, [stop, *old[0]][:10])
                if state.get('rolling_body') != final:
                    check()
                    slack.edit(state['rolling'], final)
                    state['rolling_body'] = final
                    persist()
        if good:
            kept = {k: state[k] for k in KEPT if k in state}
            # The new head links the closed one (`previous_url`); once it is posted, the closed head's "Ended by" line
            # links it back (`previous_body`: the closed head as last written, dropped once relinked)
            prev = {'previous': state['parent'], 'previous_url': slack.permalink(state['parent']),
                    **({'previous_body': state['closed_body']} if state.get('closed_body') else {})}
            state.clear()
            state.update(namespace=cfg.namespace, boundary=boundary_id, posted={}, **kept, **prev)
            if head != 'clean':
                state['key'] = head
            if cfg.senders:
                # The run that changed the thread's kind: the new head is its message (`link_threads`)
                state['opener'] = good[-1]['run']['run_id']
            persist()
    ended = {r['run']['run_id']: r for r in rows if r['run']['run_id'] in waiting}
    good_ids = {r['run']['run_id'] for r in good}
    here = {rid for rid in ended if rid in good_ids and not state.get('closed') and state.get('parent') == waiting[rid]['parent']}
    if good:
        state['boundary'] = boundary_id
        if head == 'clean':
            state.pop('key', None)
        else:
            state['key'] = head
        # A clean thread keeps the operation ids it always had; a failure thread's name its key too
        scope = boundary_id if head == 'clean' else f'{head}|{boundary_id}'
        quiet = cfg.quiet and head == 'clean'
        # A head posted with a sender drops what the sender says; one posted without (before senders) keeps it
        bare = bool(state.get('head_sender')) if state.get('parent') else cfg.senders
        body = with_card(cfg, parent(cfg, good, boundary, live_rows, stores, quiet=quiet, bare=bare, prev=state.get('previous_url')), card, good[0])
        if not state.get('parent'):
            kind = 'clean' if head == 'clean' else 'issues' if grade(good[-1]) == 'issues' else 'failed'
            send('parent', body, None, scope, cfg.sender(kind))
        if state.get('previous_body'):
            check()
            slack.edit(state['previous'], next_thread(cfg, state['previous_body'], slack.permalink(state['parent'])))
            del state['previous_body']
            persist()
        # New threads bootstrap ten; established threads append every missing run after the newest known one. A quiet
        # thread posts none: its runs are lines of one rolling reply, which each run's link (`link_threads`) names.
        posted = state.setdefault('posted', {})
        todo = [] if quiet else missing(good, posted)
        if quiet:
            lines = trail(cfg, good, live_rows)
            runs = cfg.sender('runs')
            if state.get('rolling') and ('rolling_sender' not in state or face(state['rolling_sender']) != face(runs)):
                # Posted under another icon (an `emoji` / `icons` change, a stock icon's, or unknown: before
                # `rolling_sender` was kept), which an edit can't change (a name alone isn't worth a repost: a reply
                # posted as the app keeps standing once senders are on): posted again, its runs moved to the new reply
                # (`stale`, saved first), then it goes. `rolling_retired` holds it until deleted, so an interrupted
                # report deletes it next time; the repost's intent is its own (`scope`), never the old reply's.
                state['rolling_retired'] = state.pop('rolling')
                state.pop('rolling_body', None)
            retired = state.get('rolling_retired')
            if not state.get('rolling'):
                send('rolling', lines, state['parent'], f'{scope}|{retired}' if retired else scope, runs)
            elif state.get('rolling_body') != lines:
                check()
                slack.edit(state['rolling'], lines)
                state['rolling_body'] = lines
                persist()
            before = dict(posted)
            for row in reversed(good[:10]):
                posted.setdefault(row['run']['run_id'], state['rolling'])
            # Per-run replies from before the thread was quiet: their runs link the rolling reply (saved first), then
            # they go, so a quiet thread converges to its head and the one reply whatever posted it before
            gone = {ts for ts in posted.values() if ts not in (state['rolling'], state['parent'])}
            stale = sorted(gone | {retired} if retired else gone)
            for rid, ts in posted.items():
                if ts in stale:
                    posted[rid] = state['rolling']
            if posted != before:
                persist()
            for ts in stale:
                check()
                slack.delete(ts)
            if retired:
                del state['rolling_retired']
                persist()
        # In a failure thread a run's reply takes the lines its steps' top-level alerts posted (`fold`)
        folding = head != 'clean'
        for rid in sorted(here, key=lambda rid: ended[rid]['run']['started_ts']):
            alerts, extra = fold(cfg, slack, ended[rid]) if folding and not clean(ended[rid]) else ([], '')
            check()
            if cfg.senders:
                # Its ⏳ reply gone first (persisted), so an interrupted report posts its reply as a missing one; in a
                # quiet thread (a ⏳ reply from before it was quiet) the rolling reply lists the run, and nothing posts
                slack.delete(waiting.pop(rid)['ts'])
                state.get('running', {}).pop(rid, None)
                persist()
                if quiet:
                    continue
                text, sender = run_post(cfg, ended[rid])
                send(rid, text + extra, state['parent'], scope, sender)
            else:
                slack.edit(waiting[rid]['ts'], reply(cfg, ended[rid]) + extra)
                posted[rid] = waiting.pop(rid)['ts']
                state.get('running', {}).pop(rid, None)
                persist()
            folded(slack, alerts, posted[rid])
        for row in reversed(todo):
            if row['run']['run_id'] not in posted:
                alerts, extra = fold(cfg, slack, row) if folding and not clean(row) else ([], '')
                text, sender = run_post(cfg, row)
                send(row['run']['run_id'], text + extra, state['parent'], scope, sender)
                folded(slack, alerts, posted[row['run']['run_id']])
        for row in reversed([] if quiet else live_rows):
            if row['run']['run_id'] not in state.get('running', {}):
                text, sender = run_post(cfg, row)
                send('running:' + row['run']['run_id'], text, state['parent'], scope, sender)
        if state.get('parent_body') != body:
            check()
            slack.edit(state['parent'], body)
            state['parent_body'] = body
            persist()
        recent = {r['run']['run_id']: posted[r['run']['run_id']] for r in reversed(good[:10]) if r['run']['run_id'] in posted}
        if recent != posted:
            state['posted'] = recent
            persist()
    # A ⏳ reply whose run ended outside its thread: its outcome where it stands, linking the thread that took the run,
    # else the run's top-level alert in this channel (a `clean` thread's failure), when there is one.
    for rid, row in sorted(ended.items(), key=lambda kv: kv[1]['run']['started_ts']):
        if rid not in waiting:
            continue
        if cfg.senders:
            # Nothing more in its old thread: deleted; the thread that took the run has it (its head, `opener`), else
            # its top-level alert in this channel is where it links (`relink`), when there is one
            check()
            slack.delete(waiting.pop(rid)['ts'])
            if not (rid in state.get('posted', {}) and state.get('parent')):
                if ts := slack.alert(cfg.link(row['run']), row['run']['started_ts']):
                    relinked(rid, ts)
            persist()
            continue
        if rid in state.get('posted', {}) and state.get('parent'):
            label, ts = 'thread', state['parent']
        else:
            label, ts = 'alert', slack.alert(cfg.link(row['run']), row['run']['started_ts'])
        suffix = f" · [{label}]({slack.permalink(ts)})" if ts else ''
        check()
        slack.edit(waiting.pop(rid)['ts'], reply(cfg, row) + suffix)
    live_ids = {r['run']['run_id'] for r in live_rows}
    keep = {rid: v for rid, v in {**waiting, **(state.get('running') or {})}.items() if rid in live_ids}
    if keep and state.get('running') != keep:
        state['running'] = keep
        persist()
    elif not keep and 'running' in state:
        del state['running']
        persist()
    return state


#: A failure reply that's `news` is also sent to the channel (`reply_broadcast`) unless its run ended this long before the
#: deployment's first monthly report (`since`): the failures a cutover seeds the month with were reported in the status threads.
#: The report that cuts over can be the end of a failed run, which is news.
SEED_GRACE = 3600
#: The status threads' state a cutover keeps: `KEPT` (the pin, the canvas), and each run's last written link
#: (`link_threads`), so only runs whose reply moved are written again
MONTH_KEPT = (*KEPT, 'linked')
#: The run outcomes (`grade`) whose run reply says how they went wrong (`record`'s `describe`): before `clean_since`,
#: the only runs whose alerts `converge_monthly` read
OWN_REPLY = ('failed', 'issues')
#: A month link in an OP's text, as the site's `linkLine` (and `digest.month_links`) writes it
_MONTH_LINK = r"\[(?:← [A-Z][a-z]+|[A-Z][a-z]+ →)\]\([^()\s]+\)"
_MONTHS_LINE = re.compile(rf"{_MONTH_LINK}(?: · {_MONTH_LINK})*")
#: A head's trailing card line (`with_card`)
_CARD_LINE = re.compile(r"\n\n!\[[^\]\n]*\]\([^()\s]+\)$")

#: The site's month OP (`POST /api/scan-runs/month-op`, `site_month_op`): `(month, prev_url, next_url) → (text, card_url)`
MonthOp = Callable[[str, str | None, str | None], tuple[str, str | None]]


def month_of(row: dict) -> str:
    """A run's UTC month (`YYYY-MM`), by its start."""
    return datetime.fromtimestamp(row['run']['started_ts'], timezone.utc).strftime('%Y-%m')


def _ym(month: str) -> tuple[int, int]:
    y, m = month.split('-')
    return int(y), int(m)


def prior(month: str) -> str:
    y, m = _ym(month)
    return f"{y - (m == 1):04d}-{(m - 2) % 12 + 1:02d}"


def following(month: str) -> str:
    y, m = _ym(month)
    return f"{y + (m == 12):04d}-{m % 12 + 1:02d}"


def month_end(month: str) -> float:
    """The first second after `month` (UTC)."""
    y, m = _ym(following(month))
    return datetime(y, m, 1, tzinfo=timezone.utc).timestamp()


def month_name(month: str) -> str:
    y, m = _ym(month)
    return f"{date(y, m, 1):%B %Y}"


def week_of(row: dict) -> str:
    """A run's ISO week (`2026-W48`), by its start (UTC)."""
    year, week, _ = datetime.fromtimestamp(row['run']['started_ts'], timezone.utc).isocalendar()
    return f"{year}-W{week:02d}"


def week_label(week: str) -> str:
    """`wk of 11/23`: an ISO week's Monday."""
    year, w = week.split('-W')
    return f"wk of {date.fromisocalendar(int(year), int(w), 1):%m/%d}"


def week_sender(cfg: Config, week: str) -> dict[str, str] | None:
    """A weekly runs reply's sender (`Config.senders`; None when off): `wk of 11/23 · runs` under the app's own icon
    (`avatar('runs')`)."""
    return {'username': f"{week_label(week)} · runs", **cfg.avatar('runs')} if cfg.senders else None


#: A run's detail line under its line in its week's reply (`week_text`)
DETAIL = '↳ '


#: A clean run's detail line's mark (a step's warning that recorded no phase issue): a note, not a warning
NOTE = V.stock('run.note')
#: What `same_line` compares: a line's links, then its numbers (scan ids, counts, exit codes) left out
_LINKS = re.compile(r" · \[[^\]\n]*\]\([^()\s]*\)")
_NUMBERS = re.compile(r"\d+(?:\.\d+)?")


def started(row: dict) -> datetime:
    return datetime.fromtimestamp(row['run']['started_ts'], timezone.utc)


def line_key(row: dict) -> tuple | None:
    """Runs sharing a line in a week's reply (`week_text`): finished runs in a row on one UTC day with the same outcome,
    trigger, starter and reason (`short`; a clean run's `deferred`). A live run has a line of its own (None)."""
    if live(row):
        return None
    return started(row).date(), grade(row), *starter(row), deferred(row) if clean(row) else short(row)


def same_line(line: str) -> str:
    """A detail line as `week_text` dedupes it: what runs failing the same way share (`_LINKS`, `_NUMBERS` left out)."""
    return _NUMBERS.sub('#', _LINKS.sub('', line))


def tagged(line: str, at: str) -> str:
    """A detail line marked as from the run at `at` (before its links)."""
    m = _LINKS.search(line)
    i = m.start() if m else len(line)
    return f"{line[:i]} ({at}){line[i:]}"


def week_line(cfg: Config, rows: list[dict], details: Mapping[str, list[str]], replies: Mapping[str, str],
              after: dict | None, seen: set[str] | None = None) -> str:
    """One line of a week's reply (`week_text`): `rows` (a `line_key` group, oldest first) as their outcome's emoji, the
    trigger, each run's time (its date on the first) linked to its record with its duration, who started them, then a
    clean line's `deferred` and, after an unclean run (`after`: the counted run before them), `cleared`; an unclean
    line's reason (`describe`, the first run's error). Each run's detail lines go under it once (`same_line`), a later
    run's marked with its time, a clean line's as notes (`NOTE`); a later failed run's own error, when it differs, too.
    A run's lines about its accepted issues (`known`) are left out: the acceptance's lines say it, once (`acceptance_marks`).
    `seen`: the detail lines (`same_line`) the week's earlier lines show, which this one leaves out (and adds its own
    to): an issue that lasts the week reads its lines once, under the line where it began."""
    first = rows[0]
    if live(first):
        return running(cfg, first)
    emoji, by = starter(first)
    ok = clean(first)
    times = ' · '.join(f"[{stamp(r) if r is first else f'{started(r):%H:%MZ}'}]({cfg.link(r['run'])}) {took(r)}"
                       + (f" ([reply]({replies[r['run']['run_id']]}))" if r['run']['run_id'] in replies else '') for r in rows)
    tail = (deferred(first) + (' · cleared' if after is not None and not clean(after) else '')) if ok else f" · {describe(first)}"
    seen = set() if seen is None else seen
    lines: list[str] = []
    for r in rows:
        accepted = {str(i.get('phase')) for i in known(r)}
        own = [line for line in details.get(r['run']['run_id'], []) if not any(about(line, p) for p in accepted)]
        if r is not first and same_line(detail(r)) != same_line(detail(first)):
            own = [f"failed: {detail(r)}", *own]
        for line in own:
            if (k := same_line(line)) not in seen:
                seen.add(k)
                lines.append(line if r is first else tagged(line, f"{started(r):%H:%MZ}"))
    note = f"{NOTE} " if ok else ''
    return (f"{cfg.mark(grade(first))} {emoji} {times}" + (f" · {by}" if by else '') + tail
            + ''.join(f"\n{DETAIL}{note}{line}" for line in lines))


def about(line: str, phase: str) -> bool:
    """Whether a detail line (a step's alert line, which starts with its phase) is about `phase`."""
    return re.match(re.escape(phase) + r"(?![\w-])", line) is not None


def week_text(cfg: Config, week: str, runs: list[dict], details: Mapping[str, list[str]],
              replies: Mapping[str, str] | None = None, before: dict | None = None,
              marks: Mapping[str, list[str]] | None = None) -> str:
    """A week's rolling runs reply, oldest first: a line per run of runs alike (`line_key`: a day's same outcome and
    reason, so a repeated issue reads once; `week_line`), a live run's its own (`running`), each run's detail lines
    (`details`: its folded alerts' lines, each step's message and task logs) under its line, each once a week (gcs's
    week of 12/07 repeated the same `non-live` and `egress` lines under each of 7 runs), a run with an old failure
    reply still standing (`replies`, without `Config.cleanup`) linking it. A clean line after an unclean run says
    `cleared` (`before`: the counted run before the week's first). With senders off, headed by the week, which the
    sender says. Where an acceptance starts or ends (`marks`: `acceptance_marks`), its line, before the run's line: runs
    alike either side of it read as two lines. Past a `section`'s 3,000 characters the message splits between
    lines, never between a line and its detail lines (`section_texts`)."""
    head = [] if cfg.senders else [f"**{week_label(week)} · runs**"]
    # Each entry a `line_key` group of runs, or a mark's line
    groups: list[list[dict] | str] = []
    for r in runs:
        groups += (marks or {}).get(r['run']['run_id'], [])
        k = line_key(r)
        if k is not None and groups and isinstance(last := groups[-1], list) and line_key(last[0]) == k:
            last.append(r)
        else:
            groups.append([r])
    out, after = [], before
    seen: set[str] = set()
    for g in groups:
        if isinstance(g, str):
            out.append(g)
            continue
        out.append(week_line(cfg, g, details, replies or {}, after, seen))
        after = next((r for r in reversed(g) if counted(r)), after)
    return '\n'.join(head + out)


def relink_op(text: str, month: str, prev_url: str | None, next_url: str | None) -> str:
    """A closed month's OP `text` with its month-link line (its last: `digest.month_links`, the site's `linkLine`)
    replaced by one linking `prev_url` / `next_url`, else that line appended; nothing else changes (the digest's
    `relink_text`, over the text nominal posted and keeps rather than Slack's stored wire form)."""
    from .digest import month_links

    line = month_links(date(*_ym(month), 1), prev_url, next_url)
    lines = text.split('\n')
    at = [i for i, s in enumerate(lines) if _MONTHS_LINE.fullmatch(s)]
    if at:
        lines[at[-1]] = line
    else:
        lines.append(line)
    return '\n'.join(lines)


def cutover_head(body: str, month: str, url: str) -> str:
    """An open status thread's head as the cutover leaves it: as last written, without its card (its signed URL
    expires), linking the month thread."""
    return _CARD_LINE.sub('', body) + f"\n\nRuns now report in the monthly thread: [{month_name(month)}]({url})."


def cutover_start(state: dict, at: float) -> None:
    """The first monthly report's state: the status threads' set aside (`legacy`, for `finish_legacy`), but `MONTH_KEPT`;
    `months` empty; `since` the cutover's time (`SEED_GRACE`)."""
    legacy = {k: state.pop(k) for k in [k for k in state if k not in ('namespace', 'pending', 'operator_required', *MONTH_KEPT)]}
    state.update(months={}, since=at)
    if legacy.get('parent') or legacy.get('running') or legacy.get('rolling'):
        state['legacy'] = legacy


def finish_legacy(cfg: Config, state: dict, slack: Transport, check: Callable[[], None], persist: Callable[[], None],
                  month: str, url: str) -> None:
    """The cutover's end of the status threads, each step persisted (an interrupted report resumes): the open thread's
    head edited a last time to link the month thread (`cutover_head`; a closed thread's is left as it ended), a quiet
    thread's rolling reply without its runs going now (the month thread lists them), every ⏳ reply deleted; then only
    the last head's ts is kept (`status_thread`)."""
    legacy = state['legacy']
    if legacy.get('parent') and legacy.get('parent_body') and not legacy.get('closed') and not legacy.get('final'):
        check()
        slack.edit(legacy['parent'], cutover_head(legacy['parent_body'], month, url))
        legacy['final'] = True
        persist()
    if legacy.get('rolling') and legacy.get('rolling_body'):
        lines = '\n'.join(s for s in legacy['rolling_body'].split('\n') if not s.startswith(cfg.mark('running')))
        if lines and lines != legacy['rolling_body']:
            check()
            slack.edit(legacy['rolling'], lines)
            legacy['rolling_body'] = lines
            persist()
    for rid in list(legacy.get('running') or {}):
        check()
        slack.delete(legacy['running'][rid]['ts'])
        del legacy['running'][rid]
        persist()
    if legacy.get('parent'):
        state['status_thread'] = legacy['parent']
    del state['legacy']
    persist()


def converge_monthly(
    cfg: Config,
    rows: list[dict],
    state: dict,
    slack: Transport,
    save: Callable[[dict], None],
    check: Callable[[], None],
    month_op: MonthOp,
    now: Callable[[], float] = time.time,
    accepted: Sequence[Mapping] = (),
) -> dict:
    """`Config.monthly`'s report (the caller holds the generation lease; `rows` newest first; specs/admin-monthly-thread.md,
    specs/admin-channel-issues.md). The newest run's month opens a thread when it has none: its OP (`month_op`'s text,
    under `<title> · runs`, the card under it), linking the month before's thread. Each open month then converges: one
    rolling runs reply per ISO week (`week_text`: a run's detail lines, its steps' alerts folded in, under its
    line; edited in place, in several sections past 3,000 characters), and the OP as the site renders it now with the
    months either side linked and, on the newest month, the open issues above it (`op_issues`); once past its end with no
    run going, the month closes (the site's closed render: no status line, no card, no issues) and its OP is never
    re-rendered again, only relinked when the next month opens (`relink_op`).

    The channel holds only what is broken now: one top-level message per open issue (`open_issues`, by phase), opened
    by the first run with it, edited as later runs repeat it, and deleted once it resolves (struck through instead when
    it has replies). A later run's warning that would only say what the message already says isn't posted
    (`defers_warning`), so the message keeps its lines until a run of it has lines of its own. It opens as a post of its own, under its kind's sender, or as that run's own alert, its text edited,
    when one is about that phase and of that kind (`alert_kind`): an alert's sender is fixed and an edit notifies nobody,
    so a warning never becomes the failure's post. An issue whose kind changes is posted again, the old post retired as
    an alert is. A run's other alerts are deleted once their lines are in its week's reply (a pointer when they have
    replies). Nothing is broadcast.

    An accepted issue (specs/accepted-issues.md: `accepted`, `/api/scan-runs`' acceptances) stays open while its
    acceptance does: its message, where it has one, is edited once into its ☑️ form (`known_issue_text`, which no later
    run changes), and none is posted for one without. The OP names the open acceptances in a Known line each
    (`op_issues`), the week replies where each starts and ends (`acceptance_marks`); once its phase works again, its
    message reads `working again since` that run as it resolves.

    A message someone deleted in Slack doesn't fail the report (`Gone`): an open issue's or a week's reply is posted
    again, a retired one skipped. Only a month's OP, its thread's head, still raises.

    `posted` maps each of those months' runs to its week's reply, for `link_threads`. Every post is a persisted send
    intent (`recover`) and every edit is made only when its text changed, so a report with nothing new writes nothing.
    The deployment's first monthly report is its cutover (`cutover_start`, `finish_legacy`). A month the state still
    lists failure replies for (the thread before specs/admin-channel-issues.md) keeps them, each linked from its run's
    line; with `Config.cleanup`, their detail lines are read into its weeks' replies, then each deleted, and once, the
    channel's old `↪` pointers are deleted (`folded_swept`).

    State: `months` = `{YYYY-MM: {op_ts, op_url, op_text, op_card, weeks: {iso_week: ts}, week_bodies: {iso_week: text},
    week_urls: {iso_week: permalink}, details: {run_id: [line]}, prev_url, next_url, closed}}`, `since`, `posted`,
    `issues` = `{phase: {ts, url, body, kind}}` (the open issues' channel messages; no `kind` on one from before it was
    kept: its sender's isn't known, so it's only ever edited), `unfolded` = `{run_id: [{ts, replies, title, lines, kind}]}`
    (a run's alerts read but not yet adopted or deleted; a run stays listed until a whole report of it is done
    (`finish_report`), so one listed when a report starts has alerts from since the last read, e.g. the one saying that
    report failed, and they're read too), `clean_since` (when its reports began reading
    clean runs' alerts)."""
    if state.get('namespace') != cfg.namespace:
        raise ValueError('nominal: state belongs to another site/store/channel')

    def persist() -> None:
        check()
        save(state)

    def received(pending: dict, ts: str) -> None:
        kind, _, rest = pending['key'].partition(':')
        month, _, item = rest.partition(':')
        ms = (state.get('months') or {}).get(month)
        # A status-thread post's intent (from before the cutover) names no month: it stands in that thread
        if ms is not None and kind == 'op':
            ms.update(op_ts=ts, op_text=pending['body'], op_card=pending['card'], prev_url=pending['prev_url'], next_url=None)
        elif ms is not None and kind == 'week':
            ms['weeks'][item] = ts
            ms['week_bodies'][item] = pending['body']
        elif kind == 'issue':
            state.setdefault('issues', {})[pending['issue']] = {'ts': ts, 'body': pending['body'], 'kind': pending.get('outcome')}
        state.pop('pending', None)
        state.pop('operator_required', None)
        persist()

    def operation_of(key: str) -> str:
        return str(uuid5(NAMESPACE_URL, f'{cfg.namespace}|monthly|{key}'))

    def send(key: str, body: str, parent: str | None, post: Callable[[str], str], **extra: object) -> None:
        operation = operation_of(key)
        pending = {'key': key, 'body': body, 'parent': parent, 'operation': operation, 'since': now() - 1, **extra}
        state['pending'] = pending
        persist()
        check()
        received(pending, post(operation))

    def op_body(text: str, card: str | None, runs: list[dict]) -> str:
        return with_card(cfg, text, card, runs[-1]) if runs else text

    recover(state, slack, check, persist, received)
    if 'months' not in state:
        cutover_start(state, now())
        persist()
    if not rows:
        return state
    months: dict[str, dict] = state['months']
    chrono = sorted(rows, key=lambda r: (r['run']['started_ts'], r['run']['run_id']))
    by_month: dict[str, list[dict]] = {}
    for r in chrono:
        by_month.setdefault(month_of(r), []).append(r)
    since = state['since'] - SEED_GRACE
    done = [r for r in chrono if counted(r) and r['run']['finished_ts'] >= since]
    newest = max(by_month)
    todo = sorted(m for m in {newest, *months} if not months.get(m, {}).get('closed'))
    for m in todo:
        ms = months.setdefault(m, {'weeks': {}, 'week_bodies': {}})
        if not ms.get('op_ts'):
            prev = months.get(prior(m), {}).get('op_url')
            text, card = month_op(m, prev, None)
            first = op_body(text, card, by_month.get(m, []))
            send(f'op:{m}', text, None, lambda op: slack.post(first, None, op, cfg.sender('runs')), card=first != text, prev_url=prev)
        if not ms.get('op_url'):
            ms['op_url'] = slack.permalink(ms['op_ts'])
            persist()
    if 'legacy' in state:
        finish_legacy(cfg, state, slack, check, persist, newest, months[newest]['op_url'])
    # The thread before specs/admin-channel-issues.md: each failure reply's lines into its run's details, the reply
    # deleted once its week's reply carries them (below); its channel copy goes with it
    for m in todo if cfg.cleanup else ():
        ms = months[m]
        if ms.get('failures'):
            got = {x['ts']: x for x in slack.messages(ms['op_ts'])}
            details = ms.setdefault('details', {})
            for rid, ts in ms['failures'].items():
                details.setdefault(rid, reply_lines(got.get(ts)))
            ms['retire'] = sorted({*ms.get('retire', []), *ms['failures'].values()})
            del ms['failures']
            ms.pop('failure_urls', None)
            persist()
    if state.pop('loud', None) is not None:
        persist()
    # Each finished run's alerts, once: their lines its details, the alerts kept to adopt or delete (below). A clean run's
    # too: a step can warn without a phase issue (cw's static-names `runs lag`, 2026-11-26), and its alert left the channel
    # holding something no issue tracks. Clean runs that finished before the deployment's reports read them (`clean_since`)
    # are the migration's (`Config.cleanup`): without it, their alerts stay, unread.
    if 'clean_since' not in state:
        state['clean_since'] = now()
        persist()
    unfolded: dict[str, list[dict]] = state.setdefault('unfolded', {})
    for m in todo:
        details = months[m].setdefault('details', {})
        for r in by_month.get(m, []):
            rid = r['run']['run_id']
            if live(r) or (rid in details and rid not in unfolded):
                continue
            fin = r['run']['finished_ts']
            ours = grade(r) in OWN_REPLY or cfg.cleanup or fin >= state['clean_since']
            if fin < since or not ours:
                details[rid] = []
                persist()
                continue
            had, held = details.get(rid, []), unfolded.setdefault(rid, [])
            known = {a['ts'] for a in [*held, *state.get('issues', {}).values()]}
            alerts = [a for a in fold(cfg, slack, r)[0] if a['ts'] not in known]
            details[rid] = [*had, *(line for a in alerts for line in alert_lines(a)[1] if line not in had)]
            held += [{'ts': a['ts'], 'replies': a['replies'], 'title': alert_lines(a)[0], 'lines': alert_lines(a)[1],
                      'kind': alert_kind(a)} for a in alerts]
            persist()
    posted: dict[str, str] = {}
    at = {r['run']['run_id']: i for i, r in enumerate(chrono)}
    marks = acceptance_marks(cfg, accepted, chrono)
    for m in todo:
        ms, runs = months[m], by_month.get(m, [])
        weeks: dict[str, list[dict]] = {}
        for r in runs:
            weeks.setdefault(week_of(r), []).append(r)
        for wk, wruns in weeks.items():
            before = next((r for r in reversed(chrono[:at[wruns[0]['run']['run_id']]]) if counted(r)), None)
            text = week_text(cfg, wk, wruns, ms['details'], ms.get('failure_urls'), before, marks)
            if wk in ms['weeks'] and ms['week_bodies'].get(wk) != text:
                check()
                try:
                    slack.edit_sections(ms['weeks'][wk], text)
                    ms['week_bodies'][wk] = text
                except Gone:
                    for of in ('weeks', 'week_bodies', 'week_urls'):
                        ms.get(of, {}).pop(wk, None)
                persist()
            if wk not in ms['weeks']:
                send(f'week:{m}:{wk}', text, ms['op_ts'], lambda op: slack.post_sections(text, ms['op_ts'], op, week_sender(cfg, wk)))
            posted.update({r['run']['run_id']: (ms.get('failures') or {}).get(r['run']['run_id']) or ms['weeks'][wk] for r in wruns})
        for ts in list(ms.get('retire', [])):
            check()
            slack.delete(ts)
            ms['retire'].remove(ts)
            persist()
        if 'retire' in ms:
            del ms['retire']
            persist()

    def week_url(row: dict) -> str | None:
        ms, wk = months.get(month_of(row)), week_of(row)
        if not ms or wk not in ms['weeks']:
            return None
        if wk not in ms.setdefault('week_urls', {}):
            ms['week_urls'][wk] = slack.permalink(ms['weeks'][wk])
            persist()
        return ms['week_urls'][wk]

    want = open_issues(done)
    have: dict[str, dict] = state.setdefault('issues', {})
    full = {a.get('id'): a for a in accepted}
    for k, o in want.items():
        if o['accepted']:
            # Known: its message (none posted for one without) in its ☑️ form, the lines it had kept
            if k in have:
                a = full.get(o['accepted'].get('id'), o['accepted'])
                body = known_issue_text(cfg, k, o, have[k]['body'].split('\n')[1:], a)
                if have[k]['body'] != body or have[k].get('accepted') != a.get('id'):
                    check()
                    try:
                        slack.edit(have[k]['ts'], body)
                        have[k].update(body=body, accepted=a.get('id'))
                    except Gone:
                        del have[k]
                    persist()
            if k in have and not have[k].get('url'):
                have[k]['url'] = slack.permalink(have[k]['ts'])
                persist()
            continue
        have.get(k, {}).pop('accepted', None)
        latest = o['latest']
        rid, kind = latest['run']['run_id'], issue_kind(latest, k)
        lines = issue_lines(months.get(month_of(latest), {}).get('details', {}).get(rid, []), k, want)
        if not lines and k in have:
            # The latest run has no line about it (its warning held: `defers_warning`): the message keeps the lines it has
            lines = have[k]['body'].split('\n')[1:]
        body = issue_text(cfg, k, o, lines, week_url(latest))
        key = f"issue:{k}:{o['first']['run']['run_id']}"
        if k in have and cfg.senders and have[k].get('kind') not in (None, kind):
            # Posted under the other kind's sender, for good: retired below, as an alert is, and posted again
            old = have.pop(k)
            unfolded.setdefault(rid, []).append({'ts': old['ts'], 'replies': max(len(slack.messages(old['ts'])) - 1, 0), 'title': k, 'lines': [], 'kind': None})
            key += f':{rid}'
            persist()
        if k in have and have[k]['body'] != body:
            check()
            try:
                slack.edit(have[k]['ts'], body)
                have[k]['body'] = body
            except Gone:
                del have[k]
                key += f':{rid}'
            persist()
        mine = unfolded.get(rid) or []
        # The run's alert about this phase, of its kind (its thread, if any, stays about it)
        while k not in have and (pick := next((a for a in mine if a.get('kind') == kind and any(line.startswith(k) for line in a['lines'])), None)):
            check()
            with suppress(Gone):
                slack.edit(pick['ts'], body, operation_of(key))
                have[k] = {'ts': pick['ts'], 'body': body, 'kind': kind}
            mine.remove(pick)
            persist()
        if k not in have:
            send(key, body, None, lambda op: slack.post(body, None, op, cfg.sender(kind)), issue=k, outcome=kind)
        if not have[k].get('url'):
            have[k]['url'] = slack.permalink(have[k]['ts'])
            persist()
    for k in [k for k in have if k not in want]:
        check()
        if len(slack.messages(have[k]['ts'])) > 1:
            # An accepted one: the run its acceptance ended at, when that's the run its phase worked again in
            ended = full.get(have[k].get('accepted'), {}).get('ended_run')
            row = next((r for r in done if r['run']['run_id'] == ended), done[-1] if done else None)
            with suppress(Gone):
                slack.edit(have[k]['ts'], resolved_issue(cfg, have[k]['body'], row, again='accepted' in have[k]))
        else:
            slack.delete(have[k]['ts'])
        del have[k]
        persist()
    for rid, held in unfolded.items():
        for a in list(held):
            check()
            if a['replies']:
                row = next((r for r in chrono if r['run']['run_id'] == rid), None)
                where = week_url(row) if row else None
                with suppress(Gone):
                    slack.edit(a['ts'], pointer(a['title'], where and f'[month thread]({where})'))
            else:
                slack.delete(a['ts'])
            held.remove(a)
            persist()
    for m in todo:
        ms, runs = months[m], by_month.get(m, [])
        prev, nxt = months.get(prior(m), {}).get('op_url'), months.get(following(m), {}).get('op_url')
        closing = now() >= month_end(m) and not any(live(r) for r in runs)
        text, card = month_op(m, prev, nxt)
        text = (op_issues(cfg, want, have, accepted) if m == newest and not closing else '') + text
        body = op_body(text, card, runs)
        # A card that didn't come this time (the route failing it) is no reason to drop the one posted
        if text != ms['op_text'] or (body != text and not ms['op_card']):
            check()
            slack.edit(ms['op_ts'], body)
            ms.update(op_text=text, op_card=body != text)
            persist()
        if (ms['prev_url'], ms['next_url']) != (prev, nxt):
            ms.update(prev_url=prev, next_url=nxt)
            persist()
        if closing:
            ms['closed'] = True
            persist()
    for m, ms in sorted(months.items()):
        nxt = months.get(following(m), {}).get('op_url')
        if ms.get('closed') and nxt and ms['next_url'] != nxt:
            text = relink_op(ms['op_text'], m, ms['prev_url'], nxt)
            check()
            slack.edit(ms['op_ts'], text)
            ms.update(op_text=text, next_url=nxt)
            persist()
    if cfg.cleanup and not state.get('folded_swept'):
        for p in slack.folded_pointers():
            if not p['replies']:
                check()
                slack.delete(p['ts'])
        state['folded_swept'] = True
        persist()
    if state.get('posted') != posted:
        state['posted'] = posted
        persist()
    return state


def finish_report(state: dict, save: Callable[[dict], None]) -> None:
    """The whole report is done, pin and canvas included: no run's alerts are left to read again (`converge_monthly`'s
    `unfolded`)."""
    if state.get('unfolded'):
        state['unfolded'] = {}
        save(state)


def pin_month(state: dict, slack: Transport, save: Callable[[dict], None]) -> None:
    """Pin the newest month's OP, unpinning what was pinned before it: the month before's OP, or at the cutover the
    status thread's head (`move_pin`)."""
    ops = [ms['op_ts'] for _, ms in sorted((state.get('months') or {}).items()) if ms.get('op_ts')]
    move_pin(state, slack, save, ops[-1] if ops else None)


def month_url(state: dict) -> str | None:
    """The newest month thread's permalink (the canvas's thread link), or None."""
    urls = [ms['op_url'] for _, ms in sorted((state.get('months') or {}).items()) if ms.get('op_url')]
    return urls[-1] if urls else None


def site_month_op(cfg: Config, token: str) -> MonthOp:
    """`POST /api/scan-runs/month-op[?store=]` as the job's grant (`token`): the OP's text, and its card's URL only when
    it is the site's signed status card (`signed_card`) and `Config.card` is on. The route's errors raise (`SiteError`):
    the report fails, never the job."""
    from .site import post_json

    path = '/api/scan-runs/month-op?' + urlencode({'store': cfg.store})

    def call(month: str, prev_url: str | None, next_url: str | None) -> tuple[str, str | None]:
        body = {'month': month, 'prev_url': prev_url, 'next_url': next_url,
                **({'color': cfg.color} if cfg.color else {}), **({'emoji': dict(cfg.emoji)} if cfg.emoji else {})}
        out = json.loads(post_json(cfg.site, token, path, body))
        url = out.get('card_url')
        return out['text'], signed_card(cfg, url, 'month-op') if cfg.card and url is not None else None

    return call


def month_preview(cfg: Config, rows: list[dict], month_op: MonthOp, accepted: Sequence[Mapping] = ()) -> str:
    """What the newest run's month would post, as a month's first report (no state: no months either side, no alerts
    read): its OP (`shown` under its sender), then each week's runs reply (`accepted`: the store's acceptances, where
    each starts and ends)."""
    if not rows:
        return 'nominal: waiting for a run'
    month = max(month_of(r) for r in rows)
    runs = sorted((r for r in rows if month_of(r) == month), key=lambda r: (r['run']['started_ts'], r['run']['run_id']))
    text, card = month_op(month, None, None)
    weeks: dict[str, list[dict]] = {}
    for r in runs:
        weeks.setdefault(week_of(r), []).append(r)
    posts = [shown(cfg.sender('runs'), with_card(cfg, text, card, runs[-1]))]
    marks = acceptance_marks(cfg, accepted, rows)
    for wk, wruns in weeks.items():
        posts.append(shown(week_sender(cfg, wk), week_text(cfg, wk, wruns, {}, marks=marks)))
    return '\n\n+++\n\n'.join(posts)


def face(sender: Mapping[str, str] | None) -> str | None:
    """A sender's icon (`icon_emoji` or `icon_url`; None: the app's)."""
    return (sender.get('icon_emoji') or sender.get('icon_url')) if sender else None


def shown(sender: Mapping[str, str] | None, body: str) -> str:
    """A post as a preview shows it: its sender (`Config.sender`: icon and name) on a line of its own, then its body."""
    if not sender:
        return body
    icon = sender.get('icon_emoji') or sender.get('icon_url')
    return f"[{f'{icon} ' if icon else ''}{sender['username']}]\n{body}"


def run(
    raw: Mapping,
    env: Mapping[str, str],
    project: str | None,
    run_id: str | None = None,
    execute: bool = False,
    adopt_check: bool = False,
    final: list[dict] | None = None,
    sink: Sink | None = None,
    dry_run: bool = False,
) -> str:
    """Render the thread (`execute` off), or converge it in Slack; with `sink`, also record each run's reply link there
    (`link_threads`; best effort: a database without the column, migration `scan-run-thread-url`, only logs). `dry_run`:
    converge against the stored state and the channel as they are, reads real, each write recorded and listed
    (`DryRun`, `dry_text`), none made and no state written; the pin, canvas and run links aren't touched."""
    from .append_runner import GcsLeaseFile, LocalLeaseFile, coordinator_lease
    from .blobstore import Store
    from .probe import http_fetch

    cfg = config(raw)
    token = (env.get('SITE_TOKEN') or '').strip()
    if not token and cfg.site_token_secret:
        from .gcp import session
        from .secrets import access, parse_binding

        _, resource = parse_binding('SITE_TOKEN=' + cfg.site_token_secret, project or '')
        token = access(resource, session())
    if not token:
        raise ValueError('nominal: need SITE_TOKEN or site_token_secret')
    store = Store(cfg.state)
    prefix = str(uuid5(NAMESPACE_URL, cfg.namespace))
    key = state_key(cfg)
    url = urlparse(cfg.state)
    lease = GcsLeaseFile(url.netloc, f"{url.path.strip('/')}/{prefix}/coordinator.lease.json".lstrip('/')) if url.scheme else LocalLeaseFile(Path(cfg.state) / prefix / 'lease.json')

    # The store's acceptances (specs/accepted-issues.md), as the last `read_rows` read them
    ledger: dict[str, list[dict]] = {'accepted': []}

    def read_rows() -> list[dict]:
        response = http_fetch(cfg.site, token)('/api/scan-runs?' + urlencode({'store': cfg.store, 'emoji': '1'}))
        if response.status != 200:
            raise ValueError(f'nominal: run ledger HTTP {response.status}')
        doc = json.loads(response.body)
        rows = ordered(doc, cfg)
        ledger['accepted'] = acceptances(doc)
        if run_id and not any(r['run']['run_id'] == run_id and r['run']['finished_ts'] is not None and r['run']['status'] != 'running' for r in rows):
            raise ValueError('nominal: authoritative terminal run record is not visible')
        return rows

    def read_card() -> str | None:
        """The status card's URL (`card_url`), or None (off, or none to post: the head goes without it)."""
        if not cfg.card:
            return None
        response = http_fetch(cfg.site, token)('/api/scan-runs/card-url?' + urlencode(card_query(cfg)))
        return card_url(cfg, response.status, response.body)

    def read_series() -> dict[str, dict | int]:
        series: dict[str, dict | int] = {}
        for _, name in cfg.stores:
            response = http_fetch(cfg.site, token)('/api/series?' + urlencode({'store': name}))
            # A store that can't be read is named as such in the head; the thread's run outcomes still post.
            series[name] = json.loads(response.body) if response.status == 200 else response.status
        return series

    if dry_run:
        if execute or adopt_check:
            raise ValueError('nominal: a dry run neither executes nor checks an adoption')
        bot = (env.get('SLACK_BOT_TOKEN') or '').strip()
        if not bot:
            raise ValueError('nominal: a dry run reads Slack: need SLACK_BOT_TOKEN')
        dry = DryRun(Slack(bot, cfg.channel))
        rows = faces(read_rows(), dry.have)
        state = store.read_json(key) if store.exists(key) else {'namespace': cfg.namespace}
        before = json.loads(json.dumps(state))
        if cfg.monthly:
            converge_monthly(cfg, rows, state, dry, lambda _: None, lambda: None, site_month_op(cfg, token), accepted=ledger['accepted'])
        else:
            converge(cfg, rows, state, dry, lambda _: None, lambda: None, stores=stores_text(cfg, read_series()), card=read_card())
        return dry_text(before, dry.writes)
    if not execute and cfg.monthly:
        return month_preview(cfg, read_rows(), site_month_op(cfg, token), ledger['accepted'])
    if not execute:
        rows = read_rows()
        live_rows = [r for r in rows if live(r)]
        rows = [r for r in rows if counted(r)]
        if not rows:
            return 'nominal: waiting for a terminal run'
        head, good, boundary = segment(cfg, rows)
        if not good:
            return 'nominal: no clean streak'
        pending_rows = good[:10]
        state = {}
        if adopt_check:
            bot = (env.get('SLACK_BOT_TOKEN') or '').strip()
            if not bot:
                raise ValueError('nominal: adoption review needs SLACK_BOT_TOKEN (read only)')
            state = store.read_json(key) if store.exists(key) else adopt(cfg, rows, Slack(bot, cfg.channel)) if cfg.adopt_parent else {}
            if state and state.get('namespace') != cfg.namespace:
                raise ValueError('nominal: state belongs to another site/store/channel')
            if state.get('pending'):
                raise RuntimeError('nominal: pending send needs reconciliation before a publish plan can be rendered')
            same = state.get('boundary') == (boundary['run']['run_id'] if boundary else None) and state.get('key', 'clean') == head
            pending_rows = missing(good, state.get('posted', {})) if same else good[:10]
        quiet = cfg.quiet and head == 'clean'
        bare = bool(state.get('head_sender')) if state.get('parent') else cfg.senders
        kind = 'clean' if head == 'clean' else 'issues' if grade(good[-1]) == 'issues' else 'failed'
        head_body = shown(cfg.sender(kind), with_card(cfg, parent(cfg, good, boundary, live_rows, stores_text(cfg, read_series()), quiet=quiet, bare=bare), read_card(), good[0]))
        if quiet:
            return '\n\n+++\n\n'.join([head_body, shown(cfg.sender('runs'), trail(cfg, good, live_rows))])
        return '\n\n+++\n\n'.join([head_body, *(shown(run_post(cfg, r)[1], run_post(cfg, r)[0]) for r in [*reversed(pending_rows), *reversed(live_rows)])])
    bot = (env.get('SLACK_BOT_TOKEN') or '').strip()
    if not bot:
        raise ValueError('nominal: need SLACK_BOT_TOKEN')
    with coordinator_lease(lease) as check:
        rows = read_rows()  # Re-read after acquiring the lease, so a waiting writer cannot publish stale state.
        slack = Slack(bot, cfg.channel)
        rows = faces(rows, slack.have)
        if cfg.pin or cfg.canvas:
            # Those need the bot in the channel (`channels:join`); joining first also lets the thread's reads (history,
            # a run's alert) work where the bot only ever posted by `chat:write.public`. Best effort: an app not yet
            # reinstalled with the scope still posts its thread; `pin_head` / `write_canvas` join again and fail there.
            try:
                slack.join()
            except RuntimeError as e:
                print(f'nominal: channel join failed ({e}); posting the thread anyway', file=sys.stderr)
        state = store.read_json(key) if store.exists(key) else adopt(cfg, rows, slack) if cfg.adopt_parent else {'namespace': cfg.namespace}
        if state.get('namespace') != cfg.namespace:
            raise ValueError('nominal: state belongs to another site/store/channel')
        def save(value: dict) -> None:
            store.write_text(key, json.dumps(value, indent=2) + '\n')
        check()
        save(state)
        series = read_series()
        if cfg.monthly:
            state = converge_monthly(cfg, rows, state, slack, save, check, site_month_op(cfg, token), accepted=ledger['accepted'])
        else:
            state = converge(cfg, rows, state, slack, save, check, stores=stores_text(cfg, series), card=read_card())
        if cfg.pin:
            check()
            (pin_month if cfg.monthly else pin_head)(state, slack, save)
        if cfg.canvas:
            check()
            thread = (month_url(state) if cfg.monthly else
                      slack.permalink(state['parent']) if state.get('parent') and not state.get('closed') else None)
            write_canvas(state, slack, canvas_text(cfg, rows, thread, series), cfg.title, save)
        if sink is not None:
            from .scan_runs import thread_url_sql

            check()
            try:
                link_threads(state, slack, lambda links: sink.execute([thread_url_sql(rid, url) for rid, url in links]), save)
            except Exception as e:  # noqa: BLE001 — the thread is posted; its links on /scans are a convenience
                print(f'nominal: thread links not recorded ({type(e).__name__}: {e})', file=sys.stderr)
        if cfg.monthly:
            check()
            finish_report(state, save)
    if final is not None:
        final.append(state)
    if cfg.monthly:
        month, ms = max((state.get('months') or {'none': {}}).items())
        return (f"nominal: month {month} thread {ms.get('op_ts', 'none')}; {len(ms.get('weeks', {}))} weekly, "
                f"{plural(len(state.get('issues') or {}), 'open issue')}")
    return f"nominal: parent {state.get('parent', 'none')}; {len(state.get('posted', {}))} run replies"


def state_key(cfg: Config) -> str:
    """The report's state's key under `Config.state`."""
    return f'{uuid5(NAMESPACE_URL, cfg.namespace)}/state.json'


def defers_warning(job: JobRun, phase: str, message: str) -> bool:
    """Whether this run's warning about `phase` (`message`, as it would post) is held: a month thread (`monthly`)
    reports the run (`defers_failures`' terms), and that phase's channel issue is open with `message` already in its
    text. The run's report then edits that message to count the run, keeping its lines (`converge_monthly`); posted
    too, the warning was a second message about the same thing until the report deleted it (cw's `bucket-check`, every
    run from 2026-12-09). An accepted issue's message (specs/accepted-issues.md) holds every warning about its phase: the
    acceptance covers the phase, and the run's report folds nothing about it into the week. A first failure, or one that
    says something new about an issue not accepted, posts."""
    if not defers_failures(job):
        return False
    cfg = config(job.profile.nominal)
    if not cfg.monthly:
        return False
    from .blobstore import Store

    store, key = Store(cfg.state), state_key(cfg)
    issue = (store.read_json(key).get('issues') or {}).get(phase) if store.exists(key) else None
    return bool(issue) and (bool(issue.get('accepted')) or message in str(issue.get('body') or ''))


def defers_failures(job: JobRun) -> bool:
    """Whether this run's `fail` alerts wait for its thread: a failure-grouping thread (`color`, `signature`), or a
    month thread (`monthly`: the run's own reply), reports this deployment's top-level runs of its kind and store, and
    nothing suppresses the report."""
    if not job.profile.nominal or not job.recording or job.dry_run or (job.env.get('DT_ALERTS') or '').strip() in ('stderr', 'off', '0'):
        return False
    cfg = config(job.profile.nominal)
    facts = job.state()
    return ((cfg.monthly or cfg.group != 'clean') and not facts.get('parent') and facts.get('kind', 'scan') == cfg.kind
            and facts.get('store', job.profile.store) == cfg.store)


def job_sink(job: JobRun) -> Sink | None:
    """The run's database, for its reply links (`run`'s `sink`); None when it can't be opened (logged): the thread
    still posts."""
    from .scan_runs import err

    try:
        return job.sink()
    except (Exception, SystemExit) as exc:  # noqa: BLE001 — a missing database must not cost the report
        err(job.redact(f'nominal: no database for thread links: {type(exc).__name__}: {exc}'))
        return None


def report_start(job: JobRun) -> None:
    """Opt-in, after `start` records the run: its ⏳ reply in the open thread, and the head's "Running now". A failure is
    logged, never the job's; the run's finish reports it whatever happened here."""
    if not job.profile.nominal or not job.recording or job.dry_run or (job.env.get('DT_ALERTS') or '').strip() in ('stderr', 'off', '0'):
        return
    from .scan_runs import err

    try:
        facts = job.state()
        cfg = config(job.profile.nominal)
        if facts.get('parent') or facts.get('kind', 'scan') != cfg.kind or facts.get('store', job.profile.store) != cfg.store:
            return
        err(run(job.profile.nominal, job.env, job.profile.project, execute=True, sink=job_sink(job)))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 — reporting must not fail (or end) the job
        err(job.redact(f'nominal start report failed: {type(exc).__name__}: {exc}'))


def report_job(job: JobRun) -> None:
    """Opt-in finalizer: failure is logged/redacted, never substituted for the scan's exit status, and alerted, so a
    report that fails run after run is seen (cw's did for three days, 2026-12-08: the channel just stopped changing). A
    run's deferred `fail` alerts post top-level unless the run is now in its thread: a reply in a failure thread, or
    (`monthly`) its line in the month thread, its channel issue opened or updated."""
    if not job.profile.nominal or not job.recording or job.dry_run or (job.env.get('DT_ALERTS') or '').strip() in ('stderr', 'off', '0'):
        return
    from .scan_runs import err

    deferred = list(job.state().get('deferred_alerts') or [])
    threaded, failure = False, None
    try:
        facts = job.state()
        cfg = config(job.profile.nominal)
        if facts.get('parent') or facts.get('kind', 'scan') != cfg.kind or facts.get('store', job.profile.store) != cfg.store:
            return
        final: list[dict] = []
        err(run(job.profile.nominal, job.env, job.profile.project, job.run_id, execute=True, final=final, sink=job_sink(job)))
        state = final[0] if final else {}
        threaded = (any(job.run_id in ms.get('details', {}) for ms in (state.get('months') or {}).values()) if cfg.monthly
                    else state.get('key', 'clean') != 'clean' and job.run_id in state.get('posted', {}))
    except (Exception, SystemExit) as exc:  # Reporting must not fail (or end) the job; its failure remains visible in the head log.
        failure = f'{type(exc).__name__}: {exc}'
        err(job.redact(f'nominal report failed: {failure}'))
    finally:
        if deferred and not threaded:
            for message in deferred:
                job.post_alert('fail', message)
        if failure:  # after the run's own failure, whose post it then joins (`push.Notice.group`)
            job.post_alert('warn', f"channel report failed: {failure}. Its issues and threads are out of date until a run's report succeeds")
