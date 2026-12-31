"""`disk-tree tidy`'s pieces: old wrangler logs, stale scratch, the alert text, and which worktrees a
ROOT inside a repo's tree scopes `worktrees` / `tidy -g` to."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from disk_tree.cli import worktrees as W
from disk_tree.cli.growth import Change
from disk_tree.cli.tidy import Scratch, alert_text, old_files, scratch

DAY = 86400
GIB = 2**30


def _touch(p: Path, age_days: float, now: float, text: str = 'x\n') -> int:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    os.utime(p, (now - age_days * DAY, now - age_days * DAY))
    return p.stat().st_blocks * 512


def test_old_files_selects_wrangler_logs_past_the_cutoff(tmp_path: Path):
    now = time.time()
    a = _touch(tmp_path / 'wrangler-2026-12-01_10-00-00_000.log', 10, now)
    _touch(tmp_path / 'wrangler-2026-12-29_10-00-00_000.log', 2, now)
    _touch(tmp_path / 'notes.txt', 10, now)
    b = _touch(tmp_path / 'wrangler-2026-11-20_10-00-00_000.log', 20, now)
    assert old_files(str(tmp_path), 7, now) == [
        (str(tmp_path / 'wrangler-2026-11-20_10-00-00_000.log'), b),
        (str(tmp_path / 'wrangler-2026-12-01_10-00-00_000.log'), a),
    ]


def test_scratch_counts_entries_untouched_past_the_cutoff(tmp_path: Path):
    now = time.time()
    proj = tmp_path / 'proj'
    old = _touch(proj / 'tmp' / 'old' / 'a.parquet', 20, now)
    new = _touch(proj / 'tmp' / 'new' / 'b.parquet', 1, now)
    # rebuilt dirs don't count as activity: this entry was last touched 30 days ago
    dep = _touch(proj / 'tmp' / 'wt' / 'data.csv', 30, now) + _touch(proj / 'tmp' / 'wt' / 'node_modules' / 'x.js', 0, now)
    _touch(proj / 'tmp' / 'nested' / 'tmp' / 'c.bin', 40, now)
    nested = proj / 'tmp' / 'nested'
    nested_bytes = (nested / 'tmp' / 'c.bin').stat().st_blocks * 512
    (tmp_path / 'bare').mkdir()
    assert scratch([str(proj), str(tmp_path / 'bare'), str(nested)], 14, now) == [
        Scratch(str(proj), old + new + dep + nested_bytes, old + dep + nested_bytes, 3, 4),
    ]


def test_alert_names_the_top_growers(monkeypatch, tmp_path: Path):
    monkeypatch.setenv('HOME', str(tmp_path))
    changes = [
        Change('c/hccs/njt/.claude/worktrees', 0, 8 * GIB),
        Change('.cache/uv/(other)', 5 * GIB, 7 * GIB),
        Change('c/jc-taxes', 0, GIB),
        Change('Library', 3 * GIB, GIB),
        Change('c/eml/tmp', 0, GIB // 2),
    ]
    assert alert_text(11 * GIB, 60 * GIB, changes) == (
        'disky: 11 GiB free',
        'below 60 GiB',
        'c/hccs/njt/.claude/worktrees +8 GiB · .cache/uv/(other) +2 GiB · c/jc-taxes +1 GiB',
    )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True).stdout


def test_a_root_inside_a_worktree_scopes_to_the_worktrees_under_it(tmp_path: Path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    _git(repo, 'init', '-q', '-b', 'main')
    _git(repo, '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-q', '--allow-empty', '-m', 'init')
    wt = tmp_path / 'wt' / 'cw'
    _git(repo, 'worktree', 'add', '-q', '-b', 'cw', str(wt))
    _git(repo, 'worktree', 'add', '-q', '-b', 'cw-sub', str(wt / 'tmp' / 'sub'))
    _git(repo, 'worktree', 'add', '-q', '-b', 'other', str(tmp_path / 'wt' / 'other'))
    clone = wt / 'tmp' / 'clone'
    clone.mkdir(parents=True)
    _git(clone, 'init', '-q', '-b', 'main')

    repo, wt, clone = (str(p.resolve()) for p in (repo, wt, clone))
    assert W.repo_scopes([wt], 3) == {clone: None, repo: [wt]}
    assert W.repo_scopes([repo], 3) == {repo: None}
    scope = W.repo_scopes([wt], 3)[repo]
    assert sorted(w['worktree'] for w in W.list_worktrees(repo) if W.in_scope(w['worktree'], scope)) == [
        wt, os.path.join(wt, 'tmp', 'sub'),
    ]
