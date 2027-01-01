# Antigravity-Delegator-MCP v0.5.2

This release adds bounded diagnostics logging and archive retention, a doctor/logs CLI, a decoupled managed runtime, wheel-safe setup, and cross-platform CI and release workflows.

## What changed

- **Rotating sanitized logs and archive retention:** Server and daemon logs in `~/.gemini/runtime/antigravity-delegation-mcp/logs` are bounded, secret-redacted, cross-process-locked, and rotated; session and discovery archives are pruned by age and total size. Configure via `DELEGATION_LOG_*` and `DELEGATION_ARCHIVE_*`.
- **`agy-opencode doctor` and `agy-opencode logs`:** Doctor runs eight offline checks, supports an opt-in `--live` probe, and exports a sanitized ZIP bundle (`--bundle`); `logs` tails sanitized server/daemon logs.
- **Decoupled runtime and wheel-safe install:** Default installs create a managed runtime venv at `~/.gemini/runtime/antigravity-delegation-mcp/venv` (override `DELEGATION_RUNTIME_VENV_DIR`), the wheel bundles plugin and skill assets, `agy-opencode setup`/`uninstall` work from a wheel without a Git checkout, and `McpUpdater.apply()` is hardened.
- **Rules fallback and CI-safe tests:** `delegation_rules._read_default_rules_summary()` falls back to bundled rules, and cross-platform test fixes keep the suite reliable on Windows, macOS, and Linux.
- **3-OS CI and release workflows:** GitHub Actions now test `ubuntu-latest`, `macos-latest`, and `windows-latest` on Python 3.11–3.13 with wheel smoke tests, deterministic `SHA256SUMS.txt` checksums, and optional PyPI trusted publishing on native node24 action majors.

## Upgrade or install

- **pipx / uv (recommended):** `pipx upgrade agy-opencode-delegation-mcp` (or `pipx install agy-opencode-delegation-mcp`), then `agy-opencode setup --force`; alternatively `uv tool upgrade agy-opencode-delegation-mcp` or `uv tool install agy-opencode-delegation-mcp`, then `agy-opencode setup`.
- **From source:** `git pull`, then run `setup.ps1` (Windows PowerShell) or `setup.sh` (macOS/Linux), or run `agy-opencode update` (also `patch.ps1` / `patch.sh` or `opencode_server_control(action="patch")`).
- **Requirements:** Python 3.11+, Git, and OpenCode v2.7.0 (installed automatically if missing). Restart Antigravity after upgrading or installing.
