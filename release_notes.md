# Antigravity-Delegator-MCP v0.5.3

This patch release consolidates bundled plugin and skill assets into a single source of truth, tightens sdist/wheel packaging exclusions, and trims hosted macOS CI queue times.

## What changed

- **Single source of truth for bundled assets:** Removed the duplicate root `plugins/` and `skills/` directories so `src/agy_opencode_mcp/assets/` is the sole canonical asset tree. Updated `scripts/setup.py`, `src/agy_opencode_mcp/installer.py`, `src/agy_opencode_mcp/delegation_rules.py`, `.github/workflows/release.yml`, `README.md`, and packaging/installer tests accordingly.
- **Stricter packaging & hygiene:** Added `MANIFEST.in` and explicit `[tool.setuptools.packages.find]` / `[tool.setuptools.exclude-package-data]` rules in `pyproject.toml` so wheels and sdists exclude dev/cache artifacts, non-package trees, and OS/IDE files; enabled `.idea/`, `.vscode/`, `.DS_Store`, `Thumbs.db`, and `Desktop.ini` in `.gitignore`.
- **Faster macOS CI matrix:** Limited `macos-latest` test jobs in `.github/workflows/ci.yml` and `.github/workflows/release.yml` to Python 3.12 to reduce hosted arm64 queue timeouts while keeping Python 3.11–3.13 on Linux and Windows.
- **PyPI publishing planned:** Temporarily removed the `publish-pypi` job from `.github/workflows/release.yml`; publishing to PyPI is planned for a future release.

## Upgrade or install

- **pipx / uv (recommended once published):** PyPI publishing is planned but not yet available; for now, install the wheel from the GitHub Release or from source. Once available: `pipx upgrade agy-opencode-delegation-mcp` (or `pipx install agy-opencode-delegation-mcp`), then `agy-opencode setup --force`; alternatively `uv tool upgrade agy-opencode-delegation-mcp` or `uv tool install agy-opencode-delegation-mcp`, then `agy-opencode setup`.
- **From source:** `git pull`, then run `setup.ps1` (Windows PowerShell) or `setup.sh` (macOS/Linux), or run `agy-opencode update` (also `patch.ps1` / `patch.sh` or `opencode_server_control(action="patch")`).
- **Requirements:** Python 3.11+, Git, and OpenCode v2.7.0 (installed automatically if missing). Restart Antigravity after upgrading or installing.
