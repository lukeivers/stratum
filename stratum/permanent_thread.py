"""Infinite permanent conversation engine backed by composable event-projected `StackNode` contexts."""
from __future__ import annotations

import copy
import fcntl
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

from stratum.contracts import (
    DEFAULT_SCOPE_REGISTRY,
    ActiveRunRegistry,
    CancellationToken,
    ConstraintRecord,
    HandbackReceipt,
    HarnessEvent,
    ReviewVerdict,
    RouterDecision,
    StackExecutionPlan,
    StackNode,
    StageSpec,
    SteerMessage,
    SteerQueue,
    TrustTier,
    TurnTiming,
    classify_domain_scope_offline,
    make_nonce_envelope,
    normalize_scope_slug,
    now_iso_utc,
)
from stratum.engine import (
    DEFAULT_DISTILLER_MODEL,
    DEFAULT_MODEL,
    EventCallback,
    InteractionsBackend,
    calculate_cost_usd,
    emit_event,
    estimate_tokens,
    extract_text_from_content,
    make_model_output_step,
    make_user_step,
)
from stratum.fold_physics import (
    CONTEXT_PRESSURE_RATIO,
    FoldDecision,
    estimate_expected_remaining_calls,
    evaluate_masking_breakeven,
    get_model_context_window,
    should_fold_for_physics,
)
from stratum.fold_state import (
    ConvergenceAssessment,
    DependencyContactMap,
    FoldArchiveRecord,
    VerifiedUnitLedger,
    assess_convergence,
    plan_step_output_masking,
)
from stratum.folding import AgentLoopRunner, AgentRunResult, DistillerFn, PhaseFoldingController
from stratum.fs_atomic import atomic_write_json, atomic_write_text
from stratum.media import (
    MEDIA_DATA_FRAMING_NOTICE,
    estimate_media_block_tokens,
    load_media_blocks_for_notes,
)
from stratum.memory_consolidator import sync_commit_t1_turn
from stratum.memory_recall import MemoryRecallEngine
from stratum.profile_stack import (
    ProfileObserver,
    UserProfileStack,
    run_recipient_experience_review,
    strip_fenced_and_quoted,
)
from stratum.server_preview import is_previewable_relpath
from stratum.skills import (
    SkillPack,
    SkillRegistry,
    SkillRouter,
    render_active_skills_block,
)
from stratum.stack_notes import _resolve_safe_workspace_file
from stratum.terrain import TerrainReport
from stratum.tools import WorkspaceTools
from stratum.turn_snapshots import commit_turn_snapshot_manifest, summarize_turn_manifest

TopicRouterFn = Callable[[str, list[str]], str | None]
logger = logging.getLogger(__name__)


@dataclass
class TimelineEvent:
    turn_id: int
    timestamp: str
    role: str  # "user" | "assistant"
    topic_id: str
    text: str
    constraints: list[str] = field(default_factory=list)
    est_tokens: int = 0
    node_id: str = ""
    parent_node_id: str = ""
    run_id: str = ""
    node_title: str = ""
    original_draft: str = ""
    review_verdict: dict[str, Any] | None = None
    trace_path: str = ""
    execution_tier: str = "work"
    event_kind: str = ""
    relay_summary: dict[str, Any] | None = None
    turn_changes: dict[str, Any] | None = None
    provenance: int = int(TrustTier.T1_HUMAN_DIRECT)
    thought_text: str = ""
    workstream_steps: list[dict[str, Any]] = field(default_factory=list)
    previewable_files: list[str] = field(default_factory=list)
    truncated: bool = False

    def __post_init__(self) -> None:
        if not self.node_id:
            self.node_id = self.topic_id
        elif not self.topic_id:
            self.topic_id = self.node_id

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "turn_id": self.turn_id,
            "timestamp": self.timestamp,
            "role": self.role,
            "topic_id": self.topic_id,
            "node_id": self.node_id,
            "node_title": self.node_title or self.topic_id.replace("_", " ").title(),
            "parent_node_id": self.parent_node_id,
            "run_id": self.run_id,
            "text": self.text,
            "constraints": self.constraints,
            "est_tokens": self.est_tokens,
            "execution_tier": self.execution_tier,
            "provenance": int(self.provenance),
        }
        if self.original_draft:
            out["original_draft"] = self.original_draft
        if self.review_verdict:
            out["review_verdict"] = self.review_verdict
        if self.trace_path:
            out["trace_path"] = self.trace_path
        if self.event_kind:
            out["event_kind"] = self.event_kind
        if self.relay_summary:
            out["relay_summary"] = self.relay_summary
        if self.turn_changes:
            out["turn_changes"] = self.turn_changes
        if self.thought_text:
            out["thought_text"] = self.thought_text
        if self.workstream_steps:
            out["workstream_steps"] = self.workstream_steps
        if self.previewable_files:
            out["previewable_files"] = self.previewable_files
        if self.truncated:
            out["truncated"] = True
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TimelineEvent":
        tid = str(data.get("node_id") or data.get("topic_id") or "general")
        raw_ws = data.get("workstream_steps")
        raw_prev = data.get("previewable_files")
        return cls(
            turn_id=int(data["turn_id"]),
            timestamp=str(data.get("timestamp", "")),
            role=str(data["role"]),
            topic_id=tid,
            node_id=tid,
            parent_node_id=str(data.get("parent_node_id", "")),
            run_id=str(data.get("run_id", "")),
            node_title=str(data.get("node_title", "")),
            text=str(data["text"]),
            constraints=list(data.get("constraints", [])),
            est_tokens=int(data.get("est_tokens", 0)),
            original_draft=str(data.get("original_draft", "")),
            review_verdict=data.get("review_verdict"),
            trace_path=str(data.get("trace_path", "")),
            execution_tier=str(data.get("execution_tier") or "work"),
            event_kind=str(data.get("event_kind") or ""),
            relay_summary=data.get("relay_summary") if isinstance(data.get("relay_summary"), dict) else None,
            turn_changes=data.get("turn_changes") if isinstance(data.get("turn_changes"), dict) else None,
            provenance=int(data.get("provenance", int(TrustTier.T1_HUMAN_DIRECT))),
            thought_text=str(data.get("thought_text") or ""),
            workstream_steps=[dict(s) for s in raw_ws if isinstance(s, dict)] if isinstance(raw_ws, list) else [],
            previewable_files=[str(p) for p in raw_prev if isinstance(p, str) and p.strip()] if isinstance(raw_prev, list) else [],
            truncated=bool(data.get("truncated", False)),
        )


@dataclass
class ThreadTurnResult:
    turn_id: int
    topic_id: str
    reply_text: str
    working_context_tokens: int
    bridge_tokens: int
    folded_this_turn: bool
    cost_usd: float
    distill_cost_usd: float
    run_id: str = ""
    node_id: str = ""
    halt_reason: str = "completed"
    tool_calls: int = 0
    active_skills: list[str] = field(default_factory=list)
    review_verdict: ReviewVerdict | None = None
    trace_path: str = ""
    original_draft: str = ""
    execution_tier: Literal["fast", "work"] = "work"
    router_decision: RouterDecision | None = None
    timings: TurnTiming | None = None
    turn_changes: dict[str, Any] | None = None
    truncated: bool = False

    def __post_init__(self) -> None:
        if not self.node_id:
            self.node_id = self.topic_id




def _seconds_since_iso(ts: str) -> float | None:
    """Return elapsed non-negative seconds since an ISO-8601 UTC timestamp, or None if unparseable."""
    raw = str(ts or "").strip()
    if not raw:
        return None
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(norm)
    except ValueError as exc:
        logging.getLogger(__name__).debug("Unparseable topic timestamp %r: %s", raw, exc)
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())


def project_node_turn_counts(events: list[TimelineEvent]) -> dict[str, int]:
    """Pure event-sourced projection of user turn counts per node_id from the append-only event log."""
    counts: dict[str, int] = {}
    for ev in events:
        if ev.role == "user":
            nid = ev.node_id or ev.topic_id
            if nid:
                counts[nid] = counts.get(nid, 0) + 1
    return counts


def sync_node_projections(events: list[TimelineEvent], nodes: dict[str, StackNode]) -> bool:
    """Reconcile mutable `StackNode.turn_count` from the append-only event log (preserving legacy seed-only nodes)."""
    if not events:
        return False
    projected = project_node_turn_counts(events)
    nodes_with_any_event = {ev.node_id or ev.topic_id for ev in events if (ev.node_id or ev.topic_id)}
    changed = False
    for nid, node in nodes.items():
        if nid in projected:
            if node.turn_count != projected[nid]:
                node.turn_count = projected[nid]
                changed = True
        elif nid in nodes_with_any_event or node.steps:
            if node.turn_count != 0:
                node.turn_count = 0
                changed = True
    return changed


def project_topic_summary(node: StackNode, events: list[TimelineEvent]) -> dict[str, Any]:
    """Pure read-only projection summarizing a StackNode against the append-only event log."""
    projected = project_node_turn_counts(events)
    tc = projected.get(node.node_id, node.turn_count) if events else node.turn_count
    return {
        "node_id": node.node_id,
        "title": node.title,
        "turn_count": tc,
        "index_visible": node.index_visible,
        "modified_files": list(node.modified_files),
    }

_TOPIC_TAG_RE = re.compile(r"\[(?:topic|project)\s*:\s*([a-zA-Z0-9_-]{2,40})\]", re.IGNORECASE)
_PROJECT_MENTION_RE = re.compile(r"\bproject\s+([a-z0-9][a-z0-9_-]{0,24})\b", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_-]{2,}")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "what", "when", "where",
    "into", "about", "your", "please", "need", "want", "apply", "also", "then", "just",
    "make", "sure", "using", "turn", "constraint", "project", "topic", "update", "status",
})
_CONSTRAINT_CUES = (
    "constraint:", "rule:", "decision:", "approved:", "budget", "cap", "ceiling",
    "deadline", "must ", "never ", "always ", "do not ", "locked ", "limit ",
    "required", "no more than",
    "remember that", "remember:", "please remember", "from now on",
    "going forward", "i prefer", "my preference is", "no emojis", "no emoji",
    "always use", "never use",
)
_STEER_CUES = ("stop", "wait", "actually", "instead", "don't", "do not", "hold on", "change direction")
_PARALLEL_CUE_RE = re.compile(
    r"\b(?:while\s+that'?s|meanwhile|in\s+the\s+meantime|on\s+the\s+side|in\s+parallel|separately|unrelated|quick\s+side\s+question)\b",
    re.IGNORECASE,
)
_ANAPHORIC_FOLLOWUP_RE = re.compile(
    r"^(?:ok|okay|yes|yeah|yep|sure|go\s+ahead|do\s+(?:it|option|that)|apply|run|sounds\s+good|let'?s\s+do|ship|fix|what\s+about|and\s+what|why)\b",
    re.IGNORECASE,
)
_CASUAL_FAST_RE = re.compile(
    r"^(?:(?:hi|hello|hey|yo|ping|thanks|thank\s+you|good\s+(?:morning|afternoon|evening))[\s!?.]*$|"
    r".*\b(?:ping|weather|forecast|temperature|capital\s+of|joke|trivia)\b)",
    re.IGNORECASE,
)

FRONT_DOOR_ROUTER_SYSTEM_PROMPT = (
    "You are a fast semantic topic and execution-tier router for Stratum. "
    "Given an open-topic table (node_id | title | status | kind | last_turn), optional viewing hint_topic, and the latest user message, "
    'return ONLY compact JSON: {"topic_action":"continue|new|steer|parallel_fork","target_node_id":"<existing_id_or_slug>",'
    '"parent_node_id":"<running_id_if_parallel_fork_else_empty>","execution_tier":"fast|work",'
    '"domain_scope":"code|ui|writing|ops|research|finance|legal|medical|general","recall_concepts":["<0-6 normalized concepts>"],"reason":"<short>"}. '
    "Rules: "
    "(1) Keep `general` strictly for greetings and casual banter. For any substantive code, review, debugging, research, architecture, or multi-step task, set topic_action=\"new\" with a concise snake_case slug (e.g. `code_review`, `auth_fix`, `weather_check`). "
    "(2) Zero blocking on status=running nodes (3-way split): "
    "  - `steer`: ONLY when the message directly modifies, corrects, or adds criteria to the in-flight run itself (stop, wait, actually, instead, also check X in that run). "
    "  - `parallel_fork`: same domain as a running node, but an independent/side question needing its domain context without interrupting the run (set `parent_node_id` to the running node and `target_node_id` to a fresh short slug). "
    "  - `new`: unrelated domain, casual chat, or side lookup (`while that's happening...`, `meanwhile...`, weather, trivia) with a fresh slug. "
    "(3) A `Currently viewing topic` hint is soft context for natural follow-ups; ignore it whenever the message is unrelated or uses parallel phrasing. "
    "(4) Choose execution_tier=\"fast\" for greetings, casual opinions, brief definitions, or simple weather/web lookups needing zero workspace files, edits, tests, or MCP calls. Choose execution_tier=\"work\" for any code/repo/file/test/MCP/architecture/multi-step task or direct follow-up continuing an active work topic. "
    'Examples: '
    'Msg "hi" -> {"topic_action":"continue","target_node_id":"general","parent_node_id":"","execution_tier":"fast","reason":"greeting"}; '
    'Msg "do a quick review of your code" (only general open) -> {"topic_action":"new","target_node_id":"code_review","parent_node_id":"","execution_tier":"work","reason":"codebase review"}; '
    'Msg "also check for race conditions in that review" (code_review running) -> {"topic_action":"steer","target_node_id":"code_review","parent_node_id":"","execution_tier":"work","reason":"steer running review"}; '
    'Msg "what is the current release state of the harness?" (code_review running) -> {"topic_action":"parallel_fork","target_node_id":"harness_release_state","parent_node_id":"code_review","execution_tier":"work","reason":"same-domain parallel question"}; '
    'Msg "while that\'s happening, how\'s the weather?" (code_review running) -> {"topic_action":"new","target_node_id":"weather_check","parent_node_id":"","execution_tier":"fast","reason":"unrelated parallel weather lookup"}; '
    'Msg "ok do option A" (code_review idle) -> {"topic_action":"continue","target_node_id":"code_review","parent_node_id":"","execution_tier":"work","reason":"follow-up on code review"}.'
)

def _slugify(text: str) -> str:
    tokens = [w for w in _WORD_RE.findall(text.lower()) if w not in _STOPWORDS]
    if not tokens:
        return "general"
    return "_".join(tokens[:3])[:36]


def extract_constraints(
    text: str,
    *,
    provenance: TrustTier = TrustTier.T1_HUMAN_DIRECT,
) -> list[str]:
    """Extract durable constraint/decision sentences ONLY from direct human turns (fences/quotes stripped)."""
    if provenance != TrustTier.T1_HUMAN_DIRECT:
        return []
    stripped = strip_fenced_and_quoted(text)
    clean = stripped.replace("\u2014", " - ").strip()
    found: list[str] = []
    for raw_sent in re.split(r"(?<=[.!?])\s+|\n+", clean):
        sent = raw_sent.strip(" -*")
        if len(sent) < 10:
            continue
        low = sent.lower()
        if any(cue in low for cue in _CONSTRAINT_CUES) and sent not in found:
            found.append(sent[:280])
    return found


def classify_execution_tier_offline(
    user_text: str,
    *,
    lens: str = "balanced",
    target_node: StackNode | None = None,
    has_active_skills: bool = False,
    is_new_topic: bool = False,
) -> tuple[Literal["fast", "work"], str]:
    """Deterministic <1ms model-effort tier classifier (`fast` vs `work`); never strips workspace tools."""
    norm_lens = (lens or "balanced").strip().lower()
    if norm_lens == "rigorous":
        return "work", "rigorous_lens_forces_work"
    if has_active_skills:
        return "work", "active_skill_requires_work"
    text = (user_text or "").strip()
    if norm_lens == "fast":
        return "fast", "fast_lens_selected"
    if (
        not is_new_topic
        and target_node is not None
        and target_node.node_id != "general"
        and (
            target_node.modified_files
            or target_node.read_ledger
            or int(target_node.taint_level) >= int(TrustTier.T2_LOCAL_WORKSPACE)
        )
    ):
        return "work", "continuing_workspace_topic"
    if _CASUAL_FAST_RE.match(text) and "\n" not in text and len(text) <= 120 and "```" not in text:
        return "fast", "casual_or_greeting_fast_path"
    return "work", "default_work_tier"



def classify_running_overlap(user_text: str, running_node: StackNode) -> bool:
    """Return True only when user_text clearly intends to steer an already-running node."""
    low = (user_text or "").lower()
    if any(cue in low for cue in _STEER_CUES):
        return True
    q_words = {w for w in _WORD_RE.findall(low) if w not in _STOPWORDS}
    n_words = set(running_node.keywords) | set(_WORD_RE.findall(running_node.node_id.replace("_", " ")))
    return len(q_words & n_words) >= 2

HEAVY_TOOL_TRACE_TOKENS = 3500
_INTERNAL_USER_STEP_PREFIXES = (
    "[Mid-Stream User Steering]:",
    "[Continuation]:",
    "[Budget notice:",
    "MECHANICAL_GATE_FAILED:",
    "[Phase boundary fold",
    "[Tentative discovery checkpoint",
    "[Targeted trace recovery",
)


def _is_turn_entry_user_step(step: dict[str, Any]) -> bool:
    if not isinstance(step, dict) or step.get("type") not in ("user_input", "user"):
        return False
    txt = extract_text_from_content(step.get("content")).lstrip()
    return not txt.startswith(_INTERNAL_USER_STEP_PREFIXES)


def _has_balanced_tool_calls(steps: list[dict[str, Any]]) -> bool:
    pending: set[str] = set()
    seen_calls: set[str] = set()
    in_results = False
    for st in steps:
        if not isinstance(st, dict):
            continue
        stype = st.get("type")
        if stype == "function_call":
            if in_results and pending:
                return False
            cid = str(st.get("id") or "").strip()
            if not cid or cid in seen_calls:
                return False
            pending.add(cid)
            seen_calls.add(cid)
            in_results = False
        elif stype == "function_result":
            cid = str(st.get("call_id") or "").strip()
            if not cid or cid not in pending:
                return False
            pending.remove(cid)
            in_results = bool(pending)
        elif stype == "thought":
            if in_results and pending:
                return False
        else:
            if pending:
                return False
    return not pending


def _select_safe_recent_tail(steps: list[dict[str, Any]], tail_cap: int) -> list[dict[str, Any]]:
    """Select a recent turn tail that never splits a function_call/function_result pair."""
    if not steps:
        return []
    last_u = next((i for i in range(len(steps) - 1, -1, -1) if _is_turn_entry_user_step(steps[i])), None)
    if last_u is None:
        return []
    cand = steps[last_u:]
    if _has_balanced_tool_calls(cand) and estimate_tokens(json.dumps(cand)) <= tail_cap:
        return cand
    last_out = next(
        (st for st in reversed(cand[1:]) if isinstance(st, dict) and st.get("type") == "model_output"),
        None,
    )
    compact = [cand[0], last_out] if last_out is not None else [cand[0]]
    if estimate_tokens(json.dumps(compact)) <= tail_cap:
        return compact
    return []


def _slice_fast_prefix_steps(steps: list[dict[str, Any]], limit: int = 4) -> list[dict[str, Any]]:
    """Slice recent steps for fast tier starting at a clean user turn boundary."""
    if not steps:
        return []
    tail = steps[-max(1, int(limit)) :]
    first_u = next((i for i, st in enumerate(tail) if _is_turn_entry_user_step(st)), None)
    if first_u is None:
        return []
    sliced = tail[first_u:]
    return sliced if _has_balanced_tool_calls(sliced) else []


def _strip_media_from_step(step: dict[str, Any]) -> dict[str, Any]:
    content = step.get("content")
    if not isinstance(content, list):
        return step
    has_media = any(isinstance(b, dict) and b.get("type") in ("image", "document") for b in content)
    if not has_media:
        return step
    kept = [b for b in content if not (isinstance(b, dict) and b.get("type") in ("image", "document"))]
    if not kept:
        kept = [{"type": "text", "text": "[Attached media omitted from persisted history]"}]
    cloned = copy.deepcopy(step)
    cloned["content"] = kept
    return cloned


def _prepare_warm_turn_steps(
    phase_steps: list[dict[str, Any]],
    *,
    reply_text: str,
    raw_reply: str,
) -> list[dict[str, Any]]:
    """Clone raw turn steps for append-only inter-turn KV-cache warmth without mutating prefix steps."""
    out = [_strip_media_from_step(copy.deepcopy(st)) for st in phase_steps if isinstance(st, dict)]
    if not out:
        return out
    if reply_text and reply_text != raw_reply and out[-1].get("type") == "model_output":
        out[-1] = make_model_output_step(reply_text)
    elif reply_text and out[-1].get("type") != "model_output":
        out.append(make_model_output_step(reply_text))
    return out


def _find_turn_step_slice(steps: list[dict[str, Any]], user_text: str) -> tuple[int, int] | None:
    """Locate the `[start, end)` slice for a user turn across either compact or warm multi-hop steps."""
    for i in range(len(steps) - 1, -1, -1):
        st = steps[i]
        if not _is_turn_entry_user_step(st):
            continue
        txt = extract_text_from_content(st.get("content"))
        if txt == user_text or txt.endswith(f"\n\n---\n\n{user_text}") or txt.endswith(f"\n\n{user_text}"):
            end_i = next(
                (j for j in range(i + 1, len(steps)) if _is_turn_entry_user_step(steps[j])),
                len(steps),
            )
            return i, end_i
    return None


def _scrub_step_payload(
    st: dict[str, Any],
    *,
    matches: Callable[[str], bool],
    note_id: str,
) -> bool:
    """Scrub matching terms across user/assistant content, tool results, tool args, and thoughts."""
    hit = False
    txt = extract_text_from_content(st.get("content"))
    if txt and (matches(txt) or (note_id and note_id in txt)):
        st["content"] = [{"type": "text", "text": "[Forgotten by user]"}]
        hit = True
    res_txt = extract_text_from_content(st.get("result"))
    if res_txt and (matches(res_txt) or (note_id and note_id in res_txt)):
        st["result"] = [{"type": "text", "text": "[Forgotten by user]"}]
        hit = True
    if st.get("type") == "function_call" and st.get("arguments") is not None:
        args_blob = json.dumps(st.get("arguments"), ensure_ascii=False)
        if matches(args_blob) or (note_id and note_id in args_blob):
            st["arguments"] = {"redacted": "[Forgotten by user]"}
            hit = True
    sum_txt = extract_text_from_content(st.get("summary"))
    if sum_txt and (matches(sum_txt) or (note_id and note_id in sum_txt)):
        st["summary"] = [{"type": "text", "text": "[Forgotten by user]"}]
        st.pop("signature", None)
        hit = True
    return hit


def _build_deterministic_turn_receipt(
    run_result: AgentRunResult,
    tools: WorkspaceTools | None,
) -> str:
    """Build a $0 deterministic turn receipt summarizing tool activity without invoking a distiller."""
    if run_result.tool_calls == 0:
        return ""
    lines: list[str] = ["[Turn Receipt]"]
    if tools is not None and tools.read_ledger:
        lines.append("- Files read: " + ", ".join(f"`{p}`" for p in sorted(tools.read_ledger)[:12]))
    if tools is not None and tools.edited_files:
        lines.append("- Files modified: " + ", ".join(f"`{p}`" for p in sorted(tools.edited_files)))
    if tools is not None and tools.commands_executed:
        cmds = [f"`{c['command']}` (exit={c.get('exit_code')})" for c in tools.commands_executed[-6:]]
        lines.append("- Commands: " + "; ".join(cmds))
    if tools is not None and tools.urls_cited:
        lines.append("- URLs cited: " + ", ".join(tools.urls_cited[:6]))
    return "\n".join(lines) if len(lines) > 1 else ""


def _build_turn_receipt(
    run_result: AgentRunResult,
    tools: WorkspaceTools | None,
    distiller: DistillerFn | None,
) -> tuple[str, float]:
    """Summarize turn tool activity into a compact receipt (distilling if > 3,500 est tokens)."""
    if run_result.tool_calls == 0:
        return "", 0.0
    tool_est_tokens = estimate_tokens(" " * run_result.folding_stats.get("total_tool_output_chars", 0))
    if (tool_est_tokens > HEAVY_TOOL_TRACE_TOKENS or run_result.folding_stats.get("phase_folds", 0) > 0) and distiller is not None:
        trace_blob = "\n".join(
            f"- {e['tool']}({json.dumps(e['arguments'], sort_keys=True)}) -> {'ERR' if e['is_error'] else 'OK'}: {e['result'][:1200]}"
            for e in run_result.trace_entries[-20:]
        )
        res = distiller("Turn tool trace receipt", "heavy_tool_trace", trace_blob)
        return f"[Turn Tool Receipt (distilled)]\n{res.summary_text.strip()}", res.cost_usd
    return _build_deterministic_turn_receipt(run_result, tools), 0.0

class PermanentThreadEngine:
    """Infinite permanent conversation engine backed by composable `StackNode` contexts."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        fold_tokens: int | None = None,
        distiller: DistillerFn | None = None,
        distiller_model: str = "",
        topic_router: TopicRouterFn | None = None,
        bridge_recent_turns: int = 4,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.events_path = self.state_dir / "events.jsonl"
        self.timings_path = self.state_dir / "timings.jsonl"
        self.nodes_dir = self.state_dir / "nodes"
        self.traces_dir = self.state_dir / "traces"
        self.graph_index_path = self.state_dir / "graph_index.json"
        self.fold_tokens: int | None = int(fold_tokens) if fold_tokens is not None else None
        self.distiller = distiller
        self.distiller_model: str = str(
            distiller_model or getattr(distiller, "distiller_model", "") or DEFAULT_DISTILLER_MODEL
        )
        self.topic_router = topic_router
        self.bridge_recent_turns = int(bridge_recent_turns)

        self.state_lock = threading.RLock()
        self._node_locks: dict[str, threading.RLock] = {}
        self.lock_path = self.state_dir / ".state.lock"

        self.events: list[TimelineEvent] = []
        self.nodes: dict[str, StackNode] = {}
        self.turn_counter: int = 0
        self.total_folds: int = 0
        self.peak_context_tokens: int = 0
        self.total_input_tokens: int = 0
        self.total_cost_usd: float = 0.0
        self.total_distill_cost_usd: float = 0.0
        self.context_tokens_by_turn: list[int] = []

        self._load_existing()

    def _lock_for_node(self, node_id: str) -> threading.RLock:
        with self.state_lock:
            lk = self._node_locks.get(node_id)
            if lk is None:
                lk = threading.RLock()
                self._node_locks[node_id] = lk
            return lk

    def _load_existing(self) -> None:
        if self.events_path.is_file():
            for line in self.events_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                ev = TimelineEvent.from_dict(json.loads(line))
                self.events.append(ev)
                self.turn_counter = max(self.turn_counter, ev.turn_id)
        if self.nodes_dir.is_dir():
            for fp in sorted(self.nodes_dir.glob("*.json")):
                st = StackNode.from_dict(json.loads(fp.read_text(encoding="utf-8")))
                self.nodes[st.node_id] = st
        for ev in self.events:
            node = self.nodes.get(ev.node_id or ev.topic_id)
            if node is not None:
                for c in ev.constraints:
                    node.add_pinned_constraint(c, turn_id=ev.turn_id)
        sync_node_projections(self.events, self.nodes)
        self.total_folds = sum(n.fold_count for n in self.nodes.values())

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Acquire cross-process advisory flock around per-thread disk mutations."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def append_event(self, event: TimelineEvent) -> None:
        with self.state_lock, self._file_lock():
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
            self.events.append(event)

    def rewrite_events_atomic(self) -> None:
        with self.state_lock, self._file_lock():
            body = "\n".join(json.dumps(ev.to_dict(), ensure_ascii=False) for ev in self.events)
            atomic_write_text(self.events_path, (body + "\n") if body else "", mode=0o600)

    def _save_graph_index(self) -> None:
        with self.state_lock:
            idx = {
                "schema_version": 1,
                "updated_at": now_iso_utc(),
                "nodes": [
                    {
                        "node_id": n.node_id,
                        "title": n.title,
                        "parent_ids": list(n.parent_ids),
                        "relation": n.relation,
                        "visibility": n.visibility,
                        "status": n.status,
                        "turn_count": n.turn_count,
                        "index_visible": n.index_visible,
                        "last_active_at": n.last_active_at,
                    }
                    for n in sorted(self.nodes.values(), key=lambda x: x.last_active_at, reverse=True)
                ],
            }
            atomic_write_json(self.graph_index_path, idx)

    def save_topic(self, topic: StackNode) -> None:
        with self.state_lock, self._file_lock():
            atomic_write_json(self.nodes_dir / f"{topic.node_id}.json", topic.to_dict())
            self._save_graph_index()

    def _archive_trace(self, node_id: str, turn_id: int, entries: list[dict[str, Any]]) -> str:
        if not entries:
            return ""
        fp = self.traces_dir / node_id / f"turn_{turn_id}.jsonl"
        body = "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n"
        atomic_write_text(fp, body, mode=0o600)
        return fp.relative_to(self.state_dir).as_posix()

    def append_timing(self, timing: TurnTiming) -> None:
        with self.state_lock, self._file_lock():
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with self.timings_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(timing.to_dict(), ensure_ascii=False) + "\n")

    def load_recent_timings(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if not self.timings_path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for raw_line in self.timings_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    entries.append(parsed)
            except json.JSONDecodeError as exc:
                logger.debug("Skipping malformed timings.jsonl line: %s", exc)
        return entries[-max(1, int(limit)) :]


    @staticmethod
    def _load_turn_media(
        memory_store: Any,
        attached_note_ids: list[str] | tuple[str, ...],
        workspace_root: Path | None,
        tools: WorkspaceTools | None,
    ) -> list[dict[str, Any]]:
        extra_mounts = tuple(getattr(tools, "extra_mounts", ())) if tools is not None else ()
        return load_media_blocks_for_notes(
            memory_store, attached_note_ids, workspace_root=workspace_root,
            extra_mounts=extra_mounts, workspace_resolver=_resolve_safe_workspace_file,
        )

    def send_turn(
        self,
        user_text: str,
        *,
        backend: InteractionsBackend,
        model: str = DEFAULT_MODEL,
        fast_model: str = DEFAULT_DISTILLER_MODEL,
        system_instruction: str = "",
        fast_system_instruction: str = "",
        explicit_topic: str | None = None,
        hint_topic: str | None = None,
        thinking_level: str = "medium",
        lens: str = "balanced",
        stream: bool = False,
        on_event: EventCallback | None = None,
        tools: WorkspaceTools | None = None,
        tools_mode: str | None = None,
        max_steps: int = 12,
        run_id: str | None = None,
        steer_queue: SteerQueue | None = None,
        cancel_token: CancellationToken | None = None,
        active_runs: ActiveRunRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        terrain: TerrainReport | None = None,
        profile_stack: UserProfileStack | None = None,
        review_backend: InteractionsBackend | None = None,
        router_backend: InteractionsBackend | None = None,
        persona_register: str = "stakes_calibrated",
        provenance: TrustTier = TrustTier.T1_HUMAN_DIRECT,
        taint_source: str = "",
        thread_id: str = "main",
        memory_store: Any = None,
        workspace_root: Path | None = None,
        ephemeral: bool = False,
        attached_note_ids: list[str] | tuple[str, ...] = (),
        disable_web_search: bool = False,
    ) -> ThreadTurnResult:
        """Process one user turn through the front-door router, StackNode, and AgentLoopRunner pipeline."""
        t_turn0, rid = time.monotonic(), (run_id or f"run_{uuid.uuid4().hex[:10]}")
        eff_offline = bool(disable_web_search or (tools is not None and getattr(tools, "disable_web_search", False)))
        if ephemeral:
            eff_ep = tools_mode if tools_mode is not None else ("none" if tools is None else ("readonly" if tools.readonly else "full"))
            return self._run_ephemeral_turn(
                rid=rid, user_text=user_text, backend=backend, model=model, system_instruction=system_instruction,
                thinking_level=thinking_level, stream=stream, max_steps=max_steps, tools=tools, eff_mode=eff_ep,
                steer_queue=steer_queue, cancel_token=cancel_token,
                memory_store=memory_store, workspace_root=workspace_root, thread_id=thread_id, on_event=on_event, disable_web_search=eff_offline,
            )
        turn_id, topic, user_constraints, active_skills, eff_mode, router_dec, route_ms = self._route_and_plan_turn(
            rid=rid, user_text=user_text, explicit_topic=explicit_topic, hint_topic=hint_topic, skill_registry=skill_registry,
            terrain=terrain, tools=tools, tools_mode=tools_mode, model=model, thinking_level=thinking_level, lens=lens,
            max_steps=max_steps, router_backend=router_backend, fast_model=fast_model, provenance=provenance, taint_source_override=taint_source, on_event=on_event,
        )
        steered = self._try_inject_steer(
            rid=rid, turn_id=turn_id, topic=topic, user_text=user_text, router_dec=router_dec, active_runs=active_runs, provenance=provenance, thread_id=thread_id, on_event=on_event,
        )
        if steered is not None:
            return steered
        cfg = self._select_execution_config(
            router_dec=router_dec, model=model, fast_model=fast_model, system_instruction=system_instruction,
            fast_system_instruction=fast_system_instruction, thinking_level=thinking_level, eff_mode=eff_mode, lens=lens,
        )
        rec = self._compute_turn_recall(
            memory_store=memory_store, workspace_root=workspace_root, user_text=user_text, thread_id=thread_id,
            topic=topic, router_dec=router_dec, provenance=provenance, attached_note_ids=attached_note_ids,
            effective_tier=cfg[0], chosen_model=cfg[1], chosen_sys=cfg[2], chosen_thinking=cfg[3], chosen_tools_mode=cfg[4],
            work_model=model, work_sys=system_instruction, work_thinking=thinking_level, work_tools_mode=eff_mode,
        )
        media_blocks = self._load_turn_media(memory_store, attached_note_ids, workspace_root, tools)
        eff_tier, c_model, c_sys, c_think, c_tools = ("work", model, system_instruction, thinking_level, eff_mode) if (media_blocks and rec[1] == "fast") else (rec[1], rec[2], rec[3], rec[4], rec[5])
        node_lock = self.acquire_node_lock(rid=rid, turn_id=turn_id, topic=topic, on_event=on_event)
        try:
            topic.status = "running"
            self._bind_attached_notes_to_topic(topic, attached_note_ids, memory_store)
            return self._run_locked_turn_body(
                t_turn0=t_turn0, rid=rid, turn_id=turn_id, topic=topic, user_text=user_text, user_constraints=user_constraints,
                active_skills=active_skills, chosen_tools_mode=c_tools, effective_tier=eff_tier, backend=backend,
                chosen_model=c_model, fast_model=fast_model, chosen_sys=c_sys, chosen_thinking=c_think, stream=stream, max_steps=max_steps,
                tools=tools, steer_queue=steer_queue, cancel_token=cancel_token, skill_registry=skill_registry,
                profile_stack=profile_stack, review_backend=review_backend, persona_register=persona_register, provenance=provenance,
                taint_source=taint_source, on_event=on_event, recall_block=rec[0], memory_store=memory_store, thread_id=thread_id,
                route_ms=route_ms, router_dec=router_dec, disable_web_search=eff_offline, media_blocks=media_blocks,
            )
        finally:
            topic.status = "active"
            self.save_topic(topic)
            node_lock.release()

    def _run_locked_turn_body(
        self,
        *,
        t_turn0: float,
        rid: str,
        turn_id: int,
        topic: StackNode,
        user_text: str,
        user_constraints: list[str],
        active_skills: list[SkillPack],
        chosen_tools_mode: str,
        effective_tier: Literal["fast", "work"],
        backend: InteractionsBackend,
        chosen_model: str,
        fast_model: str,
        chosen_sys: str,
        chosen_thinking: str,
        stream: bool,
        max_steps: int,
        tools: WorkspaceTools | None,
        steer_queue: SteerQueue | None,
        cancel_token: CancellationToken | None,
        skill_registry: SkillRegistry | None,
        profile_stack: UserProfileStack | None,
        review_backend: InteractionsBackend | None,
        persona_register: str,
        provenance: TrustTier,
        taint_source: str,
        on_event: EventCallback | None,
        recall_block: str,
        memory_store: Any,
        thread_id: str,
        route_ms: float,
        router_dec: RouterDecision,
        disable_web_search: bool = False,
        media_blocks: list[dict[str, Any]] | None = None,
    ) -> ThreadTurnResult:
        run_res, working_tokens, bridge_tokens, folded, distill_cost, seen_text = self._execute_node_loop(
            rid=rid, turn_id=turn_id, topic=topic, user_text=user_text, active_skills=active_skills,
            eff_mode=chosen_tools_mode, execution_tier=effective_tier, backend=backend, model=chosen_model,
            system_instruction=chosen_sys, thinking_level=chosen_thinking, stream=stream, max_steps=max_steps,
            tools=tools, steer_queue=steer_queue, cancel_token=cancel_token,
            provenance=provenance, taint_source=taint_source, on_event=on_event,
            recall_block=recall_block, memory_store=memory_store, thread_id=thread_id,
            disable_web_search=disable_web_search, media_blocks=media_blocks,
        )
        if run_res.final_text:
            raw_reply = run_res.final_text
        elif run_res.halt_reason == "cancelled_by_user":
            raw_reply = "[Cancelled mid-run; partial work preserved.]"
        elif run_res.halt_reason == "budget_exceeded":
            raw_reply = "[Budget cap reached before final summary; partial tool work and spend metrics preserved.]"
        else:
            raw_reply = ""
        self._emit_turn_deltas_if_needed(on_event, seen_text, run_res.last_response_steps, raw_reply)
        trace_path = self._archive_trace(topic.node_id, turn_id, run_res.trace_entries)
        if self.fold_tokens is None:
            turn_receipt, receipt_cost = _build_deterministic_turn_receipt(run_res, tools), 0.0
        else:
            turn_receipt, receipt_cost = _build_turn_receipt(run_res, tools, self.distiller)
        reply_text, review_verdict, review_cost, review_ms = self._run_post_draft_checks(
            rid=rid, turn_id=turn_id, topic=topic, user_text=user_text, reply_text=raw_reply,
            turn_receipt=turn_receipt, run_res=run_res, active_skills=active_skills, skill_registry=skill_registry,
            profile_stack=profile_stack, review_backend=review_backend, review_model=fast_model,
            tools=tools, persona_register=persona_register, on_event=on_event,
        )
        folded, post_dcost, turn_changes = self._finalize_post_turn_state(
            rid=rid, turn_id=turn_id, topic=topic, user_text=user_text, user_constraints=user_constraints,
            reply_text=reply_text, raw_reply=raw_reply, turn_receipt=turn_receipt, trace_path=trace_path, review_verdict=review_verdict,
            tools=tools, profile_stack=profile_stack, provenance=provenance, folded=folded, execution_tier=effective_tier, on_event=on_event,
            memory_store=memory_store, thread_id=thread_id, run_res=run_res,
            model=chosen_model, provider=str(getattr(backend, "provider_id", "gemini") or "gemini"),
        )
        return self._record_turn_timing_and_result(
            t_turn0=t_turn0, rid=rid, turn_id=turn_id, topic=topic, reply_text=reply_text, raw_reply=raw_reply,
            working_tokens=working_tokens, bridge_tokens=bridge_tokens, folded=folded,
            distill_cost=distill_cost + run_res.distill_cost_usd + receipt_cost + post_dcost, review_cost=review_cost,
            review_ms=review_ms, route_ms=route_ms, router_dec=router_dec, effective_tier=effective_tier, chosen_model=chosen_model,
            run_res=run_res, active_skills=active_skills, review_verdict=review_verdict, trace_path=trace_path,
            on_event=on_event, turn_changes=turn_changes,
        )

    def metrics(self) -> dict[str, Any]:
        with self.state_lock:
            return {
                "total_turns": self.turn_counter,
                "timeline_events": len(self.events),
                "topic_count": len(self.nodes),
                "topics": sorted(self.nodes.keys()),
                "visible_topic_count": sum(1 for n in self.nodes.values() if n.index_visible),
                "total_folds": self.total_folds,
                "pinned_constraints": len(self.pinned_constraints),
                "peak_context_tokens": self.peak_context_tokens,
                "total_input_tokens": self.total_input_tokens,
                "total_cost_usd": round(self.total_cost_usd, 6),
                "total_distill_cost_usd": round(self.total_distill_cost_usd, 6),
                "context_tokens_by_turn": list(self.context_tokens_by_turn),
            }


    @property
    def pinned_constraints(self) -> list[dict[str, Any]]:
        """Derived read-only view of all pinned constraints across authoritative StackNodes."""
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for node in self.nodes.values():
            for c in node.pinned_constraints:
                key = (node.node_id, c.text)
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "turn_id": c.turn_id,
                    "topic_id": node.node_id,
                    "node_id": node.node_id,
                    "text": c.text,
                    "scope": c.scope,
                    "status": c.status,
                    "provenance": int(c.provenance),
                    "constraint_id": c.constraint_id,
                })
        return out


    def _lineage_ancestors(self, node_id: str) -> set[str]:
        seen: set[str] = set()
        stack = [node_id]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            node = self.nodes.get(cur)
            if node is not None:
                for pid in node.parent_ids:
                    if pid not in seen:
                        stack.append(pid)
        return seen

    def pin_constraint(
        self,
        topic_id: str,
        constraint_text: str,
        *,
        turn_id: int | None = None,
        scope: str = "topic",
        provenance: TrustTier = TrustTier.T1_HUMAN_DIRECT,
    ) -> None:
        if provenance != TrustTier.T1_HUMAN_DIRECT:
            return
        clean = constraint_text.replace("\u2014", " - ").strip()
        if not clean:
            return
        with self.state_lock:
            tid = turn_id if turn_id is not None else self.turn_counter
            norm_scope = normalize_scope_slug(scope, fallback="topic")
            node = self.nodes.get(topic_id)
            if node is None:
                node = self._ensure_topic(topic_id, clean[:80])
            if not any(c.text == clean for c in node.pinned_constraints):
                node.pinned_constraints.append(
                    ConstraintRecord(
                        constraint_id=f"c_{uuid.uuid4().hex[:8]}",
                        text=clean,
                        source_node_id=topic_id,
                        turn_id=tid,
                        scope=norm_scope,
                        status="active",
                        provenance=provenance,
                    )
                )
            self.save_topic(node)

    def apply_handback_receipt(self, parent_node_id: str, receipt: HandbackReceipt) -> StackNode:
        """Fold a child HandbackReceipt into parent_node safely with anti-laundering quarantine."""
        with self.state_lock:
            parent = self._ensure_topic(parent_node_id, receipt.summary_5_section[:120])
            parent.escalate_taint(receipt.provenance, f"handback:{receipt.source_node_id}")
            if int(receipt.provenance) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED):
                summary_block = make_nonce_envelope(
                    "archived_data",
                    receipt.summary_5_section,
                    attrs={"taint": f"T{int(receipt.provenance)}", "source_node": receipt.source_node_id, "relation": receipt.relation},
                    prefix="h",
                )
            else:
                summary_block = receipt.summary_5_section
            parent.steps.append(make_user_step(f"[Handback from `{receipt.source_node_id}` ({receipt.status})]\n{summary_block}"))
            parent.steps.append(make_model_output_step("Handback receipt recorded."))
            for prop in receipt.proposed_constraints:
                if int(receipt.provenance) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED) or prop.provenance != TrustTier.T1_HUMAN_DIRECT:
                    quarantined = ConstraintRecord(
                        constraint_id=prop.constraint_id,
                        text=prop.text,
                        source_node_id=prop.source_node_id,
                        turn_id=prop.turn_id,
                        scope=prop.scope,
                        status="quarantined_untrusted",
                        provenance=receipt.provenance,
                    )
                    parent.pinned_constraints.append(quarantined)
                else:
                    self.pin_constraint(parent.node_id, prop.text, turn_id=prop.turn_id, scope=prop.scope, provenance=TrustTier.T1_HUMAN_DIRECT)
            parent.last_active_at = now_iso_utc()
            self.save_topic(parent)
            return parent

    def compile_merge_seed(self, parent_node_ids: list[str], *, title: str = "") -> dict[str, Any]:
        """Compile a taint-aware merged seed node combining multiple parent StackNodes safely."""
        with self.state_lock:
            parents = [self.nodes[pid] for pid in parent_node_ids if pid in self.nodes]
            if not parents:
                raise KeyError("No valid parent nodes provided for merge.")
            merged_taint = TrustTier(max(int(p.taint_level) for p in parents))
            has_t3 = any(int(p.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED) for p in parents)
            has_clean = any(int(p.taint_level) < int(TrustTier.T3_EXTERNAL_UNTRUSTED) for p in parents)
            taint_crossing_notice = ""
            if has_t3 and has_clean:
                t3_names = [p.node_id for p in parents if int(p.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED)]
                taint_crossing_notice = (
                    f"TAINT_CROSSING_NOTICE: Merging clean topic(s) with external-tainted topic(s) "
                    f"({', '.join(t3_names)}). Merged topic inherits T3_EXTERNAL_UNTRUSTED approval gates."
                )
            seed_steps: list[dict[str, Any]] = []
            merged_sources: list[str] = []
            merged_notes: list[str] = []
            for p in parents:
                for src in p.taint_sources:
                    if src not in merged_sources:
                        merged_sources.append(src)
                for nid in p.attached_note_ids:
                    if nid and nid not in merged_notes:
                        merged_notes.append(nid)
                ckpt = p.checkpoints[-1] if p.checkpoints else "\n".join(
                    extract_text_from_content(st.get("content"))[:400] for st in p.steps[-4:]
                )
                if not ckpt.strip():
                    continue
                if int(p.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED):
                    enveloped = make_nonce_envelope(
                        "archived_data",
                        ckpt,
                        attrs={"taint": f"T{int(p.taint_level)}", "source_node": p.node_id},
                        prefix="m",
                    )
                    seed_steps.append(make_user_step(f"[Merged external-tainted parent `{p.node_id}`]\n{enveloped}"))
                else:
                    seed_steps.append(make_user_step(f"[Merged parent `{p.node_id}`]\n{ckpt}"))
                seed_steps.append(make_model_output_step(f"Loaded merged context from `{p.node_id}`."))
            merged_id = f"merge_{'_'.join(p.node_id[:10] for p in parents[:2])}_{uuid.uuid4().hex[:4]}"
            merged = StackNode(
                node_id=merged_id,
                title=title or f"Merge: {', '.join(p.title for p in parents[:2])}",
                parent_ids=tuple(p.node_id for p in parents),
                relation="merge",
                taint_level=merged_taint,
                taint_sources=merged_sources,
                attached_note_ids=merged_notes,
                seed_steps=seed_steps,
            )
            self.nodes[merged_id] = merged
            self.save_topic(merged)
            return {
                "node": merged.to_dict(),
                "taint_crossing_notice": taint_crossing_notice,
                "seed_steps": seed_steps,
            }


    def rehome_turn(self, turn_id: int, target_node_id: str) -> dict[str, Any]:
        """$0.00 1-second JSON pointer move of a turn's step slice to another StackNode."""
        with self.state_lock:
            matching_events = [ev for ev in self.events if ev.turn_id == turn_id]
            if not matching_events:
                raise KeyError(f"Turn #{turn_id} not found.")
            source_id = matching_events[0].node_id
            if source_id == target_node_id:
                return {"moved": False, "turn_id": turn_id, "source_node_id": source_id, "target_node_id": target_node_id}

            target = self._ensure_topic(target_node_id, matching_events[0].text)
            source = self.nodes.get(source_id)
            if source is not None and int(source.taint_level) > int(target.taint_level):
                target.escalate_taint(source.taint_level, f"rehome_from:{source.node_id}")
            user_ev = next((e for e in matching_events if e.role == "user"), None)
            asst_ev = next((e for e in matching_events if e.role == "assistant"), None)

            moved_steps = False
            if source is not None and user_ev is not None:
                found_slice = _find_turn_step_slice(source.steps, user_ev.text)
                if found_slice is not None:
                    start_i, end_i = found_slice
                    sliced = source.steps[start_i:end_i]
                    del source.steps[start_i:end_i]
                    target.steps.extend(sliced)
                    moved_steps = True
                source.turn_count = max(0, source.turn_count - 1)
                if not moved_steps and source.fold_count > 0:
                    source.needs_refold = True
                self.save_topic(source)

            if not moved_steps and user_ev is not None:
                target.steps.append(make_user_step(user_ev.text))
                if asst_ev is not None:
                    target.steps.append(make_model_output_step(asst_ev.text))

            target.turn_count += 1
            target.last_active_at = now_iso_utc()
            for ev in matching_events:
                ev.topic_id = target.node_id
                ev.node_id = target.node_id
                ev.node_title = target.title
            if source is not None:
                kept_src = []
                for c in source.pinned_constraints:
                    if c.turn_id == turn_id:
                        target.pinned_constraints.append(ConstraintRecord(
                            constraint_id=c.constraint_id, text=c.text, source_node_id=target.node_id,
                            turn_id=c.turn_id, scope=c.scope, status=c.status, provenance=c.provenance,
                            valid_from=c.valid_from, valid_to=c.valid_to, superseded_by=c.superseded_by, source_sha256=c.source_sha256,
                        ))
                    else:
                        kept_src.append(c)
                source.pinned_constraints = kept_src
            sync_node_projections(self.events, self.nodes)
            if source is not None:
                self.save_topic(source)
            self.rewrite_events_atomic()
            self.save_topic(target)
            return {
                "moved": True,
                "turn_id": turn_id,
                "source_node_id": source_id,
                "target_node_id": target.node_id,
                "pointer_move_only": moved_steps,
                "cost_usd": 0.0,
            }


    def build_cross_topic_bridge(self, active_topic_id: str, *, user_text: str = "") -> str:
        """Render the provenance-, status-, and lineage-filtered Cross-Topic Bridge."""
        with self.state_lock:
            node = self.nodes.get(active_topic_id)
            if node is not None and node.unanchored:
                return ""
            allowed_sources = self._lineage_ancestors(active_topic_id) | self._explicitly_referenced_topics(user_text)
            lines: list[str] = [
                f"## Cross-Topic Bridge (Active Topic: `{active_topic_id}` | Total Topics: {len(self.nodes)})",
                "### Recent Scoped Turns (T1 Lineage & Referenced Topics)",
            ]
            user_turns = [
                e for e in self.events
                if e.role == "user"
                and int(getattr(e, "provenance", int(TrustTier.T1_HUMAN_DIRECT))) <= int(TrustTier.T1_HUMAN_DIRECT)
                and (e.topic_id in allowed_sources or e.node_id in allowed_sources)
            ][-self.bridge_recent_turns :]
            if user_turns:
                for ev in user_turns:
                    snippet = " ".join(ev.text.split())[:140]
                    lines.append(f"- [Turn {ev.turn_id} | {ev.topic_id}] {snippet}")
            else:
                lines.append("- (No prior turns in this topic scope.)")

            lines.append("### Active Pinned Constraints & Decisions (Provenance & Scope Filtered)")
            eligible: list[dict[str, Any]] = []
            for item in self.pinned_constraints:
                prov = int(item.get("provenance", int(TrustTier.T1_HUMAN_DIRECT)))
                status = str(item.get("status", "active"))
                scope = str(item.get("scope", "topic"))
                src_tid = str(item.get("topic_id", ""))
                if prov != int(TrustTier.T1_HUMAN_DIRECT) or status != "active":
                    continue
                if scope == "global" or src_tid in allowed_sources:
                    eligible.append(item)
            if eligible:
                for item in eligible:
                    lines.append(f"- [Turn {item['turn_id']} | {item['topic_id']}] {item['text']}")
            else:
                lines.append("- (None recorded yet.)")

            if node is not None and node.read_ledger:
                files_list = ", ".join(f"`{p}`" for p in sorted(node.read_ledger)[:12])
                lines.append(f"### Files Already Verified in `{active_topic_id}`\n- {files_list}")

            lines.append("### Cross-Topic Index")
            for tid in sorted(self.nodes):
                t = self.nodes[tid]
                lines.append(f"- `{tid}`: {t.turn_count} turns, {t.fold_count} folds, {len(t.pinned_facts)} pinned facts")
            return "\n".join(lines).replace("\u2014", " - ")


    def _scrub_single_node(
        self,
        node: StackNode,
        *,
        turn_set: set[int],
        terms_low: list[str],
        note_id: str,
        hard_redact: bool = False,
    ) -> None:
        def _matches(txt: str) -> bool:
            low = (txt or "").lower()
            return any(t in low for t in terms_low)

        dirty = False
        if note_id and note_id in node.attached_note_ids:
            node.attached_note_ids = [n for n in node.attached_note_ids if n != note_id]
            dirty = True
        new_cons = [c for c in node.pinned_constraints if not _matches(c.text) and c.turn_id not in turn_set]
        if len(new_cons) != len(node.pinned_constraints):
            node.pinned_constraints = new_cons
            dirty = True
        new_ckpts = ["[Forgotten by user]" if _matches(c) else c for c in node.checkpoints]
        if new_ckpts != node.checkpoints:
            node.checkpoints = new_ckpts
            node.needs_refold = True
            dirty = True
        if hard_redact and terms_low:
            joined_terms = " ".join(terms_low)
            new_kws = [k for k in node.keywords if len(k) < 4 or k.lower() not in joined_terms]
            if len(new_kws) != len(node.keywords):
                node.keywords = new_kws
                dirty = True
            t_low = (node.title or "").lower().rstrip(".")
            if _matches(node.title) or (len(t_low) >= 8 and t_low in joined_terms):
                node.title = "Redacted topic"
                dirty = True
        for step_list in (node.seed_steps, node.steps):
            for st in step_list:
                if _scrub_step_payload(st, matches=_matches, note_id=note_id):
                    node.needs_refold = True
                    dirty = True
        if node.contact_map:
            cmap = DependencyContactMap.from_dict(node.contact_map)
            if cmap.scrub_terms(terms_low):
                node.contact_map = cmap.to_dict()
                dirty = True
        if node.verified_units:
            vled = VerifiedUnitLedger.from_list(node.verified_units)
            if vled.scrub_terms(terms_low):
                node.verified_units = vled.to_list()
                dirty = True
        if node.fold_archives:
            kept_arc: list[dict[str, Any]] = []
            for arc in node.fold_archives:
                if not isinstance(arc, dict):
                    continue
                arc_turn = int(arc.get("turn_id", 0) or 0)
                arc_ents = [str(e) for e in arc.get("entities", [])]
                if arc_turn in turn_set or any(_matches(e) for e in arc_ents):
                    dirty = True
                    if hard_redact and arc.get("trace_path"):
                        self._redact_single_event_trace(str(arc["trace_path"]))
                    continue
                kept_arc.append(arc)
            if len(kept_arc) != len(node.fold_archives):
                node.fold_archives = kept_arc
        if dirty:
            self.save_topic(node)

    def _redact_single_event_trace(self, trace_path: str) -> None:
        if not trace_path:
            return
        tf = self.state_dir / trace_path
        if not tf.is_file():
            return
        try:
            tf.unlink()
        except OSError as exc:
            logger.debug("Failed removing redacted trace %s: %s", tf.name, exc)

    def scrub_forgotten_spans(
        self,
        *,
        affected_turns: list[tuple[str, int]] = (),
        scrub_terms: list[str] = (),
        thread_id: str = "main",
        hard_redact: bool = False,
        note_id: str = "",
    ) -> int:
        """Scrub forgotten spans from live StackNodes (and events.jsonl + traces/ when hard_redact=True)."""
        turn_set = {int(trn) for tid, trn in affected_turns if (not tid or tid == thread_id) and int(trn) > 0}
        terms_low = [t.lower().strip() for t in scrub_terms if len(t.strip()) >= 3]
        redacted_turns = 0

        def _matches(txt: str) -> bool:
            low = (txt or "").lower()
            return any(t in low for t in terms_low)

        def _event_matches_scrub(ev: TimelineEvent) -> bool:
            if ev.turn_id in turn_set or _matches(ev.text) or _matches(ev.thought_text):
                return True
            if any(_matches(p) for p in ev.previewable_files):
                return True
            return any(
                _matches(str(val))
                for step in ev.workstream_steps
                if isinstance(step, dict)
                for val in step.values()
                if isinstance(val, str)
            )

        with self.state_lock:
            for node in self.nodes.values():
                self._scrub_single_node(
                    node, turn_set=turn_set, terms_low=terms_low, note_id=note_id, hard_redact=hard_redact,
                )
            if not hard_redact:
                return 0
            ev_dirty = False
            for ev in self.events:
                if not _event_matches_scrub(ev):
                    continue
                ev.text = "[Redacted by user]"
                ev.original_draft = ""
                ev.constraints = []
                ev.thought_text = ""
                ev.workstream_steps = []
                ev.previewable_files = []
                self._redact_single_event_trace(ev.trace_path)
                ev.trace_path = ""
                ev_dirty = True
                redacted_turns += 1
            if ev_dirty:
                self.rewrite_events_atomic()
        return redacted_turns

    def update_event_turn_changes(self, turn_id: int, turn_changes: dict[str, Any]) -> None:
        """Persist updated `turn_changes` (e.g. after rollback) onto the matching assistant event."""
        with self.state_lock:
            changed = False
            for ev in self.events:
                if ev.turn_id == int(turn_id) and ev.role == "assistant":
                    ev.turn_changes = turn_changes
                    changed = True
            if changed:
                self.rewrite_events_atomic()

    def _ensure_topic(self, topic_id: str, seed_text: str) -> StackNode:
        with self.state_lock:
            if topic_id in self.nodes:
                return self.nodes[topic_id]
            kws = sorted({w for w in _WORD_RE.findall(seed_text.lower()) if w not in _STOPWORDS})[:20]
            dom_scope: Any = classify_domain_scope_offline(f"{topic_id} {seed_text}")
            state = StackNode(
                node_id=topic_id,
                title=topic_id.replace("_", " ").title(),
                keywords=kws,
                domain_scope=dom_scope,
            )
            self.nodes[topic_id] = state
            self.save_topic(state)
            return state

    def route_topic(self, user_text: str, *, explicit_topic: str | None = None) -> str:
        """Route incoming message to an existing StackNode or spawn a clean one."""
        with self.state_lock:
            if explicit_topic:
                tid = re.sub(r"[^a-z0-9_-]+", "_", explicit_topic.lower()).strip("_") or "general"
                self._ensure_topic(tid, user_text)
                return tid

            tag_match = _TOPIC_TAG_RE.search(user_text)
            if tag_match:
                tid = re.sub(r"[^a-z0-9_-]+", "_", tag_match.group(1).lower()).strip("_")
                self._ensure_topic(tid, user_text)
                return tid

            proj_matches = _PROJECT_MENTION_RE.findall(user_text)
            if proj_matches:
                target_proj = f"project_{proj_matches[-1].lower()}"
                self._ensure_topic(target_proj, user_text)
                return target_proj

            if self.topic_router is not None and self.nodes:
                chosen = self.topic_router(user_text, sorted(self.nodes.keys()))
                if chosen:
                    tid = re.sub(r"[^a-z0-9_-]+", "_", chosen.lower()).strip("_")
                    self._ensure_topic(tid, user_text)
                    return tid

            q_words = {w for w in _WORD_RE.findall(user_text.lower()) if w not in _STOPWORDS}
            best_tid: str | None = None
            best_score = 0
            for tid, node in self.nodes.items():
                if node.status == "running" and not classify_running_overlap(user_text, node):
                    continue
                t_words = set(node.keywords) | set(_WORD_RE.findall(tid.replace("_", " ")))
                overlap = len(q_words & t_words)
                if overlap > best_score:
                    best_score = overlap
                    best_tid = tid

            if best_tid is not None and best_score >= 2:
                return best_tid

            base_slug = _slugify(user_text)
            tid = base_slug
            suffix = 2
            while tid in self.nodes:
                tid = f"{base_slug}_{suffix}"
                suffix += 1
            self._ensure_topic(tid, user_text)
            return tid


    def _build_compact_topic_table(self) -> str:
        with self.state_lock:
            ordered = sorted(self.nodes.values(), key=lambda x: x.last_active_at, reverse=True)[:8]
            if not ordered:
                return "(no open topics yet)"
            rows: list[str] = []
            for n in ordered:
                n_files = len(n.read_ledger) + len(n.modified_files)
                kind_lbl = f"work({n_files} files)" if (n.node_id != "general" and n_files > 0) else "chat"
                if int(n.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED):
                    last_line = "(external-tainted session)"
                elif n.steps:
                    last_line = " ".join(extract_text_from_content(n.steps[-1].get("content")).split())[:72]
                else:
                    last_line = "(empty)"
                rows.append(f"- {n.node_id} | {n.title[:32]} | {n.status} | {kind_lbl} | {last_line}")
            return "\n".join(rows)

    def _call_llm_front_door_router(
        self,
        user_text: str,
        *,
        norm_lens: str,
        hint_topic: str | None = None,
        router_backend: InteractionsBackend,
        router_model: str,
    ) -> dict[str, Any] | None:
        table = self._build_compact_topic_table()
        hint_line = f"Currently viewing topic (soft hint): {hint_topic}\n" if hint_topic else ""
        prompt = (
            f"Open topics:\n{table}\n\n"
            f"{hint_line}"
            f"Composer lens: {norm_lens}\n"
            f"User message: {user_text[:450]}\n"
            "Return compact JSON only."
        )
        try:
            resp = router_backend.create_interaction(
                model=router_model,
                system_instruction=FRONT_DOOR_ROUTER_SYSTEM_PROMPT,
                tools=[],
                input_steps=[make_user_step(prompt)],
                thinking_level="minimal",
                stream=False,
            )
            raw = "\n".join(extract_text_from_content(st.get("content")) for st in resp.steps if st.get("type") == "model_output").strip()
            if raw.startswith("```"):
                lines = raw.splitlines()
                if len(lines) >= 2 and lines[-1].strip() == "```":
                    raw = "\n".join(lines[1:-1]).strip()
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("topic_action") in ("continue", "new", "steer", "parallel_fork"):
                return parsed
        except Exception as exc:
            logger.debug("Front-door Flash-Lite router fell back to deterministic classifier: %s", exc)
        return None

    def _resolve_forced_topic(self, user_text: str, explicit_topic: str | None) -> str | None:
        if explicit_topic:
            return explicit_topic
        m_tag = _TOPIC_TAG_RE.search(user_text)
        if m_tag:
            return m_tag.group(1)
        proj = _PROJECT_MENTION_RE.findall(user_text)
        return f"project_{proj[-1].lower()}" if proj else None

    def spawn_fresh_topic(self, user_text: str, *, base_hint: str = "") -> str:
        base = re.sub(r"[^a-z0-9_-]+", "_", base_hint.lower()).strip("_") if base_hint else _slugify(user_text)
        if not base or base == "general":
            base = _slugify(user_text)
        if base == "general":
            base = f"task_{len(self.nodes) + 1}"
        tid = base
        suffix = 2
        while tid in self.nodes:
            tid = f"{base}_{suffix}"
            suffix += 1
        self._ensure_topic(tid, user_text)
        return tid

    def _spawn_parallel_fork(self, parent: StackNode, user_text: str, *, base_hint: str = "") -> StackNode:
        """Spawn a non-blocking parallel child StackNode inheriting read-only context and monotonic taint."""
        tid = self.spawn_fresh_topic(user_text, base_hint=base_hint or f"{parent.node_id}_side")
        child = self.nodes[tid]
        child.parent_ids = (parent.node_id,)
        child.relation = "fork"
        child.pack_slug = parent.pack_slug
        child.taint_level = parent.taint_level
        child.taint_sources = list(parent.taint_sources)
        child.pinned_constraints = list(parent.pinned_constraints)
        child.read_ledger = {k: dict(v) for k, v in parent.read_ledger.items()}
        child.checkpoints = list(parent.checkpoints[-3:])
        if parent.checkpoints:
            ckpt_blob = "\n\n".join(parent.checkpoints[-2:])
            if int(parent.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED):
                ckpt_blob = make_nonce_envelope(
                    "archived_data",
                    ckpt_blob,
                    attrs={"taint": f"T{int(parent.taint_level)}", "source_node": parent.node_id},
                    prefix="f",
                )
            child.seed_steps = [
                make_user_step(f"[Parallel fork context from running `{parent.title}`]\n{ckpt_blob}"),
                make_model_output_step("Fork context loaded."),
            ]
        self.save_topic(child)
        return child

    def _resolve_tier_decision(
        self,
        *,
        user_text: str,
        norm_lens: str,
        target_node: StackNode,
        action: Literal["continue", "new", "steer", "parallel_fork"],
        has_active_skills: bool,
        llm_choice: dict[str, Any] | None,
    ) -> tuple[Literal["fast", "work"], str]:
        off_tier, off_reason = classify_execution_tier_offline(
            user_text,
            lens=norm_lens,
            target_node=target_node,
            has_active_skills=has_active_skills,
            is_new_topic=(action in ("new", "parallel_fork")),
        )
        if llm_choice is None or llm_choice.get("execution_tier") not in ("fast", "work"):
            return off_tier, off_reason
        llm_tier: Literal["fast", "work"] = llm_choice["execution_tier"]
        reason = str(llm_choice.get("reason") or off_reason)[:120]
        if llm_tier == "work":
            return "work", reason
        text = (user_text or "").strip()
        is_anaphoric_cont = (
            action == "continue"
            and target_node.node_id != "general"
            and off_reason == "continuing_workspace_topic"
            and len(text) <= 80
            and bool(_ANAPHORIC_FOLLOWUP_RE.search(text))
        )
        force_work = (
            norm_lens == "rigorous"
            or off_reason == "active_skill_requires_work"
            or (norm_lens != "fast" and is_anaphoric_cont)
        )
        return ("work" if force_work else "fast"), reason

    def _apply_zero_blocking_running_guard(
        self,
        *,
        target_id: str,
        action: Literal["continue", "new", "steer", "parallel_fork"],
        parent_id: str,
        user_text: str,
        has_parallel_cue: bool,
        has_steer_cue: bool,
        provenance: TrustTier = TrustTier.T1_HUMAN_DIRECT,
    ) -> tuple[str, Literal["continue", "new", "steer", "parallel_fork"], str]:
        target_node = self.nodes[target_id]
        if provenance != TrustTier.T1_HUMAN_DIRECT:
            if action == "steer" or target_node.status == "running":
                return self.spawn_fresh_topic(user_text), "new", ""
            return target_id, action, parent_id
        if target_node.status != "running" or action == "steer":
            return target_id, action, parent_id
        if has_steer_cue:
            return target_id, "steer", ""
        if has_parallel_cue:
            return self.spawn_fresh_topic(user_text), "new", ""
        child = self._spawn_parallel_fork(target_node, user_text)
        return child.node_id, "parallel_fork", target_node.node_id

    def _resolve_router_domain_and_concepts(
        self,
        *,
        target_id: str,
        action: str,
        user_text: str,
        llm_choice: dict[str, Any] | None,
        provenance: TrustTier,
    ) -> tuple[str, tuple[str, ...]]:
        valid_scopes = DEFAULT_SCOPE_REGISTRY.valid_scopes()
        raw_scope = str((llm_choice or {}).get("domain_scope") or "").strip().lower()
        chosen_scope = raw_scope if raw_scope in valid_scopes else classify_domain_scope_offline(user_text)
        raw_concepts = (llm_choice or {}).get("recall_concepts")
        chosen_concepts: tuple[str, ...] = ()
        if provenance == TrustTier.T1_HUMAN_DIRECT and isinstance(raw_concepts, list):
            chosen_concepts = tuple(str(c).strip()[:48] for c in raw_concepts[:5] if str(c).strip())
        with self.state_lock:
            node_obj = self.nodes.get(target_id)
            if node_obj is not None and chosen_scope != "general" and (action in ("new", "parallel_fork") or node_obj.domain_scope == "general"):
                node_obj.domain_scope = chosen_scope
                self.save_topic(node_obj)
        return chosen_scope, chosen_concepts

    def _pick_initial_route_target(
        self,
        *,
        user_text: str,
        explicit_topic: str | None,
        forced_topic: str | None,
        has_parallel_cue: bool,
        has_steer_cue: bool,
        llm_choice: dict[str, Any] | None,
        provenance: TrustTier,
    ) -> tuple[str, Literal["continue", "new", "steer", "parallel_fork"], str]:
        prior_ids = set(self.nodes.keys())
        if llm_choice is not None:
            raw_action = str(llm_choice["topic_action"])
            raw_tid = re.sub(r"[^a-z0-9_-]+", "_", str(llm_choice.get("target_node_id") or "").lower()).strip("_")
            raw_parent = re.sub(r"[^a-z0-9_-]+", "_", str(llm_choice.get("parent_node_id") or "").lower()).strip("_")
            if raw_action == "parallel_fork" and provenance == TrustTier.T1_HUMAN_DIRECT:
                parent_node = self.nodes.get(raw_parent) or next((n for n in self.nodes.values() if n.status == "running"), None)
                if parent_node is not None:
                    child = self._spawn_parallel_fork(parent_node, user_text, base_hint=raw_tid)
                    return child.node_id, "parallel_fork", parent_node.node_id
                return self.spawn_fresh_topic(user_text, base_hint=raw_tid), "new", ""
            if raw_action in ("continue", "steer") and raw_tid in self.nodes:
                return raw_tid, ("steer" if raw_action == "steer" else "continue"), ""
            if raw_action == "new" and raw_tid:
                return self.spawn_fresh_topic(user_text, base_hint=raw_tid), "new", ""
            tid = self.route_topic(user_text, explicit_topic=explicit_topic)
            return tid, ("continue" if tid in prior_ids else "new"), ""
        if not forced_topic and has_parallel_cue and not has_steer_cue:
            return self.spawn_fresh_topic(user_text), "new", ""
        tid = self.route_topic(user_text, explicit_topic=explicit_topic)
        node_obj = self.nodes.get(tid)
        act: Literal["continue", "new", "steer", "parallel_fork"] = (
            "steer" if (tid in prior_ids and node_obj is not None and node_obj.status == "running" and has_steer_cue)
            else ("continue" if tid in prior_ids else "new")
        )
        return tid, act, ""

    def front_door_route(
        self,
        user_text: str,
        *,
        explicit_topic: str | None = None,
        hint_topic: str | None = None,
        lens: str = "balanced",
        router_backend: InteractionsBackend | None = None,
        router_model: str = DEFAULT_DISTILLER_MODEL,
        has_active_skills: bool = False,
        provenance: TrustTier = TrustTier.T1_HUMAN_DIRECT,
    ) -> tuple[RouterDecision, float]:
        """Semantic front-door topic + `fast`/`work` tier router (~250ms Flash-Lite with <1ms offline fallback)."""
        t0 = time.monotonic()
        norm_lens = (lens or "balanced").strip().lower()
        forced_topic = self._resolve_forced_topic(user_text, explicit_topic)
        has_parallel_cue = bool(_PARALLEL_CUE_RE.search(user_text or ""))
        has_steer_cue = provenance == TrustTier.T1_HUMAN_DIRECT and any(cue in (user_text or "").lower() for cue in _STEER_CUES)

        with self.state_lock:
            valid_hint = hint_topic if (hint_topic and hint_topic in self.nodes) else None
            if forced_topic and has_parallel_cue and not has_steer_cue:
                existing_forced = self.nodes.get(forced_topic)
                if existing_forced is not None and existing_forced.status == "running":
                    forced_topic, explicit_topic = None, None

        llm_choice = (
            self._call_llm_front_door_router(
                user_text, norm_lens=norm_lens, hint_topic=valid_hint,
                router_backend=router_backend, router_model=router_model,
            )
            if (router_backend is not None and not forced_topic)
            else None
        )
        with self.state_lock:
            target_id, action, parent_id = self._pick_initial_route_target(
                user_text=user_text, explicit_topic=explicit_topic, forced_topic=forced_topic,
                has_parallel_cue=has_parallel_cue, has_steer_cue=has_steer_cue,
                llm_choice=llm_choice, provenance=provenance,
            )
            target_id, action, parent_id = self._apply_zero_blocking_running_guard(
                target_id=target_id, action=action, parent_id=parent_id,
                user_text=user_text, has_parallel_cue=has_parallel_cue, has_steer_cue=has_steer_cue,
                provenance=provenance,
            )
            chosen_tier, reason = self._resolve_tier_decision(
                user_text=user_text, norm_lens=norm_lens, target_node=self.nodes[target_id],
                action=action, has_active_skills=has_active_skills, llm_choice=llm_choice,
            )
            if target_id == "general" and chosen_tier == "work" and not forced_topic:
                target_id, action = self.spawn_fresh_topic(user_text), "new"

        chosen_scope, chosen_concepts = self._resolve_router_domain_and_concepts(
            target_id=target_id, action=action, user_text=user_text, llm_choice=llm_choice, provenance=provenance,
        )
        return (
            RouterDecision(
                topic_action=action, target_node_id=target_id, parent_node_id=parent_id,
                execution_tier=chosen_tier, reason=reason, used_llm=(llm_choice is not None),
                domain_scope=chosen_scope, recall_concepts=chosen_concepts,
            ),
            round((time.monotonic() - t0) * 1000.0, 2),
        )

    def _explicitly_referenced_topics(self, user_text: str) -> set[str]:
        low = (user_text or "").lower()
        if not low:
            return set()
        refs: set[str] = set()
        for tid, node in self.nodes.items():
            tid_low = tid.lower()
            spaced = tid_low.replace("_", " ")
            title_low = node.title.lower()
            parts = [p for p in tid_low.split("_") if len(p) >= 3]
            if (
                tid_low in low
                or spaced in low
                or (len(title_low) >= 4 and title_low in low)
                or (len(parts) >= 2 and all(re.search(rf"\b{re.escape(p)}\b", low) for p in parts))
                or any(re.search(rf"\bproject\s+{re.escape(p)}\b", low) for p in parts)
            ):
                refs.add(tid)
        if any(
            p in low
            for p in ("all projects", "all topics", "across all", "every project", "cross-project", "cross-topic", "consolidated", "synthesis")
        ):
            refs.update(self.nodes.keys())
        return refs

    def _make_topic_trace_loader(self, node_id: str) -> Callable[[str], list[dict[str, Any]]]:
        """Return a path-jailed read-only trace loader restricted strictly to `traces/<node_id>/`."""
        topic_dir = (self.traces_dir / node_id).resolve()

        def _load(rel_trace_path: str) -> list[dict[str, Any]]:
            clean = str(rel_trace_path or "").strip().replace("\\", "/")
            if not clean or clean.startswith("/") or ".." in Path(clean).parts:
                return []
            cand = (self.state_dir / clean)
            if not cand.is_file() or cand.is_symlink():
                return []
            base_real = os.path.realpath(str(topic_dir))
            cand_real = os.path.realpath(str(cand))
            if not cand_real.startswith(base_real.rstrip(os.sep) + os.sep):
                return []
            entries: list[dict[str, Any]] = []
            try:
                for line in cand.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        entries.append(parsed)
            except (OSError, json.JSONDecodeError) as exc:
                logger.debug("Skipping unreadable trace archive %s: %s", clean, exc)
            return entries

        return _load

    def _assess_topic_convergence(self, topic: StackNode) -> ConvergenceAssessment:
        """Assess topic grounding vs. open-ended discovery from persisted StackNode structural state."""
        cmap = DependencyContactMap.from_dict(topic.contact_map)
        vled = VerifiedUnitLedger.from_list(topic.verified_units)
        vcounts = vled.counts()
        passing = vcounts["passing_checks"]
        failing = vcounts["failing_checks"]
        t1_count = max(vcounts["constraints"], len(topic.pinned_facts))
        search_calls = sum(
            1
            for st in topic.steps
            if isinstance(st, dict)
            and st.get("type") == "function_call"
            and str(st.get("name") or "") in ("grep", "list_files", "web_search")
        )
        return assess_convergence(
            files_read_count=len(topic.read_ledger),
            files_modified_count=len(topic.modified_files),
            verified_check_count=passing + failing,
            passing_check_count=passing,
            failing_check_count=failing,
            t1_constraints_count=t1_count,
            exploratory_search_count=search_calls,
            contact_metrics=cmap.convergence_metrics(),
        )

    def evaluate_topic_fold_decision(
        self,
        topic: StackNode,
        *,
        model: str = DEFAULT_MODEL,
        provider: str = "gemini",
        distiller_model: str = "",
        idle_seconds: float | None = None,
    ) -> tuple[FoldDecision, list[dict[str, Any]]]:
        """Evaluate physics-grounded boundary fold decision with Disorder/Convergence Gate."""
        working_tok = topic.active_working_tokens()
        fold_tok = topic.active_foldable_tokens()
        win = max(4096, get_model_context_window(model, provider))
        tail_cap = max(2000, (self.fold_tokens or (win // 10)) // 4)
        recent_tail = _select_safe_recent_tail(topic.steps, tail_cap)
        tail_tok = estimate_tokens(json.dumps(recent_tail)) if recent_tail else 0
        expected_calls = estimate_expected_remaining_calls(
            topic.observed_model_calls,
            topic.turn_count,
            remaining_turns=3,
        )
        conv = self._assess_topic_convergence(topic)
        eff_dmodel = str(distiller_model or self.distiller_model or DEFAULT_DISTILLER_MODEL)
        eff_idle = (
            float(idle_seconds)
            if idle_seconds is not None
            else (_seconds_since_iso(topic.last_active_at) if topic.turn_count > 0 else 0.0)
        )
        dec = should_fold_for_physics(
            working_tokens=working_tok,
            fold_tokens=fold_tok,
            model=model,
            provider=provider,
            at_natural_boundary=True,
            recent_tail_tokens=tail_tok,
            expected_calls=expected_calls,
            idle_seconds=eff_idle,
            distiller_model=eff_dmodel,
            explicit_token_override=self.fold_tokens,
            convergence_mode=conv.mode,
        )
        return dec, recent_tail

    def _collect_unindexed_topic_traces(self, topic: StackNode, fold_id: int, checkpoint_mode: str) -> list[dict[str, Any]]:
        """Index any archived `.thread_state/traces/<node_id>/turn_*.jsonl` files covered by this fold."""
        existing_paths = {str(a.get("trace_path") or "") for a in topic.fold_archives if isinstance(a, dict)}
        added: list[dict[str, Any]] = []
        norm_mode: Any = checkpoint_mode if checkpoint_mode in ("tentative", "masked") else "crystallized"
        for ev in self.events:
            if (ev.node_id or ev.topic_id) != topic.node_id or ev.role != "assistant" or not ev.trace_path:
                continue
            if ev.trace_path in existing_paths:
                continue
            existing_paths.add(ev.trace_path)
            added.append(
                FoldArchiveRecord(
                    fold_id=fold_id,
                    turn_id=ev.turn_id,
                    checkpoint_mode=norm_mode,
                    trace_path=ev.trace_path,
                    start_seq=0,
                    end_seq=0,
                    entities=tuple(sorted(f"path:{p}" for p in topic.read_ledger)[:24]),
                    taint_level=int(topic.taint_level),
                ).to_dict()
            )
        return added

    @staticmethod
    def _build_topic_checkpoint_steps(
        topic: StackNode,
        full_summary: str,
        *,
        checkpoint_mode: str,
        recent_tail: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        label = (
            f"Tentative Topic Checkpoint #{topic.fold_count}"
            if checkpoint_mode == "tentative"
            else f"Lossless Topic Checkpoint #{topic.fold_count}"
        )
        if int(topic.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED):
            body_block = make_nonce_envelope(
                "archived_data",
                full_summary,
                attrs={
                    "taint": f"T{int(topic.taint_level)}",
                    "node_id": topic.node_id,
                    "fold": str(topic.fold_count),
                    "mode": checkpoint_mode,
                },
                prefix="a",
            )
            ckpt_text = f"[{label} for `{topic.node_id}` (Data-Only)]\n{body_block}"
        else:
            ckpt_text = f"[{label} for `{topic.node_id}`]\n{full_summary}"
        ack_txt = "Tentative topic checkpoint loaded." if checkpoint_mode == "tentative" else "Topic checkpoint loaded."
        return [make_user_step(ckpt_text), make_model_output_step(ack_txt), *recent_tail]

    def _mask_topic_tool_outputs_if_needed(
        self,
        topic: StackNode,
        *,
        model: str = DEFAULT_MODEL,
        provider: str = "gemini",
        idle_seconds: float | None = None,
        include_latest_turn: bool = False,
    ) -> tuple[bool, int]:
        """Tier 1 lossless compaction: spill aged bulky tool outputs in `topic.steps` at $0 distiller cost."""
        if len(topic.steps) < 4 or self.fold_tokens is not None:
            return False, 0
        working_tok = topic.active_working_tokens()
        win = max(4096, get_model_context_window(model, provider))
        under_pressure = (working_tok / float(win)) >= CONTEXT_PRESSURE_RATIO
        if include_latest_turn or under_pressure:
            keep_tail = 1
        else:
            last_user_idx = next(
                (i for i in range(len(topic.steps) - 1, -1, -1) if isinstance(topic.steps[i], dict) and topic.steps[i].get("type") == "user_input"),
                -1,
            )
            keep_tail = (len(topic.steps) - last_user_idx) if last_user_idx >= 0 else 1
        step_tok, cand_savings, stubs_by_idx = plan_step_output_masking(
            topic.steps,
            keep_recent_tail_steps=keep_tail,
            taint_level=int(topic.taint_level),
        )
        if not cand_savings:
            return False, 0
        expected_calls = estimate_expected_remaining_calls(
            topic.observed_model_calls,
            topic.turn_count,
            remaining_turns=3,
        )
        eff_idle = (
            float(idle_seconds)
            if idle_seconds is not None
            else (_seconds_since_iso(topic.last_active_at) if topic.turn_count > 0 else 0.0)
        )
        dec = evaluate_masking_breakeven(
            step_tokens=step_tok,
            candidate_savings=cand_savings,
            working_tokens=working_tok,
            expected_calls=expected_calls,
            idle_seconds=eff_idle,
            force_pressure=under_pressure,
            model=model,
            provider=provider,
        )
        if not dec.should_mask or not dec.mask_indices:
            return False, 0
        for idx in dec.mask_indices:
            topic.steps[idx]["result"] = [{"type": "text", "text": stubs_by_idx[idx]}]
        new_trace_arcs = self._collect_unindexed_topic_traces(topic, topic.fold_count, "masked")
        if new_trace_arcs:
            topic.fold_archives.extend(new_trace_arcs)
            topic.fold_archives = topic.fold_archives[-40:]
        topic.reset_measured_working_tokens()
        self.save_topic(topic)
        return True, dec.tokens_freed

    def _fold_topic_if_needed(
        self,
        topic: StackNode,
        *,
        memory_store: Any = None,
        thread_id: str = "main",
        model: str = DEFAULT_MODEL,
        provider: str = "gemini",
    ) -> tuple[bool, float]:
        if len(topic.steps) < 4:
            return False, 0.0
        dec, recent_tail = self.evaluate_topic_fold_decision(topic, model=model, provider=provider)
        if not dec.should_fold:
            return False, 0.0
        if self.fold_tokens is None:
            masked, _freed = self._mask_topic_tool_outputs_if_needed(
                topic, model=model, provider=provider, include_latest_turn=True,
            )
            if masked:
                dec, recent_tail = self.evaluate_topic_fold_decision(topic, model=model, provider=provider)
                if not dec.should_fold:
                    return False, 0.0

        controller = PhaseFoldingController(
            fold_token_threshold=self.fold_tokens, model=model, provider=provider,
            distiller=self.distiller, taint_level=topic.taint_level,
            external_trace_loader=self._make_topic_trace_loader(topic.node_id),
        )
        controller.start_turn(
            [], make_user_step(f"Topic `{topic.node_id}` ongoing thread"),
            task_prompt=f"Topic `{topic.node_id}` ongoing thread", prior_read_ledger=topic.read_ledger,
            prior_contact_map=topic.contact_map, prior_verified_units=topic.verified_units,
            prior_fold_archives=topic.fold_archives, prior_constraints=topic.pinned_constraints,
            prior_fold_count=topic.fold_count, prior_next_trace_seq=topic.next_trace_seq,
        )
        controller.files_modified = list(topic.modified_files)
        controller.phase_steps.extend(topic.steps)
        res = controller.fold_now(
            new_phase="active_topic",
            reason=f"topic `{topic.node_id}` {dec.reason} ({dec.working_tokens} tok / {dec.context_window} window)",
            source_tokens_override=topic.active_foldable_tokens(),
            checkpoint_mode=dec.checkpoint_mode,
            turn_id=self.turn_counter,
        )
        if getattr(res, "aborted_inflation", False):
            return False, res.cost_usd
        topic.fold_count += 1
        topic.needs_refold = False
        topic.contact_map = controller.contact_map.to_dict()
        topic.verified_units = controller.verified_ledger.to_list()
        new_trace_arcs = self._collect_unindexed_topic_traces(topic, topic.fold_count, dec.checkpoint_mode)
        if new_trace_arcs:
            topic.fold_archives.extend(new_trace_arcs)
        with self.state_lock:
            self.total_folds += 1
            self.total_distill_cost_usd += res.cost_usd
        cryst_prefix = controller.verified_ledger.render_markdown(
            include_stale=True, constraints_only=(dec.checkpoint_mode == "tentative"),
        )
        full_summary = f"{cryst_prefix}\n\n{res.summary_text}".strip() if (cryst_prefix and "## Crystallized Verified Units" not in res.summary_text) else res.summary_text
        topic.checkpoints.append(full_summary)
        if memory_store is not None and not topic.ephemeral:
            memory_store.upsert_memory_item({
                "memory_id": f"ckpt_{thread_id}_{topic.node_id}_f{topic.fold_count}",
                "kind": "episode_checkpoint", "subject_key": f"checkpoint_{topic.node_id}",
                "scope": f"topic:{topic.node_id}", "transferable": 0,
                "source_thread_id": thread_id, "source_node_id": topic.node_id,
                "source_turn_id": self.turn_counter, "provenance": int(topic.taint_level),
                "text": full_summary[:3500],
            })
        topic.steps = self._build_topic_checkpoint_steps(
            topic, full_summary, checkpoint_mode=dec.checkpoint_mode, recent_tail=recent_tail,
        )
        topic.reset_measured_working_tokens()
        topic.last_active_at = now_iso_utc()
        self.save_topic(topic)
        return True, res.cost_usd

    def build_working_request(
        self,
        topic_id: str,
        user_text: str,
        *,
        active_skills_block: str = "",
        media_blocks: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], int, int]:
        """Build `(base_prefix_steps, turn_entry_step, working_tokens, bridge_tokens)`."""
        node = self.nodes[topic_id]
        bridge_text = self.build_cross_topic_bridge(topic_id, user_text=user_text)
        bridge_tokens = estimate_tokens(bridge_text)
        media_notice = MEDIA_DATA_FRAMING_NOTICE if media_blocks else ""
        tail_parts = [p for p in (bridge_text, active_skills_block, media_notice, user_text) if p and p.strip()]
        text_body = "\n\n---\n\n".join(tail_parts)
        turn_entry_step = make_user_step(text_body, media_blocks=media_blocks)
        base_prefix_steps = [*node.seed_steps, *node.steps]
        media_tok = sum(estimate_media_block_tokens(b) for b in (media_blocks or []))
        working_tokens = estimate_tokens(json.dumps([*base_prefix_steps, make_user_step(text_body)])) + media_tok
        return base_prefix_steps, turn_entry_step, working_tokens, bridge_tokens

    @staticmethod
    def compact_node_summary(node: StackNode, *, execution_tier: str) -> dict[str, Any]:
        return {
            "node_id": node.node_id,
            "parent_node_id": node.parent_ids[0] if node.parent_ids else "",
            "relation": node.relation,
            "title": node.title,
            "status": node.status,
            "execution_tier": execution_tier,
            "turn_count": node.turn_count,
            "index_visible": node.index_visible,
            "pinned_to_index": node.pinned_to_index,
            "taint_level": int(node.taint_level),
            "is_external_tainted": int(node.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED),
            "modified_files": list(node.modified_files),
            "last_active_at": node.last_active_at,
        }

    @staticmethod
    def _extract_durable_artifacts(
        run_res: AgentRunResult | None,
        tools: WorkspaceTools | None,
        turn_changes: dict[str, Any] | None,
    ) -> tuple[str, list[dict[str, Any]], list[str]]:
        """Extract compact, reload-durable reasoning, workstream steps, and previewable file paths."""
        thoughts: list[str] = []
        ws_steps: list[dict[str, Any]] = []
        if run_res is not None:
            for st in (run_res.last_response_steps or []):
                if st.get("type") == "thought" and st.get("summary"):
                    t_txt = extract_text_from_content(st["summary"], separator="\n\n").strip()
                    if t_txt and t_txt not in thoughts:
                        thoughts.append(t_txt)
            for ent in (run_res.trace_entries or []):
                if not isinstance(ent, dict):
                    continue
                if ent.get("tool") or ent.get("kind") in ("tool", "tool_call", "tool_result"):
                    args = ent.get("arguments") if isinstance(ent.get("arguments"), dict) else {}
                    arg_hint = str(args.get("path") or args.get("command") or args.get("query") or ent.get("target") or ent.get("summary") or "")
                    is_err = bool(ent.get("is_error"))
                    ws_steps.append({
                        "kind": "tool",
                        "name": str(ent.get("tool") or ent.get("name") or "tool"),
                        "target": arg_hint[:200],
                        "summary": arg_hint[:200],
                        "is_error": is_err,
                        "status": "error" if is_err else "done",
                        "preview": str(ent.get("result") or ent.get("result_preview") or ent.get("output") or "")[:320],
                    })
                elif ent.get("kind") in ("thought", "reasoning"):
                    t_txt = str(ent.get("text") or "").strip()
                    if t_txt:
                        if t_txt not in thoughts:
                            thoughts.append(t_txt)
                        ws_steps.append({"kind": "reasoning", "text": t_txt[:600]})
                if len(ws_steps) >= 40:
                    break
        previewable: list[str] = []
        cand_paths: list[str] = []
        if isinstance(turn_changes, dict):
            for fitem in (turn_changes.get("files") or []):
                if isinstance(fitem, dict) and fitem.get("path"):
                    cand_paths.append(str(fitem["path"]).strip())
        if tools is not None:
            cand_paths.extend(sorted(tools.edited_files))
        for raw_p in cand_paths:
            clean = raw_p.replace("\\", "/").lstrip("./")
            if clean and is_previewable_relpath(clean) and clean not in previewable:
                previewable.append(clean)
        thought_blob = "\n\n".join(thoughts)[:4000]
        return thought_blob, ws_steps[:40], previewable[:20]

    def _persist_turn(
        self,
        *,
        turn_id: int,
        run_id: str,
        topic: StackNode,
        user_text: str,
        user_constraints: list[str],
        reply_text: str,
        turn_receipt: str,
        trace_path: str,
        original_draft: str,
        review_verdict: ReviewVerdict | None,
        tools: WorkspaceTools | None,
        execution_tier: str = "work",
        provenance: TrustTier = TrustTier.T1_HUMAN_DIRECT,
        run_res: AgentRunResult | None = None,
    ) -> dict[str, Any] | None:
        turn_changes = (
            commit_turn_snapshot_manifest(self.state_dir, turn_id, tools.turn_snapshots)
            if (tools is not None and tools.turn_snapshots)
            else None
        )
        thought_text, workstream_steps, previewable_files = self._extract_durable_artifacts(run_res, tools, turn_changes)
        self._append_turn_timeline_events(
            turn_id=turn_id, run_id=run_id, topic=topic, user_text=user_text,
            user_constraints=user_constraints, reply_text=reply_text,
            original_draft=original_draft, review_verdict=review_verdict,
            trace_path=trace_path, execution_tier=execution_tier,
            provenance=provenance, turn_changes=turn_changes,
            thought_text=thought_text, workstream_steps=workstream_steps,
            previewable_files=previewable_files, run_res=run_res,
        )
        had_prior_steps = bool(topic.steps)
        preserve_warm = (
            self.fold_tokens is None
            and run_res is not None
            and bool(run_res.phase_steps)
            and run_res.halt_reason != "safety_rejected"
        )
        if preserve_warm and run_res is not None:
            topic.steps.extend(
                _prepare_warm_turn_steps(run_res.phase_steps, reply_text=reply_text, raw_reply=original_draft)
            )
        else:
            stored_reply = f"{turn_receipt}\n\n{reply_text}".strip() if turn_receipt else reply_text
            topic.steps.append(make_user_step(user_text))
            topic.steps.append(make_model_output_step(stored_reply))
        self._record_topic_provider_usage(
            topic,
            run_res=run_res,
            preserve_warm=preserve_warm,
            had_prior_steps=had_prior_steps,
        )
        sync_node_projections(self.events, self.nodes)
        if tools is not None:
            for rel, meta in tools.read_ledger.items():
                topic.read_ledger[rel] = dict(meta)
            for mod in sorted(tools.edited_files):
                if mod not in topic.modified_files:
                    topic.modified_files.append(mod)
        if run_res is not None:
            if run_res.contact_map:
                topic.contact_map = dict(run_res.contact_map)
            if run_res.verified_units:
                topic.verified_units = list(run_res.verified_units)
            if run_res.fold_archives:
                synced_arcs: list[dict[str, Any]] = []
                for arc in run_res.fold_archives:
                    if not isinstance(arc, dict):
                        continue
                    item = dict(arc)
                    if not item.get("trace_path") and trace_path:
                        item["trace_path"] = trace_path
                        item["turn_id"] = int(turn_id)
                    synced_arcs.append(item)
                topic.fold_archives = synced_arcs[-40:]
            next_seq = int(run_res.folding_stats.get("next_trace_seq", 0) or 0)
            if next_seq > topic.next_trace_seq:
                topic.next_trace_seq = next_seq
        for kw in _WORD_RE.findall(user_text.lower()):
            if kw not in _STOPWORDS and kw not in topic.keywords and len(topic.keywords) < 30:
                topic.keywords.append(kw)
        topic.last_active_at = now_iso_utc()
        self.save_topic(topic)
        return turn_changes

    def _append_turn_timeline_events(
        self,
        *,
        turn_id: int,
        run_id: str,
        topic: StackNode,
        user_text: str,
        user_constraints: list[str],
        reply_text: str,
        original_draft: str,
        review_verdict: ReviewVerdict | None,
        trace_path: str,
        execution_tier: str,
        provenance: TrustTier,
        turn_changes: dict[str, Any] | None,
        thought_text: str,
        workstream_steps: list[dict[str, Any]],
        previewable_files: list[str],
        run_res: AgentRunResult | None,
    ) -> None:
        parent_nid = topic.parent_ids[0] if topic.parent_ids else ""
        self.append_event(TimelineEvent(
            turn_id=turn_id,
            timestamp=now_iso_utc(),
            role="user",
            topic_id=topic.node_id,
            node_id=topic.node_id,
            parent_node_id=parent_nid,
            run_id=run_id,
            node_title=topic.title,
            text=user_text,
            constraints=user_constraints,
            est_tokens=estimate_tokens(user_text),
            execution_tier=execution_tier,
            provenance=int(provenance),
        ))
        self.append_event(TimelineEvent(
            turn_id=turn_id,
            timestamp=now_iso_utc(),
            role="assistant",
            topic_id=topic.node_id,
            node_id=topic.node_id,
            parent_node_id=parent_nid,
            run_id=run_id,
            node_title=topic.title,
            text=reply_text,
            constraints=[],
            est_tokens=estimate_tokens(reply_text),
            original_draft=original_draft if original_draft != reply_text else "",
            review_verdict=review_verdict.to_dict() if (review_verdict and review_verdict.verdict != "skipped") else None,
            trace_path=trace_path,
            execution_tier=execution_tier,
            turn_changes=turn_changes,
            provenance=int(provenance),
            thought_text=thought_text,
            workstream_steps=workstream_steps,
            previewable_files=previewable_files,
            truncated=bool(run_res.truncated) if run_res is not None else False,
        ))

    @staticmethod
    def _record_topic_provider_usage(
        topic: StackNode,
        *,
        run_res: AgentRunResult | None,
        preserve_warm: bool,
        had_prior_steps: bool,
    ) -> None:
        if run_res is None:
            return
        last_in = 0
        last_cached = 0
        base_overhead: int | None = None
        if preserve_warm and run_res.last_usage.total_input_tokens > 0:
            last_in = int(run_res.last_usage.total_input_tokens) + int(run_res.last_usage.total_output_tokens)
            last_cached = int(run_res.last_usage.total_cached_tokens)
            if not had_prior_steps and topic.base_overhead_tokens == 0 and run_res.hop_timings and run_res.phase_steps:
                first_in = int(run_res.hop_timings[0].input_tokens)
                entry_est = estimate_tokens(json.dumps(run_res.phase_steps[0]))
                if first_in > entry_est:
                    base_overhead = first_in - entry_est
        elif not preserve_warm:
            topic.reset_measured_working_tokens()
        topic.record_provider_usage(
            last_input_tokens=last_in,
            last_cached_tokens=last_cached,
            total_input_tokens=run_res.total_input_tokens,
            total_cached_tokens=run_res.total_cached_tokens,
            cacheable_tokens=int(run_res.folding_stats.get("observed_cacheable_tokens", 0) or 0),
            prefix_cached_tokens=int(run_res.folding_stats.get("observed_prefix_cached_tokens", 0) or 0),
            model_calls=len(run_res.hop_timings) or run_res.steps,
            base_overhead_tokens=base_overhead,
        )


    def _emit_turn_deltas_if_needed(
        self,
        on_event: EventCallback | None,
        seen_text: bool,
        steps: list[dict[str, Any]],
        reply_text: str,
    ) -> None:
        if on_event is None or seen_text:
            return
        for idx, st in enumerate(steps):
            if st.get("type") == "thought" and st.get("summary"):
                summary_txt = extract_text_from_content(st["summary"], separator="\n\n")
                if summary_txt:
                    emit_event(on_event, "thought_delta", text=summary_txt, index=idx)
        if reply_text:
            emit_event(on_event, "text_delta", text=reply_text, index=0)

    def _emit_completion(
        self,
        on_event: EventCallback | None,
        result: ThreadTurnResult,
        run_res: AgentRunResult,
        distill_cost: float,
    ) -> None:
        in_tok = run_res.total_input_tokens or result.working_context_tokens
        cache_pct = round((run_res.total_cached_tokens / in_tok) * 100.0, 2) if in_tok > 0 else 0.0
        timings_dict = result.timings.to_dict() if result.timings is not None else None
        emit_event(
            on_event,
            "metrics",
            run_id=result.run_id,
            turn_id=result.turn_id,
            topic_id=result.topic_id,
            node_id=result.node_id,
            execution_tier=result.execution_tier,
            input_tokens=in_tok,
            cached_tokens=run_res.total_cached_tokens,
            output_tokens=run_res.total_output_tokens,
            thought_tokens=run_res.total_thought_tokens,
            cache_hit_pct=cache_pct,
            working_context_tokens=result.working_context_tokens,
            bridge_tokens=result.bridge_tokens,
            cost_usd=result.cost_usd,
            distill_cost_usd=round(distill_cost, 6),
            wall_ms=run_res.wall_ms,
            ttft_ms=run_res.last_ttft_ms,
            total_cost_usd=round(self.total_cost_usd, 6),
            peak_context_tokens=self.peak_context_tokens,
            tool_calls=result.tool_calls,
            timings=timings_dict,
        )
        node_obj = self.nodes.get(result.node_id)
        node_summary = self.compact_node_summary(node_obj, execution_tier=result.execution_tier) if node_obj is not None else None
        emit_event(
            on_event,
            "done",
            run_id=result.run_id,
            turn_id=result.turn_id,
            topic_id=result.topic_id,
            node_id=result.node_id,
            topic_title=node_obj.title if node_obj is not None else result.node_id,
            node_title=node_obj.title if node_obj is not None else result.node_id,
            execution_tier=result.execution_tier,
            reply_text=result.reply_text,
            original_draft=result.original_draft,
            halt_reason=result.halt_reason,
            truncated=bool(result.truncated),
            folded_this_turn=result.folded_this_turn,
            cost_usd=result.cost_usd,
            working_context_tokens=result.working_context_tokens,
            bridge_tokens=result.bridge_tokens,
            trace_path=result.trace_path,
            timings=timings_dict,
            node_summary=node_summary,
            turn_changes=result.turn_changes,
        )

    def _try_inject_steer(
        self,
        *,
        rid: str,
        turn_id: int,
        topic: StackNode,
        user_text: str,
        router_dec: RouterDecision,
        active_runs: ActiveRunRegistry | None,
        provenance: TrustTier,
        thread_id: str,
        on_event: EventCallback | None,
    ) -> ThreadTurnResult | None:
        if provenance != TrustTier.T1_HUMAN_DIRECT or router_dec.topic_action != "steer" or active_runs is None:
            return None
        running = active_runs.get_by_node(topic.node_id, thread_id=thread_id, exclude_run_id=rid)
        if running is None:
            return None
        msg = SteerMessage(steer_id=f"st_{uuid.uuid4().hex[:8]}", kind="guidance", text=user_text)
        running.steer_queue.push(msg)
        reply = f"Guidance sent to running `{topic.title}`."
        emit_event(
            on_event, "steer_injected", run_id=rid, target_run_id=running.run_id,
            turn_id=turn_id, topic_id=topic.node_id, node_id=topic.node_id,
            steer_id=msg.steer_id, text=user_text,
        )
        emit_event(
            on_event, "done", run_id=rid, turn_id=turn_id, topic_id=topic.node_id,
            node_id=topic.node_id, topic_title=topic.title, node_title=topic.title,
            execution_tier="fast", reply_text=reply, halt_reason="steered_active_run",
            cost_usd=0.0, working_context_tokens=0, bridge_tokens=0,
            node_summary=self.compact_node_summary(topic, execution_tier="work"),
        )
        return ThreadTurnResult(
            turn_id=turn_id, topic_id=topic.node_id, node_id=topic.node_id, run_id=rid,
            reply_text=reply, working_context_tokens=0, bridge_tokens=0,
            folded_this_turn=False, cost_usd=0.0, distill_cost_usd=0.0,
            halt_reason="steered_active_run", execution_tier="fast", router_decision=router_dec,
        )

    def acquire_node_lock(
        self,
        *,
        rid: str,
        turn_id: int,
        topic: StackNode,
        on_event: EventCallback | None,
    ) -> threading.RLock:
        node_lock = self._lock_for_node(topic.node_id)
        if not node_lock.acquire(blocking=False):
            emit_event(
                on_event, "queued", run_id=rid, turn_id=turn_id, topic_id=topic.node_id,
                node_id=topic.node_id, node_title=topic.title, message=f"Waiting for {topic.title}...",
            )
            node_lock.acquire()
        return node_lock

    @staticmethod
    def _select_execution_config(
        *,
        router_dec: RouterDecision,
        model: str,
        fast_model: str,
        system_instruction: str,
        fast_system_instruction: str,
        thinking_level: str,
        eff_mode: str,
        lens: str = "balanced",
    ) -> tuple[Literal["fast", "work"], str, str, str, str]:
        norm_lens = (lens or "balanced").strip().lower()
        if norm_lens == "rigorous":
            return "work", model, system_instruction, "high", eff_mode
        use_fast = bool(router_dec.execution_tier == "fast" and fast_system_instruction.strip())
        if use_fast:
            return "fast", fast_model, fast_system_instruction, "minimal", eff_mode
        return "work", model, system_instruction, thinking_level, eff_mode

    def _route_and_plan_turn(
        self,
        *,
        rid: str,
        user_text: str,
        explicit_topic: str | None,
        hint_topic: str | None,
        skill_registry: SkillRegistry | None,
        terrain: TerrainReport | None,
        tools: WorkspaceTools | None,
        tools_mode: str | None,
        model: str,
        thinking_level: str,
        lens: str,
        max_steps: int,
        router_backend: InteractionsBackend | None,
        fast_model: str,
        provenance: TrustTier,
        taint_source_override: str,
        on_event: EventCallback | None,
    ) -> tuple[int, StackNode, list[str], list[SkillPack], str, RouterDecision, float]:
        active_skills: list[SkillPack] = []
        if skill_registry is not None and provenance == TrustTier.T1_HUMAN_DIRECT:
            active_skills = SkillRouter(skill_registry).route(user_text, terrain=terrain)

        prior_topics = set(self.nodes.keys())
        router_dec, route_ms = self.front_door_route(
            user_text,
            explicit_topic=explicit_topic,
            hint_topic=hint_topic,
            lens=lens,
            router_backend=router_backend,
            router_model=fast_model,
            has_active_skills=bool(active_skills),
            provenance=provenance,
        )
        with self.state_lock:
            self.turn_counter += 1
            turn_id = self.turn_counter
            topic_id = router_dec.target_node_id
            topic = self.nodes[topic_id]
            if int(provenance) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED):
                topic.escalate_taint(TrustTier.T3_EXTERNAL_UNTRUSTED, taint_source_override or "external_input")
            for sk in active_skills:
                if sk.is_mcp_remote:
                    topic.escalate_taint(TrustTier.T3_EXTERNAL_UNTRUSTED, f"mcp_skill:{sk.slug}")

        user_constraints = extract_constraints(user_text, provenance=provenance)
        for c in user_constraints:
            self.pin_constraint(topic_id, c, turn_id=turn_id, provenance=provenance)
        emit_event(
            on_event, "route", run_id=rid, turn_id=turn_id, topic_id=topic_id, node_id=topic_id,
            parent_node_id=router_dec.parent_node_id or (topic.parent_ids[0] if topic.parent_ids else ""),
            topic_action=router_dec.topic_action,
            topic_title=topic.title, node_title=topic.title, is_new_topic=(topic_id not in prior_topics),
            constraints=user_constraints, total_topics=len(self.nodes),
            execution_tier=router_dec.execution_tier, route_ms=route_ms,
            router_decision=router_dec.to_dict(),
            node_summary=self.compact_node_summary(topic, execution_tier=router_dec.execution_tier),
        )
        if active_skills:
            emit_event(
                on_event, "skill_routed", run_id=rid, turn_id=turn_id, node_id=topic_id,
                skills=[{"slug": s.slug, "title": s.title, "gate": s.mechanical_gate.get("kind")} for s in active_skills],
            )
        eff_mode = tools_mode if tools_mode is not None else ("none" if tools is None else ("readonly" if tools.readonly else "full"))
        plan = StackExecutionPlan(
            plan_id=f"plan_{uuid.uuid4().hex[:8]}", run_id=rid, node_id=topic_id, turn_id=turn_id,
            total_budget_cap_usd=topic.budget_cap_usd,
            stages=(StageSpec(
                stage_id="stage_1", role="worker", pack_slug=topic.pack_slug,
                skill_slugs=tuple(s.slug for s in active_skills), model=model, thinking_level=thinking_level,
                tools_mode=eff_mode if eff_mode in ("none", "readonly", "full") else "full", max_steps=max_steps,
            ),),
        )
        emit_event(on_event, "plan_created", **plan.to_dict())
        return turn_id, topic, user_constraints, active_skills, eff_mode, router_dec, route_ms

    def _run_post_draft_checks(
        self,
        *,
        rid: str,
        turn_id: int,
        topic: StackNode,
        user_text: str,
        reply_text: str,
        turn_receipt: str,
        run_res: AgentRunResult,
        active_skills: list[SkillPack],
        skill_registry: SkillRegistry | None,
        profile_stack: UserProfileStack | None,
        review_backend: InteractionsBackend | None,
        review_model: str,
        tools: WorkspaceTools | None,
        persona_register: str,
        on_event: EventCallback | None,
    ) -> tuple[str, ReviewVerdict | None, float, float]:
        if skill_registry is not None and run_res.gate_results:
            for gr in run_res.gate_results:
                first_rule = gr.violations[0].rule if gr.violations else ""
                lesson = gr.violations[0].message if (gr.violations and gr.gate_kind != "command_check") else ""
                skill_registry.record_outcome(
                    gr.skill_slug,
                    passed=gr.passed,
                    scar_lesson=lesson,
                    rule_id=first_rule,
                    violation_count=len(gr.violations),
                )
            emit_event(on_event, "gate", run_id=rid, node_id=topic.node_id, passed=all(g.passed for g in run_res.gate_results), results=[g.to_dict() for g in run_res.gate_results])

        if profile_stack is None or run_res.halt_reason != "completed":
            return reply_text, None, 0.0, 0.0

        t_rev0 = time.monotonic()
        explicit_rev = any(s.slug == "recipient-experience-review" for s in active_skills)
        mod_files = sorted(tools.edited_files) if tools is not None else []
        changed_lines = tools.changed_lines_total if tools is not None else 0
        cmds_exec = list(tools.commands_executed) if tools is not None else []
        urls_cited = list(tools.urls_cited) if tools is not None else []
        verdict = run_recipient_experience_review(
            user_prompt=user_text, draft_text=reply_text, execution_receipt=turn_receipt,
            profile=profile_stack, scope="ui" if any(f.endswith((".html", ".css")) for f in mod_files) else "code",
            backend=review_backend, model=review_model, modified_files=mod_files,
            changed_lines=changed_lines, explicit_requested=explicit_rev, had_gate_repair=run_res.had_gate_repair,
            taint_level=int(topic.taint_level), taint_sources=list(topic.taint_sources),
            commands_executed=cmds_exec, urls_cited=urls_cited, persona_register=persona_register,
        )
        review_ms = round((time.monotonic() - t_rev0) * 1000.0, 2)
        if verdict.verdict != "skipped":
            emit_event(on_event, "review_verdict", run_id=rid, turn_id=turn_id, node_id=topic.node_id, **verdict.to_dict())
            if verdict.verdict == "revise_presentation" and verdict.revised_text:
                return verdict.revised_text, verdict, verdict.cost_usd, review_ms
        return reply_text, verdict, verdict.cost_usd, review_ms

    def _prepare_turn_request(
        self,
        *,
        topic: StackNode,
        turn_id: int,
        user_text: str,
        active_skills: list[SkillPack],
        execution_tier: Literal["fast", "work"],
        provenance: TrustTier,
        taint_source: str,
        recall_block: str = "",
        media_blocks: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], int, int]:
        prompt_user_text = (
            make_nonce_envelope(
                "untrusted_mcp_app",
                user_text,
                attrs={"source": taint_source or "mcp_app", "taint": "T3"},
                prefix="u",
            )
            if provenance == TrustTier.T3_EXTERNAL_UNTRUSTED
            else user_text
        )
        skills_block = render_active_skills_block(active_skills, turn_id=turn_id)
        if execution_tier == "fast":
            base_prefix = [*topic.seed_steps, *_slice_fast_prefix_steps(topic.steps, limit=4)]
            media_notice = MEDIA_DATA_FRAMING_NOTICE if media_blocks else ""
            fast_body = "\n\n".join(p for p in (recall_block, media_notice, prompt_user_text) if p and p.strip())
            turn_entry = make_user_step(fast_body, media_blocks=media_blocks)
            media_tok = sum(estimate_media_block_tokens(b) for b in (media_blocks or []))
            est_tok = estimate_tokens(json.dumps([*base_prefix, make_user_step(fast_body)])) + media_tok
            return base_prefix, turn_entry, est_tok, estimate_tokens(recall_block)
        combined_skills = "\n\n".join(p for p in (recall_block, skills_block) if p and p.strip())
        return self.build_working_request(
            topic.node_id, prompt_user_text, active_skills_block=combined_skills, media_blocks=media_blocks,
        )

    def _run_pre_turn_compaction(
        self,
        *,
        rid: str,
        turn_id: int,
        topic: StackNode,
        model: str,
        provider: str,
        memory_store: Any,
        thread_id: str,
        on_event: EventCallback | None,
    ) -> tuple[bool, float]:
        pre_masked, pre_freed = self._mask_topic_tool_outputs_if_needed(
            topic, model=model, provider=provider,
        )
        if pre_masked:
            emit_event(on_event, "mask", run_id=rid, turn_id=turn_id, topic_id=topic.node_id, node_id=topic.node_id, when="pre", tokens_freed=pre_freed)
        folded, distill_cost = self._fold_topic_if_needed(
            topic, memory_store=memory_store, thread_id=thread_id, model=model, provider=provider,
        )
        if folded:
            ckpt_mode = str(topic.fold_archives[-1].get("checkpoint_mode", "crystallized")) if topic.fold_archives else "crystallized"
            emit_event(on_event, "fold", run_id=rid, turn_id=turn_id, topic_id=topic.node_id, node_id=topic.node_id, when="pre", fold_count=topic.fold_count, checkpoint_mode=ckpt_mode, distill_cost_usd=round(distill_cost, 6))
        return folded, distill_cost

    def _execute_node_loop(
        self,
        *,
        rid: str,
        turn_id: int,
        topic: StackNode,
        user_text: str,
        active_skills: list[SkillPack],
        eff_mode: str,
        execution_tier: Literal["fast", "work"],
        backend: InteractionsBackend,
        model: str,
        system_instruction: str,
        thinking_level: str,
        stream: bool,
        max_steps: int,
        tools: WorkspaceTools | None,
        steer_queue: SteerQueue | None,
        cancel_token: CancellationToken | None,
        provenance: TrustTier,
        taint_source: str,
        on_event: EventCallback | None,
        recall_block: str = "",
        memory_store: Any = None,
        thread_id: str = "main",
        disable_web_search: bool = False,
        media_blocks: list[dict[str, Any]] | None = None,
    ) -> tuple[AgentRunResult, int, int, bool, float, bool]:
        prov_id = str(getattr(backend, "provider_id", "gemini") or "gemini")
        folded, distill_cost = self._run_pre_turn_compaction(
            rid=rid, turn_id=turn_id, topic=topic, model=model, provider=prov_id,
            memory_store=memory_store, thread_id=thread_id, on_event=on_event,
        )

        base_prefix, turn_entry, working_tokens, bridge_tokens = self._prepare_turn_request(
            topic=topic, turn_id=turn_id, user_text=user_text, active_skills=active_skills,
            execution_tier=execution_tier, provenance=provenance, taint_source=taint_source,
            recall_block=recall_block, media_blocks=media_blocks,
        )
        sys_prompt = system_instruction or "You are a concise, precise assistant."
        emit_event(
            on_event, "stack", run_id=rid, turn_id=turn_id, topic_id=topic.node_id, node_id=topic.node_id,
            model=model, thinking_level=thinking_level, execution_tier=execution_tier,
            working_context_tokens=working_tokens, bridge_tokens=bridge_tokens, system_tokens=estimate_tokens(sys_prompt),
        )

        seen_text = False

        def _tap(ev: dict[str, Any]) -> None:
            nonlocal seen_text
            if ev.get("type") == "text_delta":
                seen_text = True
            if on_event is not None:
                on_event({"run_id": rid, "node_id": topic.node_id, "node_title": topic.title, **ev})

        controller = PhaseFoldingController(
            fold_token_threshold=self.fold_tokens, model=model, provider=prov_id,
            distiller=self.distiller, on_event=_tap if on_event is not None else None,
            taint_level=topic.taint_level,
        )

        def _on_tool_taint(tier: TrustTier, source: str) -> None:
            topic.escalate_taint(tier, source)
            controller.taint_level = topic.taint_level

        self._bind_tools_to_node(
            tools, topic=topic, rid=rid, tap=_tap if on_event is not None else None, on_taint=_on_tool_taint,
            memory_store=memory_store, user_text=user_text, cancel_token=cancel_token,
        )

        runner = AgentLoopRunner(
            backend=backend, tools=tools, system_instruction=sys_prompt, model=model,
            thinking_level=thinking_level, tools_mode=eff_mode, stream=stream, max_steps=max_steps,
            controller=controller, steer_queue=steer_queue, cancel_token=cancel_token,
            active_skills=active_skills, on_event=_tap if on_event is not None else None,
            emit_done=False, disable_web_search=disable_web_search,
        )
        emit_event(on_event, "stage_started", run_id=rid, stage_id="stage_1", node_id=topic.node_id, turn_id=turn_id)
        run_res = runner.run_turn(
            base_prefix, turn_entry, task_prompt=user_text, prior_read_ledger=topic.read_ledger,
            prior_prefix_tokens=topic.last_input_tokens, prior_contact_map=topic.contact_map,
            prior_verified_units=topic.verified_units, prior_fold_archives=topic.fold_archives,
            prior_constraints=topic.pinned_constraints, prior_fold_count=topic.fold_count,
            prior_next_trace_seq=topic.next_trace_seq,
            external_trace_loader=self._make_topic_trace_loader(topic.node_id),
            on_event=_tap if on_event is not None else None,
        )
        emit_event(on_event, "stage_completed", run_id=rid, stage_id="stage_1", node_id=topic.node_id, halt_reason=run_res.halt_reason)
        return run_res, working_tokens, bridge_tokens, folded, distill_cost, seen_text

    @staticmethod
    def _bind_tools_to_node(
        tools: WorkspaceTools | None,
        *,
        topic: StackNode,
        rid: str,
        tap: EventCallback | None,
        on_taint: Callable[[TrustTier, str], None],
        memory_store: Any,
        user_text: str,
        cancel_token: CancellationToken | None,
    ) -> None:
        if tools is None:
            return
        tools.node_id, tools.node_title, tools.run_id, tools.on_event = topic.node_id, topic.title, rid, tap
        tools.taint_level, tools.taint_sources, tools.on_taint = topic.taint_level, list(topic.taint_sources), on_taint
        tools.memory_store, tools.unanchored = memory_store, bool(topic.unanchored)
        tools.attached_note_ids, tools.current_user_prompt = tuple(topic.attached_note_ids), user_text
        if cancel_token is not None:
            tools.cancel_token = cancel_token

    def _record_turn_timing_and_result(
        self,
        *,
        t_turn0: float,
        rid: str,
        turn_id: int,
        topic: StackNode,
        reply_text: str,
        raw_reply: str,
        working_tokens: int,
        bridge_tokens: int,
        folded: bool,
        distill_cost: float,
        review_cost: float,
        review_ms: float,
        route_ms: float,
        router_dec: RouterDecision,
        effective_tier: Literal["fast", "work"],
        chosen_model: str,
        run_res: AgentRunResult,
        active_skills: list[SkillPack],
        review_verdict: ReviewVerdict | None,
        trace_path: str,
        on_event: EventCallback | None,
        turn_changes: dict[str, Any] | None = None,
    ) -> ThreadTurnResult:
        total_turn_cost = round(run_res.primary_cost_usd + distill_cost + review_cost, 6)
        in_tok = run_res.total_input_tokens or working_tokens
        cache_pct = round((run_res.total_cached_tokens / in_tok) * 100.0, 2) if in_tok > 0 else 0.0
        timing = TurnTiming(
            run_id=rid,
            turn_id=turn_id,
            node_id=topic.node_id,
            route_ms=route_ms,
            router_decision=router_dec,
            execution_tier=effective_tier,
            model=chosen_model,
            hops=tuple(run_res.hop_timings),
            tools=tuple(run_res.tool_timings),
            tool_ms=round(sum(t.elapsed_ms for t in run_res.tool_timings), 2),
            review_ms=review_ms,
            total_ms=round((time.monotonic() - t_turn0) * 1000.0, 2),
            cache_hit_pct=cache_pct,
            cost_usd=total_turn_cost,
        )
        self.append_timing(timing)
        with self.state_lock:
            self.peak_context_tokens = max(self.peak_context_tokens, working_tokens)
            self.total_input_tokens += run_res.total_input_tokens or working_tokens
            self.total_cost_usd += total_turn_cost
            self.context_tokens_by_turn.append(working_tokens)
        result = ThreadTurnResult(
            turn_id=turn_id, topic_id=topic.node_id, node_id=topic.node_id, run_id=rid,
            reply_text=reply_text, working_context_tokens=working_tokens, bridge_tokens=bridge_tokens,
            folded_this_turn=folded, cost_usd=total_turn_cost, distill_cost_usd=round(distill_cost, 6),
            halt_reason=run_res.halt_reason, tool_calls=run_res.tool_calls,
            active_skills=[s.slug for s in active_skills], review_verdict=review_verdict,
            trace_path=trace_path, original_draft=raw_reply if raw_reply != reply_text else "",
            execution_tier=effective_tier, router_decision=router_dec, timings=timing,
            turn_changes=turn_changes, truncated=bool(run_res.truncated),
        )
        self._emit_completion(on_event, result, run_res, distill_cost)
        return result

    def _finalize_post_turn_state(
        self,
        *,
        rid: str,
        turn_id: int,
        topic: StackNode,
        user_text: str,
        user_constraints: list[str],
        reply_text: str,
        raw_reply: str,
        turn_receipt: str,
        trace_path: str,
        review_verdict: ReviewVerdict | None,
        tools: WorkspaceTools | None,
        profile_stack: UserProfileStack | None,
        provenance: TrustTier,
        folded: bool,
        execution_tier: str,
        on_event: EventCallback | None,
        memory_store: Any = None,
        thread_id: str = "main",
        run_res: AgentRunResult | None = None,
        model: str = "",
        provider: str = "gemini",
    ) -> tuple[bool, float, dict[str, Any] | None]:
        turn_changes = self._persist_turn(
            turn_id=turn_id, run_id=rid, topic=topic, user_text=user_text, user_constraints=user_constraints,
            reply_text=reply_text, turn_receipt=turn_receipt, trace_path=trace_path,
            original_draft=raw_reply, review_verdict=review_verdict, tools=tools,
            execution_tier=execution_tier, provenance=provenance, run_res=run_res,
        )
        if memory_store is not None and not topic.ephemeral:
            sync_commit_t1_turn(
                memory_store,
                thread_id=thread_id,
                node_id=topic.node_id,
                turn_id=turn_id,
                user_text=user_text,
                domain_scope=topic.domain_scope,
                provenance=provenance,
                constraints=user_constraints,
            )
        post_dcost = 0.0
        if not folded:
            post_masked, post_freed = self._mask_topic_tool_outputs_if_needed(
                topic, model=model or DEFAULT_MODEL, provider=provider, idle_seconds=0.0,
            )
            if post_masked:
                emit_event(on_event, "mask", run_id=rid, turn_id=turn_id, topic_id=topic.node_id, node_id=topic.node_id, when="post", tokens_freed=post_freed)
            post_folded, post_dcost = self._fold_topic_if_needed(
                topic, memory_store=memory_store, thread_id=thread_id,
                model=model or DEFAULT_MODEL, provider=provider,
            )
            folded = post_folded
            if post_folded:
                ckpt_mode = str(topic.fold_archives[-1].get("checkpoint_mode", "crystallized")) if topic.fold_archives else "crystallized"
                emit_event(on_event, "fold", run_id=rid, turn_id=turn_id, topic_id=topic.node_id, node_id=topic.node_id, when="post", fold_count=topic.fold_count, checkpoint_mode=ckpt_mode, distill_cost_usd=round(post_dcost, 6))
        if profile_stack is not None:
            observed = ProfileObserver().observe_turn(
                profile_stack, user_text=user_text, turn_id=turn_id,
                denied_notes=list(tools.denied_notes) if tools is not None else [], provenance=provenance,
            )
            if observed:
                emit_event(on_event, "profile_observed", run_id=rid, turn_id=turn_id, traits=[t.to_dict() for t in observed])
        return folded, post_dcost, turn_changes




    def _run_ephemeral_turn(
        self,
        *,
        rid: str,
        user_text: str,
        backend: InteractionsBackend,
        model: str,
        system_instruction: str,
        thinking_level: str,
        stream: bool,
        max_steps: int,
        tools: WorkspaceTools | None,
        eff_mode: str,
        steer_queue: SteerQueue | None,
        cancel_token: CancellationToken | None,
        memory_store: Any,
        workspace_root: Path | None,
        thread_id: str,
        on_event: EventCallback | None,
        disable_web_search: bool = False,
    ) -> ThreadTurnResult:
        """Execute an Off-the-Record turn with ZERO persistent writes to disk, memory.sqlite, or profile."""
        recall_block = ""
        if memory_store is not None:
            rec = MemoryRecallEngine(memory_store, workspace_root=workspace_root).recall(
                user_text=user_text, thread_id=thread_id, node_id="ephemeral",
                domain_scope=classify_domain_scope_offline(user_text), execution_tier="work",
            )
            recall_block = rec.prompt_block
        body = f"{recall_block}\n\n{user_text}".strip() if recall_block else user_text
        turn_entry = make_user_step(body)
        seen_text = False

        def _tap(ev: dict[str, Any]) -> None:
            nonlocal seen_text
            if ev.get("type") == "text_delta":
                seen_text = True
            if on_event is not None:
                on_event({"run_id": rid, "node_id": "ephemeral", "node_title": "Off the record", "ephemeral": True, **ev})

        runner = AgentLoopRunner(
            backend=backend, tools=tools, system_instruction=system_instruction or "You are a concise, precise assistant.",
            model=model, thinking_level=thinking_level, tools_mode=eff_mode, stream=stream, max_steps=max_steps,
            steer_queue=steer_queue, cancel_token=cancel_token,
            on_event=_tap if on_event is not None else None, emit_done=False,
            disable_web_search=disable_web_search,
        )
        run_res = runner.run_turn([], turn_entry, task_prompt=user_text, on_event=_tap if on_event is not None else None)
        reply = run_res.final_text or ""
        self._emit_turn_deltas_if_needed(on_event, seen_text, run_res.last_response_steps, reply)
        emit_event(
            on_event, "done", run_id=rid, turn_id=0, topic_id="ephemeral", node_id="ephemeral",
            topic_title="Off the record", node_title="Off the record", execution_tier="work",
            reply_text=reply, halt_reason=run_res.halt_reason, truncated=bool(run_res.truncated),
            cost_usd=round(run_res.primary_cost_usd, 6), ephemeral=True,
        )
        return ThreadTurnResult(
            turn_id=0, topic_id="ephemeral", node_id="ephemeral", run_id=rid,
            reply_text=reply, working_context_tokens=estimate_tokens(body), bridge_tokens=estimate_tokens(recall_block),
            folded_this_turn=False, cost_usd=round(run_res.primary_cost_usd, 6), distill_cost_usd=0.0,
            halt_reason=run_res.halt_reason, tool_calls=run_res.tool_calls, execution_tier="work",
            truncated=bool(run_res.truncated),
        )

    def _bind_attached_notes_to_topic(
        self,
        topic: StackNode,
        attached_note_ids: list[str] | tuple[str, ...],
        memory_store: Any,
    ) -> None:
        if not attached_note_ids or memory_store is None:
            return
        seeded_blob = "\n".join(extract_text_from_content(st.get("content")) for st in topic.seed_steps)
        added_blocks: list[str] = []
        for raw_nid in dict.fromkeys(str(n or "").strip() for n in attached_note_ids if str(n or "").strip()):
            note = memory_store.get_note(raw_nid)
            if note is None:
                continue
            if raw_nid not in topic.attached_note_ids:
                topic.attached_note_ids.append(raw_nid)
            prov = int(note.get("provenance", int(TrustTier.T2_LOCAL_WORKSPACE)))
            if prov >= int(TrustTier.T3_EXTERNAL_UNTRUSTED):
                topic.escalate_taint(TrustTier(prov), f"attached_note:{raw_nid}")
                safe_title = re.sub(r"[^A-Za-z0-9 .:/_-]+", " ", str(note.get("title") or raw_nid)).strip()[:60] or raw_nid
                safe_uri = str(note.get("source_uri") or "")[:120]
                summary = f'<untrusted_pointer note_id="{raw_nid}" uri="{safe_uri}">{safe_title}</untrusted_pointer>'
            elif str(note.get("doc_type") or "") in ("image", "pdf"):
                topic.escalate_taint(TrustTier.T2_LOCAL_WORKSPACE, f"attached_media:{raw_nid}")
                summary = f"Media Attachment `{raw_nid}` ({note['title']}): {note['thesis']} (binary delivered JIT on attached turn; never stored in steps)"
            else:
                if prov >= int(TrustTier.T2_LOCAL_WORKSPACE):
                    topic.escalate_taint(TrustTier(prov), f"attached_note:{raw_nid}")
                summary = f"Stack-Note `{raw_nid}` ({note['title']}, {note['source_uri']}): {note['thesis']}\nInvariants: {note['invariants_md'][:400]}\nSections: {note['section_map_md'][:300]}"
            if raw_nid not in seeded_blob:
                added_blocks.append(summary)
                seeded_blob = f"{seeded_blob}\n{raw_nid}"
        if added_blocks:
            topic.seed_steps.append(make_user_step("[Attached Artifact Stack-Notes]\n" + "\n\n".join(added_blocks)))
            topic.seed_steps.append(make_model_output_step("Attached Stack-Notes loaded."))

    def _compute_turn_recall(
        self,
        *,
        memory_store: Any,
        workspace_root: Path | None,
        user_text: str,
        thread_id: str,
        topic: StackNode,
        router_dec: RouterDecision,
        provenance: TrustTier,
        attached_note_ids: list[str] | tuple[str, ...],
        effective_tier: Literal["fast", "work"],
        chosen_model: str,
        chosen_sys: str,
        chosen_thinking: str,
        chosen_tools_mode: str,
        work_model: str,
        work_sys: str,
        work_thinking: str,
        work_tools_mode: str,
    ) -> tuple[str, Literal["fast", "work"], str, str, str, str]:
        if memory_store is None:
            return "", effective_tier, chosen_model, chosen_sys, chosen_thinking, chosen_tools_mode
        combined_notes = list(dict.fromkeys([*topic.attached_note_ids, *(str(n) for n in attached_note_ids if n)]))
        concepts = router_dec.recall_concepts if provenance == TrustTier.T1_HUMAN_DIRECT else ()
        rec_eng = MemoryRecallEngine(memory_store, workspace_root=workspace_root)
        rec_res = rec_eng.recall(
            user_text=user_text, thread_id=thread_id, node_id=topic.node_id,
            domain_scope=topic.domain_scope, execution_tier=effective_tier,
            unanchored=topic.unanchored, lineage_ids=self._lineage_ancestors(topic.node_id),
            recall_concepts=concepts, attached_note_ids=combined_notes,
        )
        if effective_tier == "fast" and rec_res.escalate_to_work:
            effective_tier = "work"
            chosen_model, chosen_sys, chosen_thinking, chosen_tools_mode = work_model, work_sys, work_thinking, work_tools_mode
            rec_res = rec_eng.recall(
                user_text=user_text, thread_id=thread_id, node_id=topic.node_id,
                domain_scope=topic.domain_scope, execution_tier="work",
                unanchored=topic.unanchored, lineage_ids=self._lineage_ancestors(topic.node_id),
                recall_concepts=concepts, attached_note_ids=combined_notes,
            )
        return rec_res.prompt_block, effective_tier, chosen_model, chosen_sys, chosen_thinking, chosen_tools_mode
