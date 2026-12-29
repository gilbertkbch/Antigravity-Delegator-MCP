"""Receipt check and live test prompt via the OpenCode CLI.

Used by every direct-API-key add path to confirm OpenCode actually received the
credential (`opencode auth list --format json`) and that the key works by sending
one short test prompt (`opencode run ... "Reply with exactly: OK"`).

Security: API keys are never returned in results; error/reply text is redacted
with the shared `[REDACTED]` pattern.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

TEST_PROMPT = "Reply with exactly: OK"
VALIDATION_NOTICE = (
    "Before the key is accepted, OpenCode will confirm receipt of the credential and send one short "
    f"test prompt (`{TEST_PROMPT}`) to the new model with `opencode run` to check that the key works "
    "(this uses a few tokens)."
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class CliProbeError(RuntimeError):
    """Raised when the OpenCode CLI cannot be queried reliably."""


@dataclass(frozen=True, slots=True)
class CliResult:
    """Raw result of one OpenCode CLI invocation."""

    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


CliRunner = Callable[[Sequence[str], float, Mapping[str, str] | None, str | None], CliResult]


@dataclass(frozen=True, slots=True)
class AuthEntry:
    """One provider entry from `opencode auth list --format json` (never holds secrets)."""

    id: str
    name: str = ""
    credential_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PromptTestResult:
    """Outcome of the short live test prompt sent to the newly added model."""

    ok: bool
    provider: str
    model: str
    reply: str = ""
    exact_match: bool = False
    error: str | None = None
    elapsed_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "provider": self.provider,
            "model": self.model,
            "reply": self.reply,
            "exact_match": self.exact_match,
            "error": self.error,
            "elapsed_s": self.elapsed_s,
        }


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text or "")


def _redact_secret(text: str, secret: str | None) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _coerce_output(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _format_seconds(value: float) -> str:
    try:
        if float(value).is_integer():
            return str(int(value))
    except (TypeError, ValueError):
        pass
    return f"{value:g}"


def default_cli_runner(
    argv: Sequence[str],
    timeout_s: float,
    extra_env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> CliResult:
    """Run one OpenCode CLI command with a mandatory timeout and no console window on Windows."""
    env = os.environ.copy()
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "stdin": subprocess.DEVNULL,
        "timeout": timeout_s,
        "env": env,
        "cwd": cwd,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(list(argv), **kwargs)
        return CliResult(
            returncode=completed.returncode,
            stdout=_coerce_output(completed.stdout),
            stderr=_coerce_output(completed.stderr),
        )
    except subprocess.TimeoutExpired as exc:
        return CliResult(
            returncode=None,
            stdout=_coerce_output(exc.stdout),
            stderr=_coerce_output(exc.stderr),
            timed_out=True,
        )
    except OSError as exc:
        return CliResult(returncode=None, stdout="", stderr=str(exc))


class OpenCodeCliProbe:
    """Thin synchronous wrapper around the OpenCode CLI for auth/model/prompt checks."""

    def __init__(
        self,
        binary_resolver: Callable[[], str],
        runner: CliRunner | None = None,
        *,
        extra_env: Mapping[str, str] | None = None,
        standalone: bool = True,
        auth_timeout_s: float = 30.0,
        run_timeout_s: float = 90.0,
    ) -> None:
        self._binary_resolver = binary_resolver
        self._runner: CliRunner = runner or default_cli_runner
        self.extra_env = dict(extra_env) if extra_env else None
        self.standalone = bool(standalone)
        self.auth_timeout_s = float(auth_timeout_s)
        self.run_timeout_s = float(run_timeout_s)

    def _binary(self) -> str:
        try:
            binary = self._binary_resolver()
        except Exception as exc:
            raise CliProbeError(f"Could not resolve the OpenCode CLI binary: {exc}") from exc
        if not binary or not str(binary).strip():
            raise CliProbeError("Could not resolve the OpenCode CLI binary.")
        return str(binary)

    def _standalone_args(self) -> list[str]:
        return ["--standalone"] if self.standalone else []

    def _run(self, args: Sequence[str], timeout_s: float, cwd: str | None = None) -> CliResult:
        argv = [self._binary(), *args]
        env = dict(self.extra_env) if self.extra_env else None
        try:
            return self._runner(argv, timeout_s, env, cwd)
        except Exception as exc:
            return CliResult(returncode=None, stdout="", stderr=str(exc))

    @staticmethod
    def _failure_detail(res: CliResult) -> str:
        lines = [ln.strip() for ln in _strip_ansi(res.stderr).splitlines() if ln.strip()]
        if lines:
            return lines[-1]
        if res.returncode is not None:
            return f"exit code {res.returncode}"
        return "OpenCode CLI did not return an exit code"

    def auth_list(self) -> list[AuthEntry]:
        """Return provider entries from `opencode auth list --format json` (raises CliProbeError)."""
        res = self._run(["auth", "list", "--format", "json", *self._standalone_args()], self.auth_timeout_s)
        if res.timed_out:
            raise CliProbeError(
                f"`opencode auth list` timed out after {_format_seconds(self.auth_timeout_s)}s"
            )
        if res.returncode != 0:
            raise CliProbeError(f"`opencode auth list` failed: {self._failure_detail(res)}")
        text = _strip_ansi(res.stdout).strip()
        if not text:
            raise CliProbeError("`opencode auth list` returned empty output.")
        start = text.find("[")
        end = text.rfind("]")
        candidate = text[start : end + 1] if start != -1 and end > start else text
        try:
            parsed = json.loads(candidate)
        except ValueError as exc:
            raise CliProbeError(f"`opencode auth list` returned invalid JSON: {exc}") from exc
        if not isinstance(parsed, list):
            raise CliProbeError("`opencode auth list` returned unexpected JSON (expected an array).")
        entries: list[AuthEntry] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()
            if not pid:
                continue
            creds: list[str] = []
            connections = item.get("connections")
            if isinstance(connections, list):
                for conn in connections:
                    if isinstance(conn, dict):
                        cid = conn.get("id")
                        if cid:
                            creds.append(str(cid))
                    elif isinstance(conn, str) and conn:
                        creds.append(conn)
            entries.append(
                AuthEntry(id=pid, name=str(item.get("name") or pid), credential_ids=tuple(creds))
            )
        return entries

    def list_models(self, provider: str | None = None) -> list[tuple[str, str]]:
        """Parse `opencode models` lines into `(provider, model)` tuples."""
        res = self._run(["models", *self._standalone_args()], self.auth_timeout_s)
        if res.timed_out:
            raise CliProbeError(f"`opencode models` timed out after {_format_seconds(self.auth_timeout_s)}s")
        if res.returncode != 0:
            raise CliProbeError(f"`opencode models` failed: {self._failure_detail(res)}")
        wanted = provider.strip().lower() if provider else None
        seen: set[tuple[str, str]] = set()
        models: list[tuple[str, str]] = []
        for line in _strip_ansi(res.stdout).splitlines():
            text = line.strip()
            if not text or "/" not in text:
                continue
            prov, mid = text.split("/", 1)
            prov = prov.strip()
            mid = mid.strip()
            if not prov or not mid:
                continue
            if wanted and prov.lower() != wanted:
                continue
            key = (prov.lower(), mid)
            if key in seen:
                continue
            seen.add(key)
            models.append((prov, mid))
        return models

    def test_prompt(
        self,
        provider: str,
        model: str,
        *,
        secret: str | None = None,
    ) -> PromptTestResult:
        """Send `TEST_PROMPT` to `<provider>/<model>` from a fresh temp cwd with a hard timeout."""
        prov = provider.strip()
        mid = model.strip()
        started = time.monotonic()
        argv = ["run", "--archived", *self._standalone_args(), "-m", f"{prov}/{mid}", TEST_PROMPT]
        cwd = tempfile.mkdtemp(prefix="agy-opencode-keytest-")
        try:
            res = self._run(argv, self.run_timeout_s, cwd=cwd)
        finally:
            shutil.rmtree(cwd, ignore_errors=True)
        elapsed_s = round(time.monotonic() - started, 3)

        stdout = _strip_ansi(res.stdout)
        stderr = _strip_ansi(res.stderr)
        reply = stdout.strip()
        stderr_lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
        error_lines = [ln for ln in stderr_lines if ln.startswith("Error:")]
        retry_lines = [ln for ln in stderr_lines if ln.startswith("! retrying")]

        if res.timed_out:
            detail = error_lines[-1] if error_lines else (retry_lines[-1] if retry_lines else (stderr_lines[-1] if stderr_lines else "no output"))
            error = f"Test prompt timed out after {_format_seconds(self.run_timeout_s)}s: {detail}"
            return PromptTestResult(
                ok=False,
                provider=prov,
                model=mid,
                reply=_redact_secret(reply, secret),
                exact_match=False,
                error=_redact_secret(error, secret),
                elapsed_s=elapsed_s,
            )

        valid = (
            not res.timed_out
            and res.returncode == 0
            and not error_lines
            and bool(reply)
        )
        if valid:
            normalized = reply.rstrip(".").strip().lower()
            return PromptTestResult(
                ok=True,
                provider=prov,
                model=mid,
                reply=_redact_secret(reply, secret),
                exact_match=normalized == "ok",
                error=None,
                elapsed_s=elapsed_s,
            )

        if error_lines:
            detail = error_lines[-1]
        elif retry_lines:
            detail = retry_lines[-1]
        elif stderr_lines:
            detail = stderr_lines[-1]
        elif res.returncode is not None:
            detail = f"exit code {res.returncode}"
        else:
            detail = "OpenCode CLI did not return an exit code"
        return PromptTestResult(
            ok=False,
            provider=prov,
            model=mid,
            reply=_redact_secret(reply, secret),
            exact_match=False,
            error=_redact_secret(detail, secret),
            elapsed_s=elapsed_s,
        )

    def logout(self, provider: str, credential_id: str) -> bool:
        """Best-effort `opencode auth logout <provider> <credential_id>`."""
        pid = provider.strip()
        cid = credential_id.strip()
        if not pid or not cid:
            return False
        res = self._run(["auth", "logout", pid, cid, *self._standalone_args()], self.auth_timeout_s)
        return (not res.timed_out) and res.returncode == 0


__all__ = [
    "AuthEntry",
    "CliProbeError",
    "CliResult",
    "CliRunner",
    "OpenCodeCliProbe",
    "PromptTestResult",
    "TEST_PROMPT",
    "VALIDATION_NOTICE",
    "default_cli_runner",
]
