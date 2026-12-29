# Antigravity-Delegator-MCP v0.5.0

First `v0.x.x` release of **Antigravity-Delegator-MCP** (`agy-opencode-delegation-mcp`) — a persistent, scope-enforced, token-guarded MCP server for delegating multi-file implementation, refactoring, codebase discovery, and test-fix loops from Google Antigravity to an OpenCode executor.

## Highlights

- **Scoped Build & Read-Only Discovery (`delegate_build`, `delegate_discover`)**: Enforces strict Git `target_files` boundaries via the built-in Scope Guard, asserts zero working-tree mutations on discovery runs, and runs automated verification commands before returning structured JSON results.
- **Token Governance & Session Archival**: Streams `/api/event` SSE through `TokenGuard` with secret redaction, `max_output_chars` capping, and a time-gated soft-deadline wrap-up governor (`BudgetPolicy`). Automatically archives full transcripts, tool calls, telemetry, and verification output to `.agents/opencode/` and `.agents/discovery/`.
- **Interactive Pause/Resume**: Forwards OpenCode `permission` and `form` prompts via MCP Elicitation or `status: "needs_input"` + `opencode_reply_interaction` while pausing the wall-clock timer.
- **Multi-Repo, Multi-Session & AGY Swarm Support**:
  - Pooled `opencode serve` daemons on ephemeral ports with in-memory `Basic` auth and a shared `SSEHub` per repository.
  - Per-lane Git worktree isolation (`opencode_worktree_control`) for parallel work on the same repository.
  - Non-blocking background workers (`delegate_spawn`, `delegate_status`, `delegate_await`, `delegate_abort`) and the `opencode-worker` companion subagent for `/swarm`.
- **HarnessAdapter & Managed OpenCode Provisioning**:
  - Introduces the `HarnessAdapter` seam (`src/agy_opencode_mcp/harness/adapter.py`) to prepare for future harnesses.
  - Automatic pure-Python installation and SHA-512 verification of the pinned OpenCode CLI (**v2.6.7**) when no OpenCode binary is detected (zero Node.js/npm required); existing OpenCode installations are detected and tracked without duplication.
  - Shares the global `~/.config/opencode` and `~/.local/share/opencode` profile so credentials configured via `opencode auth login` or `/connect` work seamlessly.
- **Customizable Model Settings (`/opencode-models`)**:
  - Defaults to `opencode/deepseek-v4.1-flash-free` (`$0.00` worker cost).
  - Inspect live models (`opencode_list_models`) and customize the default model and top-3 fallback alternatives via `opencode_model_settings`, `/opencode-models`, or `agy-opencode config` (hot-reloaded immediately with no restart).
- **In-Session Toggle & CLI Controls**:
  - Slash commands: `/opencode-delegation`, `/opencode-delegator-off`, and `/opencode-models`.
  - CLI commands: `agy-opencode status|enable|disable|config|update` (and `agy-opencode-mcp`).
- **Built-In Patcher / Updater**:
  - Update both `mcp` (from GitHub Releases) and `opencode` (pinned to supported version `v2.6.7`) via `patch.ps1` / `patch.sh`, `agy-opencode update`, or `opencode_server_control` (`check_updates` / `patch`).
  - Supports desktop approval window (`--ui window`) with rendered release notes, terminal prompts (`--ui cli`), and MCP Elicitation.
- **Security & Git Hardening**:
  - Rejects `.git` target paths, snapshots Git config/hooks/excludes to detect tampering, and disables hooks during Git operations using a fresh temporary hooks directory.
  - Gates `autoApprove` by MCP Elicitation availability and adds compatibility for Git `< 2.31.0`.

## Requirements & Installation

- **Prerequisites**: Python 3.11+, Git (target workspace must be a Git repository).
- **Supported OpenCode Version**: `v2.6.7` (auto-provisioned if missing).
- **Install**:
  - Windows (PowerShell): `powershell -ExecutionPolicy Bypass -File .\setup.ps1`
  - macOS / Linux: `chmod +x setup.sh && ./setup.sh`
- Restart Antigravity after installation to load the MCP server, companion plugin, and standalone skill.

> **Note:** macOS and Linux support has not yet been extensively tested — feedback and bug reports are welcome.
