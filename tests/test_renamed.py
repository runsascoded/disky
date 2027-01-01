"""`disk_tree`, the engine's import name before the rename (`disky.renamed`): each old name is the module itself, and
`python -m disk_tree` runs the engine."""
import subprocess
import sys

PROBE = """
import sys
import disk_tree.listing_format as old
import disky.listing_format as new
from disk_tree.find import groups
import disky.find.groups
print(old is new, groups is disky.find.groups, new.__spec__.name, new.__package__, disky.find.groups.__spec__.name,
      sorted(k for k in sys.modules if k.endswith('listing_format')))
"""


def run(*argv: str) -> tuple[int, str, str]:
    p = subprocess.run([sys.executable, *argv], capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def test_old_names_are_the_modules_themselves():
    """Imported first under the old name, in a fresh interpreter: one module object, its own spec and package kept."""
    assert run("-c", PROBE) == (0, "True True disky.listing_format disky disky.find.groups "
                                   "['disk_tree.listing_format', 'disky.listing_format']\n", "")


def test_python_m_disk_tree_runs_the_engine():
    code, out, err = run("-m", "disk_tree", "--help")
    assert (code, out, err) == run("-m", "disky", "--help")
    assert (code, out.split("\n")[0]) == (0, "Usage: disk-tree [OPTIONS] COMMAND [ARGS]...")
