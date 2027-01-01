"""The CLI must import without the `disky` engine installed: the Healthcheck
workflow (`.github/workflows/health.yml`) syncs only `cloud/` and runs
`dt-cloud healthcheck`; the engine is a runtime import of the commands that
aggregate listings, never a module-load dependency."""
import subprocess
import sys


def test_cli_imports_without_the_engine() -> None:
    code = (
        "import sys; sys.modules['disky'] = None; sys.modules['disky.listing'] = None\n"
        "import disky_cloud.cli; print('ok')"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert (r.returncode, r.stdout.strip(), r.stderr.strip().splitlines()[-1:] ) == (0, "ok", [])
