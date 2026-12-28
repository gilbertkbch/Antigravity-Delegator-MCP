"""Terminal approval interactor for the patcher."""

from __future__ import annotations

import contextlib
import re
import sys
from collections.abc import Callable
from typing import TextIO

from ..interfaces import ApprovalDecision, UpdatePlan


def _truncate(text: str | None, limit: int) -> str:
    if not text:
        return ""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return "…"
    return cleaned[: limit - 1].rstrip() + "…"


def format_plan_summary(plan: UpdatePlan, *, notes_limit: int = 600) -> str:
    """Render a human-readable summary of an :class:`UpdatePlan`."""

    lines = [f"AGY / OpenCode patcher — checked at {plan.checked_at}"]
    if not plan.has_updates:
        lines.append("All checked components are up to date.")
    else:
        lines.append("Available updates:")
    index = 1
    for status in plan.components:
        installed = status.installed_version or "unknown"
        latest = status.latest_version or "unknown"
        if status.update_available:
            lines.append(f"  [{index}] {status.component}: {installed} -> {latest}")
            index += 1
            notes = _truncate(status.release_notes, notes_limit)
            if notes:
                lines.append(f"      Release notes: {notes}")
            if status.release_url:
                lines.append(f"      Release URL: {status.release_url}")
        else:
            lines.append(f"  - {status.component}: {installed} (up to date)")
        if status.error:
            lines.append(f"      Error: {status.error}")
    return "\n".join(lines)


class CliApprovalInteractor:
    """Present the update plan in the terminal and read a selection interactively.

    ``input_stream``/``output_stream`` (or ``input_fn``/``output_fn``) can be
    injected for deterministic tests.
    """

    source = "cli"

    def __init__(
        self,
        *,
        input_stream: TextIO | None = None,
        output_stream: TextIO | None = None,
        input_fn: Callable[[str], str] | None = None,
        output_fn: Callable[[str], None] | None = None,
        notes_limit: int = 600,
        max_attempts: int = 3,
    ) -> None:
        self._input_stream = input_stream
        self._output_stream = output_stream
        self._input_fn = input_fn
        self._output_fn = output_fn
        self._notes_limit = notes_limit
        self._max_attempts = max(1, max_attempts)

    def _emit(self, text: str) -> None:
        message = text if text.endswith("\n") else text + "\n"
        if self._output_fn is not None:
            self._output_fn(message)
            return
        stream = self._output_stream if self._output_stream is not None else sys.stdout
        stream.write(message)
        with contextlib.suppress(Exception):
            stream.flush()

    def _read(self, prompt: str) -> str:
        if self._output_fn is None:
            stream = self._output_stream if self._output_stream is not None else sys.stdout
            stream.write(prompt)
            with contextlib.suppress(Exception):
                stream.flush()
        if self._input_fn is not None:
            return self._input_fn(prompt)
        if self._input_stream is not None:
            line = self._input_stream.readline()
            if line == "":
                raise EOFError
            return line.rstrip("\r\n")
        return input(prompt)

    def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
        updatable = [status for status in plan.components if status.update_available]
        self._emit(format_plan_summary(plan, notes_limit=self._notes_limit))
        if not updatable:
            return ApprovalDecision(
                approved=False,
                selected_components=(),
                reason="No updates available",
                source=self.source,
            )
        choices: dict[str, str] = {}
        for idx, status in enumerate(updatable, start=1):
            choices[str(idx)] = status.component
            choices[status.component.lower()] = status.component
        for _ in range(self._max_attempts):
            try:
                raw = self._read(
                    "Select updates [a]ll, numbers/names (e.g. 1,2), or [c]ancel: "
                ).strip().lower()
            except (EOFError, KeyboardInterrupt, OSError):
                return ApprovalDecision(
                    approved=False,
                    selected_components=(),
                    reason="cancelled (no input)",
                    source=self.source,
                )
            if raw in {"", "a", "all", "y", "yes"}:
                return ApprovalDecision(
                    approved=True,
                    selected_components=tuple(s.component for s in updatable),
                    reason="all updates selected",
                    source=self.source,
                )
            if raw in {"c", "cancel", "n", "no", "q", "quit"}:
                return ApprovalDecision(
                    approved=False,
                    selected_components=(),
                    reason="cancelled",
                    source=self.source,
                )
            parts = [part for part in re.split(r"[\s,]+", raw) if part]
            selected: list[str] = []
            valid = bool(parts)
            for part in parts:
                component = choices.get(part)
                if component is None:
                    valid = False
                    break
                if component not in selected:
                    selected.append(component)
            if valid and selected:
                return ApprovalDecision(
                    approved=True,
                    selected_components=tuple(selected),  # type: ignore[arg-type]
                    reason="selected via CLI",
                    source=self.source,
                )
            self._emit(
                "Invalid selection. Enter 'a' for all, component numbers/names, or 'c' to cancel."
            )
        self._emit("No valid selection received; cancelling.")
        return ApprovalDecision(
            approved=False,
            selected_components=(),
            reason="cancelled after invalid selection",
            source=self.source,
        )
