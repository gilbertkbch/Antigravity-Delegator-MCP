"""Executable specification tests (Law 8) for v0.5.0 HarnessAdapter, bundled OpenCode,
Direct API portal, and customizable model settings.

Locked in Stage 1 before Stage 2 implementation.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import tarfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ADAPTER_FILE = REPO_ROOT / "src" / "agy_opencode_mcp" / "harness" / "adapter.py"


# ---------------------------------------------------------------------------
# 1. Seam Isolation & HarnessAdapter Contract (Law 5)
# ---------------------------------------------------------------------------


def test_harness_adapter_interface_has_zero_forbidden_imports() -> None:
    """`harness/adapter.py` must stay transport/UI/OpenCode-agnostic."""
    tree = ast.parse(ADAPTER_FILE.read_text(encoding="utf-8"))
    forbidden = {"httpx", "subprocess", "tkinter", "mcp"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
    assert imported.isdisjoint(forbidden), f"Forbidden imports in adapter.py: {imported & forbidden}"


def test_opencode_harness_adapter_implements_protocol(tmp_path: Path) -> None:
    """`OpenCodeHarnessAdapter` must satisfy the `HarnessAdapter` runtime protocol."""
    from agy_opencode_mcp.config import ServerConfig
    from agy_opencode_mcp.daemon.http_client import OpenCodeClient
    from agy_opencode_mcp.daemon.manager import DaemonPool
    from agy_opencode_mcp.harness.adapter import HarnessAdapter
    from agy_opencode_mcp.harness.opencode import OpenCodeHarnessAdapter

    cfg = ServerConfig.from_env(tmp_path)
    pool = DaemonPool(cfg)
    client = OpenCodeClient(pool)
    adapter = OpenCodeHarnessAdapter(pool, client, cfg)
    assert isinstance(adapter, HarnessAdapter)
    assert adapter.name == "opencode"


# ---------------------------------------------------------------------------
# 2. Managed OpenCode Runtime, Stored Location & Strict Uninstall Safety
# ---------------------------------------------------------------------------


def test_managed_opencode_dir_uses_canonical_antigravity_delegation_mcp_name() -> None:
    from agy_opencode_mcp.harness.runtime import default_managed_opencode_dir

    managed = default_managed_opencode_dir()
    assert managed.parts[-3:] == ("runtime", "antigravity-delegation-mcp", "opencode")


def test_pure_python_managed_opencode_install_verifies_sha512_and_writes_manifest(
    tmp_path: Path,
) -> None:
    """Pure-Python tarball installer must verify SHA-512, extract binary, and write manifest."""
    from agy_opencode_mcp.harness.runtime import install_managed_opencode

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        binary_bytes = b"#!/bin/sh\necho opencode v2.6.7\n"
        info = tarfile.TarInfo(name="package/bin/opencode.exe")
        info.size = len(binary_bytes)
        tar.addfile(info, io.BytesIO(binary_bytes))
    tarball_bytes = buf.getvalue()
    expected_integrity = "sha512-" + base64.b64encode(hashlib.sha512(tarball_bytes).digest()).decode("ascii")

    def fake_fetch_json(url: str) -> dict[str, Any]:
        assert url.startswith("https://registry.npmjs.org/")
        return {
            "version": "2.6.7",
            "dist": {
                "tarball": "https://registry.npmjs.org/@opencode/cli-windows-x64/-/cli-windows-x64-2.6.7.tgz",
                "integrity": expected_integrity,
            },
        }

    def fake_fetch_bytes(url: str) -> bytes:
        assert url.endswith(".tgz")
        return tarball_bytes

    install_dir = tmp_path / "runtime" / "antigravity-delegation-mcp" / "opencode"
    runtime_info = install_managed_opencode(
        version="2.6.7",
        install_dir=install_dir,
        system="win32",
        machine="amd64",
        fetch_json=fake_fetch_json,
        fetch_bytes=fake_fetch_bytes,
    )
    assert runtime_info.managed is True
    assert runtime_info.version == "2.6.7"
    assert Path(runtime_info.binary_path).is_file()
    manifest_path = install_dir / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["managed_by"] == "antigravity-delegation-mcp"
    assert manifest["version"] == "2.6.7"

    # Tampered tarball must be rejected before writing
    with pytest.raises(ValueError, match="integrity|sha512"):
        install_managed_opencode(
            version="2.6.7",
            install_dir=tmp_path / "tampered",
            system="win32",
            machine="amd64",
            fetch_json=fake_fetch_json,
            fetch_bytes=lambda _url: tarball_bytes + b"corrupt",
        )


def test_uninstaller_only_removes_managed_opencode_never_user_external_opencode(
    tmp_path: Path,
) -> None:
    """Uninstaller MUST only delete ~/.gemini/runtime/antigravity-delegation-mcp/opencode/,
    never a user-installed external OpenCode binary or shared ~/.config/opencode."""
    import scripts.uninstall as uninstall

    external_dir = tmp_path / "user-opencode"
    external_dir.mkdir(parents=True)
    external_bin = external_dir / "opencode.exe"
    external_bin.write_bytes(b"external-user-binary")

    shared_profile = tmp_path / ".config" / "opencode"
    shared_profile.mkdir(parents=True)
    (shared_profile / "opencode.json").write_text('{"providers": {}}', encoding="utf-8")

    managed_dir = tmp_path / ".gemini" / "runtime" / "antigravity-delegation-mcp" / "opencode"
    managed_bin_dir = managed_dir / "bin"
    managed_bin_dir.mkdir(parents=True)
    (managed_bin_dir / "opencode.exe").write_bytes(b"managed-binary")

    settings_file = tmp_path / ".gemini" / "config" / "antigravity-delegation-mcp-settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(
        json.dumps({"opencode_location": {"path": str(external_bin), "managed": False}}),
        encoding="utf-8",
    )

    msg = uninstall.uninstall_managed_opencode(managed_dir)
    assert "Removed" in msg
    assert not managed_dir.exists()
    # External user-installed OpenCode and shared profile MUST survive untouched
    assert external_bin.is_file()
    assert (shared_profile / "opencode.json").is_file()

    # Refusal guard: passing a path outside the managed opencode dir must never delete external binary
    with pytest.raises(uninstall.UninstallError):
        uninstall.uninstall_managed_opencode(external_dir)
    assert external_bin.is_file()


# ---------------------------------------------------------------------------
# 3. Customizable Default Model & Top-3 Fallback Alternatives
# ---------------------------------------------------------------------------


def test_model_settings_defaults_persistence_clamping_and_hot_reload(tmp_path: Path) -> None:
    from agy_opencode_mcp.settings import (
        DEFAULT_FALLBACK_MODELS,
        DEFAULT_MODEL_REF,
        FallbackModelOption,
        ModelRef,
        load_settings,
        reset_model_settings,
        update_model_settings,
    )

    settings_file = tmp_path / "antigravity-delegation-mcp-settings.json"
    initial = load_settings(settings_file)
    assert initial.default_model == DEFAULT_MODEL_REF
    assert len(initial.fallback_models) == 3
    assert initial.fallback_models == DEFAULT_FALLBACK_MODELS

    updated = update_model_settings(
        settings_file,
        default_model=ModelRef(provider="deepseek", id="deepseek-chat"),
        fallback_models=[
            FallbackModelOption(provider="openai", id="gpt-4.1"),
            FallbackModelOption(provider="openai", id="gpt-4.1"),  # duplicate must dedupe
            FallbackModelOption(provider="anthropic", id="claude-sonnet-4"),
            FallbackModelOption(provider="opencode", id="muse-ember-1.1-free"),
            FallbackModelOption(provider="google", id="gemini-2.5-pro"),  # 4th unique must clamp to 3
        ],
    )
    assert updated.default_model == ModelRef(provider="deepseek", id="deepseek-chat")
    assert len(updated.fallback_models) == 3
    assert [f"{m.provider}/{m.id}" for m in updated.fallback_models] == [
        "openai/gpt-4.1",
        "anthropic/claude-sonnet-4",
        "opencode/muse-ember-1.1-free",
    ]

    reloaded = load_settings(settings_file)
    assert reloaded.default_model == updated.default_model
    assert reloaded.fallback_models == updated.fallback_models

    # Corrupt file must safely fall back to defaults without raising
    settings_file.write_text("{not valid json", encoding="utf-8")
    safe = load_settings(settings_file)
    assert safe.default_model == DEFAULT_MODEL_REF
    assert len(safe.fallback_models) == 3

    reset = reset_model_settings(settings_file)
    assert reset.default_model == DEFAULT_MODEL_REF


def test_fallback_hint_reflects_configured_top3_alternatives() -> None:
    from agy_opencode_mcp.contract.models import ModelSpec
    from agy_opencode_mcp.settings import FallbackModelOption
    from agy_opencode_mcp.tools.delegation.results import format_model_fallback_hint

    hint = format_model_fallback_hint(
        "HTTP 429 rate limit exceeded",
        ModelSpec(provider="deepseek", id="deepseek-chat"),
        fallback_models=(
            FallbackModelOption(provider="openai", id="gpt-4.1", label="GPT-4.1"),
            FallbackModelOption(provider="anthropic", id="claude-sonnet-4"),
            FallbackModelOption(provider="opencode", id="muse-ember-1.1-free"),
        ),
    )
    assert "GPT-4.1" in hint
    assert "anthropic/claude-sonnet-4" in hint
    assert "opencode/muse-ember-1.1-free" in hint


# ---------------------------------------------------------------------------
# 4. Direct API Localhost Portal (Local-Only, CSRF, Masked Form, Redaction)
# ---------------------------------------------------------------------------


def test_direct_api_portal_binds_loopback_enforces_csrf_and_never_leaks_key() -> None:
    from agy_opencode_mcp.harness.adapter import ProviderConnectResult
    from agy_opencode_mcp.harness.portal import DirectApiPortalServer

    received: dict[str, Any] = {}
    secret_key = "sk-super-secret-direct-api-key-9999"

    def on_connect_builtin(provider_id: str, api_key: str, label: str | None) -> ProviderConnectResult:
        received["provider_id"] = provider_id
        received["api_key"] = api_key
        received["label"] = label
        return ProviderConnectResult(
            ok=True,
            provider_id=provider_id,
            provider_name="DeepSeek",
            added_models=({"provider": provider_id, "id": "deepseek-chat", "name": "DeepSeek Chat"},),
            recommended_default={"provider": provider_id, "id": "deepseek-chat"},
            ask_set_default=True,
            message="Connected DeepSeek successfully.",
        )

    portal = DirectApiPortalServer(
        providers=(),
        on_connect_builtin=on_connect_builtin,
        on_configure_custom=lambda _spec: ProviderConnectResult(ok=False, provider_id="custom", error="unused"),
    )
    portal.start()
    try:
        assert portal.host == "127.0.0.1"
        assert portal.url.startswith("http://127.0.0.1:")

        # GET without valid token -> 403
        bad_url = f"http://127.0.0.1:{portal.port}/setup?token=wrong"
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_url, timeout=5)
        assert exc_info.value.code == 403

        # GET with valid token -> 200 HTML containing masked password input
        with urllib.request.urlopen(portal.url, timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert 'type="password"' in html
            assert "127.0.0.1" in html or "local" in html.lower()

        # POST with valid token submits key directly to callback without leaking key in result
        payload = json.dumps(
            {
                "mode": "builtin",
                "provider_id": "deepseek",
                "api_key": secret_key,
                "label": "My DeepSeek",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{portal.port}/api/submit?token={portal.token}",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert body["ok"] is True
            assert body["ask_set_default"] is True
            assert secret_key not in json.dumps(body)

        result = portal.wait(timeout_s=2.0)
        assert result is not None
        assert result.ok is True
        assert result.ask_set_default is True
        assert received["api_key"] == secret_key
        assert secret_key not in json.dumps(result.to_dict())
    finally:
        portal.stop()
