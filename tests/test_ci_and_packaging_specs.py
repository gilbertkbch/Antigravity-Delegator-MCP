"""Executable specification tests for CI, release, packaging, and README sync.

This file is intentionally stdlib-only (no PyYAML or third-party imports):
workflow files are validated with text/indentation checks, pyproject with
tomllib, plugin metadata with json, and packaging layout with pathlib.
"""

from __future__ import annotations

import ast
import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = ROOT / "src" / "agy_opencode_mcp"
BUNDLED_PLUGIN = (
    PACKAGE_DIR / "assets" / "plugins" / "antigravity-delegation-mcp" / "plugin.json"
)
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
PLATFORMS = ("ubuntu-latest", "macos-latest", "windows-latest")
BUNDLED_ASSETS = (
    "agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/plugin.json",
    "agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/agents/opencode-worker.md",
    "agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/rules/AGENTS.md",
    "agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/opencode-delegator-off/SKILL.md",
    "agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/opencode-models/SKILL.md",
    "agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/opencode-delegation-rules/SKILL.md",
    "agy_opencode_mcp/assets/skills/antigravity-delegation-mcp/SKILL.md",
)
DOCTOR_CHECKS = (
    "python_runtime",
    "git_environment",
    "mcp_config",
    "plugin_and_skill",
    "state_and_settings",
    "opencode_binary",
    "runtime_hygiene",
    "logs_and_archives",
)


def _load_pyproject() -> dict:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)


def _workflow_text(path: Path) -> str:
    assert path.is_file(), f"Expected workflow file: {path}"
    return path.read_text(encoding="utf-8")


def _read_init_version() -> str:
    init_tree = ast.parse(
        (PACKAGE_DIR / "__init__.py").read_text(encoding="utf-8"),
        filename="__init__.py",
    )
    versions = [
        node.value.value
        for node in ast.walk(init_tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "__version__"
            for target in node.targets
        )
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    ]
    assert len(versions) == 1, versions
    return versions[0]


def _heredoc_delimiter(command: str) -> str | None:
    match = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", command)
    return match.group(1) if match else None


def _run_commands(text: str) -> list[str]:
    """Collect shell commands from ``run:`` steps, skipping heredoc bodies."""
    lines = text.splitlines()
    commands: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = re.match(r"^(\s*)run:\s*(.*)$", line)
        if match is None:
            index += 1
            continue
        indent = len(match.group(1))
        value = match.group(2).strip()
        if value and value != "|":
            commands.append(value)
            index += 1
            continue
        if value == "|":
            index += 1
            while index < len(lines):
                nested = lines[index]
                if not nested.strip():
                    index += 1
                    continue
                nested_indent = len(nested) - len(nested.lstrip(" "))
                if nested_indent <= indent:
                    break
                stripped = nested.strip()
                delimiter = _heredoc_delimiter(stripped)
                if delimiter is not None:
                    commands.append(stripped)
                    index += 1
                    while index < len(lines):
                        body = lines[index]
                        if body.strip() == delimiter:
                            index += 1
                            break
                        index += 1
                    continue
                commands.append(stripped)
                index += 1
            continue
        index += 1
    return commands


def _job_block(text: str, job_name: str) -> str:
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if re.match(rf"^  {re.escape(job_name)}:\s*$", line):
            start = index
            break
    assert start is not None, f"Missing job: {job_name}"
    block = [lines[start]]
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line)
    return "\n".join(block)


def _job_needs(job_block: str) -> set[str]:
    match = re.search(r"(?ms)^    needs:\n((?:      - \S+\n)+)", job_block)
    assert match is not None, "Job is missing a needs list"
    return set(re.findall(r"(?m)^      - (\S+)$", match.group(1)))


def _assert_three_platform_matrix(text: str) -> None:
    for platform_name in PLATFORMS:
        assert f"- {platform_name}" in text, f"Missing matrix platform: {platform_name}"
    assert "runs-on: ${{ matrix.os }}" in text


def _assert_macos_python_exclusions(job_text: str, workflow_name: str) -> None:
    prefix = f"{workflow_name} test:"
    for version in ("3.11", "3.13"):
        entry = (
            "          - os: macos-latest\n"
            f'            python-version: "{version}"'
        )
        assert entry in job_text, (
            f"{prefix} missing macOS exclusion for Python {version}"
        )


def _assert_wheel_smoke_contract(job_text: str, workflow_name: str) -> None:
    prefix = f"{workflow_name} wheel-smoke:"
    assert "python -m build --outdir dist" in job_text, f"{prefix} missing build command"
    assert "zipfile" in job_text, f"{prefix} must inspect the wheel with zipfile"
    for asset in BUNDLED_ASSETS:
        assert asset in job_text, f"{prefix} missing bundled asset check: {asset}"
    for token in (
        "tempfile.mkdtemp",
        '("Scripts" if os.name == "nt" else "bin")',
        "HOME",
        "USERPROFILE",
        "OPENCODE_",
        "DELEGATION_",
        "opencode.cmd",
        "chmod(0o755)",
        '"git", "init"',
        "OPENCODE_BIN",
        "opencode v2.7.0",
        '"setup"',
        '"doctor"',
        '"logs"',
        '"uninstall"',
        "--skip-opencode",
        "--skip-model-setup",
        "--yes",
        "--target-repo",
        "--directory",
        "--path",
        "--json",
        "suspicious_command_path",
        "server.log",
        "daemon.log",
    ):
        assert token in job_text, f"{prefix} missing token: {token}"
    for check_name in DOCTOR_CHECKS:
        assert check_name in job_text, f"{prefix} missing doctor check: {check_name}"
    assert "logs_and_archives" in job_text, f"{prefix} missing logs_and_archives check"


# ---------------------------------------------------------------------------
# Packaging invariants
# ---------------------------------------------------------------------------


def test_pyproject_packaging_metadata_and_version_invariants() -> None:
    pyproject = _load_pyproject()
    project = pyproject["project"]

    assert project["version"] == "0.5.2"
    assert pyproject["tool"]["agy_opencode_mcp"]["supported_opencode_version"] == "2.7.0"
    assert project["requires-python"] == ">=3.11"
    assert project["readme"] == "README.md"
    assert pyproject["build-system"]["build-backend"] == "setuptools.build_meta"
    assert "setuptools" in " ".join(pyproject["build-system"]["requires"])

    scripts = project["scripts"]
    assert scripts["agy-opencode"] == "agy_opencode_mcp.cli:main"
    assert scripts["agy-opencode-mcp"] == "agy_opencode_mcp.server:main"

    setuptools_config = pyproject["tool"]["setuptools"]
    assert setuptools_config["packages"]["find"]["where"] == ["src"]
    patterns = setuptools_config["package-data"]["agy_opencode_mcp"]
    assert any("assets/plugins/antigravity-delegation-mcp" in item for item in patterns)
    assert any("assets/skills/antigravity-delegation-mcp" in item for item in patterns)

    assert _read_init_version() == "0.5.2"

    plugin = json.loads(BUNDLED_PLUGIN.read_text(encoding="utf-8"))
    assert plugin["name"] == "antigravity-delegation-mcp"
    assert plugin["version"] == project["version"]


def test_version_parity_across_pyproject_init_and_bundled_plugin_manifest() -> None:
    version = _load_pyproject()["project"]["version"]
    assert version == "0.5.2"
    assert _read_init_version() == version
    plugin = json.loads(BUNDLED_PLUGIN.read_text(encoding="utf-8"))
    assert plugin["name"] == "antigravity-delegation-mcp"
    assert plugin["version"] == version, f"{BUNDLED_PLUGIN} version drifted"
    assert not (ROOT / "plugins").exists()
    assert not (ROOT / "skills").exists()


def test_bundled_assets_exist_and_satisfy_package_data_patterns() -> None:
    required_assets = (
        "assets/plugins/antigravity-delegation-mcp/plugin.json",
        "assets/plugins/antigravity-delegation-mcp/rules/AGENTS.md",
        "assets/plugins/antigravity-delegation-mcp/skills/opencode-delegator-off/SKILL.md",
        "assets/plugins/antigravity-delegation-mcp/skills/opencode-models/SKILL.md",
        "assets/plugins/antigravity-delegation-mcp/skills/opencode-delegation-rules/SKILL.md",
        "assets/plugins/antigravity-delegation-mcp/agents/opencode-worker.md",
        "assets/skills/antigravity-delegation-mcp/SKILL.md",
    )
    for relative in required_assets:
        assert (PACKAGE_DIR / relative).is_file(), f"Missing bundled asset: {relative}"

    patterns = _load_pyproject()["tool"]["setuptools"]["package-data"]["agy_opencode_mcp"]
    for pattern in patterns:
        matches = [path for path in PACKAGE_DIR.glob(pattern) if path.is_file()]
        assert matches, f"package-data pattern matched no files: {pattern}"


def test_installer_is_wheel_safe_and_reads_bundled_assets() -> None:
    source = (PACKAGE_DIR / "installer.py").read_text(encoding="utf-8")
    for token in (
        "importlib.resources",
        "bundled_plugin_source",
        "bundled_skill_source",
        "ASSETS_DIR",
        "def run_setup",
        "def ensure_opencode",
    ):
        assert token in source, f"installer.py missing wheel-safe token: {token}"


def test_manifest_in_includes_runtime_assets_and_prunes_non_package_paths() -> None:
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    for line in (
        "include pyproject.toml",
        "include README.md",
        "include LICENSE",
        "recursive-include src/agy_opencode_mcp *.py",
        "recursive-include src/agy_opencode_mcp/assets *",
        "global-exclude __pycache__",
        "global-exclude *.py[codz]",
        "global-exclude *$py.class",
        "global-exclude .DS_Store",
        "global-exclude Thumbs.db",
        "global-exclude Desktop.ini",
        *(
            f"prune {entry}"
            for entry in (
                ".git",
                ".venv",
                ".pytest_cache",
                ".agents",
                ".docs",
                ".github",
                "dist",
                "build",
                "tests",
                "scripts",
                "token_usage_comparison",
                "src/*.egg-info",
            )
        ),
    ):
        assert line in manifest.splitlines(), f"MANIFEST.in missing: {line}"


def test_pyproject_declares_explicit_setuptools_exclusions() -> None:
    setuptools_config = _load_pyproject()["tool"]["setuptools"]
    exclusions = setuptools_config["exclude-package-data"]["*"]
    for pattern in (
        "__pycache__/*",
        "*.py[codz]",
        "*$py.class",
        ".DS_Store",
        "Thumbs.db",
        "Desktop.ini",
    ):
        assert pattern in exclusions
    assert setuptools_config["packages"]["find"]["exclude"]


def test_gitignore_covers_local_ide_and_os_files() -> None:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    for entry in (".idea/", ".vscode/", ".DS_Store", "Thumbs.db", "Desktop.ini"):
        assert entry in lines


# ---------------------------------------------------------------------------
# README synchronization
# ---------------------------------------------------------------------------


def test_readme_documents_versions_cli_workflows_and_ci() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "](skills/" not in readme
    assert "](plugins/" not in readme
    assert "src/agy_opencode_mcp/assets/skills/antigravity-delegation-mcp/SKILL.md" in readme
    assert (
        "src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/"
        "opencode-delegator-off/SKILL.md" in readme
    )
    pyproject = _load_pyproject()
    version = pyproject["project"]["version"]
    supported = pyproject["tool"]["agy_opencode_mcp"]["supported_opencode_version"]

    assert f"v{supported}" in readme
    assert f"v{version}" in readme

    for token in (
        "agy-opencode doctor",
        "agy-opencode logs",
        "agy-opencode setup",
        "agy-opencode uninstall",
        "--bundle",
        "--live",
        "--source server|daemon|all",
        "--tail N",
        "--path",
        "python_runtime",
        "git_environment",
        "mcp_config",
        "plugin_and_skill",
        "state_and_settings",
        "opencode_binary",
        "runtime_hygiene",
        "logs_and_archives",
        "live_opencode_probe",
        "doctor.json",
        "server.log",
        "daemon.log",
        "wheel-safe",
        "DELEGATION_RUNTIME_VENV_DIR",
        "--keep-logs",
        "--editable",
        "--dev",
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
        *PLATFORMS,
    ):
        assert token in readme, f"README.md missing documentation token: {token}"


def test_readme_has_ci_badge_cross_platform_note_and_install_paths() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    badge_url = (
        "https://github.com/gilbertkbch/Antigravity-Delegator-MCP/"
        "actions/workflows/ci.yml/badge.svg"
    )
    workflow_url = (
        "https://github.com/gilbertkbch/Antigravity-Delegator-MCP/"
        "actions/workflows/ci.yml"
    )
    assert f"![CI]({badge_url})" in readme
    assert f"]({workflow_url})" in readme
    assert "Not yet extensively tested on macOS/Linux" not in readme
    assert "community testing on macOS/Linux is still appreciated" not in readme

    for token in (
        "## Troubleshooting & Diagnostics",
        "Zero-Clone",
        "pipx install agy-opencode-delegation-mcp",
        "uv tool install agy-opencode-delegation-mcp",
        "agy-opencode setup",
        "From Source",
        "setup.ps1",
        "setup.sh",
        "pipx upgrade agy-opencode-delegation-mcp",
        "uv tool upgrade agy-opencode-delegation-mcp",
        "agy-opencode setup --force",
    ):
        assert token in readme, f"README.md missing token: {token}"
    assert "## Diagnostics & Logging" not in readme


def test_readme_documents_final_ci_and_release_workflow_features() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for token in (
        "`main`",
        "concurrency",
        "cancel-in-progress",
        "wheel-smoke",
        "verify-version",
        "SHA256SUMS.txt",
        "publish-pypi",
        "id-token: write",
        "pypa/gh-action-pypi-publish@release/v1",
    ):
        assert token in readme, f"README.md missing workflow documentation: {token}"


def test_readme_documents_every_config_environment_variable() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    config_source = (PACKAGE_DIR / "config.py").read_text(encoding="utf-8")
    env_vars = set(re.findall(r'"((?:DELEGATION|OPENCODE)_[A-Z0-9_]+)"', config_source))
    env_vars.update(
        {
            "DELEGATION_POLICY_FILE",
            "DELEGATION_PLUGIN_RULES_FILE",
            "DELEGATION_REPO_ROOT",
        }
    )
    assert "DELEGATION_RUNTIME_VENV_DIR" in env_vars
    assert "DELEGATION_LOG_DIR" in env_vars
    assert "DELEGATION_VERIFY_ALLOW_SHELL" in env_vars
    missing = sorted(name for name in env_vars if name not in readme)
    assert not missing, f"README.md missing environment variables: {missing}"


# ---------------------------------------------------------------------------
# Workflow invariants
# ---------------------------------------------------------------------------


def test_workflows_use_valid_cross_platform_yaml_formatting() -> None:
    for path in (CI_WORKFLOW, RELEASE_WORKFLOW):
        text = _workflow_text(path)
        assert "\t" not in text, f"{path.name} must not contain tab characters"
        assert "\r" not in text, f"{path.name} must use LF line endings"
        assert text.endswith("\n"), f"{path.name} must end with a newline"
        for lineno, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            leading = len(line) - len(line.lstrip(" "))
            assert leading % 2 == 0, (
                f"{path.name}:{lineno} must use 2-space indentation (got {leading} spaces)"
            )
        for key in ("name:", "on:", "permissions:", "defaults:", "jobs:"):
            assert re.search(rf"(?m)^{re.escape(key)}", text), f"{path.name} missing {key}"
        assert re.search(r"(?m)^defaults:\n  run:\n    shell: bash\n", text), (
            f"{path.name} must set defaults.run.shell to bash"
        )
        assert "actions/checkout@v7" in text
        assert "actions/setup-python@v7" in text
        _assert_three_platform_matrix(text)


def test_workflow_run_steps_are_python_only_cross_platform_commands() -> None:
    for path in (CI_WORKFLOW, RELEASE_WORKFLOW):
        text = _workflow_text(path)
        commands = _run_commands(text)
        assert commands, f"{path.name} must contain run steps"
        for command in commands:
            assert command.startswith("python "), (
                f"{path.name} run step must use a cross-platform python command: {command}"
            )
        lowered = text.lower()
        for forbidden in ("powershell", "pwsh", "cmd.exe", "sudo ", "rm -rf", "apt-get", "brew "):
            assert forbidden not in lowered, f"{path.name} must not use OS-specific {forbidden!r}"


def _heredoc_bodies(text: str) -> list[str]:
    lines = text.splitlines()
    bodies: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = re.match(r"^(\s*)python - <<'PY'\s*$", line)
        if match is None:
            index += 1
            continue
        indent = len(match.group(1))
        index += 1
        body: list[str] = []
        while index < len(lines):
            raw = lines[index]
            if raw.strip() == "PY" and len(raw) - len(raw.lstrip(" ")) == indent:
                index += 1
                break
            body.append(raw[indent:] if raw.strip() else "")
            index += 1
        bodies.append("\n".join(body))
    return bodies


def test_workflow_heredoc_scripts_are_balanced_and_valid_python() -> None:
    for path in (CI_WORKFLOW, RELEASE_WORKFLOW):
        text = _workflow_text(path)
        openers = text.count("python - <<'PY'")
        closers = sum(1 for line in text.splitlines() if line.strip() == "PY")
        assert openers > 0, f"{path.name} must use Python heredoc scripts"
        assert openers == closers, f"{path.name} has unbalanced heredocs: {openers} vs {closers}"
        bodies = _heredoc_bodies(text)
        assert len(bodies) == openers
        for number, body in enumerate(bodies, start=1):
            ast.parse(body, filename=f"{path.name}#heredoc{number}")


def test_ci_workflow_has_main_trigger_concurrency_and_test_matrix() -> None:
    text = _workflow_text(CI_WORKFLOW)
    assert re.search(
        r"(?m)^on:\n"
        r"  push:\n"
        r"    branches:\n"
        r"      - main\n"
        r"  pull_request:\n"
        r"  workflow_dispatch:\n",
        text,
    ), "ci.yml must trigger on push (main), pull_request, and workflow_dispatch"
    assert "- master" not in text
    assert re.search(
        r"(?m)^concurrency:\n  group: .*github\.ref.*\n  cancel-in-progress: true\n",
        text,
    ), "ci.yml must cancel superseded runs per ref"
    assert re.search(r"(?m)^permissions:\n  contents: read\n", text)

    test_block = _job_block(text, "test")
    _assert_three_platform_matrix(test_block)
    for version in ("3.11", "3.12", "3.13"):
        assert f'- "{version}"' in test_block
    _assert_macos_python_exclusions(test_block, "ci.yml")
    for token in (
        "cache: pip",
        'python -m pip install ".[dev]"',
        "python -m pytest -v",
    ):
        assert token in test_block, f"ci.yml test job missing token: {token}"


def test_ci_workflow_wheel_smoke_builds_checks_assets_and_runs_lifecycle() -> None:
    text = _workflow_text(CI_WORKFLOW)
    job = _job_block(text, "wheel-smoke")
    _assert_three_platform_matrix(job)
    assert 'python-version: "3.12"' in job
    assert "python -m pip install build" in job
    _assert_wheel_smoke_contract(job, "ci.yml")


def test_release_workflow_verify_version_checks_bundled_metadata_files() -> None:
    text = _workflow_text(RELEASE_WORKFLOW)
    assert re.search(
        r'(?m)^on:\n'
        r"  push:\n"
        r"    tags:\n"
        r'      - "v\*"\n'
        r"  workflow_dispatch:\n",
        text,
    ), "release.yml must trigger on v* tags and workflow_dispatch"
    assert re.search(r"(?m)^permissions:\n  contents: read\n", text)

    verify_block = _job_block(text, "verify-version")
    for token in (
        "pyproject.toml",
        "src/agy_opencode_mcp/__init__.py",
        "src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/plugin.json",
        "tomllib.loads",
        "ast.parse",
        "refs/tags/v",
        "GITHUB_REF",
    ):
        assert token in verify_block, f"verify-version missing token: {token}"
    assert '"plugins/antigravity-delegation-mcp/plugin.json"' not in verify_block


def test_release_workflow_test_and_wheel_smoke_depend_on_verify_version() -> None:
    text = _workflow_text(RELEASE_WORKFLOW)

    test_block = _job_block(text, "test")
    assert _job_needs(test_block) == {"verify-version"}
    _assert_three_platform_matrix(test_block)
    for version in ("3.11", "3.12", "3.13"):
        assert f'- "{version}"' in test_block
    _assert_macos_python_exclusions(test_block, "release.yml")
    for token in (
        "cache: pip",
        'python -m pip install ".[dev]"',
        "python -m pytest -v",
    ):
        assert token in test_block, f"release.yml test job missing token: {token}"

    smoke_block = _job_block(text, "wheel-smoke")
    assert _job_needs(smoke_block) == {"verify-version"}
    assert 'python-version: "3.12"' in smoke_block
    _assert_wheel_smoke_contract(smoke_block, "release.yml")


def test_release_workflow_builds_checksums_and_publishes_github_release() -> None:
    text = _workflow_text(RELEASE_WORKFLOW)
    release_block = _job_block(text, "release")
    assert _job_needs(release_block) == {"verify-version", "test", "wheel-smoke"}
    assert "if: startsWith(github.ref, 'refs/tags/v')" in release_block
    assert "contents: write" in release_block
    for token in (
        "python -m build --outdir dist",
        "hashlib.sha256",
        "SHA256SUMS.txt",
        "sorted(",
        "actions/upload-artifact@v7",
        "softprops/action-gh-release@v3",
        "generate_release_notes: true",
        "dist/*.whl",
        "dist/*.tar.gz",
        "dist/SHA256SUMS.txt",
        "GITHUB_TOKEN",
    ):
        assert token in release_block, f"release job missing token: {token}"


def test_release_workflow_publishes_to_pypi_with_trusted_publishing() -> None:
    text = _workflow_text(RELEASE_WORKFLOW)
    pypi_block = _job_block(text, "publish-pypi")
    assert _job_needs(pypi_block) == {"release"}
    assert "if: startsWith(github.ref, 'refs/tags/v')" in pypi_block
    assert "environment: pypi" in pypi_block
    assert re.search(r"(?m)^    permissions:\n      id-token: write\n", pypi_block)
    for token in (
        "actions/download-artifact@v8",
        "pypa/gh-action-pypi-publish@release/v1",
        "packages-dir: dist",
        "name: dist",
    ):
        assert token in pypi_block, f"publish-pypi job missing token: {token}"
