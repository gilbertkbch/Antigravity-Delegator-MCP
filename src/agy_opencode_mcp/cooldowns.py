"""UTC, file-backed cooldown tracking for delegated models."""

from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .settings import _atomic_write_json, default_settings_file

MAX_PROVIDER_COOLDOWN_S = 86400
MAX_ESTIMATED_RATE_LIMIT_COOLDOWN_S = 300
MAX_ESTIMATED_QUOTA_COOLDOWN_S = 900


@dataclass(frozen=True, slots=True)
class CooldownEntry:
    model: str
    retry_at_epoch: float
    retry_at: str
    is_quota: bool = False
    source: Literal["provider", "estimated"] = "estimated"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "retry_at_epoch": float(self.retry_at_epoch),
            "retry_at": self.retry_at,
            "is_quota": bool(self.is_quota),
            "source": self.source,
            "reason": self.reason,
        }

    def to_public_dict(self, now_epoch: float) -> dict[str, Any]:
        remaining = max(0, int(round(self.retry_at_epoch - float(now_epoch))))
        if remaining < 60:
            human = f"{remaining}s"
        elif remaining < 3600:
            human = f"{remaining // 60}m" + (f" {remaining % 60}s" if remaining % 60 else "")
        else:
            hours, rem = divmod(remaining, 3600)
            human = f"{hours}h" + (f" {rem // 60}m" if rem // 60 else "")
        return {
            "model": self.model,
            "retry_at": self.retry_at,
            "remaining_s": remaining,
            "human_remaining": human,
            "source": self.source,
            "is_quota": self.is_quota,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ModelAvailability:
    model: str
    available: bool
    retry_at_epoch: float | None = None
    retry_at: str | None = None
    is_quota: bool = False


def _utc_now_epoch() -> float:
    return datetime.now(timezone.utc).timestamp()


def _utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _model_key(model: str) -> str:
    return (model or "").strip().lower()


def cooldowns_file_for_settings(settings_file: Path | None = None) -> Path:
    target = Path(settings_file).expanduser() if settings_file is not None else default_settings_file()
    if target.name == "antigravity-delegation-mcp-settings.json":
        return target.with_name("antigravity-delegation-mcp-cooldowns.json")
    return target.with_name(f"{target.stem}-cooldowns.json")


def _lock_file_for(cooldowns_file: Path) -> Path:
    return cooldowns_file.with_name(cooldowns_file.name + ".lock")


@contextlib.contextmanager
def _cooldown_lock(cooldowns_file: Path):
    lock = _lock_file_for(cooldowns_file)
    lock.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(200):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 10:
                    with contextlib.suppress(OSError):
                        lock.unlink()
                    continue
            except FileNotFoundError:
                continue
            time.sleep(0.05)
    else:
        with contextlib.suppress(OSError):
            lock.unlink()
        raise TimeoutError(f"Timed out acquiring cooldown lock: {lock}")
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()


def _parse_epoch(raw: Any) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value < 0 or value > 253402300799:
        return None
    return value


def _read_entries(cooldowns_file: Path, now: float | None = None) -> tuple[dict[str, CooldownEntry], bool]:
    now_epoch = _utc_now_epoch() if now is None else float(now)
    try:
        data = json.loads(cooldowns_file.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, OSError, json.JSONDecodeError, TypeError):
        return {}, False
    if not isinstance(data, dict):
        return {}, True
    changed = False
    entries: dict[str, CooldownEntry] = {}
    for raw_key, raw_value in data.items():
        if not isinstance(raw_value, dict):
            changed = True
            continue
        key = _model_key(str(raw_key))
        epoch = _parse_epoch(raw_value.get("retry_at_epoch"))
        if not key or epoch is None:
            changed = True
            continue
        if epoch <= now_epoch:
            changed = True
            continue
        if epoch > now_epoch + MAX_PROVIDER_COOLDOWN_S:
            epoch = now_epoch + MAX_PROVIDER_COOLDOWN_S
            changed = True
        iso = raw_value.get("retry_at")
        if not isinstance(iso, str) or not iso:
            iso = _utc_iso(epoch)
            changed = True
        source = raw_value.get("source")
        if source not in ("provider", "estimated"):
            source = "estimated"
            changed = True
        entries[key] = CooldownEntry(
            model=key,
            retry_at_epoch=epoch,
            retry_at=_utc_iso(epoch),
            is_quota=bool(raw_value.get("is_quota", False)),
            source=source,
            reason=str(raw_value.get("reason") or ""),
        )
    return entries, changed


def load_active_cooldowns(settings_file: Path | None = None) -> dict[str, CooldownEntry]:
    path = cooldowns_file_for_settings(settings_file)
    if not path.exists():
        return {}
    with _cooldown_lock(path):
        entries, changed = _read_entries(path)
        if changed:
            _atomic_write_json(path, {key: entry.to_dict() for key, entry in entries.items()})
        return entries


def get_model_cooldown(model: str, settings_file: Path | None = None) -> CooldownEntry | None:
    return load_active_cooldowns(settings_file).get(_model_key(model))


def record_model_cooldown(
    model: str,
    retry_at_epoch: float,
    *,
    settings_file: Path | None = None,
    is_quota: bool = False,
    source: Literal["provider", "estimated"] = "estimated",
    retry_at: str | None = None,
    reason: str = "",
) -> CooldownEntry:
    key = _model_key(model)
    if not key:
        raise ValueError("model is required")
    now = _utc_now_epoch()
    try:
        epoch = float(retry_at_epoch)
    except (TypeError, ValueError):
        epoch = now
    normalized_source = source if source in ("provider", "estimated") else "estimated"
    if epoch <= now:
        epoch = now
    if normalized_source == "estimated":
        estimated_cap = MAX_ESTIMATED_QUOTA_COOLDOWN_S if is_quota else MAX_ESTIMATED_RATE_LIMIT_COOLDOWN_S
        epoch = min(epoch, now + estimated_cap)
        if epoch <= now:
            epoch = now + estimated_cap
    else:
        epoch = min(epoch, now + MAX_PROVIDER_COOLDOWN_S)
        if epoch <= now:
            epoch = now + MAX_PROVIDER_COOLDOWN_S
    entry = CooldownEntry(
        model=key,
        retry_at_epoch=epoch,
        retry_at=_utc_iso(epoch),
        is_quota=bool(is_quota),
        source=normalized_source,
        reason=(reason or ""),
    )
    path = cooldowns_file_for_settings(settings_file)
    with _cooldown_lock(path):
        entries, _ = _read_entries(path, now)
        entries[key] = entry
        _atomic_write_json(path, {entry_key: item.to_dict() for entry_key, item in entries.items()})
    return entry


def clear_model_cooldown(model: str, settings_file: Path | None = None) -> bool:
    key = _model_key(model)
    path = cooldowns_file_for_settings(settings_file)
    with _cooldown_lock(path):
        entries, _ = _read_entries(path)
        if key not in entries:
            return False
        del entries[key]
        _atomic_write_json(path, {entry_key: item.to_dict() for entry_key, item in entries.items()})
        return True


def clear_all_cooldowns(settings_file: Path | None = None) -> bool:
    path = cooldowns_file_for_settings(settings_file)
    with _cooldown_lock(path):
        entries, _ = _read_entries(path)
        if not entries and not path.exists():
            return False
        _atomic_write_json(path, {})
        return True


def summarize_configured_availability(settings: Any, settings_file: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, str] | None, bool, CooldownEntry | None]:
    """Summarize active cooldowns for the configured default and fallback models."""
    now = _utc_now_epoch()
    active = load_active_cooldowns(settings_file)
    models: list[str] = []
    default_key = _model_key(getattr(getattr(settings, "default_model", None), "qualified", ""))
    if default_key:
        models.append(default_key)
    for fallback in getattr(settings, "fallback_models", ()):
        key = _model_key(getattr(fallback, "qualified", ""))
        if key and key not in models:
            models.append(key)

    active_public = [
        active[key].to_public_dict(now)
        for key in models
        if key in active
    ]
    configured_entries = [active[key] for key in models if key in active]
    earliest = min(configured_entries, key=lambda entry: entry.retry_at_epoch) if configured_entries else None

    next_model: dict[str, str] | None = None
    for key in models:
        if key not in active:
            next_model = {"provider": key.split("/", 1)[0], "id": key.split("/", 1)[1] if "/" in key else key}
            break

    all_on_cooldown = bool(models) and len(configured_entries) == len(models)
    return active_public, next_model, all_on_cooldown, earliest


def compute_model_availability(model: str, settings_file: Path | None = None) -> ModelAvailability:
    key = _model_key(model)
    entry = get_model_cooldown(key, settings_file)
    if entry is None:
        return ModelAvailability(model=key, available=True)
    return ModelAvailability(
        model=key,
        available=False,
        retry_at_epoch=entry.retry_at_epoch,
        retry_at=entry.retry_at,
        is_quota=entry.is_quota,
    )
