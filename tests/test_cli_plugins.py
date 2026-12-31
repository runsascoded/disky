"""The engine's root command and its `disky.commands` plugins (`disk_tree.cli.base`): a plugin runs under its name and
its aliases, is listed in `--help` under its distribution's summary, and is imported only when it runs."""

from __future__ import annotations

import re
from importlib.metadata import EntryPoint

import pytest
from click import command, echo
from click.testing import CliRunner

from disk_tree.cli import base
from disk_tree.cli.main import cli

LOADS: list[str] = []


@command()
def demo() -> None:
    """The demo plugin."""
    echo("demo ran")


@command()
def other() -> None:
    """A plugin claiming a name the engine's own command holds."""
    echo("other ran")


class Recording(EntryPoint):
    """An entry point that records each load, so a test sees when a plugin is imported."""

    def load(self):
        LOADS.append(self.name)
        return super().load()


def ep(name: str, value: str = f"{__name__}:demo") -> EntryPoint:
    return Recording(name=name, value=value, group=base.PLUGINS)


@pytest.fixture
def installed(monkeypatch):
    """`demo` (alias `d`) installed, and `tiers` claimed by another plugin (the engine's own command keeps it)."""
    LOADS.clear()
    eps = [ep("demo"), ep("d"), ep("tiers", f"{__name__}:other")]
    monkeypatch.setattr(base, "entry_points", lambda group: [e for e in eps if e.group == group])
    monkeypatch.setattr(base, "summary", lambda e: f"summary of {e.value}")


def help_rows(text: str) -> list[tuple[str, str]]:
    """The `Commands:` section of a `--help` as `(label, first line of its help)` rows."""
    section = text.split("Commands:\n", 1)[1]
    rows = []
    for line in section.splitlines():
        if m := re.match(r"^  (\S+(?: \([^)]*\))?)\s{2,}(.*)$", line):
            rows.append((m[1], m[2]))
    return rows


def test_plugins_groups_aliases_by_target(installed):
    assert {name: (e.value, aliases) for name, (e, aliases) in base.plugins().items()} == {
        "demo": (f"{__name__}:demo", ["d"]),
        "tiers": (f"{__name__}:other", []),
    }


def test_a_plugin_runs_under_its_name_and_its_aliases(installed):
    r = CliRunner()
    assert [(x.exit_code, x.output) for x in (r.invoke(cli, ["demo"]), r.invoke(cli, ["d"]))] == [(0, "demo ran\n"), (0, "demo ran\n")]
    assert LOADS == ["demo", "demo"]


def test_the_engines_own_command_wins_a_clash(installed, monkeypatch):
    r = CliRunner().invoke(cli, ["tiers", "--help"], prog_name="disky")
    monkeypatch.setattr(base, "entry_points", lambda group: [])
    alone = CliRunner().invoke(cli, ["tiers", "--help"], prog_name="disky")
    assert (r.exit_code, r.output) == (0, alone.output)
    assert LOADS == []


def test_help_lists_a_plugin_without_importing_it(installed):
    r = CliRunner().invoke(cli, ["--help"], prog_name="disky")
    assert r.exit_code == 0
    rows = help_rows(r.output)
    own = sorted(n for n, c in cli.commands.items() if not c.hidden)
    assert "tiers" in own
    assert [label for label, _ in rows] == sorted([*own, "demo (d)"], key=lambda s: s.split(" ")[0])
    assert dict(rows)["demo (d)"] == f"summary of {__name__}:demo"
    assert LOADS == []


def test_no_plugins_installed(monkeypatch):
    monkeypatch.setattr(base, "entry_points", lambda group: [])
    assert base.plugins() == {}
    r = CliRunner().invoke(cli, ["--help"], prog_name="disky")
    assert [label for label, _ in help_rows(r.output)] == sorted(n for n, c in cli.commands.items() if not c.hidden)
