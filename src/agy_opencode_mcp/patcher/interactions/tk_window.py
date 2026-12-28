"""Desktop approval interactor built with the standard-library tkinter/ttk."""

from __future__ import annotations

import contextlib
import sys
import webbrowser
from typing import Any

from ..interfaces import ApprovalDecision, ApprovalInteractor, UpdatePlan
from .cli import CliApprovalInteractor


class _TkUnavailable(RuntimeError):
    """Internal signal that Tk could not be opened on this machine."""


def _truncate(text: str | None, limit: int) -> str:
    if not text:
        return ""
    cleaned = text.strip()
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned
    if limit == 1:
        return "…"
    return cleaned[: limit - 1].rstrip() + "…"


def _stdin_is_interactive() -> bool:
    stream = sys.stdin
    checker = getattr(stream, "isatty", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except Exception:
        return False


class TkApprovalWindow:
    """Show available component updates in a Tk window with per-component checkboxes."""

    source = "tk_window"

    def __init__(
        self,
        *,
        fallback: ApprovalInteractor | None = None,
        cli_interactor: CliApprovalInteractor | None = None,
        notes_limit: int = 600,
    ) -> None:
        self._fallback = fallback
        self._cli_interactor = cli_interactor
        self._notes_limit = notes_limit

    def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
        updatable = [status for status in plan.components if status.update_available]
        if not updatable:
            return ApprovalDecision(
                approved=False,
                selected_components=(),
                reason="No updates available",
                source=self.source,
            )
        try:
            return self._run_window(plan)
        except _TkUnavailable as exc:
            return self._fallback_decision(plan, str(exc))

    def _fallback_decision(
        self, plan: UpdatePlan, unavailable_reason: str
    ) -> ApprovalDecision:
        if self._fallback is not None:
            return self._fallback.request_approval(plan)
        if not _stdin_is_interactive():
            return ApprovalDecision(
                approved=False,
                selected_components=(),
                reason=f"Tk unavailable ({unavailable_reason}) and no interactive terminal",
                source=self.source,
            )
        cli = self._cli_interactor or CliApprovalInteractor()
        return cli.request_approval(plan)

    @staticmethod
    def _open_url(url: str) -> None:
        if isinstance(url, str) and url.strip().lower().startswith("https://"):
            with contextlib.suppress(Exception):
                webbrowser.open(url.strip())

    def _run_window(self, plan: UpdatePlan) -> ApprovalDecision:
        try:
            import tkinter as tk
            from tkinter import ttk
        except Exception as exc:
            raise _TkUnavailable(f"tkinter is unavailable: {exc}") from exc
        try:
            root = tk.Tk()
        except Exception as exc:
            raise _TkUnavailable(f"could not open a Tk window: {exc}") from exc
        holder: dict[str, ApprovalDecision] = {}
        try:
            root.title("AGY / OpenCode Patcher")
            root.minsize(560, 260)
            frame = ttk.Frame(root, padding=12)
            frame.pack(fill="both", expand=True)
            header = ttk.Label(
                frame,
                text=f"Available updates (checked at {plan.checked_at})",
                font=("TkDefaultFont", 11, "bold"),
            )
            header.pack(anchor="w", pady=(0, 8))
            vars_by_component: dict[str, Any] = {}
            for status in plan.components:
                item = ttk.Frame(frame)
                item.pack(fill="x", pady=4)
                if status.update_available:
                    var = tk.BooleanVar(master=root, value=True)
                    vars_by_component[status.component] = var
                    installed = status.installed_version or "not installed"
                    latest = status.latest_version or "unknown"
                    ttk.Checkbutton(
                        item,
                        text=f"{status.component}: {installed} -> {latest}",
                        variable=var,
                    ).pack(anchor="w")
                    notes = _truncate(status.release_notes, self._notes_limit)
                    if notes:
                        ttk.Label(
                            item,
                            text=notes,
                            wraplength=580,
                            justify="left",
                        ).pack(anchor="w", padx=22)
                    if status.release_url:
                        url_label = ttk.Label(
                            item,
                            text=f"Release: {status.release_url}",
                            foreground="blue",
                            cursor="hand2",
                            wraplength=580,
                        )
                        url_label.pack(anchor="w", padx=22)
                        url_label.bind(
                            "<Button-1>",
                            lambda _event, url=status.release_url: self._open_url(url),
                        )
                else:
                    installed = status.installed_version or "unknown"
                    ttk.Label(
                        item,
                        text=f"{status.component}: {installed} (up to date)",
                    ).pack(anchor="w")
            buttons = ttk.Frame(frame)
            buttons.pack(fill="x", pady=(12, 0))

            def on_update() -> None:
                selected = tuple(
                    component
                    for component, var in vars_by_component.items()
                    if bool(var.get())
                )
                if selected:
                    holder["decision"] = ApprovalDecision(
                        approved=True,
                        selected_components=selected,  # type: ignore[arg-type]
                        reason="selected via Tk window",
                        source=self.source,
                    )
                else:
                    holder["decision"] = ApprovalDecision(
                        approved=False,
                        selected_components=(),
                        reason="no components selected",
                        source=self.source,
                    )
                root.destroy()

            def on_cancel() -> None:
                holder["decision"] = ApprovalDecision(
                    approved=False,
                    selected_components=(),
                    reason="cancelled",
                    source=self.source,
                )
                root.destroy()

            ttk.Button(buttons, text="Update Selected", command=on_update).pack(
                side="right", padx=(6, 0)
            )
            ttk.Button(buttons, text="Cancel", command=on_cancel).pack(side="right")
            root.protocol("WM_DELETE_WINDOW", on_cancel)
            root.mainloop()
            return holder.get(
                "decision",
                ApprovalDecision(
                    approved=False,
                    selected_components=(),
                    reason="cancelled",
                    source=self.source,
                ),
            )
        except Exception as exc:
            with contextlib.suppress(Exception):
                root.destroy()
            raise _TkUnavailable(f"Tk window failed: {exc}") from exc


__all__ = ["TkApprovalWindow"]
