"""`digest_backlinks`: the public messages elsewhere that link to or forward the digest's replies and quota alert, found
with one search a run, and the line each adds under the message it names."""
import datetime as dt

from disky_cloud import digest_backlinks as B

CH = "C0DIGEST1"
ALERT, REPLY = "1788274800.000100", "1788341400.000200"  # 9/1 15:00Z, 9/2 09:30Z
OPS, GEN = ("C0OPS0001", "ops"), ("C0GEN0001", "general")
NAMES = {"U1": "Ana", "U2": "Bo"}


def url(channel: str, ts: str) -> str:
    return f"https://ws.example.org/archives/{channel}/p{ts.replace('.', '')}"


def match(ts: str, channel: tuple[str, str], user: str, text: str = "", attachments=(), **flags) -> dict:
    """A `search.messages` match as Slack returns one (the fields `find` reads)."""
    ch = {"id": channel[0], "name": channel[1], "is_channel": True, **flags}
    return {"ts": ts, "channel": ch, "user": user, "username": f"handle.{user.lower()}", "text": text,
            "attachments": list(attachments), "permalink": url(channel[0], ts)}


def fwd(ts: str) -> dict:
    """A forward's attachment of the digest channel's message ``ts``."""
    return {"is_share": True, "is_msg_unfurl": True, "channel_id": CH, "ts": ts, "from_url": url(CH, ts)}


def pasted(*ts: str) -> str:
    return " ".join(f"see <{url(CH, t)}?thread_ts=1788200000.000000&cid={CH}>" for t in ts)


class Search:
    """Pages of matches, the queries recorded."""

    def __init__(self, *pages: list[dict]):
        self.pages = pages
        self.calls: list[tuple[str, int]] = []

    def __call__(self, query: str, page: int) -> dict:
        self.calls.append((query, page))
        return {"matches": self.pages[page - 1], "paging": {"page": page, "pages": len(self.pages)}}


def test_find_keeps_public_links_and_forwards_of_the_thread_messages():
    """Forwards (an attachment naming the message) and pasted permalinks (`…/p<ts>` in the text) both count; a DM, a
    private channel, the digest channel itself, the bot's own messages and links to other messages don't."""
    search = Search(
        [
            match("1788458400.000300", OPS, "U1", "fyi", [fwd(ALERT)]),
            match("1788400000.000400", GEN, "U2", pasted(REPLY)),
            match("1788400001.000000", ("D0DM00001", "U0SOMEONE"), "U1", "", [fwd(ALERT)], is_channel=False, is_im=True, is_private=True),
            match("1788400002.000000", ("G0PRIV001", "secret"), "U1", pasted(ALERT), is_private=True),
            match("1788400003.000000", (CH, "usage"), "U2", pasted(REPLY)),
            match("1788400004.000000", OPS, "UBOT", pasted(REPLY)),
            match("1788400005.000000", OPS, "U1", pasted("1788000000.000000")),
        ],
        [match("1788300000.000500", GEN, "U3", pasted(ALERT, REPLY))],
    )
    got = B.find(search, CH, {ALERT, REPLY}, dt.date(2026, 8, 31), names=NAMES.get, skip_users=("UBOT",))
    general = B.Backlink("1788300000.000500", url(GEN[0], "1788300000.000500"), "general", "handle.u3")
    assert got == {
        ALERT: [general, B.Backlink("1788458400.000300", url(OPS[0], "1788458400.000300"), "ops", "Ana")],
        REPLY: [general, B.Backlink("1788400000.000400", url(GEN[0], "1788400000.000400"), "general", "Bo")],
    }
    assert search.calls == [(f"{CH} after:2026-08-31", 1), (f"{CH} after:2026-08-31", 2)]


def test_find_reads_one_page_when_that_is_all_and_nothing_without_targets():
    search = Search([match("1788458400.000300", OPS, "U1", "", [fwd(ALERT)])])
    assert (B.find(search, CH, {REPLY}, dt.date(2026, 8, 31)), search.calls) == ({}, [(f"{CH} after:2026-08-31", 1)])
    assert (B.find(search, CH, set(), dt.date(2026, 8, 31)), search.calls[1:]) == ({}, [])


def test_lines_merge_and_decorate():
    """A line is one anchor-text link led by the hook as a glyph, not an emoji (↪︎ channel · who · the day, UTC); a
    message's lines come oldest first under its body, and a backlink already stored keeps its entry."""
    ana = B.Backlink("1788458400.000300", url(OPS[0], "1788458400.000300"), "ops", "Ana")
    bo = B.Backlink("1788400000.000400", url(GEN[0], "1788400000.000400"), "general", "Bo")
    assert ana.line() == f"[\u21aa\ufe0e #ops · Ana · 9/3]({url(OPS[0], '1788458400.000300')})"
    assert B.Backlink("1788458400.000300", "https://u", "ops", "A|<b>[c]").line() == "[\u21aa\ufe0e #ops · Abc · 9/3](https://u)"
    links = B.merge([ana.to_json()], [B.Backlink(ana.ts, ana.url, "ops", "Ana Renamed"), bo])
    assert links == [bo.to_json(), ana.to_json()]
    assert B.decorate("body\n_as of 9/3 12:00Z_", links) == "\n".join(["body", "_as of 9/3 12:00Z_", bo.line(), ana.line()])
    assert (B.decorate("body", None), B.decorate("body", [])) == ("body", "body")


ANA = B.Backlink("1788458400.000300", url(OPS[0], "1788458400.000300"), "ops", "Ana")
BO = B.Backlink("1788400000.000400", url(GEN[0], "1788400000.000400"), "general", "Bo")


def test_rewire_replaces_only_the_trailing_backlink_lines():
    """A message's text as Slack stores it keeps everything but its trailing backlink lines, which are replaced; an
    earlier line in Slack's stored form (a URL's `&` as `&amp;`) is recognized as one, whether its hook is inside the
    link (with or without its selector, or as the shortcode) or the emoji before it (the lines written before 12-04)."""
    wire = "<https://cw.example.org/a?d=1&amp;c=2|02a>: 94.8% of 1P\n_as of 11/9 12:00Z_"
    assert ANA.wire() == f"<{url(OPS[0], '1788458400.000300')}|\u21aa\ufe0e #ops · Ana · 9/3>"
    assert B.rewire(wire, [ANA.to_json()]) == f"{wire}\n{ANA.wire()}"
    link = f"{url(OPS[0], '1788458400.000300')}?thread_ts=1788458400.000300&amp;cid={OPS[0]}"
    for line in [f"<{link}|\u21aa\ufe0e #ops · Ana · 9/3>", f"<{link}|\u21aa #ops · Ana · 9/3>", f"<{link}|:arrow_right_hook: #ops · Ana · 9/3>",
                 f":arrow_right_hook: <{link}|#ops · Ana · 9/3>"]:
        stored = f"{wire}\n{line}"
        assert (B.rewire(stored, [BO.to_json(), ANA.to_json()]), B.rewire(stored, [])) == (f"{wire}\n{BO.wire()}\n{ANA.wire()}", wire)


def test_desired_rewrites_a_text_message_and_skips_one_with_other_blocks():
    from types import SimpleNamespace

    from thrds.rewrite import Desired, Skip

    text = SimpleNamespace(text="body", blocks=[{"type": "rich_text", "elements": []}])
    sections = SimpleNamespace(text="body", blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": "body"}}])
    assert (B.desired(text, [ANA.to_json()]), B.desired(sections, [ANA.to_json()])) == (
        Desired(f"body\n{ANA.wire()}"), Skip("blocks beyond its text: backlinks not added"))
