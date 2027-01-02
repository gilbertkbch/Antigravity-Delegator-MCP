"""Executable specification tests (Law 8) for the release & OpenCode patcher.

These tests lock the behavioral invariants from `.docs/PATCHER_SPEC.md`:
1. Canonical GitHub repository identity (`gilbertkbch/Antigravity-Delegator-MCP`).
2. Mandatory version-comparison edge cases (empty/unreadable installed -> update;
   empty/unreadable/unavailable release -> do nothing).
3. Deep `ApprovalInteractor` seam decoupling (multiple interaction methods drive
   the exact same `PatcherService` core; cancel = zero mutations; partial selection;
   error isolation; dry-run).
4. Core module import isolation (core never imports `tkinter` or `mcp`).
5. Standardized `antigravity-delegation-mcp` folder names + uninstaller legacy
   backward-compatibility preservation with explanatory code comments.
"""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
import subprocess
import tomllib

import pytest

from agy_opencode_mcp import state
from agy_opencode_mcp.patcher.interfaces import (
    ALL_COMPONENTS,
    ApprovalDecision,
    ComponentId,
    ComponentPatchResult,
    ComponentVersionStatus,
    DEFAULT_MCP_GITHUB_REPO,
    DEFAULT_MCP_GITHUB_URL,
    DEFAULT_SUPPORTED_OPENCODE_VERSION,
    PatchProgressObserver,
    UpdatePlan,
    get_supported_opencode_version,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 1. Canonical GitHub repository & version edge-case contract
# ---------------------------------------------------------------------------


def test_canonical_github_repo_constants() -> None:
    assert DEFAULT_MCP_GITHUB_REPO == "gilbertkbch/Antigravity-Delegator-MCP"
    assert DEFAULT_MCP_GITHUB_URL == "https://github.com/gilbertkbch/Antigravity-Delegator-MCP"


def test_supported_opencode_version_single_source_of_truth_parity() -> None:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        pyproject = tomllib.load(handle)
    configured = pyproject["tool"]["agy_opencode_mcp"]["supported_opencode_version"]
    assert configured == "2.7.0"
    assert DEFAULT_SUPPORTED_OPENCODE_VERSION == configured
    assert get_supported_opencode_version(ROOT) == configured

    readme_text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"v{configured}" in readme_text

    setup = _load_script("agy_setup_supported_ver_spec", "scripts/setup.py")
    assert setup.get_supported_opencode_version() == configured


@pytest.mark.parametrize(
    ("detected", "supported", "expected"),
    [
        # Strict IFF: detected is valid AND strictly lower than supported -> True
        ("2.6.6", "2.6.7", True),
        ("v2.5.0", "2.6.7", True),
        ("2.6.7-beta.1", "2.6.7", True),
        ("1.0.0", "v2.6.7", True),
        # Equal or higher -> False (do nothing)
        ("2.6.7", "2.6.7", False),
        ("v2.6.7", "2.6.7", False),
        ("2.6.8", "2.6.7", False),
        ("2.7.0", "2.6.7", False),
        ("3.0.0", "2.6.7", False),
        # Missing, empty, or unreadable detected version -> False (do nothing)
        (None, "2.6.7", False),
        ("", "2.6.7", False),
        ("   ", "2.6.7", False),
        ("unreadable", "2.6.7", False),
        # Missing, empty, or unreadable supported version -> False (do nothing)
        ("2.6.0", None, False),
        ("2.6.0", "", False),
        ("2.6.0", "   ", False),
        ("2.6.0", "not-a-version", False),
        (None, None, False),
    ],
)
def test_should_update_to_supported_version_strict_iff(
    detected: str | None,
    supported: str | None,
    expected: bool,
) -> None:
    from agy_opencode_mcp.patcher.versions import should_update_to_supported_version

    assert should_update_to_supported_version(detected, supported) is expected


def test_opencode_checker_uses_supported_version_without_http_and_reports_detection_error() -> None:
    from agy_opencode_mcp.patcher.checkers import OpenCodeReleaseChecker

    class _ForbidHttpClient:
        def get(self, *args, **kwargs):
            raise AssertionError("OpenCodeReleaseChecker must not query npm registry over HTTP")

    def _runner_returning(stdout: str, returncode: int = 0):
        def _run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

        return _run

    # Older than supported -> update_available=True
    older = OpenCodeReleaseChecker(
        opencode_bin="opencode",
        supported_version="2.6.7",
        client=_ForbidHttpClient(),
        subprocess_runner=_runner_returning("opencode v2.6.0\n"),
    ).check()
    assert older.installed_version == "2.6.0"
    assert older.latest_version == "2.6.7"
    assert older.source == "supported_version"
    assert older.update_available is True
    assert older.error is None

    # Equal to supported -> do nothing
    equal = OpenCodeReleaseChecker(
        opencode_bin="opencode",
        supported_version="2.6.7",
        client=_ForbidHttpClient(),
        subprocess_runner=_runner_returning("opencode v2.6.7\n"),
    ).check()
    assert equal.installed_version == "2.6.7"
    assert equal.latest_version == "2.6.7"
    assert equal.update_available is False
    assert equal.error is None

    # Newer than supported -> do nothing
    newer = OpenCodeReleaseChecker(
        opencode_bin="opencode",
        supported_version="2.6.7",
        client=_ForbidHttpClient(),
        subprocess_runner=_runner_returning("opencode v2.8.0\n"),
    ).check()
    assert newer.installed_version == "2.8.0"
    assert newer.latest_version == "2.6.7"
    assert newer.update_available is False
    assert newer.error is None

    # Detection failure / unreadable output -> do nothing + clear reinstall error
    unreadable = OpenCodeReleaseChecker(
        opencode_bin="opencode",
        supported_version="2.6.7",
        client=_ForbidHttpClient(),
        subprocess_runner=_runner_returning("garbage output\n"),
    ).check()
    assert unreadable.installed_version is None
    assert unreadable.latest_version == "2.6.7"
    assert unreadable.update_available is False
    assert unreadable.error is not None
    assert "reinstall" in unreadable.error.lower()


def test_opencode_updater_uses_only_opencode_upgrade_without_npm_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agy_opencode_mcp.patcher import updaters as updaters_mod
    from agy_opencode_mcp.patcher.updaters import OpenCodeUpdater

    commands: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        commands.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="upgrade failed")

    monkeypatch.setattr(updaters_mod, "_run_command", fake_run)

    updater = OpenCodeUpdater(opencode_bin="opencode", drain_callback=lambda: None, runtime_dirs=())
    status = ComponentVersionStatus(
        component="opencode",
        installed_version="2.6.0",
        latest_version="2.6.7",
        update_available=True,
        source="supported_version",
    )
    result = updater.apply(status)

    assert result.status == "failed"
    assert commands == [["opencode", "upgrade", "2.6.7"]]


def test_setup_prompts_permission_with_dynamic_supported_version_before_upgrading(
    tmp_path: Path,
) -> None:
    setup = _load_script("agy_setup_opencode_prompt_spec", "scripts/setup.py")
    prompts: list[str] = []
    ran: list[list[str]] = []

    def fake_prompt(message: str) -> bool:
        prompts.append(message)
        return False

    def fake_run(cmd, **kwargs):
        ran.append(list(cmd))
        if len(cmd) >= 2 and cmd[1] == "--version":
            return subprocess.CompletedProcess(cmd, 0, stdout="opencode v2.5.0\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    msg = setup.ensure_opencode(
        supported_version="2.6.7",
        install_prerequisites=False,
        yes=False,
        dry_run=False,
        opencode_bin="opencode",
        prompt_fn=fake_prompt,
        run_fn=fake_run,
        settings_file=tmp_path / "antigravity-delegation-mcp-settings.json",
    )
    assert prompts, "setup must ask user permission before upgrading OpenCode"
    assert "unsupported" in prompts[0].lower()
    assert "v2.6.7" in prompts[0]
    # Declining permission must not run `opencode upgrade`
    assert all("upgrade" not in cmd for cmd in ran)
    assert "2.6.7" in msg


@pytest.mark.parametrize(
    ("installed", "latest", "expected"),
    [
        # Standard semver comparisons
        ("0.4.0", "0.5.0", True),
        ("v0.4.0", "v0.4.1", True),
        ("2.6.7", "2.7.0", True),
        ("0.5.0-beta.1", "0.5.0", True),
        ("0.4.0", "0.4.0", False),
        ("v0.4.0", "0.4.0", False),
        ("0.5.0", "0.4.0", False),
        ("0.5.0", "0.5.0-rc.1", False),
        # Mandatory edge case: installed version empty or unreadable + valid release -> DO UPDATE
        (None, "0.5.0", True),
        ("", "0.5.0", True),
        ("   ", "v2.6.7", True),
        ("unknown", "0.5.0", True),
        ("not-a-semver", "2.6.7", True),
        ("dev-local-???", "v0.4.1", True),
        # Mandatory edge case: available release empty, unavailable, or unreadable -> DO NOTHING
        ("0.4.0", None, False),
        ("0.4.0", "", False),
        ("0.4.0", "   ", False),
        ("0.4.0", "not-a-version", False),
        (None, None, False),
        ("", "", False),
        ("unreadable", None, False),
        ("unreadable", "", False),
        ("unreadable", "also-unreadable", False),
    ],
)
def test_should_update_version_edge_cases(
    installed: str | None,
    latest: str | None,
    expected: bool,
) -> None:
    from agy_opencode_mcp.patcher.versions import should_update_version

    assert should_update_version(installed, latest) is expected


# ---------------------------------------------------------------------------
# 2. Deep ApprovalInteractor seam decoupling & PatcherService orchestration
# ---------------------------------------------------------------------------


class _FakeChecker:
    def __init__(self, status: ComponentVersionStatus) -> None:
        self._status = status

    @property
    def component(self) -> ComponentId:
        return self._status.component

    def check(self) -> ComponentVersionStatus:
        return self._status


class _RecordingUpdater:
    def __init__(
        self,
        component: ComponentId,
        *,
        fail_with: str | None = None,
        restart_required: bool = False,
    ) -> None:
        self._component = component
        self._fail_with = fail_with
        self._restart_required = restart_required
        self.calls: list[tuple[ComponentVersionStatus, bool]] = []

    @property
    def component(self) -> ComponentId:
        return self._component

    def apply(
        self,
        status: ComponentVersionStatus,
        *,
        dry_run: bool = False,
        observer: PatchProgressObserver | None = None,
    ) -> ComponentPatchResult:
        self.calls.append((status, dry_run))
        if observer is not None:
            observer.on_event(self._component, "apply", f"dry_run={dry_run}")
        if dry_run:
            return ComponentPatchResult(
                component=self._component,
                previous_version=status.installed_version,
                target_version=status.latest_version,
                new_version=status.installed_version,
                status="dry_run",
                steps=("preview",),
                restart_required=False,
            )
        if self._fail_with is not None:
            return ComponentPatchResult(
                component=self._component,
                previous_version=status.installed_version,
                target_version=status.latest_version,
                new_version=status.installed_version,
                status="failed",
                steps=("attempted",),
                restart_required=False,
                error=self._fail_with,
            )
        return ComponentPatchResult(
            component=self._component,
            previous_version=status.installed_version,
            target_version=status.latest_version,
            new_version=status.latest_version,
            status="updated",
            steps=("updated",),
            restart_required=self._restart_required,
        )


def _sample_statuses(
    *, mcp_update: bool = True, opencode_update: bool = True
) -> tuple[ComponentVersionStatus, ComponentVersionStatus]:
    mcp = ComponentVersionStatus(
        component="mcp",
        installed_version="0.4.0",
        latest_version="0.5.0" if mcp_update else "0.4.0",
        update_available=mcp_update,
        source="github_release",
        release_url=f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0" if mcp_update else None,
    )
    opencode = ComponentVersionStatus(
        component="opencode",
        installed_version="2.6.7",
        latest_version="2.7.0" if opencode_update else "2.6.7",
        update_available=opencode_update,
        source="npm_registry",
    )
    return mcp, opencode


def test_declined_approval_performs_zero_mutations() -> None:
    from agy_opencode_mcp.patcher.service import PatcherService

    mcp_status, oc_status = _sample_statuses(mcp_update=True, opencode_update=True)
    mcp_updater = _RecordingUpdater("mcp", restart_required=True)
    oc_updater = _RecordingUpdater("opencode")

    class _DecliningWindow:
        def __init__(self) -> None:
            self.seen_plans: list[UpdatePlan] = []

        def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            self.seen_plans.append(plan)
            return ApprovalDecision(approved=False, selected_components=(), reason="cancelled", source="fake_window")

    interactor = _DecliningWindow()
    service = PatcherService(
        checkers={"mcp": _FakeChecker(mcp_status), "opencode": _FakeChecker(oc_status)},
        updaters={"mcp": mcp_updater, "opencode": oc_updater},
    )

    result = service.run(interactor)

    assert len(interactor.seen_plans) == 1
    assert result.overall_status == "declined"
    assert mcp_updater.calls == []
    assert oc_updater.calls == []
    assert all(item.status == "skipped" for item in result.results)


def test_up_to_date_skips_prompt_by_default_and_prompts_when_forced() -> None:
    from agy_opencode_mcp.patcher.service import PatcherService

    mcp_status, oc_status = _sample_statuses(mcp_update=False, opencode_update=False)
    mcp_updater = _RecordingUpdater("mcp")
    oc_updater = _RecordingUpdater("opencode")
    prompt_count = 0

    class _CountingInteractor:
        def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            nonlocal prompt_count
            prompt_count += 1
            return ApprovalDecision(approved=True, selected_components=plan.updatable_components, source="counting")

    service = PatcherService(
        checkers={"mcp": _FakeChecker(mcp_status), "opencode": _FakeChecker(oc_status)},
        updaters={"mcp": mcp_updater, "opencode": oc_updater},
    )

    result = service.run(_CountingInteractor())
    assert result.overall_status == "up_to_date"
    assert prompt_count == 0
    assert mcp_updater.calls == []
    assert oc_updater.calls == []

    forced = service.run(_CountingInteractor(), force_prompt=True)
    assert prompt_count == 1
    assert forced.overall_status == "up_to_date"
    assert mcp_updater.calls == []


def test_partial_selection_updates_only_approved_component() -> None:
    from agy_opencode_mcp.patcher.service import PatcherService

    mcp_status, oc_status = _sample_statuses(mcp_update=True, opencode_update=True)
    mcp_updater = _RecordingUpdater("mcp", restart_required=True)
    oc_updater = _RecordingUpdater("opencode")

    class _SelectOpenCodeOnly:
        def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            return ApprovalDecision(approved=True, selected_components=("opencode",), source="custom_ui")

    service = PatcherService(
        checkers={"mcp": _FakeChecker(mcp_status), "opencode": _FakeChecker(oc_status)},
        updaters={"mcp": mcp_updater, "opencode": oc_updater},
    )

    result = service.run(_SelectOpenCodeOnly())
    assert result.overall_status == "updated"
    assert len(mcp_updater.calls) == 0
    assert len(oc_updater.calls) == 1
    by_comp = {r.component: r for r in result.results}
    assert by_comp["mcp"].status == "skipped"
    assert by_comp["opencode"].status == "updated"
    assert by_comp["opencode"].new_version == "2.7.0"


def test_error_isolation_continues_remaining_components_and_reports_partial_failure() -> None:
    from agy_opencode_mcp.patcher.service import PatcherService

    mcp_status, oc_status = _sample_statuses(mcp_update=True, opencode_update=True)
    mcp_updater = _RecordingUpdater("mcp", fail_with="dirty working tree")
    oc_updater = _RecordingUpdater("opencode")

    class _ApproveAll:
        def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            return ApprovalDecision(approved=True, selected_components=plan.updatable_components, source="auto")

    service = PatcherService(
        checkers={"mcp": _FakeChecker(mcp_status), "opencode": _FakeChecker(oc_status)},
        updaters={"mcp": mcp_updater, "opencode": oc_updater},
    )

    result = service.run(_ApproveAll())
    assert result.overall_status == "partial_failure"
    assert len(mcp_updater.calls) == 1
    assert len(oc_updater.calls) == 1
    by_comp = {r.component: r for r in result.results}
    assert by_comp["mcp"].status == "failed"
    assert by_comp["mcp"].error == "dirty working tree"
    assert by_comp["opencode"].status == "updated"


async def test_async_and_sync_interactors_drive_same_patcher_service() -> None:
    from agy_opencode_mcp.patcher.service import PatcherService

    mcp_status, oc_status = _sample_statuses(mcp_update=True, opencode_update=True)
    mcp_updater = _RecordingUpdater("mcp", restart_required=True)
    oc_updater = _RecordingUpdater("opencode")

    class _AsyncMcpInteractor:
        async def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            return ApprovalDecision(
                approved=True,
                selected_components=plan.updatable_components,
                source="mcp_elicitation",
            )

    service = PatcherService(
        checkers={"mcp": _FakeChecker(mcp_status), "opencode": _FakeChecker(oc_status)},
        updaters={"mcp": mcp_updater, "opencode": oc_updater},
    )

    events: list[tuple[str, str, str]] = []

    class _Observer:
        def on_event(self, component: str, stage: str, message: str) -> None:
            events.append((component, stage, message))

    dry = await service.arun(_AsyncMcpInteractor(), dry_run=True, observer=_Observer())
    assert dry.overall_status == "dry_run"
    assert all(is_dry for _, is_dry in mcp_updater.calls + oc_updater.calls)
    assert events

    live = await service.arun(_AsyncMcpInteractor(), dry_run=False)
    assert live.overall_status == "updated"
    assert live.restart_required is True
    assert live.decision.source == "mcp_elicitation"


# ---------------------------------------------------------------------------
# 3. Core import-isolation invariant (Law 5)
# ---------------------------------------------------------------------------


def test_patcher_core_modules_do_not_import_ui_or_mcp_frameworks() -> None:
    core_dir = ROOT / "src" / "agy_opencode_mcp" / "patcher"
    core_files = [
        core_dir / "interfaces.py",
        core_dir / "versions.py",
        core_dir / "checkers.py",
        core_dir / "updaters.py",
        core_dir / "service.py",
    ]
    forbidden_roots = {"tkinter", "mcp"}
    for path in core_files:
        assert path.is_file(), f"Expected core patcher module to exist: {path}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_roots, (
                        f"{path.name} must not import {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden_roots, (
                    f"{path.name} must not import from {node.module}"
                )


# ---------------------------------------------------------------------------
# 4. Folder standardization & uninstaller backward-compatibility contract
# ---------------------------------------------------------------------------


def test_folder_names_standardized_to_antigravity_delegation_mcp() -> None:
    setup = _load_script("agy_setup_spec", "scripts/setup.py")
    uninstall = _load_script("agy_uninstall_spec", "scripts/uninstall.py")

    assert setup.SERVER_NAME == "antigravity-delegation-mcp"
    assert setup.PLUGIN_NAME == "antigravity-delegation-mcp"
    assert setup.SKILL_NAME == "antigravity-delegation-mcp"
    assert uninstall.SERVER_NAME == "antigravity-delegation-mcp"
    assert uninstall.PLUGIN_NAME == "antigravity-delegation-mcp"
    assert uninstall.SKILL_NAME == "antigravity-delegation-mcp"
    assert state.DEFAULT_RUNTIME_DIRNAME == "antigravity-delegation-mcp"
    assets_root = ROOT / "src" / "agy_opencode_mcp" / "assets"
    assert (assets_root / "plugins" / "antigravity-delegation-mcp" / "plugin.json").is_file()
    assert (assets_root / "skills" / "antigravity-delegation-mcp" / "SKILL.md").is_file()
    assert not (ROOT / "plugins").exists()
    assert not (ROOT / "skills").exists()


def test_uninstaller_preserves_and_comments_legacy_previous_version_cleanup(tmp_path: Path) -> None:
    uninstall = _load_script("agy_uninstall_legacy_spec", "scripts/uninstall.py")
    uninstall_source = (ROOT / "scripts" / "uninstall.py").read_text(encoding="utf-8")

    # Must document legacy preservation in code comments
    assert "agy-opencode-delegation" in uninstall_source
    assert "opencode-delegation" in uninstall_source
    assert "previous" in uninstall_source.lower() or "legacy" in uninstall_source.lower()

    # Must clean BOTH current and previous-version installations while preserving unrelated entries
    fake_home = tmp_path / "home"
    config_path = fake_home / ".gemini" / "config" / "mcp_config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "unrelated-server": {"command": "keep-me"},
                    "antigravity-delegation-mcp": {"command": "new-mcp"},
                    "agy-opencode-delegation": {"command": "old-mcp"},
                }
            }
        ),
        encoding="utf-8",
    )

    new_plugin = fake_home / ".gemini" / "config" / "plugins" / "antigravity-delegation-mcp"
    old_plugin = fake_home / ".gemini" / "config" / "plugins" / "opencode-delegation"
    new_skill = fake_home / ".gemini" / "config" / "skills" / "antigravity-delegation-mcp"
    old_skill = fake_home / ".gemini" / "config" / "skills" / "opencode-delegation"
    new_cache = fake_home / ".gemini" / "antigravity" / "mcp" / "antigravity-delegation-mcp"
    old_cache = fake_home / ".gemini" / "antigravity" / "mcp" / "agy-opencode-delegation"
    new_run = fake_home / ".gemini" / "run" / "antigravity-delegation-mcp"
    old_run = fake_home / ".gemini" / "run" / "agy-opencode"
    for directory in (
        new_plugin,
        old_plugin,
        new_skill,
        old_skill,
        new_cache,
        old_cache,
        new_run,
        old_run,
    ):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "marker.txt").write_text("x", encoding="utf-8")

    # Run uninstall.main with HOME pointed to fake_home
    orig_home = Path.home
    try:
        Path.home = classmethod(lambda cls: fake_home)  # type: ignore[method-assign]
        rc = uninstall.main([])
    finally:
        Path.home = orig_home  # type: ignore[method-assign]

    assert rc == 0
    remaining_cfg = json.loads(config_path.read_text(encoding="utf-8"))
    assert "unrelated-server" in remaining_cfg["mcpServers"]
    assert "antigravity-delegation-mcp" not in remaining_cfg["mcpServers"]
    assert "agy-opencode-delegation" not in remaining_cfg["mcpServers"]
    for directory in (
        new_plugin,
        old_plugin,
        new_skill,
        old_skill,
        new_cache,
        old_cache,
        new_run,
        old_run,
    ):
        assert not directory.exists(), f"Expected uninstaller to remove {directory}"
