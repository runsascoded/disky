"""Open-Athena's Actions policy (since 2026-12-08): a workflow may use only GitHub-owned (`actions/*`, `github/*`) and
Open-Athena-owned actions and reusable workflows, each pinned to a full commit SHA. One disallowed or unpinned `uses:`
anywhere in a file (a composite action's steps included) fails the whole run at startup, before any job."""
from pathlib import Path
from re import fullmatch

from yaml import BaseLoader, load

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_OWNERS = {'actions', 'github', 'open-athena'}


def uses(node) -> list[str]:
    """Every `uses:` value under NODE (jobs' reusable-workflow calls, steps, composite actions' steps)."""
    if isinstance(node, dict):
        return [v for k, v in node.items() if k == 'uses'] + [u for v in node.values() for u in uses(v)]
    if isinstance(node, list):
        return [u for v in node for u in uses(v)]
    return []


def disallowed(ref: str) -> bool:
    if ref.startswith('./'):
        return False
    owner = ref.split('/')[0].lower()
    return owner not in ALLOWED_OWNERS or not fullmatch(r'[^@]+@[0-9a-f]{40}', ref)


def test_every_action_is_allowed_and_sha_pinned():
    files = sorted([*ROOT.glob('.github/workflows/*.yml'), *ROOT.glob('.github/actions/*/action.yml')])
    assert files
    refs = {str(f.relative_to(ROOT)): uses(load(f.read_text(), Loader=BaseLoader)) for f in files}
    assert {f: [r for r in rs if disallowed(r)] for f, rs in refs.items() if any(map(disallowed, rs))} == {}
