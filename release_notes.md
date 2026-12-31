# Antigravity-Delegator-MCP v0.5.1

This release bumps the supported OpenCode version to `v2.7.0`, adds automatic model fallbacks with cooldown tracking, lets you set your own delegation rules, and tightens read-only discovery permissions.

## What changed

- **Supported OpenCode version bumped to `v2.7.0`:** The installer, patcher, and defaults now target OpenCode `v2.7.0` instead of `v2.6.7`.
- **Automatic fallback models and rate-limit handoff:** You can set 0 to 3 optional fallback models (empty by default). If your default model hits a rate limit or provider error, the server tries your fallbacks in order. It does not ask or overwrite your saved default. If every model fails, it hands the work back to Antigravity and tells you when to try again.
- **Model setup wizard:** Use `agy-opencode config setup`, `/opencode-models`, or the install/update prompt to pick your default model and optional fallbacks.
- **Per-model UTC cooldown tracking:** When a model gets rate-limited, the server tracks its cooldown window in UTC and skips it on the next run. `opencode_model_settings(action="get")` also checks cooldowns ahead of time so you can see which model is ready before starting work.
- **Custom delegation rules (`/opencode-delegation-rules`):** You can view and edit what Antigravity should and should not delegate. Your rules save to `~/.gemini/config/rules/antigravity-delegation-policy.md`, and the uninstaller removes them when you uninstall.
- **Tighter read-only discovery:** `delegate_discover` now blocks `execute` and `opencode_api` permissions so discovery runs stay read-only.
- **Safer test runs:** Pytest now isolates the settings file so running the test suite will not overwrite your real config at `~/.gemini/config/antigravity-delegation-mcp-settings.json`.

## Upgrade or install

- **Upgrade:** Run `agy-opencode update`, `patch.ps1` / `patch.sh`, or `opencode_server_control(action="patch")`.
- **Fresh install:**
  - Windows (PowerShell): `powershell -ExecutionPolicy Bypass -File .\setup.ps1`
  - macOS / Linux: `chmod +x setup.sh && ./setup.sh`
- **Requirements:** Python 3.11+, Git, and OpenCode `v2.7.0` (installed automatically if missing). Restart Antigravity after upgrading or installing.

> **Note:** macOS and Linux still have limited testing, so let us know if you hit any bugs.
