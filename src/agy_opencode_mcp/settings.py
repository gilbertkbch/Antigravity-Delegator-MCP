"""Persisted, hot-reloaded model & OpenCode runtime settings.

Default location: `~/.gemini/config/antigravity-delegation-mcp-settings.json`
(override via `DELEGATION_SETTINGS_FILE`).
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_SETTINGS_FILENAME = "antigravity-delegation-mcp-settings.json"
MIN_FALLBACK_MODELS = 0
MAX_FALLBACK_MODELS = 3


def default_settings_file() -> Path:
    """Return the default settings file path (honoring `DELEGATION_SETTINGS_FILE`)."""
    override = os.environ.get("DELEGATION_SETTINGS_FILE")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    return Path.home() / ".gemini" / "config" / DEFAULT_SETTINGS_FILENAME


@dataclass(frozen=True, slots=True)
class ModelRef:
    """Canonical `<provider>/<id>` model reference."""

    provider: str
    id: str

    @property
    def qualified(self) -> str:
        return f"{self.provider}/{self.id}" if self.provider else self.id

    def to_dict(self) -> dict[str, str]:
        return {"provider": self.provider, "id": self.id}

    @classmethod
    def from_raw(cls, raw: Any, *, default_provider: str = "opencode") -> "ModelRef | None":
        if isinstance(raw, cls):
            provider = raw.provider.strip()
            model_id = raw.id.strip()
            return cls(provider=provider or default_provider, id=model_id) if model_id else None
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return None
            if "/" in text:
                prov, mid = text.split("/", 1)
                prov, mid = prov.strip(), mid.strip()
                if prov and mid:
                    return cls(provider=prov, id=mid)
                return None
            return cls(provider=default_provider, id=text)
        if isinstance(raw, dict):
            mid = str(raw.get("id") or raw.get("model_id") or raw.get("modelID") or "").strip()
            prov = str(raw.get("provider") or raw.get("providerID") or "").strip()
            if not mid:
                return None
            return cls(provider=prov or default_provider, id=mid)
        return None


@dataclass(frozen=True, slots=True)
class FallbackModelOption:
    """One user-configured fallback model option displayed on rate-limit/model errors."""

    provider: str
    id: str
    label: str = ""

    @property
    def qualified(self) -> str:
        return f"{self.provider}/{self.id}" if self.provider else self.id

    @property
    def display_label(self) -> str:
        return self.label.strip() or self.qualified

    def to_dict(self) -> dict[str, str]:
        payload = {"provider": self.provider, "id": self.id}
        if self.label.strip():
            payload["label"] = self.label.strip()
        return payload

    @classmethod
    def from_raw(
        cls, raw: Any, *, default_provider: str = "opencode"
    ) -> "FallbackModelOption | None":
        if isinstance(raw, cls):
            mid = raw.id.strip()
            prov = raw.provider.strip() or default_provider
            return cls(provider=prov, id=mid, label=raw.label.strip()) if mid else None
        if isinstance(raw, ModelRef):
            return cls(provider=raw.provider, id=raw.id)
        if isinstance(raw, dict):
            ref = ModelRef.from_raw(raw, default_provider=default_provider)
            if ref is None:
                return None
            label = str(raw.get("label") or "").strip()
            return cls(provider=ref.provider, id=ref.id, label=label)
        ref = ModelRef.from_raw(raw, default_provider=default_provider)
        if ref is None:
            return None
        return cls(provider=ref.provider, id=ref.id)


@dataclass(frozen=True, slots=True)
class OpenCodeLocationRecord:
    """Persisted OpenCode CLI installation location for runtime & patcher discovery."""

    path: str
    managed: bool = False
    version: str | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "managed": bool(self.managed),
            "version": self.version,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_raw(cls, raw: Any) -> "OpenCodeLocationRecord | None":
        if isinstance(raw, cls):
            cleaned = raw.path.strip()
            return raw if cleaned else None
        if not isinstance(raw, dict):
            return None
        path_val = raw.get("path")
        if not isinstance(path_val, str) or not path_val.strip():
            return None
        managed = bool(raw.get("managed", False))
        version = raw.get("version")
        version_str = version.strip() if isinstance(version, str) and version.strip() else None
        updated_at = raw.get("updated_at")
        updated_str = (
            updated_at.strip() if isinstance(updated_at, str) and updated_at.strip() else None
        )
        return cls(
            path=path_val.strip(),
            managed=managed,
            version=version_str,
            updated_at=updated_str,
        )


DEFAULT_MODEL_REF = ModelRef(provider="opencode", id="deepseek-v4.1-flash-free")
DEFAULT_FALLBACK_MODELS: tuple[FallbackModelOption, ...] = ()


def normalize_fallback_models(
    items: Sequence[Any],
    *,
    max_items: int = MAX_FALLBACK_MODELS,
    default_provider: str = "opencode",
    exclude_model: ModelRef | None = None,
) -> tuple[FallbackModelOption, ...]:
    """Validate, deduplicate by `(provider, id)`, exclude `exclude_model`, and clamp to `max_items`."""
    excluded_key = (
        (exclude_model.provider.lower(), exclude_model.id.lower())
        if exclude_model is not None
        else None
    )
    seen: set[tuple[str, str]] = set()
    normalized: list[FallbackModelOption] = []
    for raw in items:
        parsed = FallbackModelOption.from_raw(raw, default_provider=default_provider)
        if parsed is None:
            continue
        key = (parsed.provider.lower(), parsed.id.lower())
        if excluded_key is not None and key == excluded_key:
            continue
        if key in seen:
            continue
        seen.add(key)
        normalized.append(parsed)
        if len(normalized) >= max_items:
            break
    return tuple(normalized)


def _default_fallbacks_for(default_model: ModelRef) -> tuple[FallbackModelOption, ...]:
    filtered = normalize_fallback_models(DEFAULT_FALLBACK_MODELS, exclude_model=default_model)
    return filtered or DEFAULT_FALLBACK_MODELS


@dataclass(frozen=True, slots=True)
class DelegationSettings:
    """Complete persisted user settings for Antigravity-Delegator-MCP."""

    schema_version: int = 1
    default_model: ModelRef = DEFAULT_MODEL_REF
    fallback_models: tuple[FallbackModelOption, ...] = DEFAULT_FALLBACK_MODELS
    opencode_location: OpenCodeLocationRecord | None = None
    has_explicit_default: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "default_model": self.default_model.to_dict(),
            "fallback_models": [item.to_dict() for item in self.fallback_models],
        }
        if self.opencode_location is not None:
            payload["opencode_location"] = self.opencode_location.to_dict()
        return payload


def _read_text_with_retry(path: Path, *, attempts: int = 3) -> str | None:
    for attempt in range(attempts):
        try:
            return path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt < attempts - 1:
                time.sleep(0.01)
                continue
            return None
        except OSError:
            return None
    return None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.01)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def load_settings(settings_file: Path | None = None) -> DelegationSettings:
    """Load persisted settings, safely falling back to defaults when missing or corrupt."""
    target = Path(settings_file).expanduser() if settings_file is not None else default_settings_file()
    raw_text = _read_text_with_retry(target)
    if raw_text is None or not raw_text.strip():
        return DelegationSettings()
    try:
        data = json.loads(raw_text)
    except (TypeError, ValueError):
        return DelegationSettings()
    if not isinstance(data, dict):
        return DelegationSettings()

    parsed_default = ModelRef.from_raw(data.get("default_model"))
    has_explicit_default = parsed_default is not None
    default_model = parsed_default or DEFAULT_MODEL_REF

    raw_fallbacks = data.get("fallback_models")
    if isinstance(raw_fallbacks, list):
        fallback_models = normalize_fallback_models(raw_fallbacks, exclude_model=default_model)
    else:
        fallback_models = _default_fallbacks_for(default_model)

    location = OpenCodeLocationRecord.from_raw(data.get("opencode_location"))
    return DelegationSettings(
        schema_version=1,
        default_model=default_model,
        fallback_models=fallback_models,
        opencode_location=location,
        has_explicit_default=has_explicit_default,
    )


def save_settings(
    settings: DelegationSettings,
    settings_file: Path | None = None,
) -> DelegationSettings:
    """Atomically persist `settings` to disk."""
    target = Path(settings_file).expanduser() if settings_file is not None else default_settings_file()
    _atomic_write_json(target, settings.to_dict())
    return settings


def update_model_settings(
    settings_file: Path | None = None,
    *,
    default_model: ModelRef | dict[str, Any] | str | None = None,
    fallback_models: Sequence[Any] | None = None,
) -> DelegationSettings:
    """Update default model and/or top-3 fallback alternatives while preserving other fields."""
    current = load_settings(settings_file)
    new_default = current.default_model
    has_explicit = current.has_explicit_default
    if default_model is not None:
        parsed = ModelRef.from_raw(default_model)
        if parsed is None:
            raise ValueError("Invalid default_model; provide `provider/id` or `{provider, id}`.")
        new_default = parsed
        has_explicit = True

    if fallback_models is not None:
        new_fallbacks = normalize_fallback_models(fallback_models, exclude_model=new_default)
    else:
        new_fallbacks = normalize_fallback_models(
            current.fallback_models, exclude_model=new_default
        )

    updated = DelegationSettings(
        schema_version=1,
        default_model=new_default,
        fallback_models=new_fallbacks,
        opencode_location=current.opencode_location,
        has_explicit_default=has_explicit,
    )
    saved = save_settings(updated, settings_file)

    # Selecting a model as default/fallback starts a fresh usage window.
    # Cooldown cleanup is best-effort and must never fail the settings save.
    try:
        from .cooldowns import clear_model_cooldown

        target = Path(settings_file).expanduser() if settings_file is not None else default_settings_file()
        clear_model_cooldown(new_default.qualified, target)
        for fallback in new_fallbacks:
            clear_model_cooldown(fallback.qualified, target)
    except Exception:
        pass
    return saved


def reset_model_settings(settings_file: Path | None = None) -> DelegationSettings:
    """Reset default model and top-3 fallbacks to built-in defaults (preserving opencode_location)."""
    current = load_settings(settings_file)
    reset = DelegationSettings(
        schema_version=1,
        default_model=DEFAULT_MODEL_REF,
        fallback_models=DEFAULT_FALLBACK_MODELS,
        opencode_location=current.opencode_location,
        has_explicit_default=True,
    )
    saved = save_settings(reset, settings_file)
    try:
        from .cooldowns import clear_all_cooldowns

        target = Path(settings_file).expanduser() if settings_file is not None else default_settings_file()
        clear_all_cooldowns(target)
    except Exception:
        pass
    return saved


def save_opencode_location(
    binary_path: str | Path,
    *,
    managed: bool,
    version: str | None = None,
    settings_file: Path | None = None,
) -> OpenCodeLocationRecord:
    """Persist the detected or MCP-managed OpenCode binary location for runtime & patcher."""
    cleaned = str(binary_path).strip()
    if not cleaned:
        raise ValueError("binary_path must be non-empty")
    record = OpenCodeLocationRecord(
        path=cleaned,
        managed=bool(managed),
        version=version.strip().lstrip("vV") if isinstance(version, str) and version.strip() else None,
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    current = load_settings(settings_file)
    updated = DelegationSettings(
        schema_version=1,
        default_model=current.default_model,
        fallback_models=current.fallback_models,
        opencode_location=record,
        has_explicit_default=current.has_explicit_default,
    )
    save_settings(updated, settings_file)
    return record


def read_opencode_location(
    settings_file: Path | None = None,
) -> OpenCodeLocationRecord | None:
    """Return the persisted OpenCode location record, or None if not stored."""
    return load_settings(settings_file).opencode_location


__all__ = [
    "DEFAULT_FALLBACK_MODELS",
    "DEFAULT_MODEL_REF",
    "DEFAULT_SETTINGS_FILENAME",
    "DelegationSettings",
    "FallbackModelOption",
    "MAX_FALLBACK_MODELS",
    "MIN_FALLBACK_MODELS",
    "ModelRef",
    "OpenCodeLocationRecord",
    "default_settings_file",
    "load_settings",
    "normalize_fallback_models",
    "read_opencode_location",
    "reset_model_settings",
    "save_opencode_location",
    "save_settings",
    "update_model_settings",
]
