// Pure (state, event) -> { state, effects } UI state machines (zero DOM dependencies).
// Tested directly via `node --test tests/test_ui_machines.mjs`.

export const TOOL_OUTPUT_AUTO_SHOW_LINES = 5;
export const AUTO_SCROLL_PAUSE_THRESHOLD_PX = 10;

// ---------------------------------------------------------------------------
// 1. Drawer & Popover Machine (Single-Active-Surface Invariant)
// ---------------------------------------------------------------------------

export function createDrawerState() {
  return {
    popover: "none", // "none" | "thread" | "workspace" | "attach" | "cmdk"
    mobileSidebarOpen: false,
    memoryDrawer: { kind: "none", key: null }, // kind: "none" | "edit" | "history" | "forget"
    prefEditId: null, // active trait_id being edited in Working Preferences
    turnMenu: { kind: "none", key: null }, // kind: "none" | "menu" | "lens" | "remember" | "rehome"
  };
}

export function drawerMachine(prev, event) {
  const s = prev || createDrawerState();
  const ev = event || {};
  const effects = [];

  if (ev.type === "OPEN_POPOVER") {
    const target = String(ev.popover || "none");
    const nextPop = s.popover === target && ev.toggle ? "none" : target;
    const nextMobile = nextPop !== "none" ? false : s.mobileSidebarOpen;
    const nextEffects = [{ type: "sync_popovers", active: nextPop }];
    if (nextMobile !== s.mobileSidebarOpen) nextEffects.push({ type: "sync_mobile_sidebar", open: nextMobile });
    return {
      state: { ...s, popover: nextPop, mobileSidebarOpen: nextMobile },
      effects: nextEffects,
    };
  }
  if (ev.type === "CLOSE_POPOVER") {
    if (s.popover === "none" || (ev.popover && s.popover !== ev.popover)) {
      return { state: s, effects };
    }
    return {
      state: { ...s, popover: "none" },
      effects: [{ type: "sync_popovers", active: "none" }],
    };
  }
  if (ev.type === "TOGGLE_MOBILE_SIDEBAR") {
    const nextOpen = ev.open !== undefined ? Boolean(ev.open) : !s.mobileSidebarOpen;
    const nextPop = nextOpen ? "none" : s.popover;
    const nextEffects = [{ type: "sync_mobile_sidebar", open: nextOpen }];
    if (nextPop !== s.popover) nextEffects.push({ type: "sync_popovers", active: nextPop });
    return {
      state: { ...s, mobileSidebarOpen: nextOpen, popover: nextPop },
      effects: nextEffects,
    };
  }
  if (ev.type === "CLOSE_MOBILE_SIDEBAR") {
    if (!s.mobileSidebarOpen) return { state: s, effects };
    return {
      state: { ...s, mobileSidebarOpen: false },
      effects: [{ type: "sync_mobile_sidebar", open: false }],
    };
  }
  if (ev.type === "TOGGLE_MEMORY_DRAWER") {
    const kind = String(ev.kind || "none");
    const key = ev.key === undefined || ev.key === null ? null : String(ev.key);
    const same = s.memoryDrawer.kind === kind && s.memoryDrawer.key === key;
    const nextDrawer = same || kind === "none" || !key ? { kind: "none", key: null } : { kind, key };
    if (nextDrawer.kind === "history") {
      effects.push({ type: "fetch_memory_history", memoryId: key, subjectKey: ev.subjectKey || "" });
    }
    return { state: { ...s, memoryDrawer: nextDrawer, prefEditId: null }, effects };
  }
  if (ev.type === "CLOSE_MEMORY_DRAWER") {
    if (s.memoryDrawer.kind === "none") return { state: s, effects };
    return { state: { ...s, memoryDrawer: { kind: "none", key: null } }, effects };
  }
  if (ev.type === "TOGGLE_PREF_EDIT") {
    const tid = ev.traitId === undefined || ev.traitId === null ? null : String(ev.traitId);
    const nextId = !tid || s.prefEditId === tid ? null : tid;
    return {
      state: { ...s, prefEditId: nextId, memoryDrawer: { kind: "none", key: null } },
      effects: [{ type: "render_prefs" }],
    };
  }
  if (ev.type === "CLOSE_PREF_EDIT") {
    if (!s.prefEditId) return { state: s, effects };
    return { state: { ...s, prefEditId: null }, effects: [{ type: "render_prefs" }] };
  }
  if (ev.type === "SET_TURN_MENU") {
    const kind = String(ev.kind || "none");
    const key = ev.key === undefined || ev.key === null ? null : String(ev.key);
    const same = ev.toggle && s.turnMenu.kind === kind && s.turnMenu.key === key;
    const nextTurn = same || kind === "none" || !key ? { kind: "none", key: null } : { kind, key };
    return { state: { ...s, turnMenu: nextTurn }, effects };
  }
  if (ev.type === "ESCAPE") {
    if (s.popover !== "none") {
      return {
        state: { ...s, popover: "none" },
        effects: [{ type: "sync_popovers", active: "none" }],
      };
    }
    if (s.mobileSidebarOpen) {
      return {
        state: { ...s, mobileSidebarOpen: false },
        effects: [{ type: "sync_mobile_sidebar", open: false }],
      };
    }
    if (s.memoryDrawer.kind !== "none") {
      return {
        state: { ...s, memoryDrawer: { kind: "none", key: null } },
        effects: [{ type: "render_memory" }],
      };
    }
    if (s.prefEditId) {
      return {
        state: { ...s, prefEditId: null },
        effects: [{ type: "render_prefs" }],
      };
    }
    if (s.turnMenu.kind !== "none") {
      return {
        state: { ...s, turnMenu: { kind: "none", key: null } },
        effects: [{ type: "render_timeline" }],
      };
    }
    return { state: s, effects: [{ type: "escape_passthrough" }] };
  }
  if (ev.type === "RESET") {
    return {
      state: createDrawerState(),
      effects: [
        { type: "sync_popovers", active: "none" },
        { type: "sync_mobile_sidebar", open: false },
      ],
    };
  }
  return { state: s, effects };
}

// ---------------------------------------------------------------------------
// 2. Approval Machine (askIdentity Click Latch + Terminal Tombstones)
// ---------------------------------------------------------------------------

export function buildAskIdentity(req) {
  if (!req || typeof req !== "object") return "";
  return [
    String(req.approval_id || ""),
    String(req.run_id || ""),
    String(req.approval_nonce || ""),
  ].join(":");
}

export function createApprovalState() {
  return {
    pending: new Map(), // approvalId -> approvalReq (always scrollable: true)
    resolvedIds: new Set(), // terminal tombstones immune to stale snapshots
    inFlightAskIds: new Map(), // askIdentity -> attempt number
    openGateId: null,
    attemptSeq: 0,
  };
}

function cloneApprovalState(s) {
  return {
    pending: new Map(s.pending),
    resolvedIds: new Set(s.resolvedIds),
    inFlightAskIds: new Map(s.inFlightAskIds),
    openGateId: s.openGateId,
    attemptSeq: s.attemptSeq,
  };
}

export function approvalMachine(prev, event) {
  const s = prev || createApprovalState();
  const ev = event || {};
  const effects = [];

  if (ev.type === "REQUIRED") {
    const req = ev.req;
    if (!req || !req.approval_id) return { state: s, effects };
    const apId = String(req.approval_id);
    const next = cloneApprovalState(s);
    next.resolvedIds.delete(apId);
    next.pending.set(apId, {
      ...req,
      scrollable: true,
      ask_identity: buildAskIdentity(req),
    });
    return {
      state: next,
      effects: [{ type: "flush_stream_then_render_approvals", runId: req.run_id || "" }],
    };
  }

  if (ev.type === "RESOLVED") {
    const apId = String(ev.approvalId || "");
    if (!apId) return { state: s, effects };
    const next = cloneApprovalState(s);
    const prevReq = next.pending.get(apId);
    if (prevReq && prevReq.ask_identity) next.inFlightAskIds.delete(prevReq.ask_identity);
    next.resolvedIds.add(apId);
    next.pending.delete(apId);
    if (next.openGateId === apId) next.openGateId = null;
    return { state: next, effects: [{ type: "render_approvals" }] };
  }

  if (ev.type === "OPEN_GATE") {
    const apId = String(ev.approvalId || "");
    const next = cloneApprovalState(s);
    next.openGateId = next.openGateId === apId ? null : (next.pending.has(apId) ? apId : null);
    return { state: next, effects: [{ type: "render_approvals" }] };
  }

  if (ev.type === "SUBMIT") {
    const apId = String(ev.approvalId || "");
    const req = s.pending.get(apId);
    if (!apId || !req) return { state: s, effects };
    const askId = req.ask_identity || buildAskIdentity(req);
    if (s.inFlightAskIds.has(askId) || s.resolvedIds.has(apId)) {
      return { state: s, effects }; // Synchronous askIdentity double-click latch
    }
    const next = cloneApprovalState(s);
    next.attemptSeq += 1;
    const attempt = next.attemptSeq;
    next.inFlightAskIds.set(askId, attempt);
    next.resolvedIds.add(apId);
    next.pending.delete(apId);
    if (next.openGateId === apId) next.openGateId = null;
    return {
      state: next,
      effects: [
        { type: "render_approvals" },
        {
          type: "post_approval",
          attempt,
          askId,
          approvalId: apId,
          runId: String(ev.runId || req.run_id || ""),
          decision: String(ev.decision || "deny"),
          pattern: String(ev.pattern || ""),
          note: String(ev.note || ""),
          nonce: String(req.approval_nonce || ""),
          snapshotReq: req,
        },
      ],
    };
  }

  if (ev.type === "SUBMIT_OK") {
    const next = cloneApprovalState(s);
    if (ev.askId) next.inFlightAskIds.delete(ev.askId);
    return { state: next, effects };
  }

  if (ev.type === "SUBMIT_FAIL") {
    const apId = String(ev.approvalId || "");
    const next = cloneApprovalState(s);
    if (ev.askId) next.inFlightAskIds.delete(ev.askId);
    if (apId) next.resolvedIds.delete(apId);
    if (apId && ev.snapshotReq) {
      next.pending.set(apId, ev.snapshotReq);
      next.openGateId = apId;
    }
    return {
      state: next,
      effects: [
        { type: "render_approvals" },
        { type: "show_error", message: "Could not submit approval: " + (ev.message || "Request failed") },
      ],
    };
  }

  if (ev.type === "SYNC_SNAPSHOT") {
    const serverList = Array.isArray(ev.pendingApprovals) ? ev.pendingApprovals : [];
    const activeRunIds = new Set(Array.isArray(ev.activeRunIds) ? ev.activeRunIds.map(String) : []);
    const hasActiveStreams = Boolean(ev.hasActiveStreams);
    const next = cloneApprovalState(s);
    const merged = new Map();
    serverList.forEach((ap) => {
      if (ap && ap.approval_id && !next.resolvedIds.has(String(ap.approval_id))) {
        merged.set(String(ap.approval_id), {
          ...ap,
          scrollable: true,
          ask_identity: buildAskIdentity(ap),
        });
      }
    });
    // Preserve live SSE approvals for active streams when a stale HTTP snapshot lags behind SSE.
    next.pending.forEach((ap, apId) => {
      if (merged.has(apId) || next.resolvedIds.has(apId)) return;
      const runId = ap && ap.run_id ? String(ap.run_id) : "";
      if ((runId && activeRunIds.has(runId)) || (!runId && hasActiveStreams)) {
        merged.set(apId, ap);
      }
    });
    next.pending = merged;
    if (next.openGateId && !next.pending.has(next.openGateId)) {
      next.openGateId = null;
    }
    return { state: next, effects };
  }

  if (ev.type === "RESET") {
    return { state: createApprovalState(), effects: [{ type: "render_approvals" }] };
  }
  return { state: s, effects };
}

// ---------------------------------------------------------------------------
// 3. Workstream Machine (Chronological Steps + Smart Auto-Scroll + 5-Line Clamp)
// ---------------------------------------------------------------------------

export function countOutputLines(text) {
  const raw = String(text || "");
  if (!raw) return 0;
  return raw.replace(/\r\n?/g, "\n").split("\n").length;
}

export function createWorkstreamState() {
  return {
    phase: "starting",
    turnState: { phase: "streaming", seq: 0, anchor_event_id: null, topic_id: "" },
    steps: [], // ordered: { kind: "reasoning" | "tool", ... }
    previewFiles: [], // { path, url }
    shouldFollow: true,
    collapsedTrail: false,
    foldCount: 0,
    unfoldCount: 0,
    lastCheckpointMode: "",
    done: false,
    error: null,
  };
}

export function workstreamMachine(prev, event) {
  const s = prev || createWorkstreamState();
  const ev = event || {};
  const effects = [];

  if (ev.type === "TURN_STATE") {
    const ts = ev.turnState && typeof ev.turnState === "object" ? ev.turnState : null;
    if (!ts) return { state: s, effects };
    const nextSeq = Number(ts.seq || 0);
    if (nextSeq > 0 && nextSeq < Number(s.turnState.seq || 0)) {
      return { state: s, effects }; // Reject out-of-order stale frame
    }
    return {
      state: {
        ...s,
        turnState: {
          phase: String(ts.phase || s.turnState.phase || "streaming"),
          seq: nextSeq || s.turnState.seq,
          anchor_event_id: ts.anchor_event_id ?? s.turnState.anchor_event_id,
          topic_id: String(ts.topic_id || s.turnState.topic_id || ""),
        },
      },
      effects,
    };
  }

  if (ev.type === "THOUGHT_DELTA") {
    const chunk = String(ev.text || "");
    if (!chunk) return { state: s, effects };
    const steps = s.steps.slice();
    const last = steps.length ? steps[steps.length - 1] : null;
    if (last && last.kind === "reasoning") {
      const prevTxt = String(last.text || "");
      const joined = prevTxt && !/\n\s*$/.test(prevTxt) && /^\s*\*\*\S/.test(chunk)
        ? prevTxt + "\n\n" + chunk.replace(/^\s+/, "")
        : prevTxt + chunk;
      steps[steps.length - 1] = { ...last, text: joined };
    } else {
      steps.push({ kind: "reasoning", text: chunk });
    }
    return {
      state: {
        ...s,
        phase: "thinking...",
        turnState: { ...s.turnState, phase: "streaming" },
        steps,
      },
      effects: [{ type: "patch_workstream" }],
    };
  }

  if (ev.type === "TOOL_CALL") {
    const steps = s.steps.slice();
    const name = String(ev.name || "tool");
    const callId = String(ev.callId || "tc_" + (steps.length + 1));
    steps.push({
      kind: "tool",
      callId,
      name,
      target: String(ev.target || ""),
      status: "running",
      preview: "",
      lineCount: 0,
      autoExpand: true,
      expanded: false,
      writtenFile: "",
      previewUrl: "",
    });
    return {
      state: { ...s, phase: "running " + name + "...", steps },
      effects: [{ type: "patch_workstream" }],
    };
  }

  if (ev.type === "TOOL_RESULT") {
    const steps = s.steps.slice();
    const cid = String(ev.callId || "");
    const name = String(ev.name || "tool");
    let idx = -1;
    for (let i = steps.length - 1; i >= 0; i -= 1) {
      const st = steps[i];
      if (st && st.kind === "tool" && ((cid && st.callId === cid) || (!cid && st.status === "running" && st.name === name))) {
        idx = i;
        break;
      }
    }
    const preview = String(ev.preview || "").slice(0, 600);
    const lineCount = countOutputLines(preview);
    const autoExpand = lineCount <= TOOL_OUTPUT_AUTO_SHOW_LINES;
    const writtenFile = String(ev.writtenFile || "").trim();
    const previewUrl = String(ev.previewUrl || "").trim();
    const base = idx >= 0
      ? steps[idx]
      : { kind: "tool", callId: cid || "tr_" + steps.length, name, target: String(ev.target || ""), expanded: false };
    const updated = {
      ...base,
      target: base.target || String(ev.target || ""),
      status: ev.isError ? "error" : "done",
      preview,
      lineCount,
      autoExpand,
      writtenFile: writtenFile || base.writtenFile || "",
      previewUrl: previewUrl || base.previewUrl || "",
    };
    if (idx >= 0) steps[idx] = updated;
    else steps.push(updated);

    const previewFiles = s.previewFiles.slice();
    if (writtenFile && previewUrl && !previewFiles.some((f) => f.path === writtenFile)) {
      previewFiles.push({ path: writtenFile, url: previewUrl });
    }
    return {
      state: {
        ...s,
        phase: "thinking...",
        turnState: { ...s.turnState, phase: "streaming" },
        steps,
        previewFiles,
      },
      effects: [{ type: "patch_workstream" }],
    };
  }

  if (ev.type === "APPROVAL_RESOLVED") {
    return {
      state: {
        ...s,
        phase: "continuing...",
        turnState: { ...s.turnState, phase: "streaming" },
      },
      effects: [{ type: "patch_workstream" }],
    };
  }

  if (ev.type === "CONTEXT_FOLD") {
    const mode = ev.checkpointMode === "tentative" ? "tentative" : "crystallized";
    const foldCount = Math.max(Number(s.foldCount || 0) + 1, Number(ev.foldCount || 0));
    return {
      state: {
        ...s,
        foldCount,
        lastCheckpointMode: mode,
        phase: mode === "tentative" ? "tentative checkpoint..." : "checkpointing context...",
      },
      effects: [{ type: "patch_workstream" }],
    };
  }

  if (ev.type === "TRACE_UNFOLD") {
    const unfoldCount = Number(s.unfoldCount || 0) + 1;
    return {
      state: {
        ...s,
        unfoldCount,
        phase: "recovering archived trace...",
      },
      effects: [{ type: "patch_workstream" }],
    };
  }

  if (ev.type === "TOGGLE_TOOL_OUTPUT") {
    const cid = String(ev.callId || "");
    const steps = s.steps.map((st) => (st && st.kind === "tool" && st.callId === cid ? { ...st, expanded: !st.expanded } : st));
    return { state: { ...s, steps }, effects: [{ type: "patch_workstream" }] };
  }

  if (ev.type === "SCROLL") {
    const dist = Math.max(0, Number(ev.distanceFromBottom || 0));
    const shouldFollow = dist < AUTO_SCROLL_PAUSE_THRESHOLD_PX;
    if (shouldFollow === s.shouldFollow) return { state: s, effects };
    return { state: { ...s, shouldFollow }, effects };
  }

  if (ev.type === "JUMP_TAIL") {
    if (s.shouldFollow) return { state: s, effects };
    return { state: { ...s, shouldFollow: true }, effects: [{ type: "scroll_to_tail" }] };
  }

  if (ev.type === "DONE") {
    return {
      state: {
        ...s,
        done: true,
        collapsedTrail: true,
        phase: "completed",
        turnState: { ...s.turnState, phase: "completed" },
      },
      effects: [{ type: "collapse_workstream" }],
    };
  }

  if (ev.type === "ERROR") {
    return {
      state: {
        ...s,
        done: true,
        error: String(ev.message || "Request failed"),
        phase: "error",
        turnState: { ...s.turnState, phase: "error" },
      },
      effects: [{ type: "patch_workstream" }],
    };
  }

  return { state: s, effects };
}

// ---------------------------------------------------------------------------
// 4. Rollback Machine (Turn/File Undo + 409 Conflict Confirmation + Guard)
// ---------------------------------------------------------------------------

export function createRollbackState() {
  return {
    phase: "idle", // "idle" | "pending" | "conflict_409" | "undone" | "error"
    turnId: null,
    paths: null,
    conflicts: null,
    conflictPaths: null,
    lastUndoneTurnId: null,
    error: "",
    attemptSeq: 0,
  };
}

export function rollbackMachine(prev, event) {
  const s = prev || createRollbackState();
  const ev = event || {};
  const effects = [];

  if (ev.type === "REQUEST") {
    const tid = Number(ev.turnId || 0);
    if (!tid || s.phase === "pending") return { state: s, effects }; // Double-click guard
    const attempt = s.attemptSeq + 1;
    const paths = Array.isArray(ev.paths) && ev.paths.length ? ev.paths.slice() : null;
    return {
      state: {
        ...s,
        phase: "pending",
        turnId: tid,
        paths,
        conflicts: null,
        conflictPaths: null,
        error: "",
        attemptSeq: attempt,
      },
      effects: [{ type: "post_rollback", attempt, turnId: tid, paths, force: Boolean(ev.force) }],
    };
  }

  if (ev.type === "SUCCESS") {
    if (ev.attempt !== undefined && ev.attempt !== s.attemptSeq) return { state: s, effects };
    return {
      state: {
        ...s,
        phase: "undone",
        conflicts: null,
        conflictPaths: null,
        lastUndoneTurnId: s.turnId,
        error: "",
      },
      effects: [{ type: "rollback_done", turnId: s.turnId }],
    };
  }

  if (ev.type === "CONFLICT_409") {
    if (ev.attempt !== undefined && ev.attempt !== s.attemptSeq) return { state: s, effects };
    const conflicts = Array.isArray(ev.conflicts) ? ev.conflicts.slice() : [];
    return {
      state: {
        ...s,
        phase: "conflict_409",
        conflicts,
        conflictPaths: s.paths,
        error: "",
      },
      effects: [{ type: "render_diff_pane" }],
    };
  }

  if (ev.type === "CONFIRM_FORCE") {
    if (s.phase !== "conflict_409" || !s.turnId) return { state: s, effects };
    const attempt = s.attemptSeq + 1;
    return {
      state: {
        ...s,
        phase: "pending",
        conflicts: null,
        error: "",
        attemptSeq: attempt,
      },
      effects: [{ type: "post_rollback", attempt, turnId: s.turnId, paths: s.conflictPaths, force: true }],
    };
  }

  if (ev.type === "CANCEL_CONFLICT") {
    return {
      state: { ...s, phase: "idle", conflicts: null, conflictPaths: null, error: "" },
      effects: [{ type: "render_diff_pane" }],
    };
  }

  if (ev.type === "ERROR") {
    if (ev.attempt !== undefined && ev.attempt !== s.attemptSeq) return { state: s, effects };
    return {
      state: { ...s, phase: "error", error: String(ev.message || "Rollback failed") },
      effects: [{ type: "show_error", message: String(ev.message || "Rollback failed") }],
    };
  }

  if (ev.type === "RESET") {
    return { state: createRollbackState(), effects };
  }

  return { state: s, effects };
}
