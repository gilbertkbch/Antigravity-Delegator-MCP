<div align="center">

<h1>Antigravity-Delegator-MCP</h1>
<h2>AGY commands: /opencode-delegation &bull; /opencode-delegator-off &bull; /opencode-models &bull; /opencode-delegation-rules</h2>

<h3><em>Cut Antigravity Tokens Usage by Delegating to Opencode Executor</em></h3>
<h3><em>Added Executor Scope &amp; Token Governance</em></h3>

<p>
  <img src="https://img.shields.io/badge/HOST-GOOGLE%20ANTIGRAVITY-8E24AA?style=for-the-badge" alt="Host: Google Antigravity" />
  <img src="https://img.shields.io/badge/EXECUTOR-DEEPSEEK%20V4.1%20FLASH%20FREE-4E6EF2?style=for-the-badge" alt="Executor: Opencode" />
  <img src="https://img.shields.io/badge/GOVERNANCE-GIT%20SCOPE%20GUARD%20%E2%80%A2%20TOKEN%20GUARD-00C853?style=for-the-badge" alt="Governance: Git Scope Guard and Token Guard" />
  <br />
  <img src="https://img.shields.io/badge/PROTOCOL-MCP%20STDIO-0066CC?style=for-the-badge" alt="Protocol: https://py.sdk.modelcontextprotocol.io/" />
  <img src="https://img.shields.io/badge/PYTHON-3.11%2B-FFC107?style=for-the-badge" alt="Python 3.11+" />
  <br />
  <a href="https://github.com/gilbertkbch/Antigravity-Delegator-MCP">https://github.com/gilbertkbch/Antigravity-Delegator-MCP</a>
</p>

</div>

<br />

| Built-in Scope Guard & Verification | Opencode Free Executor Tier | Autonomous Daemon & Archival |
| :---: | :---: | :---: |
| Enforces strict git `target_files` boundaries, read-only discovery, and automated test verification before returning | Defaults to `opencode/deepseek-v4.1-flash-free` [`$0.00` cost], cutting total AGY tokens usage | `opencode serve` on an ephemeral port with in-memory auth, streams via `TokenGuard`, and archives to `.agents/opencode` |

[![CI](https://github.com/gilbertkbch/Antigravity-Delegator-MCP/actions/workflows/ci.yml/badge.svg)](https://github.com/gilbertkbch/Antigravity-Delegator-MCP/actions/workflows/ci.yml)

> **Cross-platform support:** CI runs the test suite and wheel smoke tests on `ubuntu-latest`, `macos-latest`, and `windows-latest`.

---

## Benchmark Results: AGY Only vs. AGY + OpenCode Delegation

Setup in **token_usage_comparison** is used to test token usage. Antigravity was run against the same prompt and stub codebase in the **token_usage_comparison** folder in two isolated setups:
1. **AGY Only:** `opencode-delegation` skill disabled; Antigravity authored all code directly.
2. **AGY + OpenCode:** `opencode-delegation` skill and MCP enabled; Antigravity delegated all code authoring via `delegate_build` and verified the output.

- **Task (`jlq` CLI package):** Implement `jlq/resolve.py`, `jlq/expr.py`, and `jlq/cli.py` (nested field/index resolution, `or`/`and` filter parser with strict JSON type semantics, JSONL streaming CLI with `--filter`, `--project`, `--format json|lines`, and exit-code `2` error handling) without modifying `test_jlq.py` or `jlq/__main__.py`.
- **Verification:** `python test_jlq.py` (21 end-to-end CLI tests).
- **Models:** Host `Gemini 4 Hydrogen (Medium)` | Executor `opencode/deepseek-v4.1-flash-free`.

### Antigravity Host Token Usage

| Metric | AGY Only | AGY + OpenCode | Savings |
|---|---:|---:|---:|
| **Verification (`test_jlq.py`)** | `21 / 21` passed | `21 / 21` passed | - |
| **AGY LLM Turns** | `10` | `6` | **`-40.0%`** (`-4`) |
| **AGY Input (uncached)** | `44,347` | `33,309` | **`-24.9%`** (`-11,038`) |
| **AGY Cache Read** | `226,720` | `100,997` | **`-55.5%`** (`-125,723`) |
| **AGY Output** | `11,086` | `3,456` | **`-68.8%`** (`-7,630`) |
| **AGY Total (excl. cache read)** | `55,433` | `36,765` | **`-33.7%`** (`-18,668`) |
| **AGY Total (incl. cache read)** | `282,153` | `137,762` | **`-51.2%`** (`-144,391`) |
| **OpenCode Worker Cost** | `N/A` | **`$0.00`** | **Free** |
| **Wall-Clock Duration** | `~1m 16s` | `~2m 04s` | `+48s` |

- **Host token savings at $0 worker cost:** Delegation cut AGY output tokens by 68.8%, uncached total by 33.7%, and total tokens including cache reads by 51.2% while incurring $0.00 on the OpenCode worker using Deepseek V4.1 Flash Free (other models may incur cost).
- **Latency trade-off:** Delegation added ~48s of end-to-end latency (`~1m 16s` vs. `~2m 04s`) from MCP dispatch and subagent reasoning, making it best suited for multi-file implementations, refactors, and iterative test-fix loops.
- **Caveat:** same experiment is done on one-line changes, it shows ~10-20% token usage increase when forced to delegate, due to passing context and receiving results from the MCP Server.

<details>
<summary>OpenCode Worker Token Breakdown</summary>

| Worker Metric (`opencode/deepseek-v4.1-flash-free`) | Value |
|---|---:|
| Input (uncached) | `17,024` |
| Cache Read | `98,176` |
| Output | `3,727` |
| Reasoning | `4,630` |
| **API Cost** | **`$0.000000`** |

</details>

## Architecture Overview

<details>
<summary>Architectural Diagram and Breakdown Details</summary>

```mermaid
flowchart TB
    subgraph HOST["Antigravity Host"]
        SKILL["Companion Skill / Plugin"]
        CFG["mcp_config.json"]
    end

    subgraph MCP["agy-opencode-mcp - stdio MCP server"]
        L2["Layer 2: Delegation Contract, Scope Guard, Verification Runner"]
        L3["Layer 3: TokenGuard, Markdown Archival"]
        L1["Layer 1: Daemon Manager"]
    end

    subgraph OC["opencode serve"]
        API["HTTP/SSE /api/event"]
        SQL[("SQLite sessions")]
        MODELS["Model Providers"]
    end

    subgraph REPO["Target Git Repo"]
        WORK["Tracked source files"]
        ARCH[".agents/opencode"]
    end

    SKILL -.->|"guides delegation"| L2
    CFG -->|"stdio JSON-RPC work order"| L2
    L2 -->|"validated, scope-checked dispatch"| L1
    L1 -->|"authenticated HTTP + SSE"| API
    API --> SQL
    SQL --> MODELS
    API -->|"edits applied by agent"| WORK
    API -.->|"token stream"| L3
    L3 -->|"markdown transcript"| ARCH
    L3 -->|"structured JSON result"| SKILL
```

- **Runtime Substrate (`src/agy_opencode_mcp/daemon/`)**
  - Spawns and monitors a persistent `opencode serve --port 0 --hostname 127.0.0.1` daemon on an ephemeral OS-assigned port.
  - Keeps OpenCode's ephemeral `Basic` auth password in memory only.
- **Output Governance (`src/agy_opencode_mcp/stream/`, `session/`)**
  - Streams `/api/event` SSE through `TokenGuard`: suppresses verbose tool dumps mid-stream, emits rate-limited `notifications/progress` when `progressToken` is set, forwards OpenCode `permission.asked` / `form.created` interactions to Antigravity (via MCP Elicitation or `needs_input` + `opencode_reply_interaction` pause/resume while pausing `wall_clock_s`), redacts secrets, and enforces `max_output_chars` (default `10000`).
  - Returns structured JSON (`{status, session_id, files_changed, scope_violations, verification_results, token_usage, telemetry, summary, artifact_path}`) and archives full transcripts, tool calls, cost, telemetry, and verification output to `.agents/opencode/sessions/<session_id>.md` (and `.agents/discovery/<timestamp>_<session_id>.md`).
  - Wraps worker prompts with static hygiene rules (harness-owned verification, read/edit batching, OS-aware shell syntax) and applies a time-gated soft-deadline wrap-up governor (`BudgetPolicy`) before `wall_clock_s` expires, returning `status: "partial"` (or `verification_failed` with `telemetry.wrapup: true`) instead of losing work to a hard timeout. `telemetry` reports `peak_context_tokens`, `session_turns`, `recommend_fresh_session`, `worker_elapsed_s`, `verification_elapsed_s`, and `wrapup`.

</details>

---

## Delegation Toggle & Slash Commands

- **`/opencode-delegation`** — the standalone skill at [`src/agy_opencode_mcp/assets/skills/antigravity-delegation-mcp/SKILL.md`](src/agy_opencode_mcp/assets/skills/antigravity-delegation-mcp/SKILL.md) (frontmatter keeps `name: opencode-delegation` so the `/opencode-delegation` command continues to work). Its Step 0 auto-enable is conditional: it only calls `opencode_server_control(action="enable")` (plus `agy plugin enable antigravity-delegation-mcp` if the companion plugin is disabled) when the `delegate_build` / `delegate_discover` tools are missing/disabled or when the user explicitly asks to turn delegation on. When toggled on, it replies with the exact wording: `Opencode delegate has been successfully turned on.` It does not re-enable when the delegation tools are already enabled and available.
- **`/opencode-delegator-off`** — the companion plugin skill at [`src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/opencode-delegator-off/SKILL.md`](src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/opencode-delegator-off/SKILL.md). It calls `opencode_server_control(action="disable")`, disables the plugin with `agy plugin disable antigravity-delegation-mcp` (or `agy-opencode disable`), and replies with `Opencode delegate has been successfully turned off.`
- **`/opencode-models`** — the companion plugin skill at [`src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/opencode-models/SKILL.md`](src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/opencode-models/SKILL.md). Inspects live models and lets you customize your default delegation model and 0–3 optional ordered automatic fallback alternatives (persisted in `~/.gemini/config/antigravity-delegation-mcp-settings.json`, hot-reloaded with zero restart).
- **`/opencode-delegation-rules`** — the companion plugin skill at [`src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/opencode-delegation-rules/SKILL.md`](src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/skills/opencode-delegation-rules/SKILL.md). Shows current delegation rules (built-in defaults and `~/.gemini/config/rules/antigravity-delegation-policy.md`), presents an interactive no-suggestion form (`What to delegate` / `What not to delegate`, either optional), writes `~/.gemini/config/rules/antigravity-delegation-policy.md` with MCP + version metadata, and displays the updated global rule.

Equivalent CLI controls are available through both `agy-opencode` and `agy-opencode-mcp`:

```powershell
agy-opencode status [--json]            # show enabled state, state file, PID file, and PID liveness
agy-opencode enable                     # persist enabled=true and run `agy plugin enable antigravity-delegation-mcp`
agy-opencode disable                    # persist enabled=false, clean up daemon PID, disable the plugin
agy-opencode config setup|show|set-default|set-fallbacks|reset
agy-opencode update [--configure-models] [--skip-model-setup]
agy-opencode doctor [--directory PATH] [--live] [--bundle OUT.zip] [--json]
agy-opencode logs [--source server|daemon|all] [--tail N] [--path] [--json]
agy-opencode setup [installer options]  # wheel-safe bundled installer/setup
agy-opencode uninstall [installer options]  # remove MCP, plugin, skill, and managed runtime
agy-opencode-mcp serve|status|enable|disable|update|config|doctor|logs|setup|uninstall
```

The toggle is persisted in `~/.gemini/config/agy-opencode-state.json` (override with `DELEGATION_STATE_FILE`).

---

## Prerequisites & Setup

### 1. Recommended: Zero-Clone / Decoupled Install (`pipx` / `uv`)

> **Note:** Publishing to PyPI is planned but not yet available. Until then, install the wheel from [GitHub Releases](https://github.com/gilbertkbch/Antigravity-Delegator-MCP/releases) or install from source (see [From Source](#2-from-source-setupps1--setupsh)).

Install the published package as a standalone tool and register it with Antigravity without cloning this repository:

```bash
# Recommended: pipx
pipx install agy-opencode-delegation-mcp
agy-opencode setup

# Alternative: uv
uv tool install agy-opencode-delegation-mcp
agy-opencode setup
```

`agy-opencode setup` is wheel-safe: it uses bundled plugin and skill assets from the installed package, registers the MCP server, installs the companion plugin and standalone skill, and keeps the runtime decoupled from any Git checkout. Use `agy-opencode uninstall` to reverse it.

### 2. From Source (`setup.ps1` / `setup.sh`)

Clone the repository and run the launcher from the repository root, then follow the steps below.

#### Step 1: Bundled OpenCode Harness (Automatic — No Separate Install Required)

OpenCode lives behind the `HarnessAdapter` seam (`src/agy_opencode_mcp/harness/adapter.py`), preparing the server for future Codex and Claude Code harnesses. During installation:

- **If NO OpenCode is detected on your machine:** `setup.py` automatically downloads and SHA-512 verifies the latest supported OpenCode binary (**v2.7.0**, read from `[tool.agy_opencode_mcp].supported_opencode_version` in [`pyproject.toml`](pyproject.toml)) using pure Python (zero Node.js/npm required; supports Windows, macOS, and Linux) into `~/.gemini/runtime/antigravity-delegation-mcp/opencode/`, and stores its path in `~/.gemini/config/antigravity-delegation-mcp-settings.json`.
- **If OpenCode is ALREADY installed on your machine:** `setup.py` does **not** install a duplicate copy; it stores the detected binary location so the patcher can update it, and runs the patcher check on first installation to verify it meets the latest supported version (**v2.7.0**).
- **Shared global OpenCode profile & API keys:** Both managed and user-installed OpenCode binaries share `~/.config/opencode` and `~/.local/share/opencode` so existing credentials work seamlessly. If an API key needs to be added, do so directly in OpenCode using the `opencode` command (for example, run `opencode auth login` or launch `opencode` and use `/connect`).

#### Step 2: Initiate Git Repo in Your Working Directory

The MCP expects the working directory to be a git repo to be working correctly. If it is not git repo, unexpected behavior may occur and skills may be rendered unusable.

#### Step 3: Run the Installer

Requires Git and Python 3.11+ (or pass `--install-prerequisites` on Windows/macOS). Run from the repository root after Step 1:

```powershell
# Windows (PowerShell)
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```

```bash
# macOS / Linux
chmod +x setup.sh && ./setup.sh
```

The default install is decoupled from the repository: setup creates a non-editable managed runtime virtual environment at `~/.gemini/runtime/antigravity-delegation-mcp/venv` (override with `DELEGATION_RUNTIME_VENV_DIR`), so the installed MCP server survives repository moves and updates. Pass `--editable` (or `--dev`) to use the repo-local `.venv` in editable mode instead, or `--venv-dir <path>` to target a specific directory. The same installer is bundled inside the installed package with its plugin/skill assets, so `agy-opencode setup` / `agy-opencode-mcp setup` works from a wheel without a Git checkout.

The installer verifies Git and Python 3.11+, creates the managed runtime venv (or the repo `.venv` for `--editable`/`--dev`), installs the package, checks the OpenCode CLI against the supported **v2.7.0** pin, registers the MCP server in `~/.gemini/config/mcp_config.json`, installs the companion plugin to `~/.gemini/config/plugins/antigravity-delegation-mcp/` (`plugin.json`, `rules/AGENTS.md`, the `opencode-delegator-off`, `opencode-models`, and `opencode-delegation-rules` skills, and the `agents/opencode-worker.md` subagent definition), and installs the standalone [`antigravity-delegation-mcp` skill](src/agy_opencode_mcp/assets/skills/antigravity-delegation-mcp/SKILL.md) to `~/.gemini/config/skills/antigravity-delegation-mcp/`. Requires `--force` (with automatic backup) to overwrite conflicting entries, and `--dry-run` reports planned changes without writing files or prompting on stdin. Hidden path overrides (`--config-path`, `--plugin-dir`, `--skill-dir`, `--settings-file`, `--managed-opencode-dir`, `--venv-dir`) are available for isolated installs and tests.

**Pinned OpenCode installer behavior:**
- The installer reads `supported_opencode_version` (`v2.7.0`) from `pyproject.toml`.
- If NO OpenCode binary is detected, the installer automatically downloads and SHA-512 verifies the platform binary into `~/.gemini/runtime/antigravity-delegation-mcp/opencode/` (pure Python, zero Node/npm required) and stores its path in `~/.gemini/config/antigravity-delegation-mcp-settings.json`.
- If an existing OpenCode binary is detected, its path is stored for the patcher and the first-install patcher check verifies it against `v2.7.0`. If older, it asks for permission first (unless `--yes`) before upgrading; equal or newer versions are left untouched; unreadable versions warn to reinstall `v2.7.0`. `--dry-run` only previews actions without writing files.

Options:
- `--editable`: install into the repo-local `.venv` in editable mode (development).
- `--dev`: install into the repo-local `.venv` in editable mode with development dependencies.
- `--venv-dir <path>`: override the target virtual environment directory.
- `--dry-run`: preview planned changes without writing files or waiting on stdin.
- `--target-repo /path/to/repo`: append recommended `.gitignore` entries to a Git repo (repeatable).
- `--install-prerequisites`: install missing Git/Python via `winget` (Windows) or Homebrew (macOS) (managed OpenCode provisioning is pure Python and needs no Node.js/npm).
- `--recreate-venv`: replace the existing managed runtime venv or repository `.venv`.
- `--timeout-seconds <seconds|-1>`: set Antigravity's MCP tool-call `timeoutSeconds` in `mcp_config.json` (default: `3600`; pass `-1` for no timeout).
- `--force`: overwrite conflicting MCP config, companion plugin, or standalone skill files (creates a backup).
- `--skip-opencode`: skip checking, installing, or upgrading the OpenCode CLI entirely.
- `--skip-model-setup`: skip interactive default & fallback model configuration.
- `--model-ui auto|window|cli`: UI mode for interactive model setup (default: `auto`).
- `--yes`: approve OpenCode CLI installation/upgrade and other permission-gated prerequisite actions without prompting.

Example: `./setup.sh --dev --target-repo /path/to/target-repo`

> **Target repository `.gitignore`:** If you didn't pass `--target-repo` (or add a new target repo later), add `.agents/opencode/` and `.agents/discovery/` to that repo's `.gitignore` so session archives aren't tracked. (`v0.4.0` no longer writes `.opencode-serve.pid`; managed worktrees, file leases, and archive locks live under the repository's `.git` directory and are never tracked. Legacy `.opencode-serve.pid` entries are still cleaned by `uninstall.py`.)

**Restart Antigravity after setup to load the MCP server, companion plugin, and standalone skill.**

> **Upgrading from `v0.3.0`:** `git pull` alone updates the Python package (editable install picks up the new modules), but the installed companion plugin (`~/.gemini/config/plugins/antigravity-delegation-mcp/`, now including `agents/opencode-worker.md`) and standalone skill (`~/.gemini/config/skills/antigravity-delegation-mcp/`) live outside the repo and must be refreshed by rerunning the installer with `--force` (for example `./setup.sh --force`; repeat any previous `--timeout-seconds` / `--target-repo` flags). `--force` backs up the replaced plugin/skill directories automatically. Restart Antigravity afterwards.

---

## Uninstalling

Reverse the installation from the repository root. Requires Git only when using `--target-repo`, and Python 3.11+.

```powershell
# Windows (PowerShell)
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
```

```bash
# macOS / Linux
chmod +x uninstall.sh && ./uninstall.sh
```

By default the uninstaller removes the MCP server registration from `~/.gemini/config/mcp_config.json` (reverting its `timeoutSeconds` setting as well), deletes the companion plugin at `~/.gemini/config/plugins/antigravity-delegation-mcp/`, deletes the standalone skill at `~/.gemini/config/skills/antigravity-delegation-mcp/`, deletes the persisted delegator state file at `~/.gemini/config/agy-opencode-state.json`, deletes the persisted settings file at `~/.gemini/config/antigravity-delegation-mcp-settings.json`, deletes MCP-managed global delegation policy rules under `~/.gemini/config/rules/` (including `antigravity-delegation-policy.md` and any rule file tagged with `mcp: antigravity-delegation-mcp` metadata while preserving unrelated user rules), deletes Antigravity's cached MCP schema directory at `~/.gemini/antigravity/mcp/antigravity-delegation-mcp/`, removes the runtime directory at `~/.gemini/run/antigravity-delegation-mcp/`, removes the MCP-managed runtime virtual environment at `~/.gemini/runtime/antigravity-delegation-mcp/venv` (skipped with a warning while uninstalling from inside that venv; run from an external Python or delete the folder afterward), removes rotated runtime logs under `~/.gemini/runtime/antigravity-delegation-mcp/logs` unless `--keep-logs` is passed, and removes **ONLY** the MCP-installed OpenCode binary inside `~/.gemini/runtime/antigravity-delegation-mcp/opencode/` (never touching any OpenCode binary the user installed separately elsewhere on the machine, and never deleting `~/.config/opencode` or `~/.local/share/opencode`). The wheel-safe equivalent is `agy-opencode uninstall` (or `agy-opencode-mcp uninstall`). It also cleans up legacy previous-version installations: the `agy-opencode-delegation` MCP server registration (and its `~/.gemini/antigravity/mcp/agy-opencode-delegation/` cache), the `opencode-delegation` companion plugin and standalone skill folders (`~/.gemini/config/plugins/opencode-delegation/` and `~/.gemini/config/skills/opencode-delegation/`), and the `agy-opencode` runtime folder (`~/.gemini/run/agy-opencode/`). Legacy cleanup only targets default locations, and unrelated `mcpServers` entries, other top-level `mcp_config.json` keys, and unrelated plugin/skill/runtime folders are preserved. An existing MCP configuration is backed up before it is modified. Owner manifests under `~/.gemini/run/antigravity-delegation-mcp/` are removed by the MCP server on clean shutdown; if the server exited uncleanly, run `agy-opencode disable` before uninstalling to reap stale manifests and their orphaned `opencode serve` daemons. Hidden overrides (`--config-path`, `--plugin-dir`, `--skill-dir`, `--state-file`, `--settings-file`, `--rules-dir`, `--mcp-cache-dir`, `--runtime-dir`, `--managed-opencode-dir`, `--managed-venv-dir`, `--log-dir`) are available for isolated uninstalls and tests.

Options:
- `--dry-run`: preview removals without writing files (no backups, deletions, or directory creation).
- `--keep-logs`: keep the rotated runtime log directory under `~/.gemini/runtime/antigravity-delegation-mcp/logs`.
- `--target-repo /path/to/repo`: remove the recommended `.gitignore` entries added by setup (repeatable); unrelated entries and the file's existing CRLF/LF line endings are preserved.
- `--remove-venv`: also delete the repository `.venv` and `src/agy_opencode_delegation_mcp.egg-info` (only when explicitly passed).
- `--install-prerequisites`: allow the launcher to install a missing Python 3.11+ via `winget` (Windows) or Homebrew (macOS).

Example: `./uninstall.sh --target-repo /path/to/target-repo --remove-venv`

**Restart Antigravity after uninstalling to apply removal of the MCP server, companion plugin, and standalone skill.**

---

## Updating (Patcher)

The patcher updates both patchable components: `mcp` (this repository / MCP package) and `opencode` (the OpenCode CLI). It can run from the repository launchers, the `agy-opencode` CLI, or MCP.

### Launchers and CLI

```powershell
# Windows (PowerShell) — launcher for scripts/patch.py
powershell -ExecutionPolicy Bypass -File .\patch.ps1 [--check] [--ui window|cli] [--component mcp|opencode] [--json]
```

```bash
# macOS / Linux
chmod +x patch.sh && ./patch.sh [--check] [--ui window|cli] [--component mcp|opencode] [--json]
```

```powershell
agy-opencode update [options]
```

- `--ui window|cli`: approval surface (default `window`; `cli` prompts in the terminal).
- `--check`: only check versions and report the update plan (writes the update cache; no mutations).
- `--yes`: approve all available updates without prompting (`AutoApproveInteractor`).
- `--dry-run`: preview update actions without mutating installed components.
- `--component mcp|opencode`: limit checking/updating to one component (repeatable; default both).
- `--json`: emit the machine-readable update plan/result JSON.
- `--force-prompt`: show the approval UI even when all components are up to date.

Examples: `agy-opencode update --check --json`, `agy-opencode update --ui cli --component mcp`, `agy-opencode update --dry-run --component opencode`, `agy-opencode update --yes`.

**Wheel installs (`pipx` / `uv`):** the package manager owns the tool environment upgrade, and `agy-opencode setup --force` then refreshes the installed MCP registration, companion plugin, and standalone skill:

```bash
pipx upgrade agy-opencode-delegation-mcp
agy-opencode setup --force

# or
uv tool upgrade agy-opencode-delegation-mcp
agy-opencode setup --force
```

- **`mcp` component:** checks the latest GitHub release for `gilbertkbch/Antigravity-Delegator-MCP` (override with `DELEGATION_MCP_GITHUB_REPO`). For a Git checkout it fetches tags and fast-forwards/checks out the release tag; a dirty working tree is refused without stashing or modifying user changes. Non-git installs fall back to the HTTPS release archive (GitHub hosts only, path-traversal-safe extraction). It then runs `scripts/setup.py --force` and reports `restart_required: true`.
- **`opencode` component (supported-version-only):** no npm registry HTTP lookup is performed. The target is the supported version **v2.7.0** from `pyproject.toml` (override with `DELEGATION_SUPPORTED_OPENCODE_VERSION`, normalized without a leading `v`). The checker compares the detected `opencode --version` strictly: **only when the detected version is valid and strictly lower than the supported version** (`detected < supported`) does it mark an update available and, after approval, drain/stop repo-owned `opencode serve` daemons recorded in `~/.gemini/run/antigravity-delegation-mcp/` (and legacy `~/.gemini/run/agy-opencode/`) and run `opencode upgrade <version>` (with `shell=False` and no npm fallback), then verify `opencode --version`. Equal or newer versions do nothing. If the installed version is missing, empty, or unreadable, detection is treated as an error: no automatic upgrade is attempted and a warning instructs the user to reinstall OpenCode v2.7.0.
- **Desktop approval window (`--ui window`):** the Software Update dialog lists each available component with pre-checked checkboxes and loads its Release notes from the latest published GitHub Release description (Markdown body) of `gilbertkbch/Antigravity-Delegator-MCP`. Headings, bullet lists, **bold** text, and `inline code` are rendered in a scrollable, read-only pane, with a clickable `View release on GitHub` link when the release URL is available. For `opencode` (which tracks the pinned supported version and has no GitHub release notes), the pane shows a short informational note about the `opencode upgrade <version>` action instead. The dialog offers only **Upgrade** and **Cancel** buttons, and **Upgrade** is disabled while every checkbox is unchecked.

### MCP control

`opencode_server_control` supports:

- `action="check_updates"` — check the selected `components` (`["mcp"]`, `["opencode"]`, or both) and return the update plan (also cached).
- `action="patch"` — check, approve, and apply updates. Parameters: `ui="auto"|"window"|"elicitation"`, `components`, `dry_run`, `confirm`. With `ui="auto"` and no MCP Elicitation support, it returns `{needs_approval: true, plan}` so the agent can ask the user and re-call with `confirm=true`. Patching `mcp` drains pooled daemons before applying; MCP updates require an MCP server restart.
- Startup update checks are enabled by `DELEGATION_AUTO_CHECK_UPDATES=true` and reuse the cache at `DELEGATION_UPDATE_CACHE_FILE` (default `~/.gemini/config/antigravity-delegation-mcp-updates.json`) for `DELEGATION_UPDATE_CHECK_INTERVAL_S` seconds (default `86400`); `status` surfaces any cached `updates_available`.

### ApprovalInteractor seam and version rules

- The patcher core (`src/agy_opencode_mcp/patcher/`) is UI-agnostic and imports neither `tkinter` nor `mcp`. Approval is a decoupled seam: sync `ApprovalInteractor.request_approval(plan) -> ApprovalDecision` and async `AsyncApprovalInteractor` in `patcher/interfaces.py`, implemented by `TkApprovalWindow`, `CliApprovalInteractor`, `McpElicitationInteractor`, and `AutoApproveInteractor`. Any interactor (or future UI) drives the same `PatcherService`: cancel/decline performs zero mutations, partial component selection is honored, a failure in one updater is isolated (`partial_failure`) while remaining components continue, and dry-run never mutates.
- **Mandatory version edge cases:** for the supported-version-only OpenCode checker, the target is always the pinned supported version (`v2.7.0` from `pyproject.toml`, override `DELEGATION_SUPPORTED_OPENCODE_VERSION`). A valid detected version strictly lower than the supported version (`detected < supported`) marks an update available and uses `opencode upgrade <version>`; equal or newer versions do nothing. A missing, blank, or unreadable installed version (or an unreadable supported target) is a detection error that performs no automatic upgrade and returns a warning instructing you to reinstall OpenCode v2.7.0. Generic release-tag comparisons remain strict SemVer (leading `v` and build metadata ignored, release > prerelease) and never downgrade.

---

## Troubleshooting & Diagnostics

Diagnostics, log tailing, and retention are first-class CLI workflows (also reachable through `agy-opencode-mcp`):

```powershell
agy-opencode doctor [--directory PATH] [--live] [--bundle OUT.zip] [--json]
agy-opencode logs [--source server|daemon|all] [--tail N] [--path] [--json]
```

- **`doctor`** runs eight offline checks — `python_runtime`, `git_environment`, `mcp_config`, `plugin_and_skill`, `state_and_settings`, `opencode_binary`, `runtime_hygiene` (stale owner manifests, leases, worktrees), and `logs_and_archives` — and reports `pass`/`warn`/`fail` with remediation hints. Exit code is `0` when no check fails and `1` otherwise. `--live` adds a `live_opencode_probe` that reaches the daemon and verifies the effective default model is advertised; `--json` emits machine-readable output.
- **`--bundle OUT.zip`** exports a sanitized diagnostic ZIP (`doctor.json`, `server.log.txt`, `daemon.log.txt`, `settings.json`, `state.json`, `mcp_config_entry.json` with secret env keys redacted, and `manifests.json`).
- **`logs`** prints sanitized tails from `server.log` and/or `daemon.log` (`--path` prints only resolved paths; `--json` returns structured JSON).
- **Rotating sanitized logging:** the server and managed daemons log to `~/.gemini/runtime/antigravity-delegation-mcp/logs/` (`server.log`/`daemon.log`) through cross-process-locked, size-rotated handlers; every record is secret-redacted, nothing is written to stdout, and the log directory is capped via `DELEGATION_LOG_MAX_TOTAL_BYTES`.
- **Conversation archive retention:** `.agents/opencode/sessions/` and `.agents/discovery/` archives are pruned by age (`DELEGATION_ARCHIVE_MAX_AGE_DAYS`) and total size (`DELEGATION_ARCHIVE_MAX_TOTAL_BYTES`), protecting the archive just written, clearing stale archive locks, and truncating oversized tool output to `DELEGATION_ARCHIVE_MAX_TOOL_OUTPUT_CHARS`.
- **Verification command policy:** by default verification commands are tokenized and executed without a shell. Set `DELEGATION_VERIFY_ALLOW_SHELL=true` only when pipelines/chaining are intentionally required, or use `DELEGATION_VERIFY_ALLOWED_COMMANDS` (comma-separated executable allowlist) to restrict direct executables; the two options are mutually exclusive. Verification commands run with a minimal allowlisted environment; use `DELEGATION_VERIFY_ENV_PASSTHROUGH` (comma-separated extra variable names) to opt in additional variables explicitly. `OPENCODE_*`, `DELEGATION_*`, and variables containing ephemeral secrets are always stripped.

---

## Exposed MCP Tools

| Tool | Purpose |
|---|---|
| `delegate_build` | Execute a scoped mutating work order (`objective`, `target_files`, `verification`, optional `session_id`, `isolation` = `auto`/`worktree`/`shared`, `base_ref`, `worktree_id`). |
| `delegate_discover` | Run isolated, read-only codebase exploration (permission-enforced, asserts zero working-tree mutations). |
| `opencode_list_models` | List available OpenCode models and providers alongside the active `default_model` and configured top-3 `fallback_models`. |
| `opencode_model_settings` | Read (`get`), customize (`set`), or `reset` the persisted default delegation model and top-3 fallback alternatives (hot-reloaded immediately without restart). |
| `opencode_server_control` | Check daemon `status` (targeted `daemon` + all pooled `daemons`), force `restart_daemon` (restarts the `opencode.exe` daemon, not the MCP server), `abort` a running `session_id`, toggle delegation tools with `enable` / `disable` (`scope="session"` default or `"global"`), check for updates with `check_updates`, or apply updates with `patch` (`ui="auto"\|"window"\|"elicitation"`, `components`, `dry_run`, `confirm`). |
| `opencode_reply_interaction` | Submit a user's reply (or cancellation) to a pending OpenCode `permission` or `form` interaction surfaced via `status: "needs_input"` and resume the paused turn (synchronous turns or background workers; `wait=False` default, `wait=True` blocks until the worker finishes or pauses again). |
| `opencode_worktree_control` | `list`, `diff`, `merge` (`strategy="merge"\|"squash"\|"cherry-pick"`), or `cleanup` managed per-lane Git worktrees under `<git-common-dir>/antigravity-delegation-mcp-worktrees/`. |
| `delegate_spawn` | Launch a non-blocking background worker (`mode="build"\|"discover"`, build defaults to `isolation="worktree"`, optional `name`/`parent_session_id`) and return its `worker_id` immediately. |
| `delegate_status` | Non-blocking snapshot of swarm workers (`state`, `session_id`, `directory`, `isolation`, `latest_breadcrumb`, `elapsed_s`, `pending_interaction`, `result`). |
| `delegate_await` | Block until `mode="any"` or `mode="all"` (default) workers finish or any worker hits `needs_input` (~30s progress heartbeats, `timeout_s=600` default). |
| `delegate_abort` | Cancel a background worker by `worker_id`, abort its OpenCode session, and release its lease/daemon references. |

> **Targeting & model defaults:** Pass `directory` (absolute git repo root) whenever the target repo differs from the server's working directory. Omitting `model` uses your persisted default model (initial default `opencode/deepseek-v4.1-flash-free`); on rate-limit, quota, or model errors, the server automatically cascades through your configured 0–3 optional fallback alternatives (#1 → #2 → #3) without prompting and without changing your active default. If no fallbacks are set or all fallbacks fail, control hands back to Antigravity (AGY) with the rate-limit details and estimated retry/expiry window so it won't delegate again until then. Configure default and fallback models during installation (`setup.ps1`/`setup.sh`), through the patcher (`patch.ps1 --configure-models`), via `agy-opencode config setup`, or in chat via `/opencode-models`. Omitting `model.variant` (or passing `default`) defaults to `high` reasoning if advertised.

### Background Swarm & Shared SSE Hub (`v0.4.0`)

- Each `DaemonManager` owns one `SSEHub` that multiplexes a single `GET /api/event` stream across all sessions/turns for that repo, routing events strictly by `sessionID` (session-less events are handled centrally and never cross-contaminate guards). Hub subscribers do not open extra SSE sockets or increment `active_turns`. `SSEHub.connected_event` lets 2nd+ subscribers connect immediately, and turn streams consume the hub through `hub.subscription(...)` so unsubscribing (and idle hub shutdown) runs deterministically when a turn finishes.
- `delegate_spawn` runs workers concurrently up to `DELEGATION_MAX_CONCURRENT_WORKERS` (default `8`); extra workers queue in `state="queued"`. Paused (`needs_input`) workers keep their file lease and daemon paused reference without blocking sibling workers.
- `parent_session_id` maps to OpenCode `parentID` only when the parent shares the worker's working tree; cross-tree parents are omitted with a `parent_link_note` because OpenCode relocates children to the parent's directory.
- Disabling delegation aborts all active/paused workers (`abort_all`) before draining and stopping daemons; re-enabling allows spawning again. Full shutdown (`shutdown`) runs only on MCP lifespan teardown.

---

## Configuration Reference


| Environment Variable | Default | Description |
|---|---|---|
| `OPENCODE_BIN` | auto-detected | Explicit path to the `opencode` executable (`.exe`/`.cmd`/binary). |
| `OPENCODE_PORT` | `0` | Daemon port (`0` = ephemeral OS-assigned port, recommended). |
| `OPENCODE_HOSTNAME` | `127.0.0.1` | Bind address for `opencode serve`. |
| `OPENCODE_AUTO_SERVE` | `true` | Auto-spawn daemon (up to 3 attempts with backoff). When `false`, reuse an existing daemon for the same directory or fail fast; start manually via `opencode_server_control` `restart_daemon`. |
| `OPENCODE_DEFAULT_PROVIDER` | `opencode` | Default provider ID when `model` is omitted. |
| `OPENCODE_DEFAULT_MODEL` | `deepseek-v4.1-flash-free` | Default model ID (`opencode/deepseek-v4.1-flash-free`). On rate limit or model error, the agent calls `opencode_list_models` and asks before switching to a paid or alternative model. |
| `DELEGATION_STATE_FILE` | `~/.gemini/config/agy-opencode-state.json` | Path to the persisted delegator toggle state file (`{"enabled": true\|false}`). Aliases `DELEGATION_DELEGATOR_STATE_FILE` and `OPENCODE_DELEGATOR_STATE_FILE` are also accepted; `DELEGATION_STATE_FILE` takes precedence. |
| `DELEGATION_MAX_OUTPUT_CHARS` | `10000` | Default Token Guard character cap for `summary`. |
| `DELEGATION_MAX_OUTPUT_CHARS_CEILING` | `20000` | Maximum allowed per-request `max_output_chars`. |
| `DELEGATION_WALL_CLOCK_S` | `1200` | Default turn abort timeout (seconds). |
| `DELEGATION_WALL_CLOCK_S_CEILING` | `7200` | Maximum allowed per-request `wall_clock_s`. |
| `DELEGATION_GOVERNOR_ENABLED` | `true` | Enable the time-gated soft-deadline wrap-up governor. |
| `DELEGATION_SOFT_DEADLINE_FRACTION` | `0.8` | Fraction of `wall_clock_s` at which soft-deadline wrap-up triggers. |
| `DELEGATION_WRAPUP_RESERVE_S` | `90` | Minimum seconds reserved before the hard deadline when earlier than `fraction * wall_clock_s` (reserve capped at 25%). |
| `DELEGATION_WORKER_SHELL` | `auto` | Shell dialect guidance in worker prompts (`auto` detects PowerShell 5.1 on Windows vs POSIX, or force `powershell`/`posix`). |
| `DELEGATION_ARCHIVE_DIR` | `.agents` | Root directory for automatic markdown session/discovery archives. |
| `DELEGATION_PID_DIR` | working dir | Legacy `.opencode-serve.pid` path retained for CLI `status`/`disable` and uninstall compatibility (`v0.4.0` no longer writes this file). |
| `DELEGATION_RUNTIME_DIR` | `~/.gemini/run/antigravity-delegation-mcp` | Directory for owner-scoped `mcp-<pid>.json` daemon manifests shared by pooled daemons and CLI cleanup. |
| `DELEGATION_MAX_DAEMONS` | `8` | Maximum pooled `opencode serve` processes (one per canonical repo root); idle daemons are evicted when capacity is reached. |
| `DELEGATION_DAEMON_IDLE_TTL_S` | `1800` | Idle seconds before an unreferenced pooled daemon is evicted (`0` disables TTL eviction). |
| `DELEGATION_MAX_CONCURRENT_WORKERS` | `8` | Maximum background swarm workers running at once; excess `delegate_spawn` calls queue in `state="queued"`. |
| `DELEGATION_AUTO_APPROVE` | `false` | Opt-in flag to send `autoApprove: true` on non-interactive `delegate_build` prompts when MCP Elicitation is unavailable. Disabled by default; always `false` when MCP Elicitation is active, during read-only `delegate_discover`, and on budget wrap-up prompts. |
| `DELEGATION_MCP_GITHUB_REPO` | `gilbertkbch/Antigravity-Delegator-MCP` | GitHub `owner/repo` checked for the latest MCP server release by the patcher. |
| `DELEGATION_SUPPORTED_OPENCODE_VERSION` | `2.7.0` (from `pyproject.toml`) | Supported OpenCode CLI version pinned for the installer, patcher, and `opencode upgrade <version>` target. Leading `v`/`V` is normalized; equal or newer versions are left untouched and detection errors warn to reinstall. |
| `DELEGATION_OPENCODE_REGISTRY_URL` | `https://registry.npmjs.org/@opencode/cli/latest` | Legacy backward-compatible constant only; the OpenCode patcher is supported-version-only and does not query the npm registry over HTTP. |
| `DELEGATION_AUTO_CHECK_UPDATES` | `true` | Run a short non-blocking startup update check when the cached update plan is missing or stale. |
| `DELEGATION_UPDATE_CHECK_INTERVAL_S` | `86400` | Maximum age in seconds of the cached update plan before startup re-checks versions. |
| `DELEGATION_UPDATE_CACHE_FILE` | `~/.gemini/config/antigravity-delegation-mcp-updates.json` | Path to the JSON cache of the last update plan (also surfaced by `status` and `check_updates`). |
| `DELEGATION_SETTINGS_FILE` | `~/.gemini/config/antigravity-delegation-mcp-settings.json` | Path to the persisted hot-reloaded settings file storing `default_model`, top-3 `fallback_models`, and `opencode_location`. |
| `DELEGATION_MANAGED_OPENCODE_DIR` | `~/.gemini/runtime/antigravity-delegation-mcp/opencode` | Directory where the installer provisions a managed OpenCode binary ONLY when no OpenCode is detected on the machine, and the ONLY OpenCode directory removed on uninstall. |
| `DELEGATION_RUNTIME_VENV_DIR` | `~/.gemini/runtime/antigravity-delegation-mcp/venv` | Managed runtime virtual environment created by default installs (non-editable) and removed by uninstall when it is not the active interpreter environment. |
| `DELEGATION_LOG_DIR` | `~/.gemini/runtime/antigravity-delegation-mcp/logs` | Directory for sanitized rotating `server.log` and `daemon.log`. |
| `DELEGATION_LOG_LEVEL` | `INFO` | Log level for file logging (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`). |
| `DELEGATION_LOG_MAX_BYTES` | `5242880` | Maximum size in bytes of each rotated log file (`0` disables size-based rotation). |
| `DELEGATION_LOG_BACKUP_COUNT` | `3` | Number of rotated backups retained per log file. |
| `DELEGATION_LOG_MAX_TOTAL_BYTES` | `41943040` | Total byte cap for the log directory; oldest rotated logs are pruned first (`0` disables the cap). |
| `DELEGATION_ARCHIVE_MAX_TOTAL_BYTES` | `104857600` | Total byte cap for session/discovery archives; oldest archives are pruned first, protecting the just-written file (`0` disables). |
| `DELEGATION_ARCHIVE_MAX_AGE_DAYS` | `30` | Maximum age in days for session/discovery archives before pruning (`0` disables age pruning). |
| `DELEGATION_ARCHIVE_MAX_TOOL_OUTPUT_CHARS` | `50000` | Maximum characters of each tool output rendered into archived transcripts (`0` disables truncation). |
| `DELEGATION_VERIFY_ALLOW_SHELL` | `false` | Allow shell execution for `verification.command`. Mutually exclusive with `DELEGATION_VERIFY_ALLOWED_COMMANDS`. |
| `DELEGATION_VERIFY_ALLOWED_COMMANDS` | empty | Comma-separated allowlist of executables permitted for `verification.command` when shell mode is disabled. |
| `DELEGATION_VERIFY_ENV_PASSTHROUGH` | empty | Comma-separated extra environment variable names to forward to `verification.command` beyond the built-in minimal allowlist. `OPENCODE_*`, `DELEGATION_*`, and values containing secrets are always stripped. |
| `DELEGATION_POLICY_FILE` | `~/.gemini/config/rules/antigravity-delegation-policy.md` | Override path for the global delegation policy rule file. |
| `DELEGATION_PLUGIN_RULES_FILE` | installed plugin `rules/AGENTS.md` | Override path for the companion plugin rules file. |
| `DELEGATION_REPO_ROOT` | auto-detected checkout | Override repository root used by the patcher `mcp` updater when applying Git-based updates. |

---

## Running Integrity Tests


```powershell
.\.venv\Scripts\pytest.exe -v
```

```bash
python -m pytest -q
```

---

## Packaging & Release Artifacts

Current release: **v0.5.4** (supported OpenCode **v2.7.0**). The package is pure Python and builds a source distribution and wheel with setuptools:

```bash
python -m pip install --upgrade build
python -m build
```

The wheel bundles the companion plugin, standalone skill, `agents/opencode-worker.md` subagent definition, and rules under `src/agy_opencode_mcp/assets/` (the single source of truth), so `agy-opencode setup` / `agy-opencode uninstall` are wheel-safe and do not require a Git checkout. `scripts/setup.py` and `scripts/uninstall.py` remain the repo launcher backends (`setup.ps1`/`setup.sh`, `uninstall.ps1`/`uninstall.sh`). `MANIFEST.in` declares the source distribution contents, while `pyproject.toml` package-data patterns and exclusions keep caches and local IDE/OS files out of wheels. Keep the version synchronized across `pyproject.toml`, `src/agy_opencode_mcp/__init__.py`, and `src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/plugin.json` (currently `0.5.4`), and keep `supported_opencode_version` pinned to `2.7.0`. Release builds write a deterministic `dist/SHA256SUMS.txt`.

## Continuous Integration & GitHub Releases

- **`.github/workflows/ci.yml`** — triggers on pushes to `main`, pull requests, and `workflow_dispatch`, and cancels superseded runs per ref via `concurrency` (`cancel-in-progress: true`). The `test` job runs the matrix on `ubuntu-latest` and `windows-latest` with Python 3.11, 3.12, and 3.13, while `macos-latest` runs Python 3.12 (3.11 and 3.13 are excluded to reduce hosted macOS arm64 queue waits) (`cache: pip`, `python -m pip install ".[dev]"`, `python -m pytest -v`). The `wheel-smoke` job runs on all three OSes with Python 3.12, builds with `python -m build --outdir dist`, verifies all seven bundled assets inside the wheel with `zipfile`, and smoke-tests the built wheel in an isolated temp-dir venv outside the checkout (`agy-opencode setup --skip-opencode --skip-model-setup --yes --target-repo ... --json`, `doctor --directory ... --json` with all checks passing, `logs --path --json`, and `uninstall --target-repo ... --json` asserting clean removal). All steps use `defaults.run.shell: bash` and cross-platform `python -m ...` commands.
- **`.github/workflows/release.yml`** — triggers on `v*` tags (and `workflow_dispatch`) with top-level `contents: read` permissions. The `verify-version` job verifies that the tag (when `refs/tags/v*`) matches `pyproject.toml`, `src/agy_opencode_mcp/__init__.py`, and `src/agy_opencode_mcp/assets/plugins/antigravity-delegation-mcp/plugin.json`. The `test` and `wheel-smoke` jobs run the same three-OS matrices as CI and depend on `verify-version`. On tags, the `release` job rebuilds `dist/` with `python -m build --outdir dist`, writes a deterministic sorted `dist/SHA256SUMS.txt` using `hashlib.sha256`, uploads the `dist` artifact, and publishes `dist/*.whl`, `dist/*.tar.gz`, and `dist/SHA256SUMS.txt` through `softprops/action-gh-release@v3` (`generate_release_notes: true`, `contents: write`). Publishing to PyPI is planned; the PyPI publish job is temporarily removed from this workflow.
