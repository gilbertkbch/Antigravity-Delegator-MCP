"""Interactive setup workflow for default and 1-3 ordered fallback delegation models.

Shared across:
- Installer (`scripts/setup.py` / `setup.ps1` / `setup.sh`)
- Patcher (`agy-opencode update` / `patch.ps1` / `patch.sh`)
- CLI (`agy-opencode config setup`)

Supports both a native desktop `tkinter` dialog (`TkModelConfigWindow`) and a
searchable terminal wizard (`run_cli_model_wizard`) with graceful fallback when
a desktop display is unavailable.
"""

from __future__ import annotations

import contextlib
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .harness.runtime import detect_existing_opencode
from .settings import (
    DEFAULT_FALLBACK_MODELS,
    DEFAULT_MODEL_REF,
    MAX_FALLBACK_MODELS,
    MIN_FALLBACK_MODELS,
    DelegationSettings,
    FallbackModelOption,
    ModelRef,
    default_settings_file,
    load_settings,
    update_model_settings,
)

MODEL_SETUP_WINDOW_TITLE = "Configure Delegation Models"
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_MODEL_LINE_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._:@/-]+$")


class _TkUnavailable(RuntimeError):
    """Internal signal that a Tk window could not be opened."""


@dataclass(frozen=True, slots=True)
class ModelSetupResult:
    """Outcome of one interactive model configuration run."""

    saved: bool
    skipped: bool
    default_model: ModelRef
    fallback_models: tuple[FallbackModelOption, ...]
    settings_file: str
    ui: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "saved": self.saved,
            "skipped": self.skipped,
            "default_model": self.default_model.to_dict(),
            "fallback_models": [item.to_dict() for item in self.fallback_models],
            "settings_file": self.settings_file,
            "ui": self.ui,
            "message": self.message,
        }


def parse_opencode_models_output(output: str) -> list[str]:
    """Extract sorted, deduplicated `<provider>/<id>` lines from `opencode models` output."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw_line in (output or "").splitlines():
        line = _ANSI_ESCAPE_RE.sub("", raw_line).strip()
        if not line or " " in line or "/" not in line:
            continue
        if not _MODEL_LINE_RE.match(line):
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(line)
    cleaned.sort(key=str.lower)
    return cleaned


def discover_available_models(
    opencode_bin: str | None = None,
    *,
    settings_file: Path | None = None,
    managed_dir: Path | None = None,
    timeout_s: float = 15.0,
) -> list[str]:
    """Query `opencode models` via the detected OpenCode binary, returning `[]` on failure."""
    detected = detect_existing_opencode(
        configured=opencode_bin,
        settings_file=settings_file,
        managed_dir=managed_dir,
    )
    if detected is None:
        return []
    binary = detected[0]
    if sys.platform.startswith("win") and binary.lower().endswith((".cmd", ".bat")):
        cmd = ["cmd", "/c", binary, "models"]
    else:
        cmd = [binary, "models"]
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0:
        return []
    return parse_opencode_models_output(completed.stdout or "")


def filter_model_choices(
    models: Sequence[str],
    query: str,
    *,
    extra: Sequence[str] = (),
) -> list[str]:
    """Filter model choices by case-insensitive substring query while deduplicating."""
    merged: list[str] = []
    seen: set[str] = set()
    for item in (*extra, *models):
        text = str(item).strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        merged.append(text)
    needle = (query or "").strip().lower()
    if not needle:
        return merged
    return [item for item in merged if needle in item.lower()]


def validate_model_selection(
    default_raw: str,
    fallback_raws: Sequence[str],
) -> tuple[ModelRef, tuple[FallbackModelOption, ...]]:
    """Validate default model and 0..3 optional distinct fallback alternatives."""
    default_ref = ModelRef.from_raw(default_raw)
    if default_ref is None:
        raise ValueError(
            "Default model is required (for example `opencode/deepseek-v4.1-flash-free`)."
        )
    default_key = (default_ref.provider.lower(), default_ref.id.lower())
    seen: set[tuple[str, str]] = set()
    fallbacks: list[FallbackModelOption] = []
    for raw in fallback_raws:
        text = str(raw).strip()
        if not text:
            continue
        parsed = FallbackModelOption.from_raw(text)
        if parsed is None:
            raise ValueError(
                f"Invalid fallback model `{text}`; expected `<provider>/<id>`."
            )
        key = (parsed.provider.lower(), parsed.id.lower())
        if key == default_key:
            raise ValueError(
                f"Fallback model `{parsed.qualified}` must be different from the default model."
            )
        if key in seen:
            continue
        seen.add(key)
        fallbacks.append(parsed)
        if len(fallbacks) >= MAX_FALLBACK_MODELS:
            break

    return default_ref, tuple(fallbacks)


def _merge_seed_choices(
    current: DelegationSettings,
    available_models: Sequence[str],
) -> list[str]:
    seeds = [
        current.default_model.qualified,
        *(m.qualified for m in current.fallback_models),
        DEFAULT_MODEL_REF.qualified,
        *(m.qualified for m in DEFAULT_FALLBACK_MODELS),
    ]
    return filter_model_choices(available_models, "", extra=seeds)


@dataclass(slots=True)
class _TkModelWidgets:
    filter_var: Any
    default_var: Any
    fallback_vars: tuple[Any, Any, Any]
    default_combo: Any
    fallback_combos: tuple[Any, Any, Any]
    error_label: Any
    save_button: Any
    cancel_button: Any
    reset_button: Any
    apply_filter: Callable[[], None]
    trigger_save: Callable[[], None]
    trigger_reset: Callable[[], None]


class TkModelConfigWindow:
    """Native desktop dialog to configure default model and 1-3 ordered fallbacks."""

    def __init__(self, *, title: str = MODEL_SETUP_WINDOW_TITLE) -> None:
        self._title = title

    def _build_dialog(
        self,
        root: Any,
        *,
        current: DelegationSettings,
        available_models: Sequence[str],
        on_save: Callable[[ModelRef, tuple[FallbackModelOption, ...]], None],
        on_cancel: Callable[[], None],
    ) -> _TkModelWidgets:
        import tkinter as tk
        from tkinter import ttk

        root.title(self._title)
        root.minsize(560, 400)
        root.resizable(True, False)

        all_choices = _merge_seed_choices(current, available_models)
        fallback_defaults = [m.qualified for m in current.fallback_models]
        while len(fallback_defaults) < MAX_FALLBACK_MODELS:
            fallback_defaults.append("")

        container = ttk.Frame(root, padding=18)
        container.pack(fill="both", expand=True)

        headline = ttk.Label(
            container,
            text=self._title,
            font=("Segoe UI", 14, "bold"),
            foreground="#007AFF",
        )
        headline.pack(anchor="w")

        discovered_note = (
            f"Loaded {len(available_models)} model(s) from OpenCode. "
            if available_models
            else "Type any <provider>/<model_id> or pick from defaults. "
        )
        subtitle = ttk.Label(
            container,
            text=(
                f"{discovered_note}Choose your active default and 0-3 ordered fallback alternatives "
                "(optional). On rate-limit or usage errors, delegation tries each fallback in order "
                "without changing your active default; if none are set or all are exhausted, control "
                "hands back to Antigravity with the retry window estimate."
            ),
            wraplength=520,
            justify="left",
        )
        subtitle.pack(anchor="w", pady=(6, 12))

        filter_row = ttk.Frame(container)
        filter_row.pack(fill="x", pady=(0, 10))
        ttk.Label(filter_row, text="Filter models:").pack(side="left", padx=(0, 8))
        filter_var = tk.StringVar(value="")
        filter_entry = ttk.Entry(filter_row, textvariable=filter_var)
        filter_entry.pack(side="left", fill="x", expand=True)

        form = ttk.Frame(container)
        form.pack(fill="x", pady=(2, 8))
        form.columnconfigure(1, weight=1)

        default_var = tk.StringVar(value=current.default_model.qualified)
        ttk.Label(form, text="Default model (required):").grid(
            row=0, column=0, sticky="w", padx=(0, 10), pady=5
        )
        default_combo = ttk.Combobox(form, textvariable=default_var, values=all_choices)
        default_combo.grid(row=0, column=1, sticky="ew", pady=5)

        fb_vars_list: list[Any] = []
        fb_combos_list: list[Any] = []
        labels = (
            "Fallback 1 (optional):",
            "Fallback 2 (optional):",
            "Fallback 3 (optional):",
        )
        for idx, label_text in enumerate(labels):
            var = tk.StringVar(value=fallback_defaults[idx])
            ttk.Label(form, text=label_text).grid(
                row=idx + 1, column=0, sticky="w", padx=(0, 10), pady=5
            )
            combo = ttk.Combobox(form, textvariable=var, values=["", *all_choices])
            combo.grid(row=idx + 1, column=1, sticky="ew", pady=5)
            fb_vars_list.append(var)
            fb_combos_list.append(combo)

        error_var = tk.StringVar(value="")
        error_label = ttk.Label(
            container,
            textvariable=error_var,
            foreground="#C62828",
            wraplength=520,
            justify="left",
        )
        error_label.pack(anchor="w", pady=(4, 10))

        def apply_filter(*_args: Any) -> None:
            filtered = filter_model_choices(all_choices, filter_var.get())
            default_combo["values"] = filtered
            for combo in fb_combos_list:
                combo["values"] = ["", *filtered]

        filter_var.trace_add("write", apply_filter)

        def trigger_save() -> None:
            try:
                chosen_default, chosen_fallbacks = validate_model_selection(
                    default_var.get(),
                    [var.get() for var in fb_vars_list],
                )
            except ValueError as exc:
                error_var.set(str(exc))
                return
            error_var.set("")
            on_save(chosen_default, chosen_fallbacks)

        def trigger_reset() -> None:
            default_var.set(DEFAULT_MODEL_REF.qualified)
            for idx, var in enumerate(fb_vars_list):
                var.set(
                    DEFAULT_FALLBACK_MODELS[idx].qualified
                    if idx < len(DEFAULT_FALLBACK_MODELS)
                    else ""
                )
            error_var.set("")

        buttons = ttk.Frame(container)
        buttons.pack(fill="x", pady=(6, 0))

        reset_button = ttk.Button(buttons, text="Reset Defaults", command=trigger_reset)
        reset_button.pack(side="left")

        save_button = ttk.Button(buttons, text="Save Models", command=trigger_save)
        save_button.pack(side="right")

        cancel_button = ttk.Button(buttons, text="Keep Current", command=on_cancel)
        cancel_button.pack(side="right", padx=(0, 8))

        root.bind("<Escape>", lambda _event: on_cancel())
        root.protocol("WM_DELETE_WINDOW", on_cancel)

        return _TkModelWidgets(
            filter_var=filter_var,
            default_var=default_var,
            fallback_vars=(fb_vars_list[0], fb_vars_list[1], fb_vars_list[2]),
            default_combo=default_combo,
            fallback_combos=(fb_combos_list[0], fb_combos_list[1], fb_combos_list[2]),
            error_label=error_label,
            save_button=save_button,
            cancel_button=cancel_button,
            reset_button=reset_button,
            apply_filter=apply_filter,
            trigger_save=trigger_save,
            trigger_reset=trigger_reset,
        )

    def run(
        self,
        *,
        current: DelegationSettings,
        available_models: Sequence[str],
    ) -> tuple[ModelRef, tuple[FallbackModelOption, ...]] | None:
        """Open the modal Tk dialog and return `(default, fallbacks)` or `None` if skipped."""
        try:
            import tkinter as tk
        except Exception as exc:
            raise _TkUnavailable(f"tkinter is unavailable: {exc}") from exc
        try:
            root = tk.Tk()
        except Exception as exc:
            raise _TkUnavailable(f"could not open a Tk window: {exc}") from exc

        holder: dict[str, tuple[ModelRef, tuple[FallbackModelOption, ...]] | None] = {
            "result": None
        }

        def on_save(
            chosen_default: ModelRef,
            chosen_fallbacks: tuple[FallbackModelOption, ...],
        ) -> None:
            holder["result"] = (chosen_default, chosen_fallbacks)
            with contextlib.suppress(Exception):
                root.destroy()

        def on_cancel() -> None:
            holder["result"] = None
            with contextlib.suppress(Exception):
                root.destroy()

        try:
            self._build_dialog(
                root,
                current=current,
                available_models=available_models,
                on_save=on_save,
                on_cancel=on_cancel,
            )
            root.mainloop()
            return holder["result"]
        except Exception as exc:
            with contextlib.suppress(Exception):
                root.destroy()
            raise _TkUnavailable(f"Tk model dialog failed: {exc}") from exc


def _prompt_model_slot(
    *,
    label: str,
    current_value: str,
    required: bool,
    available_models: Sequence[str],
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
    disallow: set[tuple[str, str]] | None = None,
) -> str:
    """Prompt for one model slot with Enter-to-keep, `/keyword` search, and number picking."""
    shown_matches: list[str] = []
    hint = "Enter=keep, /search or ?=list" if required else "Enter=keep, -=clear, /search or ?=list"
    while True:
        default_display = current_value or ("none" if not required else "required")
        try:
            raw = input_fn(f"{label} [{default_display}] ({hint}): ")
        except EOFError:
            return current_value
        answer = (raw or "").strip()
        if not answer:
            chosen = current_value
        elif not required and answer.lower() in {"-", "none", "clear"}:
            return ""
        elif answer == "?" or answer.startswith("/"):
            query = "" if answer == "?" else answer[1:].strip()
            matches = filter_model_choices(available_models, query)
            if not matches:
                output_fn(
                    "  No discovered models match that filter. Enter `<provider>/<id>` directly."
                )
                continue
            shown_matches = matches[:25]
            for idx, item in enumerate(shown_matches, start=1):
                output_fn(f"  {idx:>2}. {item}")
            if len(matches) > len(shown_matches):
                output_fn(
                    f"  ... ({len(matches) - len(shown_matches)} more; narrow with `/keyword`)"
                )
            output_fn("  Enter a number from the list above or type `<provider>/<id>`.")
            continue
        elif answer.isdigit() and shown_matches:
            idx = int(answer)
            if 1 <= idx <= len(shown_matches):
                chosen = shown_matches[idx - 1]
            else:
                output_fn(f"  Choose a number between 1 and {len(shown_matches)}.")
                continue
        else:
            chosen = answer

        if not chosen:
            if required:
                output_fn("  This slot is required. Enter `<provider>/<id>` or `?` to browse.")
                continue
            return ""

        parsed = ModelRef.from_raw(chosen)
        if parsed is None:
            output_fn("  Invalid model reference. Expected `<provider>/<id>`.")
            continue
        key = (parsed.provider.lower(), parsed.id.lower())
        if disallow and key in disallow:
            output_fn(
                f"  `{parsed.qualified}` is already selected for default or an earlier fallback. "
                "Pick a different model."
            )
            continue
        return parsed.qualified


def run_cli_model_wizard(
    *,
    current: DelegationSettings,
    available_models: Sequence[str],
    settings_file: Path,
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
) -> ModelSetupResult:
    """Interactive terminal wizard for configuring default + 1-3 fallback alternatives."""
    reader = input_fn or input
    writer = output_fn or print
    all_choices = _merge_seed_choices(current, available_models)

    writer("\n=== Configure Default & Fallback Delegation Models ===")
    writer(f"Current default: {current.default_model.qualified}")
    writer(
        "Current fallbacks (0-3, optional, priority order): "
        + (", ".join(m.qualified for m in current.fallback_models) or "none")
    )
    if available_models:
        writer(
            f"Discovered {len(available_models)} OpenCode model(s). "
            "Type `?` to list or `/keyword` (e.g. `/deepseek`, `/free`) to filter."
        )
    else:
        writer("Enter `<provider>/<id>` (or press Enter to keep current values).")

    chosen_default = _prompt_model_slot(
        label="Default model (required)",
        current_value=current.default_model.qualified,
        required=True,
        available_models=all_choices,
        input_fn=reader,
        output_fn=writer,
    )
    default_ref = ModelRef.from_raw(chosen_default) or current.default_model
    used_keys: set[tuple[str, str]] = {(default_ref.provider.lower(), default_ref.id.lower())}

    existing_fbs = [
        m.qualified
        for m in current.fallback_models
        if (m.provider.lower(), m.id.lower()) not in used_keys
    ]
    chosen_fallbacks: list[str] = []
    for idx in range(MAX_FALLBACK_MODELS):
        seed = existing_fbs[idx] if idx < len(existing_fbs) else ""
        slot_val = _prompt_model_slot(
            label=f"Fallback {idx + 1} (optional)",
            current_value=seed,
            required=False,
            available_models=all_choices,
            input_fn=reader,
            output_fn=writer,
            disallow=used_keys,
        )
        if slot_val:
            parsed = ModelRef.from_raw(slot_val)
            if parsed is not None:
                used_keys.add((parsed.provider.lower(), parsed.id.lower()))
                chosen_fallbacks.append(parsed.qualified)

    validated_default, validated_fallbacks = validate_model_selection(
        default_ref.qualified, chosen_fallbacks
    )
    updated = update_model_settings(
        settings_file,
        default_model=validated_default,
        fallback_models=validated_fallbacks,
    )
    fb_summary = ", ".join(m.qualified for m in updated.fallback_models) or "none"
    msg = (
        f"Saved model settings: default={updated.default_model.qualified}; "
        f"fallbacks ({len(updated.fallback_models)})={fb_summary}."
    )
    writer(msg)
    return ModelSetupResult(
        saved=True,
        skipped=False,
        default_model=updated.default_model,
        fallback_models=updated.fallback_models,
        settings_file=str(settings_file),
        ui="cli",
        message=msg,
    )


def run_model_setup_wizard(
    settings_file: Path | None = None,
    *,
    ui: Literal["auto", "window", "cli"] = "auto",
    available_models: Sequence[str] | None = None,
    opencode_bin: str | None = None,
    managed_dir: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
) -> ModelSetupResult:
    """Launch the smooth default + 1-3 fallback model configuration flow (Tk window or CLI)."""
    target_settings = (
        Path(settings_file).expanduser()
        if settings_file is not None
        else default_settings_file()
    )
    current = load_settings(target_settings)
    models = (
        list(available_models)
        if available_models is not None
        else discover_available_models(
            opencode_bin=opencode_bin,
            settings_file=target_settings,
            managed_dir=managed_dir,
        )
    )

    prefer_window = ui == "window" or (ui == "auto" and input_fn is None)
    if prefer_window:
        try:
            selection = TkModelConfigWindow().run(
                current=current,
                available_models=models,
            )
        except _TkUnavailable:
            selection = None
            prefer_window = False
        else:
            if selection is None:
                return ModelSetupResult(
                    saved=False,
                    skipped=True,
                    default_model=current.default_model,
                    fallback_models=current.fallback_models,
                    settings_file=str(target_settings),
                    ui="window",
                    message=(
                        f"Kept current model settings (default={current.default_model.qualified}, "
                        f"fallbacks={', '.join(m.qualified for m in current.fallback_models)})."
                    ),
                )
            chosen_default, chosen_fallbacks = selection
            updated = update_model_settings(
                target_settings,
                default_model=chosen_default,
                fallback_models=chosen_fallbacks,
            )
            fb_summary = ", ".join(m.qualified for m in updated.fallback_models) or "none"
            return ModelSetupResult(
                saved=True,
                skipped=False,
                default_model=updated.default_model,
                fallback_models=updated.fallback_models,
                settings_file=str(target_settings),
                ui="window",
                message=(
                    f"Saved model settings: default={updated.default_model.qualified}; "
                    f"fallbacks ({len(updated.fallback_models)})={fb_summary}."
                ),
            )

    return run_cli_model_wizard(
        current=current,
        available_models=models,
        settings_file=target_settings,
        input_fn=input_fn,
        output_fn=output_fn,
    )


__all__ = [
    "MODEL_SETUP_WINDOW_TITLE",
    "ModelSetupResult",
    "TkModelConfigWindow",
    "discover_available_models",
    "filter_model_choices",
    "parse_opencode_models_output",
    "run_cli_model_wizard",
    "run_model_setup_wizard",
    "validate_model_selection",
]
