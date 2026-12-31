"""`disk-tree tidy` — the laptop's scheduled cleanup and low-space alert.

Steps, each reported with what it removed and the change in free space (`statvfs`, which other
processes' writes move too):
1. wrangler's debug logs older than `-w` days: every wrangler run in every project writes one to
   `~/Library/Preferences/.wrangler/logs` (about 170 MiB a day here, 2026-12);
2. `uv cache prune`: uv's unreachable cache entries (a venv keeps its own clones of what it uses);
3. the worktrees `disk-tree worktrees` marks `GC` under each `-g` root, removed with
   `git worktree remove` (never `--force`: the branch survives, and git refuses a dirty tree);
4. a report of `tmp/` scratch untouched for `-s` days, per repo and worktree (report only: the
   owning session decides);
5. what grew since the previous scan (`disk-tree growth`, with `-p`), and a macOS notification
   naming the top growers when free space is below `-f`.

Not `pnpm store prune`: it deletes every store file whose link count is 1 (pnpm 10.19's
`prune`), and on APFS pnpm imports packages into `node_modules` as clones, so every store file has
link count 1. A prune would free only the blocks no `node_modules` shares (4.4 of 17.6 GiB,
2026-12-31), and the next installs would download copies that share nothing.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime

from click import option
from humanize import naturalsize

from disk_tree.cli.base import cli

DAY = 86400
WRANGLER_LOG_DIRS = ('~/Library/Preferences/.wrangler/logs', '~/.config/.wrangler/logs', '~/.wrangler/logs')
WRANGLER_LOG = re.compile(r'wrangler-.*\.log$')


def free_bytes(path: str = '~') -> int:
    st = os.statvfs(os.path.expanduser(path))
    return st.f_bavail * st.f_frsize


def _fmt(n: int) -> str:
    return naturalsize(n, binary=True, format='%.3g')


def _signed(n: int) -> str:
    return ('+' if n >= 0 else '-') + _fmt(abs(n))


@dataclass
class Step:
    name: str
    lines: list[str] = field(default_factory=list)
    removed: int = 0  # bytes the step itself counted as removed (allocated blocks)
    free_delta: int | None = None


def old_files(d: str, days: float, now: float, pattern: re.Pattern = WRANGLER_LOG) -> list[tuple[str, int]]:
    """`(path, allocated bytes)` of the files in `d` (not recursive) named like `pattern` and
    last modified more than `days` ago, oldest first."""
    if not os.path.isdir(d):
        return []
    out = []
    for e in os.scandir(d):
        if not e.is_file(follow_symlinks=False) or not pattern.match(e.name):
            continue
        st = e.stat(follow_symlinks=False)
        if now - st.st_mtime > days * DAY:
            out.append((st.st_mtime, e.path, st.st_blocks * 512))
    return [(p, n) for _, p, n in sorted(out)]


def wrangler_logs(days: float, dry_run: bool, now: float) -> Step:
    s = Step('wrangler logs')
    for d in WRANGLER_LOG_DIRS:
        d = os.path.expanduser(d)
        files = old_files(d, days, now)
        if not files:
            continue
        n = sum(b for _, b in files)
        if not dry_run:
            for p, _ in files:
                os.unlink(p)
        s.removed += n
        s.lines.append(f"{'would delete' if dry_run else 'deleted'} {len(files)} logs older than {days:g} d in {d} ({_fmt(n)})")
    if not s.lines:
        s.lines.append(f'no wrangler logs older than {days:g} d')
    return s


#: How long `uv cache prune` waits for uv's cache lock. A running `uv run` holds a shared lock for
#: its whole life (a long-lived `uv run --script` watcher blocks every prune), and `--force` could
#: delete files a running script still imports, so a held lock skips the step instead.
UV_LOCK_TIMEOUT = 60


def lock_holders(path: str) -> list[str]:
    """`pid command` of each process with `path` open (`lsof`)."""
    r = subprocess.run(['lsof', '-t', path], capture_output=True, text=True)
    out = []
    for pid in sorted(set(r.stdout.split()), key=int):
        ps = subprocess.run(['ps', '-o', 'command=', '-p', pid], capture_output=True, text=True)
        out.append(f'{pid} {ps.stdout.strip()[:120]}')
    return out


def uv_prune(dry_run: bool) -> Step:
    s = Step('uv cache prune')
    if dry_run:
        s.lines.append('would run `uv cache prune`')
        return s
    env = {**os.environ, 'UV_LOCK_TIMEOUT': str(UV_LOCK_TIMEOUT)}
    r = subprocess.run(['uv', 'cache', 'prune'], capture_output=True, text=True, env=env)
    out = [ln for ln in (r.stdout + r.stderr).splitlines() if ln.strip()]
    if r.returncode and any('waiting for lock' in ln for ln in out):
        s.lines.append(f"skipped: uv's cache is in use (lock held over {UV_LOCK_TIMEOUT} s) by:")
        lock = os.path.join(os.environ.get('UV_CACHE_DIR') or os.path.expanduser('~/.cache/uv'), '.lock')
        s.lines.extend(f'  {h}' for h in lock_holders(lock))
        return s
    s.lines.extend(out[-3:] or ['(no output)'])
    if r.returncode:
        s.lines.append(f'`uv cache prune` exited {r.returncode}')
    return s


def gc_worktrees(roots: list[str], depth: int, idle: float, dry_run: bool, now: float) -> tuple[Step, list[str]]:
    """Remove (or, dry, list) the `GC` worktrees under `roots`. Also returns every repo and
    worktree path found, for the scratch report."""
    from disk_tree.cli import worktrees as W
    s = Step('worktree GC')
    pids = W.cwd_pids()
    bases: list[str] = []
    for repo, scope in W.repo_scopes(roots, depth).items():
        if scope is None:
            bases.append(repo)
        for wt in W.list_worktrees(repo):
            if not W.in_scope(wt['worktree'], scope):
                continue
            w = W.audit(wt, repo, pids, exclusive=False)
            if w is None:
                continue
            bases.append(w.path)
            if w.reasons(idle, now):
                continue
            label = f"{display(w.path)} [{w.branch or 'detached ' + w.head[:10]}] ({_fmt(w.size)})"
            if dry_run:
                s.lines.append(f'would remove {label}')
                s.removed += w.size
                continue
            rc = subprocess.run(['git', '-C', repo, 'worktree', 'remove', w.path], capture_output=True, text=True)
            if rc.returncode:
                s.lines.append(f'kept {label}: {rc.stderr.strip().splitlines()[-1] if rc.stderr.strip() else "git refused"}')
            else:
                s.lines.append(f'removed {label}')
                s.removed += w.size
    if not s.lines:
        s.lines.append(f'no GC worktrees under {", ".join(roots)}')
    return s, bases


@dataclass(frozen=True)
class Scratch:
    base: str
    total: int
    stale: int
    n_stale: int
    n: int


def scratch(bases: list[str], days: float, now: float) -> list[Scratch]:
    """Per base dir with a `tmp/`: its size and the part (top-level entries) untouched for
    `days`, by newest mtime outside rebuilt dirs. A base inside another base's `tmp/` is skipped
    (its bytes are counted there). Most stale first."""
    from disk_tree.cli.worktrees import _blocks
    tmps = [os.path.join(x, 'tmp') + '/' for x in bases]
    out = []
    for b in bases:
        if any((b + '/').startswith(t) for t in tmps):
            continue
        t = os.path.join(b, 'tmp')
        if not os.path.isdir(t) or os.path.islink(t):
            continue
        total = stale = n_stale = n = 0
        for e in os.scandir(t):
            size, _, newest = _blocks(e.path)
            if not newest:
                newest = e.stat(follow_symlinks=False).st_mtime
            total += size
            n += 1
            if now - newest > days * DAY:
                stale += size
                n_stale += 1
        out.append(Scratch(b, total, stale, n_stale, n))
    return sorted(out, key=lambda s: (-s.stale, -s.total, s.base))


def display(p: str) -> str:
    home = os.path.expanduser('~')
    return '~' + p[len(home):] if p == home or p.startswith(home + '/') else p


def notify(title: str, subtitle: str, text: str) -> None:
    """A macOS notification (osascript); elsewhere, stderr."""
    if sys.platform != 'darwin':
        print(f'{title}: {subtitle}: {text}', file=sys.stderr)
        return
    def q(s: str) -> str:
        return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'
    subprocess.run(['osascript', '-e', f'display notification {q(text)} with title {q(title)} subtitle {q(subtitle)}'], check=False)


def alert_text(free: int, min_free: int, changes, top: int = 3) -> tuple[str, str, str]:
    """(title, subtitle, text) for the low-space notification: the top growers since the last scan."""
    from disk_tree.cli.growth import display as gdisplay
    grew = [c for c in changes if c.delta > 0][:top]
    text = ' · '.join(f'{gdisplay(os.path.expanduser("~"), c.path).removeprefix("~/")} {_signed(c.delta)}' for c in grew)
    return f'disky: {_fmt(free)} free', f'below {_fmt(min_free)}', text or 'no growth found since the last scan'


@cli.command('tidy')
@option('-d', '--depth', default=3, help='Levels below each `-g` root to look for repos (default 3)')
@option('-f', '--min-free', default='60G', help='Notify when free space is below this (default 60G; 0: never)')
@option('-g', '--gc-root', 'gc_roots', multiple=True, help='Remove the `GC` worktrees of repos under this dir, and report its scratch (repeatable)')
@option('-i', '--idle', default=14.0, help='Keep a worktree changed, or with a Claude session, within this many days (default 14)')
@option('-n', '--dry-run', is_flag=True, help='Report what each step would remove; remove nothing and notify nothing')
@option('-N', '--no-notify', is_flag=True, help='Never notify')
@option('-o', '--report-dir', default='~/Library/Logs/disk-tree/tidy', help='Write each run\'s report here ("" to skip)')
@option('-p', '--path-index', 'root', envvar=['DISKY_PATH_INDEX', 'DISK_TREE_PATH_INDEX'], default=None, help='Root of the scans\' path indexes, for growth since the previous scan (e.g. `r2://disk-tree/listing/laptop`)')
@option('-s', '--scratch-days', default=14.0, help='Report `tmp/` entries untouched for this many days (default 14)')
@option('-U', '--no-uv', is_flag=True, help='Skip `uv cache prune`')
@option('-w', '--wrangler-days', default=7.0, help='Delete wrangler debug logs older than this many days (default 7; 0: keep)')
def tidy_cmd(
    depth: int,
    min_free: str,
    gc_roots: tuple[str, ...],
    idle: float,
    dry_run: bool,
    no_notify: bool,
    report_dir: str,
    root: str | None,
    scratch_days: float,
    no_uv: bool,
    wrangler_days: float,
):
    """Clean up what refills the laptop's disk (wrangler logs, uv cache, GC worktrees), report stale scratch
    and growth since the last scan, and notify when free space is below `-f`."""
    from disk_tree.cli.repos import _parse_size
    now = time.time()
    floor = _parse_size(min_free)
    start = free_bytes()
    lines = [f"disk-tree tidy {datetime.now().strftime('%Y-%m-%d %H:%M')}{' (dry run)' if dry_run else ''}: {_fmt(start)} free"]

    def run(step_fn, *args) -> Step:
        before = free_bytes()
        s = step_fn(*args)
        s.free_delta = free_bytes() - before
        return s

    steps: list[Step] = []
    if wrangler_days > 0:
        steps.append(run(wrangler_logs, wrangler_days, dry_run, now))
    if not no_uv:
        steps.append(run(uv_prune, dry_run))
    bases: list[str] = []
    if gc_roots:
        before = free_bytes()
        s, bases = gc_worktrees(list(gc_roots), depth, idle, dry_run, now)
        s.free_delta = free_bytes() - before
        steps.append(s)
    for s in steps:
        tail = '' if dry_run or s.free_delta is None else f', free {_signed(s.free_delta)}'
        lines.append(f'\n{s.name}: {_fmt(s.removed)} {"would be removed" if dry_run else "removed"}{tail}')
        lines.extend(f'  {ln}' for ln in s.lines)

    if bases:
        rows = [r for r in scratch(bases, scratch_days, now) if r.stale >= 2**26][:20]
        lines.append(f'\nscratch untouched for {scratch_days:g}+ days (report only; top {len(rows)}):')
        lines.extend(f'  {_fmt(r.stale):>9} of {_fmt(r.total):>9}  ({r.n_stale}/{r.n} entries)  {display(r.base)}/tmp' for r in rows)

    end = free_bytes()
    changes = []
    if root:
        from disk_tree.cli.growth import growth, render
        try:
            g = growth(root, os.path.expanduser('~'), 5, 2**28)
            changes = g.changes
            lines.append('\ngrowth since the previous scan:')
            lines.extend(f'  {ln}' for ln in render(g, 15))
        except (SystemExit, OSError) as e:
            lines.append(f'\ngrowth: unavailable ({e})')
    lines.append(f'\nfree: {_fmt(start)} → {_fmt(end)}' + (f' (below {_fmt(floor)})' if floor and end < floor else ''))

    report = '\n'.join(lines)
    print(report)
    if report_dir and not dry_run:
        d = os.path.expanduser(report_dir)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, datetime.now().strftime('%Y-%m-%dT%H%M') + '.txt'), 'w') as f:
            f.write(report + '\n')
    if floor and end < floor and not no_notify and not dry_run:
        notify(*alert_text(end, floor, changes))
