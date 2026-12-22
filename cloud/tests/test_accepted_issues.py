"""`dt-cloud issues` (specs/accepted-issues.md): accept a known gap, end it, list them, over a SQLite stand-in for D1."""
import json
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from dt_cloud import accepted_issues as AI
from dt_cloud.scan_runs import SqliteSink

#: The contract's table (specs/accepted-issues.md), until `site/schema.sql` carries it (recipe `accepted-issues`)
DDL = """
CREATE TABLE IF NOT EXISTS accepted_issues (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  store TEXT NOT NULL,
  phase TEXT NOT NULL,
  since_ts INTEGER NOT NULL,
  why TEXT NOT NULL,
  ref TEXT,
  accepted_by TEXT NOT NULL,
  created_ts INTEGER NOT NULL,
  ended_ts INTEGER,
  ended_run TEXT,
  ended_by TEXT
);
CREATE INDEX IF NOT EXISTS accepted_issues_store ON accepted_issues (store, phase);
"""


def ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp())


NOW = ts('2026-12-21T18:00')


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A D1 stand-in: the scan-run tables (from `site/schema.sql`) with cw-like runs, and the acceptances' table."""
    path = tmp_path / 'd1.sqlite'
    sink = SqliteSink(path)
    sink.con.executescript(DDL)
    runs = [('r1', 'primary', '2026-12-08T0700', None, 'schedule', '2026-12-08T07:00'),
            ('r2', 'primary', '2026-12-09T0700', None, 'schedule', '2026-12-09T07:02'),
            ('r2b', 'primary', '2026-12-09T0700', 'r2', None, '2026-12-09T06:00'),
            ('r3', 'primary', '2026-12-09T1322', None, 'manual', '2026-12-09T13:22'),
            ('m1', 'meta', '2026-12-10T0700', None, 'schedule', '2026-12-10T07:00')]
    with sink.con:
        for run_id, store, scan, parent, trigger, started in runs:
            sink.con.execute("INSERT INTO scan_runs (run_id, store, scan, kind, parent, status, started_ts, source, updated_ts, trigger) "
                             "VALUES (?, ?, ?, 'scan', ?, 'succeeded', ?, 'job', 0, ?)", (run_id, store, scan, parent, ts(started), trigger))
    monkeypatch.setattr(AI.time, 'time', lambda: NOW)
    monkeypatch.delenv('DT_TRIGGER_BY', raising=False)
    return str(path)


def cli(*args, env=None):
    return CliRunner().invoke(AI.cli, list(args), env=env)


LINE1 = ('#1 bucket-check since 2026-12-09 07:02Z · CAIOS refuses ListBuckets (specs/accepted-issues.md) · accepted by ryan@example.com '
         '2026-12-21 18:00Z · open')


def test_accept_list_and_end(db):
    """A scan id dates the acceptance from its run's start; a second open one of the phase is refused; `end` closes it,
    once; `list` shows the open ones (`-a` every one), newest first, `-j` as the wire has them."""
    got = cli('accept', '-S', db, '-p', 'bucket-check', '-w', ' CAIOS  refuses\nListBuckets ', '-s', '2026-12-09T0700', '-r', 'specs/accepted-issues.md',
              '-b', 'ryan@example.com')
    assert (got.exit_code, got.output) == (0, LINE1 + '\n')
    again = cli('accept', '-S', db, '-p', 'bucket-check', '-w', 'again', '-s', '2026-12-10', '-b', 'ryan@example.com')
    assert (again.exit_code, again.output) == (1, "issues: 'bucket-check' is already accepted in store 'primary' (#1: `issues end 1` first)\n")
    got = cli('accept', '-S', db, '-p', 'list marin-na', '-w', 'bucket retired', '-s', '2026-12-10T09:30:00+02:00', '-r',
              'https://git.example.com/disky/issues/7', env={'DT_TRIGGER_BY': 'cw-ops'})
    two = ('#2 list marin-na since 2026-12-10 07:30Z · bucket retired (https://git.example.com/disky/issues/7) · accepted by cw-ops '
           '2026-12-21 18:00Z · open')
    assert (got.exit_code, got.output) == (0, two + '\n')
    assert cli('list', '-S', db).output.split('\n') == [two, LINE1, '']
    ended = cli('end', '-S', db, '2', '-b', 'ops@example.com')
    two_ended = two.replace(' · open', ' · ended 2026-12-21 18:00Z by ops@example.com')
    assert (ended.exit_code, ended.output) == (0, two_ended + '\n')
    assert [(r.exit_code, r.output) for r in (cli('end', '-S', db, '2', '-b', 'ops@example.com'), cli('end', '-S', db, '9', '-b', 'x'))] == [
        (1, f'issues: #2 has ended: {two_ended}\n'), (1, 'issues: no acceptance #9\n')]
    assert cli('list', '-S', db).output.split('\n') == [LINE1, '']
    assert cli('list', '-S', db, '-a').output.split('\n') == [two_ended, LINE1, '']
    assert json.loads(cli('list', '-S', db, '-a', '-j').output) == [
        {'id': 2, 'phase': 'list marin-na', 'since': ts('2026-12-10T07:30'), 'why': 'bucket retired', 'ref': 'https://git.example.com/disky/issues/7',
         'by': 'cw-ops', 'created': NOW, 'ended': NOW, 'ended_run': None, 'ended_by': 'ops@example.com'},
        {'id': 1, 'phase': 'bucket-check', 'since': ts('2026-12-09T07:02'), 'why': 'CAIOS refuses ListBuckets', 'ref': 'specs/accepted-issues.md',
         'by': 'ryan@example.com', 'created': NOW, 'ended': None, 'ended_run': None, 'ended_by': None},
    ]
    # an ended acceptance frees its phase; another store's are its own
    assert cli('accept', '-S', db, '-p', 'list marin-na', '-w', 'again', '-s', '2026-12-20', '-b', 'x').exit_code == 0
    assert cli('list', '-S', db, '-K', 'meta').output == ''


@pytest.mark.parametrize('args, env, code, output', [
    # `schedule` dates from the newest scheduled top-level scan run of the store
    (['-p', 'schedule', '-w', 'cron paused', '-b', 'ryan@example.com'], None, 0,
     '#1 schedule since 2026-12-09 07:02Z · cron paused · accepted by ryan@example.com 2026-12-21 18:00Z · open\n'),
    (['-p', 'schedule', '-w', 'cron paused', '-b', 'r', '-K', 'other'], None, 1,
     "issues: no scheduled scan run in store 'other' to date `schedule` from: pass -s\n"),
    # a step's since is the site's to find: the CLI asks for it
    (['-p', 'lifecycle', '-w', 'w', '-b', 'r'], None, 1,
     "issues: -s: when 'lifecycle' started failing (an ISO date or time, or a scan id); only `schedule` has a default\n"),
    # a date-only id that names no run is a date; a timed one must name a run
    (['-p', 'lifecycle', '-w', 'w', '-b', 'r', '-s', '2026-12-09'], None, 0,
     '#1 lifecycle since 2026-12-09 00:00Z · w · accepted by r 2026-12-21 18:00Z · open\n'),
    (['-p', 'lifecycle', '-w', 'w', '-b', 'r', '-s', '2026-12-09T0800'], None, 1, "issues: -s: no run of scan 2026-12-09T0800 in store 'primary'\n"),
    (['-p', 'lifecycle', '-w', 'w', '-b', 'r', '-s', 'last week'], None, 1, "issues: -s: an ISO date or time, or a scan id, not 'last week'\n"),
    (['-p', 'lifecycle', '-w', 'w', '-s', '2026-12-09'], None, 1, 'issues: who is this? pass -b, or set $DT_TRIGGER_BY\n'),
    (['-p', 'lifecycle', '-w', 'w', '-s', '2026-12-09'], {'DT_TRIGGER_BY': '<@U1>'}, 1, "issues: -b: an address or a grant's name, not '<@U1>'\n"),
    (['-p', 'life\ncycle', '-w', 'w', '-b', 'r', '-s', '2026-12-09'], None, 1, "issues: -p: a phase name, not 'life\\ncycle'\n"),
    (['-p', 'lifecycle', '-w', ' ', '-b', 'r', '-s', '2026-12-09'], None, 1, 'issues: -w: why, in a line\n'),
    (['-p', 'lifecycle', '-w', 'w', '-b', 'r', '-s', '2026-12-09', '-r', 'a b'], None, 1, "issues: -r: a spec path or a URL, not 'a b'\n"),
])
def test_accept_dates_and_checks(db, args, env, code, output):
    got = cli('accept', '-S', db, *args, env=env)
    assert (got.exit_code, got.output) == (code, output)


def test_a_database_without_the_table_is_not_set_up(tmp_path):
    path = tmp_path / 'd1.sqlite'
    SqliteSink(path)
    expected = (1, 'issues: not set up: the database has no `accepted_issues` table (apply site/migrations/accepted-issues.sql)\n')
    for args in (['accept', '-p', 'schedule', '-w', 'w', '-b', 'r', '-s', '2026-12-09'], ['end', '1', '-b', 'r'], ['list']):
        got = cli(args[0], '-S', str(path), *args[1:])
        assert (got.exit_code, got.output) == expected
