#!/usr/bin/env python3
"""Uninstall and deregister the Antigravity-Delegator-MCP server.

This script uses only the Python standard library. The uninstall.ps1 and
uninstall.sh launchers locate a compatible Python interpreter before invoking it.
It reverses the changes made by scripts/setup.py: MCP registration, the companion
plugin, standalone skill, settings/state files, MCP-managed global delegation
policy rules under `~/.gemini/config/rules/`, MCP-managed OpenCode binary ONLY
inside `~/.gemini/runtime/antigravity-delegation-mcp/opencode/`, the managed
runtime virtual environment ONLY inside
`~/.gemini/runtime/antigravity-delegation-mcp/venv/`, rotated logs ONLY inside
`~/.gemini/runtime/antigravity-delegation-mcp/logs/` (unless `--keep-logs`),
optional target .gitignore entries, and the optional repository `.venv`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_NAME = "antigravity-delegation-mcp"
PLUGIN_NAME = "antigravity-delegation-mcp"
SKILL_NAME = "antigravity-delegation-mcp"
RUNTIME_DIRNAME = "antigravity-delegation-mcp"
POLICY_RULE_FILENAME = "antigravity-delegation-policy.md"
# Previous-version registrations/folders are intentionally preserved here so users
# upgrading from older releases can still uninstall those installations cleanly.
LEGACY_SERVER_NAMES = ("agy-opencode-delegation",)  # v0.4.x MCP server registration
MANAGED_RULE_MCP_NAMES = (SERVER_NAME, *LEGACY_SERVER_NAMES)
_RULE_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
LEGACY_PLUGIN_NAMES = ("opencode-delegation",)  # v0.4.x companion plugin folder
LEGACY_SKILL_NAMES = ("opencode-delegation",)  # v0.4.x standalone skill folder
LEGACY_RUNTIME_DIRNAMES = ("agy-opencode",)  # v0.4.x owner-manifest runtime folder
IGNORE_ENTRIES = (
    ".opencode-serve.pid",
    ".agents/opencode/",
    ".agents/discovery/",
)
IGNORE_MARKER = "# OpenCode delegation MCP"
VENV_DIR = REPO_ROOT / ".venv"
EGG_INFO_DIR = REPO_ROOT / "src" / "agy_opencode_delegation_mcp.egg-info"


class UninstallError(RuntimeError):
    """An actionable uninstall failure."""


def _platform(system: str | None = None) -> str:
    return (system or sys.platform).lower()


def _backup_path(path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = path.with_name(f"{path.name}.backup-{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.backup-{stamp}-{counter}")
        counter += 1
    return candidate


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _remove_tree_with_retry(
    path: Path,
    *,
    delays: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4),
) -> None:
    """Remove a directory tree, retrying transient PermissionError locks."""
    for delay in delays:
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            time.sleep(delay)
    shutil.rmtree(path)


def uninstall_mcp_config(config_path: Path, *, dry_run: bool = False) -> str:
    """Remove only our MCP server entry, preserving everything else."""
    if not config_path.exists():
        return f"MCP registration is already absent: {config_path}"

    try:
        with config_path.open("r", encoding="utf-8-sig", newline="") as handle:
            raw_text = handle.read()
    except OSError as exc:
        raise UninstallError(f"Cannot read MCP configuration {config_path}: {exc}") from exc

    if not raw_text.strip():
        return f"MCP registration is already absent: {config_path}"

    try:
        loaded = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise UninstallError(
            f"Cannot read valid JSON from {config_path}: {exc}"
        ) from exc

    if not isinstance(loaded, dict):
        raise UninstallError(f"MCP configuration must be a JSON object: {config_path}")

    servers = loaded.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise UninstallError(f"mcpServers must be a JSON object: {config_path}")

    present_names = [
        name for name in (SERVER_NAME, *LEGACY_SERVER_NAMES) if name in servers
    ]
    if not present_names:
        return f"MCP registration is already absent: {config_path}"

    if dry_run:
        return f"Would remove MCP registration: {config_path}"

    backup = _backup_path(config_path)
    shutil.copy2(config_path, backup)
    print(f"Backed up MCP configuration: {backup}")

    for name in present_names:
        del servers[name]
    loaded["mcpServers"] = servers
    _atomic_write(config_path, json.dumps(loaded, indent=2, ensure_ascii=False) + "\n")
    return f"Removed MCP registration: {config_path}"


def _remove_managed_dir(destination: Path, label: str, *, dry_run: bool = False) -> str:
    """Remove a managed directory (or symlink) if present."""
    title = label[0].upper() + label[1:]
    if destination.is_symlink():
        if dry_run:
            return f"Would remove {label}: {destination}"
        destination.unlink()
        return f"Removed {label}: {destination}"

    if not destination.exists():
        return f"{title} is already absent: {destination}"

    if not destination.is_dir():
        raise UninstallError(f"{title} destination is not a directory: {destination}")

    if dry_run:
        return f"Would remove {label}: {destination}"

    try:
        _remove_tree_with_retry(destination)
    except OSError as exc:
        raise UninstallError(
            f"Could not remove {label} {destination} "
            f"(close any program using it and retry): {exc}"
        ) from exc
    return f"Removed {label}: {destination}"


def uninstall_plugin(destination: Path, *, dry_run: bool = False) -> str:
    """Remove the companion plugin directory if it is installed."""
    return _remove_managed_dir(destination, "companion plugin", dry_run=dry_run)


def uninstall_skill(destination: Path, *, dry_run: bool = False) -> str:
    """Remove the standalone antigravity-delegation-mcp skill directory if it is installed."""
    return _remove_managed_dir(destination, "standalone skill", dry_run=dry_run)


def uninstall_state_file(state_file: Path, *, dry_run: bool = False) -> str:
    """Remove the persisted delegator toggle state file if it is present."""
    if state_file.is_dir() and not state_file.is_symlink():
        raise UninstallError(f"Delegator state file path is a directory: {state_file}")
    if not state_file.exists() and not state_file.is_symlink():
        return f"Delegator state file is already absent: {state_file}"
    if dry_run:
        return f"Would remove delegator state file: {state_file}"
    try:
        state_file.unlink()
    except FileNotFoundError:
        return f"Delegator state file is already absent: {state_file}"
    except OSError as exc:
        raise UninstallError(
            f"Could not remove delegator state file {state_file}: {exc}"
        ) from exc
    return f"Removed delegator state file: {state_file}"


def uninstall_mcp_cache(cache_dir: Path, *, dry_run: bool = False) -> str:
    """Remove Antigravity's cached MCP schema directory if present."""
    return _remove_managed_dir(cache_dir, "MCP schema cache", dry_run=dry_run)


def uninstall_runtime_dir(destination: Path, *, dry_run: bool = False) -> str:
    """Remove the owner-manifest runtime registry directory if present."""
    return _remove_managed_dir(destination, "runtime directory", dry_run=dry_run)


def uninstall_settings_file(settings_file: Path, *, dry_run: bool = False) -> str:
    """Remove the persisted model & OpenCode-location settings file if present."""
    if settings_file.is_dir() and not settings_file.is_symlink():
        raise UninstallError(f"Settings file path is a directory: {settings_file}")
    if not settings_file.exists() and not settings_file.is_symlink():
        return f"Settings file is already absent: {settings_file}"
    if dry_run:
        return f"Would remove settings file: {settings_file}"
    try:
        settings_file.unlink()
    except FileNotFoundError:
        return f"Settings file is already absent: {settings_file}"
    except OSError as exc:
        raise UninstallError(f"Could not remove settings file {settings_file}: {exc}") from exc
    return f"Removed settings file: {settings_file}"


def _is_managed_config_rule(path: Path) -> bool:
    """Return True if ``path`` is a delegation policy rule owned by this MCP."""
    if path.name == POLICY_RULE_FILENAME:
        return True
    if path.suffix.lower() != ".md" or not path.is_file():
        return False
    try:
        snippet = path.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError:
        return False
    allowed = {name.lower() for name in MANAGED_RULE_MCP_NAMES}
    match = _RULE_FRONTMATTER_RE.match(snippet)
    if match:
        for raw_line in match.group(1).splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip().lower()
            value = value.strip().strip('"').strip("'").lower()
            if key in {"mcp", "managed_by"} and value in allowed:
                return True
    lowered = snippet.lower()
    return any(f"<!-- managed-by: {name}" in lowered for name in allowed)


def uninstall_config_rules(rules_dir: Path, *, dry_run: bool = False) -> str:
    """Remove MCP-managed global delegation policy rules under `~/.gemini/config/rules/`.

    Safety invariant: NEVER removes unrelated user rules in ``rules_dir``.
    """
    if rules_dir.is_file() or (rules_dir.is_symlink() and not rules_dir.is_dir()):
        raise UninstallError(f"Global config rules path is not a directory: {rules_dir}")
    if not rules_dir.exists():
        return f"Global delegation policy rules are already absent: {rules_dir}"

    try:
        entries = sorted(rules_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        raise UninstallError(f"Cannot read global config rules directory {rules_dir}: {exc}") from exc

    matched: list[Path] = []
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            continue
        if _is_managed_config_rule(entry):
            matched.append(entry)

    if not matched:
        return f"Global delegation policy rules are already absent: {rules_dir}"

    messages: list[str] = []
    for rule_path in matched:
        if dry_run:
            messages.append(f"Would remove global delegation rule: {rule_path}")
            continue
        try:
            rule_path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise UninstallError(
                f"Could not remove global delegation rule {rule_path}: {exc}"
            ) from exc
        messages.append(f"Removed global delegation rule: {rule_path}")
    return "\n".join(messages) if messages else f"Global delegation policy rules are already absent: {rules_dir}"


def default_managed_opencode_dir() -> Path:
    return Path.home() / ".gemini" / "runtime" / RUNTIME_DIRNAME / "opencode"


def default_managed_venv_dir() -> Path:
    raw = os.environ.get("DELEGATION_RUNTIME_VENV_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "runtime" / RUNTIME_DIRNAME / "venv"


def default_log_dir() -> Path:
    raw = os.environ.get("DELEGATION_LOG_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "runtime" / RUNTIME_DIRNAME / "logs"


def _cleanup_runtime_parent(parent: Path) -> None:
    """Remove the managed runtime parent directory only when it is empty."""
    try:
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


def _normalize_managed_path(path: Path) -> Path:
    """Expand user, reject '..' traversal segments, and normalize a managed path."""
    raw = Path(path).expanduser()
    if ".." in raw.parts:
        raise UninstallError(
            f"Refusing to remove path containing '..' traversal: {raw}."
        )
    return Path(os.path.normpath(str(raw)))


def _is_current_python_in_venv(venv_dir: Path) -> bool:
    """Return True if the currently executing interpreter lives inside ``venv_dir``."""
    try:
        resolved_venv = Path(venv_dir).expanduser().resolve()
    except OSError:
        resolved_venv = Path(venv_dir).expanduser()
    for raw in (sys.executable, sys.prefix):
        if not raw:
            continue
        try:
            if Path(raw).expanduser().parent.resolve().is_relative_to(resolved_venv):
                return True
            if Path(raw).expanduser().resolve().is_relative_to(resolved_venv):
                return True
        except (OSError, ValueError):
            continue
    return False


def uninstall_managed_opencode(managed_opencode_dir: Path, *, dry_run: bool = False) -> str:
    """Remove ONLY the MCP-managed OpenCode directory (`.../antigravity-delegation-mcp/opencode`).

    Safety invariant: NEVER removes any externally installed user OpenCode binary
    or shared global OpenCode config/data (`~/.config/opencode`, `~/.local/share/opencode`).
    """
    resolved = _normalize_managed_path(managed_opencode_dir)
    parts = [p.lower() for p in resolved.parts]
    if len(parts) < 2 or parts[-2:] != [RUNTIME_DIRNAME.lower(), "opencode"]:
        raise UninstallError(
            "Refusing to remove non-managed OpenCode path: "
            f"{resolved} (expected .../antigravity-delegation-mcp/opencode)."
        )
    message = _remove_managed_dir(resolved, "MCP-managed OpenCode binary", dry_run=dry_run)
    # Clean up the parent `~/.gemini/runtime/antigravity-delegation-mcp/` if now empty.
    if not dry_run:
        _cleanup_runtime_parent(resolved.parent)
    return message


def uninstall_managed_venv(managed_venv_dir: Path, *, dry_run: bool = False) -> str:
    """Remove ONLY the MCP-managed runtime venv (`.../antigravity-delegation-mcp/venv`).

    Safety invariant: NEVER removes any externally managed or arbitrary virtual
    environment outside the dedicated managed runtime directory.
    """
    resolved = _normalize_managed_path(managed_venv_dir)
    parts = [p.lower() for p in resolved.parts]
    if len(parts) < 2 or parts[-2:] != [RUNTIME_DIRNAME.lower(), "venv"]:
        raise UninstallError(
            "Refusing to remove non-managed virtual environment path: "
            f"{resolved} (expected .../antigravity-delegation-mcp/venv)."
        )
    message = _remove_managed_dir(
        resolved, "MCP-managed runtime virtual environment", dry_run=dry_run
    )
    if not dry_run:
        _cleanup_runtime_parent(resolved.parent)
    return message


def uninstall_log_dir(log_dir: Path, *, dry_run: bool = False) -> str:
    """Remove ONLY the MCP runtime log directory (`.../antigravity-delegation-mcp/logs`).

    Safety invariant: NEVER removes arbitrary directories outside the dedicated
    managed runtime directory.
    """
    resolved = _normalize_managed_path(log_dir)
    parts = [p.lower() for p in resolved.parts]
    if len(parts) < 2 or parts[-2:] != [RUNTIME_DIRNAME.lower(), "logs"]:
        raise UninstallError(
            "Refusing to remove non-managed log directory: "
            f"{resolved} (expected .../antigravity-delegation-mcp/logs)."
        )
    message = _remove_managed_dir(resolved, "MCP runtime log directory", dry_run=dry_run)
    if not dry_run:
        _cleanup_runtime_parent(resolved.parent)
    return message


def _git_root(target: Path) -> Path:
    if not target.is_dir():
        raise UninstallError(f"Target repository directory does not exist: {target}")
    result = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "not a Git work tree"
        raise UninstallError(f"Invalid target repository {target}: {detail}")
    return Path(result.stdout.strip()).resolve()


def clean_target_gitignore(target: Path, *, dry_run: bool = False) -> str:
    """Remove only the audit entries setup.py appended to a Git work tree."""
    root = _git_root(target.expanduser().resolve())
    ignore_path = root / ".gitignore"
    if not ignore_path.exists():
        return f"Target .gitignore is already clean: {ignore_path}"

    try:
        with ignore_path.open("r", encoding="utf-8", newline="") as handle:
            content = handle.read()
    except OSError as exc:
        raise UninstallError(f"Cannot read target .gitignore {ignore_path}: {exc}") from exc

    removable = set(IGNORE_ENTRIES) | {IGNORE_MARKER}
    kept: list[str] = []
    removed = False
    for line in content.splitlines(keepends=True):
        if line.rstrip("\r\n").strip() in removable:
            removed = True
            continue
        kept.append(line)

    if not removed:
        return f"Target .gitignore is already clean: {ignore_path}"

    if dry_run:
        return f"Would clean target .gitignore: {ignore_path}"

    _atomic_write(ignore_path, "".join(kept))
    return f"Cleaned target .gitignore: {ignore_path}"


def remove_venv(*, dry_run: bool = False) -> str:
    """Remove the repository .venv and editable-install metadata when requested."""
    targets = (VENV_DIR, EGG_INFO_DIR)
    messages: list[str] = []
    for target in targets:
        if target.is_symlink():
            if dry_run:
                messages.append(f"Would remove: {target}")
            else:
                target.unlink()
                messages.append(f"Removed: {target}")
            continue
        if not target.exists():
            messages.append(f"Already absent: {target}")
            continue
        if dry_run:
            messages.append(f"Would remove: {target}")
            continue
        try:
            if target.is_dir():
                _remove_tree_with_retry(target)
            else:
                target.unlink()
        except OSError as exc:
            raise UninstallError(f"Could not remove {target}: {exc}") from exc
        messages.append(f"Removed: {target}")
    return "\n".join(messages)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Show changes without writing files")
    parser.add_argument(
        "--keep-logs",
        action="store_true",
        dest="keep_logs",
        help="Keep rotated runtime logs under ~/.gemini/runtime/antigravity-delegation-mcp/logs",
    )
    parser.add_argument(
        "--remove-venv",
        action="store_true",
        help="Also remove the repository .venv and editable-install metadata",
    )
    parser.add_argument(
        "--target-repo",
        action="append",
        default=[],
        type=Path,
        help="Remove recommended .gitignore entries from this Git work tree; repeatable",
    )
    parser.add_argument("--install-prerequisites", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--config-path", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--plugin-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--skill-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--state-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--mcp-cache-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--runtime-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--settings-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--rules-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--managed-opencode-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--managed-venv-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--log-dir", type=Path, help=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if sys.version_info < (3, 11):
        print("error: Python 3.11 or newer is required.", file=sys.stderr)
        return 1

    home = Path.home()
    config_path = (
        args.config_path
        or home / ".gemini" / "config" / "mcp_config.json"
    ).expanduser()
    plugin_dir = (
        args.plugin_dir
        or home / ".gemini" / "config" / "plugins" / PLUGIN_NAME
    ).expanduser()
    skill_dir = (
        args.skill_dir
        or home / ".gemini" / "config" / "skills" / SKILL_NAME
    ).expanduser()
    state_file = (
        args.state_file
        or home / ".gemini" / "config" / "agy-opencode-state.json"
    ).expanduser()
    mcp_cache_dir = (
        args.mcp_cache_dir
        or home / ".gemini" / "antigravity" / "mcp" / SERVER_NAME
    ).expanduser()
    runtime_dir = (
        args.runtime_dir
        or home / ".gemini" / "run" / RUNTIME_DIRNAME
    ).expanduser()
    settings_file = (
        args.settings_file
        or home / ".gemini" / "config" / "antigravity-delegation-mcp-settings.json"
    ).expanduser()
    rules_dir = (
        args.rules_dir
        or home / ".gemini" / "config" / "rules"
    ).expanduser()
    managed_opencode_dir = (
        args.managed_opencode_dir
        or home / ".gemini" / "runtime" / RUNTIME_DIRNAME / "opencode"
    ).expanduser()
    managed_venv_dir = (
        args.managed_venv_dir
        or default_managed_venv_dir()
    ).expanduser()
    log_dir = (
        args.log_dir
        or default_log_dir()
    ).expanduser()

    # Previous-version cleanup only targets default locations when the caller did not
    # pass an explicit override for that managed directory category.
    legacy_plugin_dirs = (
        []
        if args.plugin_dir is not None
        else [
            (home / ".gemini" / "config" / "plugins" / name).expanduser()
            for name in LEGACY_PLUGIN_NAMES
        ]
    )
    legacy_skill_dirs = (
        []
        if args.skill_dir is not None
        else [
            (home / ".gemini" / "config" / "skills" / name).expanduser()
            for name in LEGACY_SKILL_NAMES
        ]
    )
    legacy_cache_dirs = (
        []
        if args.mcp_cache_dir is not None
        else [
            (home / ".gemini" / "antigravity" / "mcp" / name).expanduser()
            for name in LEGACY_SERVER_NAMES
        ]
    )
    legacy_runtime_dirs = (
        []
        if args.runtime_dir is not None
        else [
            (home / ".gemini" / "run" / name).expanduser()
            for name in LEGACY_RUNTIME_DIRNAMES
        ]
    )

    try:
        print(uninstall_mcp_config(config_path, dry_run=args.dry_run))
        print(uninstall_plugin(plugin_dir, dry_run=args.dry_run))
        print(uninstall_skill(skill_dir, dry_run=args.dry_run))
        print(uninstall_state_file(state_file, dry_run=args.dry_run))
        print(uninstall_settings_file(settings_file, dry_run=args.dry_run))
        print(uninstall_config_rules(rules_dir, dry_run=args.dry_run))
        print(uninstall_mcp_cache(mcp_cache_dir, dry_run=args.dry_run))
        print(uninstall_runtime_dir(runtime_dir, dry_run=args.dry_run))
        print(uninstall_managed_opencode(managed_opencode_dir, dry_run=args.dry_run))
        if _is_current_python_in_venv(managed_venv_dir):
            print(
                "Skipped removing active managed runtime venv while running inside it: "
                f"{managed_venv_dir}. Exit this environment and delete that folder "
                "(or run uninstall from an external Python) to finish cleanup."
            )
        else:
            print(uninstall_managed_venv(managed_venv_dir, dry_run=args.dry_run))
        if args.keep_logs:
            print(f"Kept MCP runtime log directory (--keep-logs): {log_dir}")
        else:
            print(uninstall_log_dir(log_dir, dry_run=args.dry_run))
        for legacy_dir in legacy_plugin_dirs:
            if legacy_dir.is_symlink() or legacy_dir.exists():
                print(uninstall_plugin(legacy_dir, dry_run=args.dry_run))
        for legacy_dir in legacy_skill_dirs:
            if legacy_dir.is_symlink() or legacy_dir.exists():
                print(uninstall_skill(legacy_dir, dry_run=args.dry_run))
        for legacy_dir in legacy_cache_dirs:
            if legacy_dir.is_symlink() or legacy_dir.exists():
                print(uninstall_mcp_cache(legacy_dir, dry_run=args.dry_run))
        for legacy_dir in legacy_runtime_dirs:
            if legacy_dir.is_symlink() or legacy_dir.exists():
                print(uninstall_runtime_dir(legacy_dir, dry_run=args.dry_run))
        for target in args.target_repo:
            print(clean_target_gitignore(target, dry_run=args.dry_run))
        if args.remove_venv:
            print(remove_venv(dry_run=args.dry_run))
    except UninstallError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(
        "\nDry run complete; no uninstall files were changed."
        if args.dry_run
        else "\nUninstall complete."
    )
    print(f"MCP configuration: {config_path}")
    print(f"Companion plugin: {plugin_dir}")
    print(f"Standalone skill: {skill_dir}")
    print(f"Delegator state file: {state_file}")
    print(f"Settings file: {settings_file}")
    print(f"Global config rules directory: {rules_dir}")
    print(f"MCP schema cache: {mcp_cache_dir}")
    print(f"Runtime directory: {runtime_dir}")
    print(f"MCP-managed OpenCode directory: {managed_opencode_dir}")
    print(f"MCP-managed runtime venv: {managed_venv_dir}")
    if args.keep_logs:
        print(f"MCP runtime logs (kept): {log_dir}")
    else:
        print(f"MCP runtime logs: {log_dir}")
    if not args.dry_run:
        print(
            "Restart Antigravity to apply removal of the MCP server, "
            "companion plugin, and standalone skill."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
