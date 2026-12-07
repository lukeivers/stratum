# Product Definition (Zone A: Frozen Product Spine)

> **Purpose:** This document is the top layer of the 3-Layer Downhill Development Stack (`PRODUCT.md` -> `ARCHITECTURE.md` -> implementation & living tests). Every architectural contract, UI interaction, backend capability, and test in this repository must trace upward to an active invariant here. Anything that no longer serves this product definition does not belong and must be subtracted.

## 1. What This Product Is

**Stratum** is a local-first, single-user AI workspace and long-horizon agent harness built around structured context engineering (frozen prefix, living architectural spine, disposable execution).

It delivers:
- A calm, fast, daily-driver browser workspace plus CLI/MCP interfaces over a local workspace.
- Multi-provider execution (Gemini, Anthropic, OpenAI, and local endpoints) with explicit budget controls, KV-cache discipline, cache-aware background folding, and inspectable memory.
- Hard security boundaries (loopback perimeter defense, OS process sandboxing, process-group ownership, taint tracking, explicit approval gates, scoped reversible file edits).
- Pure Python stdlib runtime core and zero-build native ES-module web UI.

## 2. Non-Negotiable Product Invariants

Every invariant below is a first-class requirement for real daily use, not optional polish.

### P1. Daily-Driver Authoring & Input Ergonomics
Composing and iterating on real prompts (from one-line questions to multi-paragraph specifications, pasted logs, and structured instructions) must match or exceed modern daily-driver AI chat workspaces:
- Natural multi-line authoring, expansion, and standard keyboard conventions without losing line breaks or fighting fixed single-line controls.
- Forgiving draft and error handling: unsent work must never vanish silently on send errors, rate limits, conflicts, or page reloads; failed turns must support lossless retry-from-error preserving user text and attachments; users must be able to recall, non-destructively edit/branch, or reuse prior turns without erasing history.
- Direct, unambiguous control of active runs from the primary interaction surface: clear separation between *stop/steer* vs. *queue-next*, where queued follow-ups automatically pause on errors, budget limits, or approval gates instead of firing blindly.
- Frictionless, transparent context attachment: local files, pasted text, clipboard media, drag-and-drop, and inline `@` workspace references must stay click-to-inspect/edit before send (with raw-paste override) and show approximate size/token weight prior to submission.

### P2. Unobstructed Live Observability, Attention, & Stream Durability
Watching long-running agent work must feel clear, calm, and reliable:
- Live reasoning, tool execution, and streaming output must flow naturally in the primary reading view without cramped nested scroll traps.
- Respect user scroll position when reading earlier output, while always providing an effortless one-click way to jump back to the live tail.
- Strictly server-owned execution over monotonically indexed event streams (`Last-Event-ID` replay) with explicit foreground/visibility reconciliation and visible reconnecting status so browser refreshes, second tabs, CLI/MCP runs, laptop sleep, background tab throttling, or brief network drops never leave the UI silently blind or frozen.
- Completed reasoning summaries and tool activity trails must persist across reloads and workspace switches rather than living only in ephemeral browser memory.
- Every live phase/status indicator must reflect actual runtime state promptly and accurately (never sticking on stale waiting states after an event resolves).
- **Passive background attention:** Unfocused tabs must signal completion, errors, or pending approval waits via tab title/favicon state and multi-tab deduplicated opt-in alerts so long runs never sit blocked unnoticed.
- **Quiet resource legibility & continuation:** Active context-window pressure, KV-cache hit health, and live spend must be quietly inspectable, and output-length truncations (`max_tokens`) must offer one-click seamless continuation.

### P3. Technical Readability, Retrieval, & Export
Everyday engineering, analytical, and research output must remain readable, searchable, and portable:
- Full structured Markdown readability (all standard heading levels, tables, blockquotes, code blocks, nested lists, task checklists, strikethrough, inline formatting).
- Clean, readable mathematical and scientific notation without dumping raw unformatted markup noise.
- One-click copying for both code blocks and full conversation messages.
- **Cross-thread retrieval & lossless export:** Full-text search across past threads with direct turn-level jump, plus clean lossless Markdown/JSON export preserving tables, math, and code fences.

### P4. Inspectable Memory, Scoped Reversibility, & Hard Security Boundaries
- Learned preferences, topic summaries, and shared rules must remain user-inspectable, editable, and forgettable with zero hidden state.
- **Scoped reversibility & external-edit safety:** Workspace edits made by the agent must be inspectable as diffs and cleanly undoable strictly on a per-file / per-run scope without wiping unrelated uncommitted user changes, never mutating or renaming real `.git` metadata or blindly snapshotting large ignored dependency trees. Before applying patches, detect concurrent external human edits using canonicalized paths and content hashing (never fragile `mtime`-only loops) and surface a clean conflict rather than clobbering human work.
- **Loopback perimeter & process ownership:** Every localhost control endpoint (HTTP/SSE/WebSocket) must enforce strict `Host` and `Origin` validation plus ephemeral per-boot authentication/CSRF token protection, never trusting loopback binding alone. Every shell command, background job, and stdio MCP server must run in an owned process group (`setpgid`) with deterministic teardown on cancel/shutdown plus startup orphan reaping after crashes.
- OS sandboxing, single-choke-point path/command policy enforcement, taint tracking, and human-in-the-loop approval gates must hold unconditionally, with zero silent bypasses.
- **Workspace Continuity & Rendered Inspection:** Inspecting any previewable artifact, diff, or workspace file created by the agent must stay inside the workspace UI in its human-readable rendered form (rendered Markdown/math, formatted JSON/code, inline images, sandboxed HTML preview) rather than ejecting the user to a raw plain-text browser tab; raw source and pop-out tabs are secondary opt-in actions.

### P5. Responsive & Calm Visual Craft
- Clean hierarchy, crisp light and dark themes, keyboard accessibility (`Cmd+K`, `Escape` layering), and usable narrow/mobile layouts without clipped controls or overlapping drawers.

### P6. Real-Physics Execution, Self-Healing Integrity, & Zero Arbitrary Hard Edges
The harness exists to amplify reasoning and protect real boundaries, never to act as arbitrary "memory police", brick threads on transient faults, or trap fluid work inside artificial cages:
- **Cache-aware, reversible, non-disruptive context folding:** Context folding, compression, and trace pruning must be governed by real system economics and physics (live provider KV-cache breakeven between cached vs. uncached input rates, actual active-model context-window pressure, active structural dependency contacts, and natural cognitive boundaries). Separate drift-free verified units (locked constraints, confirmed edits, mechanical checks) from ephemeral scratch, preserve high-contact distant dependencies while archiving zero-contact dead ends, and support bounded, append-only targeted trace recovery when post-fold execution needs dropped raw detail without busting warm prefixes or oscillating.
- **Uninterrupted discovery vs. convergent execution:** Open-ended exploration and hard research must be able to run deep in a warm cache without premature freezing or artificial stage cutoffs; crystallize state when discovery reaches a real checkpoint or shifts into execution, and emit explicitly tentative (non-dogmatic) checkpoints if genuine context-window pressure forces a fold before convergence.
- **Self-healing transcript & protocol integrity:** No crash, forced cancel, compaction cut, mid-thread model/provider switch, or upstream safety rejection may permanently brick a conversation. The runtime must auto-repair orphaned tool calls with synthetic interrupted results, strip or normalize vendor-specific reasoning signatures across provider boundaries, and isolate rejected turns cleanly.
- **Behavioral non-progress circuit breakers & typed recovery:** Halt degenerate non-progress cycles (identical repeating tool-call fingerprints, alternating ping-pong loops, failed compaction loops, tight non-retryable fallbacks) via observable non-progress rather than arbitrary step counters; distinguish slow local-model prompt prefill from dead streams; handle `429` and transient provider errors with `Retry-After`-aware bounded backoff and automatic return to the primary provider after recovery.
- **No artificial non-numerical cages:** Replace rigid static categories with underlying physical properties whenever possible:
  - Do not force fluid work into fixed linear phase sequences or mandatory multi-stage assembly lines when the task has a different natural shape.
  - Do not strip away tools behind brittle keyword guesses or coupled mode walls; let actual tool need and orthogonal controls (model/effort vs. permissions) govern execution.
  - Do not reject user domains with narrow hardcoded taxonomies (e.g., software-only preference scopes) or hide readable files behind narrow hand-typed extension allowlists when safe content inspection can determine renderability.
  - Draw security/taint friction sharply at genuine trust boundaries (untrusted external origins, destructive mutations, or outside-workspace access) rather than penalizing a user's own trusted workspace files with unnecessary approval loops.
- **Real physical bounds only:** Hard numerical limits belong strictly to genuine physical, economic, or safety boundaries (explicit user dollar budgets, OS/memory/file-size safety caps, active-model context limits, network/process timeouts) and explicit structural quality gates.

*(Optional runtime mode, not a core pillar: `--offline` is a lightweight switch for local-model or clean-room experiments; when enabled, it disables web tools and falls back gracefully if disconnected.)*

## 3. Explicit Anti-Goals & Subtractive Alignment Law

1. **No Museum Code or Frozen PoCs:** Historical proof-of-concept demos, abandoned experiments, stray generated artifacts in the repo root, and legacy wrappers that do not deliver active product value must be removed, not protected out of inertia.
2. **Living Tests, Not Monotonically Growing Test Fossils:** Tests exist to prove the invariants in `PRODUCT.md` and the contracts in `ARCHITECTURE.md`. When product scope shifts or higher-level structural/E2E tests supersede narrow legacy tests, prune redundant or obsolete tests so total test weight stays sharp and expressive.
3. **No Build-Tool or Dependency Bloat:** Keep the web UI zero-build (native ES modules + CSS) and keep Python runtime dependencies minimal and justified.
4. **No Fake Simplicity or Kitchen-Sink SaaS Bloat:** Never hide real failures or silently swallow errors, and deliberately reject multi-tenant/consumer bloat (multi-model side-by-side arenas, voice TTS/social ratings, embedded IDE editors, nested sidebar folder hierarchies, external databases/Docker-per-chat containers, or premature plugin marketplaces).
5. **No Arbitrary Magic Caps or Artificial Cages:** Never substitute an arbitrary integer threshold, fixed phase pipeline, or narrow hand-typed enum for real system economics, content properties, or trust physics.
