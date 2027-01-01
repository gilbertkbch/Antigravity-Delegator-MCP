---
name: opencode-delegation-rules
description: View current delegation rules (including ~/.gemini/config/rules/antigravity-delegation-policy.md) and update global 'What to delegate' / 'What not to delegate' rules via an interactive form with no suggestions.
---

# Inspect & Configure Global Delegation Rules (`/opencode-delegation-rules`)

When the user invokes `/opencode-delegation-rules` or asks to view/edit global delegation rules:

1. **Show current delegation rules first:**
   - Call `opencode_delegation_rules(action="get")` to inspect:
     - The built-in plugin default delegation rules (`default_rules_summary` from `AGENTS.md`).
     - The global user policy rule at `~/.gemini/config/rules/antigravity-delegation-policy.md` (`policy_file`, `policy_exists`, `policy_metadata` including `mcp` and `mcp_version`, and `policy_content`).
   - Display both clearly to the user before prompting for changes:
     - Show the built-in default rules.
     - Show the current global `~/.gemini/config/rules/antigravity-delegation-policy.md` contents (or clearly state that no global policy file exists yet).

2. **Show an interactive form (with NO suggestions):**
   - Call `opencode_delegation_rules(action="form")` to present an interactive form (MCP Elicitation form when supported by the client, otherwise a native desktop form window) asking the user to fill in or leave empty:
     - **What to delegate**
     - **What not to delegate**
   - **Strict rule — NO suggestions:** Do NOT provide example rules, suggested bullet points, presets, or recommended choices anywhere in the form or fallback prompt.
   - If `opencode_delegation_rules(action="form")` returns `form_status == "unavailable"`:
     - Ask the user directly in plain chat to reply with:
       - **What to delegate** (optional — leave empty if none)
       - **What not to delegate** (optional — leave empty if none)
     - Do **not** include any suggested answers or examples.
     - Once the user replies, call `opencode_delegation_rules(action="set", what_to_delegate=..., what_not_to_delegate=...)`.

3. **Show the resulting updated global rule:**
   - When the form is submitted (or `action="set"` completes), display the full resulting `~/.gemini/config/rules/antigravity-delegation-policy.md` content (`policy_content`) to the user, including its frontmatter metadata (`mcp` and `mcp_version`).
   - If the user cancelled or declined the form, confirm that no changes were made.
   - If the user explicitly asks to delete/clear the global policy file and revert strictly to plugin defaults, call `opencode_delegation_rules(action="reset")`.
