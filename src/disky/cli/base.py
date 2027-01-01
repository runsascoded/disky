"""The engine's root command (`disky`, `disky-engine`, `disk-tree`). Installed packages add commands to it through the
`disky.commands` entry-point group (`dt-cloud` adds `cloud`, alias `c`); each is imported only when it runs, so
`disky du` never pays a plugin's imports."""

from importlib.metadata import EntryPoint, entry_points

from click import Command, Context, Group, HelpFormatter, group

PLUGINS = 'disky.commands'


def plugins() -> dict[str, tuple[EntryPoint, list[str]]]:
    """`{name: (entry point, aliases)}` over the `disky.commands` entry points. Names that point at the same object are
    one command: the longest is its name, the others its aliases."""
    by_target: dict[str, list[EntryPoint]] = {}
    for ep in entry_points(group=PLUGINS):
        by_target.setdefault(ep.value, []).append(ep)
    out = {}
    for eps in by_target.values():
        eps.sort(key=lambda e: (-len(e.name), e.name))
        out[eps[0].name] = (eps[0], [e.name for e in eps[1:]])
    return out


def summary(ep: EntryPoint) -> str:
    """A plugin's one-line help without importing it: its distribution's summary."""
    return (ep.dist.metadata['Summary'] or '') if ep.dist is not None else ''


class PluginGroup(Group):
    """A group whose commands are its own plus the installed plugins'; one of its own wins a name clash."""

    def list_commands(self, ctx: Context) -> list[str]:
        own = super().list_commands(ctx)
        return sorted({*own, *plugins()})

    def get_command(self, ctx: Context, name: str) -> Command | None:
        cmd = super().get_command(ctx, name)
        if cmd is not None:
            return cmd
        for main, (ep, aliases) in plugins().items():
            if name == main or name in aliases:
                loaded = ep.load()
                if not isinstance(loaded, Command):
                    raise TypeError(f'{PLUGINS} entry point {ep.name} = {ep.value} is not a click command')
                return loaded
        return None

    def format_commands(self, ctx: Context, formatter: HelpFormatter) -> None:
        """As click's, but a plugin is listed (`name (aliases)`) under its distribution's summary, not imported."""
        own: dict[str, Command] = {}
        for name in super().list_commands(ctx):
            cmd = super().get_command(ctx, name)
            if cmd is not None and not cmd.hidden:
                own[name] = cmd
        extra: dict[str, tuple[EntryPoint, list[str]]] = {}
        for name, (ep, aliases) in plugins().items():
            names = [n for n in (name, *aliases) if n not in own]  # a name the engine's own command holds isn't the plugin's
            if names:
                extra[names[0]] = (ep, names[1:])
        labels = {name: name for name in own}
        labels.update({name: f"{name} ({', '.join(aliases)})" if aliases else name for name, (_, aliases) in extra.items()})
        if not labels:
            return
        limit = formatter.width - 6 - max(map(len, labels.values()))
        rows = [(labels[name], own[name].get_short_help_str(limit) if name in own else summary(extra[name][0]))
                for name in sorted(labels)]
        with formatter.section('Commands'):
            formatter.write_dl(rows)


@group('disk-tree', cls=PluginGroup)
def cli():
    pass
