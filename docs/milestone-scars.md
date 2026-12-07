# Milestone Scars & Permanent Regression Gates

Permanent log of adversarial catches, UX subtractions, and the mechanical gates that prevent them from regressing in later milestones.

## Milestone M1 (v0.3.0): OSS Foundation, Packaged Assets, Cross-Platform Secrets & Onboarding

### Verified Permanent Regression Gates (`tests/test_m1_packaging_secrets_onboarding.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `M1-01` | Attacker | Wheel/`uvx` install resolved `PACKAGE_REPO_ROOT` to `site-packages/`, allowing `resolve_safe_path()` to read sibling installed packages outside `workspace_root`. | `stack_harness/server.py` (`_resolve_dev_repo_root`) | `test_m1_cold_adversary_regressions_jail_denylist_timeouts_keychain_and_dpapi` (verifies `repo_root is None` without `pyproject.toml` and `PermissionError` on escape). |
| `M1-02` | Attacker | Tier-3 Keychain denylist missed `security -i`, `delete-generic-password`, `find-internet-password`, wrapped invocations (`env`, `sudo`), and Windows backslash paths. | `stack_harness/approvals.py` (`_unwrap_command_executable`, `SENSITIVE_PATH_HINTS`) | `test_m1_cold_adversary_regressions_jail_denylist_timeouts_keychain_and_dpapi` (asserts Tier 3 across all 6 bypass vectors). |
| `M1-03` | Production | Uncaught `subprocess.TimeoutExpired` on hung Keychain / D-Bus `secret-tool` crashed lookup/store; `OSError` in `_handle_onboarding_complete()` could drop socket instead of JSON 500. | `stack_harness/secrets.py` (`_run_secret_cmd`), `stack_harness/server.py` (`_handle_onboarding_complete`) | `test_m1_cold_adversary_regressions_jail_denylist_timeouts_keychain_and_dpapi` (simulates `TimeoutExpired` and verifies clean file fallback). |
| `M1-04` | Production | macOS Keychain wrote `-a stack-harness -s <service>` but read `-s <service>` without `-a`, letting legacy entries shadow replaced keys. | `stack_harness/secrets.py` (`_read_macos_keychain`, `_delete_macos_keychain`) | `test_m1_cold_adversary_regressions_jail_denylist_timeouts_keychain_and_dpapi` (verifies `-a stack-harness` lookup runs first and wins). |
| `M1-05` | Production | Missing `ctypes` `argtypes`/`restype` on Windows DPAPI (`CryptProtectData`, `CryptUnprotectData`, `LocalFree`) risked 64-bit pointer truncation. | `stack_harness/secrets.py` (`_DataBlob`, `_configure_dpapi_prototypes`) | `test_m1_cold_adversary_regressions_jail_denylist_timeouts_keychain_and_dpapi` (asserts `c_void_p` and `POINTER(_DataBlob)` signatures). |
| `M1-06` | Production | Concurrent secret/onboarding writes lacked locking and `.tmp` cleanup; `<config_dir>` lacked explicit `0o700`; `mcp-server` ignored persisted onboarding cap. | `stack_harness/secrets.py`, `stack_harness/server.py`, `stack_harness/cli.py` | `test_m1_cold_adversary_regressions_jail_denylist_timeouts_keychain_and_dpapi` (asserts `0o700` dir mode and `mcp-server` `global_cap_usd is None`). |
| `M1-07` | User Copy | Cumulative `BudgetLedger` cap was mislabeled as "Daily spending cap"; DPAPI file store was mislabeled as "Windows Credential Manager". | `stack_harness/server.py`, `stack_harness/secrets.py`, `stack_harness/web/{index.html,app.js}` | `test_m1_cold_adversary_regressions_jail_denylist_timeouts_keychain_and_dpapi` (backend error & `STORAGE_LABELS["dpapi"]` assertions). |
| `M1-08` | User UX | Setup Sheet implied saving a key replaced an active `GEMINI_API_KEY` env var even though shell env takes precedence. | `stack_harness/web/app.js` | `tests/test_frontend_contracts.py::test_m1_frontend_scar_locks_m1_08_m1_09_m1_10_and_copy_parity` (landed in M2). |
| `M1-09` | Attacker / Honesty | `formatKeySourceLabel()` showed preferred OS backend label even when key fell back to local `secrets.json`. | `stack_harness/web/app.js` (`key === String(storageBackend \|\| "")`) | `tests/test_frontend_contracts.py::test_m1_frontend_scar_locks_m1_08_m1_09_m1_10_and_copy_parity` (landed in M2). |
| `M1-10` | User UX | Key input was wiped before synchronous cap validation, discarding pasted keys on a cap typo. | `stack_harness/web/app.js` | `tests/test_frontend_contracts.py::test_m1_frontend_scar_locks_m1_08_m1_09_m1_10_and_copy_parity` (landed in M2). |

### Mechanical Hygiene & Quality Gates (M1 Sign-Off Baseline)
- `pytest`: 72/72 passing (`$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `audit_python_tree("stack_harness")`: `100/100` (`25` files, `0` violations, `0` import cycles).
- `audit_ui_html`: `100/100` standalone and `100/100` combined CSS (`0` box-shadows, `0` large border-radii, `0` violations).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings).
- `node --check stack_harness/web/app.js`: PASS.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` real personal emails or secrets in tracked files.

## Milestone M2: Multi-Workspace, Layered Permissions, OS Subprocess Sandbox & Plan Mode

### Verified Permanent Regression Gates (`tests/test_m2_workspaces_permissions_sandbox_plan.py` & `tests/test_frontend_contracts.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `M2-01` | Attacker | `list_files()` and `grep()` bypassed `is_hard_blocked_path()` and walked `.stack-harness/`, `.thread_state/`, `.env*`, `secrets.json`, `budget_ledger.json`, and escaping symlinks. | `stack_harness/tools.py` (`_prune_walk_dirs`, `_safe_walk_file`), `stack_harness/terrain.py` (`SKIP_DIRS`) | `test_m2_cold_adversary_regressions_grep_ask_all_trust_sandbox_parent_and_mcp` (`#1`, asserts zero listing/leak of all 5 forbidden targets). |
| `M2-02` | Attacker | `Ask Every Action` (`ask_all`) preset was bypassed by `run_tests()` (no approval prompt) and by cached `SessionPermissionStore` allowlist entries in `run_command()`; `deny_patterns` missed `python[3] -m pytest`. | `stack_harness/tools.py` (`run_command`, `_maybe_gate_run_tests`) | `test_m2_cold_adversary_regressions_grep_ask_all_trust_sandbox_parent_and_mcp` (`#2`, asserts approval prompt on cached pattern + `run_tests` and `BLOCKED_BY_POLICY` on `python -m pytest`). |
| `M2-03` | Attacker | Trusted project policy could silently downgrade a later stricter Global Safety Preset (`read_only` / `ask_all`); empty `policy_sha256` bypassed SHA check on `trust`. | `stack_harness/permissions.py` (`record_project_trust`, `evaluate`) | `test_m2_cold_adversary_regressions_grep_ask_all_trust_sandbox_parent_and_mcp` (`#3`, asserts `ValueError` on empty SHA and re-quarantine on global `read_only` tightening). |
| `M2-04` | Attacker / Production | Linux `bwrap` passed host `TMPDIR` instead of `/tmp` inside mount namespace; `rw` `extra_mounts` lacked `.git`/`.stack-harness` write-denies; custom `--state-dir` was not hard-blocked in sandbox profiles. | `stack_harness/sandbox.py`, `stack_harness/server.py`, `stack_harness/tools.py` | `test_m2_cold_adversary_regressions_grep_ask_all_trust_sandbox_parent_and_mcp` (`#4`, verifies Seatbelt + `bwrap` denies on `rw` mount metadata, custom state dir, and `TMPDIR=/tmp`). |
| `M2-05` | Attacker | Mounting or opening parent directories of protected dirs (`~/.config`, `~/.local`, parent of `extra_protected`) bypassed `is_hard_blocked_path()`; Windows home-directory paths were not masked in display helper. | `stack_harness/workspaces.py` (`is_hard_blocked_path`, `format_display_path`) | `test_m2_cold_adversary_regressions_grep_ask_all_trust_sandbox_parent_and_mcp` (`#5`, verifies parent-dir hard-blocks). |
| `M2-06` | Production | Workspace switch / create checked `active_runs` outside `state_lock` (TOCTOU race with run registration); shutdown closed only active workspace `McpRegistry`, leaking inactive cached workspace MCP children. | `stack_harness/server.py` (`state_lock`, `close_all_mcp`), `stack_harness/cli.py` | `test_m2_cold_adversary_regressions_grep_ask_all_trust_sandbox_parent_and_mcp` (`#6`, asserts `close_all_mcp()` closes both active and inactive workspace registries). |
| `M2-07` | User UX | Clicking a looser Global Safety Preset when a project narrowed the workspace silently snapped back with zero explanation. | `stack_harness/web/{index.html,app.js}`, `stack_harness/permissions.py` (`global_preset`) | `tests/test_frontend_contracts.py::test_m2_frontend_workspace_plan_permissions_and_trust_contracts` (locks `#policy-narrowed-note` and `global_preset` binding). |
| `M2-08` | User UX | Project Trust Banner got stuck displaying a stale SHA-256 error when `.stack-harness/permissions.json` changed on disk before clicking Trust. | `stack_harness/web/app.js` (`submitProjectTrustDecision`) | `tests/test_frontend_contracts.py::test_m2_frontend_workspace_plan_permissions_and_trust_contracts` (locks `refreshState(` recovery in `submitProjectTrustDecision`). |
| `M2-09` | Production | Uncaught macOS TCC `PermissionError` (`EPERM`) on `Path.is_file()` / `is_dir()` for `~/Library/Safari` or restricted `~/.ssh` crashed `build_seatbelt_profile()` and `build_bwrap_argv()`. | `stack_harness/sandbox.py` (`_safe_path_kind`) | `test_m2_cold_adversary_regressions_grep_ask_all_trust_sandbox_parent_and_mcp` (`#7`, mocks `PermissionError` on `os.stat` and verifies both Seatbelt and `bwrap` build cleanly). |

### Mechanical Hygiene & Quality Gates (M2 Sign-Off Baseline)
- `pytest`: 80/80 passing (`$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`, including live macOS `sandbox-exec` red-team tests).
- `audit_python_tree("stack_harness")`: `100/100` (`28` files, `0` violations, `0` import cycles).
- `audit_ui_html`: `100/100` standalone and `100/100` combined CSS (`0` box-shadows, `0` large border-radii, `0` violations).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings).
- `node --check stack_harness/web/app.js`: PASS.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` non-example emails, `0` PII across all scanned files.

## Milestone M3: Git-Native Daily Workflows (`.gitignore` Terrain, Per-Turn Diffs, OCC Rollback & Safe Git)

### Verified Permanent Regression Gates (`tests/test_m3_git_diff_rollback_gitignore.py` & `tests/test_frontend_contracts.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `M3-01` | Attacker | Trojan `.git/config` (`core.fsmonitor`, `diff.external`) could execute arbitrary commands on read-only `git status`, `git ls-files`, or `git diff` probes. | `stack_harness/git_ops.py` (`_READONLY_GIT_FLAGS`, `--no-ext-diff --no-textconv`) | `test_m3_cold_adversary_hardening_regressions` (`#1`, live trojan repo verifying neither `core.fsmonitor` nor `diff.external` executes). |
| `M3-02` | Production / UX | Partial rollback (`Undo file`) caused subsequent `Undo all` (`paths=None`) to raise a false `409 Conflict` against the already-undone file. | `stack_harness/git_ops.py` (`rollback_turn_changes`) | `test_m3_cold_adversary_hardening_regressions` (`#2`, verifies partial undo -> `Undo all` -> clean no-op). |
| `M3-03` | Production | `compile_terrain_map(REPO_ROOT)` breached `<100ms` budget (`108.7ms`) due to repeated `realpath()` syscalls in `is_hard_blocked_path()` and a redundant `rev-parse` subprocess. | `stack_harness/workspaces.py` (cached prefix tuples), `stack_harness/git_ops.py` (`list_git_visible_files`) | `test_gitignore_aware_terrain_list_and_grep_git_and_non_git` (asserts `repo_ter.elapsed_ms < 100.0`). |
| `M3-04` | Production | `rollback_turn`, `git_branch`, and `git_commit` could race active streaming turns; multi-stage Relay `_merge_stage_snapshots()` dropped Stage-1 line counts. | `stack_harness/server.py` (`_assert_no_active_runs_for_mutation`), `stack_harness/relay.py` (`_merge_stage_snapshots`) | `test_m3_cold_adversary_hardening_regressions` (`#4a` net multi-stage diff + `#4b` `409 ACTIVE_RUNS_CONFLICT` on all 3 endpoints). |
| `M3-05` | Attacker / User | Human `git diff`/`commit` falsely returned `403` on agent-only immutable files like `tests/conftest.py`; `load_turn_diff()` and `terrain.py` needed hard-block and containment parity. | `stack_harness/git_ops.py` (`allow_agent_immutable=True`, `load_turn_diff`), `stack_harness/terrain.py` (`is_within_casefold`) | `test_m3_cold_adversary_hardening_regressions` (`#5`, verifies human diff/commit on `tests/conftest.py` while blocking `secrets.json`). |
| `M3-06` | User UX | `Refresh` button in `Git & Changes` hit the 2s backend cache instead of bypassing via `?refresh=1`. | `stack_harness/web/app.js` (`loadGitStatus(true)`) | `tests/test_frontend_contracts.py::test_m3_frontend_diff_rollback_and_git_contracts` (locks `/api/git/status?refresh=1`). |
| `M3-07` | User UX | Stale `Committed <sha>` status lingered across workspace switches and later commit edits. | `stack_harness/web/app.js` (`resetWorkspaceScopedUi` + input listener) | `tests/test_frontend_contracts.py::test_m3_frontend_diff_rollback_and_git_contracts` (locks `gitCommitStatus` reset). |

### Mechanical Hygiene & Quality Gates (M3 Sign-Off Baseline)
- `pytest`: 85/85 passing (`$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `audit_python_tree("stack_harness")`: `100/100` (`29` files, `0` violations, `0` import cycles).
- `audit_ui_html`: `100/100` standalone and `100/100` combined CSS (`0` box-shadows, `0` large border-radii, `0` violations).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings).
- `node --check stack_harness/web/app.js`: PASS.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` non-example emails, `0` PII across all scanned files.

## Milestone M4 (v0.4.0): Multi-Provider Adapters, Global Search & Export, Usage History & OSS Polish

### Verified Permanent Regression Gates (`tests/test_m4_providers_search_export_usage.py` & `tests/test_frontend_contracts.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `M4-01` | Production | Non-Gemini turns hardcoded `gemini-3.5-flash-lite` in `front_door_route` and `run_recipient_experience_review`, guaranteeing 400/404 errors on Anthropic/OpenAI/OpenRouter/Ollama/LM Studio. | `stack_harness/permanent_thread.py` (`_route_and_plan_turn`, `_run_post_draft_checks`) | `test_m4_cold_adversary_hardening_regressions` (`#1`, asserts `fast_model` is used and `gemini-3.5-flash-lite` never appears). |
| `M4-02` | Attacker | Cloud providers accepted arbitrary `https://` `base_url` values (allowing API key exfiltration to an attacker host), and `_is_forbidden_remote_ip()` missed CGNAT `100.64.0.0/10`. | `stack_harness/providers.py` (`validate_provider_base_url`, `_is_forbidden_remote_ip`) | `test_m4_cold_adversary_hardening_regressions` (`#2`, asserts rejection on custom cloud URLs + CGNAT IPv4 & IPv4-mapped IPv6). |
| `M4-03` | Production | `_iter_sse_events()` buffered the entire SSE response in a list before returning (breaking live `text_delta` streaming and `ttft_ms`), and `_parse_openai_stream()` silently swallowed mid-stream `{"error": ...}` frames. | `stack_harness/providers.py` (`_iter_sse_events`, `_parse_openai_stream`, `_MAX_SSE_BYTES`) | `test_m4_cold_adversary_hardening_regressions` (`#3`, asserts `inspect.isgeneratorfunction` + `RuntimeError` on mid-stream error frame). |
| `M4-04` | Production / UX | Bare local Ollama/LM Studio URLs (`http://127.0.0.1:11434`) 404'd without `/v1`; Anthropic risked double `/v1/v1/messages`; frontend placeholder lacked `/v1`. | `stack_harness/providers.py`, `stack_harness/web/{index.html,app.js}` | `test_m4_cold_adversary_hardening_regressions` (`#4`, live HTTP path capture) + `test_frontend_contracts.py` (`/v1` defaults/placeholders). |
| `M4-05` | Security / Correctness | FTS5 search indexed archived threads (400 on click) and kept stale titles after rename; export/search scrubbers needed `ghp_`/`github_pat_`/base64 `Bearer` + arbitrary-length fence closing; `README.md` had `mcp-serve` typo. | `stack_harness/search_export.py`, `stack_harness/providers.py`, `README.md` | `test_m4_cold_adversary_hardening_regressions` (`#5`) + `test_m4_oss_release_files_ci_and_scrub_helper` (locks `stack-harness mcp-server` + scrubbers). |
| `M4-06` | User UX | `Usage History` inside `#internals-drawer` stayed stale across workspace switches and completed turns while open. | `stack_harness/web/app.js` (`loadUsage()` on workspace switch + SSE `done`) | `tests/test_frontend_contracts.py::test_m4_frontend_providers_search_export_usage_contracts` (`js.count("loadUsage()") >= 3`). |
| `M4-07` | CI / Production | `.github/workflows/ci.yml` UI audit step accessed nonexistent `UIAuditReport.score` instead of `ui_gate_score`, crashing CI on every run. | `.github/workflows/ci.yml:54-56` | `test_m4_oss_release_files_ci_and_scrub_helper` (locks `ui_gate_score` in `.github/workflows/ci.yml`). |

### Mechanical Hygiene & Quality Gates (M4 / v0.4.0 Sign-Off Baseline)
- `pytest`: 91/91 passing (`$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `audit_python_tree("stack_harness")`: `100/100` (`31` files, `0` violations, `0` import cycles).
- `audit_ui_html`: `100/100` standalone and `100/100` combined CSS (`0` box-shadows, `0` large border-radii, `0` violations).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings).
- `node --check stack_harness/web/app.js`: PASS.
- CI Inline Gates (`.github/workflows/ci.yml`): UI audit, hygiene scan, and wheel asset smoke verified live.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` non-example emails, `0` PII across all scanned files.

## Milestone M5 (v1.0 MVP): Ideal Memory v1 & Pre-Compiled Stack-Notes

### Verified Permanent Regression Gates (`tests/test_m5_ideal_memory_and_stack_notes.py` & `tests/test_frontend_contracts.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `M5-01` | Attacker | `T3` web captures bypassed `BAC-15` unseen-entity veto (`memory_items`/`stack_notes` lacked `provenance <= max_prov` + SQL `LIKE` escaping); veto still injected unrelated `recent_t1`/open loops; `T2` `graph_hits` rendered outside nonce envelope; post-envelope slicing truncated closing `</archived_data nonce="...">` tags. | `stack_harness/memory_recall.py` (`_check_unseen_entities`, `_assemble_recall_block`, `recall`) | `test_m5_cold_adversary_hardening_regressions` (`#1`, verifies `T3` cannot disable veto, unrelated `Project Atlas` suppressed, and closing nonce tag intact on long `T2` recalls). |
| `M5-02` | Attacker | `attach_workspace_file` did not block `.git/config` or key/credential files (`*.pem`, `*.key`, `credentials.json`, `id_rsa`); `read_note_artifact_lines` lacked strict `note_id` regex + realpath check; `attach_url` accepted binary payloads (`b"\x00"`). | `stack_harness/stack_notes.py` (`_resolve_safe_workspace_file`, `read_note_artifact_lines`, `attach_url`) | `test_m5_cold_adversary_hardening_regressions` (`#2`, asserts `PermissionError` on `.git/config`/`server.key`/`credentials.json`/`../../etc/passwd` and `ValueError` on PNG binary URL). |
| `M5-03` | Security | Note-forget left child commitment FTS5 ghost rows and backing `artifacts/`/`web_captures/` files on disk; `hard_redact` lacked active-run conflict guard; `T3` attached notes bypassed pointer-only `<=60`-char `<untrusted_pointer>` in `seed_steps`. | `stack_harness/memory_store.py`, `stack_harness/server.py`, `stack_harness/permanent_thread.py` | `test_m5_cold_adversary_hardening_regressions` (`#3`, verifies 0 commitment FTS ghosts + backing file deleted, `ACTIVE_RUNS_CONFLICT` on `hard_redact`, and pointer-only `T3` seed). |
| `M5-04` | Production | Unescaped SQLite RO URI failed on `?`/`#`/`%` in `state_dir`; `"code"` vs `"coding"` scope mismatch prevented `transferable=1` on code constraints; `forget_memory` left stale hits in `search_index.sqlite`. | `stack_harness/memory_store.py` (`as_uri()`), `stack_harness/memory_consolidator.py`, `stack_harness/server.py` | `test_m5_cold_adversary_hardening_regressions` (`#4`, uses `state#1%20?q` path and asserts `transferable == 1` on Python code rule). |
| `M5-05` | Privacy / UX | `Off the record` mode left `+ Attach` enabled, letting `POST /api/memory/attach` persist confidential text to disk & `memory.sqlite`. | `stack_harness/web/{styles.css,app.js}` (`syncComposerModeUi`, `openAttachPopover`, `submitAttachment`, `sendMessage`) | `tests/test_frontend_contracts.py::test_m5_frontend_memory_attachments_ephemeral_and_timeline_contracts` (locks disabled attach guard + `isEphemeral ? [] :` send path). |

### Mechanical Hygiene & Quality Gates (M5 / v1.0 Sign-Off Baseline)
- `pytest`: 105/105 passing (`$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`, including `BAC-01..BAC-15` and 10,000-row concurrent WAL `<15ms` / `0 SQLITE_BUSY` benchmark).
- `audit_python_tree("stack_harness")`: `100/100` (`35` files, `0` violations, `0` import cycles).
- `audit_ui_html`: `100/100` standalone and `100/100` combined CSS (`0` box-shadows, `0` large border-radii, `0` violations).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings).
- `node --check stack_harness/web/app.js`: PASS.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## Real-Browser E2E User Workflow Hardening (`WF-01`..`WF-10`, Headless Chromium CDP)

### Real Bugs Uncovered Live in Chromium & Permanent E2E Regression Gates (`tests/e2e_browser.py`, `tests/test_e2e_workflows_core.py`, `tests/test_e2e_workflows_systems.py`)

| Scar ID | Workflow | Real Bug Caught Live in Headless Chromium | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `E2E-01` | `WF-05` | Stale `POST /api/permissions` or `GET /api/state` (`pending_approvals: []`) overwrote live SSE `state.pendingApprovals` in `applyServerStateObject()`, wiping `#arrival-strip` and stranding active approval runs. | `stack_harness/web/app.js` (preserve live SSE approvals for active streams + `resolvedApprovalIds`) | `tests/test_e2e_workflows_systems.py::test_wf05_permissions_os_sandbox_approval_gate_and_plan_only` |
| `E2E-02` | `WF-03` | `.app-shell` used `grid-template-rows: 48px auto auto auto 1fr` with 3 `display: none` banners, placing `#app-layout` in Row 2 (`auto`); composer floated mid-screen (`y=461px`) and jumped ~24.5px per stream step, causing mid-stream `#btn-send` clicks to miss. | `stack_harness/web/styles.css:144-150,247,264` (flex-column `.app-shell` pinning composer to bottom) | `tests/test_e2e_workflows_core.py::test_wf03_zero_silent_queuing_steer_parallel_fork_and_task_dock` |
| `E2E-03` | `WF-02` | Completed turns dropped `run.thoughtText` on SSE `done`, making collapsed `Reasoning summary` (`details.thought-disclosure`) vanish once streaming finished. | `stack_harness/web/app.js:52,2101-2135,4706,5795` (`state.lastThoughts` keyed per thread/turn) | `tests/test_e2e_workflows_core.py::test_wf02_core_chat_routing_streaming_markdown_and_reload` |
| `E2E-04` | `WF-07` | `split_topic_from_turn()` left `child.pinned_to_index=False`, dropping both `source` and `child` to `turn_count == 1` (`index_visible == False`) so explicitly split topics vanished into collapsed `Older`. | `stack_harness/compose.py:623-628` (pin `child` and non-empty `source` on explicit split) | `tests/test_e2e_workflows_core.py::test_wf07_super_threads_and_stage3_composition` |
| `E2E-05` | `WF-07` | Folding a Second Opinion back appended a `handback_receipt` without incrementing `source.turn_count`, so `split_topic_from_turn()` double-subtracted it and corrupted `source.turn_count` to `0`. | `stack_harness/compose.py:623-629` (recompute `turn_count` from actual `role == "user"` events) | `tests/test_e2e_workflows_core.py::test_wf07_super_threads_and_stage3_composition` |
| `E2E-06` | `WF-07` | Non-composited `transition: grid-template-columns` on `.app-layout` caused a 220ms reflow and 242px mid-click target jump on Right Folio close. | `stack_harness/web/styles.css` (removed grid-template-columns transition; kept `.folio` opacity fade) | `tests/test_e2e_workflows_core.py::test_wf07_super_threads_and_stage3_composition` |
| `E2E-07` | `WF-09` | Async `/api/demos` hydration expanded `#demo2-file-buttons` and shifted `#chk-engine-internals` down mid-click (Tools tab CLS). | `stack_harness/web/styles.css` (`min-height: 60px; align-content: flex-start;` on `#demo2-file-buttons`) | `tests/test_e2e_workflows_core.py::test_wf09_global_search_export_and_usage_drawer` |
| `E2E-08` | `WF-02` / `WF-08` | Static `"workspace"` text inside `#workspace-pill-label` flashed before `/api/state` hydrated and caused pre-hydration click races. | `stack_harness/web/index.html:29` (cleared static placeholder text) | `tests/test_e2e_workflows_core.py` + `tests/test_e2e_workflows_systems.py` (`goto()`/`reload()` hydration) |
| `E2E-09` | `WF-01` | Fallback `DEFAULT_VOICE_PRESETS` names drifted from `assets/prompts/personas/*.md`. | `stack_harness/web/app.js:180-184` (aligned preset names) | `tests/test_e2e_workflows_core.py::test_wf01_first_run_onboarding_and_provider_setup` |
| `E2E-10` | `WF-08` | `submitMemoryForget()` retained forgotten/hard-redacted facts in `state.openHistoryMemoryId` and `state.memoryHistoryMap` in JS memory. | `stack_harness/web/app.js:2711-2715` (cleared history cache on forget) | `tests/test_e2e_workflows_systems.py::test_wf08_ideal_memory_stack_notes_forget_and_off_the_record` |
| `E2E-11` | Harness (`#195`) | Local `Network.loadingFailed` logged only as warning; `elementFromPoint === null` passed click hit-test; startup errors could leak Chrome process; hollow steer/usage assertions. | `tests/e2e_browser.py`, `tests/test_e2e_workflows_core.py`, `tests/test_e2e_workflows_systems.py` | Full 10/10 hardened CDP E2E suite (`assert_clean()`, strict viewport hit-test, Chrome cleanup, real `SteerQueue` drain, seeded multi-provider `BudgetLedger`, post-reload + FTS5 scrub checks). |

### Mechanical Hygiene & Quality Gates (v1.0 + Real-Browser E2E Sign-Off Baseline)
- `pytest -q tests`: **115/115 passing** (`105` backend/contract/memory tests + `10` real-Chromium CDP user workflows `WF-01`..`WF-10`; `$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `audit_python_tree("stack_harness")`: **100/100** (`35` files, `0` violations, `0` import cycles).
- `audit_ui_html`: **100/100** standalone and **100/100** combined CSS (`0` box-shadows, `0` large border-radii, `0` violations, strictly `3` Folio tabs).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings); `node --check stack_harness/web/app.js`: PASS.
- CI Compatibility (`.github/workflows/ci.yml`): `tests/e2e_browser.py` auto-discovers Chrome/Chromium generically (runs all 10 workflows on GitHub Actions `ubuntu-latest` where `google-chrome` is present; gracefully skips via `require_chrome()` only if no browser binary is installed).
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## Human-POV Structural Hardening, Sandboxed Preview & Offline Research Mode (`#237`)

### Verified Permanent Regression Gates (`tests/test_pov_fixes_offline_and_wire_contracts.py` & `tests/test_e2e_workflows_core.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `POV-01` | Attacker | `GET /api/preview/` validated `is_previewable_relpath()` only on the unresolved request path, allowing an in-workspace symlink `safe.json -> credentials.json` to bypass `_PREVIEW_DENIED_NAMES` and return HTTP `200`. | `stack_harness/server.py` (`_resolve_safe_preview_target`) | `tests/test_pov_fixes_offline_and_wire_contracts.py` (asserts `safe.json -> credentials.json` returns HTTP `403`, plus CSP `sandbox allow-scripts`, `connect-src 'none'`, `nosniff`, no `session_token` in URL). |
| `POV-02` | Attacker | Workspaces using root `<workspace>/permissions.json` with trusted `allow_sandboxed_python` lacked Seatbelt/`bwrap`/`blocked_cues` write denies on root `permissions.json`, and Python flag check inspected only `args[0] == "-m"`, letting `python3 -B -m ensurepip` / `-I -m pydoc` slip through. | `stack_harness/sandbox.py`, `stack_harness/tools.py` (`_python_args_safe_for_offline_sandbox`) | `tests/test_pov_fixes_offline_and_wire_contracts.py` (asserts Seatbelt/`bwrap` write-deny on root `permissions.json` and denies `-B -m ensurepip`, `-I -m pydoc -p 1234`, `-Bm`, `-mhttp.server`). |
| `POV-03` | Attacker | Workspace `DOMAIN_STACK.md` / `STACK.md` Zone A loader injected BiDi control chars (`\u202e`) verbatim without stripping security-override lines or framing the block subordinate to Core Mechanics and Offline Air-Gap. | `stack_harness/server.py` (`_sanitize_domain_stack_text`) | `tests/test_pov_fixes_offline_and_wire_contracts.py` (verifies BiDi/override scrubbing and explicit T0 subordination header). |
| `POV-04` | Functional | Natural-language `"Remember that..."` Shared Rules were not recalled on unrelated prompts in other threads/topics after `MemoryStore` close/reopen once the in-memory `_recent_t1` ring buffer cleared. | `stack_harness/memory_recall.py` (`_load_global_shared_rules`), `stack_harness/memory_store.py` (`idx_items_global_rules`) | `tests/test_pov_fixes_offline_and_wire_contracts.py` (closes & reopens `MemoryStore` and verifies global rules recall on `"Explain prime numbers."` in another thread/topic). |
| `POV-05` | E2E / UX Race | Inline `approval_required` rendered Approve/Decline buttons before pending rAF stream workstream patches flushed, shifting buttons mid-click. | `stack_harness/web/app.js:6013-6017` (sync `cancelAnimationFrame` + `flushStreamPatches()` before `renderArrivalsAndGates()`) | `tests/test_e2e_workflows_core.py::test_wf11_live_workstream_inline_approval_preview_and_pov_fixes` (live inline approval click + preview card + reload). |
| `POV-06` | User UX | Completed tool turns rendered duplicate `Reasoning summary` beneath the unified collapsed `Activity trail` (`workstream-trail`). | `stack_harness/web/app.js:2308-2310` (render `thoughtHtml` only when `!workstreamTrailHtml`) | `tests/test_e2e_workflows_core.py::test_wf02_core_chat_routing_streaming_markdown_and_reload` (`details.thought-disclosure` count `== 0`, reasoning verified inside `details.workstream-trail`). |
| `POV-07` | Performance | SQLite planner chose `idx_items_active` (10K-row scan) over `memory_id` PK index in `_batch_fetch_rows`, pushing 8-thread concurrent recall above `15ms`. | `stack_harness/memory_recall.py` (`_batch_fetch_rows` PK fetch + Python status/valid_to filter, ~60x faster) | `tests/test_m5_ideal_memory_and_stack_notes.py::test_m5_http_endpoints_rehome_windowed_state_and_10k_concurrent_perf` (8-thread concurrent 10K-row WAL `<15ms`, `0 SQLITE_BUSY`). |
| `POV-08` | E2E / UX | Stacked Memory `History` + `Forget` inline drawers caused CDP hit-test clipping in `WF-08`. | `stack_harness/web/app.js` (mutually exclusive Memory `Edit`/`History`/`Forget` drawers) | `tests/test_e2e_workflows_systems.py::test_wf08_ideal_memory_stack_notes_forget_and_off_the_record` |
| `POV-09` | Wire Parity | `user_input` steps were not serialized cleanly in `_steps_to_anthropic_messages` and `_steps_to_openai_messages`. | `stack_harness/providers.py` | `tests/test_pov_fixes_offline_and_wire_contracts.py` (recorded Gemini/Anthropic/OpenAI wire-shape contract tests). |

### Mechanical Hygiene & Quality Gates (Human-POV + Offline Research Sign-Off Baseline)
- `pytest -q tests`: **124/124 passing** (`113` backend/contract/memory/POV/wire tests + `11` real-Chromium CDP user workflows `WF-01`..`WF-11`; `$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `audit_python_tree("stack_harness")`: **100/100** (`35` files, `0` violations, `0` import cycles).
- `audit_ui_html`: **100/100** standalone and **100/100** combined CSS (`0` box-shadows, `0` large border-radii, `0` violations, strictly `3` Folio tabs).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings); `node --check stack_harness/web/app.js`: PASS.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## Subtractive Architectural Refactor & Representation-First Spine (`#247` + `#251`/`#252`)

### Verified Structural Compression (Before vs. After)
- **Combined `stack_harness/` LOC:** `38,298L -> 35,205L` (**`-3,093L` net-negative**).
- **Web (`stack_harness/web/*`):** `11,455L -> 7,769L` (**`-3,686L`**, `-32.2%`):
  - Deleted monolithic `stack_harness/web/app.js` (`7,759L`) -> 14 native ES modules under `stack_harness/web/js/*.js` (`5,838L`, max `sidebar.js` `638L <= 650L`, `0` ES cycles).
  - Compressed `stack_harness/web/styles.css`: `2,783L -> 1,035L` (**`-1,748L`**, `<= 1,500L` ceiling).
  - Pruned dead PoC Demo 2/3/4 UI/routes (`/api/demos*` -> `404`, `index.html` `904L -> 887L`).
- **Python (`stack_harness/*.py`):** `62` cohesive modules (`27,436L`, max `http_routes.py` `643L <= 650L`, `0` import cycles, `0` violations) built downhill from 4 Spine files (`security.py`, `http_routes.py`, `thread_projections.py`, `web/js/machines.js`).

### Scars Caught & Permanently Locked During Refactor

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `REF-01` | E2E (`WF-11`) | Theme toggle button rendered `"Graphite"` instead of `"Dark"` after switching to light theme during ES-module extraction. | `stack_harness/web/js/` (theme label sync) | `tests/test_e2e_workflows_core.py::test_wf11_live_workstream_inline_approval_preview_and_pov_fixes` |
| `REF-02` | E2E / Gate Race (`#258`) | `WF-11`'s `game_html` failed `ui-editorial-craft`'s 4 default Taste Attractors, triggering a Hop-3 `MECHANICAL_GATE_FAILED` call that overwrote the reply with `"Done."` and raced CDP polling. | `tests/test_e2e_workflows_core.py:620,718-719` (clean editorial CSS + wait for `data-running="false"` before asserting persisted reply) | `tests/test_e2e_workflows_core.py::test_wf11_live_workstream_inline_approval_preview_and_pov_fixes` (`3/3` consecutive pass). |
| `REF-03` | CI / Docs Hygiene | `.github/workflows/ci.yml` and `README.md` still ran `node --check stack_harness/web/app.js` (deleted during ES-module split) and omitted `node --test tests/test_ui_machines.mjs` and wheel `web/js/app.js` smoke check. | `.github/workflows/ci.yml`, `README.md` | CI checks all `stack_harness/web/js/*.js`, runs `node --test tests/test_ui_machines.mjs`, and verifies `web/js/app.js` inside built wheel. |

### Mechanical Hygiene & Quality Gates (Subtractive Refactor Sign-Off Baseline)
- `pytest -q tests`: **129/129 passing** (`118` backend/contract/memory/POV/wire/refactor tests + `11` real-Chromium CDP user workflows `WF-01`..`WF-11`; `$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `node --test tests/test_ui_machines.mjs`: **4/4 passing** (`drawerMachine`, `approvalMachine`, `workstreamMachine`, `rollbackMachine`).
- `audit-code stack_harness`: **100/100** (`63` files, `0` violations, `0` cycles, enforcing `<= 650L` `.py`/`.js` and `<= 1,500L` CSS ceilings).
- `audit_ui_html`: **100/100** standalone and **100/100** combined CSS (`0` violations, strictly `3` Folio tabs).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings).
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## Product Alignment (`P1`..`P5`), In-App Folio Preview & Section 3 Subtractive Alignment (`#262`..`#276`)

### Verified Permanent Regression Gates (`tests/test_product_alignment_backend.py`, `tests/test_ui_machines.mjs`, `tests/test_e2e_workflows_systems.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `PA-01` | Production / UX | Persisted `workstream_steps` omitted `status`, `is_error`, and `target`, causing reloaded tool turns to render stuck `running...` entries and drop `Reasoning summary` when `Activity trail` was present. | `stack_harness/thread_turns.py:190-210`, `stack_harness/web/js/timeline.js:261-292,442-447` | `tests/test_product_alignment_backend.py` + `tests/test_e2e_workflows_systems.py` (`WF-12` post-reload: `status="done"`, `target="report.md"`, `0` `running` items, durable reasoning). |
| `PA-02` | Attacker | `GET /api/events` observer SSE bus lacked `Host`/`Origin` DNS-rebinding verification, letting a malicious page subscribe to live `approval_nonce` / `preview_token` / stream events. | `stack_harness/server_streams.py:471-485` (enforces loopback `Host` + same-origin `Origin` -> `403` before subscribing) | `tests/test_product_alignment_backend.py` (hostile `Host` -> HTTP `403`). |
| `PA-03` | Privacy (`P4`) | `hard_redact` forget scrub matched only `ev.text` and `ev.thought_text`, allowing forgotten terms appearing only inside `workstream_steps` or `previewable_files` to survive in `events.jsonl`. | `stack_harness/thread_projections.py:553-593` (`_event_matches_scrub` scans all `workstream_steps` values and `previewable_files`) | `tests/test_product_alignment_backend.py` (verifies full scrub across `workstream_steps` and `previewable_files`). |
| `PA-04` | Attacker | `GET /api/workspace/files` attachment picker exposed secret credential/key files (`credentials.json`, `id_rsa`, `id_ed25519`, `*.key`, `*.pem`, `.netrc`) denied by `/api/preview/`. | `stack_harness/server_preview.py:54-68` (`is_secret_relpath`), `stack_harness/server_ops.py:631-642` | `tests/test_product_alignment_backend.py` (asserts `credentials.json`, `dev.key`, and `id_ed25519` excluded). |
| `PA-05` | Concurrency (`P2`) | When observer `EventSource("/api/events")` delivered `accepted` ahead of local `fetch("/api/chat")`, pruning `obs_<runId>` skipped `renderTimeline()`, leaving an orphaned stream card in `#chat-inner`. | `stack_harness/web/js/streams.js:138-146` (immediate `renderTimeline()` + `renderActiveTaskStrip()` on `dupKey` prune) | `tests/test_e2e_workflows_systems.py` (`WF-12` observer + local chat stream). |
| `PA-06` | Layout / E2E | Unhiding `#btn-jump-tail` on upward scroll shifted `#chat-scroll` and moved inline approval buttons under the cursor. | `stack_harness/web/styles.css:617,744-759` (absolute `.jump-tail-btn` above relative `.stage-bottom`) | `tests/test_e2e_workflows_core.py` (`WF-11` verified `3/3` consecutive passes). |

### Mechanical Hygiene & Quality Gates (Product Alignment Sign-Off Baseline)
- **Subtractive Pruning:** Deleted `match3.html`, frozen `demos/`, benchmark-only `StandardCompactThread`, 7 superseded pre-`PRODUCT.md` docs, fossil demo tests, and private-path test fixtures (`PRODUCT.md` & `ARCHITECTURE.md` locked in hygiene tests).
- `pytest -q tests`: **120/120 passing** (including real-Chromium `WF-01`..`WF-12`; `$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `node --test tests/test_ui_machines.mjs`: **7/7 passing** (4 JS state machines + mobile drawer/layered Escape + live phase resets + full Markdown/math/XSS `format.js`).
- `audit-code stack_harness`: **100/100** (`63` Python files max `http_routes.py 649L <= 650L`, `16` ES modules max `sidebar.js 641L <= 650L`, `styles.css 1,110L <= 1,400L`, `0` violations, `0` cycles).
- `audit_ui_html`: **100/100** standalone and **100/100** combined CSS (`0` violations, strictly `3` Folio tabs, `0` Google Fonts links, `0` web storage, `0` `allow-same-origin`).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings); `node --check`: PASS on all `16/16` ES modules.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## P6 Real-Physics Execution, Self-Healing Integrity, Perimeter, Process-Group & Zero-Cage Wave (`#279`..`#289`)

### Verified Permanent Regression Gates (`tests/test_p6_physics_perimeter_and_resilience.py`, `tests/test_frontend_contracts.py`, `tests/test_ui_machines.mjs`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `P6-01` | Production | `run_managed_subprocess` polled `proc.poll()` without draining `stdout`/`stderr` pipes until exit, deadlocking any subprocess emitting `>64KB` until timeout. | `stack_harness/proc_guard.py:187-268` (concurrent daemon pipe-reader threads while polling `cancel_token` & `deadline`) | `tests/test_p6_physics_perimeter_and_resilience.py` (256KB stdout regression test completing in `<2s`). |
| `P6-02` | Attacker | Static `GET /` (`index.html`) skipped `verify_loopback_request` (allowing DNS-rebinding harvest of `<meta name="harness-session-token">`), and `build_thread_export_payload` exported `workstream_steps` raw without `scrub_export_text()`. | `stack_harness/http_routes.py:552-555`, `stack_harness/search_export.py:411-418` | `tests/test_p6_physics_perimeter_and_resilience.py` (hostile `Host` on `/` -> `403` without token; `Bearer` + API key scrubbed from JSON & Markdown exports). |
| `P6-03` | Production (`P4`) | `_detect_safe_preview_mime` decoded a fixed `8192`-byte read with strict `decode("utf-8")`, falsely returning `403` when a valid multi-byte UTF-8 character straddled byte `8191..8192`. | `stack_harness/server_preview.py:101-106` (`codecs.getincrementaldecoder("utf-8")`) | `tests/test_p6_physics_perimeter_and_resilience.py` (8191-byte + multi-byte UTF-8 preview returns `200 text/*`). |
| `P6-04` | Real-Physics (`#287`) | `run_server(..., fold_tokens: int = 35000)` retained a leftover hardcoded `35000` default overriding `HarnessServerState`'s real-physics `None` default on direct Python calls. | `stack_harness/server.py:436` (`fold_tokens: int | None = None`) | Zero leftover `35000` folding defaults across `stack_harness/*.py`. |
| `P6-05` | User UX (`P2`) | `updateWhisperBar` read `s.budget.spent_usd` instead of `s.budget.total_spent_usd`, hiding live spend in `#whisper-bar`. | `stack_harness/web/js/store.js:627-637` (`total_spent_usd` + `working_tokens \|\| peak_context_tokens` fallback) | `tests/test_frontend_contracts.py:263-264` |
| `P6-06` | Production (`P2`) | Observer `fetch("/api/events")` retried forever on HTTP `401`/`403` after server restart instead of stopping and surfacing the reload banner. | `stack_harness/web/js/observer.js:150-160` (`_stopped = true` + `handleAuthStatus`) | `tests/test_frontend_contracts.py:263-264` |
| `P6-07` | Parity (`P4`) | `folio_preview.js` missed `.markdown`, `.htm`, and `.gif` served by `server_preview.py`. | `stack_harness/web/js/folio_preview.js:100-107` (`md\|markdown`, `html\|htm`, `png\|jpe?g\|webp\|gif\|svg`) | `tests/test_frontend_contracts.py:263-264` |

### Mechanical Hygiene & Quality Gates (P6 Real-Physics Sign-Off Baseline)
- `pytest -q tests`: **129/129 passing** (including real-Chromium `WF-01`..`WF-13` and `test_p6_physics_perimeter_and_resilience.py`; `$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `node --test tests/test_ui_machines.mjs`: **9/9 passing** (`drawerMachine`, `approvalMachine`, `workstreamMachine`, `rollbackMachine`, `queueMachine`, `format.js` Markdown/math/XSS/preview).
- `audit-code stack_harness`: **100/100** (`68` Python files max `server_ops.py 650L <= 650L`, `http_routes.py 638L`, `20` ES modules max `sidebar.js 641L <= 650L`, `styles.css 1,156L <= 1,500L`, `0` violations, `0` cycles).
- `audit_ui_html`: **100/100** standalone and **100/100** combined CSS (`0` violations, strictly `3` Folio tabs, `0` Google Fonts links, `0` web storage, `0` `allow-same-origin`).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings); `node --check`: PASS on all `20/20` ES modules.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## Option A (v1.0 Finish): Multimodal Context Intake, Parallel Counterweights & Dead-Stub Subtraction

### Verified Permanent Regression Gates (`tests/test_option_a_backend.py`, `tests/test_frontend_contracts.py`, `tests/test_e2e_option_a.py`, `tests/test_ui_machines.mjs`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `OA-01` | Attacker | Pre-pinning an attachment onto a focused topic (`POST /api/memory/attach` with `pin_to_topic: true`) appended `nid` without escalating `node.taint_level`, causing `_bind_attached_notes_to_topic` to skip both `escalate_taint` (`T2`/`T3`) and `seed_steps` binding on the next turn. | `stack_harness/server_ops.py:230-237`, `stack_harness/thread_turn_exec.py:525-559` | `tests/test_option_a_backend.py::test_cold_adversary_regressions_taint_bounds_media_lines_seed_scrub_schemas_and_jpeg` (`#1`, asserts immediate `T2_LOCAL_WORKSPACE` escalation and `seed_steps` binding). |
| `OA-02` | Attacker | Unbounded `fp.read_bytes()` reads loaded full files into RAM before size checks, and `GET /api/artifacts/media/<note_id>` served workspace media without re-checking size caps or `doc_type` agreement if the backing file changed on disk. | `stack_harness/stack_notes.py:349-368,526-532`, `stack_harness/media.py:452-490,587-608` | `tests/test_option_a_backend.py::test_cold_adversary_regressions_taint_bounds_media_lines_seed_scrub_schemas_and_jpeg` (`#2`, verifies HTTP `400` on `doc_type` drift and oversized workspace media). |
| `OA-03` | Reliability | `read_note_artifact_lines` crashed with `FileNotFoundError` on uploaded `media:` URIs and called `read_text(errors="replace")` on workspace images/PDFs, injecting binary mojibake into LLM context. | `stack_harness/stack_notes.py:567-575` | `tests/test_option_a_backend.py::test_cold_adversary_regressions_taint_bounds_media_lines_seed_scrub_schemas_and_jpeg` (`#3`, asserts clean `ValueError` rejecting media notes). |
| `OA-04` | Privacy | `Forget` / `hard_redact` scrubbed `node.steps` and `node.checkpoints` but left forgotten note/media titles and theses inside `node.seed_steps`. | `stack_harness/thread_projections.py:520-526` (`_scrub_single_node`) | `tests/test_option_a_backend.py::test_cold_adversary_regressions_taint_bounds_media_lines_seed_scrub_schemas_and_jpeg` (`#4`, asserts `note_id` and filename removed from `node.seed_steps`). |
| `OA-05` | Production | Readonly Counterweights and Second Opinion lenses advertised 3 runtime-blocked tool schemas (`mcp_list_tools`, `memory_search`, `read_artifact_range`) to the LLM, inviting wasted error hops. | `stack_harness/folding.py:85,116,330-332`, `stack_harness/counterweights.py:208-209`, `stack_harness/second_opinion.py:199-201` (`restrict_tool_schemas=True`) | `tests/test_option_a_backend.py::test_cold_adversary_regressions_taint_bounds_media_lines_seed_scrub_schemas_and_jpeg` (`#5`, asserts advertised tool set equals `LOCAL_READONLY_LENS_TOOLS` while keeping Relay `full` schemas intact). |
| `OA-06` | Attacker | `_parse_jpeg_dims` skipped `0xFF` fill bytes without asserting the JPEG marker framing byte `raw[pos] == 0xFF`. | `stack_harness/media.py:92-95` | `tests/test_option_a_backend.py::test_cold_adversary_regressions_taint_bounds_media_lines_seed_scrub_schemas_and_jpeg` (`#6`, asserts `ValueError("Invalid JPEG marker framing")` on malformed framing). |
| `OA-07` | Correctness | `done` handler in `opinion.js` ignored authoritative backend scrubbed/fallback `done.reply_text` whenever any `text_delta` had streamed, risking broken/unscrubbed text on display and `Fold findings back`. | `stack_harness/web/js/opinion.js:209,362` (`if (data.reply_text) op.replyText = data.reply_text;`) | `tests/test_frontend_contracts.py::test_option_a_multimodal_and_counterweights_frontend_contracts` (locks unconditional `done.reply_text` replacement). |
| `OA-08` | Lifecycle / UX | Non-200 `/api/chat` errors left `runObj.error === null`, causing `finally` to revoke restored attachment `blob:` URLs (breaking thumbnails / `Open larger`) and dispatch `RUN_IDLE`. | `stack_harness/web/js/streams.js:502,529-536` (`runObj.error = errMsg;`) | `tests/test_frontend_contracts.py::test_option_a_multimodal_and_counterweights_frontend_contracts` (locks `runObj.error = errMsg;` assignment on non-200 path). |
| `OA-09` | Privacy | `#large-paste-bar` stayed visible after toggling into `Off the record` mode and `resolveLargePasteAction("attach")` lacked `ephemeralMode` guards, permitting disk/SQLite writes while ephemeral. | `stack_harness/web/js/attachments.js:211,345,371,409-412,424`, `stack_harness/web/js/folio_memory.js:366` | `tests/test_frontend_contracts.py` + `tests/test_e2e_option_a.py::test_option_a_multimodal_paste_drop_picker_inspect_and_privacy_wall` (live Chromium toggle hides `#large-paste-bar` and blocks drops). |
| `OA-10` | User UX | Multi-file batches clobbered earlier rejection banners and silently dropped `> 6` files; attachment-only Send did nothing silently; forgetting a note in `Inspect -> Memory` left a stale composer chip. | `stack_harness/web/js/composer.js:127-134,279-364`, `attachments.js:130-217`, `folio_memory.js:269`, `app.js:226,434-438` | `tests/test_frontend_contracts.py` + `tests/test_e2e_option_a.py::test_option_a_multimodal_paste_drop_picker_inspect_and_privacy_wall` (exercises mixed batch, empty-prompt whisper, and Forget chip removal). |

### Mechanical Hygiene & Quality Gates (Option A / v1.0 Completion Sign-Off Baseline)
- **Dead-Stub Subtraction:** Removed inert `CounterweightSpec`, `StageSpec.counterweights`, and unused `isolated_worktree` / `counterweight` literals (`contracts_runtime.py`, `contracts.py`) with backward-compatible `StackNode.from_dict` normalization (`test_dead_stage4_stubs_removed_and_legacy_json_normalized`).
- `pytest -q tests`: **139/139 passing** (including real-Chromium `WF-01`..`WF-13` and `tests/test_e2e_option_a.py`; `$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `node --test tests/test_ui_machines.mjs`: **10/10 passing** (all pure JS state machines + Markdown/math/XSS/media helpers).
- `audit-code stack_harness`: **100/100** (`70` files, max `.py` `http_routes.py 643L <= 650L`, `21` ES modules max `sidebar.js 643L <= 650L`, `styles.css 1,171L <= 1,400L`, `0` violations, `0` cycles).
- `audit_ui_html`: **100/100** standalone and **100/100** combined CSS (`0` violations, strictly `3` Folio tabs, `0` Equilibrium Puck, `0` Google Fonts, `0` web storage, `0` `allow-same-origin`).
- `skills lint`: PASS (`4` skills, `0` errors, `0` warnings); `node --check`: PASS on all `21/21` ES modules.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## Stratum v1.0.0 OSS Release Prep: Full Rename, Keychain Migration & Opt-Out PyPI Update Check

### Verified Permanent Regression Gates (`tests/test_stratum_rename_and_update_check.py`, `tests/test_frontend_contracts.py`, `tests/test_e2e_option_a.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `STR-01` | Parity | Active runtime surface prompt injected stale `"Stack-Harness Web UI"` branding into every live LLM turn after package rename. | `stratum/server_preview.py:162` (`Stratum Web UI`) | `tests/test_stratum_rename_and_update_check.py::test_cold_adversary_regressions_rename_update_cache_linux_delete_and_dynamic_config` (`#1`, asserts `Stratum Web UI` and zero `stack-harness`). |
| `STR-02` | Attacker | `update_check.py` crashed with unhandled `ValueError` on corrupt `checked_at`, allowed `NaN`/`Infinity`/`bool` cache TTL bypasses, read unbounded cache files, and called `mkdir()`/`chmod(0o700)` BEFORE checking `cfg_dir.is_symlink()` (mutating symlink target permissions). | `stratum/update_check.py:60-118` (`_safe_cache_path`, `_read_cached_latest`, `UPDATE_CACHE_MAX_BYTES = 16 KiB`, `math.isfinite`) | `tests/test_stratum_rename_and_update_check.py::test_cold_adversary_regressions_rename_update_cache_linux_delete_and_dynamic_config` (`#2`, asserts corrupt/`NaN`/`Infinity`/`bool`/oversized cache rejection and preserved `0o755` symlink target mode). |
| `STR-03` | Security | Linux Secret Service key deletion cleared only `account`, leaving migrated legacy `"stack-harness"` entries behind to resurrect on the next read. | `stratum/secrets.py:246-258` (`_delete_linux_secret_service`) | `tests/test_stratum_rename_and_update_check.py::test_cold_adversary_regressions_rename_update_cache_linux_delete_and_dynamic_config` (`#3`, asserts `secret-tool clear` runs for both `stratum` and `stack-harness`). |
| `STR-04` | Production | `HarnessServerState` with isolated `state_dir` and `config_dir=None` (`persist_user_cfg=False`) still launched outbound PyPI checks and wrote host `~/.config/stratum/update_check.json`; daemon thread lacked `try/except Exception`. | `stratum/server.py:167-205` (`_start_update_check_async`) | `tests/test_stratum_rename_and_update_check.py::test_cold_adversary_regressions_rename_update_cache_linux_delete_and_dynamic_config` (`#4`, asserts zero update fetches when `_persist_user_cfg is False`). |
| `STR-05` | Production | `PromptStackLoader` snapshotted `STRATUM_CONFIG_DIR` at module import time instead of resolving dynamically at instantiation time. | `stratum/prompts.py:42-46, 98` (`default_user_config_dir`) | `tests/test_stratum_rename_and_update_check.py::test_cold_adversary_regressions_rename_update_cache_linux_delete_and_dynamic_config` (`#5`, verifies post-import `STRATUM_CONFIG_DIR` takes effect). |

### Mechanical Hygiene & Quality Gates (Stratum v1.0.0 OSS Release Sign-Off Baseline)
- **Clean Rename & Zero Dual-Name Sprawl:** Moved `stack_harness/` -> `stratum/` (`stratum-ai==1.0.0`, single CLI `stratum`, lockstep `X-Stratum-Session-Token` / `<meta name="stratum-session-token">`, `.stratum/permissions.json`, `STRATUM_*` env vars, dual hard-blocks covering both `stratum` and legacy `stack-harness`).
- `pytest -q tests`: **144/144 passing** (including real-Chromium CDP E2E `WF-01`..`WF-13` + `tests/test_e2e_option_a.py` + `tests/test_stratum_rename_and_update_check.py`; `$0.00` live API spend; `budget_ledger.json` untouched at `$16.47355`).
- `node --test tests/test_ui_machines.mjs`: **10/10 passing**; `node --check`: PASS on all `21/21` `stratum/web/js/*.js` ES modules.
- `stratum audit-code stratum`: **100/100** (`71` files, max `.py` `http_routes.py 643L <= 650L`, `21` ES modules max `sidebar.js 643L <= 650L`, `styles.css 1,171L <= 1,400L`, `0` violations, `0` cycles).
- `audit_ui_html`: **100/100** standalone and **100/100** combined CSS (`0` violations, strictly `3` Folio tabs, `0` Equilibrium Puck, `0` update modals/banners, `0` Google Fonts, `0` web storage, `0` `allow-same-origin`).
- `stratum skills lint`: PASS (`4` skills, `0` errors, `0` warnings).
- Isolated Wheel Cold-Install: `stratum_ai-1.0.0-py3-none-any.whl` built into `/tmp` -> fresh venv -> `cd /tmp` `stratum terrain .` & `stratum skills lint` + `importlib.resources` web asset verification: **PASS**.
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## Live-Test Runtime Hardening Sprint (Gemini 4 Multi-Hop Continuation, Offline Sandboxed Python & Clean Unconfigured Prompts)

### Verified Permanent Regression Gates (`tests/test_live_bugfix_sprint.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `LIVE-01` | Production / Streaming | Multi-hop SDK `automatic_continuation` streams reset step indices per hop and report per-hop `usage`, causing `accumulate_stream_events` to overwrite hop 1 steps/usage; terminal `requires_continuation` normalized as completed; `high`/`xhigh` thinking lacked `max_output_tokens=262144` and `max_tokens` recovery nudges; SSE `gate` reported `"Checks passed"` on truncated/empty turns. | `stratum/engine.py`, `stratum/folding.py`, `stratum/server_preview.py` (`evaluate_turn_gate`), `stratum/server_streams.py` | `tests/test_live_bugfix_sprint.py::test_bug1_long_decode_max_output_tokens_multihop_continuation_recovery_and_honest_gate` |
| `LIVE-02` | Performance | Outbound Gemini thought-step wire echoes needed guaranteed non-mutating `{"type": "thought", "signature": sig}` serialization and byte-identical prefix stability across multi-step tool loops. | `stratum/engine.py` (`_prepare_gemini_wire_steps`) | `tests/test_live_bugfix_sprint.py::test_bug2_prefix_kv_cache_byte_stability_and_thought_signature_echo` |
| `LIVE-03` | Production / UX | Offline kernel-sandboxed (`os_seatbelt`/`os_bwrap`) workspaces with trusted `allow_sandboxed_python` still blocked inline `python3 -c` behind Tier-2 approval and emitted misleading `APPROVAL_DENIED_BY_USER` on timeout (expiring implicit KV cache TTL). | `stratum/tools_exec.py`, `stratum/approvals.py`, `stratum/contracts_runtime.py` (`ApprovalDecision.timed_out`) | `tests/test_live_bugfix_sprint.py::test_bug3_offline_os_sandboxed_python_inline_and_honest_approval_timeout` |
| `LIVE-04` | Attacker (`#40`) | `_has_outside_workspace_path` skipped `-c` arguments even after `-m` or a script filename, misclassifying `python3 -m pytest -c /etc/hosts` as `tier=0, outside_workspace=False`. | `stratum/command_classifier.py:210-217` (stop Python option scan at `-m`, `--`, or first positional arg) | `tests/test_live_bugfix_sprint.py::test_bug3_offline_os_sandboxed_python_inline_and_honest_approval_timeout` (asserts `outside_workspace=True, tier=3` on all 4 bypass shapes). |
| `LIVE-05` | Prompt Hygiene (`#40`) | Unconfigured workspaces auto-seeded `editorial-studio` (`#f7f3ea`, `Newsreader`) into `/api/state`, `GET /api/taste`, and LLM system prompts via `_default_taste_profile()`. | `stratum/taste.py` (`is_configured`), `stratum/server_runtime.py`, `stratum/server_ops.py`, `stratum/server_streams.py`, `stratum/http_routes.py:414` | `tests/test_live_bugfix_sprint.py::test_bug4_no_default_editorial_studio_taste_injection_in_unrelated_workspaces` |

### Mechanical Hygiene & Quality Gates (Live-Test Hardening Baseline)
- `pytest -q tests`: **148/148 passing** (`$0.00` live API spend).
- `node --test tests/test_ui_machines.mjs`: **10/10 passing**; `stratum audit-code stratum`: **100/100** (`71` files, max `.py` `http_routes.py 644L <= 650L`, `0` violations, `0` cycles); `stratum skills lint`: PASS (`4` skills, `0` errors, `0` warnings).
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## Day-1 Clean Release Pass (Ousterhout Deep Re-Merge, Zero-Dep Packaging, Dynamic Budget Clamping & SSOT Ratchets)

### Verified Permanent Regression Gates (`tests/test_release_readiness.py`, `tests/test_day1_clean_release.py`, `tests/test_frontend_contracts.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `D1-01` | Production (`#52`) | `write_file` and `edit_file` called `atomic_write_bytes(..., mode=0o644)` unconditionally, silently stripping executable bits (`0o755 -> 0o644`) from existing workspace scripts on edit. | `stratum/tools.py:774-776, 828-830` (preserve `stat.S_IMODE(fp.stat().st_mode)` on existing files; default `0o644` for brand-new files) | `tests/test_day1_clean_release.py::test_tools_preserve_executable_mode_bits_and_secret_regex_ssot` |
| `D1-02` | Security (`H1` / `#52`) | Secret-scrubbing regexes (`AIza[`, `sk-ant-`, etc.) were duplicated across `contracts.py`, `prompt_lint.py`, `profile_types.py`, `search_export.py`, and `provider_common.py`, and `git_ops.py` omitted `PYTHONPATH`/`PYTHONSTARTUP` from subprocess env scrubbing. | `stratum/security.py` (`SECRET_SCRUB_RE`, `scrubbed_subprocess_env`, `IMMUTABLE_HARNESS_DIRS`) | `tests/test_day1_clean_release.py::test_tools_preserve_executable_mode_bits_and_secret_regex_ssot` + `test_h1_git_env_scrub_h2_atomic_0600_h3_single_source_pins_and_unclamped_max_steps` |
| `D1-03` | Budget (`#50`) | Raising `max_output_tokens` to `262,144` allowed a single long decode hop to overshoot a `$6.00` USD cap, and mid-loop `BudgetExceededError` aborted with zero persisted timeline/deliverable. | `stratum/budget.py` (`_compute_clamped_max_output_tokens`), `stratum/folding.py` (`85%` wrap-up nudge + mid-loop partial persistence), `stratum/providers.py`, `stratum/provider_anthropic.py` | `tests/test_day1_clean_release.py::test_dynamic_per_call_max_output_tokens_usd_clamping_and_signature_safety` + `test_budget_85pct_wrapup_nudge_and_midloop_partial_persistence` |
| `D1-04` | Architecture (`P3`/`H2`/`H4`) | Arbitrary `650L` file ceilings forced 11 horizontal mixin splits with 38 cross-object `._*` calls and 17 drifted `os.replace` writers (`0644` drift). | Re-merged 11 splits (`71 -> 59` modules), added `stratum/fs_atomic.py`, replaced file-length gates with `raw_os_replace` + `cross_object_private_access` AST hard gates in `stratum/gates.py` | `tests/test_release_readiness.py::test_package_audit_code_100_and_skills_lint_pass` |
| `D1-05` | Release Hygiene (`#44`/`#50`) | Required `google-genai` blocked zero-dep installs for non-Gemini providers; residual Taste/UI-repellor, `FROZEN_FOUNDATION_HANDBOOK` filler, and duplicate `topic_id`/`last_updated` keys bloated Day-1 contracts. | `pyproject.toml` (`dependencies = []`, optional `[gemini]`), deleted `taste.py`/`ui_gate.py`/`reference_manual.md`/legacy shims, canonical `node_id`+`last_active_at` | `tests/test_release_readiness.py::test_pyproject_zero_required_deps_and_optional_gemini_extra` + `test_fresh_state_snapshot_and_compiled_stack_are_clean_day1_contracts` + `tests/test_day1_clean_release.py::test_optional_google_genai_raises_clear_install_hint_when_missing` |

### Mechanical Hygiene & Quality Gates (Day-1 Clean Release Sign-Off Baseline)
- **Ousterhout Deep Re-Merge & Purges:** Deleted `16` files (`11` artificial mixin splits + `taste.py`, `ui_gate.py`, `ui_repellor.json`, `ui-editorial-craft.json`, `reference_manual.md`), added L0 `fs_atomic.py` (`59` cohesive Python modules, `0` mixins, `0` cycles).
- `pytest -q tests`: **156/156 passing** (including `test_release_readiness.py`, `test_day1_clean_release.py`, `test_frontend_contracts.py`, and all real-Chromium CDP E2E tests; `$0.00` live API spend).
- `node --test tests/test_ui_machines.mjs`: **10/10 passing**; `node --check stratum/web/js/*.js`: **21/21 passing**.
- `python -m stratum audit-code stratum`: **100/100** (`files=59, violations=0, cycles=0`, enforcing `raw_os_replace` & `cross_object_private_access` AST hard gates with `0` arbitrary line-length ceilings).
- `python -m stratum skills lint`: PASS (`count=3, errors=0, warnings=0`).
- Zero-Dep Wheel Cold-Install (`uv build --wheel --offline`, `pip install --no-deps`, `find_spec("google") is None`): **PASS** (`stratum==1.0.0`, `stratum terrain`, `stratum skills lint`, `stratum audit-code`).
- OSS Scrub: `0` em dashes (`U+2014`), `0` personal usernames/paths, `0` personal emails, `0` PII across all scanned files.

## Folding v2 (Reversible Targeted Unfolding, Dependency Contact Map, Hierarchical Crystallization & Convergence Gate)

### Verified Permanent Regression Gates (`tests/test_folding_v2.py` & `tests/test_ui_machines.mjs`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `FV2-01` | Physics / Oscillation | On a post-fold stall hop, `record_tool_result()` queued `_pending_fold_reason` before `try_targeted_unfold()` ran, causing the very next `build_request_input()` to fold away the freshly recovered trace slice (`fold -> unfold -> fold` oscillation). | `stratum/phase_folding.py` (`try_targeted_unfold` clears `_pending_fold_reason` and resets cooldown; `record_tool_result` gates high-water folds on `not self._unfold_suppress_boundary`) | `tests/test_folding_v2.py::test_reversible_targeted_unfolding_recovers_from_lossy_fold_and_preserves_prefix` + `test_unfolding_oscillation_guard_headroom_and_t3_nonce_envelope` |

## Freehand A/B Learnings (Pricing Fix, Prompt Diet & Per-Hop Runtime Meter)

### Verified Permanent Regression Gates (`tests/test_core.py`, `tests/test_folding_v2.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `FH-01` | Budget | `MODEL_PRICING_PER_1M` kept expired Nov-30 promotional rates (`$2.00 / $0.10 / $10.00`) for `gemini-4-argon` and `gemini-4-carbon`, under-reporting actual post-Dec-1 USD spend by 2x. | `stratum/budget.py` (`$4.00 / $0.20 / $20.00`) | `tests/test_core.py::test_verified_pricing_and_cost_calculation` (asserts `5.48` for both `gemini-4-argon` and `gemini-4-carbon`). |
| `FH-02` | Physics / Breaker | Appending a time-varying `[meter: ... elapsed=...s]` line before `ProgressCircuitBreaker.record()` or UI `result_preview` would break SHA-256 identical-loop fingerprinting and leak raw meter lines into Web UI tool cards. | `stratum/fold_physics.py` (`format_runtime_meter`), `stratum/folding.py` (`AgentLoopRunner._execute_tool_calls` appends meter strictly on the final tool call of a hop AFTER `breaker.record()` and `preview_txt`) | `tests/test_folding_v2.py::test_runtime_meter_parallel_batch_breaker_safety_and_budget_cap` |

## Memory Multi-Hop Conflict & Collateral-Supersession Hardening

### Verified Permanent Regression Gates (`tests/test_memory_multihop_conflicts.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `MEM-01` | Correctness / Data Loss | `_infer_subject_key` fell back to catch-all `f"{domain_scope}_fact"` for all domains outside 4 keywords, and `_enforce_item_walls` superseded every active item (including human `constraint` rules) on that slot; one migration (`Jest -> Vitest`) wiped unrelated rules (`no emojis`, `never force-push`) and unrelated decisions. | `stratum/memory_consolidator.py` (`_resolve_migration_subject_key`, `rule_<hash>` constraint slots), `stratum/memory_store.py` (`_enforce_item_walls` blocks `*_fact` wipes & protects `constraint` rows, `find_slot_for_value`) | `tests/test_memory_multihop_conflicts.py::test_zero_collateral_on_unrelated_rules_and_facts` + `test_three_hop_chain_lineage_and_rollback` |
| `MEM-02` | Multi-Hop Staleness / Partial Facts | Blind SQL `LIKE '%old%'` deleted partial retention facts (`Keep Redis for invoices until Q3`) and substring matches (`Go` vs `Google`), while missing aliases, 3-hop component links, T2 fold checkpoints, runbook Stack-Notes, and versioned retirements (`Postgres 16 is retired` grabbed `16`). | `stratum/memory_staleness.py` (`extract_transitions`, `is_partial_retention`, `word_boundary_mentions`, Wall-3 T1-only `StalenessIndex`), `stratum/memory_store.py` (`get_staleness_index`, `supersede_matching_active_items`), `stratum/memory_recall.py` | `tests/test_memory_multihop_conflicts.py::test_partial_retention_facts_survive_and_get_flagged` + `test_multihop_staleness_flags_across_alias_component_checkpoint_and_runbook` + `test_versioned_retirement_and_same_product_upgrade_guard` + `test_ten_domain_multihop_conflict_matrix` |
| `MEM-03` | Capture / Ordering | Bare operational imperatives (`Never run FLUSHALL in prod`, `Always put buckets in eu-west`) were dropped without a narrow cue prefix; same-second turns ordered non-deterministically in `get_history` / lineage / staleness chain walks. | `stratum/memory_consolidator.py` (`_IMPERATIVE_RULE_PAT`, `_CURRENT_STATE_NOW_PAT`), `stratum/memory_store.py` + `stratum/memory_staleness.py` + `stratum/memory_recall.py` (`ORDER BY recorded_at ASC, source_turn_id ASC, rowid ASC`) | `tests/test_memory_multihop_conflicts.py::test_bare_imperative_rules_implicit_now_and_precision_guards` + `test_three_hop_chain_lineage_and_rollback` |
| `MEM-04` | Concurrency / Perf | Keying a shared cross-thread `StalenessIndex` cache on SQLite `PRAGMA data_version` (which is per-connection, not DB-global) caused 100% cache-miss ping-pong across 8 thread-local `ro_conn()` threads, pushing 10K-row concurrent recall to `20.59ms > 15ms`. | `stratum/memory_store.py` (`_staleness_gen` + `idx_items_kind` covering `(COUNT(*), MAX(rowid))` + `_staleness_lock` + `_should_invalidate_staleness`), `stratum/memory_staleness.py` (`touches_text`, `LIMIT 1 OFFSET 500`) | `tests/test_m5_ideal_memory_and_stack_notes.py::test_m5_http_endpoints_rehome_windowed_state_and_10k_concurrent_perf` + `tests/test_memory_multihop_conflicts.py::test_large_store_staleness_index_stays_under_15ms_with_active_migrations` |

## Compaction Pressure Hardening (Warm-Cache Breakeven, Monotonic Trace Seq, Exact-First Grep & Tier 1 Masking)

### Verified Permanent Regression Gates (`tests/test_fold_physics_review_fixes.py`)

| Scar ID | Lens | Failure Mode Caught | Fix Location | Permanent Gate |
| :--- | :--- | :--- | :--- | :--- |
| `FV2-02` | Physics / Cost | `evaluate_boundary_breakeven` blended `observed_cached_share` into `eff_in_rate` across all `k_calls`, inflating warm retiring-prefix savings ~7.5x, deflating `rewrite_delta`, and creating a self-reinforcing fold loop (every fold lowered cache share, approving more folds). | `stratum/fold_physics.py` (`evaluate_boundary_breakeven` warm `rate_cached` + TTL-cold Call-1 `idle_seconds`/`cache_cold`), `stratum/permanent_thread.py` (`evaluate_topic_fold_decision`) | `tests/test_fold_physics_review_fixes.py::test_fix10_boundary_breakeven_no_cached_share_inflation_and_ttl_cold_call1` |
| `FV2-03` | Correctness / Recovery | `PhaseFoldingController._reset_counters()` reset `_trace_seq_counter = 0` on every `start_turn()`, causing current-turn `contact_map.seq_entities[seq]` to shadow prior-turn archived entries and bare-int `already_rehydrated_seqs` to block unfolding `seq=0` from later turns; explicit `inspect_folded_trace` also suppressed second lookups into the same large entry. | `stratum/contracts.py` (`StackNode.next_trace_seq`), `stratum/phase_folding.py` (`start_turn`, `try_targeted_unfold`), `stratum/fold_state.py` (`_collect_archived_candidates`, `_score_unfold_candidate`, `select_unfold_slice`) | `tests/test_fold_physics_review_fixes.py::test_fix11_monotonic_trace_seq_cross_turn_and_collision_free_rehydration` |
| `FV2-04` | Recovery / Recall | `_score_unfold_candidate` truncated results to `[:3000]` and `select_unfold_slice` clipped >4,800-char entries to blind head 65% + tail, hiding incidental log lines past 3,000 chars and burning 1-4K tokens per lookup. | `stratum/fold_state.py` (uncapped scoring, `_clip_result_around_matches`, `grep_folded_traces`), `stratum/tool_schemas.py` + `stratum/tools.py` + `stratum/phase_folding.py` (`inspect_folded_trace(mode="grep")`) | `tests/test_fold_physics_review_fixes.py::test_fix12_uncapped_trace_scoring_query_centered_clipping_and_grep_mode` |
| `FV2-05` | Physics / Economics | Bulky aged tool outputs triggered lossy LLM distillation + full-prefix rewrites instead of cheap lossless spill-to-archive stubs, costing ~1.7x masking after caching. | `stratum/fold_physics.py` (`MaskDecision`, `evaluate_masking_breakeven`), `stratum/fold_state.py` (`build_masked_tool_stub`, `plan_step_output_masking`), `stratum/phase_folding.py` (`mask_aged_tool_outputs`), `stratum/permanent_thread.py` (`_mask_topic_tool_outputs_if_needed`) | `tests/test_fold_physics_review_fixes.py::test_fix13_tier1_physics_gated_masking_optimal_cut_t3_safety_and_zero_distill` |
