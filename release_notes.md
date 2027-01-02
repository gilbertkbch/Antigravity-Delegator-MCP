# Antigravity-Delegator-MCP v0.5.4

This security patch release switches verification subprocesses from an environment denylist to a strict cross-platform allowlist with explicit opt-in passthrough.

## What changed

- **Strict verification environment allowlist:** `_build_verification_env()` in `src/agy_opencode_mcp/verify/runner.py` now copies only a minimal cross-platform baseline allowlist (common locale/runtime variables including `LC_*`, non-secret toolchain/cache paths, and Windows essentials including `USERNAME` so `getpass.getuser()` keeps working) instead of inheriting all host environment variables such as cloud tokens, API keys, and `SSH_AUTH_SOCK`.
- **Explicit opt-in passthrough (`DELEGATION_VERIFY_ENV_PASSTHROUGH`):** Added `verify_env_passthrough` to `ServerConfig` (parsed as a comma-separated list from `DELEGATION_VERIFY_ENV_PASSTHROUGH`) and threaded it through `service.py`, `results.py`, and `runner.py`. Matching is case-insensitive on Windows and case-sensitive on POSIX while preserving original key casing.
- **Defense-in-depth scrubbing:** Even when named in `DELEGATION_VERIFY_ENV_PASSTHROUGH`, `OPENCODE_*` and `DELEGATION_*` variables (case-insensitive) and any variable whose value contains a secret from `extra_secrets` (substring match for secrets of length ≥ 4) are always stripped.
- **Tests and documentation:** Added unit/subprocess coverage for secret exclusion, `PATH`/`USERNAME`/`getpass.getuser()` preservation, passthrough, defense-in-depth scrubbing, config parsing, and case sensitivity in `tests/test_layer3.py`; added `DELEGATION_VERIFY_ENV_PASSTHROUGH` to `_ENV_KEYS` in `tests/test_diagnostics.py`; documented the variable in `README.md`.

## Upgrade or install

- **pipx / uv (recommended once published):** PyPI publishing is planned but not yet available; for now, install the wheel from the GitHub Release or from source. Once available: `pipx upgrade agy-opencode-delegation-mcp` (or `pipx install agy-opencode-delegation-mcp`), then `agy-opencode setup --force`; alternatively `uv tool upgrade agy-opencode-delegation-mcp` or `uv tool install agy-opencode-delegation-mcp`, then `agy-opencode setup`.
- **From source:** `git pull`, then run `setup.ps1` (Windows PowerShell) or `setup.sh` (macOS/Linux), or run `agy-opencode update` (also `patch.ps1` / `patch.sh` or `opencode_server_control(action="patch")`).
- **Requirements:** Python 3.11+, Git, and OpenCode v2.7.0 (installed automatically if missing). Restart Antigravity after upgrading or installing.
