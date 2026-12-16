"""Backlinks on the digest's quota alert and daily replies: the messages elsewhere in the workspace that link to one or
forward it, each a line under the message's body (`decorate`), so the thread shows where it was picked up.

One search a run finds them all (`find`): Slack indexes a message by the channel id in a pasted permalink
(`…/archives/<channel>/p<ts>`) and in a forward's or unfurl's attachment (``channel_id``, ``ts``), so searching the
digest channel's id returns both kinds; each match is kept only for the thread messages it names. Search takes a user
token (`search:read`: a bot token can't search), which sees what its person sees, so only matches in public channels
are kept, never a DM or a private channel, nor one in the digest channel itself or by the bot.

A message's backlinks persist in the thread state (``backlinks``: ts → `Backlink.to_json` list), and only grow: a link
seen once stays though a later search (whose index lags) misses it. A line is the anchor-text link `Backlink.line`;
the client posts with unfurls off, so it shows no preview. An edit the converge makes anyway carries the lines under
the body it renders (`decorate`); one for the lines alone rewrites the message as Slack stores it (`desired`: its
trailing backlink lines replaced, nothing else), never a re-render, so a reply keeps the figures it was posted with."""
from __future__ import annotations

import datetime as dt
import re
import sys
from collections.abc import Callable, Collection, Iterable
from dataclasses import asdict, dataclass
from typing import Any

#: `search.messages` for a query's page: the response's ``messages`` (``matches``, ``paging``).
Search = Callable[[str, int], dict]
#: A user id's name as the workspace shows it, or None.
Names = Callable[[str], str | None]

#: Matches a search page holds (Slack's maximum), and the pages read at most.
PAGE = 100
PAGES = 5
#: The lead of each backlink line's link text: ↪ with the text-presentation selector (U+FE0E), a font glyph in link colour
#: (as `digest.LINK_ARROW`); a bare ↪ Slack turns into the boxed `:arrow_right_hook:` emoji, which a link can't wrap.
HOOK = "\u21aa\ufe0e"
#: A line's lead before it moved inside the link (`:arrow_right_hook: <url|…>`): still a backlink line to `rewire`.
EMOJI_LEAD = ":arrow_right_hook:"


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


@dataclass(frozen=True)
class Backlink:
    """A message linking to (or forwarding) a thread message: its ``ts``, permalink (``url``), channel name and author."""
    ts: str
    url: str
    channel: str
    who: str

    def line(self) -> str:
        """`[↪︎ #channel · who · M/D](url)` (the day it was posted, UTC), as the digest's markdown: one link."""
        d = dt.datetime.fromtimestamp(float(self.ts), dt.timezone.utc)
        label = " · ".join(_label(s) for s in (f"#{self.channel}", self.who, f"{d.month}/{d.day}"))
        return f"[{HOOK} {label}]({self.url})"

    def wire(self) -> str:
        """`line` in Slack's wire form: `<url|↪︎ #channel · who · M/D>`."""
        from thrds.mrkdwn import to_slack

        return to_slack(self.line())

    def to_json(self) -> dict[str, str]:
        return asdict(self)

    @staticmethod
    def from_json(d: dict) -> Backlink:
        return Backlink(ts=d["ts"], url=d["url"], channel=d["channel"], who=d["who"])


def _label(s: str) -> str:
    """``s`` safe inside a markdown link's text (no brackets) and Slack's `<url|text>` (no `|`, `<`, `>`)."""
    return re.sub(r"[\[\]|<>]", "", s).strip()


def refs(match: dict, channel_id: str) -> set[str]:
    """The ``channel_id`` messages a search match names: its forwards' and unfurls' attachments, and the permalinks in
    its text (`/archives/<channel>/p<ts>`, the ts without its dot)."""
    out = {a["ts"] for a in match.get("attachments") or () if a.get("channel_id") == channel_id and a.get("ts")}
    out.update(f"{a}.{b}" for a, b in re.findall(rf"/archives/{re.escape(channel_id)}/p(\d{{10}})(\d{{6}})", match.get("text") or ""))
    return out


def public_elsewhere(match: dict, channel_id: str) -> bool:
    """Whether a match is in a public channel other than ``channel_id``: not a DM, group DM or private channel (shared
    or not), whatever the searching token can see."""
    ch = match.get("channel") or {}
    return bool(ch.get("is_channel")) and not ch.get("is_private") and ch.get("id") != channel_id


def find(search: Search, channel_id: str, targets: Collection[str], after: dt.date, *, names: Names | None = None,
         skip_users: Collection[str] = (), pages: int = PAGES) -> dict[str, list[Backlink]]:
    """Each of ``targets`` (``channel_id`` message ts) that public messages elsewhere link to or forward, with those
    messages (`Backlink`, oldest first), from one search for the channel's id posted after ``after`` (newest first,
    up to ``pages`` pages). ``names`` names an author (else the match's ``username``); ``skip_users``' messages (the
    bot's own) are left out."""
    want = set(targets)
    out: dict[str, dict[str, Backlink]] = {}
    if not want:
        return {}
    query = f"{channel_id} after:{after:%Y-%m-%d}"
    for page in range(1, pages + 1):
        res = search(query, page)
        for m in res.get("matches") or ():
            hit = refs(m, channel_id) & want
            if not hit or not public_elsewhere(m, channel_id) or m.get("user") in skip_users:
                continue
            who = (names(m["user"]) if names and m.get("user") else None) or m.get("username") or m.get("user") or "someone"
            b = Backlink(ts=m["ts"], url=m["permalink"], channel=m["channel"]["name"], who=who)
            for t in hit:
                out.setdefault(t, {})[b.ts] = b
        if page >= int((res.get("paging") or {}).get("pages") or 1):
            break
    return {t: sorted(bs.values(), key=lambda b: float(b.ts)) for t, bs in out.items()}


def merge(have: Iterable[dict], found: Iterable[Backlink]) -> list[dict]:
    """A message's stored backlinks (``have``, `Backlink.to_json`) with ``found`` added, one per linking message, oldest
    first."""
    by = {d["ts"]: d for d in have}
    for b in found:
        by.setdefault(b.ts, b.to_json())
    return sorted(by.values(), key=lambda d: float(d["ts"]))


def decorate(body: str, links: Iterable[dict] | None) -> str:
    """``body`` with a line per stored backlink (`Backlink.line`) under it; ``body`` itself when there are none."""
    lines = [Backlink.from_json(d).line() for d in links or ()]
    return "\n".join([body, *lines]) if lines else body


#: A backlink line as Slack stores it (`Backlink.wire`; Slack escapes a URL's `&` as `&amp;`): the hook inside the link
#: (its selector optional, or as the shortcode), or the emoji before it (`EMOJI_LEAD`), so a rewrite replaces those too.
WIRE_LINE = re.compile(rf"<[^|>]+\|(?:\u21aa\ufe0e?|{re.escape(EMOJI_LEAD)}) [^>]*>|{re.escape(EMOJI_LEAD)} <[^|>]+\|[^>]*>")


def rewire(wire: str, links: Iterable[dict]) -> str:
    """``wire`` (a message's text as Slack stores it) with its trailing backlink lines (`WIRE_LINE`) replaced by a line per
    one of ``links``."""
    lines = wire.split("\n")
    while lines and WIRE_LINE.fullmatch(lines[-1]):
        lines.pop()
    return "\n".join([*lines, *(Backlink.from_json(d).wire() for d in links)])


def desired(found: Any, links: Iterable[dict]) -> Any:
    """A thrds rewrite ``Desired`` for a thread message as read from Slack (``found``: `thrds.rewrite.Found`): its text
    `rewire`d, its sender unset (so it keeps its own). A message with blocks beyond Slack's own rendering of its text
    (`rich_text`) is skipped: the digest's replies and alerts are text."""
    from thrds.rewrite import Desired, Skip

    if any(b.get("type") != "rich_text" for b in found.blocks or ()):
        return Skip("blocks beyond its text: backlinks not added")
    return Desired(rewire(found.text, links))


def searcher(token: str, page_size: int = PAGE) -> Search:
    """`search.messages` under ``token`` (a user token with `search:read`), newest first."""
    from thrds.slack import SlackClient

    c = SlackClient(token, "")

    def search(query: str, page: int) -> dict:
        r = c._request("search.messages", {"query": query, "count": page_size, "page": page, "sort": "timestamp", "sort_dir": "desc"},
                       method="GET")
        return r.get("messages") or {}
    return search


def namer(client: Any) -> Names:
    """A user's display name (else real name, else handle) through ``client``'s ``users.info`` (`users:read`), cached; None
    when the lookup fails, so the search's handle stands in."""
    cache: dict[str, str | None] = {}

    def name(uid: str) -> str | None:
        if uid not in cache:
            try:
                u = client._request("users.info", {"user": uid}, method="GET")["user"]
            except Exception as e:  # noqa: BLE001 — a name is cosmetic: the handle stands in
                _err(f"digest: WARN users.info {uid}: {type(e).__name__}: {e}")
                cache[uid] = None
            else:
                p = u.get("profile") or {}
                cache[uid] = p.get("display_name") or p.get("real_name") or u.get("real_name") or u.get("name")
        return cache[uid]
    return name


@dataclass(frozen=True)
class Finder:
    """What a converge needs to look backlinks up: the ``search``, author ``names``, and the users to leave out (the
    bot)."""
    search: Search
    names: Names | None = None
    skip_users: tuple[str, ...] = ()

    def find(self, channel_id: str, targets: Collection[str], after: dt.date) -> dict[str, list[Backlink]]:
        return find(self.search, channel_id, targets, after, names=self.names, skip_users=self.skip_users)
