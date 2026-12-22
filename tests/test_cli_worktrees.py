"""Tests for `disk-tree worktrees`: what a linked worktree holds that removing it would lose."""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from disk_tree.cli import worktrees as W


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True).stdout


def _repo(tmp: Path) -> Path:
    d = tmp / 'proj'
    d.mkdir()
    _git(d, 'init', '-q', '-b', 'main')
    _git(d, 'config', 'user.email', 't@t')
    _git(d, 'config', 'user.name', 't')
    (d / '.gitignore').write_text('tmp/\nnode_modules/\n.envrc\n')
    (d / 'f.txt').write_text('hi\n')
    (d / '.envrc').write_text('export A=1\n')
    _git(d, 'add', '.')
    _git(d, 'commit', '-q', '-m', 'init')
    return d


def _audit(repo: Path, wt: Path, idle_days: float = 0) -> list[str]:
    (entry,) = [w for w in W.list_worktrees(str(repo)) if w['worktree'] == str(wt.resolve())]
    w = W.audit(entry, str(repo.resolve()), pids={}, exclusive=False)
    # sizes depend on the filesystem's block size
    return [re.sub(r'\(\d[^)]*\)', '(<size>)', r) for r in w.reasons(idle_days=idle_days, now=time.time())]


def test_clean_worktree_holds_nothing(tmp_path):
    repo = _repo(tmp_path)
    wt = tmp_path / 'wt-a'
    _git(repo, 'worktree', 'add', '-q', '-b', 'a', str(wt))
    (wt / 'node_modules' / 'x').mkdir(parents=True)
    (wt / 'node_modules' / 'x' / 'index.js').write_text('1\n')
    (wt / '.envrc').write_text('export A=1\n')  # identical to the main worktree's
    (wt / 'tmp').mkdir()  # empty
    assert _audit(repo, wt) == []


def test_unique_files_are_reasons(tmp_path):
    repo = _repo(tmp_path)
    wt = tmp_path / 'wt-b'
    _git(repo, 'worktree', 'add', '-q', '-b', 'b', str(wt))
    (wt / 'f.txt').write_text('changed\n')
    (wt / 'new.txt').write_text('new\n')
    (wt / 'tmp').mkdir()
    (wt / 'tmp' / 'out.log').write_text('scratch\n')
    (wt / '.envrc').write_text('export A=2\n')
    # equal sizes (one block each) sort by path
    assert _audit(repo, wt) == [
        '1 modified: f.txt',
        '1 untracked: new.txt',
        'ignored, not rebuilt: .envrc (<size>)',
        'ignored, not rebuilt: tmp/ (<size>)',
    ]


def test_detached_commit_on_no_branch(tmp_path):
    repo = _repo(tmp_path)
    wt = tmp_path / 'wt-c'
    _git(repo, 'worktree', 'add', '-q', '--detach', str(wt))
    (wt / 'g.txt').write_text('g\n')
    _git(wt, 'add', 'g.txt')
    _git(wt, '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-q', '-m', 'g')
    head = _git(wt, 'rev-parse', 'HEAD').strip()
    assert _audit(repo, wt) == [f'detached HEAD {head[:10]} is on no branch']


def test_detached_head_on_a_branch_holds_nothing(tmp_path):
    repo = _repo(tmp_path)
    wt = tmp_path / 'wt-d'
    _git(repo, 'worktree', 'add', '-q', '--detach', str(wt), 'main')
    assert _audit(repo, wt) == []


def test_recent_change_is_a_reason(tmp_path):
    repo = _repo(tmp_path)
    wt = tmp_path / 'wt-e'
    _git(repo, 'worktree', 'add', '-q', '-b', 'e', str(wt))
    assert _audit(repo, wt, idle_days=7) == ['touched 0.0 d ago']


def test_regen_matches_any_component():
    assert [W._regen(p) for p in ('node_modules/', 'a/dist/assets/', 'x.egg-info/', 'tmp/', 'data/out.parquet')] == [
        True, True, True, False, False,
    ]
    assert W._regen('.golangci-cache/', frozenset({'.golangci-cache'}))
