"""Exact nominal-thread copy, authoritative outcomes, adoption and interrupted/concurrent writer behavior."""
import json
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from disky_cloud import nominal as N
from disky_cloud.append_runner import Busy, LocalLeaseFile, coordinator_lease

T0 = int(datetime(2026, 11, 1, 8, tzinfo=timezone.utc).timestamp())
#: `clean` grouping with a reply per run, each post the app's: most tests below pin its copy; `color` (the default) is
#: tested with `replace(CFG, group='color')`, quiet clean threads (the default) with `QUIET`, and every default (status
#: as the sender too) with `SENT`.
CFG = N.Config(state='unused', site='https://site.test', channel='C123', title='Test scans', group='clean', quiet=False, senders=False)


def row(i, status='succeeded', issues=None, **fields):
    run = dict(run_id=f'r{i}', scan=f'2026-11-{i + 1:02d}T0800', store='primary', kind='scan', parent=None,
               status=status, started_ts=T0 + 86400 * i, finished_ts=T0 + 86400 * i + 60, trigger='schedule')
    run.update(fields)
    return dict(run=run, phase_issues=[] if issues is None else issues, secs=60)


def history(n):
    return [*(row(i) for i in range(n, 0, -1)), row(0, 'failed')]


def sections(body):
    """`body`'s `section` blocks' texts, as `Slack.post_sections` splits a message (`section_texts`)."""
    return N.section_texts(body)


class Slack:
    #: The workspace's custom emoji (`Transport.have`): unknown, so every starter's own emoji is kept
    have = None

    def __init__(self):
        self.messages_by_id = {}
        self.calls = []
        self.timeout = False
        self.deleted = 0
        self.senders = {}

    def owns(self, message):
        return message.get('bot_id') == 'B1'

    def messages(self, parent):
        """As Slack's: none for a thread whose head is gone."""
        return [m for m in self.messages_by_id.values() if m['ts'] == parent or m['parent'] == parent] if parent in self.messages_by_id else []

    def find(self, operation, parent, since):
        return next((m['ts'] for m in self.messages_by_id.values() if m['operation'] == operation and m['parent'] == parent), None)

    def post(self, body, parent, operation, sender=None):
        ts = f'{len(self.messages_by_id) + self.deleted + 1}.0'
        self.messages_by_id[ts] = dict(ts=ts, parent=parent, operation=operation, text=body, bot_id='B1', sender=sender)
        self.senders[ts] = sender
        self.calls.append(('post', ts, parent, body))
        if self.timeout:
            self.timeout = False
            raise TimeoutError('response lost after Slack accepted the post')
        return ts

    def post_sections(self, body, parent, operation, sender=None, broadcast=False):
        """As Slack's: one message of `section` blocks (thrds' `section_blocks`' texts kept on it, as `sections`), and
        `broadcast` (`reply_broadcast`)."""
        try:
            return self.post(body, parent, operation, sender)
        finally:  # a lost response (`timeout`) still leaves the message as posted
            self.messages_by_id[next(reversed(self.messages_by_id))].update(sections=sections(body), broadcast=broadcast)

    def edit(self, ts, body, operation=None):
        """As Slack's: an edit of a deleted message raises; one with an `operation` makes the message the report's own
        (its metadata), no longer a run's alert."""
        if ts not in self.messages_by_id:
            raise N.Gone('Slack API error: message_not_found')
        self.calls.append(('edit', ts, body))
        self.messages_by_id[ts]['text'] = body
        if operation:
            self.messages_by_id[ts].update(operation=operation, metadata={})

    def edit_sections(self, ts, body):
        self.edit(ts, body)
        self.messages_by_id[ts]['sections'] = sections(body)

    def delete(self, ts):
        """As Slack's: a message already gone is not an error."""
        self.calls.append(('delete', ts, None))
        if self.messages_by_id.pop(ts, None):
            self.deleted += 1

    alerts = {}

    def alert(self, link, since):
        return self.alerts.get(link)

    def top_alert(self, link, text, metadata=None, replies=0):
        """A run's top-level alert in the channel, as its steps post it (`alerts` finds it by the run's link), with
        `replies` in its thread."""
        ts = f'{len(self.messages_by_id) + self.deleted + 1}.0'
        self.messages_by_id[ts] = dict(ts=ts, parent=None, operation=None, text=text, bot_id='B1', link=link, metadata=metadata or {},
                                       replies=replies)
        return ts

    def alert_messages(self, link, since):
        """As Slack's: top-level messages linking `link`, but none of the threads' own (their `operation` metadata)."""
        return [{'ts': m['ts'], 'text': m['text'], 'metadata': m.get('metadata', {}), 'replies': m['replies']}
                for m in self.messages_by_id.values() if m['parent'] is None and link in m['text'] and m['operation'] is None]

    def permalink(self, ts):
        return f'https://slack.test/p{ts}'

    def folded_pointers(self):
        """As Slack's: our top-level `↪` pointers, oldest first."""
        return [{'ts': m['ts'], 'replies': m.get('replies', 0)} for m in sorted(self.messages_by_id.values(), key=lambda m: float(m['ts']))
                if m['parent'] is None and N.is_folded(m['text'])]


def step_alert(title, *lines, priority=0, sender=None):
    """A step alert's metadata as `push.slack` keeps it (`push.Notice.group`): each line `(message, its task logs' URL)`."""
    return {'event_type': 'disky_alert', 'event_payload': {
        'group': 'run', 'title': title, 'priority': priority, 'links': [],
        'lines': [{'message': message, 'url': url, 'url_title': 'task logs'} for message, url in lines], **({'sender': sender} if sender else {})}}


class Writer:
    def __init__(self, cfg=CFG):
        self.cfg, self.slack = cfg, Slack()
        self.saved = {'namespace': cfg.namespace}

    def save(self, value):
        self.saved = deepcopy(value)

    def run(self, rows):
        return N.converge(self.cfg, rows, deepcopy(self.saved), self.slack, self.save, lambda: None, now=lambda: 1000)


def test_durations_take_hours_and_minutes_from_an_hour():
    # a half minute rounds up (3630 s = 60.5 min), as pages-kit's `took`
    assert [N.hm(s) for s in (0, 24, 562, 3599, 3600, 3629, 3630, 7366, 38461)] == [
        "0m 00s", "0m 24s", "9m 22s", "59m 59s", "1h 0m", "1h 0m", "1h 1m", "2h 3m", "10h 41m"]


def test_copy_states_boundary_trigger_mix_and_exact_run_links():
    rows = [row(2, trigger='manual'), row(1), row(0, 'failed')]
    good, boundary = N.streak(rows)
    assert N.parent(CFG, good, boundary) == (
        '✅ **Test scans: 2 consecutive clean runs**\n\n'
        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0).\n\n'
        'Latest completed: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s.\n\n'
        'Latest 2 runs: 1 scheduled / 1 manual. Each reply links its scan record. [All scans](https://site.test/scans).'
    )
    assert [N.reply(CFG, r) for r in reversed(good)] == [
        '✅ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) · 1m 00s',
        '✅ :bust_in_silhouette: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s',
    ]
    manual = row(5, trigger='manual')
    assert N.reply(CFG, {**manual, 'run': {**manual['run'], 'trigger_by': 'ada@example.org'}}) == (
        '✅ :bust_in_silhouette: [11/06 08:00Z](https://site.test/scans/r5) · 1m 00s · ada@example.org'
    )
    assert N.reply(CFG, {**manual, 'run': {**manual['run'], 'trigger_by': '<!channel>'}}) == (
        '✅ :bust_in_silhouette: [11/06 08:00Z](https://site.test/scans/r5) · 1m 00s'
    )
    assert N.reply(CFG, {**manual, 'run': {**manual['run'], 'trigger_by': 'ada@example.org', 'trigger_emoji': ':ada:'}}) == (
        '✅ :ada: [11/06 08:00Z](https://site.test/scans/r5) · 1m 00s'
    )
    assert N.reply(CFG, {**manual, 'run': {**manual['run'], 'trigger_by': 'ada@example.org', 'trigger_emoji': '<!channel>'}}) == (
        '✅ :bust_in_silhouette: [11/06 08:00Z](https://site.test/scans/r5) · 1m 00s · ada@example.org'
    )
    sched = row(6)
    assert N.reply(CFG, {**sched, 'run': {**sched['run'], 'trigger_by': 'ada@example.org'}}) == (
        '✅ :alarm_clock: [11/07 08:00Z](https://site.test/scans/r6) · 1m 00s'
    )
    assert N.reply(CFG, {**row(3, trigger=None), 'secs': None}) == (
        '✅ :grey_question: [11/04 08:00Z](https://site.test/scans/r3) · duration unknown'
    )


def test_initial_bootstrap_is_ten_then_catches_up_all_unreported_runs_once():
    w = Writer()
    w.run(history(12))
    assert list(w.saved['posted']) == [f'r{i}' for i in range(3, 13)]
    w.slack.calls.clear()
    w.run(history(15))
    assert [(c[0], c[1]) for c in w.slack.calls] == [('post', '12.0'), ('post', '13.0'), ('post', '14.0'), ('edit', '1.0')]
    assert list(w.saved['posted']) == [f'r{i}' for i in range(6, 16)]
    w.slack.calls.clear()
    w.run(history(15))
    assert w.slack.calls == []


@pytest.mark.parametrize('during', ['parent', 'reply'])
def test_lost_response_recovers_owned_metadata_without_a_second_post(during):
    w = Writer()
    if during == 'reply':
        w.run(history(1))
    w.slack.timeout = True
    with pytest.raises(TimeoutError, match='response lost after Slack accepted the post'):
        w.run(history(2))
    w.run(history(2))
    assert [(c[0], c[1]) for c in w.slack.calls] == (
        [('post', '1.0'), ('post', '2.0'), ('post', '3.0')] if during == 'parent' else
        [('post', '1.0'), ('post', '2.0'), ('post', '3.0'), ('edit', '1.0')]
    )
    assert w.saved['posted'] == {'r1': '2.0', 'r2': '3.0'}
    assert w.saved.get('pending') is None


@pytest.mark.parametrize('during', ['parent', 'reply'])
def test_delayed_slack_history_retains_ambiguous_send_without_posting_again(during):
    w = Writer()
    if during == 'reply':
        w.run(history(1))
    w.slack.timeout = True
    with pytest.raises(TimeoutError, match='response lost after Slack accepted the post'):
        w.run(history(2))
    before = deepcopy(w.slack.calls)
    original_find = w.slack.find
    w.slack.find = lambda *args: None
    with pytest.raises(RuntimeError, match='send remains ambiguous'):
        w.run(history(2))
    assert w.slack.calls == before
    assert w.saved['pending']['key'] == ('parent' if during == 'parent' else 'r2')
    assert w.saved['operator_required'] == w.saved['pending']['operation']
    w.slack.find = original_find
    w.run(history(2))
    assert [(c[0], c[1]) for c in w.slack.calls] == (
        [('post', '1.0'), ('post', '2.0'), ('post', '3.0')] if during == 'parent' else
        [('post', '1.0'), ('post', '2.0'), ('post', '3.0'), ('edit', '1.0')]
    )
    assert w.saved.get('operator_required') is None
    assert w.saved['posted'] == {'r1': '2.0', 'r2': '3.0'}


def test_adopt_existing_parent_and_replies_preserves_foreign_reply():
    from dataclasses import replace

    w = Writer()
    w.run(history(2))
    w.slack.messages_by_id['foreign'] = dict(ts='foreign', parent='1.0', text=N.reply(CFG, row(3)), bot_id='OTHER', operation='foreign')
    cfg = replace(CFG, adopt_parent='1.0')
    w.saved = N.adopt(cfg, history(4), w.slack)
    w.slack.calls.clear()
    w.run(history(4))
    assert [(c[0], c[1]) for c in w.slack.calls] == [('post', '5.0'), ('post', '6.0'), ('edit', '1.0')]
    assert w.saved['parent'] == '1.0'
    assert w.slack.messages_by_id['foreign'] == dict(ts='foreign', parent='1.0', text=N.reply(CFG, row(3)), bot_id='OTHER', operation='foreign')


@pytest.mark.parametrize('bad', [
    row(3, 'failed'), row(3, 'nop'), row(3, 'unknown'),
    row(3, issues=[{'phase': 'probe', 'outcome': 'failed', 'recovery': None}]),
    row(3, issues=[{'phase': 'static-names', 'outcome': 'skipped', 'recovery': {'run_id': 'later'}}]),
])
def test_every_nonclean_boundary_closes_once_then_recovery_gets_new_parent(bad):
    w = Writer()
    w.run(history(2))
    w.slack.calls.clear()
    w.run([bad, *history(2)])
    assert [(c[0], c[1]) for c in w.slack.calls] == [('edit', '1.0')]
    assert w.saved['closed'] is True
    w.slack.calls.clear()
    w.run([bad, *history(2)])
    assert w.slack.calls == []
    w.run([row(4), bad, *history(2)])
    assert [(c[0], c[1]) for c in w.slack.calls] == [('post', '4.0'), ('edit', '1.0'), ('post', '5.0')]
    assert w.saved['parent'] == '4.0'
    assert w.saved['posted'] == {'r4': '5.0'}


def test_running_or_unfinalized_head_does_not_announce_success():
    for unfinished in [row(3, 'running', finished_ts=None), row(3, finished_ts=None)]:
        w = Writer()
        w.run(history(2))
        w.slack.calls.clear()
        w.run([unfinished, *history(2)])
        assert bodies(w.slack) == [
            ('post', '4.0', '⏳ :alarm_clock: [11/04 08:00Z](https://site.test/scans/r3) · running'),
            ('edit', '1.0', RUNNING_PARENT),
        ]
        assert (w.saved['posted'], w.saved['running']) == ({'r1': '2.0', 'r2': '3.0'}, {'r3': {'ts': '4.0', 'parent': '1.0'}})


#: history(2)'s thread head while r3 runs
RUNNING_PARENT = (
    '✅ **Test scans: 2 consecutive clean runs**\n\n'
    'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0).\n\n'
    'Latest completed: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s.\n\n'
    'Running now: [11/04 08:00Z](https://site.test/scans/r3).\n\n'
    'Latest 2 runs: 2 scheduled / 0 manual. Each reply links its scan record. [All scans](https://site.test/scans).'
)
ADA = dict(trigger='manual', trigger_by='ada@example.org', trigger_emoji=':ada:')


def running_writer(cfg=CFG):
    """history(2)'s thread, with r3 (Ada's) running: its ⏳ reply 4.0, the head 1.0 naming it."""
    w = Writer(cfg)
    w.run(history(2))
    w.run([row(3, 'running', finished_ts=None, **ADA), *history(2)])
    assert w.slack.calls[-2:] == [
        ('post', '4.0', '1.0', '⏳ :ada: [11/04 08:00Z](https://site.test/scans/r3) · running'),
        ('edit', '1.0', RUNNING_PARENT),
    ]
    w.slack.calls.clear()
    w.run([row(3, 'running', finished_ts=None, **ADA), *history(2)])
    assert w.slack.calls == []
    return w


def test_a_running_reply_becomes_its_runs_reply_in_place():
    w = running_writer()
    w.run([row(3, **ADA), *history(2)])
    assert bodies(w.slack) == [
        ('edit', '4.0', '✅ :ada: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s'),
        ('edit', '1.0', '✅ **Test scans: 3 consecutive clean runs**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0).\n\n'
                        'Latest completed: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s.\n\n'
                        'Latest 3 runs: 2 scheduled / 1 manual. Each reply links its scan record. [All scans](https://site.test/scans).'),
    ]
    assert (w.saved['posted'], 'running' in w.saved) == ({'r1': '2.0', 'r2': '3.0', 'r3': '4.0'}, False)


@pytest.mark.parametrize('alert, suffix', [('99.0', ' · [alert](https://slack.test/p99.0)'), (None, '')])
def test_a_clean_threads_running_reply_that_fails_closes_it_and_links_the_alert(alert, suffix):
    w = running_writer()
    w.slack.alerts = {'https://site.test/scans/r3': alert} if alert else {}
    w.run([row(3, 'failed', failed_phase='index', error='boom', **ADA), *history(2)])
    assert bodies(w.slack) == [
        ('edit', '1.0', '✅ **Test scans: 2 consecutive clean runs (ended)**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
                        'Ended by [11/04 08:00Z](https://site.test/scans/r3): failed. [All scans](https://site.test/scans).'),
        ('edit', '4.0', '❌ :ada: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s · failed in index: boom' + suffix),
    ]
    assert (w.saved['closed'], 'running' in w.saved) == (True, False)


def test_a_running_reply_whose_run_opens_a_failure_thread_links_it():
    from dataclasses import replace

    w = running_writer(replace(CFG, group='color'))
    w.run([row(3, 'failed', failed_phase='index', error='boom', **ADA), *history(2)])
    failed = '❌ :ada: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s · failed in index: boom'
    assert [(c[0], c[1]) for c in w.slack.calls] == [('edit', '1.0'), ('post', '5.0'), ('edit', '1.0'), ('post', '6.0'), ('edit', '4.0')]
    assert bodies(w.slack)[3:] == [('post', '6.0', failed), ('edit', '4.0', failed + ' · [thread](https://slack.test/p5.0)')]
    assert (w.saved['parent'], w.saved['posted'], 'running' in w.saved) == ('5.0', {'r3': '6.0'}, False)


def test_lost_history_boundary_does_not_announce_a_false_recovery_or_reset():
    w = Writer()
    w.run(history(2))
    w.slack.calls.clear()
    with pytest.raises(ValueError, match='history no longer covers the recorded streak boundary'):
        w.run([row(3), row(2), row(1)])
    assert w.slack.calls == []


def test_missing_evidence_refused_and_other_store_or_child_never_counts():
    doc = dict(configured=True, runs=[row(2), row(3, store='meta'), row(4, parent='r2'), row(1), row(0, 'failed')])
    assert [r['run']['run_id'] for r in N.ordered(doc, CFG)] == ['r2', 'r1', 'r0']
    del doc['runs'][0]['phase_issues']
    with pytest.raises(ValueError, match='missing phase-issue evidence'):
        N.ordered(doc, CFG)
    with pytest.raises(ValueError, match='run ledger is not configured'):
        N.ordered(dict(configured=False, runs=[]), CFG)


def test_uncertain_history_is_not_presented_as_an_exact_all_history_streak():
    body = N.parent(CFG, [row(2), row(1)], None)
    assert body.splitlines()[:3] == [
        '✅ **Test scans: at least 2 consecutive clean runs**', '',
        'Since 11/02 08:00Z (available run history).',
    ]


def test_state_namespace_and_lost_lease_refuse_side_effects():
    w = Writer()
    with pytest.raises(ValueError, match='another site/store/channel'):
        N.converge(CFG, history(1), {'namespace': 'other'}, w.slack, w.save, lambda: None)
    def lost():
        raise RuntimeError('lease lost')
    with pytest.raises(RuntimeError, match='lease lost'):
        N.converge(CFG, history(1), w.saved, w.slack, w.save, lost)
    assert w.slack.calls == []


def test_second_writer_cannot_enter_while_generation_lease_is_held(tmp_path):
    lease = LocalLeaseFile(tmp_path / 'lease.json')
    with coordinator_lease(lease, holder='first'):
        with pytest.raises(Busy, match='held by first'):
            with coordinator_lease(lease, holder='second'):
                pytest.fail('concurrent writer entered')
    assert lease.read() is None


def test_reporting_failure_keeps_job_result_and_redacts_error(monkeypatch):
    from disky_cloud import scan_runs

    said, alerts = [], []
    monkeypatch.setattr(scan_runs, 'err', said.append)
    def fail(*args, **kwargs):
        raise ValueError('secret-123 refused')
    monkeypatch.setattr(N, 'run', fail)
    job = SimpleNamespace(profile=SimpleNamespace(nominal=vars(CFG), project='p', store='primary'), recording=True,
                          dry_run=False, env={}, run_id='r1', state=lambda: {}, redact=lambda s: s.replace('secret-123', '<SECRET>'), sink=lambda: None,
                          post_alert=lambda *alert: alerts.append(alert))
    assert N.report_job(job) is None
    assert said == ['nominal report failed: ValueError: <SECRET> refused']
    # and in the channel (`post_alert` redacts): a report failing run after run leaves it looking quiet
    assert alerts == [('warn', "channel report failed: ValueError: secret-123 refused. Its issues and threads are out of date until a run's report succeeds")]

    def exit_(*args, **kwargs):
        raise SystemExit(2)
    monkeypatch.setattr(N, 'run', exit_)
    said.clear()
    assert N.report_job(job) is None
    assert said == ['nominal report failed: SystemExit: 2']


@pytest.mark.parametrize('facts, ran', [({}, [None]), ({'parent': 'p0'}, []), ({'kind': 'reproc'}, [])])
def test_start_report_reads_the_live_ledger_for_top_level_runs_and_never_fails_the_job(monkeypatch, facts, ran):
    from disky_cloud import scan_runs

    said, calls = [], []
    monkeypatch.setattr(scan_runs, 'err', said.append)
    monkeypatch.setattr(N, 'run', lambda raw, env, project, run_id=None, execute=False, sink=None: calls.append(run_id) or 'nominal: ok')
    job = SimpleNamespace(profile=SimpleNamespace(nominal=vars(CFG), project='p', store='primary'), recording=True,
                          dry_run=False, env={}, run_id='r1', state=lambda: facts, redact=lambda s: s, sink=lambda: None)
    N.report_start(job)
    assert (calls, said) == (ran, ['nominal: ok'] if ran else [])

    for exc in (ValueError('lease busy'), SystemExit(2)):
        def fail(*args, exc=exc, **kwargs):
            raise exc
        monkeypatch.setattr(N, 'run', fail)
        said.clear()
        N.report_start(job)
        assert said == ([f'nominal start report failed: {type(exc).__name__}: {exc}'] if ran else [])


@pytest.mark.parametrize('env', [{'DT_ALERTS': 'stderr'}, {'DT_ALERTS': 'off'}, {'DT_ALERTS': '0'}])
def test_suppressed_reports_do_not_read_or_post(monkeypatch, env):
    def forbidden(*args, **kwargs):
        pytest.fail('suppressed reporter ran')
    monkeypatch.setattr(N, 'run', forbidden)
    job = SimpleNamespace(profile=SimpleNamespace(nominal=vars(CFG)), recording=True, dry_run=False, env=env)
    assert N.report_job(job) is None


def test_preview_never_calls_slack_or_writes_state_and_execute_is_idempotent(tmp_path, monkeypatch):
    import json
    from dataclasses import asdict, replace

    from disky_cloud import probe

    cfg = replace(CFG, state=str(tmp_path / 'state'))
    slack = Slack()
    monkeypatch.setattr(probe, 'http_fetch', lambda *args: lambda path: SimpleNamespace(status=200, body=json.dumps(dict(configured=True, runs=history(2)))))
    def transport(*args):
        return slack
    monkeypatch.setattr(N, 'Slack', transport)
    preview = N.run(asdict(cfg), {'SITE_TOKEN': 'viewer'}, 'project')
    assert preview == '\n\n+++\n\n'.join([N.parent(cfg, history(2)[:2], history(2)[2]), N.reply(cfg, row(1)), N.reply(cfg, row(2))])
    assert sorted(tmp_path.iterdir()) == []
    assert slack.calls == []
    env = {'SITE_TOKEN': 'viewer', 'SLACK_BOT_TOKEN': 'bot'}
    sink = SimpleNamespace(statements=[])
    sink.execute = sink.statements.extend
    assert N.run(asdict(cfg), env, 'project', 'r2', execute=True, sink=sink) == 'nominal: parent 1.0; 2 run replies'
    assert sink.statements == [
        "UPDATE scan_runs SET thread_url = 'https://slack.test/p2.0' WHERE run_id = 'r1'",
        "UPDATE scan_runs SET thread_url = 'https://slack.test/p3.0' WHERE run_id = 'r2'",
    ]
    slack.calls.clear()
    assert N.run(asdict(cfg), env, 'project', 'r2', execute=True, sink=sink) == 'nominal: parent 1.0; 2 run replies'
    assert slack.calls == []
    assert len(sink.statements) == 2
    with pytest.raises(ValueError, match='terminal run record is not visible'):
        N.run(asdict(cfg), env, 'project', 'not-recorded', execute=True)
    assert slack.calls == []


@pytest.mark.parametrize('state, lease', [
    ('gs://data/notifications/nominal', 'gs://data/notifications/nominal/{ns}/coordinator.lease.json'),
    ('r2://idx/notifications/nominal/', 'r2://idx/notifications/nominal/{ns}/coordinator.lease.json'),
    ('s3://idx', 's3://idx/{ns}/coordinator.lease.json'),
    ('/var/nominal', '/var/nominal/{ns}/lease.json'),
])
def test_the_thread_is_leased_beside_its_state_in_any_store(tmp_path, monkeypatch, state, lease):
    """A deployment opts in from whatever store it has: `append_runner.lease_file` picks the store's conditional writes."""
    import json
    from dataclasses import asdict

    from disky_cloud import append_runner, blobstore, probe

    cfg = replace(CFG, state=state)
    slack, leases, roots = Slack(), [], []
    monkeypatch.setattr(probe, 'http_fetch', lambda *args: lambda path: SimpleNamespace(status=200, body=json.dumps(dict(configured=True, runs=history(2)))))
    monkeypatch.setattr(N, 'Slack', lambda *args: slack)
    monkeypatch.setattr(append_runner, 'lease_file', lambda url: leases.append(url) or LocalLeaseFile(tmp_path / 'lease.json'))
    store = blobstore.Store(str(tmp_path / 'state'))
    monkeypatch.setattr(blobstore, 'Store', lambda root: roots.append(root) or store)
    assert N.run(asdict(cfg), {'SITE_TOKEN': 'viewer', 'SLACK_BOT_TOKEN': 'bot'}, None, 'r2', execute=True) == 'nominal: parent 1.0; 2 run replies'
    assert (leases, roots) == ([lease.format(ns=N.state_key(cfg).split('/')[0])], [state])
    assert sorted(store.listing('')) == [N.state_key(cfg)]


def test_state_in_a_store_without_conditional_writes_is_refused():
    with pytest.raises(ValueError, match=r'^nominal\.state: a gs://, r2:// or s3:// URL, or a local directory \(a lease needs conditional writes\)$'):
        replace(CFG, state='hf://ns/nominal')


def test_each_runs_reply_link_is_written_once_retried_after_a_failed_write_and_moves_with_its_reply():
    w = Writer()
    w.run(history(2))
    state, writes = deepcopy(w.saved), []
    N.link_threads(state, w.slack, writes.append, w.save)
    assert writes == [[('r1', 'https://slack.test/p2.0'), ('r2', 'https://slack.test/p3.0')]]
    N.link_threads(state, w.slack, writes.append, w.save)
    assert len(writes) == 1
    w.run(history(3))
    state = deepcopy(w.saved)

    def refused(links):
        raise RuntimeError('no such column: thread_url')
    with pytest.raises(RuntimeError, match='no such column'):
        N.link_threads(state, w.slack, refused, w.save)
    assert w.saved['linked'] == {'r1': '2.0', 'r2': '3.0'}
    N.link_threads(state, w.slack, writes.append, w.save)
    assert writes[1:] == [[('r3', 'https://slack.test/p4.0')]]
    assert w.saved['linked'] == {'r1': '2.0', 'r2': '3.0', 'r3': '4.0'}


def test_supervisor_reports_after_signal_overrides_early_success(tmp_path, monkeypatch):
    import signal

    from disky_cloud import scan_runs as S

    events = []
    job = SimpleNamespace(state=lambda: {'finished': 0},
                          finish=lambda rc, why: events.append(('finish', rc, why)), clear=lambda: events.append(('clear',)))
    monkeypatch.setattr(S.JobRun, 'pointed', lambda path: job)
    monkeypatch.setattr(N, 'report_job', lambda j: events.append(('report',)))
    S.supervised_finish(tmp_path / 'pointer', S.Ran(rc=143, signal=signal.SIGTERM), 20)
    assert events == [('finish', 143, 'terminated (SIGTERM)'), ('report',), ('clear',)]


def test_adoption_review_proposes_only_missing_replies_and_writes_nothing(tmp_path, monkeypatch):
    import json
    from dataclasses import asdict, replace

    from disky_cloud import probe

    w = Writer()
    w.run(history(2))
    w.slack.calls.clear()
    cfg = replace(CFG, state=str(tmp_path / 'state'), adopt_parent='1.0')
    monkeypatch.setattr(N, 'Slack', lambda *args: w.slack)
    monkeypatch.setattr(probe, 'http_fetch', lambda *args: lambda path: SimpleNamespace(status=200, body=json.dumps(dict(configured=True, runs=history(4)))))
    preview = N.run(asdict(cfg), {'SITE_TOKEN': 'viewer', 'SLACK_BOT_TOKEN': 'bot'}, 'project', adopt_check=True)
    assert preview == '\n\n+++\n\n'.join([N.parent(cfg, history(4)[:4], history(4)[4]), N.reply(cfg, row(3)), N.reply(cfg, row(4))])
    assert w.slack.calls == []
    assert sorted(tmp_path.iterdir()) == []


def test_finish_defers_report_until_supervisor_and_plain_finish_reports_after_record(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from disky_cloud import scan_runs as S

    events = []
    job = SimpleNamespace(finish=lambda *args: events.append(('finish',)),
                          save=lambda **kw: events.append(('save', kw)), clear=lambda: events.append(('clear',)), supervised=True)
    monkeypatch.setattr(S, 'JobRun', lambda *args: job)
    monkeypatch.setattr(N, 'report_job', lambda j: events.append(('report',)))
    runner = CliRunner()
    result = runner.invoke(S.cli, ['finish', '-x', '0'])
    assert (result.exit_code, events) == (0, [('finish',), ('save', {'finished': 0})])
    job.supervised = False
    events.clear()
    result = runner.invoke(S.cli, ['finish', '-x', '0'])
    assert (result.exit_code, events) == (0, [('finish',), ('report',), ('clear',)])


def test_slack_recovery_paginates_checks_ownership_and_attaches_metadata():
    calls = []
    def request(endpoint, args, **kw):
        calls.append((endpoint, dict(args)))
        return {'messages': [dict(ts='foreign', bot_id='OTHER', metadata={'event_payload': {'operation': 'op'}})], 'response_metadata': {'next_cursor': 'next'}} if 'cursor' not in args else {
            'messages': [dict(ts='owned', bot_id='B1', metadata={'event_payload': {'operation': 'op'}})], 'response_metadata': {}}
    slack = N.Slack.__new__(N.Slack)
    client = SimpleNamespace(channel='C123', bot_ids=('U1', 'B1'), _request=request, _metadata_by_content=None)
    slack.client = client
    assert slack.find('op', 'root', 100) == 'owned'
    assert calls == [
        ('conversations.replies', dict(channel='C123', limit=100, include_all_metadata=True, ts='root', oldest='100')),
        ('conversations.replies', dict(channel='C123', limit=100, include_all_metadata=True, ts='root', oldest='100', cursor='next')),
    ]
    sent = []
    def post(body, thread_id):
        sent.append((body, thread_id, deepcopy(client._metadata_by_content)))
        return SimpleNamespace(id='new')
    client.post = post
    assert slack.post('body', 'root', 'op') == 'new'
    assert sent == [('body', 'root', {'body': {'event_type': 'disky_nominal', 'event_payload': {'operation': 'op'}}})]
    assert client._metadata_by_content is None


def bodies(slack):
    return [(c[0], c[1], c[-1]) for c in slack.calls]


def test_a_single_clean_run_reads_singular():
    good, boundary = N.streak([row(1), row(0, 'failed')])
    assert N.parent(CFG, good, boundary).split('\n\n')[0] == '✅ **Test scans: 1 consecutive clean run**'
    assert N.parent(CFG, good, boundary).split('\n\n')[3] == (
        'Latest 1 run: 1 scheduled / 0 manual. Each reply links its scan record. [All scans](https://site.test/scans).'
    )


def test_unknown_group_is_refused():
    from dataclasses import replace

    with pytest.raises(ValueError, match='nominal.group: one of clean, color, signature'):
        replace(CFG, group='phase')


def test_failed_reply_names_phase_and_error_without_markup():
    bad = row(4, 'failed', failed_phase='interval-store', error='OOM <!channel> `x` *y*\nexit 137')
    assert N.reply(CFG, bad) == (
        "❌ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s · "
        "failed in interval-store: OOM ‹!channel› 'x' *y* exit 137"
    )
    long = row(4, 'failed', error='e' * 200)
    assert N.reply(CFG, long) == "❌ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s · failed: " + 'e' * 159 + '…'
    partial = row(4, issues=[{'phase': 'probe'}, {'phase': 'healthcheck'}, {'phase': 'probe'}])
    assert N.reply(CFG, partial) == (
        '⚠️ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s · phase issues: healthcheck, probe'
    )


def test_color_threads_consecutive_failures_and_each_change_of_color_closes_the_last():
    from dataclasses import replace

    w = Writer(replace(CFG, group='color'))
    w.run(history(2))
    w.slack.calls.clear()
    f3 = row(3, 'failed', failed_phase='index', error='boom')
    f4 = row(4, 'failed', failed_phase='probe')
    w.run([f4, f3, *history(2)])
    assert bodies(w.slack) == [
        ('edit', '1.0', '✅ **Test scans: 2 consecutive clean runs (ended)**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
                        'Ended by [11/04 08:00Z](https://site.test/scans/r3): failed. [All scans](https://site.test/scans).'),
        ('post', '4.0', '❌ **Test scans: 2 consecutive failed runs**\n\n'
                        'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2) (clean) · [previous thread](https://slack.test/p1.0).\n\n'
                        'Latest: [11/05 08:00Z](https://site.test/scans/r4): failed in probe.\n\n'
                        'Each reply links its scan record. [All scans](https://site.test/scans).'),
        ('edit', '1.0', '✅ **Test scans: 2 consecutive clean runs (ended)**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
                        'Ended by [11/04 08:00Z](https://site.test/scans/r3): failed · [next thread](https://slack.test/p4.0). [All scans](https://site.test/scans).'),
        ('post', '5.0', '❌ :alarm_clock: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s · failed in index: boom'),
        ('post', '6.0', '❌ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s · failed in probe'),
    ]
    assert (w.saved['key'], w.saved['parent'], w.saved['posted']) == ('fail', '4.0', {'r3': '5.0', 'r4': '6.0'})
    w.slack.calls.clear()
    w.run([f4, f3, *history(2)])
    assert w.slack.calls == []
    w.run([row(5), f4, f3, *history(2)])
    assert bodies(w.slack) == [
        ('edit', '4.0', '❌ **Test scans: 2 consecutive failed runs (ended)**\n\n'
                        'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2); last [11/05 08:00Z](https://site.test/scans/r4).\n\n'
                        'Ended by [11/06 08:00Z](https://site.test/scans/r5): clean. [All scans](https://site.test/scans).'),
        ('post', '7.0', '✅ **Test scans: 1 consecutive clean run**\n\n'
                        'Since 11/06 08:00Z after [2026-11-05T0800](https://site.test/scans/r4) · [previous thread](https://slack.test/p4.0).\n\n'
                        'Latest completed: [11/06 08:00Z](https://site.test/scans/r5) · 1m 00s.\n\n'
                        'Latest 1 run: 1 scheduled / 0 manual. Each reply links its scan record. [All scans](https://site.test/scans).'),
        ('edit', '4.0', '❌ **Test scans: 2 consecutive failed runs (ended)**\n\n'
                        'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2); last [11/05 08:00Z](https://site.test/scans/r4).\n\n'
                        'Ended by [11/06 08:00Z](https://site.test/scans/r5): clean · [next thread](https://slack.test/p7.0). [All scans](https://site.test/scans).'),
        ('post', '8.0', '✅ :alarm_clock: [11/06 08:00Z](https://site.test/scans/r5) · 1m 00s'),
    ]
    assert ('key' in w.saved, w.saved['posted']) == (False, {'r5': '8.0'})


def test_signature_threads_a_failure_while_it_repeats_and_a_different_one_opens_its_own():
    from dataclasses import replace

    w = Writer(replace(CFG, group='signature'))
    a3, a4 = row(3, 'failed', failed_phase='interval-store', error='OOM'), row(4, 'failed', failed_phase='interval-store', error='OOM again')
    w.run([a4, a3, *history(1)])
    assert [(c[0], c[1]) for c in w.slack.calls] == [('post', '1.0'), ('post', '2.0'), ('post', '3.0')]
    assert w.slack.calls[0][-1].split('\n\n')[:2] == [
        '❌ **Test scans: 2 consecutive failed runs in interval-store**',
        'Since 11/04 08:00Z after [2026-11-02T0800](https://site.test/scans/r1) (clean).',
    ]
    assert (w.saved['key'], w.saved['boundary']) == ('fail:failed:interval-store', 'r1')
    w.slack.calls.clear()
    b5 = row(5, issues=[{'phase': 'probe'}])
    w.run([b5, a4, a3, *history(1)])
    assert bodies(w.slack) == [
        ('edit', '1.0', '❌ **Test scans: 2 consecutive failed runs (ended)**\n\n'
                        'Since 11/04 08:00Z after [2026-11-02T0800](https://site.test/scans/r1); last [11/05 08:00Z](https://site.test/scans/r4).\n\n'
                        'Ended by [11/06 08:00Z](https://site.test/scans/r5): phase issues: probe. [All scans](https://site.test/scans).'),
        ('post', '4.0', '⚠️ **Test scans: 1 consecutive run with phase issues**\n\n'
                        'Since 11/06 08:00Z after [2026-11-05T0800](https://site.test/scans/r4) (failed in interval-store: OOM again) · [previous thread](https://slack.test/p1.0).\n\n'
                        'Latest: [11/06 08:00Z](https://site.test/scans/r5): phase issues: probe.\n\n'
                        'Each reply links its scan record. [All scans](https://site.test/scans).'),
        ('edit', '1.0', '❌ **Test scans: 2 consecutive failed runs (ended)**\n\n'
                        'Since 11/04 08:00Z after [2026-11-02T0800](https://site.test/scans/r1); last [11/05 08:00Z](https://site.test/scans/r4).\n\n'
                        'Ended by [11/06 08:00Z](https://site.test/scans/r5): phase issues: probe · [next thread](https://slack.test/p4.0). [All scans](https://site.test/scans).'),
        ('post', '5.0', '⚠️ :alarm_clock: [11/06 08:00Z](https://site.test/scans/r5) · 1m 00s · phase issues: probe'),
    ]
    assert (w.saved['key'], w.saved['boundary'], w.saved['posted']) == ('fail:issues:probe', 'r4', {'r5': '5.0'})


def test_color_heads_name_runs_with_phase_issues_apart_from_failures():
    """cw 2026-11-21: an overlapping manual scan's static-names skipped (busy) and the scan it overlapped probed search
    behind. Both succeeded; the thread says ⚠️ runs with phase issues, and ❌ once a failure joins them."""
    from dataclasses import replace

    w = Writer(replace(CFG, group='color'))
    w.run(history(1))
    w.slack.calls.clear()
    i2 = row(2, issues=[{'phase': 'probe'}])
    i3 = row(3, issues=[{'phase': 'static-names'}])
    w.run([i3, i2, *history(1)])
    assert bodies(w.slack)[1] == (
        'post', '3.0', '⚠️ **Test scans: 2 consecutive runs with phase issues**\n\n'
                       'Since 11/03 08:00Z after [2026-11-02T0800](https://site.test/scans/r1) (clean) · [previous thread](https://slack.test/p1.0).\n\n'
                       'Latest: [11/04 08:00Z](https://site.test/scans/r3): phase issues: static-names.\n\n'
                       'Each reply links its scan record. [All scans](https://site.test/scans).')
    w.slack.calls.clear()
    f4 = row(4, 'failed', failed_phase='index')
    w.run([f4, i3, i2, *history(1)])
    assert bodies(w.slack) == [
        ('post', '6.0', '❌ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s · failed in index'),
        ('edit', '3.0', '❌ **Test scans: 3 consecutive runs failed or with phase issues**\n\n'
                        'Since 11/03 08:00Z after [2026-11-02T0800](https://site.test/scans/r1) (clean) · [previous thread](https://slack.test/p1.0).\n\n'
                        'Latest: [11/05 08:00Z](https://site.test/scans/r4): failed in index.\n\n'
                        'Each reply links its scan record. [All scans](https://site.test/scans).'),
    ]


def test_outcome_emoji_are_configurable():
    cfg = N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans', group='clean',
                        emoji={'issues': ':large_yellow_circle:', 'failed': '🔴'}))
    assert [N.reply(cfg, r).split(' ', 1)[0] for r in (row(1), row(2, issues=[{'phase': 'probe'}]), row(3, 'failed'))] == [
        '✅', ':large_yellow_circle:', '🔴']
    assert N.running(cfg, row(4, 'running', finished_ts=None)).split(' ', 1)[0] == '⏳'
    with pytest.raises(ValueError, match='nominal.emoji: keys among clean, known, issues, failed, running, cancelled'):
        N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans', emoji={'warn': '⚠️'}))
    with pytest.raises(ValueError, match='nominal.emoji: a Slack :name: code or emoji characters'):
        N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans', emoji={'failed': '<!channel>'}))


def test_a_cancelled_run_is_no_outcome_its_running_reply_reads_cancelled_and_the_streak_holds():
    # a run stopped on purpose (🚫) neither ends the clean thread nor counts in it; its ⏳ reply is edited where it stands
    w = running_writer()
    cancelled = row(3, 'cancelled', error='cancelled from /scans', **ADA)
    w.run([cancelled, *history(2)])
    assert bodies(w.slack) == [
        ('edit', '4.0', '🚫 :ada: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s · cancelled'),
        ('edit', '1.0', '✅ **Test scans: 2 consecutive clean runs**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0).\n\n'
                        'Latest completed: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s.\n\n'
                        'Latest 2 runs: 2 scheduled / 0 manual. Each reply links its scan record. [All scans](https://site.test/scans).'),
    ]
    assert (w.saved['posted'], 'running' in w.saved, 'closed' in w.saved) == ({'r1': '2.0', 'r2': '3.0'}, False, False)
    w.slack.calls.clear()
    w.run([row(4), cancelled, *history(2)])
    assert bodies(w.slack) == [
        ('post', '5.0', '✅ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s'),
        ('edit', '1.0', '✅ **Test scans: 3 consecutive clean runs**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0).\n\n'
                        'Latest completed: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s.\n\n'
                        'Latest 3 runs: 3 scheduled / 0 manual. Each reply links its scan record. [All scans](https://site.test/scans).'),
    ]


def test_a_cancelled_runs_grade_emoji_and_the_canvas_status_skipping_it():
    cfg = N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans', group='clean',
                        emoji={'cancelled': ':no_entry_sign:'}))
    cancelled = row(3, 'cancelled', error='cancelled')
    assert (N.grade(cancelled), N.describe(cancelled), N.reply(cfg, cancelled).split(' ', 1)[0]) == ('cancelled', 'cancelled', ':no_entry_sign:')
    assert N.status(CFG, [cancelled, *history(2)]) == '✅ Test scans: 2 consecutive clean runs'


def test_clean_grouping_never_threads_failures():
    w = Writer()
    w.run([row(2, 'failed'), row(1, 'failed'), *history(1)])
    assert w.slack.calls == []
    assert w.saved == {'namespace': CFG.namespace}


def deferring_job(tmp_path, group, monkeypatch, env=None):
    from dataclasses import asdict, replace

    from disky_cloud import scan_runs as S

    monkeypatch.setenv('TMPDIR', str(tmp_path))
    posted = []
    profile = SimpleNamespace(nominal=asdict(replace(CFG, group=group)), project='p', store='primary', alerts={})
    job = S.JobRun.__new__(S.JobRun)
    job.profile, job.recording, job.dry_run, job.env, job.run_id = profile, True, False, env or {}, 'r9'
    job.key, job.dir = 'k', tmp_path / 'dt-scan-run'
    job.redact = lambda s: s
    job.post_alert = lambda level, message, links=(): posted.append((level, message))
    return job, posted


@pytest.mark.parametrize('threaded, expected', [(True, []), (False, [('fail', 'run failed (exit 1) in index')])])
def test_a_failure_thread_takes_the_alert_and_an_unthreaded_failure_still_posts_it(tmp_path, monkeypatch, threaded, expected):
    job, posted = deferring_job(tmp_path, 'signature', monkeypatch)
    job.alert('fail', 'run failed (exit 1) in index')
    assert (posted, job.state()['deferred_alerts']) == ([], ['run failed (exit 1) in index'])
    def fake_run(*args, final, **kwargs):
        final.append({'key': 'fail:failed:index', 'posted': {'r9': '2.0'} if threaded else {}})
        return 'nominal: ok'
    monkeypatch.setattr(N, 'run', fake_run)
    N.report_job(job)
    assert posted == expected


def test_a_failing_report_posts_the_deferred_alert(tmp_path, monkeypatch):
    job, posted = deferring_job(tmp_path, 'color', monkeypatch)
    job.alert('fail', 'run failed (exit 1)')
    def broken(*args, **kwargs):
        raise ValueError('ledger HTTP 500')
    monkeypatch.setattr(N, 'run', broken)
    N.report_job(job)
    assert posted == [('fail', 'run failed (exit 1)'), (
        'warn', "channel report failed: ValueError: ledger HTTP 500. Its issues and threads are out of date until a run's report succeeds")]


HELD_BODY = ('**bucket-check** failed · since [11/02 08:00Z](https://site.test/scans/r1) · 1 run\n'
             'bucket-check failed (exit 1): ListBuckets · [task logs](https://logs.test/u1)')


@pytest.mark.parametrize('monthly, issues, message, held', [
    (True, {'bucket-check': {'ts': '3.0', 'body': HELD_BODY, 'kind': 'issues'}}, 'bucket-check failed (exit 1): ListBuckets', True),
    (True, {'bucket-check': {'ts': '3.0', 'body': HELD_BODY, 'kind': 'issues'}}, 'bucket-check failed (exit 1): AccessDenied', False),
    # an accepted issue's message (specs/accepted-issues.md) holds whatever its phase says
    (True, {'bucket-check': {'ts': '3.0', 'body': HELD_BODY, 'kind': 'issues', 'accepted': 1}}, 'bucket-check failed (exit 1): AccessDenied', True),
    (True, {'probe': {'ts': '3.0', 'body': HELD_BODY, 'kind': 'issues'}}, 'bucket-check failed (exit 1): ListBuckets', False),
    (True, None, 'bucket-check failed (exit 1): ListBuckets', False),
    (False, {'bucket-check': {'ts': '3.0', 'body': HELD_BODY, 'kind': 'issues'}}, 'bucket-check failed (exit 1): ListBuckets', False),
])
def test_a_warning_its_open_issue_already_says_is_held(tmp_path, monkeypatch, monthly, issues, message, held):
    """A failed soft phase's warning isn't posted when the month thread's open issue for that phase already says it
    (cw's `bucket-check`, a new top-level post every run from 2026-12-09 until the report deleted it): the report counts
    the run on the issue's message, as does an accepted issue's for anything about its phase. One that says something new,
    a phase with no open issue (its first failure, or no report state yet), or a report without channel issues (not
    `monthly`), posts."""
    job, posted = deferring_job(tmp_path, 'color', monkeypatch)
    cfg = replace(CFG, group='color', monthly=monthly, state=str(tmp_path / 'state'))
    job.profile.nominal = asdict(cfg)
    if issues is not None:
        key = tmp_path / 'state' / N.state_key(cfg)
        key.parent.mkdir(parents=True)
        key.write_text(json.dumps({'namespace': cfg.namespace, 'issues': issues}))
    job.alert('warn', message, phase='bucket-check')
    assert (posted, job.state().get('deferred_alerts')) == ([] if held else [('warn', message)], None)


@pytest.mark.parametrize('group, env', [('clean', {}), ('color', {'DT_ALERTS': 'stderr'})])
def test_alerts_post_at_once_without_failure_grouping_or_with_reports_off(tmp_path, monkeypatch, group, env):
    job, posted = deferring_job(tmp_path, group, monkeypatch, env)
    job.alert('fail', 'run failed (exit 1)')
    job.alert('warn', 'probe slow')
    assert (posted, job.state().get('deferred_alerts')) == ([('fail', 'run failed (exit 1)'), ('warn', 'probe slow')], None)


def test_head_carries_the_latest_runs_outcome_and_each_configured_stores_size_and_week():
    cfg = N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans',
                        stores={'Data': 'primary', 'Metadata': 'meta'}))
    assert cfg.stores == (('Data', 'primary'), ('Metadata', 'meta'))
    latest = {**row(2), 'secs': 2343, 'cost_usd': 0.1607, 'out_bytes': 439_552_060, 'delta_bytes': -818_040}
    week = [dict(date='2026-11-02T0800', bytes=288_000_000_000_000, objects=3_700_000),
            dict(date='2026-11-03T0800', bytes=289_890_807_590_998, objects=3_719_843),
            dict(date='2026-11-09T0800', bytes=289_500_000_000_000, objects=3_710_000),
            dict(date='2026-11-10T0900', bytes=288_966_905_203_791, objects=3_703_266)]
    stores = N.stores_text(cfg, {'primary': {'path': '', 'points': week}, 'meta': 503})
    assert N.parent(cfg, [latest, row(1)], row(0, 'failed'), stores=stores).split('\n\n') == [
        '✅ **Test scans: 2 consecutive clean runs**',
        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0).',
        'Latest completed: [11/03 08:00Z](https://site.test/scans/r2) · 39m 03s · $0.16 · output 440 M (−818 K).',
        '[Data](https://site.test/): 289 T · 3,703,266 objects · −924 G over 7d.',
        '[Metadata](https://site.test/meta): size unavailable (HTTP 503).',
        'Latest 2 runs: 2 scheduled / 0 manual. Each reply links its scan record. [All scans](https://site.test/scans).',
    ]
    assert [N.store_line(cfg, 'Meta', 'meta', s) for s in ({'points': []}, {'points': week[:1]})] == [
        '[Meta](https://site.test/meta): no scans yet.',
        '[Meta](https://site.test/meta): 288 T · 3,700,000 objects.',
    ]
    assert [N.si(v) for v in (0, 999, 46_844_611_976, 7_176_822_198, 288_966_905_203_791, 1.2e15)] == [
        '0 B', '999 B', '46.8 G', '7.18 G', '289 T', '1.20 P']
    assert N.outcome({**row(1), 'secs': None}) == ''


def test_a_date_only_scan_id_in_a_stores_series_reads_as_its_midnight():
    """A deployment's first scans may be ids of a bare date (hf's `2026-10-15`): a series point is any scan id."""
    cfg = N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans'))
    points = [dict(date='2026-10-15', bytes=1_000_000, objects=10),
              dict(date='2026-10-22T0800', bytes=1_500_000, objects=12)]
    assert N.store_line(cfg, 'Data', 'primary', {'points': points}) == '[Data](https://site.test/): 1.50 M · 12 objects · +500 K over 7d.'


class Pins(Slack):
    """The fake Slack with the channel's pins and canvas."""

    def __init__(self):
        super().__init__()
        self.pinned, self.canvases, self.titles = [], {}, {}

    def join(self):
        self.calls.append(('join',))

    def pin(self, ts):
        self.calls.append(('pin', ts))
        if ts not in self.pinned:
            self.pinned.append(ts)

    def unpin(self, ts):
        self.calls.append(('unpin', ts))
        self.pinned = [p for p in self.pinned if p != ts]

    def canvas_create(self, body, title):
        canvas = f'F{len(self.canvases) + 1}'
        self.canvases[canvas] = body
        self.titles[canvas] = title
        self.calls.append(('canvas_create', canvas))
        return canvas

    def canvas_edit(self, canvas, body):
        self.calls.append(('canvas_edit', canvas))
        if self.canvases.get(canvas) is None:
            return False
        self.canvases[canvas] = body
        return True

    def canvas_rename(self, canvas, title):
        self.calls.append(('canvas_rename', canvas))
        if self.canvases.get(canvas) is None:
            return False
        self.titles[canvas] = title
        return True


def test_the_open_heads_pin_moves_when_a_new_thread_starts_and_the_canvas_is_written_only_on_change():
    w = Writer()
    w.slack = Pins()
    w.run(history(2))
    N.pin_head(w.saved, w.slack, w.save)
    N.pin_head(w.saved, w.slack, w.save)
    assert (w.slack.pinned, w.saved['pinned']) == (['1.0'], '1.0')
    # a failure closes the thread and unpins its head at once; the recovery's head takes the pin
    w.run([row(3, 'failed'), *history(2)])
    N.pin_head(w.saved, w.slack, w.save)
    N.pin_head(w.saved, w.slack, w.save)
    assert (w.slack.pinned, w.saved['closed'], 'pinned' in w.saved) == ([], True, False)
    w.run([row(4), row(3, 'failed'), *history(2)])
    assert w.saved['parent'] == '4.0'
    N.pin_head(w.saved, w.slack, w.save)
    assert (w.slack.pinned, w.saved['pinned']) == (['4.0'], '4.0')

    w.slack.calls.clear()
    N.write_canvas(w.saved, w.slack, 'a\n', 'T', w.save)
    N.write_canvas(w.saved, w.slack, 'a\n', 'T', w.save)
    N.write_canvas(w.saved, w.slack, 'b\n', 'T', w.save)
    assert (w.slack.calls, w.slack.titles) == ([('join',), ('canvas_create', 'F1'), ('join',), ('canvas_edit', 'F1')], {'F1': 'T'})
    w.run([row(6, 'failed'), row(5), row(4), row(3, 'failed'), *history(2)])
    w.run([row(7), row(6, 'failed'), row(5), row(4), row(3, 'failed'), *history(2)])
    assert {k: w.saved[k] for k in N.KEPT if k in w.saved} == {'pinned': '4.0', 'canvas': 'F1', 'canvas_body': 'b\n', 'canvas_title': 'T'}
    # a canvas made before titles (state without one) is renamed once, its body unchanged
    del w.saved['canvas_title']
    w.slack.calls.clear()
    N.write_canvas(w.saved, w.slack, 'b\n', 'T2', w.save)
    N.write_canvas(w.saved, w.slack, 'b\n', 'T2', w.save)
    assert (w.slack.calls, w.slack.titles, w.saved['canvas_title']) == (
        [('join',), ('canvas_edit', 'F1'), ('canvas_rename', 'F1')], {'F1': 'T2'}, 'T2')
    # deleted by hand: the next write creates it again
    w.slack.canvases['F1'] = None
    w.slack.calls.clear()
    N.write_canvas(w.saved, w.slack, 'c\n', 'T2', w.save)
    assert (w.slack.calls, w.saved['canvas'], w.slack.canvases['F2'], w.slack.titles['F2']) == (
        [('join',), ('canvas_edit', 'F1'), ('canvas_create', 'F2')], 'F2', 'c\n', 'T2')


def test_canvas_names_the_status_stores_latest_run_and_its_longest_phases_and_recent_runs():
    cfg = N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans', stores={'Meta': 'meta'}))
    latest = {**row(2, **ADA), 'cost_usd': 0.1607, 'out_bytes': 439_552_060, 'delta_bytes': -818_040,
              'spans': [dict(phase='list a', start=0, end=562), dict(phase='index', start=600, end=624),
                        dict(phase='static-names', start=700, end=1176), dict(phase='open', start=1200, end=None)]}
    rows = [row(3, 'running', finished_ts=None), latest, row(1, 'failed', failed_phase='index', error='boom')]
    text = N.canvas_text(cfg, rows, 'https://slack.test/p1.0', {'meta': 503})
    assert text.split('\n\n') == [
        '✅ Test scans: 1 consecutive clean run · [thread](https://slack.test/p1.0)',
        'Updated 2026-11-03 08:01 UTC.',
        '## Stores',
        '- [Meta](https://site.test/meta): size unavailable (HTTP 503).',
        '## Latest run',
        '✅ :ada: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s · $0.16 · output 440 M (−818 K)',
        'Longest phases: list a 9m 22s · static-names 7m 56s · index 0m 24s',
        '## Recent runs',
        '- ✅ :ada: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s · $0.16\n'
        '- ❌ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) · 1m 00s · failed in index: boom',
        '## Pages',
        '[All scans](https://site.test/scans) · [Health](https://site.test/health) · [Meta](https://site.test/meta)\n',
    ]


def test_canvas_status_is_the_open_streak_else_the_newest_failure():
    failed = row(3, 'failed', failed_phase='list', error='throttled')
    issues = row(3, issues=[dict(phase='probe', outcome='failed', recovery=None)])
    assert [N.status(CFG, rows) for rows in (history(2), [failed, *history(2)], [issues, *history(2)], [])] == [
        '✅ Test scans: 2 consecutive clean runs',
        '❌ Test scans: latest run failed in list: throttled',
        '⚠️ Test scans: latest run phase issues: probe',
        'Test scans: no finished runs yet',
    ]


def test_color_is_the_default_grouping():
    assert N.Config(state='unused', site='https://site.test', channel='C123', title='Test scans').group == 'color'


def test_a_failure_threads_reply_folds_its_runs_top_level_alerts_and_deletes_them():
    """r2 2026-11-18: a run's static-names and probe warnings posted top-level (the second before alerts grouped). In a
    failure thread the run's reply carries their lines, and each alert is deleted (Ryan, 2026-11-29: the pointers left in
    their place cluttered the channel), but one someone replied to, which becomes a one-line pointer to that reply."""
    from dataclasses import replace

    w = Writer(replace(CFG, group='color'))
    w.run(history(2))
    link = 'https://site.test/scans/r3'
    grouped = w.slack.top_alert(link, f'*⚠️ Test scans 2026-11-04T0800*\nstatic-names failed (exit 1) · <https://logs.test/u1|task logs>\n<{link}|scan>', {
        'event_type': 'disky_alert', 'event_payload': {'group': 'r3', 'title': '⚠️ Test scans 2026-11-04T0800', 'priority': 0, 'links': [], 'lines': [
            {'message': 'static-names failed (exit 1)', 'url': 'https://logs.test/u1', 'url_title': 'task logs'}]}})
    plain = w.slack.top_alert(link, f'*⚠️ Test scans 2026-11-04T0800*\nprobe failed (exit 1): 4 failed\n<https://logs.test/u2|task logs> · <{link}|scan>',
                              replies=1)
    w.slack.calls.clear()
    r3 = row(3, issues=[{'phase': 'static-names'}, {'phase': 'probe'}])
    w.run([r3, *history(2)])
    assert bodies(w.slack)[1:] == [
        ('post', '6.0', '⚠️ **Test scans: 1 consecutive run with phase issues**\n\n'
                        'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2) (clean) · [previous thread](https://slack.test/p1.0).\n\n'
                        'Latest: [11/04 08:00Z](https://site.test/scans/r3): phase issues: probe, static-names.\n\n'
                        'Each reply links its scan record. [All scans](https://site.test/scans).'),
        ('edit', '1.0', '✅ **Test scans: 2 consecutive clean runs (ended)**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
                        'Ended by [11/04 08:00Z](https://site.test/scans/r3): phase issues · [next thread](https://slack.test/p6.0). [All scans](https://site.test/scans).'),
        ('post', '7.0', '⚠️ :alarm_clock: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s · phase issues: probe, static-names\n'
                        'static-names failed (exit 1) · [task logs](https://logs.test/u1)\n'
                        'probe failed (exit 1): 4 failed · [task logs](https://logs.test/u2)'),
        ('delete', grouped, None),
        ('edit', plain, '↪ ⚠️ Test scans 2026-11-04T0800: in the [failure thread](https://slack.test/p7.0)'),
    ]
    assert (grouped in w.slack.messages_by_id, plain in w.slack.messages_by_id) == (False, True)
    w.slack.calls.clear()
    w.run([r3, *history(2)])
    assert w.slack.calls == []


def test_a_folded_lines_own_links_come_before_its_task_logs():
    """A busy skip's line names the job holding the lease (`push.Notice.line_links`): its reply line links it, then the
    task logs."""
    holder = 'https://site.test/scans?job=sn-compact-x&region=us-east1'
    message = ('static-names skipped (busy): compaction g.c003 → c004 (job sn-compact-x in us-east1, since 11-25 21:58Z) holds the '
               'static-names store; search for this scan comes with the first append after it publishes')
    alert = {'text': 'unused', 'metadata': {'event_type': 'disky_alert', 'event_payload': {'title': '⚠️ Test scans 2026-11-26T0002', 'lines': [
        {'message': message, 'url': 'https://logs.test/u1', 'url_title': 'task logs', 'links': [['compaction job', holder]]},
        {'message': 'probe failed (exit 1)'}]}}}
    assert N.alert_lines(alert) == ('⚠️ Test scans 2026-11-26T0002', [
        f'{message} · [compaction job]({holder}) · [task logs](https://logs.test/u1)', 'probe failed (exit 1)'])


def test_alert_messages_never_returns_a_threads_own_head():
    """r2 2026-11-18: a failure thread's head links its newest run, so the run's fold took the head for one of its alerts
    and edited it into a pointer. A thread's messages carry `disky_nominal` metadata; alerts don't."""
    slack = object.__new__(N.Slack)
    link = 'https://site.test/scans/r3'
    history = [
        {'ts': '3.0', 'bot_id': 'B1', 'text': f'❌ *Test scans: 1 consecutive failed run* … <{link}|…>',
         'metadata': {'event_type': 'disky_nominal', 'event_payload': {'operation': 'op'}}},
        {'ts': '2.0', 'bot_id': 'B1', 'text': f'*⚠️ scan* probe failed <{link}|scan>', 'metadata': {'event_type': 'disky_alert', 'event_payload': {}}},
        {'ts': '1.0', 'bot_id': 'B1', 'text': f'*⚠️ scan* static-names failed <{link}|scan>'},
        {'ts': '0.5', 'bot_id': 'B1', 'text': 'another run <https://site.test/scans/r2|scan>'},
        {'ts': '0.4', 'user': 'U9', 'text': f'a person quoting <{link}|it>'},
    ]
    slack.client = SimpleNamespace(channel='C123', bot_ids=(None, 'B1'), _request=lambda api, args, **kw: {'messages': history})
    assert [m['ts'] for m in slack.alert_messages(link, 0)] == ['1.0', '2.0']
    assert slack.alert(link, 0) == '1.0'


QUIET = replace(CFG, group='color', quiet=True)
#: history(2)'s quiet thread head (1.0) and its rolling reply (2.0)
QUIET_HEAD = (
    '✅ **Test scans: 2 consecutive clean runs**\n\n'
    'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0).\n\n'
    'Latest completed: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s.\n\n'
    'Latest 2 runs: 2 scheduled / 0 manual. One reply lists the runs, each linking its scan record. [All scans](https://site.test/scans).'
)
TRAIL = ('✅ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) · 1m 00s\n'
         '✅ :alarm_clock: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s')
R3_RUNNING = '⏳ :ada: [11/04 08:00Z](https://site.test/scans/r3) · running'


def quiet_running_writer():
    """history(2)'s quiet thread, then r3 (Ada's) starting: the head and the rolling reply edited, nothing posted."""
    w = Writer(QUIET)
    w.run(history(2))
    assert bodies(w.slack) == [('post', '1.0', QUIET_HEAD), ('post', '2.0', TRAIL)]
    assert (w.saved['parent'], w.saved['rolling'], w.saved['posted']) == ('1.0', '2.0', {'r1': '2.0', 'r2': '2.0'})
    w.slack.calls.clear()
    w.run([row(3, 'running', finished_ts=None, **ADA), *history(2)])
    assert bodies(w.slack) == [
        ('edit', '2.0', f'{TRAIL}\n{R3_RUNNING}'),
        ('edit', '1.0', QUIET_HEAD.replace('Latest 2 runs', 'Running now: [11/04 08:00Z](https://site.test/scans/r3).\n\nLatest 2 runs')),
    ]
    assert ('running' in w.saved) is False
    w.slack.calls.clear()
    return w


def test_quiet_is_the_default_and_must_be_a_boolean():
    assert N.Config(state='unused', site='https://site.test', channel='C123', title='Test scans').quiet is True
    with pytest.raises(ValueError, match='nominal.quiet: true or false'):
        N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans', quiet='yes'))


def test_a_quiet_clean_thread_posts_its_head_and_one_rolling_reply_then_only_edits_them():
    """Ryan, 2026-11-21: a clean run is no news. Its thread posts once (the head, and the rolling reply under it); each
    later run, starting and ending, edits both, which notifies nobody."""
    w = quiet_running_writer()
    w.run([row(3, **ADA), *history(2)])
    assert bodies(w.slack) == [
        ('edit', '2.0', f'{TRAIL}\n✅ :ada: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s'),
        ('edit', '1.0', '✅ **Test scans: 3 consecutive clean runs**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0).\n\n'
                        'Latest completed: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s.\n\n'
                        'Latest 3 runs: 2 scheduled / 1 manual. One reply lists the runs, each linking its scan record. [All scans](https://site.test/scans).'),
    ]
    assert w.saved['posted'] == {'r1': '2.0', 'r2': '2.0', 'r3': '2.0'}
    w.slack.calls.clear()
    w.run([row(3, **ADA), *history(2)])
    assert w.slack.calls == []


def test_a_quiet_threads_rolling_reply_keeps_the_newest_ten_runs():
    w = Writer(QUIET)
    w.run(history(12))
    assert [(c[0], c[1]) for c in w.slack.calls] == [('post', '1.0'), ('post', '2.0')]
    assert w.slack.calls[1][-1] == '\n'.join(N.reply(QUIET, row(i)) for i in range(3, 13))
    assert list(w.saved['posted']) == [f'r{i}' for i in range(3, 13)]


def test_a_failure_in_a_quiet_thread_posts_and_closes_it_and_a_recovery_opens_a_quiet_one():
    w = quiet_running_writer()
    f3 = row(3, 'failed', failed_phase='index', error='boom', **ADA)
    w.run([f3, *history(2)])
    failed = '❌ :ada: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s · failed in index: boom'
    assert bodies(w.slack) == [
        ('edit', '1.0', '✅ **Test scans: 2 consecutive clean runs (ended)**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
                        'Ended by [11/04 08:00Z](https://site.test/scans/r3): failed. [All scans](https://site.test/scans).'),
        ('edit', '2.0', f'{TRAIL}\n{failed}'),
        ('post', '3.0', '❌ **Test scans: 1 consecutive failed run**\n\n'
                        'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2) (clean) · [previous thread](https://slack.test/p1.0).\n\n'
                        'Latest: [11/04 08:00Z](https://site.test/scans/r3): failed in index: boom.\n\n'
                        'Each reply links its scan record. [All scans](https://site.test/scans).'),
        ('edit', '1.0', '✅ **Test scans: 2 consecutive clean runs (ended)**\n\n'
                        'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
                        'Ended by [11/04 08:00Z](https://site.test/scans/r3): failed · [next thread](https://slack.test/p3.0). [All scans](https://site.test/scans).'),
        ('post', '4.0', failed),
    ]
    assert (w.saved['key'], w.saved['parent'], w.saved['posted'], 'rolling' in w.saved) == ('fail', '3.0', {'r3': '4.0'}, False)
    w.slack.calls.clear()
    # a failure thread isn't quiet: a run starting in it posts its ⏳ reply, as ever
    w.run([row(4, 'running', finished_ts=None), f3, *history(2)])
    assert [(c[0], c[1]) for c in w.slack.calls] == [('post', '5.0'), ('edit', '3.0')]
    w.slack.calls.clear()
    w.run([row(4), f3, *history(2)])
    assert bodies(w.slack) == [
        ('edit', '3.0', '❌ **Test scans: 1 consecutive failed run (ended)**\n\n'
                        'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2); last [11/04 08:00Z](https://site.test/scans/r3).\n\n'
                        'Ended by [11/05 08:00Z](https://site.test/scans/r4): clean. [All scans](https://site.test/scans).'),
        ('post', '6.0', '✅ **Test scans: 1 consecutive clean run**\n\n'
                        'Since 11/05 08:00Z after [2026-11-04T0800](https://site.test/scans/r3) · [previous thread](https://slack.test/p3.0).\n\n'
                        'Latest completed: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s.\n\n'
                        'Latest 1 run: 1 scheduled / 0 manual. One reply lists the runs, each linking its scan record. [All scans](https://site.test/scans).'),
        ('edit', '3.0', '❌ **Test scans: 1 consecutive failed run (ended)**\n\n'
                        'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2); last [11/04 08:00Z](https://site.test/scans/r3).\n\n'
                        'Ended by [11/05 08:00Z](https://site.test/scans/r4): clean · [next thread](https://slack.test/p6.0). [All scans](https://site.test/scans).'),
        ('post', '7.0', '✅ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s'),
        ('edit', '5.0', '✅ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s · [thread](https://slack.test/p6.0)'),
    ]
    assert (w.saved['parent'], w.saved['rolling'], w.saved['posted'], 'running' in w.saved) == ('6.0', '7.0', {'r4': '7.0'}, False)


def test_a_cancelled_run_in_a_quiet_thread_posts_nothing():
    w = quiet_running_writer()
    w.run([row(3, 'cancelled', error='cancelled from /scans', **ADA), *history(2)])
    assert bodies(w.slack) == [('edit', '2.0', TRAIL), ('edit', '1.0', QUIET_HEAD)]


def test_a_quiet_threads_runs_each_link_its_rolling_reply():
    w = Writer(QUIET)
    w.run(history(2))
    state, writes = deepcopy(w.saved), []
    N.link_threads(state, w.slack, writes.append, w.save)
    assert writes == [[('r1', 'https://slack.test/p2.0'), ('r2', 'https://slack.test/p2.0')]]


def test_a_thread_from_before_quiet_mode_converges_to_its_head_and_rolling_reply():
    """A clean thread opened with a reply per run, once quiet, gains the rolling reply; each run then links it (saved
    first), and the old per-run replies are deleted (Ryan, 2026-11-22: the quiet shape, whatever posted before)."""
    w = Writer(replace(CFG, quiet=False))
    w.run(history(2))
    assert w.saved['posted'] == {'r1': '2.0', 'r2': '3.0'}
    w.cfg, w.slack.calls = replace(CFG, quiet=True), []
    w.run(history(2))
    assert [(c[0], c[1]) for c in w.slack.calls if c[0] in ('post', 'delete')] == [('post', '4.0'), ('delete', '2.0'), ('delete', '3.0')]
    assert w.saved['posted'] == {'r1': '4.0', 'r2': '4.0'}
    assert sorted(w.slack.messages_by_id) == ['1.0', '4.0']


def test_a_quiet_preview_renders_the_head_and_the_rolling_reply(tmp_path, monkeypatch):
    import json

    from disky_cloud import probe

    cfg = replace(QUIET, state=str(tmp_path / 'state'))
    monkeypatch.setattr(probe, 'http_fetch', lambda *args: lambda path: SimpleNamespace(status=200, body=json.dumps(dict(configured=True, runs=history(2)))))

    def transport(*args):
        pytest.fail('a preview must not reach Slack')
    monkeypatch.setattr(N, 'Slack', transport)
    assert N.run(asdict(cfg), {'SITE_TOKEN': 'viewer'}, 'project') == f'{QUIET_HEAD}\n\n+++\n\n{TRAIL}'
    assert sorted(tmp_path.iterdir()) == []


#: Every default: `color` grouping, quiet clean threads, and status as the sender (specs/done/scan-thread-senders.md)
SENT = N.Config(state='unused', site='https://site.test', channel='C123', title='Test scans')
GREEN = {'username': 'Test scans · clean', 'icon_emoji': ':white_check_mark:'}
RUNS = {'username': 'Test scans · runs'}
FAILING = {'username': 'Test scans · failing', 'icon_emoji': ':x:'}
#: history(2)'s quiet thread head under its sender: no leading ✅ and title
SENT_HEAD = QUIET_HEAD.replace('✅ **Test scans: ', '**')
F3 = row(3, 'failed', failed_phase='index', error='boom', **ADA)
#: The failure thread F3 opens after history(2)'s quiet thread (its head 3.0)
RED_HEAD = ('**1 consecutive failed run**\n\n'
            'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2) (clean) · [previous thread](https://slack.test/p1.0).\n\n'
            'Latest: [11/04 08:00Z](https://site.test/scans/r3): failed in index: boom.\n\n'
            'Each reply links its scan record. [All scans](https://site.test/scans).')


def sent(slack):
    """Each call since the last, with a post's sender; then forgets them."""
    out = [(c[0], c[1], slack.senders.get(c[1]) if c[0] == 'post' else None, c[-1]) for c in slack.calls]
    slack.calls.clear()
    return out


def test_status_as_the_sender_is_the_default_and_its_names_and_icons_are_fixed_per_kind():
    assert SENT.senders is True
    assert [SENT.sender(k) for k in ('clean', 'issues', 'failed', 'runs')] == [
        GREEN, {'username': 'Test scans · phase issues', 'icon_emoji': ':warning:'}, FAILING, RUNS,
    ]
    assert CFG.sender('clean') is None
    cfg = N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans',
                        emoji={'clean': '🟢', 'failed': ':rotating_light:', 'issues': '🦆'}, icons={'runs': 'https://icons.test/runs.png'}))
    # an override that is a code, or a character with one, is the icon; any other character keeps the stock icon
    assert [cfg.sender(k) for k in ('clean', 'issues', 'failed', 'runs')] == [
        {'username': 'Test scans · clean', 'icon_emoji': ':large_green_circle:'},
        {'username': 'Test scans · phase issues', 'icon_emoji': ':warning:'},
        {'username': 'Test scans · failing', 'icon_emoji': ':rotating_light:'},
        {'username': 'Test scans · runs', 'icon_url': 'https://icons.test/runs.png'},
    ]
    long = replace(SENT, title='T' * 90).sender('failed')
    assert (long, len(long['username'])) == ({'username': 'T' * 69 + '… · failing', 'icon_emoji': ':x:'}, 80)


@pytest.mark.parametrize('raw,message', [
    ({'senders': 'yes'}, 'nominal.senders: true or false'),
    ({'icons': {'nope': 'https://icons.test/a.png'}}, 'nominal.icons: keys among clean, known, issues, failed, running, cancelled, runs'),
    ({'icons': {'runs': 'http://icons.test/a.png'}}, 'nominal.icons: public HTTPS image URLs'),
    ({'badges': 'https://icons.test/{nope}.png'}, r'nominal.badges: an HTTPS URL template over \{outcome\} and \{trigger\}'),
    ({'badges': 'https://icons.test/a.png'}, r'nominal.badges: an HTTPS URL template over \{outcome\} and \{trigger\}'),
])
def test_sender_options_are_checked(raw, message):
    with pytest.raises(ValueError, match=message):
        N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans', **raw))


def test_a_run_replys_sender_is_its_line_and_its_text_the_record_link():
    """Ryan, 2026-11-22: a run reply's first line is its sender, `<stamp> · <duration> · <outcome>`, the outcome its
    icon; the text keeps what a name can't: the record's link, who, the failed phase and its error, the phases with issues
    (Slack's client cuts a long name, 2026-11-26)."""
    runs = [row(1), F3, row(4, issues=[{'phase': 'static-names'}]), row(5, 'cancelled', trigger=None),
            row(6, 'running', finished_ts=None), row(7, 'failed', failed_phase='p' * 90)]
    assert [N.run_post(SENT, r) for r in runs] == [
        (':alarm_clock: [record](https://site.test/scans/r1)', {'username': '11/02 08:00Z · 1m 00s · clean', 'icon_emoji': ':white_check_mark:'}),
        (':ada: [record](https://site.test/scans/r3) · failed in index: boom', {'username': '11/04 08:00Z · 1m 00s · failed', 'icon_emoji': ':x:'}),
        (':alarm_clock: [record](https://site.test/scans/r4) · phase issues: static-names',
         {'username': '11/05 08:00Z · 1m 00s · phase issues', 'icon_emoji': ':warning:'}),
        (':grey_question: [record](https://site.test/scans/r5)', {'username': '11/06 08:00Z · 1m 00s · cancelled', 'icon_emoji': ':no_entry_sign:'}),
        (':alarm_clock: [record](https://site.test/scans/r6)', {'username': '11/07 08:00Z · running', 'icon_emoji': ':hourglass_flowing_sand:'}),
        (':alarm_clock: [record](https://site.test/scans/r7) · failed in ' + 'p' * 90, {'username': '11/08 08:00Z · 1m 00s · failed', 'icon_emoji': ':x:'}),
    ]
    badged = replace(SENT, badges='https://icons.test/run-{outcome}-{trigger}.png')
    assert [N.run_post(badged, r)[1]['icon_url'] for r in runs[:5]] == [
        'https://icons.test/run-clean-schedule.png', 'https://icons.test/run-failed-manual.png', 'https://icons.test/run-issues-schedule.png',
        'https://icons.test/run-cancelled-unknown.png', 'https://icons.test/run-running-schedule.png',
    ]
    assert N.run_post(CFG, runs[1]) == (N.reply(CFG, runs[1]), None)


def test_a_quiet_green_thread_posts_its_head_and_rolling_reply_under_fixed_senders_then_only_edits_them():
    w = Writer(SENT)
    w.run(history(2))
    assert sent(w.slack) == [('post', '1.0', GREEN, SENT_HEAD), ('post', '2.0', RUNS, TRAIL)]
    assert w.saved['head_sender'] == 'Test scans · clean'
    w.run([row(3, 'running', finished_ts=None, **ADA), *history(2)])
    assert sent(w.slack) == [
        ('edit', '2.0', None, f'{TRAIL}\n⏳ :ada: [11/04 08:00Z](https://site.test/scans/r3) · running'),
        ('edit', '1.0', None, SENT_HEAD.replace('Latest 2 runs', 'Running now: [11/04 08:00Z](https://site.test/scans/r3).\n\nLatest 2 runs')),
    ]


R3_EDITS = [
    ('edit', '3.0', None, f'{TRAIL}\n⏳ :ada: [11/04 08:00Z](https://site.test/scans/r3) · running'),
    ('edit', '1.0', None, SENT_HEAD.replace('Latest 2 runs', 'Running now: [11/04 08:00Z](https://site.test/scans/r3).\n\nLatest 2 runs')),
]


def rolling_state(w):
    return {k: w.saved.get(k) for k in ('rolling', 'rolling_sender', 'rolling_retired', 'posted')}


def test_a_rolling_reply_kept_from_before_its_sender_was_recorded_is_posted_again_once_then_edited_in_place():
    """Ryan, 2026-11-23: the runs reply under the app's icon, not 🧾. An edit can't change a post's icon, so a reply whose
    sender isn't recorded (posted before `rolling_sender`) is posted again under today's, then deleted; once."""
    w = Writer(SENT)
    w.run(history(2))
    assert sent(w.slack) == [('post', '1.0', GREEN, SENT_HEAD), ('post', '2.0', RUNS, TRAIL)]
    assert rolling_state(w) == {'rolling': '2.0', 'rolling_sender': RUNS, 'rolling_retired': None, 'posted': {'r1': '2.0', 'r2': '2.0'}}
    del w.saved['rolling_sender']
    w.run(history(2))
    assert sent(w.slack) == [('post', '3.0', RUNS, TRAIL), ('delete', '2.0', None, None)]
    assert rolling_state(w) == {'rolling': '3.0', 'rolling_sender': RUNS, 'rolling_retired': None, 'posted': {'r1': '3.0', 'r2': '3.0'}}
    assert sorted(w.slack.messages_by_id) == ['1.0', '3.0']
    w.run(history(2))
    assert sent(w.slack) == []
    w.run([row(3, 'running', finished_ts=None, **ADA), *history(2)])
    assert sent(w.slack) == R3_EDITS


def test_a_changed_runs_icon_posts_the_rolling_reply_again_and_its_runs_link_the_new_one():
    w = Writer(SENT)
    w.run(history(2))
    state, writes = deepcopy(w.saved), []
    N.link_threads(state, w.slack, writes.append, w.save)
    assert writes == [[('r1', 'https://slack.test/p2.0'), ('r2', 'https://slack.test/p2.0')]]
    w.slack.calls.clear()
    icon = {'username': 'Test scans · runs', 'icon_url': 'https://icons.test/runs.png'}
    w.cfg = replace(SENT, icons=(('runs', 'https://icons.test/runs.png'),))
    w.run(history(2))
    assert sent(w.slack) == [('post', '3.0', icon, TRAIL), ('delete', '2.0', None, None)]
    assert rolling_state(w) == {'rolling': '3.0', 'rolling_sender': icon, 'rolling_retired': None, 'posted': {'r1': '3.0', 'r2': '3.0'}}
    state, writes = deepcopy(w.saved), []
    N.link_threads(state, w.slack, writes.append, w.save)
    assert writes == [[('r1', 'https://slack.test/p3.0'), ('r2', 'https://slack.test/p3.0')]]
    w.run(history(2))
    assert sent(w.slack) == []


def test_an_interrupted_rolling_repost_is_recovered_not_posted_twice_and_the_old_reply_still_goes():
    """The repost's intent is its own (never the old reply's, which recovery would otherwise find), and the old reply
    is held (`rolling_retired`) until it is deleted."""
    w = Writer(SENT)
    w.run(history(2))
    del w.saved['rolling_sender']
    w.slack.calls.clear()
    w.slack.timeout = True
    with pytest.raises(TimeoutError, match='response lost after Slack accepted the post'):
        w.run(history(2))
    assert (w.saved['rolling_retired'], 'rolling' in w.saved, w.saved['pending']['key']) == ('2.0', False, 'rolling')
    w.run(history(2))
    assert sent(w.slack) == [('post', '3.0', RUNS, TRAIL), ('delete', '2.0', None, None)]
    assert rolling_state(w) == {'rolling': '3.0', 'rolling_sender': RUNS, 'rolling_retired': None, 'posted': {'r1': '3.0', 'r2': '3.0'}}
    assert sorted(w.slack.messages_by_id) == ['1.0', '3.0']


def test_a_closed_threads_rolling_reply_is_only_edited_whatever_its_sender():
    """A thread that closes keeps its rolling reply where it stands: its final trail is an edit, never a repost."""
    calls = []
    for legacy in (False, True):
        w = Writer(SENT)
        w.run(history(2))
        if legacy:
            del w.saved['rolling_sender']
        w.slack.calls.clear()
        w.run([F3, *history(2)])
        calls.append(sent(w.slack))
    assert calls[1] == calls[0]
    assert [(c[0], c[1]) for c in calls[1]] == [('edit', '1.0'), ('edit', '2.0'), ('post', '3.0'), ('edit', '1.0'), ('post', '4.0')]


def test_a_rolling_reply_posted_as_the_app_stands_once_senders_are_on_and_one_of_unknown_icon_is_posted_again_once():
    """Only the icon counts (a name alone isn't worth a repost); a reply from before `rolling_sender` was kept could
    carry any icon, so it is posted again once, whatever the configuration."""
    w = Writer(QUIET)
    w.run(history(2))
    assert w.saved['rolling_sender'] is None
    w.slack.calls.clear()
    w.cfg = SENT
    w.run(history(2))
    assert sent(w.slack) == []
    w.cfg = QUIET
    del w.saved['rolling_sender']
    w.run(history(2))
    assert sent(w.slack) == [('post', '3.0', None, TRAIL), ('delete', '2.0', None, None)]
    assert rolling_state(w) == {'rolling': '3.0', 'rolling_sender': None, 'rolling_retired': None, 'posted': {'r1': '3.0', 'r2': '3.0'}}
    w.run(history(2))
    assert sent(w.slack) == []


def red_writer():
    """history(2)'s quiet thread, closed by F3, whose failure thread (3.0) holds its reply (4.0)."""
    w = Writer(SENT)
    w.run(history(2))
    w.slack.calls.clear()
    w.run([F3, *history(2)])
    assert sent(w.slack) == [
        ('edit', '1.0', None, '**2 consecutive clean runs (ended)**\n\n'
                              'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
                              'Ended by [11/04 08:00Z](https://site.test/scans/r3): failed. [All scans](https://site.test/scans).'),
        ('edit', '2.0', None, f'{TRAIL}\n❌ :ada: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s · failed in index: boom'),
        ('post', '3.0', FAILING, RED_HEAD),
        ('edit', '1.0', None, '**2 consecutive clean runs (ended)**\n\n'
                              'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
                              'Ended by [11/04 08:00Z](https://site.test/scans/r3): failed · [next thread](https://slack.test/p3.0). [All scans](https://site.test/scans).'),
        ('post', '4.0', {'username': '11/04 08:00Z · 1m 00s · failed', 'icon_emoji': ':x:'}, ':ada: [record](https://site.test/scans/r3) · failed in index: boom'),
    ]
    assert (w.saved['parent'], w.saved['posted'], w.saved['opener'], w.saved['head_sender']) == ('3.0', {'r3': '4.0'}, 'r3', 'Test scans · failing')
    return w


def test_a_red_threads_run_posts_its_hourglass_reply_then_deletes_it_and_posts_its_outcome():
    w = red_writer()
    w.run([row(4, 'running', finished_ts=None), F3, *history(2)])
    assert sent(w.slack) == [
        ('post', '5.0', {'username': '11/05 08:00Z · running', 'icon_emoji': ':hourglass_flowing_sand:'}, ':alarm_clock: [record](https://site.test/scans/r4)'),
        ('edit', '3.0', None, RED_HEAD.replace('Each reply', 'Running now: [11/05 08:00Z](https://site.test/scans/r4).\n\nEach reply')),
    ]
    w.run([row(4, issues=[{'phase': 'probe'}]), F3, *history(2)])
    assert sent(w.slack) == [
        ('delete', '5.0', None, None),
        ('post', '6.0', {'username': '11/05 08:00Z · 1m 00s · phase issues', 'icon_emoji': ':warning:'},
         ':alarm_clock: [record](https://site.test/scans/r4) · phase issues: probe'),
        ('edit', '3.0', None, '**2 consecutive runs failed or with phase issues**\n\n'
                              'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2) (clean) · [previous thread](https://slack.test/p1.0).\n\n'
                              'Latest: [11/05 08:00Z](https://site.test/scans/r4): phase issues: probe.\n\n'
                              'Each reply links its scan record. [All scans](https://site.test/scans).'),
    ]
    assert ('running' in w.saved, w.saved['posted']) == (False, {'r3': '4.0', 'r4': '6.0'})
    # the run that opened the thread links its head; the others their replies
    state, writes = deepcopy(w.saved), []
    N.link_threads(state, w.slack, writes.append, w.save)
    assert writes == [[('r3', 'https://slack.test/p3.0'), ('r4', 'https://slack.test/p6.0')]]


def test_an_interrupted_repost_posts_the_outcome_once():
    w = red_writer()
    w.run([row(4, 'running', finished_ts=None), F3, *history(2)])
    w.slack.calls.clear()
    w.slack.timeout = True
    with pytest.raises(TimeoutError, match='response lost after Slack accepted the post'):
        w.run([row(4, 'failed'), F3, *history(2)])
    w.run([row(4, 'failed'), F3, *history(2)])
    assert [(c[0], c[1]) for c in w.slack.calls] == [('delete', '5.0'), ('post', '6.0'), ('edit', '3.0')]
    assert (w.saved['posted'], 'pending' in w.saved, 'running' in w.saved) == ({'r3': '4.0', 'r4': '6.0'}, False, False)


def test_a_cancelled_runs_hourglass_reply_in_a_red_thread_is_posted_again_as_cancelled():
    w = red_writer()
    w.run([row(4, 'running', finished_ts=None), F3, *history(2)])
    w.slack.calls.clear()
    w.run([row(4, 'cancelled'), F3, *history(2)])
    assert sent(w.slack) == [
        ('delete', '5.0', None, None),
        ('post', '6.0', {'username': '11/05 08:00Z · 1m 00s · cancelled', 'icon_emoji': ':no_entry_sign:'}, ':alarm_clock: [record](https://site.test/scans/r4)'),
        ('edit', '3.0', None, RED_HEAD),
    ]
    assert (w.saved['relink'], 'running' in w.saved) == ({'r4': '6.0'}, False)
    state, writes = deepcopy(w.saved), []
    N.link_threads(state, w.slack, writes.append, w.save)
    assert writes == [[('r3', 'https://slack.test/p3.0'), ('r4', 'https://slack.test/p6.0')]]
    assert w.saved.get('relink') is None


def test_a_red_threads_run_that_ends_clean_leaves_nothing_there_and_heads_the_new_green_thread():
    w = red_writer()
    w.run([row(4, 'running', finished_ts=None), F3, *history(2)])
    w.slack.calls.clear()
    w.run([row(4), F3, *history(2)])
    assert sent(w.slack) == [
        ('edit', '3.0', None, '**1 consecutive failed run (ended)**\n\n'
                              'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2); last [11/04 08:00Z](https://site.test/scans/r3).\n\n'
                              'Ended by [11/05 08:00Z](https://site.test/scans/r4): clean. [All scans](https://site.test/scans).'),
        ('post', '6.0', GREEN, '**1 consecutive clean run**\n\n'
                               'Since 11/05 08:00Z after [2026-11-04T0800](https://site.test/scans/r3) · [previous thread](https://slack.test/p3.0).\n\n'
                               'Latest completed: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s.\n\n'
                               'Latest 1 run: 1 scheduled / 0 manual. One reply lists the runs, each linking its scan record. [All scans](https://site.test/scans).'),
        ('edit', '3.0', None, '**1 consecutive failed run (ended)**\n\n'
                              'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2); last [11/04 08:00Z](https://site.test/scans/r3).\n\n'
                              'Ended by [11/05 08:00Z](https://site.test/scans/r4): clean · [next thread](https://slack.test/p6.0). [All scans](https://site.test/scans).'),
        ('post', '7.0', RUNS, '✅ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · 1m 00s'),
        ('delete', '5.0', None, None),
    ]
    state, writes = deepcopy(w.saved), []
    N.link_threads(state, w.slack, writes.append, w.save)
    assert writes == [[('r4', 'https://slack.test/p6.0')]]


def test_a_clean_groupings_failure_deletes_its_hourglass_reply_and_links_its_alert(monkeypatch):
    w = Writer(replace(SENT, group='clean', quiet=False))
    w.run([row(3, 'running', finished_ts=None), *history(2)])
    w.slack.calls.clear()
    monkeypatch.setattr(w.slack, 'alerts', {'https://site.test/scans/r3': '9.0'})
    w.run([row(3, 'failed'), *history(2)])
    assert sent(w.slack) == [
        ('edit', '1.0', None, '**2 consecutive clean runs (ended)**\n\n'
                              'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
                              'Ended by [11/04 08:00Z](https://site.test/scans/r3): failed. [All scans](https://site.test/scans).'),
        ('delete', '4.0', None, None),
    ]
    state, writes = deepcopy(w.saved), []
    N.link_threads(state, w.slack, writes.append, w.save)
    assert writes == [[('r1', 'https://slack.test/p2.0'), ('r2', 'https://slack.test/p3.0'), ('r3', 'https://slack.test/p9.0')]]


def test_a_head_posted_before_senders_keeps_its_full_text():
    """A thread opened as the app (state with no `head_sender`) is edited in its own words: its head says the title."""
    w = Writer(QUIET)
    w.run(history(2))
    w.cfg = SENT
    w.slack.calls.clear()
    w.run([row(3), *history(2)])
    assert sent(w.slack) == [
        ('edit', '2.0', None, f'{TRAIL}\n✅ :alarm_clock: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s'),
        ('edit', '1.0', None, '✅ **Test scans: 3 consecutive clean runs**\n\n'
                              'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0).\n\n'
                              'Latest completed: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s.\n\n'
                              'Latest 3 runs: 3 scheduled / 0 manual. One reply lists the runs, each linking its scan record. [All scans](https://site.test/scans).'),
    ]


def test_a_preview_shows_each_posts_sender(tmp_path, monkeypatch):
    import json

    from disky_cloud import probe

    cfg = replace(SENT, state=str(tmp_path / 'state'), quiet=False)
    monkeypatch.setattr(probe, 'http_fetch', lambda *args: lambda path: SimpleNamespace(status=200, body=json.dumps(dict(configured=True, runs=history(2)))))
    assert N.run(asdict(cfg), {'SITE_TOKEN': 'viewer'}, 'project').split('\n\n+++\n\n') == [
        '[:white_check_mark: Test scans · clean]\n' + SENT_HEAD.replace('One reply lists the runs, each linking', 'Each reply links'),
        '[:white_check_mark: 11/02 08:00Z · 1m 00s · clean]\n:alarm_clock: [record](https://site.test/scans/r1)',
        '[:white_check_mark: 11/03 08:00Z · 1m 00s · clean]\n:alarm_clock: [record](https://site.test/scans/r2)',
    ]


def test_a_deferred_append_leaves_a_run_clean_and_says_so():
    """#82: a compaction holding the interval store defers the scan's append (a later run's takes it); the run stays in
    its clean thread, its reply (and its sender) naming what was deferred. Any other issue beside it still counts."""
    cfg = replace(CFG, group='color')
    d = {'phase': 'interval-store', 'outcome': 'deferred', 'recovery': None}
    other = {'phase': 'warm-cache', 'outcome': 'failed', 'recovery': None}
    assert [N.grade(r) for r in [row(1, issues=[d]), row(1, issues=[d, other]), row(1, 'failed', issues=[d])]] == ['clean', 'issues', 'failed']
    assert N.segment(cfg, [row(3), row(2, issues=[d]), row(1)]) == ('clean', [row(3), row(2, issues=[d]), row(1)], None)
    assert N.reply(cfg, row(2, issues=[d])) == '✅ :alarm_clock: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s · deferred: interval-store'
    assert N.reply(cfg, row(2, issues=[d, other])) == '⚠️ :alarm_clock: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s · phase issues: warm-cache'
    assert N.signature(row(2, issues=[d, other])) == 'issues:warm-cache'
    assert N.run_sender(SENT, row(2, issues=[d])) == {
        'username': '11/03 08:00Z · 1m 00s · clean · deferred: interval-store', 'icon_emoji': ':white_check_mark:'}


#: Two status card URLs as the site's `/api/scan-runs/card-url` signs them (`/og/deploy.png`, open question #87)
CARD1 = 'https://site.test/og/deploy.png?v=0123456789ab&sig=AB0123456789'
CARD2 = 'https://site.test/og/deploy.png?v=ba9876543210&sig=AB0123456789'


def card_line(url, at):
    """A head's status card: its trailing image line (thrds posts it as an `image` block), as of the run at `at`."""
    return f'\n\n![Test scans status card: its latest scan runs by step and 30 days of size, cost and run time, as of the {at} run]({url})'


def test_the_card_url_is_taken_only_as_the_sites_signed_status_card(capsys):
    answers = [
        (200, f'{{"url": "{CARD1}", "v": "0123456789ab", "expires": 1796083200}}'.encode()),
        (404, b'{"error": "no scan run card-url"}'),
        (503, b'{"error": "card URLs not configured (SESSION_SECRET unset)"}'),
        (0, b''),
        (200, b'{"configured": true, "runs": []}'),
        (200, b'<html>'),
        (200, b'{"url": "https://other.test/og/deploy.png?v=1&sig=2"}'),
        (200, f'{{"url": "{CARD1})"}}'.encode()),
        (200, b'{"url": "https://site.test/og/map.png?sig=2"}'),
    ]
    assert [N.card_url(QUIET, status, body) for status, body in answers] == [CARD1, *[None] * 8]
    assert capsys.readouterr().err.split('\n') == [
        'nominal: no status card (card-url HTTP 404)',
        'nominal: no status card (card-url HTTP 503)',
        'nominal: no status card (card-url HTTP 0)',
        'nominal: no status card (card-url answered KeyError)',
        'nominal: no status card (card-url answered JSONDecodeError)',
        'nominal: no status card (card-url answered another URL)',
        'nominal: no status card (card-url answered another URL)',
        'nominal: no status card (card-url answered another URL)',
        '',
    ]


def test_the_card_is_asked_for_the_threads_store_in_its_colour_and_can_be_turned_off():
    assert N.card_query(QUIET) == {'store': 'primary'}
    assert N.card_query(replace(QUIET, store='meta', color='#EA4335')) == {'store': 'meta', 'color': 'EA4335'}
    assert (QUIET.card, QUIET.color) == (True, None)
    with pytest.raises(ValueError, match='nominal.color: #rrggbb'):
        replace(QUIET, color='red')
    with pytest.raises(ValueError, match='nominal.card: true or false'):
        N.config({**asdict(QUIET), 'card': 'yes'})


def test_a_head_takes_the_card_as_its_trailing_image_unless_too_long_to_sit_beside_one():
    r2 = row(2)
    assert N.with_card(QUIET, QUIET_HEAD, CARD1, r2) == QUIET_HEAD + card_line(CARD1, '11/03 08:00Z')
    assert N.with_card(QUIET, QUIET_HEAD, None, r2) == QUIET_HEAD
    long = 'x' * (N.CARD_BODY_MAX + 1)
    assert N.with_card(QUIET, long, CARD1, r2) == long
    # nothing in the alt text ends the image line early
    assert N.with_card(replace(QUIET, title='[Test] scans'), 'head', CARD1, r2) == (
        f'head\n\n![Test scans status card: its latest scan runs by step and 30 days of size, cost and run time, as of the 11/03 08:00Z run]({CARD1})')


def test_an_open_head_carries_the_status_card_and_a_closed_one_drops_it():
    """#87 phase 2: the open thread's head shows the deployment's status card (the site's signed `/og/deploy.png`), edited
    in when the card's URL changes (a new run: a new `v`); the head a thread closes with carries none, since its URL
    expires after a week."""
    w = Writer(QUIET)

    def report(rows, card):
        return N.converge(w.cfg, rows, deepcopy(w.saved), w.slack, w.save, lambda: None, now=lambda: 1000, card=card)

    report(history(2), CARD1)
    assert bodies(w.slack) == [('post', '1.0', QUIET_HEAD + card_line(CARD1, '11/03 08:00Z')), ('post', '2.0', TRAIL)]
    w.slack.calls.clear()
    # nothing new: the same URL, nothing edited
    report(history(2), CARD1)
    assert w.slack.calls == []
    # a new card URL alone: the head edited to it
    report(history(2), CARD2)
    assert bodies(w.slack) == [('edit', '1.0', QUIET_HEAD + card_line(CARD2, '11/03 08:00Z'))]
    w.slack.calls.clear()
    f3 = row(3, 'failed', failed_phase='index', error='boom', **ADA)
    report([f3, *history(2)], CARD1)
    failed = '❌ :ada: [11/04 08:00Z](https://site.test/scans/r3) · 1m 00s · failed in index: boom'
    closed = ('✅ **Test scans: 2 consecutive clean runs (ended)**\n\n'
              'Since 11/02 08:00Z after [2026-11-01T0800](https://site.test/scans/r0); last [11/03 08:00Z](https://site.test/scans/r2).\n\n'
              'Ended by [11/04 08:00Z](https://site.test/scans/r3): failed')
    assert bodies(w.slack) == [
        ('edit', '1.0', f'{closed}. [All scans](https://site.test/scans).'),
        ('edit', '2.0', f'{TRAIL}\n{failed}'),
        ('post', '3.0', '❌ **Test scans: 1 consecutive failed run**\n\n'
                        'Since 11/04 08:00Z after [2026-11-03T0800](https://site.test/scans/r2) (clean) · [previous thread](https://slack.test/p1.0).\n\n'
                        'Latest: [11/04 08:00Z](https://site.test/scans/r3): failed in index: boom.\n\n'
                        'Each reply links its scan record. [All scans](https://site.test/scans).' + card_line(CARD1, '11/04 08:00Z')),
        ('edit', '1.0', f'{closed} · [next thread](https://slack.test/p3.0). [All scans](https://site.test/scans).'),
        ('post', '4.0', failed),
    ]


def test_a_preview_shows_the_heads_card_and_asks_the_site_for_it(tmp_path, monkeypatch):
    import json

    from disky_cloud import probe

    asked = []

    def fetch(path):
        asked.append(path)
        if path.startswith('/api/scan-runs/card-url?'):
            return SimpleNamespace(status=200, body=json.dumps({'url': CARD1}).encode())
        return SimpleNamespace(status=200, body=json.dumps(dict(configured=True, runs=history(2))))
    monkeypatch.setattr(probe, 'http_fetch', lambda *args: fetch)
    cfg = replace(QUIET, state=str(tmp_path / 'state'), color='#4C5FF0')
    assert N.run(asdict(cfg), {'SITE_TOKEN': 'viewer'}, 'project') == f'{QUIET_HEAD}{card_line(CARD1, "11/03 08:00Z")}\n\n+++\n\n{TRAIL}'
    assert asked == ['/api/scan-runs?store=primary&emoji=1', '/api/scan-runs/card-url?store=primary&color=4C5FF0']
    asked.clear()
    assert N.run(asdict(replace(cfg, card=False)), {'SITE_TOKEN': 'viewer'}, 'project') == f'{QUIET_HEAD}\n\n+++\n\n{TRAIL}'
    assert asked == ['/api/scan-runs?store=primary&emoji=1']


# Monthly threads (specs/admin-monthly-thread.md, `Config.monthly`)

MONTHLY = replace(SENT, monthly=True)
#: November 2026's end: its last report, or December's first, closes it
END = int(N.month_end('2026-11'))
F1 = row(1, 'failed', failed_phase='index', error='boom')


def week(monday):
    """A weekly runs reply's sender: its ISO week's Monday, under the app's own icon."""
    return {'username': f'wk of {monday} · runs'}


#: `history(2)`'s clean runs in their week's reply (`week_text`; `TRAIL` in a status thread): a line a day, the first
#: after r0's failure saying so
WEEK_TRAIL = ('✅ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s · cleared\n'
              '✅ :alarm_clock: [11/03 08:00Z](https://site.test/scans/r2) 1m 00s')


class Site:
    """The site's `POST /api/scan-runs/month-op` over the ledger `rows` as of `now`, as `MonthOp`: a status line (an open
    month's only), the month's run count and runs going, the months either side linked as the route's `linkLine`
    writes them (`digest.month_links`), and an open month's card."""

    def __init__(self):
        self.rows, self.now, self.calls = [], 0, []

    def __call__(self, month, prev_url, next_url):
        from datetime import date

        from disky_cloud.digest import month_links

        self.calls.append((month, prev_url, next_url))
        runs = [r for r in self.rows if N.month_of(r) == month]
        going = sum(N.live(r) for r in runs)
        closed = self.now >= N.month_end(month)
        count = f"{N.month_name(month).split()[0] if closed else 'This month'}: {len(runs)} runs" + (f' · {going} running' if going else '')
        links = month_links(date(int(month[:4]), int(month[5:]), 1), prev_url, next_url)
        return '\n'.join([*([] if closed else ['status']), count, *([links] if links else [])]), None if closed else CARD1


class Monthly:
    """A whole monthly report (`converge_monthly`, then `finish_report`) over the fake Slack (`Pins` unless given) and the
    fake site, at a given time."""

    def __init__(self, cfg=MONTHLY, slack=None, saved=None):
        self.cfg, self.slack, self.site = cfg, slack or Pins(), Site()
        self.saved = deepcopy(saved) if saved else {'namespace': cfg.namespace}

    def save(self, value):
        self.saved = deepcopy(value)

    def run(self, rows, at, accepted=()):
        self.site.rows, self.site.now = rows, at
        state = N.converge_monthly(self.cfg, rows, deepcopy(self.saved), self.slack, self.save, lambda: None, self.site, now=lambda: at,
                                   accepted=accepted)
        N.finish_report(state, self.save)
        return state


def thread(slack):
    """Each call since the last, then forgets them: a post as `(post, ts, parent, sender, text, broadcast)`, an edit as
    `(edit, ts, text)`, a delete as `(delete, ts, None)`, a pin as `(pin, ts)`."""
    out = [('post', c[1], c[2], slack.senders[c[1]], c[3], slack.messages_by_id.get(c[1], {}).get('broadcast', False)) if c[0] == 'post'
           else tuple(c) for c in slack.calls]
    slack.calls.clear()
    return out


def as_pins(slack, *pinned):
    """`slack`'s messages in a `Pins` fake, with `pinned` pinned."""
    out = Pins()
    out.messages_by_id, out.deleted, out.senders, out.pinned = slack.messages_by_id, slack.deleted, slack.senders, list(pinned)
    return out


def test_monthly_is_off_by_default_and_must_be_a_boolean():
    assert (SENT.monthly, MONTHLY.monthly) == (False, True)
    with pytest.raises(ValueError, match='nominal.monthly: true or false'):
        N.config(dict(state='unused', site='https://site.test', channel='C123', title='Test scans', monthly='yes'))


def test_months_and_iso_weeks():
    assert [N.month_of(row(0)), N.month_of(row(30)), N.prior('2026-01'), N.following('2026-12'), N.month_name('2026-11')] == [
        '2026-11', '2026-12', '2025-12', '2027-01', 'November 2026']
    assert (END, int(N.month_end('2026-12'))) == (int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()),
                                                 int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()))
    # 11/01 is a Sunday: its ISO week began in October
    assert [(N.week_of(row(i)), N.week_label(N.week_of(row(i)))) for i in (0, 1, 7, 8, 29, 30)] == [
        ('2026-W44', 'wk of 10/26'), ('2026-W45', 'wk of 11/02'), ('2026-W45', 'wk of 11/02'), ('2026-W46', 'wk of 11/09'),
        ('2026-W49', 'wk of 11/30'), ('2026-W49', 'wk of 11/30')]


def test_a_month_thread_opens_on_its_first_run_and_keeps_a_reply_a_week_and_a_failure_opens_its_channel_issue():
    """The month's first report posts its OP (under `<title> · runs`, the card under it) and its week's runs reply; each
    later report edits them. A failure gets no reply of its own (specs/admin-channel-issues.md): its line in its week's
    reply, and one top-level message in the channel for its issue, which the OP lists above the site's text."""
    m = Monthly()
    m.run([row(0, 'running', finished_ts=None)], T0 + 10)
    assert thread(m.slack) == [
        ('post', '1.0', None, RUNS, 'status\nThis month: 1 runs · 1 running' + card_line(CARD1, '11/01 08:00Z'), False),
        ('post', '2.0', '1.0', week('10/26'), '⏳ :alarm_clock: [11/01 08:00Z](https://site.test/scans/r0) · running', False),
    ]
    # the OP is asked for twice: to post it, then as every open month's is each report (unchanged here: no edit)
    assert m.site.calls == [('2026-11', None, None), ('2026-11', None, None)]
    m.run([row(0)], T0 + 120)
    assert thread(m.slack) == [
        ('edit', '2.0', '✅ :alarm_clock: [11/01 08:00Z](https://site.test/scans/r0) 1m 00s'),
        ('edit', '1.0', 'status\nThis month: 1 runs' + card_line(CARD1, '11/01 08:00Z')),
    ]
    m.run([row(1, 'running', finished_ts=None), row(0)], T0 + 86400 + 10)
    assert thread(m.slack) == [
        ('post', '3.0', '1.0', week('11/02'), '⏳ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) · running', False),
        ('edit', '1.0', 'status\nThis month: 2 runs · 1 running' + card_line(CARD1, '11/02 08:00Z')),
    ]
    writes = []
    N.link_threads(m.saved, m.slack, writes.append, m.save)
    assert writes == [[('r0', 'https://slack.test/p2.0'), ('r1', 'https://slack.test/p3.0')]]
    m.run([F1, row(0)], T0 + 86400 + 120)
    issue = ('**index** failed: boom · since [11/02 08:00Z](https://site.test/scans/r1) · 1 run · '
             '[details](https://slack.test/p3.0)')
    op = '❌ Open: [index](https://slack.test/p4.0) failed: boom · since 11/02 08:00Z (1 run)\n\nstatus\nThis month: 2 runs'
    assert thread(m.slack) == [
        ('edit', '3.0', '❌ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s · failed in index: boom'),
        ('post', '4.0', None, {'username': 'Test scans · failing', 'icon_emoji': ':x:'}, issue, False),
        ('edit', '1.0', op + card_line(CARD1, '11/02 08:00Z')),
    ]
    assert m.saved == {
        'namespace': MONTHLY.namespace, 'since': T0 + 10, 'clean_since': T0 + 10, 'posted': {'r0': '2.0', 'r1': '3.0'}, 'linked': {'r0': '2.0', 'r1': '3.0'},
        'months': {'2026-11': {
            'op_ts': '1.0', 'op_url': 'https://slack.test/p1.0', 'op_text': op, 'op_card': True,
            'prev_url': None, 'next_url': None,
            'weeks': {'2026-W44': '2.0', '2026-W45': '3.0'},
            'week_bodies': {'2026-W44': '✅ :alarm_clock: [11/01 08:00Z](https://site.test/scans/r0) 1m 00s',
                            '2026-W45': '❌ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s · failed in index: boom'},
            'week_urls': {'2026-W45': 'https://slack.test/p3.0'}, 'details': {'r0': [], 'r1': []},
        }},
        'issues': {'index': {'ts': '4.0', 'body': issue, 'url': 'https://slack.test/p4.0', 'kind': 'failed'}}, 'unfolded': {},
    }
    # every run's link is its week's reply: none moved
    N.link_threads(m.saved, m.slack, writes.append, m.save)
    assert writes[1:] == []
    # nothing new: no Slack writes
    m.run([F1, row(0)], T0 + 86400 + 120)
    assert thread(m.slack) == []


def test_an_issue_is_one_channel_message_edited_as_runs_repeat_it_and_deleted_once_it_resolves():
    """An issue (`open_issues`, by phase) is one top-level message: a later run failing the same way edits it (its run
    count, the latest run); a run that succeeds without it deletes it, and any new issue gets a message of its own; a
    clean run clears them all, and with them the OP's list. Nothing is ever broadcast."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    m.run([F1, row(0)], T0 + 86400 + 120)
    thread(m.slack)
    f2 = row(2, 'failed', failed_phase='index', error='boom again')
    m.run([f2, F1, row(0)], T0 + 2 * 86400 + 120)
    lines = ['❌ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s · failed in index: boom',
             '❌ :alarm_clock: [11/03 08:00Z](https://site.test/scans/r2) 1m 00s · failed in index: boom again']
    assert thread(m.slack) == [
        ('edit', '3.0', '\n'.join(lines)),
        ('edit', '4.0', '**index** failed: boom again · since [11/02 08:00Z](https://site.test/scans/r1) · 2 runs, latest '
                        '[11/03 08:00Z](https://site.test/scans/r2) · [details](https://slack.test/p3.0)'),
        ('edit', '1.0', '❌ Open: [index](https://slack.test/p4.0) failed: boom again · since 11/02 08:00Z (2 runs)\n\nstatus\nThis month: 3 runs'
                        + card_line(CARD1, '11/03 08:00Z')),
    ]
    f3 = row(3, issues=[{'phase': 'probe', 'outcome': 'failed', 'detail': '4 failed'}])
    m.run([f3, f2, F1, row(0)], T0 + 3 * 86400 + 120)
    lines.append('⚠️ :alarm_clock: [11/04 08:00Z](https://site.test/scans/r3) 1m 00s · phase issues: probe')
    assert thread(m.slack) == [
        ('edit', '3.0', '\n'.join(lines)),
        ('post', '5.0', None, {'username': 'Test scans · phase issues', 'icon_emoji': ':warning:'},
         '**probe** failed: 4 failed · since [11/04 08:00Z](https://site.test/scans/r3) · 1 run · [details](https://slack.test/p3.0)', False),
        ('delete', '4.0', None),
        ('edit', '1.0', '⚠️ Open: [probe](https://slack.test/p5.0) failed: 4 failed · since 11/04 08:00Z (1 run)\n\nstatus\nThis month: 4 runs'
                        + card_line(CARD1, '11/04 08:00Z')),
    ]
    m.run([row(4), f3, f2, F1, row(0)], T0 + 4 * 86400 + 120)
    lines.append('✅ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) 1m 00s · cleared')
    assert thread(m.slack) == [
        ('edit', '3.0', '\n'.join(lines)),
        ('delete', '5.0', None),
        ('edit', '1.0', 'status\nThis month: 5 runs' + card_line(CARD1, '11/05 08:00Z')),
    ]
    assert m.saved['issues'] == {}
    m.run([row(4), f3, f2, F1, row(0)], T0 + 4 * 86400 + 120)
    assert thread(m.slack) == []


def test_an_issue_opens_on_its_runs_own_alert_and_its_lines_go_under_its_line():
    """A run's steps' alerts (top-level, posted while it ran) become its issues' messages, each the one about its phase
    and of its kind (so a discussion under it stays about it), their lines under the run's line in its week's reply; each
    is then the report's own message, no longer the run's alert. Resolved, an issue whose message has replies is struck
    through and kept; one without is deleted."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    thread(m.slack)
    link = 'https://site.test/scans/r1'
    probe = m.slack.top_alert(link, f'*⚠️ Test scans 2026-11-02T0800*\nprobe failed (exit 1): 4 failed\n<https://logs.test/u1|task logs> · <{link}|scan>',
                              step_alert('⚠️ Test scans 2026-11-02T0800', ('probe failed (exit 1): 4 failed', 'https://logs.test/u1')))
    digest = m.slack.top_alert(link, f'*⚠️ Test scans 2026-11-02T0800*\ndigest failed (exit 1): msg_too_long\n<https://logs.test/u2|task logs> · <{link}|scan>',
                               step_alert('⚠️ Test scans 2026-11-02T0800', ('digest failed (exit 1): msg_too_long', 'https://logs.test/u2')), replies=1)
    assert (probe, digest) == ('3.0', '4.0')
    r1 = row(1, issues=[{'phase': 'digest', 'outcome': 'failed', 'detail': 'msg_too_long'}, {'phase': 'probe', 'outcome': 'failed', 'detail': '4 failed'}])
    m.run([r1, row(0)], T0 + 86400 + 120)
    probe_line = 'probe failed (exit 1): 4 failed · [task logs](https://logs.test/u1)'
    digest_line = 'digest failed (exit 1): msg_too_long · [task logs](https://logs.test/u2)'
    head = '⚠️ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s · phase issues: digest, probe'
    since = 'since [11/02 08:00Z](https://site.test/scans/r1) · 1 run · [details](https://slack.test/p5.0)'
    assert thread(m.slack) == [
        ('post', '5.0', '1.0', week('11/02'), f'{head}\n↳ {probe_line}\n↳ {digest_line}', False),
        ('edit', '4.0', f'**digest** failed: msg_too_long · {since}\n{digest_line}'),
        ('edit', '3.0', f'**probe** failed: 4 failed · {since}\n{probe_line}'),
        ('edit', '1.0', '⚠️ Open: [digest](https://slack.test/p4.0) failed: msg_too_long · since 11/02 08:00Z (1 run)\n'
                        '⚠️ Open: [probe](https://slack.test/p3.0) failed: 4 failed · since 11/02 08:00Z (1 run)\n\n'
                        'status\nThis month: 2 runs' + card_line(CARD1, '11/02 08:00Z')),
    ]
    assert (m.saved['months']['2026-11']['details'], m.saved['unfolded']) == ({'r0': [], 'r1': [probe_line, digest_line]}, {})
    assert (m.slack.alert_messages(link, 0), {k: v['kind'] for k, v in m.saved['issues'].items()}) == ([], {'digest': 'issues', 'probe': 'issues'})
    # someone replied under the digest issue: resolving keeps it, struck through
    m.slack.messages_by_id['9.0'] = dict(ts='9.0', parent='4.0', operation=None, text='looking', bot_id='U9', sender=None)
    m.run([row(2), r1, row(0)], T0 + 2 * 86400 + 120)
    assert [c for c in thread(m.slack) if c[1] in ('3.0', '4.0')] == [
        ('edit', '4.0', f'~**digest** failed: msg_too_long · {since}~\n✅ resolved [11/03 08:00Z](https://site.test/scans/r2)'),
        ('delete', '3.0', None),
    ]


BUCKET_CHECK = {'phase': 'bucket-check', 'outcome': 'failed', 'detail': 'ListBuckets'}


def test_a_run_whose_warning_was_held_is_counted_on_its_issue_which_keeps_its_lines():
    """A run repeating an open issue, its warning held (`defers_warning`: no alert of its own), edits the issue's message
    to count it and name it latest, and the message keeps the lines it had (the run has none about it)."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    thread(m.slack)
    link = 'https://site.test/scans/r1'
    alert = m.slack.top_alert(link, f'bucket-check failed (exit 1): ListBuckets · <https://logs.test/u1|task logs>\n<{link}|scan>',
                              step_alert('⚠️ Test scans 2026-11-02T0800', ('bucket-check failed (exit 1): ListBuckets', 'https://logs.test/u1'),
                                         sender='Test scans 2026-11-02T0800'))
    r1 = row(1, issues=[BUCKET_CHECK])
    m.run([r1, row(0)], T0 + 86400 + 120)
    thread(m.slack)
    line = 'bucket-check failed (exit 1): ListBuckets · [task logs](https://logs.test/u1)'
    r2 = row(2, issues=[BUCKET_CHECK])
    m.run([r2, r1, row(0)], T0 + 2 * 86400 + 120)
    head = '⚠️ :alarm_clock: [{} 08:00Z](https://site.test/scans/{}) 1m 00s · phase issues: bucket-check'
    assert thread(m.slack) == [
        ('edit', '4.0', f"{head.format('11/02', 'r1')}\n↳ {line}\n{head.format('11/03', 'r2')}"),
        ('edit', alert, f'**bucket-check** failed: ListBuckets · since [11/02 08:00Z]({link}) · 2 runs, latest '
                        f'[11/03 08:00Z](https://site.test/scans/r2) · [details](https://slack.test/p4.0)\n{line}'),
        ('edit', '1.0', f'⚠️ Open: [bucket-check](https://slack.test/p{alert}) failed: ListBuckets · since 11/02 08:00Z (2 runs)\n\n'
                        'status\nThis month: 3 runs' + card_line(CARD1, '11/03 08:00Z')),
    ]
    assert m.saved['issues']['bucket-check']['ts'] == alert


@pytest.mark.parametrize('replies, left', [(0, ('delete', '3.0', None)), (2, ('edit', '3.0', '↪ in the [month thread](https://slack.test/p4.0)'))])
def test_a_failure_never_takes_over_a_warnings_post(replies, left):
    """cw 2026-12-09: a run's only alert was its `bucket-check` warning, and the report edited it into the run's failure:
    ⚠️ in its sender, ❌ in its text, and nobody notified. A failure posts under its own ❌ sender; the warning, about no
    open issue, goes (with replies: a pointer, its title its sender's to say)."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    thread(m.slack)
    link = 'https://site.test/scans/r1'
    m.slack.top_alert(link, f'bucket-check failed (exit 1): ListBuckets · <https://logs.test/u1|task logs>\n<{link}|scan>',
                      step_alert('⚠️ Test scans 2026-11-02T0800', ('bucket-check failed (exit 1): ListBuckets', 'https://logs.test/u1'),
                                 sender='Test scans 2026-11-02T0800'), replies=replies)
    m.run([F1, row(0)], T0 + 86400 + 120)
    line = 'bucket-check failed (exit 1): ListBuckets · [task logs](https://logs.test/u1)'
    assert thread(m.slack) == [
        ('post', '4.0', '1.0', week('11/02'), f'❌ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s · failed in index: boom\n↳ {line}', False),
        ('post', '5.0', None, {'username': 'Test scans · failing', 'icon_emoji': ':x:'},
         f'**index** failed: boom · since [11/02 08:00Z]({link}) · 1 run · [details](https://slack.test/p4.0)\n{line}', False),
        left,
        ('edit', '1.0', '❌ Open: [index](https://slack.test/p5.0) failed: boom · since 11/02 08:00Z (1 run)\n\nstatus\nThis month: 2 runs'
                        + card_line(CARD1, '11/02 08:00Z')),
    ]


def test_a_failed_runs_other_issues_are_warnings_and_keep_their_own_alert():
    """A run that failed in one phase and only warned in another opens two issues, each of its own kind: ❌ for the phase
    it failed in, ⚠️ for the other, on that step's own alert."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    thread(m.slack)
    link = 'https://site.test/scans/r1'
    m.slack.top_alert(link, f'bucket-check failed (exit 1)\n<{link}|scan>', step_alert('⚠️ s', ('bucket-check failed (exit 1)', 'https://logs.test/u1'), sender='s'))
    m.run([row(1, 'failed', failed_phase='index', error='boom', issues=[BUCKET_CHECK]), row(0)], T0 + 86400 + 120)
    since = f'since [11/02 08:00Z]({link}) · 1 run · [details](https://slack.test/p4.0)'
    assert [c for c in thread(m.slack) if c[1] not in ('1.0', '4.0')] == [
        ('post', '5.0', None, {'username': 'Test scans · failing', 'icon_emoji': ':x:'}, f'**index** failed: boom · {since}', False),
        ('edit', '3.0', f'**bucket-check** failed: ListBuckets · {since}\nbucket-check failed (exit 1) · [task logs](https://logs.test/u1)'),
    ]
    assert m.slack.messages_by_id['1.0']['text'].split('\n')[:2] == [
        '❌ Open: [index](https://slack.test/p5.0) failed: boom · since 11/02 08:00Z (1 run)',
        '⚠️ Open: [bucket-check](https://slack.test/p3.0) failed: ListBuckets · since 11/02 08:00Z (1 run)']


@pytest.mark.parametrize('replied', [False, True])
def test_an_issue_whose_kind_changes_is_posted_again_under_its_new_sender(replied):
    """A phase that warned in one run and failed the next: its ⚠️ post can't become ❌ (Slack fixes a sender), so the issue
    posts again under ❌ and the old post goes (with replies: a pointer)."""
    m = Monthly()
    r1 = row(1, issues=[{'phase': 'index', 'outcome': 'failed', 'detail': 'slow'}])
    m.run([r1, row(0)], T0 + 86400 + 120)
    assert [(c[1], c[3]) for c in thread(m.slack) if c[2] is None] == [
        ('1.0', RUNS), ('4.0', {'username': 'Test scans · phase issues', 'icon_emoji': ':warning:'})]
    if replied:
        m.slack.messages_by_id['9.0'] = dict(ts='9.0', parent='4.0', operation=None, text='looking', bot_id='U9', sender=None)
    f2 = row(2, 'failed', failed_phase='index', error='boom')
    m.run([f2, r1, row(0)], T0 + 2 * 86400 + 120)
    new = '6.0' if replied else '5.0'
    assert [c for c in thread(m.slack) if c[1] in ('4.0', new)] == [
        ('post', new, None, {'username': 'Test scans · failing', 'icon_emoji': ':x:'},
         '**index** failed: boom · since [11/02 08:00Z](https://site.test/scans/r1) · 2 runs, latest [11/03 08:00Z](https://site.test/scans/r2) · '
         '[details](https://slack.test/p3.0)', False),
        ('edit', '4.0', '↪ index: in the [month thread](https://slack.test/p3.0)') if replied else ('delete', '4.0', None),
    ]
    assert (m.saved['issues']['index']['ts'], m.saved['issues']['index']['kind']) == (new, 'failed')
    m.run([f2, r1, row(0)], T0 + 2 * 86400 + 120)
    assert thread(m.slack) == []


def test_a_message_deleted_in_slack_is_posted_again_and_never_fails_the_report():
    """cw 2026-12-08: an issue's post was deleted, and each of the next three days' reports died editing it. An open
    issue's post and a week's reply are posted again, linked anew; a deleted alert with replies is skipped."""
    m = Monthly()
    m.run([F1, row(0)], T0 + 86400 + 120)
    assert (m.saved['months']['2026-11']['weeks'], m.saved['issues']['index']['ts']) == ({'2026-W44': '2.0', '2026-W45': '3.0'}, '4.0')
    for ts in ('3.0', '4.0'):
        m.slack.delete(ts)
    thread(m.slack)
    link = 'https://site.test/scans/r2'
    ghost = m.slack.top_alert(link, f'probe slow\n<{link}|scan>', step_alert('⚠️ s', ('probe slow', 'https://logs.test/u1'), sender='s'), replies=1)
    read = m.slack.alert_messages
    def then_deleted(*args):
        found = read(*args)
        m.slack.messages_by_id.pop(ghost, None)
        m.slack.deleted += 1 if found else 0
        return found
    m.slack.alert_messages = then_deleted
    f2 = row(2, 'failed', failed_phase='index', error='boom')
    m.run([f2, F1, row(0)], T0 + 2 * 86400 + 120)
    assert [(c[0], c[1], c[2]) for c in thread(m.slack)] == [('post', '6.0', '1.0'), ('post', '7.0', None), ('edit', '1.0', m.slack.messages_by_id['1.0']['text'])]
    assert m.slack.messages_by_id['7.0']['text'].split('\n')[0] == (
        '**index** failed: boom · since [11/02 08:00Z](https://site.test/scans/r1) · 2 runs, latest [11/03 08:00Z](https://site.test/scans/r2) · '
        '[details](https://slack.test/p6.0)')
    assert (m.saved['months']['2026-11']['weeks'], m.saved['posted'], m.saved['issues']['index']['ts'], m.saved['unfolded']) == (
        {'2026-W44': '2.0', '2026-W45': '6.0'}, {'r0': '2.0', 'r1': '6.0', 'r2': '6.0'}, '7.0', {})


def test_a_report_after_one_that_failed_reads_the_alert_that_said_so():
    """A report that fails partway alerts (`report_job`), after it already read the run's alerts; the next report reads
    that run's again, so the alert saying it failed goes under the run's line and leaves the channel, once."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    link = 'https://site.test/scans/r1'
    m.slack.top_alert(link, f'index failed\n<{link}|scan>', step_alert('❌ s', ('index failed', 'https://logs.test/u1'), priority=1, sender='s'))
    pin, m.site = m.site, None  # the site's `month-op` route down
    with pytest.raises(TypeError):
        N.converge_monthly(m.cfg, [F1, row(0)], deepcopy(m.saved), m.slack, m.save, lambda: None, m.site, now=lambda: T0 + 86400 + 120)
    assert ([a['title'] for a in m.saved['unfolded']['r1']], m.saved['issues']['index']['ts']) == ([], '3.0')
    said = "channel report failed: HTTP 500. Its issues and threads are out of date until a run's report succeeds"
    late = m.slack.top_alert(link, f'{said}\n<{link}|scan>', step_alert('⚠️ s', (said, 'https://logs.test/u1'), sender='s'))
    m.site = pin
    thread(m.slack)
    m.run([F1, row(0)], T0 + 86400 + 300)
    assert m.slack.messages_by_id['4.0']['text'].split('\n')[1:] == [
        '↳ index failed · [task logs](https://logs.test/u1)', f'↳ {said} · [task logs](https://logs.test/u1)']
    assert ([c[1] for c in thread(m.slack) if c[0] == 'delete'], m.saved['unfolded']) == ([late], {})


def test_the_real_transport_names_a_gone_message_and_marks_a_takeover_its_own():
    """Over thrds's own errors, whose text ends with the request's sizes (`chat.update: text 667 chars / …`): an edit of a
    deleted message is `Gone`, another error is not; a deleted head's thread reads as empty; a takeover's edit replaces
    the alert's metadata."""
    from thrds.slack import SlackApiError

    from disky_cloud import slack_api

    gone = SlackApiError('chat.update', 'message_not_found', shape='text 667 chars / 679 stored bytes, 0 blocks')
    assert (str(gone), slack_api.error_code(gone)) == (
        'Slack API error: message_not_found (chat.update: text 667 chars / 679 stored bytes, 0 blocks)', 'message_not_found')
    assert [slack_api.error_code(e) for e in (RuntimeError('Slack API error: invalid_blocks (chat.postMessage: text 3 chars)'),
                                              RuntimeError('Slack API error: not_in_channel'), RuntimeError('boom'), ValueError('x'))] == [
        'invalid_blocks', 'not_in_channel', None, None]
    edits, fail = [], []
    def edit(ts, body, **kw):
        if fail:
            raise fail[0]
        edits.append((ts, body, kw))
    def request(api, args, **kw):
        raise fail[0]
    slack = N.Slack.__new__(N.Slack)
    slack._have = None
    slack.client = SimpleNamespace(channel='C123', edit=edit, _request=request)
    slack.edit('2.0', 'plain')
    slack.edit('2.0', 'taken over', 'op')
    assert edits == [('2.0', 'plain', {}), ('2.0', 'taken over', {'metadata': {'event_type': 'disky_nominal', 'event_payload': {'operation': 'op'}}})]
    fail.append(gone)
    for call in (lambda: slack.edit('2.0', 'b'), lambda: slack.edit_sections('2.0', 'b')):
        with pytest.raises(N.Gone, match='message_not_found'):
            call()
    fail[:] = [SlackApiError('chat.update', 'msg_too_long', shape='text 4000 chars')]
    with pytest.raises(SlackApiError, match='msg_too_long'):
        slack.edit('2.0', 'b')
    fail[:] = [SlackApiError('conversations.replies', 'thread_not_found')]
    assert slack.messages('2.0') == []


def test_without_senders_an_issues_post_says_its_deployment_and_kind():
    cfg = replace(MONTHLY, senders=False)
    o = N.open_issues([F1])['index']
    assert [N.issue_text(c, 'index', o, [], None) for c in (cfg, MONTHLY)] == [
        '❌ **Test scans: index** failed: boom · since [11/02 08:00Z](https://site.test/scans/r1) · 1 run',
        '**index** failed: boom · since [11/02 08:00Z](https://site.test/scans/r1) · 1 run']


def test_an_issue_without_lines_of_its_own_carries_no_other_issues_lines_and_each_line_once():
    """An issue's detail lines: its phase's own, else only those about no other open issue, each once. cw's 2026-12-08
    scan: `bucket-check` failed and its line came twice, its `list <bucket>` phases failed with no alert lines of their
    own, and every `list` issue carried the bucket-check line twice."""
    bc = 'bucket-check failed (exit 1): ListBuckets: InvalidAccessKeyId · [task logs](https://logs.test/u1)'
    run = 'run failed: 10 steps failed · [task logs](https://logs.test/u2)'
    keys = ['bucket-check', 'list a', 'list b']
    assert N.issue_lines([bc, bc, run], 'bucket-check', keys) == [bc]
    assert N.issue_lines([bc, bc, run], 'list a', keys) == [run]
    assert N.issue_lines([bc, bc], 'list a', keys) == []
    assert N.issue_lines([bc, bc], 'list a') == [bc]


def test_a_runs_alerts_past_its_issues_are_deleted_or_left_a_pointer_when_they_have_replies():
    """A run's alerts left over once its issues have their messages (an issue already open has one): each deleted, or,
    with replies of its own, cut to a pointer to its week's reply."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    m.run([F1, row(0)], T0 + 86400 + 120)
    thread(m.slack)
    link = 'https://site.test/scans/r2'
    quiet = m.slack.top_alert(link, f'*❌ Test scans 2026-11-03T0800*\nindex failed (exit 1): boom\n<{link}|scan>')
    talked = m.slack.top_alert(link, f'*❌ Test scans 2026-11-03T0800*\nindex failed again\n<{link}|scan>', replies=2)
    f2 = row(2, 'failed', failed_phase='index', error='boom')
    m.run([f2, F1, row(0)], T0 + 2 * 86400 + 120)
    assert [c for c in thread(m.slack) if c[1] in (quiet, talked)] == [
        ('delete', quiet, None),
        ('edit', talked, '↪ ❌ Test scans 2026-11-03T0800: in the [month thread](https://slack.test/p3.0)'),
    ]
    assert m.saved['issues']['index']['ts'] == '4.0'


@pytest.mark.parametrize("replies, last", [
    (0, ('delete', '3.0', None)),
    (1, ('edit', '3.0', '↪ ⚠️ Test scans 2026-11-02T0800: in the [month thread](https://slack.test/p4.0)')),
])
def test_a_clean_runs_warning_goes_under_its_line_and_leaves_the_channel(replies, last):
    """A run a step warned about that still counted clean (no phase issues: cw's static-names `runs lag` warning,
    2026-11-26) opens no issue: its alert's lines go under its line in its week's reply, and the alert is deleted (one
    with replies: a pointer to that reply), as any run's leftover alert."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    thread(m.slack)
    link = 'https://site.test/scans/r1'
    warn = m.slack.top_alert(link, f'*⚠️ Test scans 2026-11-02T0800*\nstatic name index: 9 unmerged runs\n<https://logs.test/u1|task logs> · <{link}|scan>',
                             replies=replies)
    m.run([row(1), row(0)], T0 + 86400 + 120)
    line = 'static name index: 9 unmerged runs · [task logs](https://logs.test/u1)'
    assert thread(m.slack) == [
        ('post', '4.0', '1.0', week('11/02'), f'✅ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s\n↳ ℹ️ {line}', False),
        last,
        ('edit', '1.0', 'status\nThis month: 2 runs' + card_line(CARD1, '11/02 08:00Z')),
    ]
    assert (warn, m.saved['months']['2026-11']['details'], m.saved['issues'], m.saved['unfolded']) == ('3.0', {'r0': [], 'r1': [line]}, {}, {})


@pytest.mark.parametrize("cleanup", [False, True])
def test_a_clean_runs_warning_from_before_clean_since_is_the_migrations(cleanup):
    """A clean run reported before the deployment's reports read clean runs' alerts (no `clean_since` in its state, no
    `details` entry) is the migration's: with `cleanup`, its warning's lines go under its line and the alert is deleted;
    without, the alert stays, unread, and the run is marked read."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    m.run([row(1), row(0)], T0 + 86400 + 120)
    link = 'https://site.test/scans/r1'
    warn = m.slack.top_alert(link, f'*⚠️ Test scans 2026-11-02T0800*\nstatic name index: 9 unmerged runs\n<{link}|scan>')
    del m.saved['clean_since'], m.saved['months']['2026-11']['details']['r1']
    thread(m.slack)
    m.cfg = replace(MONTHLY, cleanup=cleanup)
    m.run([row(1), row(0)], T0 + 86400 + 300)
    head = '✅ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s'
    assert (thread(m.slack), m.saved['clean_since'], m.saved['months']['2026-11']['details']) == ((
        [('edit', '3.0', f'{head}\n↳ ℹ️ static name index: 9 unmerged runs'), ('delete', warn, None)],
        T0 + 86400 + 300, {'r0': [], 'r1': ['static name index: 9 unmerged runs']}) if cleanup else (
        [], T0 + 86400 + 300, {'r0': [], 'r1': []}))


def test_a_dry_run_reads_the_channel_and_lists_the_writes_it_would_make():
    """`DryRun` reads through the real transport and records each write instead of making it; `dry_text` lists them,
    an edit of a message the state holds by its changed lines."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    thread(m.slack)
    link = 'https://site.test/scans/r1'
    m.slack.top_alert(link, f'*⚠️ Test scans 2026-11-02T0800*\nstatic name index: 9 unmerged runs\n<{link}|scan>')
    before, dry = deepcopy(m.saved), N.DryRun(m.slack)
    m.site.rows, m.site.now = [row(1), row(0)], T0 + 86400 + 120
    N.converge_monthly(m.cfg, [row(1), row(0)], deepcopy(m.saved), dry, lambda _: None, lambda: None, m.site, now=lambda: T0 + 86400 + 120)
    head = '✅ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s'
    assert (thread(m.slack), m.saved) == ([], before)
    assert N.dry_text(before, dry.writes).split('\n') == [
        'nominal (dry run): 3 writes (1 post, 1 delete, 1 edit)',
        'post dry1 under 1.0',
        f'  {head}',
        '  ↳ ℹ️ static name index: 9 unmerged runs',
        'delete 3.0',
        'edit 1.0',
        '  - This month: 1 runs',
        '  + This month: 2 runs',
    ]


def old_thread():
    """A month thread from before specs/admin-channel-issues.md, as its state and Slack hold it: r1's failure reply
    (4.0), broadcast, linked from its week's line; two `↪` pointers in the channel, one with replies."""
    old = {
        'namespace': MONTHLY.namespace, 'since': T0 + 10, 'posted': {'r0': '2.0', 'r1': '4.0'}, 'linked': {'r0': '2.0', 'r1': '4.0'},
        'months': {'2026-11': {
            'op_ts': '1.0', 'op_url': 'https://slack.test/p1.0', 'op_text': 'status\nThis month: 2 runs', 'op_card': True,
            'prev_url': None, 'next_url': None, 'weeks': {'2026-W44': '2.0', '2026-W45': '3.0'},
            'week_bodies': {'2026-W44': '✅ :alarm_clock: [11/01 08:00Z](https://site.test/scans/r0) 1m 00s',
                            '2026-W45': '❌ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s ([reply](https://slack.test/p4.0)) · failed in index: boom'},
            'failures': {'r1': '4.0'}, 'failure_urls': {'r1': 'https://slack.test/p4.0'}}},
        'loud': {'r1': {'ts': '4.0', 'line': ':alarm_clock: [record](https://site.test/scans/r1) · failed in index: boom', 'started': T0 + 86400}},
    }
    slack = Pins()
    for ts, parent, text, replies in [
        ('1.0', None, 'status', 0), ('2.0', '1.0', 'w44', 0), ('3.0', '1.0', 'w45', 0),
        ('4.0', '1.0', None, 0),
        # as Slack stores `↪`: its code
        ('5.0', None, ':arrow_right_hook: :warning: Test scans 2026-10-30T0800: in the <https://slack.test/p9.0|month thread>', 0),
        ('6.0', None, '↪ ⚠️ Test scans 2026-10-31T0800: in the <https://slack.test/p9.0|failure thread>', 1),
    ]:
        slack.messages_by_id[ts] = dict(ts=ts, parent=parent, operation=None, text=text, bot_id='B1', sender=None, replies=replies)
    # the failure reply as Slack stores it: wire mrkdwn, its lines in its section, its `text` run together
    wire = ':alarm_clock: <https://site.test/scans/r1|record> · failed in index: boom\nindex failed (exit 1): boom · <https://logs.test/u1|task logs>'
    slack.messages_by_id['4.0'].update(text=wire.replace('\n', ' '), blocks=[{'type': 'section', 'text': {'type': 'mrkdwn', 'text': wire}}])
    return old, slack


def test_the_old_failure_replies_are_read_into_their_weeks_then_deleted_and_the_old_pointers_swept_once():
    """`cleanup`: each old failure reply's lines go under its run's line in its week's reply, then the reply (and with it
    its channel copy) is deleted; the channel's old `↪` pointers are deleted once, but one with replies; the old state's
    `failures`, `failure_urls` and `loud` go."""
    old, slack = old_thread()
    m = Monthly(cfg=replace(MONTHLY, cleanup=True), slack=slack, saved=old)
    m.run([F1, row(0)], T0 + 86400 + 120)
    line = 'index failed (exit 1): boom · [task logs](https://logs.test/u1)'
    assert thread(m.slack) == [
        ('edit', '3.0', f'❌ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s · failed in index: boom\n↳ {line}'),
        ('delete', '4.0', None),
        ('post', '7.0', None, {'username': 'Test scans · failing', 'icon_emoji': ':x:'},
         '**index** failed: boom · since [11/02 08:00Z](https://site.test/scans/r1) · 1 run · '
         f'[details](https://slack.test/p3.0)\n{line}', False),
        ('edit', '1.0', '❌ Open: [index](https://slack.test/p7.0) failed: boom · since 11/02 08:00Z (1 run)\n\nstatus\nThis month: 2 runs'
                        + card_line(CARD1, '11/02 08:00Z')),
        ('delete', '5.0', None),
    ]
    assert (sorted(m.saved), sorted(m.saved['months']['2026-11']), m.saved['months']['2026-11']['details'], m.saved['posted']) == (
        ['clean_since', 'folded_swept', 'issues', 'linked', 'months', 'namespace', 'posted', 'since', 'unfolded'],
        ['details', 'next_url', 'op_card', 'op_text', 'op_ts', 'op_url', 'prev_url', 'week_bodies', 'week_urls', 'weeks'],
        {'r0': [], 'r1': [line]}, {'r0': '2.0', 'r1': '3.0'})
    m.run([F1, row(0)], T0 + 86400 + 120)
    assert thread(m.slack) == []


def test_without_cleanup_the_old_thread_stays_each_old_reply_still_linked():
    """Without `cleanup` (the default: deleting is irreversible, a deployment opts in), the old failure replies and `↪`
    pointers stay, each old reply still linked from its run's line and its run's link; new issues post as ever."""
    old, slack = old_thread()
    m = Monthly(slack=slack, saved=old)
    m.run([F1, row(0)], T0 + 86400 + 120)
    # the week's reply already reads as rendered (its line linking the old reply): not edited
    assert [c[:2] for c in thread(m.slack)] == [('post', '7.0'), ('edit', '1.0')]
    assert m.saved['months']['2026-11']['week_bodies']['2026-W45'] == (
        '❌ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s ([reply](https://slack.test/p4.0)) · failed in index: boom')
    assert (m.saved['months']['2026-11']['failures'], m.saved['posted'], 'folded_swept' in m.saved) == ({'r1': '4.0'}, {'r0': '2.0', 'r1': '4.0'}, False)
    with pytest.raises(ValueError, match='nominal.cleanup: true or false'):
        replace(MONTHLY, cleanup='yes')


def test_open_issues_close_on_a_clean_run_or_one_that_succeeds_without_them_never_on_an_outright_failure():
    clean0, probe, both = row(0), row(1, issues=[{'phase': 'probe'}]), row(2, issues=[{'phase': 'probe'}, {'phase': 'digest'}])
    index = row(3, 'failed', failed_phase='index', error='boom')
    later = row(4, issues=[{'phase': 'digest'}])
    got = lambda runs: {k: (o['first']['run']['run_id'], o['latest']['run']['run_id'], o['runs']) for k, o in N.open_issues(runs).items()}
    assert got([clean0, probe, both]) == {'probe': ('r1', 'r2', 2), 'digest': ('r2', 'r2', 1)}
    # an outright failure (index) closes nothing it didn't reach
    assert got([clean0, probe, both, index]) == {'probe': ('r1', 'r2', 2), 'digest': ('r2', 'r2', 1), 'index': ('r3', 'r3', 1)}
    # a run that succeeded closes what it doesn't carry: probe, index
    assert got([clean0, probe, both, index, later]) == {'digest': ('r2', 'r4', 2)}
    assert got([clean0, probe, both, index, later, row(5)]) == {}
    # an issue a later run has recovered (or a later check passed) is no issue
    assert N.issue_keys(row(6, issues=[{'phase': 'probe', 'passing': {'run_id': 'r7'}}, {'phase': 'digest', 'recovery': {'run_id': 'r7'}},
                                       {'phase': 'r2', 'outcome': 'search behind'}])) == ['r2']
    assert N.issue_keys(row(6, 'failed', failed_phase='index', issues=[{'phase': 'index'}, {'phase': 'digest'}])) == ['index', 'digest']


def test_a_month_posts_lost_response_is_recovered_not_posted_again():
    """An issue's message Slack accepted but whose response was lost is found by its intent on the next report, not
    posted again; that report then lists it on the OP."""
    m = Monthly()
    m.run([row(1, 'running', finished_ts=None), row(0)], T0 + 86400 + 10)
    m.slack.calls.clear()
    m.slack.timeout = True
    with pytest.raises(TimeoutError, match='response lost after Slack accepted the post'):
        m.run([F1, row(0)], T0 + 86400 + 120)
    assert m.saved['pending']['key'] == 'issue:index:r1'
    m.run([F1, row(0)], T0 + 86400 + 120)
    assert [c[:2] for c in m.slack.calls] == [('edit', '3.0'), ('post', '4.0'), ('edit', '1.0')]
    assert (m.saved['issues']['index']['ts'], m.slack.messages_by_id['4.0']['parent'], 'pending' in m.saved) == ('4.0', None, False)


def test_a_replys_sections_are_expanded_so_slack_shows_every_line():
    """Slack folds a section after about five lines ("Show more"); each of a reply's sections is `expand`ed."""
    lines = [f'line {i:02d} ' + 'x' * 60 for i in range(48)]
    blocks = N.expanded_sections('\n'.join(lines))
    assert blocks == [
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': '\n'.join(lines[:43])}, 'expand': True},
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': '\n'.join(lines[43:])}, 'expand': True},
    ]


def test_a_section_messages_text_fallback_is_its_first_lines_under_chat_updates_limit():
    """`chat.update` refuses a `text` near 4,000 characters (`msg_too_long`: gcs's W47 reply, 30 runs and 4 failure
    links, 2026-11-26); the blocks carry the whole body, the `text` fallback its lines up to `FALLBACK_MAX`, then `…`."""
    lines = [f'line {i:02d} ' + 'x' * 60 for i in range(60)]  # 68 characters a line, 4,139 in all
    wire = '\n'.join(lines)
    assert [N.fallback_text(wire), N.fallback_text(wire[:3000]), N.fallback_text('y' * 3001)] == [
        '\n'.join(lines[:43]) + '\n…', wire[:3000], 'y' * 2998 + '\n…']
    calls = []
    slack = N.Slack.__new__(N.Slack)
    slack._have = None  # the workspace unknown: `have` reads it before asking Slack
    slack.client = SimpleNamespace(channel='C123', _request=lambda api, args: calls.append((api, args)) or {'ts': '9.0'})
    slack.edit_sections('2.0', wire)
    [(api, args)] = calls
    assert (api, args['ts'], args['text'], [b['text']['text'] for b in args['blocks']]) == (
        'chat.update', '2.0', '\n'.join(lines[:43]) + '\n…', ['\n'.join(lines[:43]), '\n'.join(lines[43:])])


def test_a_weeks_runs_reply_past_a_sections_limit_is_one_message_of_several_sections():
    """A week's reply past a `section`'s 3,000 characters is one reply of lines, which thrds' `section_blocks(lines=True)`
    splits between lines into several sections of the one message."""
    # hourly from 11/02 08:00Z, every other one a deferred append: no two in a row alike (`line_key`), so a line each,
    # 66 and 93 characters
    runs = [row(1, run_id=f'h{k:02d}', started_ts=T0 + 86400 + 3600 * k, finished_ts=T0 + 86400 + 3600 * k + 60,
                issues=[{'phase': 'interval-store', 'outcome': 'deferred'}] if k % 2 else None) for k in range(48)]
    lines = [N.week_line(MONTHLY, [r], {}, {}, None) for r in runs]
    assert (lines[:2], sorted({len(line) for line in lines})) == ([
        '✅ :alarm_clock: [11/02 08:00Z](https://site.test/scans/h00) 1m 00s',
        '✅ :alarm_clock: [11/02 09:00Z](https://site.test/scans/h01) 1m 00s · deferred: interval-store',
    ], [66, 93])
    m = Monthly()
    # 30 lines (2,414 characters): one section
    m.run(runs[29::-1], T0 + 86400 + 3600 * 29 + 120)
    assert [(c[0], c[1]) for c in m.slack.calls] == [('post', '1.0'), ('post', '2.0')]
    assert m.slack.messages_by_id['2.0']['sections'] == ['\n'.join(lines[:30])]
    m.slack.calls.clear()
    # 48 (3,863): still lines; 37 fit a section (19 × 66 + 18 × 93 + 36 = 2,964), the other 11 start another
    m.run(runs[::-1], T0 + 86400 + 3600 * 47 + 120)
    assert thread(m.slack) == [
        ('edit', '2.0', '\n'.join(lines)),
        ('edit', '1.0', 'status\nThis month: 48 runs' + card_line(CARD1, '11/04 07:00Z')),
    ]
    assert m.slack.messages_by_id['2.0']['sections'] == ['\n'.join(lines[:37]), '\n'.join(lines[37:])]
    m.run(runs[::-1], T0 + 86400 + 3600 * 47 + 120)
    assert thread(m.slack) == []


def test_a_weeks_reply_reads_a_repeated_issue_once_and_says_when_it_cleared():
    """Ryan, 2026-11-30 (cw's week of 11/23: 13 ⚠️ lines for 4 issues): a day's runs in a row alike (same outcome,
    trigger and reason) share a line, each run's time linked with its duration; a detail line its runs repeat (numbers and
    links aside) reads once, a later run's own marked with its time, and a later line's too (11/02's busy skip, said
    under 11/01's); the clean line after them says `cleared`, and a clean run's notes are notes (ℹ️), not warnings. A
    run going has its own line; another day starts another line."""
    def at(day, hour, i, **kw):
        t = T0 + 86400 * day + 3600 * (hour - 8)
        return row(i, **{'run_id': f'w{i}', 'started_ts': t, 'finished_ts': t + 60, **kw})

    skip = [{'phase': 'static-names', 'outcome': 'failed'}]
    runs = [at(0, 12, 0, issues=skip), at(0, 18, 1, issues=skip), at(1, 0, 2, issues=skip), at(1, 6, 3), at(1, 12, 4),
            at(1, 18, 5, status='running', finished_ts=None)]
    logs = ' · [task logs](https://logs.test/{})'.format
    details = {
        'w0': ['static-names skipped (busy): a compaction holds the lock' + logs('u0')],
        'w1': ['static-names skipped (busy): a compaction holds the lock' + logs('u1'),
               'static name index lags: 2 published scans behind' + logs('u1')],
        'w2': ['static-names skipped (busy): a compaction holds the lock' + logs('u2')],
        'w4': ['static name index: 9 unmerged runs' + logs('u4')],
    }
    link = 'https://site.test/scans/w{}'.format
    assert N.week_text(MONTHLY, '2026-W44', runs, details, before=row(9, 'failed')).split('\n') == [
        f'⚠️ :alarm_clock: [11/01 12:00Z]({link(0)}) 1m 00s · [18:00Z]({link(1)}) 1m 00s · phase issues: static-names',
        '↳ static-names skipped (busy): a compaction holds the lock · [task logs](https://logs.test/u0)',
        '↳ static name index lags: 2 published scans behind (18:00Z) · [task logs](https://logs.test/u1)',
        f'⚠️ :alarm_clock: [11/02 00:00Z]({link(2)}) 1m 00s · phase issues: static-names',
        f'✅ :alarm_clock: [11/02 06:00Z]({link(3)}) 1m 00s · [12:00Z]({link(4)}) 1m 00s · cleared',
        '↳ ℹ️ static name index: 9 unmerged runs (12:00Z) · [task logs](https://logs.test/u4)',
        f'⏳ :alarm_clock: [11/02 18:00Z]({link(5)}) · running',
    ]
    # the week's first line after a clean run: nothing to clear
    assert N.week_text(MONTHLY, '2026-W44', runs[3:5], details, before=row(9)).split('\n')[0] == (
        f'✅ :alarm_clock: [11/02 06:00Z]({link(3)}) 1m 00s · [12:00Z]({link(4)}) 1m 00s')
    # a failed run's own error under its line when it differs from the first's
    f = [at(0, 0, 0, status='failed', failed_phase='index', error='boom 1'), at(0, 6, 1, status='failed', failed_phase='index', error='boom 2'),
         at(0, 12, 2, status='failed', failed_phase='index', error='disk full')]
    assert N.week_text(MONTHLY, '2026-W44', f, {}).split('\n') == [
        f'❌ :alarm_clock: [11/01 00:00Z]({link(0)}) 1m 00s · [06:00Z]({link(1)}) 1m 00s · [12:00Z]({link(2)}) 1m 00s · failed in index: boom 1',
        '↳ failed: disk full (12:00Z)',
    ]


def test_an_issue_that_lasts_the_week_reads_its_lines_once():
    """Ryan, 2026-12-14 (gcs's week of 12/07: the same `non-live` and `egress` lines under each of 7 runs, a day or a
    trigger apart): a detail line an earlier line of the week shows (numbers and links aside) is left out of later ones;
    a line new to the week still reads, under the run it came with."""
    def at(day, i, trigger='schedule', hour=8):
        t = T0 + 86400 * day + 3600 * (hour - 8)
        return row(i, issues=[{'phase': 'non-live', 'outcome': 'failed'}], run_id=f'w{i}', started_ts=t, finished_ts=t + 60, trigger=trigger)

    logs = ' · [task logs](https://logs.test/{})'.format
    refused = 'non-live failed (exit 3): Cloud Monitoring refused the read (403)'
    runs = [at(0, 0), at(1, 1), at(1, 2, 'manual', 11), at(2, 3)]
    details = {'w0': [refused + logs('u0')], 'w1': [refused + logs('u1')], 'w2': [refused + logs('u2')],
               'w3': [refused + logs('u3'), 'egress failed (exit 1): VM egress not read' + logs('u3')]}
    link = 'https://site.test/scans/w{}'.format
    assert N.week_text(MONTHLY, '2026-W44', runs, details).split('\n') == [
        f'⚠️ :alarm_clock: [11/01 08:00Z]({link(0)}) 1m 00s · phase issues: non-live',
        f'↳ {refused} · [task logs](https://logs.test/u0)',
        f'⚠️ :alarm_clock: [11/02 08:00Z]({link(1)}) 1m 00s · phase issues: non-live',
        f'⚠️ :bust_in_silhouette: [11/02 11:00Z]({link(2)}) 1m 00s · phase issues: non-live',
        f'⚠️ :alarm_clock: [11/03 08:00Z]({link(3)}) 1m 00s · phase issues: non-live',
        '↳ egress failed (exit 1): VM egress not read · [task logs](https://logs.test/u3)',
    ]


def test_a_week_past_a_sections_limit_is_cut_between_runs_never_inside_ones_lines():
    """Slack sets a message's sections apart with a gap; cut after a run's first detail line (thrds' line split), its
    others read under the gap as if under no run (gcs's week of 12/07). A run's line and its detail lines share a
    section; a body without detail lines splits as thrds does."""
    runs = [f'✅ run {i:02d} ' + 'x' * 59 for i in range(41)]  # 68 characters a line: 41 lines, 2,828
    run = ['⚠️ run 41 ' + 'y' * 60, *(f'↳ detail {k} ' + 'z' * 60 for k in range(3))]  # 70, then 3 × 71
    wire = '\n'.join([*runs, *run])
    assert N.section_texts(wire) == ['\n'.join(runs), '\n'.join(run)]
    # thrds alone: the run's line and first detail line fit (2,971), its other two start the next section
    assert sections_by_line(wire) == ['\n'.join([*runs, *run[:2]]), '\n'.join(run[2:])]
    plain = '\n'.join(runs + runs[:3])
    assert N.section_texts(plain) == sections_by_line(plain) == ['\n'.join(runs + runs[:2]), runs[2]]
    assert N.expanded_sections(wire) == [{'type': 'section', 'text': {'type': 'mrkdwn', 'text': t}, 'expand': True}
                                         for t in N.section_texts(wire)]


def sections_by_line(body):
    """`body` split as thrds alone splits it (`section_blocks(lines=True)`)."""
    from thrds.slack import section_blocks

    return [b['text']['text'] for b in section_blocks(body, lines=True)]


def test_the_next_months_first_report_opens_it_closes_the_last_and_links_both_ways():
    """December's first run opens its thread linking November's; November, past its end with no run going, is closed:
    its OP rendered once more by the site (no status line, no card) linking December, then frozen. The pin moves."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    N.pin_month(m.saved, m.slack, m.save)
    thread(m.slack)
    d0 = row(30, 'running', finished_ts=None)
    m.site.calls.clear()
    m.run([d0, row(0)], T0 + 30 * 86400 + 10)
    assert thread(m.slack) == [
        ('post', '3.0', None, RUNS, 'status\nThis month: 1 runs · 1 running\n[← November](https://slack.test/p1.0)' + card_line(CARD1, '12/01 08:00Z'), False),
        ('post', '4.0', '3.0', week('11/30'), '⏳ :alarm_clock: [12/01 08:00Z](https://site.test/scans/r30) · running', False),
        ('edit', '1.0', 'November: 1 runs\n[December →](https://slack.test/p3.0)'),
    ]
    assert m.site.calls == [('2026-12', 'https://slack.test/p1.0', None), ('2026-11', None, 'https://slack.test/p3.0'),
                            ('2026-12', 'https://slack.test/p1.0', None)]
    assert m.saved['months']['2026-11'] == {
        'op_ts': '1.0', 'op_url': 'https://slack.test/p1.0', 'op_text': 'November: 1 runs\n[December →](https://slack.test/p3.0)', 'op_card': False,
        'prev_url': None, 'next_url': 'https://slack.test/p3.0', 'closed': True,
        'weeks': {'2026-W44': '2.0'}, 'week_bodies': {'2026-W44': '✅ :alarm_clock: [11/01 08:00Z](https://site.test/scans/r0) 1m 00s'},
        'details': {'r0': []},
    }
    assert m.saved['posted'] == {'r0': '2.0', 'r30': '4.0'}
    N.pin_month(m.saved, m.slack, m.save)
    assert (thread(m.slack), m.slack.pinned, m.saved['pinned']) == ([('join',), ('pin', '3.0'), ('unpin', '1.0')], ['3.0'], '3.0')
    # a closed month is never asked for again
    m.site.calls.clear()
    m.run([d0, row(0)], T0 + 30 * 86400 + 10)
    N.pin_month(m.saved, m.slack, m.save)
    assert (thread(m.slack), m.site.calls, m.saved['posted']) == ([], [('2026-12', 'https://slack.test/p1.0', None)], {'r30': '4.0'})


def test_a_month_closes_once_its_last_run_ends_and_is_relinked_when_the_next_opens():
    """A run going at the month's end keeps it open (the site draws the closed month, the run still going); its end
    closes it. December's first report then edits only November's link line: a closed OP is never rendered again."""
    m = Monthly()
    r29 = row(29, 'running', finished_ts=None)
    m.run([r29], T0 + 29 * 86400 + 10)
    assert [(c[0], c[1]) for c in m.slack.calls] == [('post', '1.0'), ('post', '2.0')]
    m.slack.calls.clear()
    m.run([r29], END + 600)
    assert (thread(m.slack), m.saved['months']['2026-11'].get('closed')) == ([('edit', '1.0', 'November: 1 runs · 1 running')], None)
    done = row(29, finished_ts=END + 2400)
    m.run([done], END + 2410)
    assert thread(m.slack) == [
        ('edit', '2.0', '✅ :alarm_clock: [11/30 08:00Z](https://site.test/scans/r29) 1m 00s'),
        ('edit', '1.0', 'November: 1 runs'),
    ]
    assert m.saved['months']['2026-11']['closed'] is True
    m.site.calls.clear()
    d0 = row(30, 'running', finished_ts=None)
    m.run([d0, done], T0 + 30 * 86400 + 10)
    assert thread(m.slack) == [
        ('post', '3.0', None, RUNS, 'status\nThis month: 1 runs · 1 running\n[← November](https://slack.test/p1.0)' + card_line(CARD1, '12/01 08:00Z'), False),
        ('post', '4.0', '3.0', week('11/30'), '⏳ :alarm_clock: [12/01 08:00Z](https://site.test/scans/r30) · running', False),
        ('edit', '1.0', 'November: 1 runs\n[December →](https://slack.test/p3.0)'),
    ]
    assert m.site.calls == [('2026-12', 'https://slack.test/p1.0', None), ('2026-12', 'https://slack.test/p1.0', None)]
    assert (m.saved['months']['2026-11']['next_url'], m.saved['months']['2026-11']['op_text']) == (
        'https://slack.test/p3.0', 'November: 1 runs\n[December →](https://slack.test/p3.0)')
    m.run([d0, done], T0 + 30 * 86400 + 10)
    assert thread(m.slack) == []
    assert N.relink_op('November: 1 runs\n[← October](https://slack.test/p0.0)', '2026-11', 'https://slack.test/p0.0', 'https://slack.test/p3.0') == (
        'November: 1 runs\n[← October](https://slack.test/p0.0) · [December →](https://slack.test/p3.0)')


def test_the_cutover_from_a_quiet_thread_links_it_seeds_the_month_and_repoints_its_runs():
    """A deployment's first monthly report: the month thread opens with this month's runs so far (a failure already
    reported in the status threads is a line in its week's reply, no channel issue); the open status thread's head gets
    a last edit linking it, its rolling reply loses the runs going now; the pin moves; each run's link moves to its
    week's reply."""
    w = quiet_running_writer()
    writes = []
    N.link_threads(w.saved, w.slack, writes.append, w.save)
    assert writes == [[('r1', 'https://slack.test/p2.0'), ('r2', 'https://slack.test/p2.0')]]
    head = w.saved['parent_body']
    assert head == QUIET_HEAD.replace('Latest 2 runs', 'Running now: [11/04 08:00Z](https://site.test/scans/r3).\n\nLatest 2 runs')
    m = Monthly(slack=as_pins(w.slack, '1.0'), saved={**w.saved, 'pinned': '1.0'})
    rows = [row(3, 'running', finished_ts=None, **ADA), *history(2)]
    m.run(rows, T0 + 3 * 86400 + 10)
    assert thread(m.slack) == [
        ('post', '3.0', None, RUNS, 'status\nThis month: 4 runs · 1 running' + card_line(CARD1, '11/04 08:00Z'), False),
        ('edit', '1.0', head + '\n\nRuns now report in the monthly thread: [November 2026](https://slack.test/p3.0).'),
        ('edit', '2.0', TRAIL),
        ('post', '4.0', '3.0', week('10/26'), '❌ :alarm_clock: [11/01 08:00Z](https://site.test/scans/r0) 1m 00s · failed', False),
        ('post', '5.0', '3.0', week('11/02'), f'{WEEK_TRAIL}\n{R3_RUNNING}', False),
    ]
    assert (sorted(m.saved), m.saved['status_thread'], m.saved['posted'], m.saved['issues']) == (
        ['clean_since', 'issues', 'linked', 'months', 'namespace', 'pinned', 'posted', 'since', 'status_thread', 'unfolded'], '1.0',
        {'r0': '4.0', 'r1': '5.0', 'r2': '5.0', 'r3': '5.0'}, {})
    N.pin_month(m.saved, m.slack, m.save)
    assert (thread(m.slack), m.slack.pinned) == ([('join',), ('pin', '3.0'), ('unpin', '1.0')], ['3.0'])
    N.link_threads(m.saved, m.slack, writes.append, m.save)
    assert writes[1:] == [[('r0', 'https://slack.test/p4.0'), ('r1', 'https://slack.test/p5.0'), ('r2', 'https://slack.test/p5.0'),
                           ('r3', 'https://slack.test/p5.0')]]
    m.run(rows, T0 + 3 * 86400 + 10)
    N.pin_month(m.saved, m.slack, m.save)
    assert thread(m.slack) == []


def test_the_cutover_from_a_failure_thread_finishes_it_and_a_new_failure_opens_its_issue_on_its_alert():
    """The failure thread's head links the month thread and its ⏳ reply goes (the week's runs reply lists the run); the
    month's failures before the cutover are lines in their weeks' replies. A failure after it opens its channel issue on
    its own step alert, whose lines go under its line."""
    w = red_writer()
    w.run([row(4, 'running', finished_ts=None), F3, *history(2)])
    assert w.saved['running'] == {'r4': {'ts': '5.0', 'parent': '3.0'}}
    head = w.saved['parent_body']
    w.slack.calls.clear()
    m = Monthly(slack=w.slack, saved=w.saved)
    m.run([row(4, 'running', finished_ts=None), F3, *history(2)], T0 + 4 * 86400 + 10)
    f3 = '❌ :ada: [11/04 08:00Z](https://site.test/scans/r3) 1m 00s · failed in index: boom'
    r0 = '❌ :alarm_clock: [11/01 08:00Z](https://site.test/scans/r0) 1m 00s · failed'
    r4 = '⏳ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) · running'
    assert thread(m.slack) == [
        ('post', '6.0', None, RUNS, 'status\nThis month: 5 runs · 1 running' + card_line(CARD1, '11/05 08:00Z'), False),
        ('edit', '3.0', head + '\n\nRuns now report in the monthly thread: [November 2026](https://slack.test/p6.0).'),
        ('delete', '5.0', None),
        ('post', '7.0', '6.0', week('10/26'), r0, False),
        ('post', '8.0', '6.0', week('11/02'), f'{WEEK_TRAIL}\n{f3}\n{r4}', False),
    ]
    assert (sorted(m.saved), m.saved['status_thread'], m.saved['posted']) == (
        ['clean_since', 'issues', 'months', 'namespace', 'posted', 'since', 'status_thread', 'unfolded'], '3.0',
        {'r0': '7.0', 'r1': '8.0', 'r2': '8.0', 'r3': '8.0', 'r4': '8.0'})
    link = 'https://site.test/scans/r4'
    alert = m.slack.top_alert(link, f'*⚠️ Test scans 2026-11-05T0800*\nprobe failed (exit 1): 4 failed\n<https://logs.test/u2|task logs> · <{link}|scan>',
                              step_alert('⚠️ Test scans 2026-11-05T0800', ('probe failed (exit 1): 4 failed', 'https://logs.test/u2')))
    assert alert == '9.0'
    r4 = row(4, issues=[{'phase': 'probe', 'outcome': 'failed', 'detail': '4 failed'}])
    m.run([r4, F3, *history(2)], T0 + 4 * 86400 + 120)
    line = 'probe failed (exit 1): 4 failed · [task logs](https://logs.test/u2)'
    assert thread(m.slack) == [
        ('edit', '8.0', f'{WEEK_TRAIL}\n{f3}\n⚠️ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) 1m 00s · phase issues: probe\n↳ {line}'),
        ('edit', '9.0', '**probe** failed: 4 failed · since [11/05 08:00Z](https://site.test/scans/r4) · 1 run · '
                        f'[details](https://slack.test/p8.0)\n{line}'),
        ('edit', '6.0', '⚠️ Open: [probe](https://slack.test/p9.0) failed: 4 failed · since 11/05 08:00Z (1 run)\n\nstatus\nThis month: 5 runs'
                        + card_line(CARD1, '11/05 08:00Z')),
    ]
    m.run([r4, F3, *history(2)], T0 + 4 * 86400 + 120)
    assert thread(m.slack) == []


def test_the_month_op_is_asked_of_the_site_as_the_job_and_its_card_taken_only_as_the_sites(monkeypatch):
    import json

    from disky_cloud import site

    asked = []
    answers = iter([{'text': 'T', 'card_url': CARD1}, {'text': 'T', 'card_url': 'https://evil.test/og/deploy.png?v=1'},
                    {'text': 'C', 'card_url': None}, {'text': 'T', 'card_url': CARD1}])

    def post_json(url, token, path, body):
        asked.append((url, token, path, body))
        return json.dumps(next(answers)).encode()
    monkeypatch.setattr(site, 'post_json', post_json)
    cfg = replace(MONTHLY, store='meta', color='#12ab34', emoji=(('clean', '🟢'),))
    call = N.site_month_op(cfg, 'grant')
    assert [call('2026-11', None, None), call('2026-11', 'https://slack.test/p1.0', None), call('2026-10', None, 'https://slack.test/p3.0'),
            N.site_month_op(replace(MONTHLY, card=False), 'grant')('2026-11', None, None)] == [('T', CARD1), ('T', None), ('C', None), ('T', None)]
    asks = {'color': '#12ab34', 'emoji': {'clean': '🟢'}}
    assert asked == [
        ('https://site.test', 'grant', '/api/scan-runs/month-op?store=meta', {'month': '2026-11', 'prev_url': None, 'next_url': None, **asks}),
        ('https://site.test', 'grant', '/api/scan-runs/month-op?store=meta', {'month': '2026-11', 'prev_url': 'https://slack.test/p1.0', 'next_url': None, **asks}),
        ('https://site.test', 'grant', '/api/scan-runs/month-op?store=meta', {'month': '2026-10', 'prev_url': None, 'next_url': 'https://slack.test/p3.0', **asks}),
        ('https://site.test', 'grant', '/api/scan-runs/month-op?store=primary', {'month': '2026-11', 'prev_url': None, 'next_url': None}),
    ]


def test_a_monthly_preview_shows_what_the_month_would_post_and_a_report_converges_and_links_it(tmp_path, monkeypatch):
    import json

    from disky_cloud import probe, site

    cfg = replace(MONTHLY, state=str(tmp_path / 'state'))
    monkeypatch.setattr(probe, 'http_fetch', lambda *args: lambda path: SimpleNamespace(status=200, body=json.dumps(dict(configured=True, runs=[F1, row(0)]))))
    monkeypatch.setattr(site, 'post_json', lambda *args: json.dumps({'text': 'status\nThis month: 2 runs', 'card_url': CARD1}).encode())
    slack = Pins()
    monkeypatch.setattr(N, 'Slack', lambda *args: slack)
    assert N.run(asdict(cfg), {'SITE_TOKEN': 'viewer'}, 'project') == '\n\n+++\n\n'.join([
        '[Test scans · runs]\nstatus\nThis month: 2 runs' + card_line(CARD1, '11/02 08:00Z'),
        '[wk of 10/26 · runs]\n✅ :alarm_clock: [11/01 08:00Z](https://site.test/scans/r0) 1m 00s',
        '[wk of 11/02 · runs]\n❌ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s · failed in index: boom',
    ])
    assert (sorted(tmp_path.iterdir()), slack.calls) == ([], [])
    env = {'SITE_TOKEN': 'viewer', 'SLACK_BOT_TOKEN': 'bot'}
    sink = SimpleNamespace(statements=[])
    sink.execute = sink.statements.extend
    assert N.run(asdict(cfg), env, 'project', 'r1', execute=True, sink=sink) == 'nominal: month 2026-11 thread 1.0; 2 weekly, 0 open issues'
    # a first report (the cutover) seeds the month: its OP and each week's runs reply; a failure from before it is its
    # line, no channel issue (the status threads reported it)
    assert [(c[0], c[1]) for c in slack.calls] == [('post', '1.0'), ('post', '2.0'), ('post', '3.0')]
    assert sink.statements == [
        "UPDATE scan_runs SET thread_url = 'https://slack.test/p2.0' WHERE run_id = 'r0'",
        "UPDATE scan_runs SET thread_url = 'https://slack.test/p3.0' WHERE run_id = 'r1'",
    ]
    slack.calls.clear()
    assert N.run(asdict(cfg), env, 'project', 'r1', execute=True, sink=sink) == 'nominal: month 2026-11 thread 1.0; 2 weekly, 0 open issues'
    assert (slack.calls, len(sink.statements)) == ([], 2)


@pytest.mark.parametrize('details, expected', [({'r9': []}, []), ({}, [('fail', 'run failed (exit 1)')])])
def test_a_month_threads_line_takes_the_runs_alert_whatever_the_grouping(tmp_path, monkeypatch, details, expected):
    job, posted = deferring_job(tmp_path, 'clean', monkeypatch)
    job.profile.nominal = asdict(replace(CFG, group='clean', monthly=True))
    job.alert('fail', 'run failed (exit 1)')
    assert (posted, job.state()['deferred_alerts']) == ([], ['run failed (exit 1)'])

    def fake_run(*args, final, **kwargs):
        final.append({'months': {'2026-11': {'details': details}}})
        return 'nominal: ok'
    monkeypatch.setattr(N, 'run', fake_run)
    N.report_job(job)
    assert posted == expected


# ── Accepted issues (specs/accepted-issues.md): a known gap shown once, as a range ─────────────────────────────────────

#: An acceptance as `/api/scan-runs` lists it (its top-level `accepted`): `bucket-check` from r1's start, accepted on 11/03
ACC = {'id': 1, 'phase': 'bucket-check', 'since': T0 + 86400, 'why': 'CAIOS refuses ListBuckets', 'ref': 'specs/accepted-issues.md',
       'by': 'ryan@example.com', 'created': T0 + 2 * 86400 + 3600, 'ended': None, 'ended_run': None, 'ended_by': None}
#: Its tail as the OP and the issue's message write it, and as a week's reply does
BECAUSE = 'CAIOS refuses ListBuckets (`specs/accepted-issues.md`) · accepted by ryan 11/03'
WEEK_BECAUSE = 'CAIOS refuses ListBuckets (`specs/accepted-issues.md`) · by ryan 11/03'
PROBE = {'phase': 'probe', 'outcome': 'skipped', 'reason': 'no scan', 'recovery': None}


def covered(issue, a=ACC):
    """`issue` as the site serves it in a run `a` covers."""
    return {**issue, 'accepted': {k: a[k] for k in ('id', 'since', 'why', 'ref', 'by')}}


def test_a_run_clean_but_for_accepted_issues_is_known():
    """An accepted issue counts as a deferred append does: the run is clean, keeps its streak and thread, and grades
    `known` (☑️). Beside an issue no acceptance covers, the run has issues, and says only that one."""
    known = covered(BUCKET_CHECK)
    deferred = {'phase': 'interval-store', 'outcome': 'deferred', 'recovery': None}
    rows = [row(1, issues=[known]), row(1, issues=[known, deferred]), row(1, issues=[known, PROBE]), row(1, 'failed', issues=[known]),
            row(1, 'cancelled', issues=[known]), row(1)]
    assert [(N.grade(r), N.clean(r)) for r in rows] == [
        ('known', True), ('known', True), ('issues', False), ('failed', False), ('cancelled', False), ('clean', True)]
    assert N.short(rows[2]) == 'phase issues: probe'
    cfg = replace(CFG, group='color')
    assert N.segment(cfg, [row(3), row(2, issues=[known]), row(1)]) == ('clean', [row(3), row(2, issues=[known]), row(1)], None)
    assert [N.reply(cfg, row(2, issues=i)) for i in ([known], [known, deferred], [known, PROBE])] == [
        '☑️ :alarm_clock: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s',
        '☑️ :alarm_clock: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s · deferred: interval-store',
        '⚠️ :alarm_clock: [11/03 08:00Z](https://site.test/scans/r2) · 1m 00s · phase issues: probe',
    ]
    assert N.run_sender(SENT, row(2, issues=[known])) == {'username': '11/03 08:00Z · 1m 00s · known issues', 'icon_emoji': ':ballot_box_with_check:'}
    # the streak's head is the newest run's mark, the streak counting it
    assert [N.parent(cfg, good, None).split('\n')[0] for good in ([row(2, issues=[known]), row(1)], [row(2), row(1, issues=[known])])] == [
        '☑️ **Test scans: at least 2 consecutive clean runs**', '✅ **Test scans: at least 2 consecutive clean runs**']
    assert N.config(dict(state='s', site='https://site.test', channel='C1', title='T', emoji={'known': ':heavy_check_mark:'})).mark('known') == ':heavy_check_mark:'


def test_a_known_run_keeps_its_accepted_issue_open_until_the_phase_works():
    """An accepted issue stays open (its acceptance beside it) through `known` runs and a run that never reached it; the
    run whose phase works closes it."""
    known = covered(BUCKET_CHECK)
    r1, r2, f3, r4 = row(1, issues=[BUCKET_CHECK]), row(2, issues=[known]), row(3, 'failed', failed_phase='list', error='x'), row(4)
    assert N.open_issues([r1, r2]) == {'bucket-check': {'first': r1, 'latest': r2, 'runs': 2, 'accepted': known['accepted']}}
    assert N.open_issues([r1, r2, f3]) == {
        'bucket-check': {'first': r1, 'latest': r2, 'runs': 2, 'accepted': known['accepted']},
        'list': {'first': f3, 'latest': f3, 'runs': 1, 'accepted': None},
    }
    assert N.open_issues([r1, r2, f3, r4]) == {}
    # one no longer accepted (ended by hand) is open as ever
    assert N.open_issues([r1, r2, row(3, issues=[BUCKET_CHECK])]) == {
        'bucket-check': {'first': r1, 'latest': row(3, issues=[BUCKET_CHECK]), 'runs': 3, 'accepted': None}}


def test_the_op_names_open_acceptances_once_per_group():
    """The OP's issue lines: an open issue no acceptance covers keeps its Open line; open acceptances sharing a since-date,
    why, ref and who accepted them when read as one Known line, each phase linking its channel message where it has one;
    an ended acceptance has none."""
    lifecycle, soft = {**ACC, 'id': 2, 'phase': 'lifecycle'}, {**ACC, 'id': 3, 'phase': 'soft-delete'}
    paused = {**ACC, 'id': 4, 'phase': 'schedule', 'since': T0 + 3 * 86400, 'why': 'cron paused for the [migration]',
              'ref': 'https://git.example.com/disky/issues/7', 'by': 'cw-ops', 'created': T0 + 3 * 86400 + 60}
    ended = {**ACC, 'id': 5, 'phase': 'probe', 'ended': T0 + 4 * 86400, 'ended_run': 'r4'}
    r2 = row(2, issues=[covered(BUCKET_CHECK)])
    want = {'index': {'first': F1, 'latest': F1, 'runs': 1, 'accepted': None},
            'bucket-check': {'first': r2, 'latest': r2, 'runs': 1, 'accepted': covered(BUCKET_CHECK)['accepted']}}
    have = {'index': {'url': 'https://slack.test/p5.0'}, 'bucket-check': {'url': 'https://slack.test/p4.0'}}
    assert N.op_issues(MONTHLY, want, have, [ACC, soft, paused, lifecycle, ended]).split('\n') == [
        '❌ Open: [index](https://slack.test/p5.0) failed: boom · since 11/02 08:00Z (1 run)',
        f'☑️ Known since 11/02: [bucket-check](https://slack.test/p4.0), lifecycle, soft-delete · {BECAUSE}',
        '☑️ Known since 11/04: schedule · cron paused for the [migration] ([git.example.com/disky/issues/7](https://git.example.com/disky/issues/7)) '
        '· accepted by cw-ops 11/04',
        '', '',
    ]
    assert N.op_issues(MONTHLY, {}, {}, [ended]) == ''


def test_acceptances_are_read_from_the_ledger_and_checked():
    assert N.acceptances({'runs': []}) == []
    assert N.acceptances({'accepted': [{**ACC, 'id': 2, 'since': T0}, ACC]}) == [{**ACC, 'id': 2, 'since': T0}, ACC]
    for bad in ([{**ACC, 'id': None}], [{**ACC, 'since': '11/02'}], [{**ACC, 'phase': ''}], {'id': 1}):
        with pytest.raises(ValueError, match='nominal: malformed acceptances'):
            N.acceptances({'accepted': bad})
    assert [N.who(b) for b in ('ryan@example.com', 'cw-ops', None, '')] == ['ryan', 'cw-ops', None, None]


def test_a_weeks_reply_shows_a_gap_once_where_it_opens_and_ends():
    """A gap opening mid-week (r2) reads as one line before its first run, the runs it covers ☑️ with no reason and none
    of their lines about it; a run with an accepted and a new issue (r3) names only the new one, and keeps its lines;
    the run whose phase worked again (r5) is led by a line saying so."""
    known = covered(BUCKET_CHECK, {**ACC, 'since': T0 + 2 * 86400})
    r1, r2, r3, r4, r5 = row(1), row(2, issues=[known]), row(3, issues=[known, PROBE]), row(4, issues=[known]), row(5)
    a = {**ACC, 'since': T0 + 2 * 86400, 'ended': T0 + 5 * 86400, 'ended_run': 'r5'}
    details = {'r2': ['bucket-check failed (exit 1): ListBuckets · [task logs](https://logs.test/u2)'],
               'r3': ['bucket-check failed (exit 1): ListBuckets · [task logs](https://logs.test/u3)',
                      'probe skipped: no scan · [task logs](https://logs.test/p3)']}
    runs = [r1, r2, r3, r4, r5]
    marks = N.acceptance_marks(MONTHLY, [a], [row(0), *runs])
    assert N.week_text(MONTHLY, N.week_of(r1), runs, details, before=row(0), marks=marks).split('\n') == [
        '✅ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s',
        f'☑️ accepted: bucket-check · {WEEK_BECAUSE}',
        '☑️ :alarm_clock: [11/03 08:00Z](https://site.test/scans/r2) 1m 00s',
        '⚠️ :alarm_clock: [11/04 08:00Z](https://site.test/scans/r3) 1m 00s · phase issues: probe',
        '↳ probe skipped: no scan · [task logs](https://logs.test/p3)',
        '☑️ :alarm_clock: [11/05 08:00Z](https://site.test/scans/r4) 1m 00s · cleared',
        '✅ bucket-check working again',
        '✅ :alarm_clock: [11/06 08:00Z](https://site.test/scans/r5) 1m 00s',
    ]


def test_acceptance_marks_by_hand_grouped_and_out_of_the_window():
    """An end by hand leads the first run from it; acceptances that read alike start on one line; one dated before the
    report's first run has no start line (its week isn't among the runs)."""
    lifecycle = {**ACC, 'id': 2, 'phase': 'lifecycle'}
    by_hand = {**ACC, 'id': 3, 'phase': 'soft-delete', 'ended': T0 + 3 * 86400 + 600, 'ended_by': 'ops@example.com'}
    early = {**ACC, 'id': 4, 'phase': 'schedule', 'since': T0 - 86400}
    rows = [row(i) for i in range(6)]
    assert N.acceptance_marks(MONTHLY, [ACC, lifecycle, by_hand, early], rows) == {
        'r1': [f'☑️ accepted: bucket-check, lifecycle, soft-delete · {WEEK_BECAUSE}'],
        'r4': ['ℹ️ soft-delete no longer accepted · ended by ops 11/04'],
    }


@pytest.mark.parametrize('replies', [0, 1])
def test_an_accepted_issues_message_turns_known_once_and_says_when_it_works_again(replies):
    """cw's `bucket-check` (12/09–12/21): once accepted, the next report edits the issue's message into its ☑️ form (a
    silent edit, once: later `known` runs leave it), names the gap once above the OP, and re-renders the month's weeks so
    the runs from its since turn ☑️. When the phase works again (the site ends the acceptance at that run), its week's
    reply says so and the message goes: deleted, or with replies, struck through, working again since that run."""
    m = Monthly()
    r0 = row(0)
    m.run([r0], T0 + 120)
    r1, r2 = row(1, issues=[BUCKET_CHECK]), row(2, issues=[BUCKET_CHECK])
    m.run([r1, r0], T0 + 86400 + 120)
    m.run([r2, r1, r0], T0 + 2 * 86400 + 120)
    thread(m.slack)
    if replies:
        m.slack.messages_by_id['9.0'] = dict(ts='9.0', parent='4.0', operation=None, text='on it', bot_id='U9', sender=None)
    known = [row(i, issues=[covered(BUCKET_CHECK)]) for i in range(1, 5)]
    m.run([known[2], known[1], known[0], r0], T0 + 3 * 86400 + 120, [ACC])
    line = ':alarm_clock: [{}/{} 08:00Z](https://site.test/scans/r{}) 1m 00s'
    head = f'**bucket-check** failed: ListBuckets · known since 11/02 · {BECAUSE}'
    assert thread(m.slack) == [
        ('edit', '3.0', '\n'.join([f'☑️ accepted: bucket-check · {WEEK_BECAUSE}', *(f"☑️ {line.format('11', f'{i + 1:02d}', i)}" for i in (1, 2, 3))])),
        ('edit', '4.0', f'☑️ {head}'),
        ('edit', '1.0', f'☑️ Known since 11/02: [bucket-check](https://slack.test/p4.0) · {BECAUSE}\n\nstatus\nThis month: 4 runs'
                        + card_line(CARD1, '11/04 08:00Z')),
    ]
    m.run([known[3], *reversed(known[:3]), r0], T0 + 4 * 86400 + 120, [ACC])
    assert [c[1] for c in thread(m.slack)] == ['3.0', '1.0']
    r5 = row(5)
    m.run([r5, *reversed(known), r0], T0 + 5 * 86400 + 120, [{**ACC, 'ended': T0 + 5 * 86400, 'ended_run': 'r5'}])
    assert thread(m.slack) == [
        ('edit', '3.0', '\n'.join([f'☑️ accepted: bucket-check · {WEEK_BECAUSE}', *(f"☑️ {line.format('11', f'{i + 1:02d}', i)}" for i in (1, 2, 3, 4)),
                                   '✅ bucket-check working again', f"✅ {line.format('11', '06', 5)}"])),
        ('edit', '4.0', f'~☑️ {head}~\n✅ working again since [11/06 08:00Z](https://site.test/scans/r5)') if replies else ('delete', '4.0', None),
        ('edit', '1.0', 'status\nThis month: 6 runs' + card_line(CARD1, '11/06 08:00Z')),
    ]
    assert m.saved['issues'] == {}


def test_an_accepted_issue_without_a_message_gets_none():
    """An issue accepted before the report saw it (its first run already covered) opens no message, takes over no alert
    (the run's is deleted, its lines folded and left out of the week, as the acceptance says it), and the OP says Known."""
    m = Monthly()
    m.run([row(0)], T0 + 120)
    link = 'https://site.test/scans/r1'
    m.slack.top_alert(link, f'bucket-check failed (exit 1): ListBuckets\n<{link}|scan>',
                      step_alert('⚠️ s', ('bucket-check failed (exit 1): ListBuckets', 'https://logs.test/u1'), sender='s'))
    thread(m.slack)
    m.run([row(1, issues=[covered(BUCKET_CHECK)]), row(0)], T0 + 86400 + 120, [ACC])
    assert thread(m.slack) == [
        ('post', '4.0', '1.0', week('11/02'), f'☑️ accepted: bucket-check · {WEEK_BECAUSE}\n☑️ :alarm_clock: [11/02 08:00Z]({link}) 1m 00s', False),
        ('delete', '3.0', None),
        ('edit', '1.0', f'☑️ Known since 11/02: bucket-check · {BECAUSE}\n\nstatus\nThis month: 2 runs' + card_line(CARD1, '11/02 08:00Z')),
    ]
    assert m.saved['issues'] == {}


def test_a_monthly_preview_reads_the_ledgers_acceptances(tmp_path, monkeypatch):
    """`run` hands `/api/scan-runs`' acceptances to the report: the preview's week shows where the gap opens."""
    import json

    from disky_cloud import probe, site

    cfg = replace(MONTHLY, state=str(tmp_path / 'state'))
    doc = dict(configured=True, runs=[row(1, issues=[covered(BUCKET_CHECK)]), row(0)], accepted=[ACC])
    monkeypatch.setattr(probe, 'http_fetch', lambda *args: lambda path: SimpleNamespace(status=200, body=json.dumps(doc)))
    monkeypatch.setattr(site, 'post_json', lambda *args: json.dumps({'text': 'status\nThis month: 2 runs', 'card_url': None}).encode())
    assert N.run(asdict(cfg), {'SITE_TOKEN': 'viewer'}, 'project').split('\n\n+++\n\n')[2] == (
        f'[wk of 11/02 · runs]\n☑️ accepted: bucket-check · {WEEK_BECAUSE}\n☑️ :alarm_clock: [11/02 08:00Z](https://site.test/scans/r1) 1m 00s')
