---
name: opencode-models
description: Inspect and customize the default delegation model and 0-3 optional ordered automatic fallback alternatives when the user invokes /opencode-models or asks to change model settings.
---

# Customize Default & 0-3 Optional Fallback Models (`/opencode-models`)

When the user invokes `/opencode-models` or asks to view/change their default delegation model or automatic fallback alternatives (in AGY App or AGY CLI):

1. **Inspect current settings and live models:**
   - Call `opencode_model_settings(action="get")` to view the active `default_model` and ordered `fallback_models` (0 to 3, optional, distinct from `default_model`).
   - The same `get` response also reports `active_cooldowns`, `next_available_model`, and `all_models_on_cooldown`; cooldown entries and `retry_at` windows are expressed in UTC.
   - Call `opencode_list_models()` to see all models currently available in the OpenCode harness.
2. **Present interactive choices via `ask_question`:**
   - Ask what the user wants to customize:
     - `Change default delegation model`
     - `Customize automatic fallback alternatives (0 to 3, optional)`
     - `Clear fallback alternatives (hand directly back to Antigravity on rate limit)`
     - `Reset to built-in defaults (opencode/deepseek-v4.1-flash-free)`
   - Present the relevant available models from `opencode_list_models` using `ask_question` (the UI automatically includes "Other" so the user can enter any `<provider>/<model_id>`).
   - Fallbacks are optional (0–3 in priority order). When `default_model` hits a rate limit or usage cap, the MCP server automatically tries configured fallbacks in order (#1 → #2 → #3) without changing `default_model`; if none are configured or all fail, control hands back to Antigravity with an estimated retry/expiry window so it won't delegate again until then.
3. **Persist & hot-reload immediately:**
   - Call `opencode_model_settings(action="set", default_model=..., fallback_models=...)` (or `action="reset"`).
   - `action="set"` clears cooldowns affected by the updated default/fallback selection, and `action="reset"` clears all model cooldowns.
   - Confirm the updated default model and ordered 0-3 fallback list (changes take effect immediately with zero restart required).

> **CLI & Installer/Patcher Parity:** In a terminal, users can also run `agy-opencode config setup` (desktop window or searchable terminal wizard), `patch.ps1 --configure-models` / `patch.sh --configure-models`, `agy-opencode config show`, `agy-opencode config set-default <provider>/<id>`, `agy-opencode config set-fallbacks [m1] [m2] [m3]` (or `--clear` / `none`), or `agy-opencode config reset`.
