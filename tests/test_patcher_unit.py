"""Unit tests for the AGY / OpenCode patcher core and interaction adapters."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agy_opencode_mcp import state
from agy_opencode_mcp.patcher import checkers, updaters
from agy_opencode_mcp.patcher.checkers import McpReleaseChecker, OpenCodeReleaseChecker
from agy_opencode_mcp.patcher.interactions import (
    AutoApproveInteractor,
    CliApprovalInteractor,
    McpElicitationInteractor,
    TkApprovalWindow,
    tk_window,
)
from agy_opencode_mcp.patcher.interfaces import (
    ALL_COMPONENTS,
    DEFAULT_MCP_GITHUB_REPO,
    DEFAULT_MCP_GITHUB_URL,
    ApprovalDecision,
    ComponentVersionStatus,
    PatcherFacade,
    UpdatePlan,
)
from agy_opencode_mcp.patcher.service import (
    PatcherService,
    create_default_patcher,
    default_update_cache_file,
    is_cache_stale,
    load_cached_update_plan,
    save_cached_update_plan,
)
from agy_opencode_mcp.patcher.updaters import (
    ARCHIVE_ALLOWED_HOSTS,
    McpUpdater,
    OpenCodeUpdater,
    safe_extract_archive,
    validate_https_url,
)
from agy_opencode_mcp.patcher.versions import (
    extract_version,
    parse_version,
    should_update_to_supported_version,
    should_update_version,
)


class _OsProxy:
    """Module-local `os` proxy overriding only `name`, delegating everything else."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __getattr__(self, attr: str) -> Any:
        return getattr(os, attr)


def _status(
    component: str = "mcp",
    *,
    installed: str | None = "0.4.0",
    latest: str | None = "0.5.0",
    update: bool = True,
    notes: str | None = None,
    release_url: str | None = None,
    asset_url: str | None = None,
) -> ComponentVersionStatus:
    return ComponentVersionStatus(
        component=component,  # type: ignore[arg-type]
        installed_version=installed,
        latest_version=latest,
        update_available=update,
        source="test",
        release_url=release_url,
        release_notes=notes,
        asset_url=asset_url,
    )


def _plan(
    mcp_update: bool = True,
    opencode_update: bool = True,
    *,
    checked_at: str | None = None,
) -> UpdatePlan:
    checked = checked_at or datetime.now(timezone.utc).isoformat()
    return UpdatePlan(
        checked_at=checked,
        components=(
            _status(
                "mcp",
                update=mcp_update,
                notes="MCP release notes",
                release_url=f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0",
            ),
            _status(
                "opencode",
                installed="2.6.7",
                latest="2.7.0",
                update=opencode_update,
            ),
        ),
    )


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: Any = None,
        *,
        json_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _FakeClient:
    def __init__(
        self,
        response: _FakeResponse | None = None,
        *,
        exc: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, str], float | None]] = []
        self._response = response
        self._exc = exc

    def get(self, url: str, *, headers: dict[str, str], timeout: float | None = None) -> Any:
        self.calls.append((url, dict(headers), timeout))
        if self._exc is not None:
            raise self._exc
        assert self._response is not None
        return self._response


class _FakeRunner:
    def __init__(self, result: Any | Exception) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self._result = result

    def __call__(self, command: list[str], **kwargs: Any) -> Any:
        self.calls.append((list(command), dict(kwargs)))
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


# ---------------------------------------------------------------------------
# versions
# ---------------------------------------------------------------------------


def test_versions_extract_parse_and_precedence() -> None:
    assert extract_version("opencode v2.6.7") == "2.6.7"
    assert extract_version("opencode version 0.4.1-rc.1 (build 5)") == "0.4.1-rc.1"
    assert extract_version("no version here") is None
    assert extract_version("") is None

    parsed = parse_version("v2.6.7")
    assert parsed is not None
    assert (parsed.major, parsed.minor, parsed.patch) == (2, 6, 7)
    assert parse_version("not-a-version") is None
    assert parse_version("   ") is None
    assert parse_version(None) is None

    # release > pre-release for same numeric triple
    assert parse_version("0.5.0") > parse_version("0.5.0-rc.1")
    assert parse_version("0.5.0-beta.1") < parse_version("0.5.0")
    assert parse_version("1.0.0-alpha.1") < parse_version("1.0.0-alpha.2")
    assert parse_version("1.0.0-alpha.2") < parse_version("1.0.0-alpha.10")
    assert parse_version("1.0.0-alpha") < parse_version("1.0.0-alpha.1")
    # build metadata ignored
    assert parse_version("1.2.3+build.5") == parse_version("1.2.3+build.9")
    # tolerant extraction
    assert parse_version("opencode v2.6.7") == parse_version("2.6.7")


def test_should_update_version_additional_edges() -> None:
    assert should_update_version("1.2.3+build1", "1.2.4") is True
    assert should_update_version("1.2.3", "1.2.3+build") is False
    assert should_update_version("2.0.0-alpha.1", "2.0.0-alpha.2") is True
    assert should_update_version("2.0.0", "2.0.0-alpha.9") is False
    assert should_update_version(None, None) is False
    assert should_update_version("garbage", "also-garbage") is False


def test_should_update_to_supported_version_strict_iff() -> None:
    assert should_update_to_supported_version("2.6.0", "2.6.7") is True
    assert should_update_to_supported_version("v2.6.6", "v2.6.7") is True
    assert should_update_to_supported_version("2.6.7-beta.1", "2.6.7") is True
    assert should_update_to_supported_version("2.6.7", "2.6.7") is False
    assert should_update_to_supported_version("v2.6.7", "2.6.7") is False
    assert should_update_to_supported_version("2.6.8", "2.6.7") is False
    assert should_update_to_supported_version("3.0.0", "2.6.7") is False
    assert should_update_to_supported_version(None, "2.6.7") is False
    assert should_update_to_supported_version("", "2.6.7") is False
    assert should_update_to_supported_version("   ", "2.6.7") is False
    assert should_update_to_supported_version("unreadable", "2.6.7") is False
    assert should_update_to_supported_version("2.6.0", None) is False
    assert should_update_to_supported_version("2.6.0", "") is False
    assert should_update_to_supported_version("2.6.0", "not-a-version") is False
    assert should_update_to_supported_version(None, None) is False


def test_patcher_exports_supported_version_helpers() -> None:
    import agy_opencode_mcp.patcher as patcher

    assert patcher.DEFAULT_SUPPORTED_OPENCODE_VERSION == "2.7.0"
    assert patcher.get_supported_opencode_version() == "2.7.0"
    assert patcher.should_update_to_supported_version("2.6.6", "2.6.7") is True
    assert "should_update_to_supported_version" in patcher.__all__
    assert "get_supported_opencode_version" in patcher.__all__
    assert "DEFAULT_SUPPORTED_OPENCODE_VERSION" in patcher.__all__


# ---------------------------------------------------------------------------
# checkers
# ---------------------------------------------------------------------------


def test_mcp_checker_success_truncates_notes_and_uses_token_header() -> None:
    token = "ghp_super_secret_token"
    long_notes = "x" * 5000
    response = _FakeResponse(
        200,
        {
            "tag_name": "v0.5.0",
            "body": long_notes,
            "html_url": f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0",
            "assets": [
                {
                    "browser_download_url": (
                        "https://github.com/gilbertkbch/Antigravity-Delegator-MCP/"
                        "releases/download/v0.5.0/mcp.zip"
                    )
                }
            ],
        },
    )
    client = _FakeClient(response)
    checker = McpReleaseChecker(
        installed_version="0.4.0", token=token, client=client, timeout=3.0
    )
    status = checker.check()
    assert checker.component == "mcp"
    assert status.installed_version == "0.4.0"
    assert status.latest_version == "0.5.0"
    assert status.update_available is True
    assert status.source == "github_release"
    assert status.error is None
    assert status.release_notes is not None
    assert len(status.release_notes) <= 4000
    assert status.release_notes.endswith("…")
    assert status.release_url == f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0"
    assert status.asset_url is not None and status.asset_url.endswith("mcp.zip")
    assert client.calls[0][0] == (
        "https://api.github.com/repos/gilbertkbch/Antigravity-Delegator-MCP/releases/latest"
    )
    assert client.calls[0][1]["Authorization"] == f"Bearer {token}"
    assert client.calls[0][2] == 3.0
    assert token not in (status.error or "")


def test_mcp_checker_404_errors_invalid_repo_and_redaction() -> None:
    client_404 = _FakeClient(_FakeResponse(404, {}))
    status_404 = McpReleaseChecker(
        installed_version="0.4.0", client=client_404
    ).check()
    assert status_404.latest_version is None
    assert status_404.update_available is False
    assert status_404.error is None

    client_500 = _FakeClient(_FakeResponse(500, {}))
    status_500 = McpReleaseChecker(
        installed_version="0.4.0", client=client_500
    ).check()
    assert status_500.update_available is False
    assert status_500.error is not None and "500" in status_500.error

    client_unused = _FakeClient(_FakeResponse(200, {}))
    status_bad_repo = McpReleaseChecker(
        repo="not a repo", installed_version="0.4.0", client=client_unused
    ).check()
    assert status_bad_repo.error is not None
    assert client_unused.calls == []

    token = "ghp_hidden_token"
    client_exc = _FakeClient(exc=RuntimeError(f"network failed for {token}"))
    status_exc = McpReleaseChecker(
        installed_version="0.4.0", token=token, client=client_exc
    ).check()
    assert status_exc.update_available is False
    assert status_exc.error is not None
    assert token not in status_exc.error
    assert "[REDACTED]" in status_exc.error

    # unreadable installed version + valid release -> update available
    status_unknown_installed = McpReleaseChecker(
        installed_version="dev-local-???",
        client=_FakeClient(_FakeResponse(200, {"tag_name": "v0.5.0"})),
    ).check()
    assert status_unknown_installed.update_available is True


def test_mcp_checker_env_token_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "env-token-123")
    client = _FakeClient(_FakeResponse(200, {"tag_name": "v0.5.0"}))
    McpReleaseChecker(installed_version="0.4.0", client=client).check()
    assert client.calls[0][1]["Authorization"] == "Bearer env-token-123"


def test_opencode_checker_uses_pinned_supported_version_without_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DELEGATION_SUPPORTED_OPENCODE_VERSION", raising=False)

    class _ForbidHttpClient:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("OpenCodeReleaseChecker must not perform HTTP requests")

    def runner_for(stdout: str, returncode: int = 0) -> _FakeRunner:
        return _FakeRunner(
            SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")
        )

    runner = runner_for("opencode v2.6.6\n")
    checker = OpenCodeReleaseChecker(
        opencode_bin="opencode-test",
        supported_version="2.6.7",
        client=_ForbidHttpClient(),
        subprocess_runner=runner,
    )
    status = checker.check()
    assert checker.component == "opencode"
    assert status.installed_version == "2.6.6"
    assert status.latest_version == "2.6.7"
    assert status.update_available is True
    assert status.source == "supported_version"
    assert status.error is None
    assert runner.calls[0][0] == ["opencode-test", "--version"]
    assert runner.calls[0][1].get("shell") is not True

    equal = OpenCodeReleaseChecker(
        opencode_bin="opencode-test",
        supported_version="2.6.7",
        client=_ForbidHttpClient(),
        subprocess_runner=runner_for("opencode v2.6.7\n"),
    ).check()
    assert equal.installed_version == "2.6.7"
    assert equal.latest_version == "2.6.7"
    assert equal.update_available is False
    assert equal.source == "supported_version"
    assert equal.error is None

    newer = OpenCodeReleaseChecker(
        opencode_bin="opencode-test",
        supported_version="2.6.7",
        client=_ForbidHttpClient(),
        subprocess_runner=runner_for("opencode v2.8.0\n"),
    ).check()
    assert newer.installed_version == "2.8.0"
    assert newer.latest_version == "2.6.7"
    assert newer.update_available is False
    assert newer.error is None

    # Without an explicit value, the pinned repository version is used.
    pinned = OpenCodeReleaseChecker(
        opencode_bin="opencode-test",
        client=_ForbidHttpClient(),
        subprocess_runner=runner_for("opencode v2.6.0\n"),
    ).check()
    assert pinned.latest_version == "2.7.0"
    assert pinned.update_available is True

    # Environment override takes precedence over the repository pin.
    monkeypatch.setenv("DELEGATION_SUPPORTED_OPENCODE_VERSION", "2.7.0")
    env_status = OpenCodeReleaseChecker(
        opencode_bin="opencode-test",
        client=_ForbidHttpClient(),
        subprocess_runner=runner_for("opencode v2.6.7\n"),
    ).check()
    assert env_status.latest_version == "2.7.0"
    assert env_status.update_available is True
    assert env_status.source == "supported_version"


def test_opencode_checker_detection_failures_report_reinstall_error() -> None:
    class _ForbidHttpClient:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("OpenCodeReleaseChecker must not perform HTTP requests")

    failing_runners = [
        _FakeRunner(FileNotFoundError("opencode missing")),
        _FakeRunner(SimpleNamespace(returncode=1, stdout="", stderr="boom")),
        _FakeRunner(SimpleNamespace(returncode=0, stdout="garbage output\n", stderr="")),
        _FakeRunner(SimpleNamespace(returncode=0, stdout="", stderr="")),
    ]
    for runner in failing_runners:
        status = OpenCodeReleaseChecker(
            opencode_bin="opencode-test",
            supported_version="2.6.7",
            client=_ForbidHttpClient(),
            subprocess_runner=runner,
        ).check()
        assert status.installed_version is None
        assert status.latest_version == "2.6.7"
        assert status.source == "supported_version"
        assert status.update_available is False
        assert status.error is not None
        lowered = status.error.lower()
        assert "detect" in lowered
        assert "reinstall" in lowered
        assert "v2.6.7" in status.error


# ---------------------------------------------------------------------------
# updaters: URL guards, safe extraction, archive fallback
# ---------------------------------------------------------------------------


def _write_zip(path: Path, files: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)


def test_validate_https_url_and_archive_traversal_guards(tmp_path: Path) -> None:
    url = "https://github.com/gilbertkbch/Antigravity-Delegator-MCP/archive/v0.5.0.zip"
    assert validate_https_url(url, allowed_hosts=ARCHIVE_ALLOWED_HOSTS) == url
    with pytest.raises(ValueError):
        validate_https_url("http://github.com/repo/archive.zip", allowed_hosts=ARCHIVE_ALLOWED_HOSTS)
    with pytest.raises(ValueError):
        validate_https_url("https://evil.example.com/archive.zip", allowed_hosts=ARCHIVE_ALLOWED_HOSTS)
    with pytest.raises(ValueError):
        validate_https_url("https://user:pass@github.com/archive.zip", allowed_hosts=ARCHIVE_ALLOWED_HOSTS)

    malicious_zip = tmp_path / "evil.zip"
    _write_zip(malicious_zip, {"../escape.txt": "bad", "ok.txt": "fine"})
    extract_dir = tmp_path / "extract"
    with pytest.raises(ValueError):
        safe_extract_archive(malicious_zip, extract_dir)
    assert not (tmp_path / "escape.txt").exists()

    absolute_zip = tmp_path / "absolute.zip"
    _write_zip(absolute_zip, {"/tmp/abs-escape.txt": "bad"})
    with pytest.raises(ValueError):
        safe_extract_archive(absolute_zip, tmp_path / "extract2")

    malicious_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(malicious_tar, "w:gz") as archive:
        info = tarfile.TarInfo("../tar-escape.txt")
        payload = b"bad"
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    with pytest.raises(ValueError):
        safe_extract_archive(malicious_tar, tmp_path / "extract3")
    assert not (tmp_path / "tar-escape.txt").exists()

    good_zip = tmp_path / "good.zip"
    _write_zip(good_zip, {"wrapper/README.md": "hello"})
    root = safe_extract_archive(good_zip, tmp_path / "extract4")
    assert root.name == "wrapper"
    assert (root / "README.md").read_text(encoding="utf-8") == "hello"


def test_mcp_updater_archive_fallback_preserves_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    (root / ".venv").mkdir(parents=True)
    (root / ".venv" / "marker.txt").write_text("keep", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "setup.py").write_text("# old setup\n", encoding="utf-8")

    download_calls: list[str] = []

    def fake_download(url: str, destination: Path, **kwargs: Any) -> Path:
        download_calls.append(url)
        _write_zip(
            destination,
            {
                "repo-0.5.0/scripts/setup.py": "# new setup\n",
                "repo-0.5.0/src/agy_opencode_mcp/__init__.py": '__version__ = "0.5.0"\n',
                "repo-0.5.0/README.md": "new readme\n",
            },
        )
        return destination

    run_calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        run_calls.append((list(command), dict(kwargs)))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(updaters, "download_archive", fake_download)
    monkeypatch.setattr(updaters.subprocess, "run", fake_run)

    updater = McpUpdater(repo_root=root, python_bin="python-test")
    result = updater.apply(_status("mcp", latest="0.5.0"))
    assert result.status == "updated"
    assert result.restart_required is True
    assert result.new_version == "0.5.0"
    assert result.previous_version == "0.4.0"
    assert result.target_version == "0.5.0"
    assert result.error is None
    assert "archive_fallback" in result.steps
    assert "setup_complete" in result.steps
    assert download_calls and download_calls[0].startswith("https://github.com/")
    assert (root / ".venv" / "marker.txt").read_text(encoding="utf-8") == "keep"
    assert (root / "README.md").read_text(encoding="utf-8") == "new readme\n"
    setup_calls = [cmd for cmd, _ in run_calls if cmd[0] == "python-test"]
    assert len(setup_calls) == 1
    assert Path(setup_calls[0][1]).as_posix().endswith("scripts/setup.py")
    assert setup_calls[0][2:] == ["--force"]
    for _, kwargs in run_calls:
        assert kwargs.get("shell") is not True


def test_mcp_updater_dry_run_and_rejects_non_https_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    download_calls: list[str] = []

    def fail_download(url: str, destination: Path, **kwargs: Any) -> Path:
        download_calls.append(url)
        raise AssertionError("download should not be called")

    monkeypatch.setattr(updaters, "download_archive", fail_download)
    updater = McpUpdater(repo_root=root, download_fn=fail_download)
    status = _status("mcp", latest="0.5.0")
    dry = updater.apply(status, dry_run=True)
    assert dry.status == "dry_run"
    assert dry.restart_required is False
    assert download_calls == []

    bad_status = _status("mcp", latest="0.5.0", asset_url="http://github.com/a.zip")
    bad = updater.apply(bad_status)
    assert bad.status == "failed"
    assert bad.error is not None and "https" in bad.error
    assert download_calls == []


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_mcp_updater_refuses_dirty_git_tree_without_modifying(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("clean\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "setup.py").write_text("# setup\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    (repo / "README.md").write_text("dirty user work\n", encoding="utf-8")

    result = McpUpdater(repo_root=repo).apply(_status("mcp", latest="0.5.0"))
    assert result.status == "failed"
    assert result.error is not None
    assert "uncommitted" in result.error.lower()
    assert result.restart_required is False
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty user work\n"
    status_after = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert "README.md" in status_after.stdout


def test_mcp_updater_clean_git_checkout_fetches_ff_and_runs_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "setup.py").write_text("# setup\n", encoding="utf-8")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        cmd = list(command)
        calls.append((cmd, dict(kwargs)))
        if cmd[:2] == ["git", "status"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["git", "fetch"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["git", "rev-parse"]:
            return SimpleNamespace(returncode=0, stdout="abc123\n", stderr="")
        if cmd[:2] == ["git", "merge"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(updaters.subprocess, "run", fake_run)
    result = McpUpdater(repo_root=repo, python_bin="python-test").apply(
        _status("mcp", latest="0.5.0")
    )
    assert result.status == "updated"
    assert result.restart_required is True
    assert result.new_version == "0.5.0"
    flat_cmd = [cmd for cmd, _ in calls]
    assert ["git", "status", "--porcelain"] in flat_cmd
    assert ["git", "fetch", "--tags", "--prune", "origin"] in flat_cmd
    assert ["git", "merge", "--ff-only", "--no-edit", "v0.5.0"] in flat_cmd
    setup_calls = [cmd for cmd in flat_cmd if cmd and cmd[0] == "python-test"]
    assert len(setup_calls) == 1
    assert Path(setup_calls[0][1]).as_posix().endswith("scripts/setup.py")
    assert setup_calls[0][2:] == ["--force"]
    for _, kwargs in calls:
        assert kwargs.get("shell") is not True


# ---------------------------------------------------------------------------
# updaters: OpenCode daemon draining and upgrade-only behavior
# ---------------------------------------------------------------------------


def test_opencode_updater_drains_both_manifest_dirs_and_upgrades_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_dir = tmp_path / "run-new"
    old_dir = tmp_path / "run-old"
    state.write_owner_manifest(
        new_dir,
        state.OwnerManifest(
            mcp_pid=90001,
            started_at="2026-01-01T00:00:00Z",
            daemons=(state.OwnerDaemonEntry("/repo/a", 111, 5000),),
        ),
    )
    state.write_owner_manifest(
        old_dir,
        state.OwnerManifest(
            mcp_pid=90002,
            started_at="2026-01-01T00:00:00Z",
            daemons=(state.OwnerDaemonEntry("/repo/b", 222, 5001),),
        ),
    )
    drain_calls: list[str] = []
    terminated: list[int] = []
    commands: list[tuple[list[str], dict[str, Any]]] = []

    async def drain_callback() -> None:
        drain_calls.append("drained")

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        cmd = list(command)
        commands.append((cmd, dict(kwargs)))
        if cmd[:2] == ["opencode-test", "upgrade"]:
            return SimpleNamespace(returncode=0, stdout="upgraded", stderr="")
        if cmd[:2] == ["opencode-test", "--version"]:
            return SimpleNamespace(returncode=0, stdout="opencode v2.6.7\n", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="unexpected")

    monkeypatch.setattr(updaters.subprocess, "run", fake_run)
    updater = OpenCodeUpdater(
        opencode_bin="opencode-test",
        npm_bin="npm-test",
        drain_callback=drain_callback,
        runtime_dirs=(new_dir, old_dir),
        terminate_fn=terminated.append,
        is_alive_fn=lambda pid: True,
    )
    result = updater.apply(
        _status("opencode", installed="2.6.6", latest="2.6.7")
    )
    assert result.status == "updated"
    assert result.new_version == "2.6.7"
    assert result.restart_required is False
    assert result.error is None
    assert drain_calls == ["drained"]
    assert sorted(terminated) == [111, 222]
    assert list(new_dir.glob("mcp-*.json")) == []
    assert list(old_dir.glob("mcp-*.json")) == []
    cmds = [cmd for cmd, _ in commands]
    assert cmds == [
        ["opencode-test", "upgrade", "2.6.7"],
        ["opencode-test", "--version"],
    ]
    assert all(cmd[0] != "npm-test" for cmd in cmds)
    assert "opencode_upgrade:2.6.7" in result.steps
    assert not any(step.startswith("npm_") for step in result.steps)
    assert "verified_version:2.6.7" in result.steps
    for _, kwargs in commands:
        assert kwargs.get("shell") is not True


def test_opencode_updater_upgrade_failure_returns_failed_without_npm_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        commands.append(list(command))
        return SimpleNamespace(returncode=2, stdout="", stderr="upgrade exploded")

    monkeypatch.setattr(updaters.subprocess, "run", fake_run)
    updater = OpenCodeUpdater(
        opencode_bin="opencode-test",
        npm_bin="npm-test",
        runtime_dirs=(tmp_path,),
        is_alive_fn=lambda pid: False,
    )
    result = updater.apply(_status("opencode", installed="2.6.0", latest="2.6.7"))
    assert result.status == "failed"
    assert result.error is not None
    assert "upgrade exploded" in result.error
    assert "2.6.7" in result.error
    assert commands == [["opencode-test", "upgrade", "2.6.7"]]


def test_opencode_updater_upgrade_oserror_returns_failed_without_npm_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        commands.append(list(command))
        raise OSError("opencode executable missing")

    monkeypatch.setattr(updaters.subprocess, "run", fake_run)
    updater = OpenCodeUpdater(
        opencode_bin="opencode-test",
        npm_bin="npm-test",
        runtime_dirs=(tmp_path,),
        is_alive_fn=lambda pid: False,
    )
    result = updater.apply(_status("opencode", installed="2.6.0", latest="2.6.7"))
    assert result.status == "failed"
    assert result.error is not None
    assert "opencode executable missing" in result.error
    assert commands == [["opencode-test", "upgrade", "2.6.7"]]


def test_proc_output_strips_ansi_spinner_noise_and_preserves_tail() -> None:
    spinner = "".join(
        f"\x1b[?25l\x1b[999D\x1b[J\x1b[35m• Upgrading opencode... {i}\x1b[0m\r"
        for i in range(40)
    )
    long_lines = "\n".join(
        f"downloading artifact {i} " + "x" * 20 for i in range(30)
    )
    stderr = (
        spinner
        + "\n"
        + long_lines
        + "\n\x1b[31mError: could not write opencode binary\x1b[0m\n"
    )
    result = SimpleNamespace(returncode=1, stdout="", stderr=stderr)
    output = updaters._proc_output(result, limit=120)
    assert output.startswith("…")
    assert output.endswith("Error: could not write opencode binary")
    assert len(output) == 121
    assert "\x1b" not in output
    assert "\r" not in output
    assert "Upgrading" not in output

    # Spinner-only stderr falls back to meaningful stdout.
    stdout_only = SimpleNamespace(
        returncode=1,
        stdout="\x1b[31mError: disk full\x1b[0m\n",
        stderr=spinner,
    )
    assert updaters._proc_output(stdout_only) == "Error: disk full"

    # OSC sequences are stripped as well.
    osc = SimpleNamespace(
        returncode=1,
        stdout="",
        stderr="\x1b]0;opencode title\x07boom\n",
    )
    assert updaters._proc_output(osc) == "boom"


def test_opencode_updater_failure_message_strips_spinner_and_keeps_tail_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spinner = "".join(
        f"\x1b[?25l\x1b[999D\x1b[J\x1b[35mo Upgrading... {i}\x1b[0m\r"
        for i in range(40)
    )
    long_lines = "\n".join(f"progress chunk {i} " + "y" * 20 for i in range(40))
    stderr = (
        spinner
        + "\n"
        + long_lines
        + "\n\x1b[31mError: permission denied while replacing binary\x1b[0m\n"
    )

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=1, stdout="", stderr=stderr)

    monkeypatch.setattr(updaters.subprocess, "run", fake_run)
    updater = OpenCodeUpdater(
        opencode_bin="opencode-test",
        runtime_dirs=(tmp_path,),
        is_alive_fn=lambda pid: False,
    )
    result = updater.apply(_status("opencode", installed="2.6.0", latest="2.6.7"))
    assert result.status == "failed"
    assert result.error is not None
    assert "Error: permission denied while replacing binary" in result.error
    assert "\x1b" not in result.error
    assert "\r" not in result.error
    assert "Upgrading" not in result.error
    assert "…" in result.error


def test_opencode_updater_failure_includes_lock_hint_on_ebusy_and_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_run(command: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="Error: EBUSY: resource busy or locked",
        )

    monkeypatch.setattr(updaters.subprocess, "run", failing_run)

    monkeypatch.setattr(updaters, "os", _OsProxy("posix"))
    posix_updater = OpenCodeUpdater(
        opencode_bin="opencode-test",
        runtime_dirs=(tmp_path,),
        is_alive_fn=lambda pid: False,
    )
    posix_result = posix_updater.apply(
        _status("opencode", installed="2.6.0", latest="2.6.7")
    )
    assert posix_result.status == "failed"
    assert posix_result.error is not None
    assert "Stop any running OpenCode processes" in posix_result.error
    assert "opencode serve --service" in posix_result.error
    assert "MCP session" in posix_result.error
    assert "EBUSY" in posix_result.error

    # Windows always gets the actionable process-lock hint, even without lock keywords.
    def timeout_run(command: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=1, stdout="", stderr="network timeout")

    monkeypatch.setattr(updaters.subprocess, "run", timeout_run)
    monkeypatch.setattr(updaters, "os", _OsProxy("nt"))
    windows_updater = OpenCodeUpdater(
        opencode_bin="opencode-test",
        runtime_dirs=(tmp_path,),
        is_alive_fn=lambda pid: False,
    )
    windows_result = windows_updater.apply(
        _status("opencode", installed="2.6.0", latest="2.6.7")
    )
    assert windows_result.status == "failed"
    assert windows_result.error is not None
    assert "network timeout" in windows_result.error
    assert "Stop any running OpenCode processes" in windows_result.error
    assert "opencode serve --service" in windows_result.error


def test_opencode_updater_default_runtime_dirs_use_state_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_dir = tmp_path / "new-runtime"
    old_dir = tmp_path / "old-runtime"
    monkeypatch.setattr(updaters.state, "default_runtime_dir", lambda: new_dir)
    monkeypatch.setattr(updaters.state, "legacy_runtime_dirs", lambda: [old_dir])
    updater = OpenCodeUpdater(opencode_bin="opencode-test")
    assert updater._runtime_dirs == (new_dir, old_dir)


def test_opencode_updater_dry_run_and_version_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drain_called: list[str] = []

    def drain_callback() -> None:
        drain_called.append("called")

    dry_updater = OpenCodeUpdater(
        opencode_bin="opencode-test",
        npm_bin="npm-test",
        drain_callback=drain_callback,
        runtime_dirs=(tmp_path,),
    )
    dry = dry_updater.apply(
        _status("opencode", installed="2.6.7", latest="2.7.0"), dry_run=True
    )
    assert dry.status == "dry_run"
    assert dry.new_version == "2.6.7"
    assert drain_called == []

    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        cmd = list(command)
        commands.append(cmd)
        if cmd[:2] == ["opencode-test", "upgrade"]:
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        if cmd[:2] == ["opencode-test", "--version"]:
            return SimpleNamespace(returncode=0, stdout="2.6.7\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(updaters.subprocess, "run", fake_run)
    updater = OpenCodeUpdater(
        opencode_bin="opencode-test",
        npm_bin="npm-test",
        runtime_dirs=(tmp_path,),
        is_alive_fn=lambda pid: False,
    )
    result = updater.apply(_status("opencode", installed="2.6.7", latest="2.7.0"))
    assert result.status == "failed"
    assert result.error is not None and "still 2.6.7" in result.error
    assert ["opencode-test", "upgrade", "2.7.0"] in commands
    assert all(cmd[0] != "npm-test" for cmd in commands)


# ---------------------------------------------------------------------------
# service facade, cache helpers, factory
# ---------------------------------------------------------------------------


def test_cache_helpers_roundtrip_atomic_and_staleness(tmp_path: Path) -> None:
    assert default_update_cache_file().name == "antigravity-delegation-mcp-updates.json"
    checked_at = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc).isoformat()
    plan = UpdatePlan(
        checked_at=checked_at,
        components=(
            _status(
                "mcp",
                installed="0.4.0",
                latest="0.5.0",
                notes="notes",
                release_url="https://github.com/x/y/releases/tag/v0.5.0",
            ),
            _status(
                "opencode",
                installed="2.6.7",
                latest="2.7.0",
                update=False,
            ),
        ),
        repo_root=tmp_path / "repo",
    )
    cache_file = tmp_path / "cache" / "updates.json"
    written = save_cached_update_plan(plan, cache_file)
    assert written == cache_file
    assert cache_file.is_file()
    assert list(cache_file.parent.iterdir()) == [cache_file]
    loaded = load_cached_update_plan(cache_file)
    assert loaded == plan
    assert is_cache_stale(loaded, max_age_s=60, now=datetime(2026, 1, 1, 12, 0, 30, tzinfo=timezone.utc)) is False
    assert is_cache_stale(loaded, max_age_seconds=60, now=datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc)) is True
    assert is_cache_stale(cache_file, max_age_s=3600, now=datetime(2026, 1, 1, 12, 0, 1, tzinfo=timezone.utc)) is False
    assert is_cache_stale(checked_at, max_age_s=60, now=datetime(2026, 1, 1, 13, 0, tzinfo=timezone.utc)) is True

    malformed = tmp_path / "bad.json"
    malformed.write_text("{not json", encoding="utf-8")
    assert load_cached_update_plan(malformed) is None
    assert is_cache_stale(malformed) is True
    assert is_cache_stale(tmp_path / "missing.json") is True
    assert is_cache_stale("not-a-timestamp") is True


def test_create_default_patcher_wires_facade(tmp_path: Path) -> None:
    service = create_default_patcher(
        repo_root=tmp_path,
        opencode_bin="opencode-test",
        npm_bin="npm-test",
        runtime_dirs=(tmp_path,),
        drain_callback=lambda: None,
        supported_opencode_version="2.6.7",
        timeout=1.0,
    )
    assert isinstance(service, PatcherFacade)
    assert set(service.checkers) == set(ALL_COMPONENTS)
    assert set(service.updaters) == set(ALL_COMPONENTS)
    assert isinstance(service.checkers["mcp"], McpReleaseChecker)
    assert isinstance(service.checkers["opencode"], OpenCodeReleaseChecker)
    assert isinstance(service.updaters["mcp"], McpUpdater)
    assert isinstance(service.updaters["opencode"], OpenCodeUpdater)


def test_service_check_for_updates_error_isolation_and_validation() -> None:
    class BreakingChecker:
        component = "mcp"

        def check(self) -> ComponentVersionStatus:
            raise RuntimeError("network exploded")

    class GoodChecker:
        component = "opencode"

        def check(self) -> ComponentVersionStatus:
            return _status("opencode", installed="2.6.7", latest="2.7.0")

    service = PatcherService(
        checkers={"mcp": BreakingChecker(), "opencode": GoodChecker()},  # type: ignore[dict-item]
        updaters={},
        now_fn=lambda: datetime(2026, 2, 3, 4, 5, tzinfo=timezone.utc),
    )
    plan = service.check_for_updates(("mcp", "opencode", "mcp"))
    assert [c.component for c in plan.components] == ["mcp", "opencode"]
    assert plan.checked_at == "2026-02-03T04:05:00+00:00"
    mcp_status = plan.get("mcp")
    assert mcp_status is not None
    assert mcp_status.error is not None and "network exploded" in mcp_status.error
    assert mcp_status.update_available is False
    assert plan.get("opencode") is not None
    assert plan.has_updates is True
    with pytest.raises(ValueError):
        service.check_for_updates(("unknown",))  # type: ignore[arg-type]


def test_service_apply_plan_missing_updater_and_updater_exception() -> None:
    class ExplodingUpdater:
        component = "opencode"

        def apply(self, status: ComponentVersionStatus, *, dry_run: bool = False, observer: Any = None) -> Any:
            raise RuntimeError("updater boom")

    service = PatcherService(
        checkers={},
        updaters={"opencode": ExplodingUpdater()},  # type: ignore[dict-item]
    )
    plan = _plan(mcp_update=True, opencode_update=True)
    results = service.apply_plan(plan, ("mcp", "opencode"))
    by_component = {r.component: r for r in results}
    assert by_component["mcp"].status == "failed"
    assert by_component["mcp"].error is not None and "No updater" in by_component["mcp"].error
    assert by_component["opencode"].status == "failed"
    assert by_component["opencode"].error is not None and "updater boom" in by_component["opencode"].error


def test_service_approved_empty_selection_defaults_to_updatable() -> None:
    class ApproveNoSelection:
        def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
            return ApprovalDecision(approved=True, selected_components=(), source="test")

    class RecordingUpdater:
        def __init__(self, component: str) -> None:
            self.component = component  # type: ignore[assignment]
            self.calls = 0

        def apply(self, status: ComponentVersionStatus, *, dry_run: bool = False, observer: Any = None) -> Any:
            from agy_opencode_mcp.patcher.interfaces import ComponentPatchResult

            self.calls += 1
            return ComponentPatchResult(
                component=self.component,  # type: ignore[arg-type]
                previous_version=status.installed_version,
                target_version=status.latest_version,
                new_version=status.latest_version,
                status="updated",
            )

    statuses = _plan()
    mcp_checker = SimpleNamespace(component="mcp", check=lambda: statuses.components[0])
    oc_checker = SimpleNamespace(component="opencode", check=lambda: statuses.components[1])
    mcp_updater = RecordingUpdater("mcp")
    oc_updater = RecordingUpdater("opencode")
    service = PatcherService(
        checkers={"mcp": mcp_checker, "opencode": oc_checker},  # type: ignore[dict-item]
        updaters={"mcp": mcp_updater, "opencode": oc_updater},  # type: ignore[dict-item]
    )
    result = service.run(ApproveNoSelection())
    assert result.overall_status == "updated"
    assert mcp_updater.calls == 1 and oc_updater.calls == 1


# ---------------------------------------------------------------------------
# approval interaction adapters
# ---------------------------------------------------------------------------


def test_auto_approve_interactor_selects_updatable_components() -> None:
    plan = _plan(mcp_update=True, opencode_update=False)
    decision = AutoApproveInteractor().request_approval(plan)
    assert decision.approved is True
    assert decision.selected_components == ("mcp",)
    assert decision.source == "auto_flag"


def test_cli_interactor_selection_cancel_and_eof() -> None:
    plan = UpdatePlan(
        checked_at="2026-01-01T00:00:00+00:00",
        components=(
            _status(
                "mcp",
                update=True,
                notes="release notes text",
                release_url=f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0",
            ),
            _status("opencode", installed="2.6.7", latest="2.7.0", update=True),
        ),
    )
    output = io.StringIO()
    decision = CliApprovalInteractor(
        input_stream=io.StringIO("2\n"), output_stream=output
    ).request_approval(plan)
    assert decision.approved is True
    assert decision.selected_components == ("opencode",)
    assert decision.source == "cli"
    rendered = output.getvalue()
    assert "mcp: 0.4.0 -> 0.5.0" in rendered
    assert "release notes text" in rendered
    assert f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0" in rendered

    all_decision = CliApprovalInteractor(
        input_stream=io.StringIO("a\n"), output_stream=io.StringIO()
    ).request_approval(plan)
    assert all_decision.selected_components == ("mcp", "opencode")

    cancel_output = io.StringIO()
    cancel_decision = CliApprovalInteractor(
        input_stream=io.StringIO("c\n"), output_stream=cancel_output
    ).request_approval(plan)
    assert cancel_decision.approved is False
    assert cancel_decision.reason == "cancelled"

    eof_decision = CliApprovalInteractor(
        input_stream=io.StringIO(""), output_stream=io.StringIO()
    ).request_approval(plan)
    assert eof_decision.approved is False
    assert eof_decision.reason is not None and "no input" in eof_decision.reason

    invalid_output = io.StringIO()
    retry_decision = CliApprovalInteractor(
        input_stream=io.StringIO("9\nmcp\n"), output_stream=invalid_output
    ).request_approval(plan)
    assert retry_decision.approved is True
    assert retry_decision.selected_components == ("mcp",)
    assert "Invalid selection" in invalid_output.getvalue()

    no_update = CliApprovalInteractor(
        input_stream=io.StringIO("a\n"), output_stream=io.StringIO()
    ).request_approval(_plan(mcp_update=False, opencode_update=False))
    assert no_update.approved is False
    assert no_update.reason == "No updates available"


def test_tk_window_falls_back_to_fallback_or_clean_decline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan()

    def fail_window(self: Any, target_plan: UpdatePlan) -> ApprovalDecision:
        raise tk_window._TkUnavailable("headless display")

    monkeypatch.setattr(TkApprovalWindow, "_run_window", fail_window)
    expected = ApprovalDecision(
        approved=True, selected_components=("mcp",), reason="from fallback", source="fallback"
    )

    class Fallback:
        def request_approval(self, target_plan: UpdatePlan) -> ApprovalDecision:
            assert target_plan is plan
            return expected

    fallback_result = TkApprovalWindow(fallback=Fallback()).request_approval(plan)
    assert fallback_result is expected

    monkeypatch.setattr(tk_window, "_stdin_is_interactive", lambda: False)
    declined = TkApprovalWindow().request_approval(plan)
    assert declined.approved is False
    assert declined.reason is not None and "no interactive terminal" in declined.reason

    no_update = TkApprovalWindow(fallback=Fallback()).request_approval(
        _plan(mcp_update=False, opencode_update=False)
    )
    assert no_update.approved is False
    assert no_update.reason == "No updates available"


def test_tk_dialog_copy_has_no_timestamp_and_exact_software_update_copy() -> None:
    checked_at = "2099-12-31T23:59:59+00:00"
    plan = UpdatePlan(
        checked_at=checked_at,
        components=(
            _status(
                "mcp",
                installed="0.4.0",
                latest="0.5.0",
                update=True,
                notes="## What's new\n- **Faster** startup with `agy-opencode`",
                release_url=f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0",
            ),
            ComponentVersionStatus(
                component="opencode",
                installed_version=None,
                latest_version="2.6.7",
                update_available=False,
                source="supported_version",
                error="Error detecting the installed OpenCode version.",
            ),
        ),
    )

    copy = tk_window.build_dialog_copy(plan)
    assert copy.title == "Software Update"
    assert copy.headline == "Software Update"
    assert copy.subtitle == (
        "AGY Delegation MCP 0.5.0 is now available (you have 0.4.0). "
        "Would you like to upgrade now?"
    )
    assert [item.component for item in copy.checkboxes] == ["mcp"]
    assert all(item.checked for item in copy.checkboxes)
    assert any(
        "Error detecting the installed OpenCode version." in warning
        for warning in copy.warnings
    )
    assert copy.release_notes_label == "Release notes:"
    assert copy.release_link_text == "View release on GitHub"
    assert copy.release_url == f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0"
    assert copy.release_notes_component == "mcp"
    assert "## What's new" in copy.release_notes

    rendered = tk_window.dialog_copy_text(copy)
    assert checked_at not in rendered
    assert "2099-12-31" not in rendered
    assert "checked at" not in rendered.lower()
    assert "timestamp" not in rendered.lower()


def test_parse_markdown_lines_formats_github_release_markdown() -> None:
    markdown = (
        "# What's New\n\n"
        "## Highlights\n"
        "- Added **bold** support and `inline code`\n"
        "* Second bullet item\n"
        "A paragraph that wraps\n"
        "across two source lines.\n\n"
        "### Fixes\n"
        "Plain **bold** paragraph.\n"
    )
    lines = tk_window.parse_markdown_lines(markdown)
    content_lines = [line for line in lines if line.kind != "blank"]
    assert [line.kind for line in content_lines] == [
        "heading1",
        "heading2",
        "bullet",
        "bullet",
        "paragraph",
        "heading3",
        "paragraph",
    ]
    assert content_lines[0].text == "What's New"
    assert content_lines[1].text == "Highlights"

    bullet = content_lines[2]
    assert bullet.text.startswith("• ")
    assert any(span.text == "bold" and span.bold for span in bullet.spans)
    assert any(span.text == "inline code" and span.code for span in bullet.spans)
    assert content_lines[3].text == "• Second bullet item"

    paragraph = content_lines[4]
    assert paragraph.text == "A paragraph that wraps across two source lines."
    assert content_lines[5].text == "Fixes"
    last = content_lines[6]
    assert last.text == "Plain bold paragraph."
    assert any(span.text == "bold" and span.bold for span in last.spans)

    truncated = tk_window.parse_markdown_lines("x" * 200, limit=20)
    assert len("".join(line.text for line in truncated)) <= 20

    # GitHub links keep their visible label; fenced code stays verbatim.
    linked = tk_window.parse_markdown_lines(
        "See [release notes](https://example.com) and:\n```\ncode line\n```"
    )
    assert linked[0].text == "See release notes and:"
    assert any(line.kind == "code" and line.text == "code line" for line in linked)


def test_build_release_notes_text_uses_github_body_and_opencode_fallback() -> None:
    response = _FakeResponse(
        200,
        {
            "tag_name": "v0.5.0",
            "body": (
                "## Highlights\n"
                "- **Faster** startup with `agy-opencode`\n"
                "- Fixed update checks\n"
            ),
            "html_url": f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0",
        },
    )
    mcp_status = McpReleaseChecker(
        installed_version="0.4.0", client=_FakeClient(response)
    ).check()
    assert mcp_status.update_available is True
    assert mcp_status.release_notes is not None
    assert tk_window.build_release_notes_text(mcp_status) == mcp_status.release_notes

    plan = UpdatePlan(
        checked_at="2026-01-01T00:00:00+00:00",
        components=(
            mcp_status,
            _status("opencode", installed="2.6.6", latest="2.6.7", update=True),
        ),
    )
    copy = tk_window.build_dialog_copy(plan)
    assert copy.release_notes == mcp_status.release_notes
    assert copy.release_url == mcp_status.release_url
    assert copy.release_notes_component == "mcp"
    assert any(item.component == "opencode" for item in copy.checkboxes)

    parsed = tk_window.parse_markdown_lines(copy.release_notes)
    assert any(line.kind == "heading2" and line.text == "Highlights" for line in parsed)
    bullets = [line for line in parsed if line.kind == "bullet"]
    assert len(bullets) == 2
    assert bullets[0].text.startswith("• ")
    assert any(span.text == "Faster" and span.bold for span in bullets[0].spans)
    assert any(span.text == "agy-opencode" and span.code for span in bullets[0].spans)

    oc_status = _status("opencode", installed="2.6.6", latest="2.6.7", update=True)
    fallback = tk_window.build_release_notes_text(oc_status)
    assert "OpenCode 2.6.7" in fallback
    assert "pinned supported version" in fallback
    assert "you have 2.6.6" in fallback
    assert "opencode upgrade 2.6.7" in fallback

    oc_plan = UpdatePlan(checked_at="2026-01-01T00:00:00+00:00", components=(oc_status,))
    oc_copy = tk_window.build_dialog_copy(oc_plan)
    assert oc_copy.release_notes == fallback
    assert oc_copy.release_url is None
    assert oc_copy.subtitle == (
        "OpenCode 2.6.7 is now available (you have 2.6.6). "
        "Would you like to upgrade now?"
    )

    long_notes = _status("mcp", notes="x" * 5000)
    default_limit_notes = tk_window.build_release_notes_text(long_notes)
    assert tk_window.DEFAULT_NOTES_LIMIT == 4000
    assert TkApprovalWindow()._notes_limit == 4000
    assert len(default_limit_notes) == 4000
    assert default_limit_notes.endswith("…")


def test_tk_dialog_layout_builds_checkboxes_notes_and_only_two_buttons() -> None:
    tk = pytest.importorskip("tkinter")
    from tkinter import ttk

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    def descendants(widget: Any) -> list[Any]:
        found: list[Any] = []
        for child in widget.winfo_children():
            found.append(child)
            found.extend(descendants(child))
        return found

    try:
        root.withdraw()
        checked_at = "2099-12-31T23:59:59+00:00"
        plan = UpdatePlan(
            checked_at=checked_at,
            components=(
                _status(
                    "mcp",
                    installed="0.4.0",
                    latest="0.5.0",
                    update=True,
                    notes=(
                        "## What's new\n"
                        "- **Faster** startup with `agy-opencode`\n"
                    ),
                    release_url=f"{DEFAULT_MCP_GITHUB_URL}/releases/tag/v0.5.0",
                ),
                _status("opencode", installed="2.6.6", latest="2.6.7", update=True),
            ),
        )
        window = TkApprovalWindow(notes_limit=4000)
        widgets = window._build_dialog(
            root, plan, on_upgrade=lambda: None, on_cancel=lambda: None
        )
        root.update_idletasks()

        assert root.title() == "Software Update"
        assert root.bind("<Escape>")
        assert root.bind("<Return>")

        buttons = [
            child
            for child in descendants(root)
            if isinstance(child, ttk.Button)
        ]
        assert sorted(str(button.cget("text")) for button in buttons) == [
            "Cancel",
            "Upgrade",
        ]

        assert len(widgets.checkbuttons) == 2
        assert sorted(
            str(checkbox.cget("text")) for checkbox in widgets.checkbuttons
        ) == [
            "AGY Delegation MCP 0.5.0 (you have 0.4.0)",
            "OpenCode 2.6.7 (you have 2.6.6)",
        ]
        assert all(bool(var.get()) for var in widgets.vars_by_component.values())
        assert not widgets.upgrade_button.instate(["disabled"])

        assert int(widgets.emblem_canvas.cget("width")) == 48
        assert int(widgets.emblem_canvas.cget("height")) == 48
        assert len(widgets.emblem_canvas.find_all()) > 0
        assert str(widgets.headline_label.cget("text")) == "Software Update"
        assert str(widgets.headline_label.cget("foreground")).upper() == "#007AFF"
        assert "is now available" in str(widgets.subtitle_label.cget("text"))
        assert str(widgets.notes_label.cget("text")) == "Release notes:"
        assert widgets.release_link_label is not None
        assert str(widgets.release_link_label.cget("text")) == "View release on GitHub"

        notes = widgets.notes_text.get("1.0", "end")
        assert "What's new" in notes
        assert "• " in notes
        assert "Faster" in notes
        assert "agy-opencode" in notes
        assert "2099-12-31" not in notes
        assert str(widgets.notes_text.cget("state")) == "disabled"
        assert widgets.notes_text.tag_ranges("heading2")
        assert widgets.notes_text.tag_ranges("bullet")
        assert widgets.notes_text.tag_ranges("bold")
        assert widgets.notes_text.tag_ranges("code")

        visible_texts: list[str] = [notes]
        for child in descendants(root):
            try:
                text_value = child.cget("text")
            except Exception:
                continue
            if text_value is not None:
                visible_texts.append(str(text_value))
        combined = "\n".join(visible_texts)
        assert checked_at not in combined
        assert "2099-12-31" not in combined

        widgets.vars_by_component["mcp"].set(False)
        root.update_idletasks()
        assert not widgets.upgrade_button.instate(["disabled"])
        widgets.vars_by_component["opencode"].set(False)
        root.update_idletasks()
        assert widgets.upgrade_button.instate(["disabled"])
        widgets.vars_by_component["opencode"].set(True)
        root.update_idletasks()
        assert not widgets.upgrade_button.instate(["disabled"])
    finally:
        root.destroy()


async def test_mcp_elicitation_interactor_accept_decline_cancel_and_errors() -> None:
    plan = _plan()

    class FakeCtx:
        def __init__(self, result: Any) -> None:
            self.result = result
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def elicit_form(self, *, message: str, requested_schema: dict[str, Any]) -> Any:
            self.calls.append((message, requested_schema))
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    accept_ctx = FakeCtx(
        SimpleNamespace(action="accept", content={"mcp": True, "opencode": False})
    )
    decision = await McpElicitationInteractor(accept_ctx).request_approval(plan)
    assert decision.approved is True
    assert decision.selected_components == ("mcp",)
    assert decision.source == "mcp_elicitation"
    message, schema = accept_ctx.calls[0]
    assert "0.4.0 -> 0.5.0" in message
    assert schema["type"] == "object"
    assert set(schema["properties"]) == {"mcp", "opencode"}
    assert schema["properties"]["mcp"]["type"] == "boolean"
    assert schema["properties"]["mcp"]["default"] is True

    decline = await McpElicitationInteractor(
        FakeCtx(SimpleNamespace(action="decline"))
    ).request_approval(plan)
    assert decline.approved is False
    assert decline.reason == "declined"

    cancel = await McpElicitationInteractor(
        FakeCtx(SimpleNamespace(action="cancel"))
    ).request_approval(plan)
    assert cancel.approved is False
    assert cancel.reason == "cancelled"

    none_selected = await McpElicitationInteractor(
        FakeCtx(SimpleNamespace(action="accept", content={"mcp": False, "opencode": False}))
    ).request_approval(plan)
    assert none_selected.approved is False
    assert none_selected.reason == "No components selected"

    errored = await McpElicitationInteractor(
        FakeCtx(RuntimeError("client disconnected"))
    ).request_approval(plan)
    assert errored.approved is False
    assert errored.reason is not None and "Elicitation failed" in errored.reason

    no_update_ctx = FakeCtx(SimpleNamespace(action="accept", content={}))
    no_update = await McpElicitationInteractor(no_update_ctx).request_approval(
        _plan(mcp_update=False, opencode_update=False)
    )
    assert no_update.approved is False
    assert no_update_ctx.calls == []


async def test_mcp_elicitation_interactor_supports_ctx_elicit_and_session_fallback() -> None:
    plan = _plan(opencode_update=False)

    class PydanticStyleCtx:
        def __init__(self) -> None:
            self.models: list[Any] = []

        async def elicit(self, message: str, *, schema: Any) -> Any:
            self.models.append(schema)
            return SimpleNamespace(
                action="accept",
                data=SimpleNamespace(model_dump=lambda: {"mcp": True}),
            )

    pydantic_ctx = PydanticStyleCtx()
    decision = await McpElicitationInteractor(pydantic_ctx).request_approval(plan)
    assert decision.approved is True
    assert decision.selected_components == ("mcp",)
    model = pydantic_ctx.models[0]
    assert set(model.model_fields) == {"mcp"}

    class FakeSession:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def elicit_form(
            self,
            *,
            message: str,
            requested_schema: dict[str, Any],
            related_request_id: Any = None,
        ) -> Any:
            self.calls.append(
                {
                    "message": message,
                    "schema": requested_schema,
                    "related": related_request_id,
                }
            )
            return SimpleNamespace(action="accept", content={"mcp": True})

    session = FakeSession()
    session_ctx = SimpleNamespace(
        request_context=SimpleNamespace(session=session), request_id="req-42"
    )
    session_decision = await McpElicitationInteractor(session_ctx).request_approval(plan)
    assert session_decision.approved is True
    assert session_decision.selected_components == ("mcp",)
    assert session.calls[0]["related"] == "req-42"
    assert session.calls[0]["schema"]["properties"]["mcp"]["type"] == "boolean"
