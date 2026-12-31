"""`disky cloud` (alias `disky c`): `dt-cloud`'s commands under the engine's root command, through the `disky.commands`
entry points `cloud/pyproject.toml` registers (`disk_tree.cli.base`), with `dt-cloud` kept beside it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from click.testing import CliRunner

from disk_tree.cli import base
from disk_tree.cli.main import cli
from dt_cloud.cli import main

BIN = Path(sys.executable).parent


def test_the_cloud_plugin_is_registered():
    assert {name: (ep.value, aliases) for name, (ep, aliases) in base.plugins().items()} == {
        "cloud": ("dt_cloud.cli:main", ["c"]),
    }


def test_disky_cloud_help_is_dt_clouds():
    dt = CliRunner().invoke(main, ["--help"], prog_name="dt-cloud")
    for name in ("cloud", "c"):
        r = CliRunner().invoke(cli, [name, "--help"], prog_name="disky")
        assert (r.exit_code, r.output) == (0, dt.output.replace("Usage: dt-cloud ", f"Usage: disky {name} ", 1))


def run(*argv: str, env: dict[str, str] | None = None) -> tuple[int, str]:
    r = subprocess.run([str(a) for a in argv], capture_output=True, text=True, env=env)
    return r.returncode, r.stdout


def test_the_console_scripts():
    """`disky` and `disky-engine` are the engine's root command, as `disk-tree` is; `disky c <cmd>` runs `dt-cloud <cmd>`."""
    env = {k: v for k, v in os.environ.items() if k not in ("DISKY_GIT_SHA", "DISKY_GIT_DIRTY")}
    assert [run(BIN / "dt-cloud", "image-sha", env=env), run(BIN / "disky", "c", "image-sha", env=env),
            run(BIN / "disky", "cloud", "image-sha", env=env)] == [(0, "unstamped\n")] * 3
    code, engine = run(BIN / "disk-tree", "--help")
    assert [run(BIN / name, "--help") for name in ("disky", "disky-engine")] == [
        (code, engine.replace("Usage: disk-tree ", f"Usage: {name} ", 1)) for name in ("disky", "disky-engine")
    ]


def test_the_engines_help_lists_cloud_without_importing_it():
    """`disky --help` (and any engine command) never imports `dt_cloud.cli` (duckdb, pandas, every subcommand); it lists
    `cloud (c)` under `dt-cloud`'s distribution summary."""
    probe = ("import json, sys\nfrom click import Context, HelpFormatter\nfrom disk_tree.cli.main import cli\n"
             "f = HelpFormatter(width=200)\ncli.format_commands(Context(cli), f)\n"
             "print(json.dumps(['dt_cloud.cli' in sys.modules, f.getvalue().splitlines()]))")
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout
    imported, lines = json.loads(out)
    summary = "Cloud storage usage: scans, indexes, attribution and reporting over a deployment's buckets"
    assert (imported, lines[0], [" ".join(ln.split()) for ln in lines if ln.split()[0] == "cloud"]) == (
        False, "Commands:", [f"cloud (c) {summary}"])
