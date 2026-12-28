"""Desktop approval interactor built with the standard-library tkinter/ttk."""

from __future__ import annotations

import contextlib
import re
import sys
import webbrowser
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ..interfaces import (
    ApprovalDecision,
    ApprovalInteractor,
    ComponentVersionStatus,
    UpdatePlan,
)
from .cli import CliApprovalInteractor

DEFAULT_NOTES_LIMIT = 4000
WINDOW_TITLE = "Software Update"
RELEASE_NOTES_LABEL = "Release notes:"
RELEASE_LINK_TEXT = "View release on GitHub"

_COMPONENT_DISPLAY_NAMES = {
    "mcp": "AGY Delegation MCP",
    "opencode": "OpenCode",
}

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")


class _TkUnavailable(RuntimeError):
    """Internal signal that Tk could not be opened on this machine."""


# ---------------------------------------------------------------------------
# Pure dialog copy + Markdown helpers (deterministically unit-testable)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarkdownSpan:
    """One inline run of text inside a rendered Markdown line."""

    text: str
    bold: bool = False
    code: bool = False


@dataclass(frozen=True)
class MarkdownLine:
    """One logical line parsed from GitHub Release Markdown."""

    kind: str  # heading1 | heading2 | heading3 | bullet | paragraph | code | blank
    text: str
    spans: tuple[MarkdownSpan, ...] = ()


@dataclass(frozen=True)
class CheckboxCopy:
    """Copy for one per-component pre-checked update checkbox."""

    component: str
    label: str
    checked: bool = True


@dataclass(frozen=True)
class DialogCopy:
    """All user-visible copy for the Software Update dialog."""

    title: str
    headline: str
    subtitle: str
    checkboxes: tuple[CheckboxCopy, ...]
    warnings: tuple[str, ...]
    release_notes_label: str
    release_link_text: str
    release_url: str | None
    release_notes: str
    release_notes_component: str | None


@dataclass(frozen=True)
class _DialogWidgets:
    """Handles to the widgets built for a dialog (used by tests and callbacks)."""

    copy: DialogCopy
    vars_by_component: dict[str, Any]
    checkbuttons: tuple[Any, ...]
    warning_labels: tuple[Any, ...]
    headline_label: Any
    subtitle_label: Any
    emblem_canvas: Any
    notes_label: Any
    release_link_label: Any
    notes_text: Any
    upgrade_button: Any
    cancel_button: Any
    refresh_upgrade_state: Callable[..., None]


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


def display_component_name(component: str) -> str:
    """Return a human-friendly label for a patchable component id."""

    return _COMPONENT_DISPLAY_NAMES.get(component, component.replace("_", " ").title())


def parse_inline_markdown(text: str) -> tuple[MarkdownSpan, ...]:
    """Parse inline Markdown (``**bold**``, ```code```, links) into spans."""

    spans: list[MarkdownSpan] = []
    buf: list[str] = []
    bold = False
    code = False

    def flush() -> None:
        if not buf:
            return
        chunk = "".join(buf)
        buf.clear()
        if spans and spans[-1].bold == bold and spans[-1].code == code:
            previous = spans[-1]
            spans[-1] = MarkdownSpan(previous.text + chunk, bold, code)
        else:
            spans.append(MarkdownSpan(chunk, bold, code))

    index = 0
    length = len(text)
    while index < length:
        if not code and text.startswith("**", index):
            if bold:
                flush()
                bold = False
                index += 2
                continue
            if text.find("**", index + 2) != -1:
                flush()
                bold = True
                index += 2
                continue
        if text[index] == "`":
            if code:
                flush()
                code = False
                index += 1
                continue
            end = text.find("`", index + 1)
            if end != -1:
                flush()
                code = True
                index += 1
                continue
        if not code and text[index] == "[":
            close = text.find("](", index + 1)
            if close != -1:
                url_end = text.find(")", close + 2)
                if url_end != -1:
                    buf.append(text[index + 1 : close])
                    index = url_end + 1
                    continue
        buf.append(text[index])
        index += 1
    flush()
    return tuple(spans)


def _plain_text(spans: Sequence[MarkdownSpan]) -> str:
    return "".join(span.text for span in spans)


def parse_markdown_lines(
    markdown: str | None, *, limit: int = DEFAULT_NOTES_LIMIT
) -> list[MarkdownLine]:
    """Parse GitHub Release Markdown into renderable lines with inline spans."""

    cleaned = _truncate(markdown, limit)
    if not cleaned:
        return []

    raw_lines = cleaned.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    result: list[MarkdownLine] = []
    paragraph_buffer: list[str] = []
    in_fence = False
    in_comment = False

    def flush_paragraph() -> None:
        if not paragraph_buffer:
            return
        joined = " ".join(part.strip() for part in paragraph_buffer if part.strip())
        paragraph_buffer.clear()
        if not joined:
            return
        spans = parse_inline_markdown(joined)
        result.append(MarkdownLine("paragraph", _plain_text(spans), spans))

    def add_blank() -> None:
        if result and result[-1].kind != "blank":
            result.append(MarkdownLine("blank", ""))

    for raw_line in raw_lines:
        stripped = raw_line.strip()

        if stripped.startswith("```") or stripped.startswith("~~~"):
            flush_paragraph()
            in_fence = not in_fence
            continue
        if in_fence:
            result.append(
                MarkdownLine(
                    "code",
                    raw_line.rstrip(),
                    (MarkdownSpan(raw_line.rstrip(), code=True),),
                )
            )
            continue

        if in_comment:
            if "-->" in stripped:
                in_comment = False
            continue
        if stripped.startswith("<!--"):
            flush_paragraph()
            if "-->" not in stripped:
                in_comment = True
            continue

        if not stripped:
            flush_paragraph()
            add_blank()
            continue

        heading = _HEADING_RE.match(stripped)
        if heading is not None:
            flush_paragraph()
            level = len(heading.group(1))
            kind = "heading1" if level == 1 else "heading2" if level == 2 else "heading3"
            heading_text = heading.group(2).strip()
            spans = parse_inline_markdown(heading_text)
            result.append(MarkdownLine(kind, _plain_text(spans), spans))
            continue

        if (
            len(stripped) >= 3
            and stripped[0] in "-*_"
            and set(stripped) == {stripped[0]}
        ):
            flush_paragraph()
            add_blank()
            continue

        bullet = _BULLET_RE.match(raw_line)
        if bullet is not None:
            flush_paragraph()
            content = bullet.group(1).strip()
            spans = (MarkdownSpan("• ", False, False),) + parse_inline_markdown(content)
            result.append(MarkdownLine("bullet", "• " + _plain_text(spans[1:]), spans))
            continue

        if stripped.startswith(">"):
            stripped = stripped.lstrip(">").strip()
            if not stripped:
                flush_paragraph()
                add_blank()
                continue

        paragraph_buffer.append(stripped)

    flush_paragraph()
    while result and result[-1].kind == "blank":
        result.pop()
    while result and result[0].kind == "blank":
        result.pop(0)
    return result


def _fallback_release_notes(status: ComponentVersionStatus) -> str:
    name = display_component_name(status.component)
    latest = status.latest_version or "the supported version"
    installed = status.installed_version or "not detected"
    if status.component == "opencode":
        return (
            f"OpenCode {latest} is the pinned supported version for this release "
            f"(you have {installed}).\n\n"
            f"Upgrading runs `opencode upgrade {latest}` to move your installation "
            "to the version supported by this package. GitHub release notes are "
            "not published for this component."
        )
    return (
        f"No GitHub release notes were published for {name} {latest} "
        f"(you have {installed})."
    )


def build_release_notes_text(
    status: ComponentVersionStatus, *, notes_limit: int = DEFAULT_NOTES_LIMIT
) -> str:
    """Return Markdown release notes for a component, or a clean fallback note."""

    notes = _truncate(status.release_notes, notes_limit)
    if notes:
        return notes
    return _fallback_release_notes(status)


def _select_release_notes_status(
    updatable: Sequence[ComponentVersionStatus], notes_limit: int
) -> ComponentVersionStatus | None:
    for status in updatable:
        if _truncate(status.release_notes, notes_limit):
            return status
    return updatable[0] if updatable else None


def build_dialog_copy(
    plan: UpdatePlan, *, notes_limit: int = DEFAULT_NOTES_LIMIT
) -> DialogCopy:
    """Build all dialog copy from an :class:`UpdatePlan` without any timestamp."""

    updatable = [status for status in plan.components if status.update_available]
    checkboxes = tuple(
        CheckboxCopy(
            component=status.component,
            label=(
                f"{display_component_name(status.component)} "
                f"{status.latest_version or 'unknown'} "
                f"(you have {status.installed_version or 'not installed'})"
            ),
        )
        for status in updatable
    )
    warnings = tuple(
        f"{display_component_name(status.component)}: {status.error}"
        for status in plan.components
        if not status.update_available and status.error
    )

    if updatable:
        primary = updatable[0]
        headline = WINDOW_TITLE
        subtitle = (
            f"{display_component_name(primary.component)} "
            f"{primary.latest_version or 'unknown'} is now available "
            f"(you have {primary.installed_version or 'not installed'}). "
            "Would you like to upgrade now?"
        )
    else:
        headline = WINDOW_TITLE
        subtitle = "All checked components are up to date."

    notes_status = _select_release_notes_status(updatable, notes_limit)
    release_notes = (
        build_release_notes_text(notes_status, notes_limit=notes_limit)
        if notes_status is not None
        else ""
    )
    release_url = notes_status.release_url if notes_status is not None else None
    if not (isinstance(release_url, str) and release_url.strip()):
        release_url = None

    return DialogCopy(
        title=WINDOW_TITLE,
        headline=headline,
        subtitle=subtitle,
        checkboxes=checkboxes,
        warnings=warnings,
        release_notes_label=RELEASE_NOTES_LABEL,
        release_link_text=RELEASE_LINK_TEXT,
        release_url=release_url,
        release_notes=release_notes,
        release_notes_component=notes_status.component if notes_status is not None else None,
    )


def dialog_copy_text(copy: DialogCopy) -> str:
    """Flatten every visible string in a :class:`DialogCopy` for assertions."""

    parts: list[str] = [copy.title, copy.headline, copy.subtitle]
    parts.extend(item.label for item in copy.checkboxes)
    parts.extend(copy.warnings)
    parts.append(copy.release_notes_label)
    if copy.release_url:
        parts.append(copy.release_link_text)
        parts.append(copy.release_url)
    if copy.release_notes:
        parts.append(copy.release_notes)
    return "\n".join(parts)


class TkApprovalWindow:
    """Show available component updates in a classic Software Update dialog."""

    source = "tk_window"

    def __init__(
        self,
        *,
        fallback: ApprovalInteractor | None = None,
        cli_interactor: CliApprovalInteractor | None = None,
        notes_limit: int = DEFAULT_NOTES_LIMIT,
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

    @staticmethod
    def _draw_emblem(canvas: Any) -> None:
        """Draw a clean update emblem (blue circle + white down arrow + tray)."""

        canvas.create_oval(2, 2, 46, 46, fill="#007AFF", outline="#007AFF")
        canvas.create_line(
            24, 12, 24, 28, fill="white", width=4, capstyle="round"
        )
        canvas.create_polygon(15, 26, 33, 26, 24, 36, fill="white", outline="white")
        canvas.create_line(
            14, 36, 14, 40, 34, 40, 34, 36,
            fill="white", width=3, capstyle="round", joinstyle="round",
        )

    @staticmethod
    def _render_markdown(widget: Any, lines: Sequence[MarkdownLine]) -> None:
        for index, line in enumerate(lines):
            if index > 0:
                widget.insert("end", "\n")
            if line.kind == "blank":
                continue
            if line.kind in ("heading1", "heading2", "heading3"):
                widget.insert("end", line.text, (line.kind,))
                continue
            if line.kind == "code":
                widget.insert("end", line.text or " ", ("codeblock",))
                continue
            base_tag = "bullet" if line.kind == "bullet" else "paragraph"
            spans = line.spans or (MarkdownSpan(line.text),)
            for span in spans:
                tags = [base_tag]
                if span.bold:
                    tags.append("bold")
                if span.code:
                    tags.append("code")
                widget.insert("end", span.text, tuple(tags))

    def _build_dialog(
        self,
        root: Any,
        plan: UpdatePlan,
        *,
        on_upgrade: Callable[[], None],
        on_cancel: Callable[[], None],
    ) -> _DialogWidgets:
        import tkinter as tk
        import tkinter.font as tkfont
        from tkinter import ttk

        copy = build_dialog_copy(plan, notes_limit=self._notes_limit)
        root.title(copy.title)
        root.minsize(640, 520)

        try:
            default_font = tkfont.nametofont("TkDefaultFont")
            family = str(default_font.actual("family") or "TkDefaultFont")
            size = int(default_font.actual("size") or 10)
            if size <= 0:
                size = 10
        except Exception:
            family, size = "TkDefaultFont", 10

        frame = ttk.Frame(root, padding=16)
        frame.pack(fill="both", expand=True)

        header = ttk.Frame(frame)
        header.pack(fill="x")
        emblem = tk.Canvas(header, width=48, height=48, highlightthickness=0, bd=0)
        emblem.pack(side="left", anchor="n", padx=(0, 14))
        self._draw_emblem(emblem)

        right = ttk.Frame(header)
        right.pack(side="left", fill="x", expand=True)
        headline_label = ttk.Label(
            right,
            text=copy.headline,
            foreground="#007AFF",
            font=(family, size + 5, "bold"),
        )
        headline_label.pack(anchor="w")
        subtitle_label = ttk.Label(
            right,
            text=copy.subtitle,
            wraplength=520,
            justify="left",
        )
        subtitle_label.pack(anchor="w", pady=(2, 10))

        vars_by_component: dict[str, Any] = {}
        checkbuttons: list[Any] = []
        upgrade_button: Any = None

        def refresh_upgrade_state(*_args: Any) -> None:
            if upgrade_button is None:
                return
            any_selected = any(bool(var.get()) for var in vars_by_component.values())
            with contextlib.suppress(Exception):
                upgrade_button.configure(state="normal" if any_selected else "disabled")

        for item in copy.checkboxes:
            var = tk.BooleanVar(master=root, value=item.checked)
            vars_by_component[item.component] = var
            checkbutton = ttk.Checkbutton(
                right,
                text=item.label,
                variable=var,
                command=refresh_upgrade_state,
            )
            checkbutton.pack(anchor="w", pady=(0, 4))
            var.trace_add("write", refresh_upgrade_state)
            checkbuttons.append(checkbutton)

        warning_labels: list[Any] = []
        for warning in copy.warnings:
            warning_label = ttk.Label(
                right,
                text=warning,
                foreground="#B00020",
                wraplength=520,
                justify="left",
            )
            warning_label.pack(anchor="w", pady=(6, 0))
            warning_labels.append(warning_label)

        notes_frame = ttk.Frame(frame)
        notes_frame.pack(fill="both", expand=True, pady=(14, 0))
        notes_header = ttk.Frame(notes_frame)
        notes_header.pack(fill="x", pady=(0, 6))
        notes_label = ttk.Label(
            notes_header,
            text=copy.release_notes_label,
            font=(family, size, "bold"),
        )
        notes_label.pack(side="left")

        link_label: Any = None
        if copy.release_url:
            link_label = tk.Label(
                notes_header,
                text=copy.release_link_text,
                foreground="#007AFF",
                cursor="hand2",
                font=(family, size),
            )
            link_label.pack(side="right")
            link_label.bind(
                "<Button-1>",
                lambda _event, url=copy.release_url: self._open_url(url),
            )

        text_container = tk.Frame(
            notes_frame,
            background="#FFFFFF",
            highlightbackground="#C7C7CC",
            highlightcolor="#C7C7CC",
            highlightthickness=1,
            bd=0,
        )
        text_container.pack(fill="both", expand=True)
        notes_scroll = ttk.Scrollbar(text_container, orient="vertical")
        notes_text = tk.Text(
            text_container,
            wrap="word",
            height=12,
            width=64,
            bg="#FFFFFF",
            fg="#1C1C1E",
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=10,
            pady=8,
            font=(family, size),
            yscrollcommand=notes_scroll.set,
        )
        notes_scroll.configure(command=notes_text.yview)
        notes_scroll.pack(side="right", fill="y")
        notes_text.pack(side="left", fill="both", expand=True)

        notes_text.tag_configure(
            "heading1", font=(family, size + 4, "bold"), spacing1=6, spacing3=4
        )
        notes_text.tag_configure(
            "heading2", font=(family, size + 2, "bold"), spacing1=6, spacing3=3
        )
        notes_text.tag_configure(
            "heading3", font=(family, size + 1, "bold"), spacing1=4, spacing3=2
        )
        notes_text.tag_configure("paragraph", spacing1=2, spacing3=2)
        notes_text.tag_configure(
            "bullet", lmargin1=18, lmargin2=30, spacing1=2, spacing3=2
        )
        notes_text.tag_configure("bold", font=(family, size, "bold"))
        notes_text.tag_configure(
            "code", font="TkFixedFont", background="#F2F2F7"
        )
        notes_text.tag_configure(
            "codeblock",
            font="TkFixedFont",
            background="#F2F2F7",
            lmargin1=12,
            lmargin2=12,
        )
        self._render_markdown(
            notes_text, parse_markdown_lines(copy.release_notes, limit=self._notes_limit)
        )
        notes_text.configure(state="disabled")

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(14, 0))
        upgrade_button = ttk.Button(buttons, text="Upgrade", command=on_upgrade)
        upgrade_button.pack(side="right")
        cancel_button = ttk.Button(buttons, text="Cancel", command=on_cancel)
        cancel_button.pack(side="right", padx=(0, 8))

        root.bind("<Escape>", lambda _event: on_cancel())
        root.bind("<Return>", lambda _event: on_upgrade())
        root.protocol("WM_DELETE_WINDOW", on_cancel)
        refresh_upgrade_state()

        return _DialogWidgets(
            copy=copy,
            vars_by_component=vars_by_component,
            checkbuttons=tuple(checkbuttons),
            warning_labels=tuple(warning_labels),
            headline_label=headline_label,
            subtitle_label=subtitle_label,
            emblem_canvas=emblem,
            notes_label=notes_label,
            release_link_label=link_label,
            notes_text=notes_text,
            upgrade_button=upgrade_button,
            cancel_button=cancel_button,
            refresh_upgrade_state=refresh_upgrade_state,
        )

    def _run_window(self, plan: UpdatePlan) -> ApprovalDecision:
        try:
            import tkinter as tk
        except Exception as exc:
            raise _TkUnavailable(f"tkinter is unavailable: {exc}") from exc
        try:
            root = tk.Tk()
        except Exception as exc:
            raise _TkUnavailable(f"could not open a Tk window: {exc}") from exc

        holder: dict[str, ApprovalDecision] = {}
        widgets_box: list[_DialogWidgets] = []

        def on_upgrade() -> None:
            widgets = widgets_box[0] if widgets_box else None
            selected: tuple[str, ...] = ()
            if widgets is not None:
                selected = tuple(
                    component
                    for component, var in widgets.vars_by_component.items()
                    if bool(var.get())
                )
            if not selected:
                return
            holder["decision"] = ApprovalDecision(
                approved=True,
                selected_components=selected,  # type: ignore[arg-type]
                reason="selected via Tk window",
                source=self.source,
            )
            with contextlib.suppress(Exception):
                root.destroy()

        def on_cancel() -> None:
            holder["decision"] = ApprovalDecision(
                approved=False,
                selected_components=(),
                reason="cancelled",
                source=self.source,
            )
            with contextlib.suppress(Exception):
                root.destroy()

        try:
            widgets_box.append(
                self._build_dialog(
                    root, plan, on_upgrade=on_upgrade, on_cancel=on_cancel
                )
            )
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


__all__ = [
    "DEFAULT_NOTES_LIMIT",
    "RELEASE_LINK_TEXT",
    "RELEASE_NOTES_LABEL",
    "WINDOW_TITLE",
    "CheckboxCopy",
    "DialogCopy",
    "MarkdownLine",
    "MarkdownSpan",
    "TkApprovalWindow",
    "build_dialog_copy",
    "build_release_notes_text",
    "dialog_copy_text",
    "display_component_name",
    "parse_inline_markdown",
    "parse_markdown_lines",
]
