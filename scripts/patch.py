#!/usr/bin/env python3
"""Update the AGY OpenCode Delegation MCP and OpenCode CLI.

Delegates to ``agy_opencode_mcp.cli.main(["update", *argv])``. When the
repository ships a virtual environment, this script re-executes itself with
that interpreter unless it is already running under it; otherwise it adds the
repository ``src`` directory to ``sys.path`` so source checkouts work without
an editable install.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VENV_DIR = REPO_ROOT / ".venv"
_REEXEC_ENV = "AGY_OPENCODE_PATCH_REEXEC"


def venv_python_path(venv: Path = VENV_DIR, system: str | None = None) -> Path:
    """Return the Python executable path inside ``venv`` for the current platform."""
    platform = (system or sys.platform).lower()
    if platform.startswith("win"):
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _preferred_venv_python() -> Path | None:
    if os.environ.get(_REEXEC_ENV) == "1":
        return None
    python = venv_python_path()
    if not python.is_file():
        return None
    try:
        if Path(sys.executable).resolve() == python.resolve():
            return None
    except OSError:
        pass
    return python


def _invoke_cli(argv: Sequence[str]) -> int:
    src_dir = REPO_ROOT / "src"
    if src_dir.is_dir():
        src_text = str(src_dir)
        if src_text not in sys.path:
            sys.path.insert(0, src_text)
    from agy_opencode_mcp import cli

    return int(cli.main(["update", *argv]))


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    venv_python = _preferred_venv_python()
    if venv_python is not None:
        env = os.environ.copy()
        env[_REEXEC_ENV] = "1"
        completed = subprocess.run(
            [str(venv_python), str(Path(__file__).resolve()), *args],
            env=env,
            check=False,
        )
        return int(completed.returncode)
    return _invoke_cli(args)


if __name__ == "__main__":
    raise SystemExit(main())
