"""The packages' import names before the rename (specs/disky-rename.md step 4): `disk_tree` for `disky`, `dt_cloud` for
`disky_cloud`. Each old name is a stub package that calls `alias(old, new)`, after which every `old.X` is the module
`new.X` itself (one object under both names, never a second copy) and `python -m old.X` runs `new.X`'s code. So a
command, script or job spec that names the old package keeps working: one a site sends an image released before or
after it, one an older coordinator submits, a deployment's own scripts. Removed with the other fallbacks, once nothing
names them."""
from __future__ import annotations

import sys
from collections.abc import Sequence
from importlib import import_module
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec
from importlib.util import find_spec, spec_from_loader
from types import CodeType, ModuleType


class Alias(MetaPathFinder, Loader):
    """The finder and loader for every name under `old.`: the module under `new.` with the same rest."""

    def __init__(self, old: str, new: str) -> None:
        self.old, self.new = old, new

    def real(self, name: str) -> str:
        return self.new + name[len(self.old):]

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        if not fullname.startswith(self.old + "."):
            return None
        real = find_spec(self.real(fullname))
        if real is None:
            # Not under the new name: a module still in the old package's own dir (a deployment's file that hasn't
            # moved) is found there by the usual finders.
            return None
        return spec_from_loader(fullname, self, origin=real.origin, is_package=real.submodule_search_locations is not None)

    def create_module(self, spec: ModuleSpec) -> ModuleType:
        module = import_module(self.real(spec.name))
        # The import system stamps this alias's spec and package on whatever module it's handed; `exec_module` puts
        # the real module's back.
        spec.loader_state = (module.__spec__, module.__package__)
        return module

    def exec_module(self, module: ModuleType) -> None:
        spec = module.__spec__
        assert spec is not None and spec.loader is self
        module.__spec__, module.__package__ = spec.loader_state

    def get_code(self, fullname: str) -> CodeType | None:
        """What `python -m old.X` runs (runpy asks the loader): `new.X`'s code, as `__main__`."""
        real = find_spec(self.real(fullname))
        if real is None or real.loader is None:
            raise ImportError(f"no module named {self.real(fullname)!r} (for {fullname!r})")
        get_code = getattr(real.loader, "get_code")
        code: CodeType | None = get_code(real.name)
        return code


def alias(old: str, new: str) -> None:
    """Serve every `old.X` as `new.X` (idempotent)."""
    if not any(isinstance(f, Alias) and f.old == old for f in sys.meta_path):
        sys.meta_path.insert(0, Alias(old, new))
