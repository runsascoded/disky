"""`dt-cloud issues`: a known gap in a deployment's runs, accepted once and shown as a range (specs/accepted-issues.md).

An acceptance covers one phase of the store's runs (a step's phase, a phase family such as `list`, or `schedule`)
from `since` until it ends: on its own, when a run's phase works again (the site finds that run as `/api/scan-runs`
loads, and records it), or by hand (`issues end`). While it's open, the runs it covers that would be clean grade
`known` (☑️), and the month thread shows the gap once. Rows go straight to the deployment's D1 (`$D1_DB_ID`, as
`scan-run` writes it), the authority a deployment's session already holds; `-S` writes a local SQLite file instead.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from click import argument, group, option

from .scan_id import SCAN_ID
from .scan_runs import TRIGGER_BY_ENV, TRIGGER_BY_RE

TABLE = "accepted_issues"
#: The phase a scheduled-run gap is accepted under: no run's phase, the scans that didn't start
SCHEDULE = "schedule"
#: The table's columns, as `list` and the wire name them (`by` is an SQL keyword: `accepted_by`)
WIRE = ("id", "phase", "since", "why", "ref", "by", "created", "ended", "ended_run", "ended_by")
SELECT = (f"SELECT id, phase, since_ts AS since, why, ref, accepted_by AS by, created_ts AS created, ended_ts AS ended, ended_run, ended_by "
          f"FROM {TABLE}")
#: A phase as an acceptance names it: one line of words, `-` and spaces (`list marin-na`)
PHASE_RE = re.compile(r"[\w.:-]+(?: [\w.:-]+)*")


class Db(Protocol):
    def query(self, sql: str) -> list[dict]: ...


class D1:
    """The deployment's D1 over the HTTP API (`index_footer._d1_query`: `$D1_DB_ID`, `CLOUDFLARE_API_TOKEN` +
    `CLOUDFLARE_ACCOUNT_ID`)."""

    def __init__(self, db_id: str | None = None):
        from . import index_footer as f

        self.db_id = db_id or os.environ.get("D1_DB_ID") or f.D1_DB_ID
        if not self.db_id:
            raise SystemExit("issues: no D1 database: set $D1_DB_ID to this deployment's D1 (or pass -d / -S)")
        self.tok, self.acct = f._creds()

    def query(self, sql: str) -> list[dict]:
        from .index_footer import _d1_query

        return _d1_query(sql, self.acct, self.tok, self.db_id)


class Sqlite:
    """A local SQLite file holding the deployment's tables (as D1 does), each statement committed."""

    def __init__(self, path: str | Path):
        self.con = sqlite3.connect(str(path))
        self.con.row_factory = sqlite3.Row

    def query(self, sql: str) -> list[dict]:
        with self.con:
            return [dict(r) for r in self.con.execute(sql).fetchall()]


def db_for(d1: str | None, sqlite: str | None) -> Db:
    return Sqlite(sqlite) if sqlite else D1(d1)


def q(v: object) -> str:
    """An SQL literal: NULL, an integer, or a quoted string."""
    if v is None:
        return "NULL"
    if isinstance(v, int):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def require_table(db: Db) -> None:
    if not db.query(f"SELECT name FROM sqlite_master WHERE type = 'table' AND name = '{TABLE}'"):
        raise SystemExit(f"issues: not set up: the database has no `{TABLE}` table (apply site/migrations/accepted-issues.sql)")


def who(by: str | None) -> str:
    """`-b`, else `$DT_TRIGGER_BY`: an address or a grant's name, as a run's `trigger_by` is."""
    value = (by or os.environ.get(TRIGGER_BY_ENV) or "").strip()
    if not value:
        raise SystemExit(f"issues: who is this? pass -b, or set ${TRIGGER_BY_ENV}")
    if not TRIGGER_BY_RE.fullmatch(value):
        raise SystemExit(f"issues: -b: an address or a grant's name, not {value!r}")
    return value


def since_ts(db: Db, store: str, phase: str, since: str | None) -> int:
    """`-s` as epoch seconds: a scan id that names a run of the store (its earliest top-level run's start), else an ISO
    date or time (a date is its UTC midnight; a time without a zone is UTC). None: `schedule`'s default, the newest
    scheduled scan run's start (an end is a scheduled run after it); a step's (the start of its issue's current streak)
    is the site's to find, so the CLI asks for it."""
    if since is None:
        if phase != SCHEDULE:
            raise SystemExit(f"issues: -s: when {phase!r} started failing (an ISO date or time, or a scan id); only `{SCHEDULE}` has a default")
        rows = db.query(f"SELECT MAX(started_ts) AS t FROM scan_runs WHERE store = {q(store)} AND kind = 'scan' AND trigger = 'schedule' "
                        "AND parent IS NULL")
        if not rows or rows[0]["t"] is None:
            raise SystemExit(f"issues: no scheduled scan run in store {store!r} to date `{SCHEDULE}` from: pass -s")
        return int(rows[0]["t"])
    if SCAN_ID.fullmatch(since):
        rows = db.query(f"SELECT MIN(started_ts) AS t FROM scan_runs WHERE store = {q(store)} AND scan = {q(since)} AND parent IS NULL")
        if rows and rows[0]["t"] is not None:
            return int(rows[0]["t"])
        if "T" in since:
            raise SystemExit(f"issues: -s: no run of scan {since} in store {store!r}")
    try:
        at = datetime.fromisoformat(since)
    except ValueError:
        raise SystemExit(f"issues: -s: an ISO date or time, or a scan id, not {since!r}") from None
    return int((at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp())


def accept(
    db: Db,
    store: str,
    phase: str,
    why: str,
    by: str,
    since: int,
    ref: str | None = None,
    now: int | None = None,
) -> dict:
    """A new acceptance of `phase` in `store`, as the wire has it (`WIRE`). Refused (exit 1) while the phase has one open:
    one statement inserts only when none is, so two at once can't both land."""
    require_table(db)
    created = int(time.time()) if now is None else now
    open_ = f"store = {q(store)} AND phase = {q(phase)} AND ended_ts IS NULL"
    got = db.query(f"INSERT INTO {TABLE} (store, phase, since_ts, why, ref, accepted_by, created_ts) "
                   f"SELECT {q(store)}, {q(phase)}, {since}, {q(why)}, {q(ref)}, {q(by)}, {created} "
                   f"WHERE NOT EXISTS (SELECT 1 FROM {TABLE} WHERE {open_}) RETURNING id")
    if not got:
        held = db.query(f"SELECT id FROM {TABLE} WHERE {open_}")
        raise SystemExit(f"issues: {phase!r} is already accepted in store {store!r}" + (f" (#{held[0]['id']}: `issues end {held[0]['id']}` first)" if held else ''))
    return db.query(f"{SELECT} WHERE id = {int(got[0]['id'])}")[0]


def end(db: Db, id: int, by: str, now: int | None = None) -> dict:
    """End acceptance `id` by hand, now; refused (exit 1) when there's none, or it has ended."""
    require_table(db)
    at = int(time.time()) if now is None else now
    if not db.query(f"UPDATE {TABLE} SET ended_ts = {at}, ended_by = {q(by)} WHERE id = {id} AND ended_ts IS NULL RETURNING id"):
        rows = db.query(f"{SELECT} WHERE id = {id}")
        raise SystemExit(f"issues: no acceptance #{id}" if not rows else f"issues: #{id} has ended: {line(rows[0])}")
    return db.query(f"{SELECT} WHERE id = {id}")[0]


def listed(db: Db, store: str, every: bool = False) -> list[dict]:
    """The store's acceptances, newest first: the open ones, or `every` one."""
    require_table(db)
    return db.query(f"{SELECT} WHERE store = {q(store)}" + ("" if every else " AND ended_ts IS NULL") + " ORDER BY id DESC")


def iso(ts: int | None) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%MZ") if ts is not None else "?"


def line(a: Mapping) -> str:
    """An acceptance in a line: `#3 bucket-check since 2026-12-09 07:00Z · <why> (<ref>) · accepted by <who> <when> ·
    open` (or how it ended)."""
    ended = ("open" if a["ended"] is None else
             f"ended {iso(a['ended'])}" + (f" (run {a['ended_run']} worked)" if a["ended_run"] else "") + (f" by {a['ended_by']}" if a["ended_by"] else ""))
    return (f"#{a['id']} {a['phase']} since {iso(a['since'])} · {a['why']}" + (f" ({a['ref']})" if a["ref"] else "")
            + f" · accepted by {a['by']} {iso(a['created'])} · {ended}")


def show(rows: list[dict], as_json: bool) -> None:
    if as_json:
        print(json.dumps([{k: r[k] for k in WIRE} for r in rows], indent=2))
    else:
        for r in rows:
            print(line(r))


@group("issues")
def cli() -> None:
    """Accepted issues: a known gap in a deployment's runs, shown once as a range (specs/accepted-issues.md)."""


@cli.command("accept")
@option("-b", "--by", default=None, help=f"Who accepts it: an address or a grant's name (default ${TRIGGER_BY_ENV})")
@option("-d", "--d1", default=None, help="D1 database id (default $D1_DB_ID)")
@option("-j", "--json", "as_json", is_flag=True, help="Print the row as JSON (the wire's shape)")
@option("-K", "--store", default="primary", help="The runs' store (`scan_runs.store`; default primary)")
@option("-p", "--phase", required=True, help="The phase: a step's (`bucket-check`), a phase family (`list`), or `schedule`")
@option("-r", "--ref", default=None, help="Where it's tracked: a spec path or a URL")
@option("-s", "--since", default=None, help="When it began: an ISO date or time, or a scan id (its run's start); `schedule` defaults to the newest scheduled run's start")
@option("-S", "--sqlite", default=None, help="Use this local SQLite file instead of D1")
@option("-w", "--why", required=True, help="Why it's accepted, in a line")
def accept_cmd(by: str | None, d1: str | None, as_json: bool, store: str, phase: str, ref: str | None, since: str | None, sqlite: str | None,
               why: str) -> None:
    """Accept PHASE's issues in the store's runs from SINCE until it works again (or `issues end`). Exit 1 when the
    phase already has an open acceptance, or the database has no table for them."""
    phase, why, ref = phase.strip(), " ".join(why.split()), (ref or "").strip() or None
    if not PHASE_RE.fullmatch(phase):
        raise SystemExit(f"issues: -p: a phase name, not {phase!r}")
    if not why:
        raise SystemExit("issues: -w: why, in a line")
    if ref is not None and len(ref.split()) != 1:
        raise SystemExit(f"issues: -r: a spec path or a URL, not {ref!r}")
    db = db_for(d1, sqlite)
    require_table(db)
    show([accept(db, store, phase, why, who(by), since_ts(db, store, phase, since), ref)], as_json)


@cli.command("end")
@option("-b", "--by", default=None, help=f"Who ends it (default ${TRIGGER_BY_ENV})")
@option("-d", "--d1", default=None, help="D1 database id (default $D1_DB_ID)")
@option("-j", "--json", "as_json", is_flag=True, help="Print the row as JSON (the wire's shape)")
@option("-S", "--sqlite", default=None, help="Use this local SQLite file instead of D1")
@argument("id", type=int)
def end_cmd(by: str | None, d1: str | None, as_json: bool, sqlite: str | None, id: int) -> None:
    """End acceptance ID by hand, now: the phase's issues count again from the next run. Exit 1 when there's no such
    acceptance or it has ended."""
    show([end(db_for(d1, sqlite), id, who(by))], as_json)


@cli.command("list")
@option("-a", "--all", "every", is_flag=True, help="Every acceptance, ended ones too (default: the open ones)")
@option("-d", "--d1", default=None, help="D1 database id (default $D1_DB_ID)")
@option("-j", "--json", "as_json", is_flag=True, help="JSON: the wire's shape (`/api/scan-runs`' `accepted`)")
@option("-K", "--store", default="primary", help="The runs' store (default primary)")
@option("-S", "--sqlite", default=None, help="Use this local SQLite file instead of D1")
def list_cmd(every: bool, d1: str | None, as_json: bool, store: str, sqlite: str | None) -> None:
    """The store's acceptances, newest first, a line each (`#id phase since … · why (ref) · accepted by … · open`)."""
    show(listed(db_for(d1, sqlite), store, every), as_json)
