---
name: opencode-add-api
description: Onboard a direct API key (built-in provider or custom OpenAI-compatible endpoint) into the OpenCode harness via a local-only 127.0.0.1 masked browser form or OpenCode CLI, then offer to set the new model as default.
---

# Add Direct API Key to OpenCode Harness (`/opencode-add-api`)

When the user invokes `/opencode-add-api` or asks to add a direct API provider/key in AGY App or AGY CLI, be **explicit and verbal** about each step so the user always knows how their key is handled:

0. **Tell the user upfront before calling any add action:** OpenCode will confirm receipt of the key via `opencode auth list --format json` and then send **one short test prompt** (`Reply with exactly: OK`) to the new model with `opencode run` to check the key works (uses a few tokens). Nothing is accepted until that validation succeeds.
1. **Explain the two local-only options clearly to the user:**
   - **Recommended — Localhost Masked Web Form (`127.0.0.1`):** Opens a one-time local setup page in their browser (`http://127.0.0.1:<port>/setup?token=...`) with a masked password input where they can copy & paste their API key. The key goes directly from their browser to their local OpenCode harness and **never enters chat or leaves their computer**. Works on Windows, macOS, and Linux.
   - **Alternative — OpenCode CLI (`opencode auth login`):** The user can open a terminal, run `opencode auth login` (or open OpenCode and use `/connect`), add their key there, and tell you when done.

2. **Execute the chosen path:**
   - **For the localhost masked web form (default):**
     Tell the user you are opening the local `127.0.0.1` masked API key form in their browser, then call `opencode_manage_provider(action="open_portal")`. If the browser did not auto-open (`browser_opened: false`), display the returned local `portal_url` so they can open it manually.
   - **For the OpenCode CLI alternative:**
     Tell the user to run `opencode auth login` in their terminal and reply once finished. When they confirm, call `opencode_manage_provider(action="verify_cli")` (passing `provider_id` if they named one and optional `model_id` for the test prompt) to reload, confirm receipt via `opencode auth list --format json`, and run the test prompt.
   - **For existing local environment variables (optional shortcut):**
     If the user already has their key in a local environment variable (e.g., `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`), call `opencode_manage_provider(action="import_env", provider_id="...", env_var="...")` — the key is read locally and never enters chat.

3. **Handle validation results:**
   - **On failure (`ok: false`):** report the returned `error` **verbatim** (it is already redacted), note that the key was rolled back / not accepted, and **never ask about setting a default model**.
   - **On success (`ok: true` and `ask_set_default: true`):** proceed to the mandatory default-model confirmation below.

4. **Mandatory Default-Model Confirmation (`ask_question`):**
   - As soon as `opencode_manage_provider` confirms the model is live and validated (`ok: true` and `ask_set_default: true`), **immediately trigger the native `ask_question` tool** asking:
     *"`<provider>/<model_id>` is now live in OpenCode. Would you like to set it as your default delegation model?"*
     with options:
     - `Yes — set as default model`
     - `Add to my top-3 fallback alternatives instead`
     - `No — keep my current default model`
   - If the user chooses **Yes**, call `opencode_model_settings(action="set", default_model={"provider": "<provider>", "id": "<model_id>"})`.
   - If the user chooses **Add to top-3 fallbacks**, call `opencode_model_settings(action="get")` and update `fallback_models` with `opencode_model_settings(action="set", fallback_models=[...])`.
   - Confirm the live update clearly (takes effect immediately, no Antigravity restart needed).

> **CLI Parity:** In a terminal, users can also run `agy-opencode api add` (default local browser form), `agy-opencode api add --from-env <VAR> --provider <id>`, or `agy-opencode api add --mode cli` (optional `--model <id>`). The CLI also prints the upfront test-prompt notice, validates the key with `opencode auth list --format json` plus the test prompt, and exits non-zero with the redacted error on failure.
