---
name: opencode-models
description: Inspect and customize the default delegation model and top-3 fallback alternatives shown in ask_question on rate-limit or model errors when the user invokes /opencode-models or asks to change model settings.
---

# Customize Default & Top-3 Fallback Models (`/opencode-models`)

When the user invokes `/opencode-models` or asks to view/change their default delegation model or top-3 fallback alternatives (in AGY App or AGY CLI):

1. **Inspect current settings and live models:**
   - Call `opencode_model_settings(action="get")` to view the active `default_model` and `fallback_models` (up to 3).
   - Call `opencode_list_models()` to see all models currently available in the OpenCode harness.
2. **Present interactive choices via `ask_question`:**
   - Ask what the user wants to customize:
     - `Change default delegation model`
     - `Customize top-3 fallback alternatives`
     - `Reset to built-in defaults (opencode/deepseek-v4.1-flash-free)`
   - Present the relevant available models from `opencode_list_models` using `ask_question` (the UI automatically includes "Other" so the user can enter any `<provider>/<model_id>`).
3. **Persist & hot-reload immediately:**
   - Call `opencode_model_settings(action="set", default_model=..., fallback_models=...)` (or `action="reset"`).
   - Confirm the updated default model and ordered top-3 fallback list (changes take effect immediately with zero restart required).

> **CLI Parity:** In a terminal, users can also run `agy-opencode config show`, `agy-opencode config set-default <provider>/<id>`, `agy-opencode config set-fallbacks <m1> [m2] [m3]`, or `agy-opencode config reset`.
