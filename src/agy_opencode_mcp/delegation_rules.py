"""Global delegation policy rule reader, writer, and interactive form helpers.

Default global policy location:
    `~/.gemini/config/rules/antigravity-delegation-policy.md`
(overrideable via `DELEGATION_POLICY_FILE`).
"""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from . import __version__

MCP_NAME = "antigravity-delegation-mcp"
DEFAULT_POLICY_FILENAME = "antigravity-delegation-policy.md"
EMPTY_DELEGATE_PLACEHOLDER = "_Not specified (follow default delegation rules)._"
EMPTY_DO_NOT_DELEGATE_PLACEHOLDER = "_Not specified (no additional exclusions)._"

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)


def default_policy_file() -> Path:
    """Return the global delegation policy rule path."""
    override = os.environ.get("DELEGATION_POLICY_FILE")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    return Path.home() / ".gemini" / "config" / "rules" / DEFAULT_POLICY_FILENAME


def default_plugin_rules_file() -> Path:
    """Return the installed companion plugin AGENTS.md rule path."""
    override = os.environ.get("DELEGATION_PLUGIN_RULES_FILE")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    return (
        Path.home()
        / ".gemini"
        / "config"
        / "plugins"
        / MCP_NAME
        / "rules"
        / "AGENTS.md"
    )


def _bundled_plugin_rules_file() -> Path:
    return (
        Path(__file__).resolve().parent
        / "assets"
        / "plugins"
        / MCP_NAME
        / "rules"
        / "AGENTS.md"
    )


def _repo_plugin_rules_file() -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "plugins"
        / MCP_NAME
        / "rules"
        / "AGENTS.md"
    )


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    metadata: dict[str, str] = {}
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            metadata[key] = value
    return metadata, text[match.end() :]


def _extract_section(body: str, heading: str) -> str:
    matches = list(_HEADING_RE.finditer(body))
    target = heading.strip().lower()
    for idx, match in enumerate(matches):
        if match.group(1).strip().lower() != target:
            continue
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        return body[start:end].strip()
    return ""


def _clean_user_section(raw: str, *, placeholder: str) -> str:
    cleaned = raw.strip()
    if not cleaned or cleaned == placeholder:
        return ""
    return cleaned


def parse_delegation_policy(text: str) -> tuple[dict[str, str], str, str]:
    """Parse frontmatter metadata and the two delegation sections from policy markdown."""
    metadata, body = _parse_frontmatter(text)
    raw_delegate = _extract_section(body, "What to Delegate")
    raw_not_delegate = _extract_section(body, "What Not to Delegate")
    what_to_delegate = _clean_user_section(
        raw_delegate, placeholder=EMPTY_DELEGATE_PLACEHOLDER
    )
    what_not_to_delegate = _clean_user_section(
        raw_not_delegate, placeholder=EMPTY_DO_NOT_DELEGATE_PLACEHOLDER
    )
    return metadata, what_to_delegate, what_not_to_delegate


def render_delegation_policy(
    what_to_delegate: str = "",
    what_not_to_delegate: str = "",
    *,
    mcp_name: str = MCP_NAME,
    mcp_version: str = __version__,
    updated_at: str | None = None,
) -> str:
    """Render the global `~/.gemini/config/rules/antigravity-delegation-policy.md` content."""
    stamp = updated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    delegate_text = what_to_delegate.strip()
    not_delegate_text = what_not_to_delegate.strip()

    delegate_body = delegate_text if delegate_text else EMPTY_DELEGATE_PLACEHOLDER
    not_delegate_body = (
        not_delegate_text if not_delegate_text else EMPTY_DO_NOT_DELEGATE_PLACEHOLDER
    )

    return (
        "---\n"
        f"description: Global user delegation rules for {mcp_name}.\n"
        f"mcp: {mcp_name}\n"
        f"mcp_version: {mcp_version}\n"
        f"managed_by: {mcp_name}\n"
        f"updated_at: {stamp}\n"
        "---\n\n"
        f"# Global Delegation Policy ({mcp_name} v{mcp_version})\n\n"
        f"<!-- managed-by: {mcp_name} version: {mcp_version} -->\n\n"
        "These user-configured global rules take precedence over the default "
        f"`When to Delegate` guidance in `{mcp_name}`.\n\n"
        "## What to Delegate\n\n"
        f"{delegate_body}\n\n"
        "## What Not to Delegate\n\n"
        f"{not_delegate_body}\n"
    )


def _read_default_rules_summary(
    plugin_rules_file: Path | None = None,
) -> tuple[str, str]:
    """Read the built-in `When to Delegate` section from the plugin AGENTS.md."""
    candidates = [plugin_rules_file or default_plugin_rules_file()]
    bundled_fallback = _bundled_plugin_rules_file()
    if bundled_fallback not in candidates:
        candidates.append(bundled_fallback)
    repo_fallback = _repo_plugin_rules_file()
    if repo_fallback not in candidates:
        candidates.append(repo_fallback)

    for candidate in candidates:
        try:
            if candidate.is_file():
                raw = candidate.read_text(encoding="utf-8")
                _, body = _parse_frontmatter(raw)
                section = _extract_section(body, "When to Delegate")
                return str(candidate), section or body.strip()
        except OSError:
            continue
    return str(candidates[0]), ""


@dataclass(frozen=True, slots=True)
class DelegationPolicySnapshot:
    """Snapshot of the active built-in and global user delegation rules."""

    policy_file: Path
    policy_exists: bool
    policy_content: str
    policy_metadata: dict[str, str]
    what_to_delegate: str
    what_not_to_delegate: str
    default_rules_file: str
    default_rules_summary: str
    mcp: str = MCP_NAME
    mcp_version: str = __version__

    def to_payload(
        self,
        *,
        action: str,
        ok: bool = True,
        form_status: str | None = None,
        form_source: str | None = None,
        message: str = "",
    ) -> dict[str, Any]:
        return {
            "action": action,
            "ok": ok,
            "mcp": self.mcp,
            "mcp_version": self.mcp_version,
            "policy_file": str(self.policy_file),
            "policy_exists": self.policy_exists,
            "policy_content": self.policy_content,
            "policy_metadata": dict(self.policy_metadata),
            "what_to_delegate": self.what_to_delegate,
            "what_not_to_delegate": self.what_not_to_delegate,
            "default_rules_file": self.default_rules_file,
            "default_rules_summary": self.default_rules_summary,
            "form_status": form_status,
            "form_source": form_source,
            "message": message,
        }


def read_delegation_rules(
    *,
    policy_file: Path | None = None,
    plugin_rules_file: Path | None = None,
) -> DelegationPolicySnapshot:
    """Read both the built-in plugin rule and the global user policy rule."""
    target = (policy_file or default_policy_file()).expanduser()
    default_path, default_summary = _read_default_rules_summary(plugin_rules_file)

    if target.is_file():
        try:
            content = target.read_text(encoding="utf-8")
        except OSError:
            content = ""
        metadata, what_to_delegate, what_not_to_delegate = parse_delegation_policy(
            content
        )
        return DelegationPolicySnapshot(
            policy_file=target,
            policy_exists=True,
            policy_content=content,
            policy_metadata=metadata,
            what_to_delegate=what_to_delegate,
            what_not_to_delegate=what_not_to_delegate,
            default_rules_file=default_path,
            default_rules_summary=default_summary,
        )

    return DelegationPolicySnapshot(
        policy_file=target,
        policy_exists=False,
        policy_content="",
        policy_metadata={},
        what_to_delegate="",
        what_not_to_delegate="",
        default_rules_file=default_path,
        default_rules_summary=default_summary,
    )


def write_delegation_policy(
    what_to_delegate: str = "",
    what_not_to_delegate: str = "",
    *,
    policy_file: Path | None = None,
    plugin_rules_file: Path | None = None,
    mcp_version: str = __version__,
) -> DelegationPolicySnapshot:
    """Persist the global delegation policy markdown with MCP + version metadata."""
    target = (policy_file or default_policy_file()).expanduser()
    content = render_delegation_policy(
        what_to_delegate=what_to_delegate,
        what_not_to_delegate=what_not_to_delegate,
        mcp_version=mcp_version,
    )
    _atomic_write_text(target, content)
    return read_delegation_rules(
        policy_file=target, plugin_rules_file=plugin_rules_file
    )


def delete_delegation_policy(
    *,
    policy_file: Path | None = None,
    plugin_rules_file: Path | None = None,
) -> tuple[bool, DelegationPolicySnapshot]:
    """Remove the global delegation policy file if present."""
    target = (policy_file or default_policy_file()).expanduser()
    removed = False
    if target.is_file() or target.is_symlink():
        target.unlink()
        removed = True
    return removed, read_delegation_rules(
        policy_file=target, plugin_rules_file=plugin_rules_file
    )


# ---------------------------------------------------------------------------
# Interactive Form (MCP Elicitation -> Native Tk Window -> Chat Fallback)
# ---------------------------------------------------------------------------


def build_delegation_rules_elicitation() -> tuple[str, dict[str, Any]]:
    """Build an MCP `elicit_form` spec with two optional blank fields and no suggestions."""
    message = (
        "Configure global delegation rules. "
        "Fill in either field or leave empty."
    )
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "what_to_delegate": {
                "type": "string",
                "title": "What to delegate",
                "description": "Fill in or leave empty.",
            },
            "what_not_to_delegate": {
                "type": "string",
                "title": "What not to delegate",
                "description": "Fill in or leave empty.",
            },
        },
    }
    return message, schema


def _extract_elicitation_content(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        nested = result.get("content")
        if isinstance(nested, dict):
            return nested
        if isinstance(result.get("data"), dict):
            return result["data"]
        return result
    content = getattr(result, "content", None)
    if isinstance(content, dict):
        return content
    data = getattr(result, "data", None)
    if data is not None:
        dump = getattr(data, "model_dump", None)
        if callable(dump):
            try:
                dumped = dump()
                if isinstance(dumped, dict):
                    return dumped
            except Exception:
                pass
        if isinstance(data, dict):
            return data
    return {}


async def _maybe_await(outcome: Any) -> Any:
    if inspect.isawaitable(outcome):
        return await outcome
    return outcome


def _schema_kwargs(fn: Any, message: str, schema: dict[str, Any]) -> dict[str, Any]:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    if "requested_schema" in params:
        return {"message": message, "requested_schema": schema}
    if "schema" in params:
        return {"message": message, "schema": schema}
    return {"message": message, "requested_schema": schema}


async def elicit_delegation_rules_mcp(
    ctx: Any | None,
) -> tuple[Literal["submitted", "cancelled", "declined", "unavailable"], str, str]:
    """Try presenting the two-field interactive form via MCP Elicitation."""
    if ctx is None:
        return "unavailable", "", ""

    message, schema = build_delegation_rules_elicitation()
    result: Any | None = None

    try:
        elicit_form = getattr(ctx, "elicit_form", None)
        if callable(elicit_form):
            kwargs = _schema_kwargs(elicit_form, message, schema)
            result = await _maybe_await(elicit_form(**kwargs))
        else:
            caps = getattr(ctx, "client_capabilities", None)
            elicit_cap = getattr(caps, "elicitation", None) if caps is not None else None
            supports_form = (
                elicit_cap is not None
                and (elicit_cap.form is not None or elicit_cap.url is None)
            )
            request_context = getattr(ctx, "request_context", None)
            session = getattr(request_context, "session", None) if request_context is not None else getattr(ctx, "session", None)
            session_elicit = getattr(session, "elicit_form", None)
            if not supports_form or not callable(session_elicit):
                return "unavailable", "", ""
            related_id = getattr(ctx, "request_id", None)
            try:
                outcome = session_elicit(
                    message=message,
                    requested_schema=schema,
                    related_request_id=related_id,
                )
            except TypeError:
                outcome = session_elicit(message=message, requested_schema=schema)
            result = await _maybe_await(outcome)
    except asyncio.CancelledError:
        raise
    except Exception:
        return "unavailable", "", ""

    if result is None:
        return "unavailable", "", ""

    action = getattr(result, "action", None)
    if action is None and isinstance(result, dict):
        action = result.get("action")
    if action == "accept":
        content = _extract_elicitation_content(result)
        delegate = str(content.get("what_to_delegate") or "").strip()
        not_delegate = str(content.get("what_not_to_delegate") or "").strip()
        return "submitted", delegate, not_delegate
    if action == "decline":
        return "declined", "", ""
    return "cancelled", "", ""


def _tk_display_available() -> bool:
    if os.name == "nt":
        return True
    if sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def open_tk_delegation_rules_form() -> tuple[
    Literal["submitted", "cancelled", "unavailable"], str, str
]:
    """Open a native Tkinter dialog with blank 'What to delegate' / 'What not to delegate' fields."""
    if not _tk_display_available():
        return "unavailable", "", ""
    try:
        import tkinter as tk
        from tkinter import ttk
    except Exception:
        return "unavailable", "", ""

    try:
        root = tk.Tk()
    except Exception:
        return "unavailable", "", ""

    result: dict[str, Any] = {
        "status": "cancelled",
        "what_to_delegate": "",
        "what_not_to_delegate": "",
    }

    try:
        root.title("Antigravity-Delegator-MCP — Delegation Rules")
        root.geometry("560x420")
        root.minsize(460, 340)
        try:
            root.attributes("-topmost", True)
            root.after(200, lambda: root.attributes("-topmost", False))
        except Exception:
            pass

        frame = ttk.Frame(root, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frame,
            text="What to delegate (leave empty if none):",
        ).pack(anchor=tk.W)
        delegate_text = tk.Text(frame, height=6, wrap=tk.WORD)
        delegate_text.pack(fill=tk.BOTH, expand=True, pady=(4, 12))

        ttk.Label(
            frame,
            text="What not to delegate (leave empty if none):",
        ).pack(anchor=tk.W)
        not_delegate_text = tk.Text(frame, height=6, wrap=tk.WORD)
        not_delegate_text.pack(fill=tk.BOTH, expand=True, pady=(4, 12))

        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X, pady=(4, 0))

        def on_cancel() -> None:
            result["status"] = "cancelled"
            root.destroy()

        def on_save() -> None:
            result["status"] = "submitted"
            result["what_to_delegate"] = delegate_text.get("1.0", tk.END).strip()
            result["what_not_to_delegate"] = not_delegate_text.get("1.0", tk.END).strip()
            root.destroy()

        root.protocol("WM_DELETE_WINDOW", on_cancel)
        ttk.Button(buttons, text="Cancel", command=on_cancel).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(buttons, text="Save", command=on_save).pack(side=tk.RIGHT)

        delegate_text.focus_set()
        root.mainloop()
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
        return "unavailable", "", ""

    return (
        result["status"],
        str(result["what_to_delegate"]),
        str(result["what_not_to_delegate"]),
    )


async def run_delegation_rules_form(
    ctx: Any | None = None,
    *,
    ui: Literal["auto", "elicitation", "window", "none"] = "auto",
) -> tuple[
    Literal["submitted", "cancelled", "declined", "unavailable"],
    str | None,
    str,
    str,
]:
    """Run the interactive delegation rules form using MCP Elicitation or Tk window."""
    if ui == "none":
        return "unavailable", None, "", ""

    if ui in ("auto", "elicitation"):
        status, delegate, not_delegate = await elicit_delegation_rules_mcp(ctx)
        if status != "unavailable":
            return status, "mcp_elicitation", delegate, not_delegate
        if ui == "elicitation":
            return "unavailable", None, "", ""

    if ui in ("auto", "window"):
        status_tk, delegate, not_delegate = await asyncio.to_thread(
            open_tk_delegation_rules_form
        )
        if status_tk != "unavailable":
            return status_tk, "tk_window", delegate, not_delegate

    return "unavailable", None, "", ""


__all__ = [
    "DEFAULT_POLICY_FILENAME",
    "DelegationPolicySnapshot",
    "EMPTY_DELEGATE_PLACEHOLDER",
    "EMPTY_DO_NOT_DELEGATE_PLACEHOLDER",
    "MCP_NAME",
    "build_delegation_rules_elicitation",
    "default_plugin_rules_file",
    "default_policy_file",
    "delete_delegation_policy",
    "elicit_delegation_rules_mcp",
    "open_tk_delegation_rules_form",
    "parse_delegation_policy",
    "read_delegation_rules",
    "render_delegation_policy",
    "run_delegation_rules_form",
    "write_delegation_policy",
]
