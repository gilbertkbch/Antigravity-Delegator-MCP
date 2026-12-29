"""OpenCode implementation of the `HarnessAdapter` seam.

Wraps `DaemonPool`, `OpenCodeClient`, OpenCode v2 integration/credential APIs,
and shared global OpenCode custom provider config (`~/.config/opencode/opencode.json`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..config import ServerConfig
from ..daemon.http_client import OpenCodeClient, OpenCodeHTTPError, extract_model_identity
from ..daemon.manager import (
    DaemonManager,
    DaemonPool,
    SingleDaemonPool,
    coerce_daemon_pool,
    resolve_opencode_binary,
)
from .adapter import (
    CustomProviderSpec,
    ProviderConnectResult,
    ProviderInfo,
)
from .cli_probe import AuthEntry, OpenCodeCliProbe, PromptTestResult

_PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

WELL_KNOWN_PROVIDERS: tuple[ProviderInfo, ...] = (
    ProviderInfo(id="deepseek", name="DeepSeek", auth_methods=("key",)),
    ProviderInfo(id="openai", name="OpenAI", auth_methods=("key",)),
    ProviderInfo(id="anthropic", name="Anthropic", auth_methods=("key",)),
    ProviderInfo(id="google", name="Google Gemini", auth_methods=("key",)),
    ProviderInfo(id="openrouter", name="OpenRouter", auth_methods=("key",)),
    ProviderInfo(id="xai", name="xAI", auth_methods=("key",)),
    ProviderInfo(id="groq", name="Groq", auth_methods=("key",)),
    ProviderInfo(id="mistral", name="Mistral", auth_methods=("key",)),
)


def default_opencode_config_path() -> Path:
    """Return the shared global OpenCode configuration file path (`~/.config/opencode/opencode.json`)."""
    explicit = os.environ.get("OPENCODE_CONFIG")
    if explicit and explicit.strip():
        return Path(explicit.strip()).expanduser()
    config_dir = os.environ.get("OPENCODE_CONFIG_DIR")
    if config_dir and config_dir.strip():
        return Path(config_dir.strip()).expanduser() / "opencode.json"
    return Path.home() / ".config" / "opencode" / "opencode.json"


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _validation_error_message(pid: str, model: str | None, reason: str) -> str:
    return f"API key validation failed for `{pid}/{model or 'unknown'}`: {reason}"


def _credential_ids_for(entries: list[AuthEntry], pid: str) -> list[str]:
    wanted = pid.strip().lower()
    ids: list[str] = []
    for entry in entries:
        if entry.id.strip().lower() != wanted:
            continue
        for cid in entry.credential_ids:
            if cid and cid not in ids:
                ids.append(cid)
    return ids


def _redacted_validation(validation: dict[str, Any], secret: str) -> dict[str, Any]:
    return {
        key: (_redact_secret(value, secret) if isinstance(value, str) else value)
        for key, value in validation.items()
    }


def _synthetic_validation(
    provider: str,
    model: str | None,
    error: str,
    *,
    rolled_back: bool,
) -> dict[str, Any]:
    return {
        "ok": False,
        "provider": provider,
        "model": model or "",
        "reply": "",
        "exact_match": False,
        "error": error,
        "elapsed_s": 0.0,
        "rolled_back": rolled_back,
    }


def _strip_jsonc_comments(text: str) -> str:
    """Strip `//` and `/* ... */` comments outside strings so `.jsonc` can be parsed safely."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _normalize_models_for_provider(
    models: list[dict[str, Any]],
    provider_id: str,
) -> tuple[dict[str, Any], ...]:
    target = provider_id.strip().lower()
    matched: list[dict[str, Any]] = []
    for entry in models:
        if not isinstance(entry, dict):
            continue
        prov, mid = extract_model_identity(entry)
        if not mid:
            continue
        if prov.lower() == target:
            matched.append(
                {
                    "provider": prov or provider_id,
                    "id": mid,
                    "name": str(entry.get("name") or mid),
                }
            )
    return tuple(matched)


class OpenCodeHarnessAdapter:
    """`HarnessAdapter` implementation backed by OpenCode v2 `opencode serve`."""

    def __init__(
        self,
        daemon: DaemonPool | SingleDaemonPool | DaemonManager,
        client: OpenCodeClient,
        config: ServerConfig,
        *,
        opencode_config_path: Path | None = None,
        cli_probe: OpenCodeCliProbe | None = None,
    ) -> None:
        self.daemon = daemon
        self._pool = coerce_daemon_pool(daemon)
        self.client = client
        self.config = config
        self._opencode_config_path = opencode_config_path
        if cli_probe is None:
            extra_env = (
                {"OPENCODE_CONFIG": str(Path(opencode_config_path).expanduser())}
                if opencode_config_path is not None
                else None
            )
            cli_probe = OpenCodeCliProbe(
                lambda: resolve_opencode_binary(config.opencode_bin),
                extra_env=extra_env,
            )
        self._cli_probe = cli_probe

    async def _probe_auth_list(self) -> list[AuthEntry]:
        return await asyncio.to_thread(self._cli_probe.auth_list)

    async def _probe_list_models(self, provider: str | None = None) -> list[tuple[str, str]]:
        return await asyncio.to_thread(self._cli_probe.list_models, provider)

    async def _probe_test_prompt(
        self, provider: str, model: str, *, secret: str | None = None
    ) -> PromptTestResult:
        return await asyncio.to_thread(self._cli_probe.test_prompt, provider, model, secret=secret)

    async def _probe_logout(self, provider: str, credential_id: str) -> bool:
        try:
            return bool(await asyncio.to_thread(self._cli_probe.logout, provider, credential_id))
        except Exception:
            return False

    async def _rollback_credentials(
        self,
        pid: str,
        baseline_ids: set[str] | frozenset[str],
        after_ids: list[str],
    ) -> bool:
        new_ids = [cid for cid in after_ids if cid not in baseline_ids]
        if not new_ids:
            return False
        results = [await self._probe_logout(pid, cid) for cid in new_ids]
        return all(results)

    @property
    def name(self) -> str:
        return "opencode"

    def _config_path(self) -> Path:
        return (
            Path(self._opencode_config_path).expanduser()
            if self._opencode_config_path is not None
            else default_opencode_config_path()
        )

    async def ensure_ready(self, directory: Path | None = None) -> Any:
        target = directory or self.config.default_directory
        async with self._pool.acquire(target) as dm:
            return dm.info()

    async def list_models(
        self,
        *,
        provider: str | None = None,
        directory: Path | None = None,
    ) -> list[dict[str, Any]]:
        entries = await self.client.list_models(directory=directory)
        if not provider:
            return entries
        wanted = provider.strip().lower()
        return [
            entry
            for entry in entries
            if extract_model_identity(entry)[0].lower() == wanted
        ]

    async def list_providers(
        self,
        *,
        directory: Path | None = None,
    ) -> list[ProviderInfo]:
        by_id: dict[str, ProviderInfo] = {p.id: p for p in WELL_KNOWN_PROVIDERS}
        raw_integrations: Any = None
        with contextlib.suppress(Exception):
            raw_integrations = await self.client._request(
                "GET",
                "/api/integration",
                directory=directory,
            )
        items: list[Any] = []
        if isinstance(raw_integrations, list):
            items = raw_integrations
        elif isinstance(raw_integrations, dict):
            data = raw_integrations.get("data") or raw_integrations.get("integrations")
            if isinstance(data, list):
                items = data

        for item in items:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip().lower()
            if not pid:
                continue
            name = str(item.get("name") or pid).strip()
            connections = item.get("connections")
            connected = bool(connections) if isinstance(connections, list) else bool(item.get("connected"))
            methods_raw = item.get("methods")
            methods: list[str] = []
            if isinstance(methods_raw, list):
                for m in methods_raw:
                    if isinstance(m, str):
                        methods.append(m)
                    elif isinstance(m, dict) and m.get("id"):
                        methods.append(str(m["id"]))
            if not methods:
                methods = ["key"]
            by_id[pid] = ProviderInfo(
                id=pid,
                name=name,
                connected=connected,
                auth_methods=tuple(methods),
            )

        # Enrich with live model counts per provider when available
        counts: dict[str, int] = {}
        with contextlib.suppress(Exception):
            for entry in await self.client.list_models(directory=directory):
                prov, mid = extract_model_identity(entry)
                if prov and mid:
                    counts[prov.lower()] = counts.get(prov.lower(), 0) + 1

        result: list[ProviderInfo] = []
        for pid, info in sorted(by_id.items(), key=lambda kv: (not kv[1].connected, kv[0])):
            cnt = counts.get(pid)
            result.append(
                ProviderInfo(
                    id=info.id,
                    name=info.name,
                    connected=info.connected or (cnt is not None and cnt > 0 and pid != "opencode"),
                    auth_methods=info.auth_methods,
                    models_count=cnt,
                )
            )
        return result

    async def reload_config(self, *, directory: Path | None = None) -> bool:
        try:
            await self.client._request(
                "POST",
                "/api/location/reload",
                directory=directory,
                retry_on_disconnect=False,
            )
            return True
        except Exception:
            return False

    async def connect_provider_key(
        self,
        provider_id: str,
        api_key: str,
        *,
        label: str | None = None,
        directory: Path | None = None,
        model_id: str | None = None,
    ) -> ProviderConnectResult:
        pid = provider_id.strip().lower()
        secret = api_key.strip()
        provider_name = label.strip() if label and label.strip() else pid
        if not pid or not _PROVIDER_ID_RE.match(pid):
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                error="Invalid provider_id (use lowercase letters, digits, '.', '_', or '-').",
            )
        if not secret:
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                error="API key cannot be empty.",
            )

        # Fail closed: snapshot existing credentials before POSTing anything.
        try:
            before_entries = await self._probe_auth_list()
        except Exception as exc:
            reason = _redact_secret(
                f"could not run OpenCode CLI (`opencode auth list`) before adding the key: {exc}",
                secret,
            )
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                provider_name=provider_name,
                auth_confirmed=False,
                validation=_redacted_validation(
                    _synthetic_validation(pid, model_id, reason, rolled_back=False), secret
                ),
                error=_validation_error_message(pid, model_id, reason),
            )
        baseline_ids = set(_credential_ids_for(before_entries, pid))

        body: dict[str, Any] = {"key": secret, "apiKey": secret}
        if label and label.strip():
            body["label"] = label.strip()

        encoded_id = quote(pid, safe="")
        try:
            await self.client._request(
                "POST",
                f"/api/integration/{encoded_id}/connect/key",
                directory=directory,
                json_body=body,
                retry_on_disconnect=False,
            )
        except Exception as exc:
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                error=_redact_secret(str(exc), secret),
            )

        await self.reload_config(directory=directory)
        models: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            models = await self.client.list_models(directory=directory)

        added = _normalize_models_for_provider(models, pid)
        test_model = (model_id or "").strip()
        if not test_model and added:
            test_model = str(added[0].get("id") or "").strip()
        try:
            auth_after = await self._probe_auth_list()
        except Exception as exc:
            reason = _redact_secret(f"could not confirm receipt with `opencode auth list`: {exc}", secret)
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                provider_name=provider_name,
                auth_confirmed=False,
                validation=_redacted_validation(
                    _synthetic_validation(pid, test_model or model_id, reason, rolled_back=False), secret
                ),
                error=_validation_error_message(pid, test_model or model_id, reason),
            )
        after_ids = _credential_ids_for(auth_after, pid)
        if not after_ids:
            reason = f"OpenCode auth list did not confirm a credential for provider `{pid}`."
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                provider_name=provider_name,
                auth_confirmed=False,
                validation=_redacted_validation(
                    _synthetic_validation(pid, test_model or model_id, reason, rolled_back=False), secret
                ),
                error=_validation_error_message(pid, test_model or model_id, reason),
            )
        if not test_model:
            try:
                cli_models = await self._probe_list_models(pid)
            except Exception:
                cli_models = []
            if cli_models:
                test_model = cli_models[0][1]
        if not test_model:
            reason = f"no model available to test for provider `{pid}`."
            rolled_back = await self._rollback_credentials(pid, baseline_ids, after_ids)
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                provider_name=provider_name,
                auth_confirmed=True,
                validation=_redacted_validation(
                    _synthetic_validation(pid, None, reason, rolled_back=rolled_back), secret
                ),
                error=_validation_error_message(pid, None, reason),
            )

        try:
            prompt_result = await self._probe_test_prompt(pid, test_model, secret=secret)
        except Exception as exc:
            prompt_result = PromptTestResult(
                ok=False,
                provider=pid,
                model=test_model,
                error=_redact_secret(str(exc), secret),
            )
        if not prompt_result.ok:
            rolled_back = await self._rollback_credentials(pid, baseline_ids, after_ids)
            validation = _redacted_validation(
                {**prompt_result.to_dict(), "rolled_back": rolled_back}, secret
            )
            reason = _redact_secret(prompt_result.error or "test prompt failed", secret)
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                provider_name=provider_name,
                auth_confirmed=True,
                validation=validation,
                error=_validation_error_message(pid, test_model, reason),
            )

        validation = _redacted_validation(
            {**prompt_result.to_dict(), "rolled_back": False}, secret
        )
        if not added:
            # The live test prompt proved this model works even if the daemon has not listed it yet.
            added = ({"provider": pid, "id": test_model, "name": test_model},)
        # Recommend exactly the model whose key was just proven by the live test prompt.
        recommended = {"provider": pid, "id": test_model}
        return ProviderConnectResult(
            ok=True,
            provider_id=pid,
            provider_name=provider_name,
            added_models=added,
            recommended_default=recommended,
            ask_set_default=bool(added),
            message=(
                f"Connected direct API provider `{pid}` ({len(added)} live model(s) detected)."
                if added
                else f"Connected direct API provider `{pid}` in OpenCode."
            ),
            auth_confirmed=True,
            validation=validation,
        )

    async def configure_custom_provider(
        self,
        spec: CustomProviderSpec,
        *,
        directory: Path | None = None,
        model_id: str | None = None,
    ) -> ProviderConnectResult:
        pid = spec.provider_id.strip().lower()
        secret = spec.api_key.strip()
        base_url = spec.base_url.strip()
        model_ids = tuple(m.strip() for m in spec.model_ids if m and m.strip())

        if not pid or not _PROVIDER_ID_RE.match(pid):
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                error="Invalid provider_id (use lowercase letters, digits, '.', '_', or '-').",
            )
        if not base_url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                error="base_url must use https:// (or localhost/127.0.0.1 for local model servers).",
            )
        if not secret:
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                error="API key cannot be empty.",
            )
        if not model_ids:
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                error="Provide at least one model ID.",
            )

        config_path = self._config_path()
        original_bytes: bytes | None = None
        config_data: dict[str, Any] = {}
        if config_path.exists():
            try:
                original_bytes = config_path.read_bytes()
                raw_text = original_bytes.decode("utf-8-sig")
                if raw_text.strip():
                    loaded = json.loads(_strip_jsonc_comments(raw_text))
                    if not isinstance(loaded, dict):
                        raise ValueError("OpenCode config root must be a JSON object.")
                    config_data = loaded
            except Exception as exc:
                return ProviderConnectResult(
                    ok=False,
                    provider_id=pid,
                    error=_redact_secret(f"Failed reading {config_path}: {exc}", secret),
                )
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = config_path.with_name(f"{config_path.name}.backup-{stamp}")
            with contextlib.suppress(OSError):
                shutil.copy2(config_path, backup)

        providers_obj = config_data.get("provider") or config_data.get("providers")
        if not isinstance(providers_obj, dict):
            providers_obj = {}
        providers_key = "provider" if "provider" in config_data else "providers"
        providers_obj[pid] = {
            "npm": spec.package,
            "name": spec.name.strip() or pid,
            "options": {
                "baseURL": base_url,
                "apiKey": secret,
            },
            "models": {mid: {"name": mid} for mid in model_ids},
        }
        config_data[providers_key] = providers_obj

        try:
            _atomic_write_json(config_path, config_data)
        except Exception as exc:
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                error=_redact_secret(f"Failed writing {config_path}: {exc}", secret),
            )

        await self.reload_config(directory=directory)
        live_models: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            live_models = await self.client.list_models(directory=directory)

        added = _normalize_models_for_provider(live_models, pid)
        if not added:
            added = tuple({"provider": pid, "id": mid, "name": mid} for mid in model_ids)

        receipt = False
        receipt_error: str | None = None
        try:
            entries = await self._probe_auth_list()
            receipt = bool(_credential_ids_for(entries, pid))
        except Exception as exc:
            receipt_error = str(exc)
        if not receipt:
            try:
                receipt = bool(await self._probe_list_models(pid))
            except Exception as exc:
                if receipt_error is None:
                    receipt_error = str(exc)
        test_model = (model_id or "").strip() or model_ids[0]
        if not receipt:
            restored = await self._restore_custom_config(config_path, original_bytes, directory)
            reason = _redact_secret(
                f"OpenCode did not confirm provider `{pid}` in auth list or models"
                + (f": {receipt_error}" if receipt_error else ""),
                secret,
            )
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                provider_name=spec.name.strip() or pid,
                auth_confirmed=False,
                validation=_redacted_validation(
                    _synthetic_validation(pid, test_model, reason, rolled_back=restored), secret
                ),
                error=_validation_error_message(pid, test_model, reason),
            )

        try:
            prompt_result = await self._probe_test_prompt(pid, test_model, secret=secret)
        except Exception as exc:
            prompt_result = PromptTestResult(
                ok=False,
                provider=pid,
                model=test_model,
                error=_redact_secret(str(exc), secret),
            )
        if not prompt_result.ok:
            restored = await self._restore_custom_config(config_path, original_bytes, directory)
            validation = _redacted_validation(
                {**prompt_result.to_dict(), "rolled_back": restored}, secret
            )
            reason = _redact_secret(prompt_result.error or "test prompt failed", secret)
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                provider_name=spec.name.strip() or pid,
                auth_confirmed=True,
                validation=validation,
                error=_validation_error_message(pid, test_model, reason),
            )

        validation = _redacted_validation(
            {**prompt_result.to_dict(), "rolled_back": False}, secret
        )
        # Recommend exactly the model whose key was just proven by the live test prompt.
        recommended = {"provider": pid, "id": test_model}
        return ProviderConnectResult(
            ok=True,
            provider_id=pid,
            provider_name=spec.name.strip() or pid,
            added_models=added,
            recommended_default=recommended,
            ask_set_default=True,
            message=f"Configured custom direct API provider `{pid}` in {config_path} ({len(added)} model(s)).",
            auth_confirmed=True,
            validation=validation,
        )

    async def _restore_custom_config(
        self,
        config_path: Path,
        original_bytes: bytes | None,
        directory: Path | None,
    ) -> bool:
        try:
            if original_bytes is None:
                with contextlib.suppress(FileNotFoundError):
                    config_path.unlink()
            else:
                config_path.parent.mkdir(parents=True, exist_ok=True)
                config_path.write_bytes(original_bytes)
            await self.reload_config(directory=directory)
            return True
        except Exception:
            return False

    async def verify_cli_providers(
        self,
        *,
        provider_id: str | None = None,
        directory: Path | None = None,
        model_id: str | None = None,
        baseline_credential_ids: frozenset[str] | None = None,
    ) -> ProviderConnectResult:
        """Reload config, confirm CLI credential receipt, and test the key with a live prompt."""
        await self.reload_config(directory=directory)
        models = await self.client.list_models(directory=directory)
        requested_pid = provider_id.strip().lower() if provider_id and provider_id.strip() else ""
        try:
            entries = await self._probe_auth_list()
        except Exception as exc:
            pid = requested_pid or "unknown"
            reason = f"could not confirm credentials with `opencode auth list`: {exc}"
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                provider_name=pid,
                auth_confirmed=False,
                validation=_synthetic_validation(pid, model_id, reason, rolled_back=False),
                error=_validation_error_message(pid, model_id, reason),
            )

        matched: tuple[dict[str, Any], ...] = ()
        if requested_pid:
            pid = requested_pid
            matched = _normalize_models_for_provider(models, pid)
            if not _credential_ids_for(entries, pid):
                reason = f"OpenCode auth list did not confirm a credential for provider `{pid}`."
                return ProviderConnectResult(
                    ok=False,
                    provider_id=pid,
                    provider_name=pid,
                    auth_confirmed=False,
                    validation=_synthetic_validation(pid, model_id, reason, rolled_back=False),
                    error=_validation_error_message(pid, model_id, reason),
                )
        else:
            pid = ""
            for entry in entries:
                candidate = entry.id.strip().lower()
                if not candidate or candidate == "opencode" or not entry.credential_ids:
                    continue
                candidate_models = _normalize_models_for_provider(models, candidate)
                if candidate_models:
                    pid = candidate
                    matched = candidate_models
                    break
            if not pid:
                pid = entries[0].id.strip().lower() if entries else "unknown"
                reason = "No matching provider models found in OpenCode."
                return ProviderConnectResult(
                    ok=False,
                    provider_id=pid,
                    provider_name=pid,
                    auth_confirmed=False,
                    validation=_synthetic_validation(pid, model_id, reason, rolled_back=False),
                    error=_validation_error_message(pid, model_id, reason),
                )

        after_ids = _credential_ids_for(entries, pid)
        test_model = (model_id or "").strip()
        if not test_model and matched:
            test_model = str(matched[0].get("id") or "").strip()
        if not test_model:
            try:
                cli_models = await self._probe_list_models(pid)
            except Exception:
                cli_models = []
            if cli_models:
                test_model = cli_models[0][1]

        async def _fail(
            reason: str,
            *,
            prompt_result: PromptTestResult | None = None,
            auth_confirmed: bool = True,
        ) -> ProviderConnectResult:
            rolled_back = False
            if baseline_credential_ids is not None:
                rolled_back = await self._rollback_credentials(
                    pid, baseline_credential_ids, after_ids
                )
            else:
                reason = f"{reason} Run `opencode auth logout {pid}` to remove the stored credential."
            if prompt_result is not None:
                validation = {**prompt_result.to_dict(), "error": reason, "rolled_back": rolled_back}
            else:
                validation = _synthetic_validation(
                    pid, test_model or model_id, reason, rolled_back=rolled_back
                )
            return ProviderConnectResult(
                ok=False,
                provider_id=pid,
                provider_name=pid,
                auth_confirmed=auth_confirmed,
                validation=validation,
                error=_validation_error_message(pid, test_model or model_id, reason),
            )

        if not test_model:
            reason = f"no model available to test for provider `{pid}`."
            return await _fail(reason)
        try:
            prompt_result = await self._probe_test_prompt(pid, test_model)
        except Exception as exc:
            prompt_result = PromptTestResult(
                ok=False, provider=pid, model=test_model, error=str(exc)
            )
        if not prompt_result.ok:
            return await _fail(prompt_result.error or "test prompt failed", prompt_result=prompt_result)

        validation = {**prompt_result.to_dict(), "rolled_back": False}
        if not matched:
            # The live test prompt proved this model works even if the daemon has not listed it yet.
            matched = ({"provider": pid, "id": test_model, "name": test_model},)
        # Recommend exactly the model whose key was just proven by the live test prompt.
        recommended = {"provider": pid, "id": test_model}
        return ProviderConnectResult(
            ok=True,
            provider_id=pid,
            provider_name=pid,
            added_models=matched,
            recommended_default=recommended,
            ask_set_default=bool(matched),
            message=(
                f"Verified {len(matched)} live direct-API model(s) in OpenCode."
                if matched
                else f"Verified API key for `{pid}/{test_model}` in OpenCode."
            ),
            error=None,
            auth_confirmed=True,
            validation=validation,
        )

    def daemon_status(self, directory: Path | None = None) -> list[Any]:
        return list(self._pool.info_all())

    async def restart(self, directory: Path | None = None) -> Any:
        target = directory or self.config.default_directory
        return await self._pool.restart(target)

    async def abort_session(
        self,
        session_id: str,
        *,
        directory: Path | None = None,
    ) -> bool:
        try:
            await self.client.abort_session(session_id, directory=directory)
            return True
        except OpenCodeHTTPError:
            return False

    async def close(self) -> None:
        await self.client.close()

    async def stop_all(self) -> None:
        await self._pool.stop_all()


__all__ = [
    "OpenCodeHarnessAdapter",
    "WELL_KNOWN_PROVIDERS",
    "default_opencode_config_path",
]
