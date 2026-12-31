"""`disk-tree worktrees`: which linked git worktrees hold nothing of their own.

A worktree's commits live in its repo, so removing it (and keeping its branch)
loses only what the worktree alone holds:
- modified or untracked files;
- ignored files no tool rebuilds: scratch `tmp/`, an `.envrc`, data, outputs
  (dependency and build dirs like `node_modules`, `.venv` and `dist` are
  rebuilt, and a file byte-identical to the main worktree's copy isn't unique);
- on a detached HEAD, commits no branch contains (the worktree's own reflog
  goes with it).

`GC` means none of those, the worktree isn't locked, no process works in it,
and nothing in it changed within `--idle` days. Anything else is `REVIEW`, with
its reasons. A Claude session recorded there in that time is named as such: its
transcripts and memory are keyed by the path, and removing the dir strands them.

`--exclusive` adds what a removal frees (`ATTR_CMNEXT_PRIVATESIZE`, as
`overcount`): `node_modules` hardlinked from the pnpm store and `.venv`s cloned
from uv's cache free far less than their apparent size.
"""

from __future__ import annotations

import filecmp
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field

from click import argument, option
from humanize import naturalsize

from disk_tree.cli.base import cli

REGEN_NAMES = {
    'node_modules', '.venv', 'venv', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache',
    '.wrangler', '.vite', '.turbo', '.next', '.svelte-kit', '.parcel-cache', '.direnv', 'dist', 'build',
    'target', 'coverage', '.nyc_output', 'playwright-report', 'test-results', '.tox', '.nox',
    '.eslintcache', '.DS_Store', '.ipynb_checkpoints', '.pnpm-store', '.duckdb-tmp',
}
REGEN_SUFFIXES = ('.egg-info', '.tsbuildinfo', '.pyc')
PRUNE_WALK = {'node_modules', '.venv', '.git', '__pycache__', 'Library'}
CMP_MAX_FILES = 2000  # an ignored dir is compared to the main worktree's only up to this many files
DAY = 86400


def _git(cwd: str, *args: str) -> tuple[int, str]:
    # `--no-optional-locks`: `status` otherwise rewrites the index, and its mtime is an activity signal
    r = subprocess.run(['git', '--no-optional-locks', '-C', cwd, *args], capture_output=True, text=True)
    return r.returncode, r.stdout


def _blocks(path: str, regen: frozenset[str] = frozenset()) -> tuple[int, int, float]:
    """(allocated bytes, files, newest mtime outside rebuilt dirs) under `path`, symlinks not followed."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0, 0
    if not os.path.isdir(path) or os.path.islink(path):
        return st.st_blocks * 512, 1, st.st_mtime
    total, n, newest = 0, 0, 0.0
    for dp, dns, fns in os.walk(path):
        rebuilt = _regen(os.path.relpath(dp, path), regen)
        for f in fns:
            try:
                fst = os.lstat(os.path.join(dp, f))
            except OSError:
                continue
            total += fst.st_blocks * 512
            n += 1
            if not rebuilt and f != '.git':
                newest = max(newest, fst.st_mtime)
    return total, n, newest


def _regen(rel: str, extra: frozenset[str] = frozenset()) -> bool:
    """Whether a tool rebuilds `rel`: any component a dependency/build dir name (or one of `extra`)."""
    parts = [p for p in rel.rstrip('/').split('/') if p not in ('', '.')]
    return any(p in REGEN_NAMES or p in extra or p.endswith(REGEN_SUFFIXES) for p in parts)


def _same_as_main(wt: str, main: str, rel: str) -> bool:
    """True when `rel` in the worktree is a symlink, or matches the main worktree's copy byte for byte."""
    a, b = os.path.join(wt, rel.rstrip('/')), os.path.join(main, rel.rstrip('/'))
    if os.path.islink(a):
        return True
    if os.path.isfile(a):
        return os.path.isfile(b) and filecmp.cmp(a, b, shallow=False)
    if not os.path.isdir(b):
        return False
    n = 0
    for dp, _, fns in os.walk(a):
        for f in fns:
            n += 1
            if n > CMP_MAX_FILES:
                return False
            p = os.path.join(dp, f)
            q = os.path.join(b, os.path.relpath(p, a))
            if not os.path.islink(p) and not (os.path.isfile(q) and filecmp.cmp(p, q, shallow=False)):
                return False
    return True


def claude_project_dir(path: str) -> str:
    """The `~/.claude/projects` dir Claude Code keys a session in `path` by."""
    return os.path.expanduser('~/.claude/projects/' + re.sub(r'[^A-Za-z0-9]', '-', path))


def _claude_last(path: str) -> float | None:
    d = claude_project_dir(path)
    try:
        ts = [e.stat().st_mtime for e in os.scandir(d) if e.name.endswith('.jsonl')]
    except OSError:
        return None
    return max(ts) if ts else None


def cwd_pids() -> dict[int, str]:
    """pid → cwd, for every process `lsof` can see."""
    r = subprocess.run(['lsof', '-a', '-d', 'cwd', '-Fpn'], capture_output=True, text=True)
    out, pid = {}, None
    for line in r.stdout.splitlines():
        if line.startswith('p'):
            pid = int(line[1:])
        elif line.startswith('n') and pid is not None:
            out[pid] = line[1:]
    return out


@dataclass
class Worktree:
    path: str
    repo: str
    branch: str | None
    head: str
    locked: bool = False
    contained: bool = True
    pushed: bool = False
    modified: list[str] = field(default_factory=list)
    untracked: list[str] = field(default_factory=list)
    unique_ignored: list[tuple[str, int]] = field(default_factory=list)
    regen_bytes: int = 0
    regen_paths: list[str] = field(default_factory=list)
    regen_exclusive: int | None = None
    pids: list[int] = field(default_factory=list)
    claude_last: float | None = None
    last_activity: float = 0
    size: int = 0
    exclusive: int | None = None

    def reasons(self, idle_days: float, now: float) -> list[str]:
        rs = []
        if self.locked:
            rs.append('locked')
        if not self.contained:
            rs.append(f'detached HEAD {self.head[:10]} is on no branch')
        if self.modified:
            rs.append(f'{len(self.modified)} modified: ' + ', '.join(self.modified[:4]))
        if self.untracked:
            rs.append(f'{len(self.untracked)} untracked: ' + ', '.join(self.untracked[:4]))
        for rel, n in self.unique_ignored[:6]:
            rs.append(f'ignored, not rebuilt: {rel} ({naturalsize(n, binary=True, format="%.3g")})')
        if len(self.unique_ignored) > 6:
            rs.append(f'… {len(self.unique_ignored) - 6} more ignored entries')
        if self.pids:
            rs.append('processes working here: ' + ' '.join(map(str, self.pids[:8])))
        if self.claude_last and now - self.claude_last < idle_days * DAY:
            rs.append(f'Claude session active {max(0.0, now - self.claude_last) / DAY:.1f} d ago')
        elif now - self.last_activity < idle_days * DAY:
            rs.append(f'touched {max(0.0, now - self.last_activity) / DAY:.1f} d ago')
        return rs


def find_repos(root: str, depth: int) -> list[str]:
    """Main worktrees (a `.git` directory) at or under `root`, to `depth` levels."""
    root = root.rstrip('/')
    found = []
    base = root.count('/')
    for dp, dns, _ in os.walk(root):
        if os.path.isdir(os.path.join(dp, '.git')):
            found.append(dp)
        if dp.count('/') - base >= depth:
            dns[:] = []
        else:
            dns[:] = [d for d in dns if d not in PRUNE_WALK]
    return found


def repo_scopes(roots, depth: int) -> dict[str, list[str] | None]:
    """Main worktree → the dirs its linked worktrees must be at or under (None: all of them).
    Each repo whose main worktree is under a ROOT has all its worktrees audited. A ROOT inside a
    repo's tree (a linked worktree, or a dir of the main one) also audits that repo's worktrees
    at or under ROOT, so `wt/cw` is cw's worktrees, not the whole repo's."""
    scopes: dict[str, list[str] | None] = {}
    for r in roots:
        r = os.path.abspath(os.path.expanduser(r))
        for repo in find_repos(r, depth):
            scopes[repo] = None
        rc, common = _git(r, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        if rc or not common.strip():
            continue
        repo = os.path.dirname(common.strip().rstrip('/'))
        if in_scope(repo, [r]):
            continue  # ROOT holds the main worktree: `find_repos` covers it
        if repo not in scopes:
            scopes[repo] = [r]
        elif (dirs := scopes[repo]) is not None:
            dirs.append(r)
    return scopes


def in_scope(path: str, scope: list[str] | None) -> bool:
    return scope is None or any(path == d or path.startswith(d.rstrip('/') + '/') for d in scope)


def list_worktrees(repo: str) -> list[dict]:
    """`git worktree list --porcelain`, the main worktree dropped."""
    rc, out = _git(repo, 'worktree', 'list', '--porcelain')
    if rc:
        return []
    wts: list[dict] = []
    cur: dict[str, str | bool] = {}
    for line in out.splitlines() + ['']:
        if not line:
            if cur:
                wts.append(cur)
            cur = {}
            continue
        k, _, v = line.partition(' ')
        cur[k] = v or True
    return wts[1:]


def audit(
    wt: dict,
    repo: str,
    pids: dict[int, str],
    exclusive: bool,
    regen: frozenset[str] = frozenset(),
) -> Worktree | None:
    path = wt['worktree']
    if 'prunable' in wt or not os.path.isdir(path):
        return None
    br = wt.get('branch')
    w = Worktree(
        path=path, repo=repo, head=wt.get('HEAD', ''), locked='locked' in wt,
        branch=br.removeprefix('refs/heads/') if isinstance(br, str) else None,
    )
    # refs, not `git branch --contains`: in a detached worktree that lists the `(HEAD detached …)` line too
    if w.branch is None:
        w.contained = bool(_git(path, 'for-each-ref', '--contains', 'HEAD', 'refs/heads', 'refs/remotes')[1].strip())
    w.pushed = bool(_git(path, 'for-each-ref', '--contains', 'HEAD', 'refs/remotes')[1].strip())

    _, st = _git(path, 'status', '--porcelain=v1', '-z', '--ignored=matching', '--untracked-files=normal')
    ents = st.split('\0')
    i = 0
    while i < len(ents):
        ent = ents[i]
        i += 1
        if not ent:
            continue
        xy, rel = ent[:2], ent[3:]
        if xy == '??':
            w.untracked.append(rel)
        elif xy == '!!':
            n, files, _ = _blocks(os.path.join(path, rel))
            if _regen(rel, regen) or files == 0:
                w.regen_bytes += n
                w.regen_paths.append(rel)
            elif not _same_as_main(path, repo, rel):
                w.unique_ignored.append((rel, n))
        else:
            w.modified.append(rel)
            if xy[0] in 'RC':  # `-z` gives a rename's source as the next entry
                i += 1
    w.unique_ignored.sort(key=lambda t: (-t[1], t[0]))

    pre = path.rstrip('/') + '/'
    w.pids = sorted(p for p, c in pids.items() if c == path or c.startswith(pre))
    w.claude_last = _claude_last(path)
    w.size, _, newest = _blocks(path, regen)
    acts = [w.claude_last or 0, newest]
    _, ct = _git(path, 'log', '-1', '--format=%ct', 'HEAD')
    if ct.strip().isdigit():
        acts.append(int(ct.strip()))
    w.last_activity = max(acts)
    if exclusive:
        from disk_tree.extents import alloc_and_private, measure_overcount
        w.exclusive = measure_overcount(path, set()).exclusive
        w.regen_exclusive = 0
        for rel in w.regen_paths:
            p = os.path.join(path, rel.rstrip('/'))
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    w.regen_exclusive += measure_overcount(p, set()).exclusive
                elif not os.path.islink(p):
                    w.regen_exclusive += alloc_and_private(p)[1]
            except OSError:
                pass
    return w


@cli.command('worktrees')
@option('-d', '--depth', default=4, help='Levels below each ROOT to look for repos')
@option('-g', '--gc-only', is_flag=True, help='Only worktrees that hold nothing unique (`GC`)')
@option('-H', '--no-human', is_flag=True, help='Print raw bytes instead of human-readable sizes')
@option('-i', '--idle', default=7.0, help='A change or Claude session within this many days is a reason to review')
@option('-j', '--json', 'as_json', is_flag=True, help='Emit JSON')
@option('-m', '--min-size', default='0', help='Skip worktrees smaller than this (e.g. 100M)')
@option('-r', '--regen', multiple=True, help='Another dir/file name a tool rebuilds (repeatable; e.g. `.golangci-cache`)')
@option('-x', '--exclusive', is_flag=True, help='Also measure what removing each frees (macOS)')
@argument('roots', nargs=-1, required=True)
def worktrees_cmd(
    depth: int,
    gc_only: bool,
    no_human: bool,
    idle: float,
    as_json: bool,
    min_size: str,
    regen: tuple[str, ...],
    exclusive: bool,
    roots: tuple[str, ...],
):
    """Audit the linked git worktrees of repos under ROOTS: `GC` (nothing unique) or `REVIEW` (why)."""
    from disk_tree.cli.repos import _parse_size

    floor = _parse_size(min_size)
    pids = cwd_pids()
    now = time.time()
    scopes = repo_scopes(roots, depth)
    wts: list[Worktree] = []
    for repo, scope in scopes.items():
        for wt in list_worktrees(repo):
            if not in_scope(wt['worktree'], scope):
                continue
            w = audit(wt, repo, pids, exclusive, frozenset(regen))
            if w and w.size >= floor:
                wts.append(w)
    rows = [(w, w.reasons(idle, now)) for w in wts]
    if gc_only:
        rows = [(w, rs) for w, rs in rows if not rs]
    rows.sort(key=lambda t: -(t[0].exclusive if t[0].exclusive is not None else t[0].size))

    if as_json:
        print(json.dumps([{
            'path': w.path, 'repo': w.repo, 'branch': w.branch, 'head': w.head,
            'verdict': 'REVIEW' if rs else 'GC', 'reasons': rs,
            'size': w.size, 'exclusive': w.exclusive, 'regen_bytes': w.regen_bytes,
            'regen_exclusive': w.regen_exclusive, 'regen_paths': w.regen_paths,
            'unique_ignored': w.unique_ignored, 'modified': w.modified, 'untracked': w.untracked, 'pids': w.pids,
            'pushed': w.pushed, 'idle_days': round(max(0.0, now - w.last_activity) / DAY, 1),
            'claude_project': claude_project_dir(w.path) if w.claude_last else None,
        } for w, rs in rows], indent=2))
        return

    home = os.path.expanduser('~')
    fmt = (lambda n: str(n)) if no_human else (lambda n: naturalsize(n, binary=True, format='%.3g'))
    print(f"{'size':>9} {'frees':>9} {'rebuilt':>9}  {'verdict':<6} {'idle':>6}  {'pushed':<6}  path [branch]")
    for w, rs in rows:
        p = w.path.replace(home, '~', 1)
        fr = fmt(w.exclusive) if w.exclusive is not None else '-'
        rb = fmt(w.regen_exclusive if w.regen_exclusive is not None else w.regen_bytes)
        print(f"{fmt(w.size):>9} {fr:>9} {rb:>9}  {'REVIEW' if rs else 'GC':<6} "
              f"{max(0.0, now - w.last_activity) / DAY:>5.0f}d  {'yes' if w.pushed else 'no':<6}  "
              f"{p} [{w.branch or 'detached ' + w.head[:10]}]")
        for r in rs:
            print(f"{'':>46}→ {r}")
    gc = [w for w, rs in rows if not rs]
    if gc:
        tot = sum(w.exclusive if w.exclusive is not None else w.size for w in gc)
        print(f"\n{len(gc)} GC (nothing unique): {fmt(tot)}{' frees' if exclusive else ' apparent'}")
