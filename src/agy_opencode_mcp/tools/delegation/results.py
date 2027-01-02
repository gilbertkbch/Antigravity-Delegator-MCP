"""Verification, archival, summary formatting, and result construction for completed turns."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal

from ...contract.models import (
    DelegationResult,
    DiscoveryResult,
    ModelSpec,
    PendingInteraction,
    TurnTelemetry,
    VerificationResult,
)
from ...contract.scope_guard import ScopeCheckOutcome
from ...contract.validate import ValidatedBuildOrder, ValidatedDiscoverOrder
from ...session.archiver import archive_discovery_turn, archive_session_turn
from ...stream.sanitize import sanitize_text
from ...stream.token_guard import StreamedTurnCapture, TokenGuard, cap_text
from ...util.git import GitError, verify_lock_path, worktree_diff_stat
from ...verify.runner import run_verification

FRESH_SESSION_CONTEXT_TOKENS = 250_000

_RATE_LIMIT_OR_MODEL_HINTS = (
    "429",
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "out of tokens",
    "token limit",
    "insufficient",
    "credits",
    "billing",
    "quota",
    "capacity",
    "overloaded",
    "model",
    "provider",
)

_NON_FALLBACK_ERROR_HINTS = (
    "exited unexpectedly",
    "daemon",
    "timed out",
    "interrupted",
    "aborted",
)

_DEFAULT_RATE_LIMIT_COOLDOWN_S = 300
_DEFAULT_QUOTA_COOLDOWN_S = 3600

_ISO_TS_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\b"
)
_COMPACT_DURATION_RE = re.compile(
    r"(?:(?P<hours>\d+(?:\.\d+)?)\s*h(?:ours?|rs?)?\s*)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)\s*m(?:in(?:ute)?s?)?(?!s)\s*)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?)?"
    r"(?:(?P<ms>\d+(?:\.\d+)?)\s*ms)?",
    re.IGNORECASE,
)
_PHRASE_DURATION_RE = re.compile(
    r"(?:retry\s+after|try\s+again\s+in|resets?\s+in|wait(?:\s+for)?|available\s+in|cooldown(?:\s+of)?)\s+"
    r"(?:about\s+|approximately\s+|~)?("
    r"(?:\d+(?:\.\d+)?\s*(?:hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s|ms)\s*(?:and\s+)?)+"
    r")",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class RateLimitEstimate:
    """Estimated cooldown / expiry time until delegation can be retried."""

    retry_after_s: int
    retry_at_iso: str
    source: Literal["provider", "estimated"]
    human_duration: str


def _format_duration(seconds: int) -> str:
    secs = max(1, int(seconds))
    if secs < 60:
        return f"{secs}s"
    mins, rem_s = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {rem_s}s" if rem_s else f"{mins}m"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h {rem_m}m" if rem_m else f"{hours}h"


def _parse_duration_text(text: str) -> int | None:
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", cleaned):
        val = float(cleaned)
        return max(1, int(round(val))) if val > 0 else None
    total = 0.0
    matched_any = False
    for match in re.finditer(
        r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|ms|m|seconds?|secs?|s)(?![a-zA-Z])",
        cleaned,
        re.IGNORECASE,
    ):
        num = float(match.group(1))
        unit = match.group(2).lower()
        matched_any = True
        if unit.startswith("h"):
            total += num * 3600.0
        elif unit == "ms":
            total += num / 1000.0
        elif unit.startswith("m"):
            total += num * 60.0
        else:
            total += num
    if not matched_any or total <= 0:
        return None
    return max(1, int(round(total)))


def _parse_timestamp_to_delta(raw: str, now_dt: datetime) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    # Numeric epoch or seconds
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        val = float(text)
        if val <= 0:
            return None
        if val > 1_000_000_000_000:  # epoch milliseconds
            delta = (val / 1000.0) - now_dt.timestamp()
            return max(1, int(round(delta))) if delta > 0 else 1
        if val > 1_000_000_000:  # epoch seconds
            delta = val - now_dt.timestamp()
            return max(1, int(round(delta))) if delta > 0 else 1
        return max(1, int(round(val)))
    # ISO-8601 timestamp
    iso_candidate = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt.astimezone(timezone.utc) - now_dt).total_seconds()
        return max(1, int(round(delta))) if delta > 0 else 1
    except ValueError:
        pass
    # HTTP-date (RFC 7231)
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt.astimezone(timezone.utc) - now_dt).total_seconds()
        return max(1, int(round(delta))) if delta > 0 else 1
    except (TypeError, ValueError):
        pass
    return _parse_duration_text(text)


def _extract_provider_retry_seconds(
    error_text: str,
    *,
    headers: dict[str, str] | None,
    body: str,
    now_dt: datetime,
) -> int | None:
    norm_headers = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items()}
    if "retry-after-ms" in norm_headers:
        raw_ms = norm_headers["retry-after-ms"]
        try:
            ms_val = float(raw_ms)
            if ms_val > 0:
                return max(1, int(round(ms_val / 1000.0)))
        except ValueError:
            pass
    for key in (
        "retry-after",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
        "x-ratelimit-reset",
        "ratelimit-reset",
    ):
        if key in norm_headers and norm_headers[key]:
            parsed = _parse_timestamp_to_delta(norm_headers[key], now_dt)
            if parsed is not None:
                return parsed

    for candidate_json in (body, error_text):
        if not candidate_json or "{" not in candidate_json:
            continue
        try:
            data = json.loads(candidate_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        containers = [data]
        if isinstance(data.get("error"), dict):
            containers.append(data["error"])
        for obj in containers:
            for ms_key in ("retry_after_ms", "retryAfterMs"):
                raw_val = obj.get(ms_key)
                if raw_val is not None:
                    try:
                        ms_num = float(raw_val)
                        if ms_num > 0:
                            return max(1, int(round(ms_num / 1000.0)))
                    except (TypeError, ValueError):
                        pass
            for ts_key in (
                "retry_after",
                "retryAfter",
                "reset_at",
                "resets_at",
                "reset_time",
                "expires_at",
            ):
                raw_val = obj.get(ts_key)
                if raw_val is not None:
                    parsed = _parse_timestamp_to_delta(str(raw_val), now_dt)
                    if parsed is not None:
                        return parsed

    combined = f"{error_text}\n{body}" if body and body not in error_text else error_text
    phrase_match = _PHRASE_DURATION_RE.search(combined)
    if phrase_match:
        parsed_dur = _parse_duration_text(phrase_match.group(1))
        if parsed_dur is not None:
            return parsed_dur
    iso_match = _ISO_TS_RE.search(combined)
    if iso_match:
        parsed_iso = _parse_timestamp_to_delta(iso_match.group(1), now_dt)
        if parsed_iso is not None:
            return parsed_iso
    return None


def estimate_rate_limit_expiry(
    error_text: str,
    *,
    headers: dict[str, str] | None = None,
    body: str = "",
    now: datetime | None = None,
) -> RateLimitEstimate:
    """Estimate when delegation can be retried using provider headers/body or a conservative default."""
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    provider_secs = _extract_provider_retry_seconds(
        error_text, headers=headers, body=body, now_dt=now_dt
    )
    if provider_secs is not None:
        retry_at = (now_dt + timedelta(seconds=provider_secs)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return RateLimitEstimate(
            retry_after_s=provider_secs,
            retry_at_iso=retry_at,
            source="provider",
            human_duration=_format_duration(provider_secs),
        )

    lowered = f"{error_text}\n{body}".lower()
    if any(tok in lowered for tok in ("daily", "tomorrow", "midnight", "24h", "24 hours")):
        next_midnight = (now_dt + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        default_secs = max(300, int((next_midnight - now_dt).total_seconds()))
    elif any(tok in lowered for tok in ("out of tokens", "token limit", "quota", "credits", "billing", "insufficient")):
        default_secs = _DEFAULT_QUOTA_COOLDOWN_S
    else:
        default_secs = _DEFAULT_RATE_LIMIT_COOLDOWN_S

    retry_at = (now_dt + timedelta(seconds=default_secs)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return RateLimitEstimate(
        retry_after_s=default_secs,
        retry_at_iso=retry_at,
        source="estimated",
        human_duration=_format_duration(default_secs),
    )


def pick_earliest_retry_estimate(
    current: RateLimitEstimate | None,
    candidate: RateLimitEstimate,
) -> RateLimitEstimate:
    """Choose the earliest retry window across failed models (preferring provider signals)."""
    if current is None:
        return candidate
    if current.source == "provider" and candidate.source != "provider":
        return current
    if candidate.source == "provider" and current.source != "provider":
        return candidate
    return candidate if candidate.retry_after_s < current.retry_after_s else current

BuildStatus = Literal[
    "completed",
    "failed",
    "scope_violation",
    "verification_failed",
    "timeout",
    "aborted",
    "needs_input",
    "partial",
    "lease_conflict",
]
DiscoverStatus = Literal[
    "completed",
    "failed",
    "scope_violation",
    "timeout",
    "aborted",
    "needs_input",
    "partial",
]


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """Shared state captured while executing one delegated turn."""

    session_id: str
    since_ts: int
    timed_out: bool
    scope: ScopeCheckOutcome
    messages: list[dict[str, Any]]
    session_meta: dict[str, Any]
    guard: TokenGuard
    secrets: list[str]
    pre_snapshot: dict[str, str]
    pending_interaction: PendingInteraction | None = None
    remaining_wall_clock_s: float = 0.0
    worker_elapsed_s: float = 0.0
    wrapped_up: bool = False
    wrapup_at_s: float | None = None
    turn_started_at: float = 0.0


@dataclass(frozen=True, slots=True)
class _TurnReport:
    """Pre-archive summary, telemetry, and status banner shared by finalizers."""

    prelim: StreamedTurnCapture
    telemetry: TurnTelemetry
    prefix: str


def compute_context_telemetry(messages: list[dict[str, Any]], since_ts: int) -> tuple[int, int]:
    """Return `(peak_context_tokens, session_turns)` from post-turn OpenCode messages."""
    peak = 0
    session_turns = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        msg_type = msg.get("type")
        if msg_type == "user":
            session_turns += 1
            continue
        if msg_type != "assistant":
            continue
        time_obj = msg.get("time") if isinstance(msg.get("time"), dict) else {}
        created = time_obj.get("created")
        if since_ts and created is not None and created < since_ts:
            continue
        tokens = msg.get("tokens")
        if not isinstance(tokens, dict):
            continue
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        context_tokens = (
            int(tokens.get("input") or 0)
            + int(cache.get("read") or 0)
            + int(cache.get("write") or 0)
        )
        peak = max(peak, context_tokens)
    return peak, session_turns


def should_recommend_fresh_session(status: str, peak: int, wrapped_up: bool) -> bool:
    """Whether post-turn telemetry suggests starting a fresh OpenCode session."""
    return (
        peak >= FRESH_SESSION_CONTEXT_TOKENS
        or status in {"timeout", "aborted", "partial", "failed"}
        or wrapped_up
    )


def is_cooldown_worthy_error(
    error_text: str,
    *,
    headers: dict[str, str] | None = None,
    body: str = "",
    now: datetime | None = None,
) -> tuple[bool, bool]:
    """Classify a genuine provider rate-limit/quota signal.

    Returns ``(should_cooldown, is_quota)``.  Generic availability, timeout,
    daemon, interruption, and abort wording is deliberately excluded.
    """
    text = f"{error_text or ''}\n{body or ''}".lower()
    if not text.strip():
        return False, False

    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    provider_seconds = _extract_provider_retry_seconds(
        error_text or "", headers=headers, body=body or "", now_dt=now_dt
    )

    quota_hint = any(
        hint in text
        for hint in ("out of tokens", "token limit", "quota", "credits", "billing", "insufficient")
    )
    if provider_seconds is not None:
        return True, quota_hint

    rate_hint = any(
        hint in text
        for hint in (
            "429",
            "rate limit",
            "rate_limit",
            "ratelimit",
            "too many requests",
            "capacity",
            "overloaded",
        )
    )
    if quota_hint or rate_hint:
        return True, quota_hint
    return False, False


def is_fallback_eligible_error(
    error_text: str,
    model: ModelSpec,
    *,
    default_model: Any | None = None,
    settings_file: Path | None = None,
) -> bool:
    """Return True when ``error_text`` represents a rate-limit/quota/model error eligible for fallback."""
    from ...settings import load_settings

    lowered = (error_text or "").lower()
    if not lowered.strip():
        return False
    has_rate_or_model_hint = any(tok in lowered for tok in _RATE_LIMIT_OR_MODEL_HINTS)
    if any(tok in lowered for tok in _NON_FALLBACK_ERROR_HINTS) and not has_rate_or_model_hint:
        return False
    if has_rate_or_model_hint:
        return True

    if default_model is None:
        active_settings = load_settings(settings_file)
        is_default = (
            (model.provider or "").lower() == active_settings.default_model.provider.lower()
            and (model.id or "").lower() == active_settings.default_model.id.lower()
        )
    else:
        is_default = (
            (model.provider or "").lower() == str(getattr(default_model, "provider", "")).lower()
            and (model.id or "").lower() == str(getattr(default_model, "id", "")).lower()
        )
    return is_default


def format_model_fallback_hint(
    error_text: str,
    model: ModelSpec,
    *,
    default_model: Any | None = None,
    fallback_models: Sequence[Any] | None = None,
    settings_file: Path | None = None,
    attempted_models: Sequence[str] | None = None,
    retry_estimate: RateLimitEstimate | None = None,
    headers: dict[str, str] | None = None,
    body: str = "",
    no_fallbacks_configured: bool = False,
) -> str:
    """Return AGY handoff guidance with estimated retry window when fallbacks are absent or exhausted."""
    from ...settings import FallbackModelOption, load_settings

    active_settings = None
    if default_model is None or fallback_models is None:
        active_settings = load_settings(settings_file)

    effective_default = (
        default_model
        if default_model is not None
        else (active_settings.default_model if active_settings is not None else None)
    )
    if not is_fallback_eligible_error(
        error_text,
        model,
        default_model=effective_default,
        settings_file=settings_file,
    ):
        return ""

    est = retry_estimate or estimate_rate_limit_expiry(error_text, headers=headers, body=body)
    if est.source == "provider":
        expiry_clause = (
            f"Estimated retry window: ~{est.human_duration} "
            f"(around {est.retry_at_iso}, from provider retry-after/reset signal)."
        )
    else:
        expiry_clause = (
            f"Estimated retry window: ~{est.human_duration} "
            f"(around {est.retry_at_iso}, estimated — provider did not specify a reset timestamp)."
        )
    handoff_tail = (
        f" {expiry_clause} Hand over to Antigravity (AGY) and do NOT delegate again until this "
        "window expires (or the user updates models via `/opencode-models`, `agy-opencode config setup`, "
        "or `opencode_list_models`)."
    )

    if attempted_models and len(attempted_models) > 1:
        tried_text = ", ".join(f"`{m}`" for m in attempted_models)
        return (
            f"\n\n[Model fallback exhausted — hand over to Antigravity (AGY)] "
            f"Attempted models ({tried_text}) all failed (rate limit or model/provider issue). "
            f"Active default model remains unchanged.{handoff_tail}"
        )

    model_label = f"{model.provider}/{model.id}" if model.provider and model.id else (model.id or "default")
    if no_fallbacks_configured:
        return (
            f"\n\n[Model fallback exhausted — hand over to Antigravity (AGY)] "
            f"`{model_label}` encountered a rate limit or model/provider error and no fallback "
            f"alternatives are configured. Active default model remains unchanged.{handoff_tail}"
        )

    raw_fallbacks = (
        fallback_models
        if fallback_models is not None
        else (active_settings.fallback_models if active_settings is not None else ())
    )
    failing_key = ((model.provider or "").lower(), (model.id or "").lower())
    options: list[str] = []
    for item in raw_fallbacks:
        parsed = FallbackModelOption.from_raw(item)
        if parsed is None:
            continue
        if (parsed.provider.lower(), parsed.id.lower()) == failing_key:
            continue
        if parsed.label and parsed.label != parsed.qualified:
            options.append(f"{parsed.label} (`{parsed.qualified}`)")
        else:
            options.append(f"`{parsed.qualified}`")

    if options:
        alternatives_text = ", ".join(options)
        return (
            f"\n\n[Model fallback exhausted — hand over to Antigravity (AGY)] "
            f"`{model_label}` encountered an error (rate limit or model/provider issue). "
            f"Configured fallback alternatives: {alternatives_text}.{handoff_tail}"
        )
    return (
        f"\n\n[Model fallback exhausted — hand over to Antigravity (AGY)] "
        f"`{model_label}` encountered an error (rate limit or model/provider issue).{handoff_tail}"
    )


def cap_summary_with_prefix(prefix: str, body: str, max_chars: int, *, artifact_path: str = "") -> str:
    """Cap a composed summary to `max_chars` while keeping any status prefix intact."""
    if max_chars <= 0:
        return ""
    if len(prefix) >= max_chars:
        return prefix[:max_chars]
    capped, _ = cap_text(body, max_chars - len(prefix), artifact_path=artifact_path)
    combined = prefix + capped
    return combined if len(combined) <= max_chars else combined[:max_chars]


def _scope_violation_banner(scope_violations: list[str], *, read_only: bool) -> str:
    joined = ", ".join(scope_violations)
    if read_only:
        return f"READ-ONLY VIOLATION: discovery modified files: {joined}."
    return (
        f"SCOPE VIOLATION: unauthorized files changed: {joined}. "
        "Verification skipped; working tree left intact for inspection."
    )


def _wrapup_banner(wrapup_at_s: float | None) -> str:
    if wrapup_at_s is not None:
        return f"Soft deadline reached at {int(wrapup_at_s)}s; worker returned a partial wrap-up report."
    return "Soft deadline reached; worker returned a partial wrap-up report."


def status_prefix(
    status: str,
    *,
    wall_clock_s: int,
    scope_violations: list[str],
    read_only: bool = False,
    wrapped_up: bool = False,
    wrapup_at_s: float | None = None,
) -> str:
    """Return the status banner that must survive summary capping."""
    if status == "scope_violation":
        base = _scope_violation_banner(scope_violations, read_only=read_only)
        if wrapped_up:
            return f"{base}\n{_wrapup_banner(wrapup_at_s)}\n\n"
        return f"{base}\n\n"
    if status == "timeout":
        suffix = " (soft-deadline wrap-up did not finish in time)" if wrapped_up else ""
        return f"Turn timed out after {wall_clock_s}s and was aborted{suffix}.\n\n"
    if status == "aborted":
        return "Turn was interrupted/aborted.\n\n"
    if status == "partial":
        return f"{_wrapup_banner(wrapup_at_s)}\n\n"
    if status == "verification_failed" and wrapped_up:
        return f"{_wrapup_banner(wrapup_at_s)} Verification failed after wrap-up.\n\n"
    return ""


def finalize_summary(
    *,
    capture: StreamedTurnCapture,
    error_message: str | None,
    summary_prefix: str,
    status: str,
    model: ModelSpec,
    secrets: list[str],
    max_output_chars: int,
    artifact_path: str,
    settings_file: Path | None = None,
    fallback_note: str = "",
    attempted_models: Sequence[str] | None = None,
    retry_estimate: RateLimitEstimate | None = None,
    no_fallbacks_configured: bool = False,
) -> str:
    """Build the final capped summary, keeping status prefixes and fallback hints."""
    body = capture.summary
    if status == "failed" and error_message:
        hint = format_model_fallback_hint(
            error_message,
            model,
            settings_file=settings_file,
            attempted_models=attempted_models,
            retry_estimate=retry_estimate,
            no_fallbacks_configured=no_fallbacks_configured,
        )
        if hint:
            body = sanitize_text(body + hint, secrets)
    effective_prefix = f"{fallback_note}\n\n{summary_prefix}" if fallback_note else summary_prefix
    return cap_summary_with_prefix(
        sanitize_text(effective_prefix, secrets),
        body,
        max_output_chars,
        artifact_path=artifact_path,
    )


def _resolve_terminal_status(
    turn: TurnOutcome,
    *,
    fail_only_if_no_changes: bool = False,
) -> Literal["timeout", "scope_violation", "aborted", "failed"] | None:
    """Resolve pre-verification terminal status, or None if the turn ran cleanly."""
    if turn.timed_out:
        return "timeout"
    if not turn.scope.passed:
        return "scope_violation"
    if turn.guard.is_interrupted:
        return "aborted"
    if turn.guard.error_message and (not fail_only_if_no_changes or not turn.scope.files_changed):
        return "failed"
    return None


def _resolve_verification_status(
    ver_result: VerificationResult,
    *,
    wrapped_up: bool,
) -> Literal["completed", "verification_failed", "partial"]:
    if wrapped_up:
        return "verification_failed" if ver_result.exit_code != 0 else "partial"
    return "completed" if ver_result.exit_code == 0 else "verification_failed"


def _prepare_turn_report(
    turn: TurnOutcome,
    *,
    status: str,
    wall_clock_s: int,
    verification_elapsed_s: float | None,
    read_only: bool = False,
) -> _TurnReport:
    prelim = turn.guard.build_summary(
        messages=turn.messages,
        since_ts=turn.since_ts,
        session_meta=turn.session_meta,
    )
    peak_context_tokens, session_turns = compute_context_telemetry(turn.messages, turn.since_ts)
    telemetry = TurnTelemetry(
        peak_context_tokens=peak_context_tokens,
        session_turns=session_turns,
        recommend_fresh_session=should_recommend_fresh_session(
            status, peak_context_tokens, turn.wrapped_up
        ),
        worker_elapsed_s=turn.worker_elapsed_s,
        verification_elapsed_s=verification_elapsed_s,
        wrapup=turn.wrapped_up,
    )
    prefix = status_prefix(
        status,
        wall_clock_s=wall_clock_s,
        scope_violations=turn.scope.violations,
        read_only=read_only,
        wrapped_up=turn.wrapped_up,
        wrapup_at_s=turn.wrapup_at_s,
    )
    return _TurnReport(prelim=prelim, telemetry=telemetry, prefix=prefix)


async def finalize_build_turn(
    order: ValidatedBuildOrder,
    turn: TurnOutcome,
    *,
    archive_dir: str,
    verify_allow_shell: bool = False,
    verify_allowed_commands: Sequence[str] = (),
    verify_env_passthrough: Sequence[str] = (),
    settings_file: Path | None = None,
    fallback_note: str = "",
    attempted_models: Sequence[str] | None = None,
    retry_estimate: RateLimitEstimate | None = None,
    no_fallbacks_configured: bool = False,
    archive_max_total_bytes: int = 0,
    archive_max_age_days: int = 0,
    archive_max_tool_output_chars: int = 0,
) -> tuple[DelegationResult, bool]:
    """Run verification, archival, and summary capping for a completed/stopped build turn."""
    terminal = _resolve_terminal_status(turn, fail_only_if_no_changes=True)
    verification_elapsed_s: float | None = None
    if terminal is not None:
        status: BuildStatus = terminal
        ver_result = VerificationResult(command=order.verification.command, skipped=True)
    else:
        verify_started_at = time.monotonic()
        verify_lock = verify_lock_path(order.common_dir, order.repo_root, order.canonical_root)
        ver_result = await run_verification(
            order.repo_root,
            order.verification.command,
            timeout_s=order.verification.timeout_s,
            max_output_chars=order.limits.max_output_chars,
            lock_path=verify_lock,
            allow_shell=verify_allow_shell,
            allowed_commands=verify_allowed_commands,
            extra_secrets=turn.secrets,
            env_passthrough=verify_env_passthrough,
        )
        verification_elapsed_s = time.monotonic() - verify_started_at
        status = _resolve_verification_status(ver_result, wrapped_up=turn.wrapped_up)

    diff_stat: str | None = None
    if order.isolation == "worktree":
        try:
            diff_stat = await worktree_diff_stat(order.repo_root, base_ref=order.base_ref)
        except GitError:
            diff_stat = None

    ver_result = ver_result.model_copy(
        update={"output_tail": sanitize_text(ver_result.output_tail, turn.secrets)}
    )
    report = _prepare_turn_report(
        turn,
        status=status,
        wall_clock_s=order.limits.wall_clock_s,
        verification_elapsed_s=verification_elapsed_s,
    )
    artifact_path = await archive_session_turn(
        repo_root=order.repo_root,
        archive_dir=archive_dir,
        session_id=turn.session_id,
        status=status,
        objective=order.objective,
        authorized_files=[*order.modify, *order.create],
        files_changed=turn.scope.files_changed,
        scope_violations=turn.scope.violations,
        verification=ver_result,
        token_usage=report.prelim.token_usage,
        tool_trace=report.prelim.tool_trace,
        summary=report.prefix + report.prelim.summary,
        messages=turn.messages,
        session_meta=turn.session_meta,
        extra_secrets=turn.secrets,
        telemetry=report.telemetry,
        max_total_bytes=archive_max_total_bytes,
        max_age_days=archive_max_age_days,
        max_tool_output_chars=archive_max_tool_output_chars,
    )
    combined_summary = finalize_summary(
        capture=report.prelim,
        error_message=turn.guard.error_message,
        summary_prefix=report.prefix,
        status=status,
        model=order.model,
        secrets=turn.secrets,
        max_output_chars=order.limits.max_output_chars,
        artifact_path=artifact_path,
        settings_file=settings_file,
        fallback_note=fallback_note,
        attempted_models=attempted_models,
        retry_estimate=retry_estimate,
        no_fallbacks_configured=no_fallbacks_configured,
    )
    result = DelegationResult(
        status=status,
        session_id=turn.session_id,
        files_changed=turn.scope.files_changed,
        scope_violations=turn.scope.violations,
        verification_results=ver_result,
        token_usage=report.prelim.token_usage,
        telemetry=report.telemetry,
        summary=combined_summary,
        artifact_path=artifact_path,
        isolation=order.isolation,
        worktree_path=str(order.worktree_path) if order.worktree_path is not None else None,
        branch_name=order.branch_name,
        base_ref=order.base_ref if order.isolation == "worktree" else None,
        diff_stat=diff_stat,
    )
    return result, (status != "completed")


async def finalize_discover_turn(
    order: ValidatedDiscoverOrder,
    turn: TurnOutcome,
    *,
    archive_dir: str,
    settings_file: Path | None = None,
    fallback_note: str = "",
    attempted_models: Sequence[str] | None = None,
    retry_estimate: RateLimitEstimate | None = None,
    no_fallbacks_configured: bool = False,
    archive_max_total_bytes: int = 0,
    archive_max_age_days: int = 0,
    archive_max_tool_output_chars: int = 0,
) -> tuple[DiscoveryResult, bool]:
    """Run archival and summary capping for a completed/stopped discovery turn."""
    terminal = _resolve_terminal_status(turn)
    status: DiscoverStatus = terminal or ("partial" if turn.wrapped_up else "completed")
    report = _prepare_turn_report(
        turn,
        status=status,
        wall_clock_s=order.limits.wall_clock_s,
        verification_elapsed_s=None,
        read_only=True,
    )
    artifact_path = await archive_discovery_turn(
        repo_root=order.repo_root,
        archive_dir=archive_dir,
        session_id=turn.session_id,
        status=status,
        objective=order.objective,
        read_only_hints=list(order.read_only),
        files_changed=turn.scope.files_changed,
        scope_violations=turn.scope.violations,
        token_usage=report.prelim.token_usage,
        tool_trace=report.prelim.tool_trace,
        summary=report.prefix + report.prelim.summary,
        messages=turn.messages,
        session_meta=turn.session_meta,
        extra_secrets=turn.secrets,
        telemetry=report.telemetry,
        max_total_bytes=archive_max_total_bytes,
        max_age_days=archive_max_age_days,
        max_tool_output_chars=archive_max_tool_output_chars,
    )
    disc_summary = finalize_summary(
        capture=report.prelim,
        error_message=turn.guard.error_message,
        summary_prefix=report.prefix,
        status=status,
        model=order.model,
        secrets=turn.secrets,
        max_output_chars=order.limits.max_output_chars,
        artifact_path=artifact_path,
        settings_file=settings_file,
        fallback_note=fallback_note,
        attempted_models=attempted_models,
        retry_estimate=retry_estimate,
        no_fallbacks_configured=no_fallbacks_configured,
    )
    result = DiscoveryResult(
        status=status,
        session_id=turn.session_id,
        files_changed=turn.scope.files_changed,
        scope_violations=turn.scope.violations,
        token_usage=report.prelim.token_usage,
        telemetry=report.telemetry,
        summary=disc_summary,
        artifact_path=artifact_path,
    )
    return result, (status != "completed")
