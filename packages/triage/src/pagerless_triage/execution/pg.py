"""Start a throwaway Postgres for tests and the chaos harness (needs ``initdb``/``pg_ctl``).

It listens only on a Unix socket in a temp dir and is stopped with ``-m immediate`` at the
end. Running as root, Postgres refuses to start; then it runs as the ``postgres`` user via
``runuser`` if that exists.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def find_pg_bin() -> Path | None:
    if found := shutil.which("pg_ctl"):
        return Path(found).parent
    for d in sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True):
        if (Path(d) / "pg_ctl").exists():
            return Path(d)
    return None


@contextmanager
def temporary_postgres(port: int = 54329) -> Iterator[str]:
    """Yields a DSN for a fresh, empty cluster."""
    bindir = find_pg_bin()
    if bindir is None:
        raise RuntimeError("Postgres binaries (initdb, pg_ctl) not found")
    root = os.geteuid() == 0
    prefix: list[str] = ["runuser", "-u", "postgres", "--"] if root else []
    tmp = Path(tempfile.mkdtemp(prefix="pagerless-pg-"))
    if root:
        shutil.chown(tmp, "postgres")
    data = tmp / "data"

    def run(*a: str) -> None:
        subprocess.run([*prefix, *a], check=True, capture_output=True, text=True)

    run(str(bindir / "initdb"), "-D", str(data), "-U", "postgres", "--auth=trust", "-E", "UTF8")
    opts = f"-p {port} -k {tmp} -c listen_addresses='' -c fsync=off -c max_connections=200"
    run(str(bindir / "pg_ctl"), "-D", str(data), "-o", opts, "-l", str(tmp / "log"), "-w", "start")
    try:
        yield f"postgresql://postgres@/postgres?host={tmp}&port={port}"
    finally:
        subprocess.run(
            [*prefix, str(bindir / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"],
            capture_output=True,
        )
        shutil.rmtree(tmp, ignore_errors=True)
