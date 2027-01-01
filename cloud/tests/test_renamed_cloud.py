"""`dt_cloud`, the cloud overlay's import name before the rename (`disky.renamed`): the modules themselves, `python -m`,
and the job commands the site sends (which name it so that every image, either side of the rename, runs them)."""
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ENV = {k: v for k, v in os.environ.items() if not k.startswith("R2_")}

PROBE = """
import sys
import dt_cloud.image_sha as old
import disky_cloud.image_sha as new
from dt_cloud import cost_labels
import disky_cloud.cost_labels
print(old is new, cost_labels is disky_cloud.cost_labels, new.__spec__.name, new.__package__,
      sorted(k for k in sys.modules if k.endswith('image_sha')))
"""


def run(*argv: str) -> tuple[int, str, str]:
    p = subprocess.run([sys.executable, *argv], capture_output=True, text=True, env=ENV, cwd=REPO)
    return p.returncode, p.stdout, p.stderr


def test_old_names_are_the_modules_themselves():
    assert run("-c", PROBE) == (0, "True True disky_cloud.image_sha disky_cloud ['disky_cloud.image_sha', 'dt_cloud.image_sha']\n", "")


def test_python_m_runs_the_module():
    """`python -m dt_cloud.X` (what image-run stage tasks say, `append_runner.IMAGE_PKG`) runs `disky_cloud.X`."""
    usage = "usage: python -m disky_cloud.job_backend supervise ROOT JOB_ID\n"
    assert [run("-m", f"{pkg}.job_backend") for pkg in ("dt_cloud", "disky_cloud")] == [(2, "", usage)] * 2


def test_python_m_cli():
    old, new = run("-m", "dt_cloud.cli", "--help"), run("-m", "disky_cloud.cli", "--help")
    assert [(code, out.split("\n")[0]) for code, out, _ in (old, new)] == [
        (0, "Usage: python -m dt_cloud.cli [OPTIONS] COMMAND [ARGS]..."),
        (0, "Usage: python -m disky_cloud.cli [OPTIONS] COMMAND [ARGS]..."),
    ]
    assert old[1].split("\n")[1:] == new[1].split("\n")[1:]


def site_commands() -> list[str]:
    """The `python -c` programs the site's sweep dispatchers send a job (`R2_DT_CLOUD`, `planSweepScript`)."""
    lib = REPO / "site" / "functions" / "_lib"
    return [m for f in ("sweepDispatch.ts", "planDispatch.ts") for m in re.findall(r"python -c '([^']*)'", (lib / f).read_text())]


def test_the_sites_job_commands_run():
    """They name `disky_cloud` (every live image has the rename). Each runs `dt-cloud`'s CLI here."""
    cmds = site_commands()
    assert [(c.count("from disky_cloud."), c.count("from dt_cloud.")) for c in cmds] == [(2, 0), (2, 0)]
    ref = run("-m", "disky_cloud.cli", "--help")[1].split("\n")[1:]
    assert [(code, out.split("\n")[1:] == ref) for code, out, _ in (run("-c", c, "--help") for c in cmds)] == [(0, True), (0, True)]
