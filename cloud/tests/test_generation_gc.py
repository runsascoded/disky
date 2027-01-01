"""Automatic GC requires whole, agreed publications, grace, preserved pins and held builder leases."""
import os

import pytest
from click.testing import CliRunner

from disky_cloud import generation_gc as gc
from disky_cloud.blobstore import Store

P = 'static-names'
NOW = 1_000_000


def world(tmp_path):
    stores = [Store(str(tmp_path / name)) for name in ('gcs', 'r2')]
    for s in stores:
        s.write_text(f'{P}/CURRENT.json', '{"gen":"g2"}')
        s.write_text(f'{P}/g2/scans.json', '{"scans":[{"id":"s1"}]}')
        s.write_text(f'{P}/g2/compaction.json', '{"from":"g1","files":{"compaction-verify.json":"hash","data":"hash","scans.json":"hash"}}')
        for gen in ('g0', 'g1', 'g2', 'meta', 'src', 'unlinked'):
            s.write_text(f'{P}/{gen}/data', 'abc')
        for gen, successor in (('g0', 'g1'), ('g1', 'g2')):
            s.write_text(f'{P}/{gen}/successor.json', '{"gen":"' + successor + '"}')
        s.write_text(f'{P}/g1/compaction.json', '{"from":"g0"}')
        for gen, old in (('g1', 'g0'), ('g2', 'g1')):  # each compaction content-verified (static_compact_verify)
            s.write_text(f'{P}/{gen}/compaction-verify.json', '{"from":"' + old + '","pass":true}')
        for key in s.listing(P):
            os.utime(s.uri(key), (1, 1))
    return stores


def actions(stores, **kw):
    _, records = gc.plan(stores, P, ['meta'], now=NOW, grace_s=100, **kw)
    return [(r['gen'], r['action'], r['reason']) for r in records]


def test_collects_only_forwarded_predecessors_and_keeps_tombstones(tmp_path):
    stores = world(tmp_path)
    records = gc.collect(stores, P, ['meta'], now=NOW, grace_s=100, execute=True)
    assert [(r['gen'], r['action']) for r in records] == [
        ('g0', 'delete'), ('g1', 'delete'), ('g2', 'keep'), ('meta', 'keep'), ('src', 'keep'), ('unlinked', 'keep'),
    ]
    assert [[c['deleted'] for c in r['copies']] for r in records if r['action'] == 'delete'] == [[1, 1], [3, 3]]
    expected = [f'{P}/{key}' for key in [
        'CURRENT.json', 'g0/successor.json', 'g1/successor.json', 'g2/compaction-verify.json', 'g2/compaction.json', 'g2/data', 'g2/scans.json',
        'meta/data', 'src/data', 'unlinked/data',
    ]]
    assert [sorted(s.listing(P)) for s in stores] == [expected, expected]
    assert [(r['gen'], r['action']) for r in gc.collect(stores, P, ['meta'], now=NOW, grace_s=100, execute=True)] == [
        ('g2', 'keep'), ('meta', 'keep'), ('src', 'keep'), ('unlinked', 'keep'),
    ]


def test_pins_named_pointers_and_candidate_inputs_are_protected(tmp_path):
    stores = world(tmp_path)
    stores[0].write_text(f'{P}/dev-CURRENT.json', '{"gen":"g0"}')
    stores[1].write_text(f'{P}/candidate/candidate.json', '{"from":"g1"}')
    assert actions(stores) == [
        ('candidate', 'keep', 'pinned or candidate input'),
        ('g0', 'keep', 'pinned or candidate input'), ('g1', 'keep', 'pinned or candidate input'),
        ('g2', 'keep', 'current'), ('meta', 'keep', 'pinned or candidate input'),
        ('src', 'keep', 'no published forwarding chain to current in every copy'),
        ('unlinked', 'keep', 'no published forwarding chain to current in every copy'),
    ]


def two_lineages(tmp_path):
    """`world` plus a second lineage under the same prefix (a meta store's: `m0` compacted into `m1`), with its own
    pointer, `meta-CURRENT.json`."""
    stores = world(tmp_path)
    for s in stores:
        s.write_text(f'{P}/meta-CURRENT.json', '{"gen":"m1"}')
        s.write_text(f'{P}/m1/scans.json', '{"scans":[{"id":"t1"}]}')
        s.write_text(f'{P}/m1/compaction.json', '{"from":"m0","files":{"compaction-verify.json":"hash","data":"hash","scans.json":"hash"}}')
        s.write_text(f'{P}/m1/compaction-verify.json', '{"from":"m0","pass":true}')
        s.write_text(f'{P}/m0/successor.json', '{"gen":"m1"}')
        for gen in ('m0', 'm1'):
            s.write_text(f'{P}/{gen}/data', 'abc')
        for key in s.listing(P):
            os.utime(s.uri(key), (1, 1))
    return stores


def test_each_lineage_is_collected_by_its_own_pointer(tmp_path):
    """The primary's run (`CURRENT.json`) leaves the meta lineage alone: `m1` is a named pointer's, and `m0`'s chain ends
    there, not at the primary's current. The meta lineage's run (`-u meta-CURRENT.json`) collects `m0` and leaves the
    primary's generations alone, for the same reasons the other way round."""
    stores = two_lineages(tmp_path)
    assert actions(stores) == [
        ('g0', 'delete', None), ('g1', 'delete', None), ('g2', 'keep', 'current'),
        ('m0', 'keep', 'no published forwarding chain to current in every copy'),
        ('m1', 'keep', 'pinned or candidate input'), ('meta', 'keep', 'pinned or candidate input'),
        ('src', 'keep', 'no published forwarding chain to current in every copy'),
        ('unlinked', 'keep', 'no published forwarding chain to current in every copy'),
    ]
    key = f'{P}/meta-CURRENT.json'
    assert actions(stores, current_key=key) == [
        ('g0', 'keep', 'no published forwarding chain to current in every copy'),
        ('g1', 'keep', 'no published forwarding chain to current in every copy'),
        ('g2', 'keep', 'pinned or candidate input'),
        ('m0', 'delete', None), ('m1', 'keep', 'current'), ('meta', 'keep', 'pinned or candidate input'),
        ('src', 'keep', 'no published forwarding chain to current in every copy'),
        ('unlinked', 'keep', 'no published forwarding chain to current in every copy'),
    ]
    records = gc.collect(stores, P, ['meta'], now=NOW, grace_s=100, execute=True, current_key=key)
    assert [(r['gen'], r['action'], [c.get('deleted') for c in r['copies']]) for r in records if r['action'] == 'delete'] == [
        ('m0', 'delete', [1, 1]),
    ]
    assert [sorted(k for k in s.listing(P) if k.startswith(f'{P}/m0/')) for s in stores] == [[f'{P}/m0/successor.json']] * 2


@pytest.mark.parametrize('key', ['interval-store/meta-CURRENT.json', f'{P}/meta/CURRENT.json', f'{P}/meta.json', 'meta-CURRENT.json'])
def test_a_lineage_pointer_is_a_sibling_of_current(tmp_path, key):
    """`-u` names `<kind>/<name>CURRENT.json`: a sibling of the primary's pointer, so each lineage's run sees every other
    lineage's pointer as named and protects its generation."""
    with pytest.raises(ValueError) as e:
        gc.pointer_key(P, key)
    assert str(e.value) == f'{key}: a lineage pointer is `{P}/<name>CURRENT.json`'


def test_grace_uses_cutover_in_each_copy_and_does_not_restart_for_older_ancestors(tmp_path):
    stores = world(tmp_path)
    os.utime(stores[1].uri(f'{P}/g2/compaction.json'), (NOW, NOW))
    assert actions(stores)[:3] == [
        ('g0', 'delete', None),
        ('g1', 'keep', 'retention grace after publication or last predecessor write'), ('g2', 'keep', 'current'),
    ]
    os.utime(stores[0].uri(f'{P}/g0/data'), (NOW, NOW))
    assert actions(stores)[0] == ('g0', 'keep', 'retention grace after publication or last predecessor write')


def test_promoted_candidates_do_not_pin_predecessors_forever(tmp_path):
    stores = world(tmp_path)
    for s in stores:
        s.write_text(f'{P}/g2/candidate.json', '{"from":"g1"}')
    assert actions(stores)[1] == ('g1', 'delete', None)


@pytest.mark.parametrize(('key', 'replacement', 'message'), [
    ('CURRENT.json', '{"gen":"other"}', 'current pointers disagree across copies; nothing collected'),
    ('g2/scans.json', '{"scans":[]}', 'g2: scan rosters disagree across copies; nothing collected'),
    ('g2/compaction.json', '{}', 'g2: publication records disagree across copies; nothing collected'),
    ('g2/data', 'wrong-size', 'g2/data: published inventory missing or sizes disagree; nothing collected'),
])
def test_disagreement_refuses_all_deletion(tmp_path, key, replacement, message):
    stores = world(tmp_path)
    stores[1].write_text(f'{P}/{key}', replacement)
    before = [s.listing(P) for s in stores]
    with pytest.raises(RuntimeError) as e:
        gc.collect(stores, P, ['meta'], now=NOW, grace_s=100, execute=True)
    expected = f'{P}: {message}' if key == 'CURRENT.json' else f'{P}/{message}'
    assert str(e.value) == expected
    assert [s.listing(P) for s in stores] == before


def test_broken_forwarding_or_incorrect_publication_keeps_source(tmp_path):
    stores = world(tmp_path)
    stores[1].write_text(f'{P}/g1/compaction.json', '{"from":"somewhere-else"}')
    assert actions(stores)[0] == ('g0', 'keep', 'successor publication not verified')
    stores[1].delete([f'{P}/g1/successor.json'])
    assert actions(stores)[1] == ('g1', 'keep', 'no published forwarding chain to current in every copy')


@pytest.mark.parametrize('publication', [None, '{"from":"g1"}', '{"from":"g1","files":{}}'])
def test_missing_output_inventory_refuses_all_deletion(tmp_path, publication):
    stores = world(tmp_path)
    for s in stores:
        if publication is None:
            s.delete([f'{P}/g2/compaction.json'])
        else:
            s.write_text(f'{P}/g2/compaction.json', publication)
    before = [s.listing(P) for s in stores]
    with pytest.raises(RuntimeError) as e:
        gc.collect(stores, P, ['meta'], now=NOW, grace_s=100, execute=True)
    assert str(e.value) == f'{P}/g2: no completed output inventory; nothing collected'
    assert [s.listing(P) for s in stores] == before


@pytest.mark.parametrize('change', ['lease', 'pointer', 'inventory'])
def test_rechecks_lease_pointer_and_inventory_before_deleting(tmp_path, change):
    stores = world(tmp_path)
    before = [s.read_bytes(f'{P}/g0/data') for s in stores]

    def check():
        if change == 'lease':
            raise RuntimeError('lease lost')
        if change == 'pointer':
            for s in stores:
                s.write_text(f'{P}/g1/scans.json', '{"scans":[{"id":"s1"}]}')
                s.write_text(f'{P}/CURRENT.json', '{"gen":"g1"}')
        else:
            stores[0].write_text(f'{P}/g0/new', 'new')

    with pytest.raises(RuntimeError):
        gc.collect(stores, P, ['meta'], now=NOW, grace_s=100, execute=True, check=check)
    assert [s.read_bytes(f'{P}/g0/data') for s in stores] == before


def test_retry_after_one_copy_was_collected(tmp_path):
    stores = world(tmp_path)
    calls = 0

    def fail_second_copy():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError('lost lease before second copy')

    with pytest.raises(RuntimeError, match='^lost lease before second copy$'):
        gc.collect(stores, P, ['meta'], now=NOW, grace_s=100, execute=True, check=fail_second_copy)
    assert [s.exists(f'{P}/g0/data') for s in stores] == [False, True]
    gc.collect(stores, P, ['meta'], now=NOW, grace_s=100, execute=True)
    assert [s.listing(f'{P}/g0') for s in stores] == [{f'{P}/g0/successor.json': 12}] * 2


def test_audit_is_durable_before_deletion_and_its_failure_aborts(tmp_path):
    import json

    stores = world(tmp_path)
    receipts = []

    def audit(doc):
        assert [s.read_bytes(f'{P}/g0/data') for s in stores] == [b'abc', b'abc']
        receipts.append(json.loads(json.dumps(doc)))
        raise RuntimeError('audit unavailable')

    with pytest.raises(RuntimeError, match='^audit unavailable$'):
        gc.collect(stores, P, ['meta'], now=NOW, grace_s=100, execute=True, audit=audit)
    assert receipts[0]['generations'][0]['_files'] == [{f'{P}/g0/data': 3}] * 2
    assert [s.read_bytes(f'{P}/g0/data') for s in stores] == [b'abc', b'abc']


def test_execute_requires_builder_coordinator(tmp_path):
    result = CliRunner().invoke(gc.command_cmd, ['-o', str(tmp_path), '-t', P, '-k', 'meta', '-x'])
    assert result.exit_code == 1
    assert str(result.exception) == 'executing generation GC requires --scratch to coordinate with builders'


def test_no_lease_executes_without_scratch_and_keeps_its_receipt_in_the_store(tmp_path, monkeypatch):
    """`-L`, a store whose builder holds no GCS lease (r2's one-machine `static-names add`, in the scan job before its
    `store-gc` step): `-x` takes no lease and needs no scratch bucket, and its receipt is in `-o`'s store under
    `gc/<kind>/`, outside `<kind>/`, so the next plan doesn't read it as a generation."""
    import json
    import re

    def lease(*a, **kw):
        raise AssertionError('took a lease')

    monkeypatch.setattr(gc.ar, 'gcs_coordinator_lease', lease)
    monkeypatch.setattr(gc.ar, 'compaction_lease', lease)
    stores = world(tmp_path)
    result = CliRunner().invoke(gc.command_cmd, ['-o', stores[0].root, '-c', stores[1].root, '-t', P, '-k', 'meta', '-G', '0', '-L', '-x'])
    assert result.exit_code == 0, result.output
    out = json.loads(result.stdout)
    done = [('g0', 'delete', [1, 1]), ('g1', 'delete', [3, 3]), ('g2', 'keep', None), ('meta', 'keep', None), ('src', 'keep', None),
            ('unlinked', 'keep', None)]
    assert [(r['gen'], r['action'], [c['deleted'] for c in r['copies']] if r['action'] == 'delete' else None) for r in out['generations']] == done
    [key] = stores[0].listing('gc')
    assert re.fullmatch(rf'gc/{P}/\d+-[0-9a-f]{{32}}/plan\.json', key)
    assert out['audit'] == f'{stores[0].root}/{key}'
    assert stores[1].listing('gc') == {}
    receipt = json.loads(stores[0].read_bytes(key))
    assert (receipt['execute'], [(r['gen'], r['action']) for r in receipt['generations']]) == (True, [(g, a) for g, a, _ in done])
    assert [r[0] for r in actions(stores)] == ['g2', 'meta', 'src', 'unlinked']


def test_no_lease_refuses_a_scratch_bucket(tmp_path):
    """`-L` with `-s`: a scratch bucket the builder doesn't lease in would coordinate with nothing."""
    result = CliRunner().invoke(gc.command_cmd, ['-o', str(tmp_path), '-t', P, '-k', 'meta', '-L', '-s', 'scratch', '-x'])
    assert result.exit_code == 2
    assert result.output.splitlines()[-1] == 'Error: -L and -s: a store whose builder holds no lease has no scratch bucket to coordinate in'


@pytest.mark.parametrize('busy', [False, True])
def test_execute_holds_both_builder_leases_and_releases_them(tmp_path, monkeypatch, busy):
    from contextlib import contextmanager
    from types import SimpleNamespace

    events = []

    @contextmanager
    def coordinator(scratch, prefix):
        events.append(('coordinator', scratch, prefix))
        try:
            yield lambda: events.append(('coordinator-check',))
        finally:
            events.append(('coordinator-release',))

    @contextmanager
    def compaction(file, gen):
        events.append(('compaction', file, gen))
        if busy:
            raise gc.ar.Busy('compaction busy')
        try:
            yield SimpleNamespace(check=lambda: events.append(('compaction-check',)))
        finally:
            events.append(('compaction-release',))

    def collect(*a, **kw):
        kw['check']()
        events.append(('collect',))
        return []

    monkeypatch.setattr(gc.ar, 'gcs_coordinator_lease', coordinator)
    monkeypatch.setattr(gc.ar, 'GcsLeaseFile', lambda bucket, key: (bucket, key))
    monkeypatch.setattr(gc.ar, 'compaction_lease', compaction)
    monkeypatch.setattr(gc, 'collect', collect)
    result = CliRunner().invoke(gc.command_cmd, ['-o', str(tmp_path), '-t', P, '-k', 'meta', '-s', 'scratch', '-x'])
    assert result.exit_code == (gc.ar.BUSY if busy else 0)
    assert events == [('coordinator', 'scratch', P), ('compaction', ('scratch', f'{P}/compacting.lease.json'), 'generation-gc'),
                      *([] if busy else [('coordinator-check',), ('compaction-check',), ('collect',), ('compaction-release',)]),
                      ('coordinator-release',)]
