import test from "node:test";
import assert from "node:assert/strict";

import {
  AUTO_SCROLL_PAUSE_THRESHOLD_PX,
  TOOL_OUTPUT_AUTO_SHOW_LINES,
  approvalMachine,
  buildAskIdentity,
  createApprovalState,
  createDrawerState,
  createRollbackState,
  createWorkstreamState,
  drawerMachine,
  rollbackMachine,
  workstreamMachine,
} from "../stratum/web/js/machines.js";
import { createQueueState, queueMachine } from "../stratum/web/js/queue_machine.js";
import {
  MEDIA_MAX_IMAGE_BYTES,
  MEDIA_MAX_PDF_BYTES,
  MEDIA_MAX_TEXT_BYTES,
  classifyLocalFile,
  extractClipboardFiles,
  formatByteSize,
  isPreviewablePath,
  renderInlineMarkdown,
  renderMarkdown,
} from "../stratum/web/js/format.js";

test("drawerMachine enforces single active popover and mutually exclusive memory drawers (WF-08)", () => {
  let s = createDrawerState();

  // Popovers are mutually exclusive
  ({ state: s } = drawerMachine(s, { type: "OPEN_POPOVER", popover: "thread" }));
  assert.equal(s.popover, "thread");
  ({ state: s } = drawerMachine(s, { type: "OPEN_POPOVER", popover: "workspace" }));
  assert.equal(s.popover, "workspace");

  // Memory History -> Forget structurally closes History (no stacked drawers)
  let effects;
  ({ state: s, effects } = drawerMachine(s, {
    type: "TOGGLE_MEMORY_DRAWER",
    kind: "history",
    key: "mem_1",
    subjectKey: "db_choice",
  }));
  assert.deepEqual(s.memoryDrawer, { kind: "history", key: "mem_1" });
  assert.equal(effects[0].type, "fetch_memory_history");

  ({ state: s } = drawerMachine(s, { type: "TOGGLE_MEMORY_DRAWER", kind: "forget", key: "memory_item:mem_1" }));
  assert.deepEqual(s.memoryDrawer, { kind: "forget", key: "memory_item:mem_1" });

  // Clicking same Forget key toggles closed
  ({ state: s } = drawerMachine(s, { type: "TOGGLE_MEMORY_DRAWER", kind: "forget", key: "memory_item:mem_1" }));
  assert.deepEqual(s.memoryDrawer, { kind: "none", key: null });

  // Escape closes popover first, then falls through cleanly
  ({ state: s } = drawerMachine(s, { type: "ESCAPE" }));
  assert.equal(s.popover, "none");
  ({ state: s, effects } = drawerMachine(s, { type: "ESCAPE" }));
  assert.equal(effects[0].type, "escape_passthrough");
});

test("approvalMachine enforces askIdentity double-click latch, stale snapshot immunity, and rollback", () => {
  let s = createApprovalState();
  const req = {
    approval_id: "ap_42",
    run_id: "run_9",
    approval_nonce: "nonce_abc",
    command: "python3 test.py",
    risk_tier: 1,
  };

  let effects;
  ({ state: s, effects } = approvalMachine(s, { type: "REQUIRED", req }));
  assert.equal(s.pending.size, 1);
  assert.equal(s.pending.get("ap_42").scrollable, true);
  assert.equal(s.pending.get("ap_42").ask_identity, buildAskIdentity(req));
  assert.equal(effects[0].type, "flush_stream_then_render_approvals");

  // Stale HTTP snapshot with empty pending_approvals must NOT wipe active stream SSE approval
  ({ state: s } = approvalMachine(s, {
    type: "SYNC_SNAPSHOT",
    pendingApprovals: [],
    activeRunIds: ["run_9"],
    hasActiveStreams: true,
  }));
  assert.equal(s.pending.has("ap_42"), true);

  // Submit latches askIdentity synchronously and blocks duplicate second click
  ({ state: s, effects } = approvalMachine(s, {
    type: "SUBMIT",
    approvalId: "ap_42",
    decision: "allow_once",
  }));
  assert.equal(s.pending.size, 0);
  assert.equal(s.resolvedIds.has("ap_42"), true);
  const postEff = effects.find((e) => e.type === "post_approval");
  assert.ok(postEff);

  const dup = approvalMachine(s, { type: "SUBMIT", approvalId: "ap_42", decision: "allow_once" });
  assert.equal(dup.effects.length, 0);

  // Stale snapshot containing ap_42 cannot resurrect tombstoned approval
  ({ state: s } = approvalMachine(s, {
    type: "SYNC_SNAPSHOT",
    pendingApprovals: [req],
    activeRunIds: ["run_9"],
    hasActiveStreams: true,
  }));
  assert.equal(s.pending.size, 0);

  // Failed POST restores card cleanly and clears tombstone
  ({ state: s, effects } = approvalMachine(s, {
    type: "SUBMIT_FAIL",
    approvalId: "ap_42",
    askId: postEff.askId,
    snapshotReq: postEff.snapshotReq,
    message: "Network timeout",
  }));
  assert.equal(s.pending.has("ap_42"), true);
  assert.equal(s.resolvedIds.has("ap_42"), false);
  assert.equal(s.openGateId, "ap_42");
  assert.ok(effects.some((e) => e.type === "show_error"));
});

test("workstreamMachine preserves chronological order, 5-line clamp, smart scroll, and done collapse", () => {
  let s = createWorkstreamState();

  // Backend-authoritative turn_state rejects stale out-of-order seq
  ({ state: s } = workstreamMachine(s, {
    type: "TURN_STATE",
    turnState: { phase: "streaming", seq: 3, topic_id: "build_app" },
  }));
  ({ state: s } = workstreamMachine(s, {
    type: "TURN_STATE",
    turnState: { phase: "idle", seq: 2, topic_id: "old" },
  }));
  assert.equal(s.turnState.seq, 3);
  assert.equal(s.turnState.phase, "streaming");

  // Chronological: Reasoning -> Tool -> Reasoning
  ({ state: s } = workstreamMachine(s, { type: "THOUGHT_DELTA", text: "Step 1 thought." }));
  ({ state: s } = workstreamMachine(s, { type: "TOOL_CALL", callId: "c1", name: "write_file", target: "game.html" }));
  const longOut = Array.from({ length: TOOL_OUTPUT_AUTO_SHOW_LINES + 3 }, (_, i) => "line " + (i + 1)).join("\n");
  ({ state: s } = workstreamMachine(s, {
    type: "TOOL_RESULT",
    callId: "c1",
    name: "write_file",
    preview: longOut,
    writtenFile: "game.html",
    previewUrl: "/api/preview/game.html?pt=tok1",
  }));
  ({ state: s } = workstreamMachine(s, { type: "THOUGHT_DELTA", text: "Step 2 verification." }));

  assert.deepEqual(
    s.steps.map((x) => x.kind),
    ["reasoning", "tool", "reasoning"],
  );
  assert.equal(s.steps[1].autoExpand, false);
  assert.equal(s.steps[1].lineCount, TOOL_OUTPUT_AUTO_SHOW_LINES + 3);
  assert.equal(s.previewFiles.length, 1);

  // Toggle tool output expansion
  ({ state: s } = workstreamMachine(s, { type: "TOGGLE_TOOL_OUTPUT", callId: "c1" }));
  assert.equal(s.steps[1].expanded, true);

  // Smart auto-scroll pauses when user scrolls >= 10px away from bottom and resumes near bottom
  ({ state: s } = workstreamMachine(s, { type: "SCROLL", distanceFromBottom: AUTO_SCROLL_PAUSE_THRESHOLD_PX + 2 }));
  assert.equal(s.shouldFollow, false);
  ({ state: s } = workstreamMachine(s, { type: "SCROLL", distanceFromBottom: 2 }));
  assert.equal(s.shouldFollow, true);

  // Done collapses workstream into calm trail
  ({ state: s } = workstreamMachine(s, { type: "DONE" }));
  assert.equal(s.done, true);
  assert.equal(s.collapsedTrail, true);
  assert.equal(s.turnState.phase, "completed");
});

test("rollbackMachine prevents double-submit and drives 409 conflict force confirmation", () => {
  let s = createRollbackState();
  let effects;

  ({ state: s, effects } = rollbackMachine(s, { type: "REQUEST", turnId: 7, paths: ["app.py"] }));
  assert.equal(s.phase, "pending");
  const reqEff = effects[0];
  assert.equal(reqEff.type, "post_rollback");
  assert.equal(reqEff.force, false);

  // Double-click ignored while pending
  const dup = rollbackMachine(s, { type: "REQUEST", turnId: 7 });
  assert.equal(dup.effects.length, 0);

  // 409 conflict pauses for explicit confirmation
  ({ state: s } = rollbackMachine(s, {
    type: "CONFLICT_409",
    attempt: reqEff.attempt,
    conflicts: [{ path: "app.py", reason: "modified_since_turn" }],
  }));
  assert.equal(s.phase, "conflict_409");
  assert.equal(s.conflicts.length, 1);

  // Explicit force confirmation dispatches force: true with next attempt
  ({ state: s, effects } = rollbackMachine(s, { type: "CONFIRM_FORCE" }));
  assert.equal(s.phase, "pending");
  assert.equal(effects[0].force, true);
  assert.deepEqual(effects[0].paths, ["app.py"]);

  ({ state: s } = rollbackMachine(s, { type: "SUCCESS", attempt: effects[0].attempt }));
  assert.equal(s.phase, "undone");
  assert.equal(s.lastUndoneTurnId, 7);
});

test("drawerMachine governs mobile sidebar, pref edit exclusivity, and layered Escape (P4/P5)", () => {
  let s = createDrawerState();
  let effects;

  ({ state: s, effects } = drawerMachine(s, { type: "TOGGLE_MOBILE_SIDEBAR", open: true }));
  assert.equal(s.mobileSidebarOpen, true);
  assert.equal(effects[0].type, "sync_mobile_sidebar");

  // Opening a popover closes mobile sidebar cleanly
  ({ state: s } = drawerMachine(s, { type: "OPEN_POPOVER", popover: "cmdk" }));
  assert.equal(s.popover, "cmdk");
  assert.equal(s.mobileSidebarOpen, false);

  // Re-open mobile sidebar -> closes popover; Escape closes mobile sidebar
  ({ state: s } = drawerMachine(s, { type: "TOGGLE_MOBILE_SIDEBAR", open: true }));
  assert.equal(s.popover, "none");
  assert.equal(s.mobileSidebarOpen, true);
  ({ state: s } = drawerMachine(s, { type: "ESCAPE" }));
  assert.equal(s.mobileSidebarOpen, false);

  // Inline Working Preferences edit is mutually exclusive with memoryDrawer and closes on Escape
  ({ state: s } = drawerMachine(s, { type: "TOGGLE_PREF_EDIT", traitId: "tr_1" }));
  assert.equal(s.prefEditId, "tr_1");
  ({ state: s } = drawerMachine(s, { type: "ESCAPE" }));
  assert.equal(s.prefEditId, null);
});

test("workstreamMachine resets stale phases on tool_result, thought_delta, approval_resolved, and JUMP_TAIL (P2)", () => {
  let s = createWorkstreamState();
  ({ state: s } = workstreamMachine(s, { type: "TURN_STATE", turnState: { phase: "awaiting_approval", seq: 1 } }));
  assert.equal(s.turnState.phase, "awaiting_approval");

  ({ state: s } = workstreamMachine(s, { type: "APPROVAL_RESOLVED" }));
  assert.equal(s.turnState.phase, "streaming");
  assert.equal(s.phase, "continuing...");

  ({ state: s } = workstreamMachine(s, { type: "TOOL_CALL", callId: "c1", name: "read_file", target: "a.py" }));
  assert.match(s.phase, /running read_file/);
  ({ state: s } = workstreamMachine(s, { type: "TOOL_RESULT", callId: "c1", name: "read_file", preview: "ok" }));
  assert.equal(s.phase, "thinking...");
  assert.equal(s.turnState.phase, "streaming");

  ({ state: s } = workstreamMachine(s, { type: "SCROLL", distanceFromBottom: 42 }));
  assert.equal(s.shouldFollow, false);
  let effects;
  ({ state: s, effects } = workstreamMachine(s, { type: "JUMP_TAIL" }));
  assert.equal(s.shouldFollow, true);
  assert.equal(effects[0].type, "scroll_to_tail");

  ({ state: s } = workstreamMachine(s, { type: "CONTEXT_FOLD", foldCount: 1, checkpointMode: "tentative" }));
  assert.equal(s.foldCount, 1);
  assert.equal(s.lastCheckpointMode, "tentative");
  assert.match(s.phase, /tentative checkpoint/);

  ({ state: s } = workstreamMachine(s, { type: "TRACE_UNFOLD", entriesRestored: 2, trigger: "identical_loop" }));
  assert.equal(s.unfoldCount, 1);
  assert.match(s.phase, /recovering archived trace/);
});

test("format.js renders full Markdown h1..h6, nested lists, checklists, emphasis, math, and blocks XSS (P3)", () => {
  const md = [
    "# H1",
    "#### H4 heading",
    "###### H6 heading",
    "- [x] Done task",
    "- [ ] Open task",
    "  - Nested bullet",
    "    1. Deep ordered item",
    "Inline ~~removed~~, __strong__, _em_, ***both***, and snake_case_var stays intact.",
    "Costs $5 and $20 stay currency while $a * b + x_1^2$ and \\(\\alpha \\le \\beta\\) render math.",
    "$$\\frac{1}{n} \\sum_{i=1}^{n} x_i$$",
  ].join("\n");
  const html = renderMarkdown(md);
  assert.match(html, /<h3 class="md-h3">H1<\/h3>/);
  assert.match(html, /<h6 class="md-h6">H4 heading<\/h6>/);
  assert.match(html, /<h6 class="md-h6">H6 heading<\/h6>/);
  assert.ok(!html.includes("#### H4"));
  assert.match(html, /class="md-task-item".*checked/);
  assert.match(html, /<ol class="md-list"><li>Deep ordered item<\/li><\/ol>/);
  assert.match(html, /<del>removed<\/del>/);
  assert.match(html, /<strong>strong<\/strong>/);
  assert.match(html, /<em>em<\/em>/);
  assert.match(html, /<strong><em>both<\/em><\/strong>/);
  assert.ok(html.includes("snake_case_var"));
  assert.ok(html.includes("$5 and $20"));
  assert.match(html, /data-math-inline="true">a \* b \+ x<sub>1<\/sub><sup>2<\/sup>/);
  assert.match(html, /data-math-inline="true">&alpha; &le; &beta;/);
  assert.match(html, /data-math-block="true".*class="math-frac".*&sum;/);

  // XSS neutralization across Markdown + math + links
  const xss = renderInlineMarkdown('<script>alert(1)</script> $<img src=x onerror=alert(1)>$ [bad](javascript:alert(1))');
  assert.ok(!xss.includes("<script>"));
  assert.ok(!xss.includes("<img"));
  assert.ok(!xss.includes('href="javascript:'));
});

test("queueMachine separates send/steer/queue, auto-pauses on failure or approval, and retries losslessly (P1)", () => {
  let s = createQueueState();
  let r = queueMachine(s, { type: "SUBMIT_INTENT", hasActiveRun: false, hasSteerTarget: false, forceQueue: false, text: "Run checks", attachments: [{ note_id: "n1" }] });
  s = r.state;
  assert.equal(r.effects[0].type, "send_now");

  r = queueMachine(s, { type: "SUBMIT_INTENT", hasActiveRun: true, hasSteerTarget: true, forceQueue: false, text: "Check edge cases" });
  s = r.state;
  assert.equal(r.effects[0].type, "steer");

  r = queueMachine(s, { type: "SUBMIT_INTENT", id: "q1", hasActiveRun: true, hasSteerTarget: false, forceQueue: true, text: "Follow up step", attachments: [{ note_id: "n2" }] });
  s = r.state;
  assert.equal(s.items.length, 1);

  r = queueMachine(s, { type: "PAUSE_QUEUE", reason: "Waiting for approval" });
  s = r.state;
  assert.equal(s.paused, true);
  r = queueMachine(s, { type: "RUN_IDLE" });
  assert.equal(r.effects.length, 0);

  r = queueMachine(s, { type: "RESUME_QUEUE", hasActiveRun: false });
  s = r.state;
  assert.equal(s.paused, false);
  assert.equal(s.items.length, 0);
  assert.equal(r.effects.some((e) => e.type === "dispatch_queued" && e.item.text === "Follow up step"), true);

  r = queueMachine(s, { type: "ENQUEUE", id: "q2", text: "Queued after failure" });
  s = r.state;
  r = queueMachine(s, { type: "RECORD_FAILED", text: "Broken turn", attachments: [{ note_id: "n3" }], error: "HTTP 503" });
  s = r.state;
  assert.equal(s.paused, true);
  assert.equal(s.failedTurn.text, "Broken turn");

  r = queueMachine(s, { type: "RETRY_FAILED" });
  s = r.state;
  assert.equal(s.failedTurn, null);
  assert.equal(r.effects.some((e) => e.type === "retry_failed" && e.failedTurn.attachments[0].note_id === "n3"), true);
});

test("format.js isPreviewablePath allows readable code/text files and blocks secrets & binaries (P4/P6)", () => {
  assert.equal(isPreviewablePath("stratum/perimeter.py"), true);
  assert.equal(isPreviewablePath("report.md"), true);
  assert.equal(isPreviewablePath("config.yaml"), true);
  assert.equal(isPreviewablePath("Makefile"), true);
  assert.equal(isPreviewablePath("assets/logo.png"), true);
  assert.equal(isPreviewablePath(".env"), false);
  assert.equal(isPreviewablePath("credentials.json"), false);
  assert.equal(isPreviewablePath("id_ed25519"), false);
  assert.equal(isPreviewablePath("keys/dev.pem"), false);
  assert.equal(isPreviewablePath("archive/build.zip"), false);
  assert.equal(isPreviewablePath("../outside.py"), false);
});

test("format.js classifyLocalFile, formatByteSize, and extractClipboardFiles enforce Option A multimodal bounds", () => {
  assert.equal(formatByteSize(512), "512 B");
  assert.equal(formatByteSize(2048), "2.0 KB");
  assert.equal(formatByteSize(2 * 1024 * 1024), "2.0 MB");

  // Valid raster images and PDFs
  assert.deepEqual(classifyLocalFile({ name: "shot.png", size: 4096, type: "image/png" }), { kind: "media", docType: "image", mimeType: "image/png" });
  assert.deepEqual(classifyLocalFile({ name: "photo.jpg", size: 4096, type: "" }), { kind: "media", docType: "image", mimeType: "image/jpeg" });
  assert.deepEqual(classifyLocalFile({ name: "spec.pdf", size: 20000, type: "application/pdf" }), { kind: "media", docType: "pdf", mimeType: "application/pdf" });
  assert.deepEqual(classifyLocalFile({ name: "notes.md", size: 1200, type: "text/markdown" }), { kind: "text", docType: "text", mimeType: "text/markdown" });

  // Blocked SVG, unsupported binary, empty, and oversized files
  const svgRes = classifyLocalFile({ name: "icon.svg", size: 500, type: "image/svg+xml" });
  assert.equal(svgRes.kind, "rejected");
  assert.match(svgRes.error, /SVG/i);

  const zipRes = classifyLocalFile({ name: "dump.zip", size: 500, type: "application/zip" });
  assert.equal(zipRes.kind, "rejected");
  assert.match(zipRes.error, /Unsupported file type/i);

  const bigImg = classifyLocalFile({ name: "huge.png", size: MEDIA_MAX_IMAGE_BYTES + 1, type: "image/png" });
  assert.equal(bigImg.kind, "rejected");
  assert.match(bigImg.error, /5 MB/);

  const bigPdf = classifyLocalFile({ name: "huge.pdf", size: MEDIA_MAX_PDF_BYTES + 1, type: "application/pdf" });
  assert.equal(bigPdf.kind, "rejected");
  assert.match(bigPdf.error, /10 MB/);

  const bigTxt = classifyLocalFile({ name: "big.log", size: MEDIA_MAX_TEXT_BYTES + 1, type: "text/plain" });
  assert.equal(bigTxt.kind, "rejected");
  assert.match(bigTxt.error, /512 KB/);

  assert.equal(classifyLocalFile({ name: "empty.png", size: 0, type: "image/png" }).kind, "rejected");

  // Clipboard extraction inspects both clipboardData.files and clipboardData.items and deduplicates
  const shot = { name: "image.png", size: 1024, type: "image/png" };
  const fromItemsOnly = extractClipboardFiles({
    files: [],
    items: [{ kind: "file", getAsFile: () => shot }],
  });
  assert.equal(fromItemsOnly.length, 1);
  assert.equal(fromItemsOnly[0], shot);

  const deduped = extractClipboardFiles({
    files: [shot],
    items: [{ kind: "file", getAsFile: () => shot }],
  });
  assert.equal(deduped.length, 1);
});
