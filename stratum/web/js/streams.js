// Level 2: SSE stream lifecycle, composer mode toggles, approval submission & workstream transitions.
// Drives `workstreamMachine` and `approvalMachine` directly.

import { createWorkstreamState, workstreamMachine } from "./machines.js";
import { appendThoughtDelta, formatToolTargetFromArgs, isPreviewablePath } from "./format.js";
import {
  RELAY_ROLE_LABELS,
  apiJson,
  buildAuthHeaders,
  buildPreviewUrl,
  clearError,
  dispatchApproval,
  dispatchQueue,
  dom,
  getNodeById,
  getThreadTitleById,
  handleAuthStatus,
  hooks,
  isRunDocked,
  readSseResponse,
  showError,
  state,
  updateWhisperBar,
} from "./store.js";

export function syncComposerModeUi() {
  if (dom.btnEphemeralToggle) dom.btnEphemeralToggle.setAttribute("aria-pressed", String(state.ephemeralMode));
  if (dom.btnAttachToggle) {
    dom.btnAttachToggle.disabled = state.ephemeralMode;
    dom.btnAttachToggle.title = state.ephemeralMode
      ? "Attachments are disabled while Off the record"
      : "Attach a workspace file, pasted note, or reference link";
  }
  if (state.ephemeralMode && state.drawer.popover === "attach" && hooks.closeAttachPopover) hooks.closeAttachPopover();
  if (hooks.renderComposerAttachments) hooks.renderComposerAttachments();
  if (dom.btnPlanToggle) dom.btnPlanToggle.setAttribute("aria-pressed", String(state.planMode));
  if (dom.btnRelayToggle) dom.btnRelayToggle.setAttribute("aria-pressed", String(state.relayMode));
  if (dom.promptInput) {
    dom.promptInput.placeholder = state.ephemeralMode
      ? "Off the record (nothing saved)..."
      : state.planMode
      ? "Plan without editing files..."
      : "Ask anything...";
  }
  if (dom.btnSend) {
    dom.btnSend.textContent = state.planMode
      ? (!state.ephemeralMode && state.relayMode ? "Plan Relay" : "Plan")
      : (!state.ephemeralMode && state.relayMode ? "Run Relay" : "Send");
  }
}

export function setEphemeralMode(enabled) { state.ephemeralMode = Boolean(enabled); syncComposerModeUi(); }
export function setPlanMode(enabled) { state.planMode = Boolean(enabled); syncComposerModeUi(); }
export function setRelayMode(enabled) { state.relayMode = Boolean(enabled); syncComposerModeUi(); }
export function setLens(lens) {
  state.lens = lens;
  document.querySelectorAll(".lens-btn").forEach((btn) => btn.setAttribute("aria-pressed", String(btn.dataset.lens === lens)));
}

export function createDynamicRail() {
  return {
    folded: false,
    complete: false,
    error: false,
    summary: "Working...",
    steps: [
      { id: "route", label: "Topic", state: "active", receipt: "" },
      { id: "tools", label: "Tools", state: "pending", receipt: "" },
      { id: "checks", label: "Checks", state: "pending", receipt: "" },
    ],
  };
}

export function toggleToolOutput(streamKey, callId) {
  const run = state.activeStreams.get(streamKey);
  if (!run || !run.ws) return;
  run.ws = workstreamMachine(run.ws, { type: "TOGGLE_TOOL_OUTPUT", callId }).state;
  hooks.scheduleStreamPatch(streamKey, { workstream: true });
}

export function handleWorkstreamScroll(distanceFromBottom) {
  state.activeStreams.forEach((run) => {
    if (run && run.ws) run.ws = workstreamMachine(run.ws, { type: "SCROLL", distanceFromBottom }).state;
  });
  if (hooks.syncJumpTailButton) hooks.syncJumpTailButton();
}

export function jumpToLiveTail() {
  state.activeStreams.forEach((run) => {
    if (run && run.ws) run.ws = workstreamMachine(run.ws, { type: "JUMP_TAIL" }).state;
  });
  if (dom.chatScroll) dom.chatScroll.scrollTop = dom.chatScroll.scrollHeight;
  if (dom.dockedTaskScroll && state.folioOpen && state.folioMode === "task") {
    dom.dockedTaskScroll.scrollTop = dom.dockedTaskScroll.scrollHeight;
  }
  if (hooks.syncJumpTailButton) hooks.syncJumpTailButton();
}

export async function submitApprovalDecision({ approvalId, runId, decision, pattern, noteInputId }) {
  const noteEl = document.getElementById(noteInputId || "approval-deny-note");
  const note = noteEl ? noteEl.value.trim() : "";
  const res = dispatchApproval({ type: "SUBMIT", approvalId, runId, decision, pattern, note });
  const postEff = res.effects.find((e) => e.type === "post_approval");
  if (!postEff) return; // Blocked by askIdentity click latch
  hooks.renderArrivalsAndGates();
  try {
    await apiJson("/api/runs/" + encodeURIComponent(postEff.runId) + "/approve", {
      method: "POST",
      body: JSON.stringify({
        approval_id: postEff.approvalId,
        decision: postEff.decision,
        pattern: postEff.pattern,
        note: postEff.note,
        approval_nonce: postEff.nonce,
      }),
    });
    dispatchApproval({ type: "SUBMIT_OK", askId: postEff.askId });
  } catch (err) {
    dispatchApproval({
      type: "SUBMIT_FAIL",
      askId: postEff.askId,
      approvalId: postEff.approvalId,
      snapshotReq: postEff.snapshotReq,
      message: (err && err.message) || "Request failed",
    });
    hooks.renderArrivalsAndGates();
    showError("Could not submit approval: " + ((err && err.message) || "Request failed"));
  }
}

function transitionWorkstream(run, event) {
  run.ws = workstreamMachine(run.ws, event).state;
}

export function applySseEvent(run, eventType, data) {
  if (!data || typeof data !== "object") return;
  if (data.run_id && !run.runId) {
    run.runId = data.run_id;
    if (!run.isObserver) {
      const dupKey = "obs_" + data.run_id;
      if (state.activeStreams.has(dupKey)) {
        state.activeStreams.delete(dupKey);
        state.dirtyStreams.delete(dupKey);
        if (hooks.renderTimeline) hooks.renderTimeline();
        if (hooks.renderActiveTaskStrip) hooks.renderActiveTaskStrip();
      }
    }
    if (hooks.syncComposerStopButton) hooks.syncComposerStopButton();
  }
  if (data.turn_state && typeof data.turn_state === "object") {
    transitionWorkstream(run, { type: "TURN_STATE", turnState: data.turn_state });
  }
  const byId = (id) => (run.rail && Array.isArray(run.rail.steps) ? run.rail.steps.find((s) => s.id === id) : null);

  if (eventType === "turn_state") {
    transitionWorkstream(run, { type: "TURN_STATE", turnState: data });
    return;
  }
  if (eventType === "accepted" || eventType === "routing") {
    run.phase = data.phase || (data.plan_only ? "planning..." : "routing...");
    hooks.scheduleStreamPatch(run.localKey, { strip: true });
    return;
  }
  if (eventType === "relay_started") {
    run.executionTier = "work";
    run.hasWorkspaceTools = true;
    if (data.node_id) run.topicId = data.node_id;
    if (data.node_title || data.topic_title) run.nodeTitle = data.node_title || data.topic_title;
    run.phase = "starting relay...";
    run.rail = {
      isRelay: true, folded: false, complete: false, error: false, summary: "Relay running...", total_ms: 0, steps: [],
      stages: (Array.isArray(data.stages) ? data.stages : []).map((st, idx) => ({
        stage_id: st.stage_id || ("stage-" + (idx + 1)), role: st.role || "worker", label: st.label || "",
        status: st.status || "pending", elapsed_ms: Number(st.elapsed_ms || 0), stage_node_id: st.stage_node_id || "",
      })),
    };
    hooks.renderTimeline();
    hooks.renderActiveTaskStrip();
    return;
  }
  if (eventType === "relay_stage_started" || eventType === "relay_stage_completed") {
    if (!run.rail || !run.rail.isRelay) {
      run.rail = { isRelay: true, folded: false, complete: false, error: false, summary: "Relay running...", total_ms: 0, steps: [], stages: [] };
    }
    const sid = data.stage_id || ("stage-" + ((run.rail.stages || []).length + 1));
    let st = (run.rail.stages || []).find((x) => x.stage_id === sid);
    if (!st) {
      st = { stage_id: sid, role: data.role || "worker", label: data.label || "", status: "running", elapsed_ms: 0 };
      run.rail.stages.push(st);
    }
    if (data.role) st.role = data.role;
    if (data.label) st.label = data.label;
    if (data.stage_node_id) st.stage_node_id = data.stage_node_id;
    if (eventType === "relay_stage_started") {
      st.status = "running";
      const lbl = RELAY_ROLE_LABELS[st.role] || st.label || st.role || "Step";
      run.phase = lbl + "...";
      run.rail.summary = "Relay: " + lbl + "...";
    } else {
      st.status = data.status || "completed";
      if (typeof data.elapsed_ms === "number") st.elapsed_ms = data.elapsed_ms;
      if (typeof data.cost_usd === "number") st.cost_usd = data.cost_usd;
      if (typeof data.cache_hit_pct === "number") st.cache_hit_pct = data.cache_hit_pct;
      if (typeof data.tool_calls === "number") st.tool_calls = data.tool_calls;
      if (data.summary_1line) st.summary_1line = data.summary_1line;
      if (data.handback_summary) st.handback_summary = data.handback_summary;
    }
    hooks.scheduleStreamPatch(run.localKey, { rail: true, strip: true });
    return;
  }
  if (eventType === "queued") {
    run.phase = data.message || ("waiting for " + (data.node_title || run.nodeTitle || "task") + "...");
    hooks.scheduleStreamPatch(run.localKey, { strip: true });
    return;
  }
  if (eventType === "steer_injected") {
    run.steered = true;
    const targetTitle = data.node_title || data.target_node_id || run.nodeTitle || "active task";
    const snippet = String(data.text || run.userText || "").slice(0, 72);
    state.arrivals.push({ kind: "steer", nodeId: data.node_id || data.target_node_id || run.topicId || "", title: "Steered " + targetTitle, summary: snippet ? '"' + snippet + '"' : "guidance injected into running task" });
    hooks.renderArrivalsAndGates();
    updateWhisperBar("Steered " + targetTitle);
    return;
  }
  if (eventType === "route") {
    const prevTier = run.executionTier;
    const isCurrentThread = !run.threadId || run.threadId === state.activeThreadId;
    run.topicId = data.node_id || data.topic_id;
    run.nodeTitle = data.topic_title || data.node_title || run.topicId;
    run.turnId = data.turn_id;
    run.executionTier = data.execution_tier || run.executionTier || "work";
    run.parentNodeId = data.parent_node_id || "";
    run.phase = "thinking...";
    const s0 = byId("route");
    if (s0) { s0.state = "done"; s0.receipt = run.nodeTitle; }
    run.rail.summary = run.nodeTitle;
    if (!isCurrentThread) { hooks.renderThreadSwitcher(); return; }
    if (state.dockedStreamKey === run.localKey && run.topicId) state.dockedTopicId = run.topicId;
    if (!run.fromDockedPane && state.viewTopic && run.topicId && run.topicId !== state.viewTopic) {
      state.viewTopic = null;
      hooks.renderTopicViewBar();
      hooks.renderSidebar();
    }
    if (prevTier !== run.executionTier) {
      hooks.renderTimeline();
      if (isRunDocked(run)) hooks.renderDockedTaskPane();
    } else {
      hooks.scheduleStreamPatch(run.localKey, { rail: true, strip: true });
    }
    hooks.renderActiveTaskStrip();
    return;
  }
  if (eventType === "skill_routed") {
    const names = (Array.isArray(data.skills) ? data.skills : []).map((x) => (x && typeof x === "object" ? (x.title || x.slug || "") : String(x || ""))).filter(Boolean).join(", ");
    run.rail.steps.push({ id: "skill", label: "Skill", state: "done", receipt: names });
    hooks.scheduleStreamPatch(run.localKey, { rail: true });
    return;
  }
  if (eventType === "mask") {
    const freed = Number(data.tokens_freed || 0);
    const receipt = freed >= 1000 ? "~" + Math.round(freed / 1000) + "K tok archived" : freed + " tok archived";
    run.rail.steps.push({ id: "mask_" + run.rail.steps.length, label: "Archive spill", state: "done", receipt });
    hooks.scheduleStreamPatch(run.localKey, { rail: true });
    return;
  }
  if (eventType === "fold") {
    const mode = data.checkpoint_mode === "tentative" ? "tentative" : "crystallized";
    const fnum = Number(data.fold_count || 1);
    const label = mode === "tentative" ? "Tentative fold" : "Fold";
    const receipt = "#" + fnum + (mode === "tentative" ? " (discovery)" : "");
    run.rail.steps.push({ id: "fold_" + fnum, label, state: "done", receipt });
    run.phase = mode === "tentative" ? "tentative checkpoint..." : "checkpointing context...";
    transitionWorkstream(run, { type: "CONTEXT_FOLD", foldCount: fnum, checkpointMode: mode });
    hooks.scheduleStreamPatch(run.localKey, { rail: true, strip: true });
    return;
  }
  if (eventType === "unfold") {
    const restored = Number(data.entries_restored || 1);
    const trig = String(data.trigger || "recovery").replace(/_/g, " ");
    run.rail.steps.push({
      id: "unfold_" + run.rail.steps.length,
      label: "Trace recovery",
      state: "done",
      receipt: restored + " slice" + (restored === 1 ? "" : "s") + " (" + trig + ")",
    });
    run.phase = "recovering archived trace...";
    transitionWorkstream(run, { type: "TRACE_UNFOLD", entriesRestored: restored, trigger: trig });
    hooks.scheduleStreamPatch(run.localKey, { rail: true, strip: true });
    return;
  }
  if (eventType === "tool_call") {
    const isWsTool = Boolean(data.name && data.name !== "web_search");
    const firstWsTool = isWsTool && !run.hasWorkspaceTools;
    run.hasTools = true;
    if (isWsTool) run.hasWorkspaceTools = true;
    run.toolCount = (run.toolCount || 0) + 1;
    run.phase = "running " + (data.name || "tool") + (run.toolCount > 1 ? " (" + run.toolCount + " tools)" : "") + "...";
    const st = byId("tools");
    if (st) { st.state = "active"; st.receipt = data.name || "tool"; }
    transitionWorkstream(run, {
      type: "TOOL_CALL",
      callId: data.call_id ? String(data.call_id) : "tc_" + run.toolCount,
      name: String(data.name || "tool"),
      target: data.target ? String(data.target) : formatToolTargetFromArgs(data.name, data.arguments),
    });
    if (firstWsTool && run.executionTier !== "work") {
      run.executionTier = "work";
      hooks.renderTimeline();
    }
    hooks.scheduleStreamPatch(run.localKey, { rail: true, workstream: true, strip: true });
    return;
  }
  if (eventType === "tool_result") {
    const st = byId("tools");
    if (st) { st.state = data.is_error ? "error" : "done"; st.receipt = data.name || "done"; }
    const wFile = String(data.written_file || "").trim();
    const pUrl = String(data.preview_url || "").trim() || (wFile && isPreviewablePath(wFile) ? buildPreviewUrl(wFile) : "");
    run.phase = "thinking...";
    transitionWorkstream(run, {
      type: "TOOL_RESULT",
      callId: data.call_id ? String(data.call_id) : "",
      name: String(data.name || "tool"),
      target: data.target ? String(data.target) : "",
      isError: Boolean(data.is_error),
      preview: String(data.result_preview || data.preview || ""),
      writtenFile: wFile,
      previewUrl: pUrl,
    });
    hooks.scheduleStreamPatch(run.localKey, { rail: true, workstream: true, strip: true });
    return;
  }
  if (eventType === "approval_required") {
    run.phase = "waiting for approval";
    dispatchApproval({ type: "REQUIRED", req: data });
    dispatchQueue({ type: "PAUSE_QUEUE", reason: "Paused while waiting for approval." });
    if (hooks.signalAttention) hooks.signalAttention("approval", "Action needed: " + (data.command || data.tool || "approval"), "ap:" + (data.approval_id || run.runId));
    if (state.streamRafId !== null) {
      window.cancelAnimationFrame(state.streamRafId);
      hooks.flushStreamPatches();
    }
    hooks.renderActiveTaskStrip();
    updateWhisperBar();
    hooks.renderArrivalsAndGates();
    return;
  }
  if (eventType === "approval_resolved") {
    dispatchApproval({ type: "RESOLVED", approvalId: data.approval_id });
    run.phase = "continuing...";
    transitionWorkstream(run, { type: "APPROVAL_RESOLVED" });
    hooks.renderArrivalsAndGates();
    hooks.scheduleStreamPatch(run.localKey, { strip: true, approvals: true });
    return;
  }
  if (eventType === "lease_conflict") { state.leaseConflicts.push(data); hooks.renderArrivalsAndGates(); return; }
  if (eventType === "mcp_app_payload") {
    const appEntry = { run_id: data.run_id || run.runId || "", thread_id: data.thread_id || run.threadId || state.activeThreadId || "main", node_id: data.node_id || run.topicId || "", server: data.server || "external tool", tool: data.tool || "", taint_level: Number(data.taint_level || 3), resources: Array.isArray(data.resources) ? data.resources : [] };
    const appIdx = state.mcpApps.push(appEntry) - 1;
    state.arrivals.push({ kind: "mcp_app", appIdx, server: appEntry.server, tool: appEntry.tool });
    hooks.renderArrivalsAndGates();
    return;
  }
  if (eventType === "metrics") { if (data.timings && hooks.recordTimingEntry) hooks.recordTimingEntry(data.timings); return; }
  if (eventType === "budget_warning") {
    run.phase = "wrapping up (budget)...";
    updateWhisperBar(data.message || "Approaching spending cap; wrapping up...");
    hooks.scheduleStreamPatch(run.localKey, { strip: true });
    return;
  }
  if (eventType === "thought_delta") {
    run.thoughtText = appendThoughtDelta(run.thoughtText, data.text);
    const prevPhase = String(run.phase || "");
    const phaseChanged = prevPhase === "waiting for approval" || prevPhase === "starting..." || prevPhase === "routing..." || prevPhase.startsWith("running ");
    if (phaseChanged) run.phase = "thinking...";
    transitionWorkstream(run, { type: "THOUGHT_DELTA", text: data.text });
    hooks.scheduleStreamPatch(run.localKey, { text: true, workstream: true, strip: phaseChanged });
    return;
  }
  if (eventType === "text_delta") {
    run.replyText += data.text || "";
    const phaseChanged = run.phase !== "writing reply...";
    run.phase = "writing reply...";
    hooks.scheduleStreamPatch(run.localKey, { text: true, strip: phaseChanged });
    return;
  }
  if (eventType === "gate") {
    const sg = byId("checks");
    if (sg) { sg.state = data.passed ? "done" : "error"; sg.receipt = data.passed ? "passed" : "flagged"; }
    hooks.scheduleStreamPatch(run.localKey, { rail: true });
    return;
  }
  if (eventType === "error") {
    run.error = data.message || "Request failed.";
    run.rail.error = true;
    run.rail.summary = "Error";
    transitionWorkstream(run, { type: "ERROR", message: run.error });
    dispatchQueue({
      type: "RECORD_FAILED",
      text: run.userText,
      attachments: run.savedAttachments || [],
      topicId: run.topicId,
      threadId: run.threadId,
      error: run.error,
    });
    if (hooks.signalAttention) hooks.signalAttention("error", run.error, "err:" + (run.runId || run.localKey));
    showError(run.error);
    hooks.scheduleStreamPatch(run.localKey, { text: true, rail: true, strip: true });
    return;
  }
  if (eventType === "done") {
    if (data.timings && hooks.recordTimingEntry) hooks.recordTimingEntry(data.timings);
    if (state.showInternals && hooks.loadUsage) hooks.loadUsage();
    transitionWorkstream(run, { type: "DONE" });
    if (!run.rail.error && hooks.signalAttention) {
      hooks.signalAttention("done", run.nodeTitle || "Reply ready", "done:" + (run.runId || data.turn_id || run.localKey));
    }
    if ((data.ephemeral || run.ephemeral) && !run.rail.error) {
      state.ephemeralTurns.push({ threadId: run.threadId || state.activeThreadId || "main", userText: run.userText || "", replyText: data.reply_text || run.replyText || "", thoughtText: run.thoughtText || "" });
    }
    if (data.relay_summary && run.rail && run.rail.isRelay) {
      run.rail.total_ms = Number(data.relay_summary.total_ms || run.rail.total_ms || 0);
      if (Array.isArray(data.relay_summary.stages) && data.relay_summary.stages.length) run.rail.stages = data.relay_summary.stages;
    }
    run.rail.complete = true;
    run.rail.folded = true;
    if (!run.rail.error) {
      run.rail.summary = run.rail.isRelay ? "Relay: " + (run.rail.stages || []).length + " steps" : (run.nodeTitle || data.topic_id || "Done") + " | completed";
      if (data.turn_id) {
        const turnStateKey = (run.threadId || state.activeThreadId || "main") + ":turn-" + data.turn_id;
        state.lastRails.set("turn-" + data.turn_id, JSON.parse(JSON.stringify(run.rail)));
        if (run.thoughtText) state.lastThoughts.set(turnStateKey, run.thoughtText);
        if (run.ws.steps.length) state.lastWorkstreams.set(turnStateKey, JSON.parse(JSON.stringify(run.ws.steps)));
        const mergedPreviews = [];
        const seen = new Set();
        const addPrev = (p, u) => {
          const pathVal = String(p || "").trim();
          if (!pathVal || !isPreviewablePath(pathVal) || seen.has(pathVal)) return;
          const urlVal = u && String(u).startsWith("/api/preview/") ? String(u) : buildPreviewUrl(pathVal);
          if (urlVal) { seen.add(pathVal); mergedPreviews.push({ path: pathVal, url: urlVal }); }
        };
        if (Array.isArray(data.previewable_files)) data.previewable_files.forEach((f) => f && addPrev(f.path, f.url));
        run.ws.previewFiles.forEach((f) => f && addPrev(f.path, f.url));
        if (mergedPreviews.length) state.lastPreviews.set(turnStateKey, mergedPreviews);
      }
      const onOtherThread = Boolean(run.threadId && run.threadId !== state.activeThreadId);
      if ((state.activeStreams.size > 1 || isRunDocked(run) || onOtherThread) && !run.steered && data.halt_reason !== "steered_active_run") {
        const titleBase = run.nodeTitle || run.topicId || "Task";
        state.arrivals.push({
          threadId: run.threadId || state.activeThreadId, nodeId: run.topicId,
          title: onOtherThread ? titleBase + " (" + getThreadTitleById(run.threadId) + ")" : titleBase,
          summary: String(data.node_summary || data.reply_text || "completed").slice(0, 80),
        });
        hooks.renderArrivalsAndGates();
      }
    }
    if (!run.threadId || run.threadId === state.activeThreadId) hooks.scheduleStreamPatch(run.localKey, { rail: true, strip: true });
  }
}

export async function sendMessage(text, sendOpts) {
  const trimmed = (text || "").trim();
  if (!trimmed) return;
  const opts = sendOpts || {};
  const nowMs = Date.now();
  const submitSig = (state.activeThreadId || "main") + ":" + (opts.explicitTopic || "") + ":" + trimmed;
  if (state.lastSubmitSig === submitSig && nowMs - state.lastSubmitAt < 350) return;
  state.lastSubmitSig = submitSig;
  state.lastSubmitAt = nowMs;
  clearError();

  if (!opts.origin && !opts.explicitTopic && state.steerTarget && state.steerTarget.runId) {
    const target = state.steerTarget;
    hooks.setSteerTarget(null);
    updateWhisperBar("Steered " + (target.nodeTitle || target.nodeId));
    try {
      await apiJson("/api/runs/" + encodeURIComponent(target.runId) + "/steer", { method: "POST", body: JSON.stringify({ kind: "guidance", text: trimmed }) });
      if (opts.fromComposer && dom.promptInput && dom.promptInput.value.trim() === trimmed) {
        dom.promptInput.value = "";
        dom.promptInput.style.height = "auto";
        if (hooks.clearSavedDraftNow) hooks.clearSavedDraftNow(state.activeThreadId || "main");
      }
    } catch (err) {
      hooks.setSteerTarget(target);
      if (opts.fromComposer && hooks.restoreFailedDraft) hooks.restoreFailedDraft(trimmed);
      updateWhisperBar();
      showError("Could not steer active task: " + err.message);
    }
    return;
  }

  const isEphemeral = Boolean(state.ephemeralMode);
  const useRelay = !isEphemeral && !opts.origin && !opts.explicitTopic && (Boolean(opts.useRelay) || state.relayMode);
  if (useRelay && state.relayMode) setRelayMode(false);
  const savedAttachments = isEphemeral ? [] : (Array.isArray(opts.queuedAttachments) ? opts.queuedAttachments.slice() : state.pendingAttachments.slice());
  const attachedIds = savedAttachments.map((a) => a.note_id).filter(Boolean);
  if (!Array.isArray(opts.queuedAttachments) && attachedIds.length) {
    state.pendingAttachments = [];
    hooks.renderComposerAttachments();
  }

  const explicitTopic = opts.explicitTopic || null;
  const hintTopic = explicitTopic ? null : (state.viewTopic || null);
  const streamThreadId = state.activeThreadId || "main";
  const localKey = "k_" + Date.now() + "_" + Math.random().toString(16).slice(2, 6);
  const runObj = {
    localKey, runId: null, threadId: streamThreadId, userText: trimmed, savedAttachments, topicId: explicitTopic || null, ephemeral: isEphemeral,
    nodeTitle: isEphemeral ? "Off the record" : useRelay ? "Relay" : explicitTopic ? ((getNodeById(explicitTopic) && getNodeById(explicitTopic).title) || explicitTopic) : "Routing",
    turnId: null, executionTier: useRelay ? "work" : null, hasTools: false, hasWorkspaceTools: useRelay, toolCount: 0,
    fromDockedPane: Boolean(opts.fromDockedPane), phase: isEphemeral ? "off the record..." : (useRelay ? "starting relay..." : "starting..."),
    thoughtText: "", replyText: "", ws: createWorkstreamState(), error: null,
    rail: useRelay ? { isRelay: true, folded: false, complete: false, error: false, summary: "Starting relay...", total_ms: 0, steps: [], stages: [] } : createDynamicRail(),
  };
  state.activeStreams.set(localKey, runObj);
  if (hooks.signalAttention) hooks.signalAttention("running", runObj.nodeTitle, "run:" + localKey);
  if (opts.fromDockedPane) {
    state.dockedStreamKey = localKey;
    hooks.renderDockedTaskPane();
    if (dom.dockedTaskScroll) dom.dockedTaskScroll.scrollTop = dom.dockedTaskScroll.scrollHeight;
  }
  hooks.renderActiveTaskStrip();
  hooks.renderTimeline();
  updateWhisperBar();
  if (hooks.syncComposerStopButton) hooks.syncComposerStopButton();
  if (!opts.fromDockedPane && dom.chatScroll) dom.chatScroll.scrollTop = dom.chatScroll.scrollHeight;

  const chatBody = { message: trimmed, thread_id: streamThreadId, lens: state.lens, pack: state.selectedPack };
  if (state.planMode) chatBody.plan_only = true;
  if (isEphemeral) chatBody.ephemeral = true;
  if (attachedIds.length) chatBody.attached_note_ids = attachedIds;
  if (explicitTopic) chatBody.topic = explicitTopic;
  if (hintTopic) chatBody.hint_topic = hintTopic;
  if (opts.origin) chatBody.origin = opts.origin;
  if (opts.mcpServer) chatBody.mcp_server = opts.mcpServer;

  let draftCleared = false;
  try {
    const res = await fetch(useRelay ? "/api/relay" : "/api/chat", { method: "POST", headers: buildAuthHeaders({}, true), body: JSON.stringify(chatBody) });
    if (!res.ok || !res.body) {
      const errData = await res.json().catch(() => ({}));
      const errMsg = errData.error || (useRelay ? "Relay" : "Chat") + " stream failed with HTTP " + res.status;
      runObj.error = errMsg;
      if (savedAttachments.length && !state.pendingAttachments.length) {
        state.pendingAttachments = savedAttachments;
        hooks.renderComposerAttachments();
      }
      if (opts.fromComposer && hooks.restoreFailedDraft) hooks.restoreFailedDraft(trimmed);
      dispatchQueue({ type: "RECORD_FAILED", text: trimmed, attachments: savedAttachments, topicId: explicitTopic, threadId: streamThreadId, error: errMsg });
      if (handleAuthStatus(res.status, errMsg)) return;
      if (res.status === 409 && errData && Array.isArray(errData.unresolved_conflicts)) {
        hooks.renderMergeGuardHost();
        showError("Resolve the rule conflict above before sending your next message.");
        return;
      }
      throw new Error(errMsg);
    }
    if (opts.fromComposer) {
      if (dom.promptInput && dom.promptInput.value.trim() === trimmed) {
        dom.promptInput.value = "";
        dom.promptInput.style.height = "auto";
        if (hooks.clearSavedDraftNow) hooks.clearSavedDraftNow(streamThreadId);
      }
      draftCleared = true;
    }
    await readSseResponse(res, (evName, parsed, evId) => {
      if (evId) state.lastEventId = String(evId);
      applySseEvent(runObj, evName, parsed);
    });
  } catch (err) {
    const errText = (err && err.message) || "Request failed.";
    if (!runObj.error) {
      runObj.error = errText;
      dispatchQueue({ type: "RECORD_FAILED", text: trimmed, attachments: savedAttachments, topicId: explicitTopic, threadId: streamThreadId, error: errText });
    }
    if (opts.fromComposer && !draftCleared && hooks.restoreFailedDraft) hooks.restoreFailedDraft(trimmed);
    showError(errText);
  } finally {
    if (!runObj.error && Array.isArray(runObj.savedAttachments) && runObj.savedAttachments.length && hooks.revokeAttachmentList) {
      hooks.revokeAttachmentList(runObj.savedAttachments);
    }
    state.dirtyStreams.delete(localKey);
    state.peekStreamKeys.delete(localKey);
    if (state.dockedStreamKey === localKey) state.dockedStreamKey = null;
    state.activeStreams.delete(localKey);
    if (state.steerTarget && state.steerTarget.runId === runObj.runId) hooks.setSteerTarget(null);
    if (hooks.syncComposerStopButton) hooks.syncComposerStopButton();
    if (hooks.syncJumpTailButton) hooks.syncJumpTailButton();
    if (runObj.threadId && runObj.threadId !== state.activeThreadId) await hooks.refreshThreadsMeta();
    else {
      await hooks.refreshState(state.selectedPack);
      if (!runObj.ephemeral && state.folioOpen && state.folioMode === "inspect" && state.folioTab === "memory") hooks.loadMemory();
    }
    if (state.activeStreams.size === 0 && !runObj.error) {
      const qRes = dispatchQueue({ type: "RUN_IDLE" });
      const nextEff = qRes.effects.find((e) => e.type === "dispatch_queued");
      if (nextEff && nextEff.item) {
        sendMessage(nextEff.item.text, {
          fromQueue: true,
          queuedAttachments: nextEff.item.attachments || [],
          explicitTopic: nextEff.item.topicId || null,
        });
      }
    }
  }
}
