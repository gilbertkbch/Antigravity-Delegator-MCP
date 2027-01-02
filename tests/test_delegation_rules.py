"""Tests for global delegation rules, interactive form, MCP tool, and skill."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agy_opencode_mcp import __version__
from agy_opencode_mcp.config import ServerConfig
from agy_opencode_mcp.delegation_rules import (
    DEFAULT_POLICY_FILENAME,
    EMPTY_DELEGATE_PLACEHOLDER,
    EMPTY_DO_NOT_DELEGATE_PLACEHOLDER,
    MCP_NAME,
    build_delegation_rules_elicitation,
    delete_delegation_policy,
    elicit_delegation_rules_mcp,
    parse_delegation_policy,
    read_delegation_rules,
    render_delegation_policy,
    run_delegation_rules_form,
    write_delegation_policy,
)
from agy_opencode_mcp.server import create_server

ROOT = Path(__file__).resolve().parents[1]


def _init_repo(repo: Path) -> None:
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)


def test_render_and_parse_policy_includes_mcp_and_version_metadata() -> None:
    rendered = render_delegation_policy(
        what_to_delegate="Unit tests and refactors",
        what_not_to_delegate="Auth middleware and SQL migrations",
        updated_at="2026-12-31T01:30:00Z",
    )

    assert f"mcp: {MCP_NAME}" in rendered
    assert f"mcp_version: {__version__}" in rendered
    assert f"managed_by: {MCP_NAME}" in rendered
    assert f"<!-- managed-by: {MCP_NAME} version: {__version__} -->" in rendered

    metadata, delegate, not_delegate = parse_delegation_policy(rendered)
    assert metadata["mcp"] == MCP_NAME
    assert metadata["mcp_version"] == __version__
    assert metadata["managed_by"] == MCP_NAME
    assert metadata["updated_at"] == "2026-12-31T01:30:00Z"
    assert delegate == "Unit tests and refactors"
    assert not_delegate == "Auth middleware and SQL migrations"


@pytest.mark.parametrize(
    ("delegate_in", "not_delegate_in"),
    [
        ("Delegate tests", ""),
        ("", "Do not delegate security code"),
        ("", ""),
    ],
)
def test_write_and_read_policy_handles_empty_fields(
    tmp_path: Path, delegate_in: str, not_delegate_in: str
) -> None:
    policy_path = tmp_path / "rules" / DEFAULT_POLICY_FILENAME
    plugin_rules = (
        ROOT
        / "src"
        / "agy_opencode_mcp"
        / "assets"
        / "plugins"
        / MCP_NAME
        / "rules"
        / "AGENTS.md"
    )

    snap = write_delegation_policy(
        what_to_delegate=delegate_in,
        what_not_to_delegate=not_delegate_in,
        policy_file=policy_path,
        plugin_rules_file=plugin_rules,
    )

    assert snap.policy_exists is True
    assert snap.policy_file == policy_path
    assert snap.policy_metadata["mcp"] == MCP_NAME
    assert snap.policy_metadata["mcp_version"] == __version__
    assert snap.what_to_delegate == delegate_in
    assert snap.what_not_to_delegate == not_delegate_in
    assert "When to Delegate" in plugin_rules.read_text(encoding="utf-8")
    assert snap.default_rules_summary != ""

    if not delegate_in:
        assert EMPTY_DELEGATE_PLACEHOLDER in snap.policy_content
    if not not_delegate_in:
        assert EMPTY_DO_NOT_DELEGATE_PLACEHOLDER in snap.policy_content

    removed, after_delete = delete_delegation_policy(
        policy_file=policy_path, plugin_rules_file=plugin_rules
    )
    assert removed is True
    assert after_delete.policy_exists is False
    assert after_delete.policy_content == ""


def test_elicitation_schema_has_no_suggestions_or_required_fields() -> None:
    message, schema = build_delegation_rules_elicitation()
    assert "leave" in message.lower()
    assert "required" not in schema
    props = schema["properties"]
    assert list(props.keys()) == ["what_to_delegate", "what_not_to_delegate"]
    for prop in props.values():
        assert prop["type"] == "string"
        assert "default" not in prop
        assert "enum" not in prop
        assert "oneOf" not in prop
        assert "examples" not in prop


@pytest.mark.asyncio
async def test_elicit_delegation_rules_mcp_accept_decline_cancel() -> None:
    class FakeCtx:
        def __init__(self, result: Any) -> None:
            self._result = result
            self.calls: list[dict[str, Any]] = []

        async def elicit_form(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            return self._result

    ctx_accept = FakeCtx(
        SimpleNamespace(
            action="accept",
            content={
                "what_to_delegate": "Boilerplate and tests",
                "what_not_to_delegate": "",
            },
        )
    )
    status, delegate, not_delegate = await elicit_delegation_rules_mcp(ctx_accept)
    assert status == "submitted"
    assert delegate == "Boilerplate and tests"
    assert not_delegate == ""
    assert len(ctx_accept.calls) == 1

    ctx_decline = FakeCtx(SimpleNamespace(action="decline", content=None))
    status_d, _, _ = await elicit_delegation_rules_mcp(ctx_decline)
    assert status_d == "declined"

    ctx_cancel = FakeCtx(SimpleNamespace(action="cancel", content=None))
    status_c, _, _ = await elicit_delegation_rules_mcp(ctx_cancel)
    assert status_c == "cancelled"


@pytest.mark.asyncio
async def test_run_delegation_rules_form_falls_back_to_tk_and_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agy_opencode_mcp.delegation_rules.open_tk_delegation_rules_form",
        lambda: ("submitted", "Docs and tests", "Auth"),
    )
    status, source, delegate, not_delegate = await run_delegation_rules_form(
        ctx=None, ui="auto"
    )
    assert (status, source, delegate, not_delegate) == (
        "submitted",
        "tk_window",
        "Docs and tests",
        "Auth",
    )

    status_none, source_none, d2, nd2 = await run_delegation_rules_form(
        ctx=None, ui="none"
    )
    assert (status_none, source_none, d2, nd2) == ("unavailable", None, "", "")


@pytest.mark.asyncio
async def test_mcp_tool_opencode_delegation_rules_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    policy_path = tmp_path / "global_config" / "rules" / DEFAULT_POLICY_FILENAME
    monkeypatch.setenv("DELEGATION_POLICY_FILE", str(policy_path))
    monkeypatch.setenv(
        "DELEGATION_STATE_FILE", str(tmp_path / "state" / "agy-opencode-state.json")
    )

    server = create_server(ServerConfig.from_env(tmp_path))

    # 1. Initial get (absent)
    res_get = await server.call_tool("opencode_delegation_rules", {"action": "get"})
    assert res_get.is_error is False  # type: ignore[union-attr]
    data_get = json.loads(res_get.content[0].text)  # type: ignore[union-attr]
    assert data_get["policy_exists"] is False
    assert data_get["policy_file"] == str(policy_path)
    assert data_get["default_rules_summary"] != ""
    assert data_get["mcp"] == MCP_NAME
    assert data_get["mcp_version"] == __version__

    # 2. Set custom rules
    res_set = await server.call_tool(
        "opencode_delegation_rules",
        {
            "action": "set",
            "what_to_delegate": "Test suites",
            "what_not_to_delegate": "Production secrets",
        },
    )
    assert res_set.is_error is False  # type: ignore[union-attr]
    data_set = json.loads(res_set.content[0].text)  # type: ignore[union-attr]
    assert data_set["policy_exists"] is True
    assert data_set["what_to_delegate"] == "Test suites"
    assert data_set["what_not_to_delegate"] == "Production secrets"
    assert data_set["policy_metadata"]["mcp"] == MCP_NAME
    assert data_set["policy_metadata"]["mcp_version"] == __version__
    assert f"mcp_version: {__version__}" in data_set["policy_content"]
    assert policy_path.is_file()

    # 3. Form with mocked Tk submit updates file
    monkeypatch.setattr(
        "agy_opencode_mcp.delegation_rules.open_tk_delegation_rules_form",
        lambda: ("submitted", "Refactors", ""),
    )
    res_form = await server.call_tool(
        "opencode_delegation_rules", {"action": "form", "ui": "window"}
    )
    assert res_form.is_error is False  # type: ignore[union-attr]
    data_form = json.loads(res_form.content[0].text)  # type: ignore[union-attr]
    assert data_form["form_status"] == "submitted"
    assert data_form["form_source"] == "tk_window"
    assert data_form["what_to_delegate"] == "Refactors"
    assert data_form["what_not_to_delegate"] == ""

    # 4. Form with ui="none" returns unavailable without modifying policy
    res_unavail = await server.call_tool(
        "opencode_delegation_rules", {"action": "form", "ui": "none"}
    )
    assert res_unavail.is_error is False  # type: ignore[union-attr]
    data_unavail = json.loads(res_unavail.content[0].text)  # type: ignore[union-attr]
    assert data_unavail["form_status"] == "unavailable"
    assert data_unavail["what_to_delegate"] == "Refactors"

    # 5. Reset removes file
    res_reset = await server.call_tool("opencode_delegation_rules", {"action": "reset"})
    assert res_reset.is_error is False  # type: ignore[union-attr]
    data_reset = json.loads(res_reset.content[0].text)  # type: ignore[union-attr]
    assert data_reset["policy_exists"] is False
    assert not policy_path.exists()


def test_plugin_skill_opencode_delegation_rules_exists_and_follows_contract() -> None:
    skill_path = (
        ROOT
        / "src"
        / "agy_opencode_mcp"
        / "assets"
        / "plugins"
        / MCP_NAME
        / "skills"
        / "opencode-delegation-rules"
        / "SKILL.md"
    )
    assert skill_path.is_file()
    content = skill_path.read_text(encoding="utf-8")
    assert "name: opencode-delegation-rules" in content
    assert "antigravity-delegation-policy.md" in content
    assert "opencode_delegation_rules" in content
    assert "What to delegate" in content
    assert "What not to delegate" in content
    assert "no suggestions" in content.lower()
