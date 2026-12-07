"""Unified AgentLoopRunner with phase folding, steering, skill gates, and enriched SSE tool cards."""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from stratum.contracts import CancellationToken, HopTiming, SteerQueue, ToolTiming
from stratum.engine import (
    DEFAULT_MODEL,
    DEFAULT_THINKING_LEVEL,
    BudgetExceededError,
    EventCallback,
    InteractionsBackend,
    TokenUsage,
    calculate_cost_usd,
    call_backend_interaction,
    emit_event,
    estimate_tokens,
    extract_text_from_content,
)
from stratum.fold_physics import (
    ProgressCircuitBreaker,
    format_runtime_meter,
    get_model_context_window,
)
from stratum.phase_folding import (
    DISTILLER_SYSTEM_PROMPT,
    DistillerFn,
    DistillResult,
    PhaseFoldingController,
    make_flash_lite_distiller,
)
from stratum.skills import SkillGateResult, SkillPack, execute_skill_gate
from stratum.tools import WorkspaceTools, schemas_for_mode
from stratum.transcript_repair import is_safety_rejection

@dataclass
class AgentRunResult:
    final_text: str
    steps: int
    tool_calls: int
    repeated_reads: int
    halt_reason: str
    total_input_tokens: int
    peak_input_tokens: int
    total_cached_tokens: int
    total_output_tokens: int
    total_thought_tokens: int
    primary_cost_usd: float
    distill_cost_usd: float
    total_cost_usd: float
    wall_ms: float
    folding_stats: dict[str, Any] = field(default_factory=dict)
    gate_results: list[SkillGateResult] = field(default_factory=list)
    had_gate_repair: bool = False
    trace_entries: list[dict[str, Any]] = field(default_factory=list)
    last_usage: TokenUsage = field(default_factory=TokenUsage)
    last_ttft_ms: float | None = None
    last_response_steps: list[dict[str, Any]] = field(default_factory=list)
    hop_timings: list[HopTiming] = field(default_factory=list)
    tool_timings: list[ToolTiming] = field(default_factory=list)
    phase_steps: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    contact_map: dict[str, Any] = field(default_factory=dict)
    verified_units: list[dict[str, Any]] = field(default_factory=list)
    fold_archives: list[dict[str, Any]] = field(default_factory=list)


class AgentLoopRunner:
    """Unified tool-calling loop with SteerQueue, ProgressCircuitBreaker, Folding, and Skill Gate repair."""

    def __init__(
        self,
        *,
        backend: InteractionsBackend,
        tools: WorkspaceTools | None,
        system_instruction: str,
        model: str = DEFAULT_MODEL,
        thinking_level: str = DEFAULT_THINKING_LEVEL,
        tools_mode: str | None = None,
        stream: bool = False,
        max_steps: int = 20,
        controller: PhaseFoldingController | None = None,
        steer_queue: SteerQueue | None = None,
        cancel_token: CancellationToken | None = None,
        active_skills: list[SkillPack] | None = None,
        on_event: EventCallback | None = None,
        emit_done: bool = True,
        disable_web_search: bool = False,
        restrict_tool_schemas: bool = False,
    ) -> None:
        self.backend = backend
        self.tools = tools
        self.system_instruction = system_instruction
        self.model = model
        self.thinking_level = thinking_level
        if tools_mode is not None:
            self.tools_mode = tools_mode
        elif tools is None:
            self.tools_mode = "none"
        else:
            self.tools_mode = "readonly" if tools.readonly else "full"
        self.stream = stream
        self.max_steps = max_steps
        prov_id = str(getattr(backend, "provider_id", "gemini") or "gemini")
        if controller is None:
            self.controller = PhaseFoldingController(model=model, provider=prov_id, on_event=on_event)
        else:
            self.controller = controller
            self.controller.model = model or self.controller.model
            self.controller.provider = prov_id or self.controller.provider
        self.steer_queue = steer_queue or SteerQueue(cancel_token=cancel_token)
        self.cancel_token = self.steer_queue.cancel_token
        self.active_skills = list(active_skills or [])
        self.on_event = on_event
        self.emit_done = emit_done
        self.disable_web_search = bool(
            disable_web_search or (tools is not None and getattr(tools, "disable_web_search", False))
        )
        self.restrict_tool_schemas = bool(restrict_tool_schemas)

    def _drain_steering_at_seam(self, cb: EventCallback | None) -> bool:
        """Check pause/cancel and inject queued steering guidance. Returns False if aborted."""
        if not self.steer_queue.wait_if_paused():
            emit_event(cb, "run_cancelled", preserve_partial=self.cancel_token.preserve_partial)
            return False
        for msg in self.steer_queue.drain_guidance():
            self.controller.append_user_step(f"[Mid-Stream User Steering]: {msg.text}")
            emit_event(cb, "steer_applied", steer_id=msg.steer_id, text=msg.text)
        return True

    @staticmethod
    def _extract_tool_target(name: str, args: dict[str, Any]) -> str:
        if name in ("read_file", "write_file", "edit_file", "list_files"):
            return str(args.get("path") or ".").strip()[:160]
        if name == "grep":
            pat = str(args.get("pattern") or "").strip()[:80]
            pth = str(args.get("path") or ".").strip()[:60]
            return f"/{pat}/ in {pth}" if pat else pth
        if name == "run_command":
            return str(args.get("command") or "").strip()[:160]
        if name == "run_tests":
            raw_p = args.get("paths")
            return ", ".join(str(x) for x in raw_p)[:120] if isinstance(raw_p, list) and raw_p else "tests"
        if name in ("web_search", "memory_search"):
            return str(args.get("query") or "").strip()[:120]
        if name == "read_artifact_range":
            return str(args.get("note_id") or "").strip()[:80]
        if name == "inspect_folded_trace":
            return str(args.get("query") or args.get("path") or "").strip()[:120]
        return ""

    def _format_hop_meter(
        self,
        *,
        step_num: int,
        t0: float,
        totals: dict[str, Any],
        extra_out_text: str,
    ) -> str:
        ctx_tok = self.controller.measured_working_tokens() + estimate_tokens(extra_out_text)
        win_tok = get_model_context_window(self.model, self.controller.provider)
        last_u: TokenUsage = totals["last_usage"]
        cache_pct = (
            (last_u.total_cached_tokens / float(last_u.total_input_tokens)) * 100.0
            if last_u.total_input_tokens > 0
            else 0.0
        )
        spent_usd = float(totals["cost"]) + float(self.controller.distill_cost_usd)
        cap_usd: float | None = None
        util_fn = getattr(self.backend, "budget_utilization", None)
        if callable(util_fn):
            _ratio, b_spent, b_cap = util_fn()
            if b_cap > 0.0:
                spent_usd = float(b_spent)
                cap_usd = float(b_cap)
        return format_runtime_meter(
            turn=step_num,
            ctx_tokens=ctx_tok,
            window_tokens=win_tok,
            cache_hit_pct=cache_pct,
            spent_usd=spent_usd,
            cap_usd=cap_usd,
            elapsed_s=time.monotonic() - t0,
        )

    def _execute_tool_calls(
        self,
        fn_calls: list[dict[str, Any]],
        breaker: ProgressCircuitBreaker,
        cb: EventCallback | None,
        tool_timings: list[ToolTiming],
        *,
        step_num: int,
        t0: float,
        totals: dict[str, Any],
    ) -> tuple[int, str | None]:
        executed = 0
        last_idx = len(fn_calls) - 1
        for idx, fc in enumerate(fn_calls):
            if not self._drain_steering_at_seam(cb):
                return executed, "cancelled_by_user"
            cid = str(fc["id"])
            name = str(fc["name"])
            args = dict(fc.get("arguments") or {})
            target = self._extract_tool_target(name, args)
            emit_event(cb, "tool_call", call_id=cid, name=name, arguments=args, target=target)
            t_tool0 = time.monotonic()
            if self.tools is None:
                out_text, is_err = "ERROR: tools disabled for this run.", True
            else:
                out_text, is_err = self.tools.execute(name, args)
                if int(self.tools.taint_level) > int(self.controller.taint_level):
                    self.controller.taint_level = self.tools.taint_level
            elapsed_ms = round((time.monotonic() - t_tool0) * 1000.0, 2)
            tool_timings.append(ToolTiming(name=name, elapsed_ms=elapsed_ms, is_error=is_err))
            hint, should_halt = breaker.record(name, args, out_text, is_error=is_err)
            if hint:
                out_text = f"{out_text}\n\n{hint}"
            preview_txt = out_text[:280].replace("\u2014", " - ")
            written_file = ""
            file_sha256 = ""
            if not is_err and name in ("write_file", "edit_file"):
                raw_wf = str(args.get("path") or "").strip().replace("\\", "/")
                while raw_wf.startswith("./"):
                    raw_wf = raw_wf[2:]
                if raw_wf and not raw_wf.startswith("/") and ".." not in Path(raw_wf).parts:
                    written_file = raw_wf
                    if self.tools is not None and written_file in self.tools.read_ledger:
                        file_sha256 = str(self.tools.read_ledger[written_file].get("sha256") or "")
            emit_event(
                cb,
                "tool_result",
                call_id=cid,
                name=name,
                target=target,
                is_error=is_err,
                elapsed_ms=elapsed_ms,
                preview=preview_txt,
                result_preview=preview_txt,
                written_file=written_file,
            )
            recorded_text = out_text
            if idx == last_idx or should_halt:
                meter = self._format_hop_meter(step_num=step_num, t0=t0, totals=totals, extra_out_text=out_text)
                recorded_text = f"{out_text}\n\n{meter}"
            self.controller.record_tool_result(cid, name, args, recorded_text, is_error=is_err, file_sha256=file_sha256)
            executed += 1
            if should_halt:
                fold_epoch = self.controller.effective_fold_count()
                if self.controller.has_archived_folds() and breaker.can_attempt_unfold_recovery(fold_epoch):
                    unfolded = self.controller.try_targeted_unfold(
                        trigger=breaker.last_stall_kind or "circuit_breaker",
                        tool_name=name,
                        tool_args=args,
                        result_text=out_text,
                        append_to_steps=False,
                    )
                    if unfolded is not None:
                        if executed < len(fn_calls):
                            self.controller.repair_orphaned_calls(reason="pivoted_for_trace_recovery")
                        self.controller.append_user_step(unfolded.formatted_text)
                        breaker.record_unfold_recovery(fold_epoch)
                        if self.tools is not None and int(unfolded.max_taint) > int(self.tools.taint_level):
                            self.tools.escalate_taint(unfolded.max_taint, "targeted_unfold")
                        return executed, None
                return executed, "circuit_breaker"
        return executed, None

    def _run_skill_gates(self, draft_text: str) -> list[SkillGateResult]:
        if not self.active_skills:
            return []
        ws_root = self.tools.root if self.tools is not None else Path.cwd()
        modified = sorted(self.tools.edited_files) if self.tools is not None else list(self.controller.files_modified)
        cmd_runner = (lambda c: self.tools.run_command(c)) if (self.tools is not None and not self.tools.readonly) else None
        results: list[SkillGateResult] = []
        for skill in self.active_skills:
            kind = str(skill.mechanical_gate.get("kind") or "")
            if kind == "review_stack":
                continue
            results.append(
                execute_skill_gate(
                    skill,
                    workspace_root=ws_root,
                    draft_text=draft_text,
                    modified_files=modified,
                    command_runner=cmd_runner,
                )
            )
        return results

    def _queue_gate_repair(self, blocking_fails: list[SkillGateResult], gate_results: list[SkillGateResult], cb: EventCallback | None) -> None:
        viol_lines = [
            f"- [{g.skill_slug}/{v.rule}] {v.location}: {v.message}"
            for g in blocking_fails
            for v in g.violations
        ]
        self.controller.append_user_step(
            "MECHANICAL_GATE_FAILED: Fix the exact violations below and provide the corrected response:\n"
            + "\n".join(viol_lines[:20])
        )
        emit_event(cb, "gate", passed=False, repairing=True, results=[g.to_dict() for g in gate_results])

    def _finalize_run_result(
        self,
        *,
        t0: float,
        final_text: str,
        step_num: int,
        tool_calls: int,
        halt_reason: str,
        totals: dict[str, Any],
        gate_results: list[SkillGateResult],
        had_gate_repair: bool,
        hop_timings: list[HopTiming],
        tool_timings: list[ToolTiming],
        cb: EventCallback | None,
        truncated: bool = False,
    ) -> AgentRunResult:
        fstats = self.controller.stats()
        d_cost = float(fstats["distill_cost_usd"])
        wall_ms = round((time.monotonic() - t0) * 1000.0, 2)
        result = AgentRunResult(
            final_text=final_text,
            steps=step_num,
            tool_calls=tool_calls,
            repeated_reads=self.tools.repeated_reads if self.tools is not None else 0,
            halt_reason=halt_reason,
            total_input_tokens=totals["in"] + int(fstats["distill_input_tokens"]),
            peak_input_tokens=totals["peak"],
            total_cached_tokens=totals["cached"],
            total_output_tokens=totals["out"] + self.controller.distill_output_tokens,
            total_thought_tokens=totals["thought"] + self.controller.distill_thought_tokens,
            primary_cost_usd=round(totals["cost"], 6),
            distill_cost_usd=round(d_cost, 6),
            total_cost_usd=round(totals["cost"] + d_cost, 6),
            wall_ms=wall_ms,
            folding_stats=fstats,
            gate_results=gate_results,
            had_gate_repair=had_gate_repair,
            trace_entries=list(self.controller.trace_entries),
            last_usage=totals["last_usage"],
            last_ttft_ms=totals["last_ttft"],
            last_response_steps=totals["last_steps"],
            hop_timings=hop_timings,
            tool_timings=tool_timings,
            phase_steps=copy.deepcopy(self.controller.phase_steps),
            truncated=bool(truncated),
            contact_map=self.controller.contact_map.to_dict(),
            verified_units=self.controller.verified_ledger.to_list(),
            fold_archives=[a.to_dict() for a in self.controller.fold_archives],
        )
        if self.emit_done:
            emit_event(
                cb,
                "done",
                halt_reason=halt_reason,
                truncated=bool(truncated),
                steps=step_num,
                total_cost_usd=result.total_cost_usd,
                wall_ms=wall_ms,
            )
        return result

    def _record_hop_metrics(
        self,
        *,
        step_num: int,
        resp: Any,
        t_hop0: float,
        totals: dict[str, Any],
        hop_timings: list[HopTiming],
        cb: EventCallback | None,
    ) -> None:
        hop_llm_ms = round(resp.wall_ms if resp.wall_ms > 0 else (time.monotonic() - t_hop0) * 1000.0, 2)
        step_cost = calculate_cost_usd(resp.usage, model=self.model)
        hop_timings.append(
            HopTiming(
                hop=step_num, model=self.model, ttft_ms=resp.ttft_ms, llm_ms=hop_llm_ms,
                input_tokens=resp.usage.total_input_tokens, cached_tokens=resp.usage.total_cached_tokens,
                thought_tokens=resp.usage.total_thought_tokens, output_tokens=resp.usage.total_output_tokens,
                cost_usd=round(step_cost, 6),
            )
        )
        totals["last_usage"], totals["last_ttft"], totals["last_steps"] = resp.usage, resp.ttft_ms, list(resp.steps)
        totals["in"] += resp.usage.total_input_tokens
        totals["peak"] = max(totals["peak"], resp.usage.total_input_tokens)
        totals["cached"] += resp.usage.total_cached_tokens
        totals["out"] += resp.usage.total_output_tokens
        totals["thought"] += resp.usage.total_thought_tokens
        totals["cost"] += step_cost
        self.controller.record_provider_usage(resp.usage)
        if self.emit_done:
            emit_event(
                cb, "metrics", step=step_num, input_tokens=resp.usage.total_input_tokens,
                cached_tokens=resp.usage.total_cached_tokens, output_tokens=resp.usage.total_output_tokens,
                thought_tokens=resp.usage.total_thought_tokens, cost_usd=round(step_cost, 6),
                wall_ms=hop_llm_ms, ttft_ms=resp.ttft_ms,
            )

    def _maybe_nudge_budget_wrapup(self, already_nudged: bool, cb: EventCallback | None) -> bool:
        if already_nudged:
            return True
        util_fn = getattr(self.backend, "budget_utilization", None)
        if not callable(util_fn):
            return False
        ratio, spent_usd, cap_usd = util_fn()
        if ratio < 0.85 or cap_usd <= 0.0:
            return False
        pct = min(100, int(round(ratio * 100)))
        rem = max(0.0, cap_usd - spent_usd)
        msg = (
            f"[Budget notice: {pct}% of the USD cap has been used (${spent_usd:.2f} / ${cap_usd:.2f}, "
            f"${rem:.2f} remaining). Wrap up now, avoid starting new exploratory branches, and write your "
            "complete final deliverable on your next response.]"
        )
        self.controller.append_user_step(msg)
        emit_event(
            cb,
            "budget_warning",
            spent_usd=round(spent_usd, 6),
            cap_usd=round(cap_usd, 6),
            remaining_usd=round(rem, 6),
            pct=pct,
            message=msg,
        )
        return True

    def _install_trace_inspector(self) -> Any:
        if self.tools is None:
            return None
        prev = getattr(self.tools, "trace_inspector", None)

        def _inspect_with_taint(
            *,
            query: str,
            path: str = "",
            fold_id: int | None = None,
            mode: str = "slice",
            context_lines: int = 1,
        ) -> tuple[str, bool]:
            txt, err = self.controller.inspect_folded_trace_tool(
                query=query,
                path=path,
                fold_id=fold_id,
                mode=mode,
                context_lines=context_lines,
            )
            if self.tools is not None and int(self.controller.taint_level) > int(self.tools.taint_level):
                self.tools.escalate_taint(self.controller.taint_level, "inspect_folded_trace")
            return txt, err

        self.tools.trace_inspector = _inspect_with_taint
        return prev

    def _run_core(self, *, cb: EventCallback | None) -> AgentRunResult:
        t0 = time.monotonic()
        tool_schemas = schemas_for_mode(self.tools_mode, disable_web_search=self.disable_web_search)
        if self.restrict_tool_schemas and self.tools is not None and self.tools.allowed_tool_names is not None:
            tool_schemas = [s for s in tool_schemas if str(s.get("name") or "") in self.tools.allowed_tool_names]
        breaker = ProgressCircuitBreaker()
        totals: dict[str, Any] = {"in": 0, "peak": 0, "cached": 0, "out": 0, "thought": 0, "cost": 0.0, "last_usage": TokenUsage(), "last_ttft": None, "last_steps": []}
        hop_timings: list[HopTiming] = []
        tool_timings: list[ToolTiming] = []
        tool_calls = step_num = max_tokens_recoveries = 0
        final_text = last_partial_text = ""
        halt_reason = "max_steps"
        truncated = had_gate_repair = budget_wrapup_nudged = False
        gate_results: list[SkillGateResult] = []
        prev_inspector = self._install_trace_inspector()
        try:
            for step_num in range(1, self.max_steps + 1):
                if not self._drain_steering_at_seam(cb):
                    halt_reason = "cancelled_by_user"
                    self.controller.repair_orphaned_calls(reason="cancelled_by_user")
                    break
                req_steps = self.controller.build_request_input()
                if getattr(self.controller, "last_fold_aborted", False):
                    self.controller.last_fold_aborted = False
                    if breaker.record_fold_aborted()[1]:
                        halt_reason = "circuit_breaker"
                        break
                t_hop0 = time.monotonic()
                try:
                    resp = call_backend_interaction(
                        self.backend, model=self.model, system_instruction=self.system_instruction,
                        tools=tool_schemas, input_steps=req_steps, thinking_level=self.thinking_level,
                        stream=self.stream, on_event=cb,
                    )
                except BudgetExceededError:
                    if step_num == 1 and totals["cost"] <= 0.0:
                        raise
                    self.controller.repair_orphaned_calls(reason="budget_exceeded")
                    if not final_text and last_partial_text:
                        final_text = f"{last_partial_text}\n\n[Budget cap reached before final summary; partial work and spend metrics preserved.]"
                    truncated, halt_reason = True, "budget_exceeded"
                    break
                self._record_hop_metrics(step_num=step_num, resp=resp, t_hop0=t_hop0, totals=totals, hop_timings=hop_timings, cb=cb)
                if is_safety_rejection(resp.status):
                    halt_reason, final_text = "safety_rejected", "[Response blocked by provider safety filter; conversation history preserved cleanly.]"
                    break
                self.controller.record_model_response(resp.steps)
                hop_text = "\n".join(t for t in (extract_text_from_content(st.get("content")) for st in resp.steps if st.get("type") == "model_output") if t).strip()
                if hop_text:
                    last_partial_text = hop_text
                fn_calls = [st for st in resp.steps if st.get("type") == "function_call"]
                if not fn_calls:
                    final_text = hop_text
                    if str(resp.status or "").strip().lower() == "max_tokens":
                        if not final_text and max_tokens_recoveries < 2 and step_num < self.max_steps:
                            max_tokens_recoveries += 1
                            self.controller.append_user_step("[Continuation]: Your previous thinking step reached the decode token limit before emitting a tool call or visible answer. Continue from your thought state and emit your next tool call or concise answer now.")
                            budget_wrapup_nudged = self._maybe_nudge_budget_wrapup(budget_wrapup_nudged, cb)
                            continue
                        truncated, halt_reason = True, "max_tokens"
                        break
                    gate_results = self._run_skill_gates(final_text)
                    blocking_fails = [g for g in gate_results if g.blocking and not g.passed]
                    if blocking_fails and not had_gate_repair and step_num < self.max_steps:
                        had_gate_repair = True
                        self._queue_gate_repair(blocking_fails, gate_results, cb)
                        continue
                    halt_reason = "completed"
                    break
                ran, early_halt = self._execute_tool_calls(
                    fn_calls, breaker, cb, tool_timings, step_num=step_num, t0=t0, totals=totals,
                )
                tool_calls += ran
                if early_halt is not None:
                    halt_reason = early_halt
                    if early_halt in ("cancelled_by_user", "circuit_breaker"):
                        self.controller.repair_orphaned_calls(reason=early_halt)
                    break
                budget_wrapup_nudged = self._maybe_nudge_budget_wrapup(budget_wrapup_nudged, cb)
        finally:
            if self.tools is not None:
                self.tools.trace_inspector = prev_inspector
        return self._finalize_run_result(
            t0=t0, final_text=final_text, step_num=step_num, tool_calls=tool_calls,
            halt_reason=halt_reason, totals=totals, gate_results=gate_results,
            had_gate_repair=had_gate_repair, hop_timings=hop_timings,
            tool_timings=tool_timings, cb=cb, truncated=truncated,
        )

    def run(self, task_prompt: str, *, on_event: EventCallback | None = None) -> AgentRunResult:
        cb = on_event or self.on_event
        if cb is not None and self.controller.on_event is None:
            self.controller.on_event = cb
        self.controller.start(task_prompt)
        return self._run_core(cb=cb)

    def run_turn(
        self,
        base_prefix_steps: list[dict[str, Any]],
        turn_entry_step: dict[str, Any],
        *,
        task_prompt: str = "",
        prior_read_ledger: dict[str, dict[str, Any]] | None = None,
        prior_prefix_tokens: int = 0,
        prior_contact_map: dict[str, Any] | None = None,
        prior_verified_units: list[dict[str, Any]] | None = None,
        prior_fold_archives: list[dict[str, Any]] | None = None,
        prior_constraints: list[Any] | None = None,
        prior_fold_count: int = 0,
        prior_next_trace_seq: int = 0,
        external_trace_loader: Any = None,
        on_event: EventCallback | None = None,
    ) -> AgentRunResult:
        cb = on_event or self.on_event
        if cb is not None and self.controller.on_event is None:
            self.controller.on_event = cb
        self.controller.start_turn(
            base_prefix_steps,
            turn_entry_step,
            task_prompt=task_prompt,
            prior_read_ledger=prior_read_ledger,
            prior_prefix_tokens=prior_prefix_tokens,
            prior_contact_map=prior_contact_map,
            prior_verified_units=prior_verified_units,
            prior_fold_archives=prior_fold_archives,
            prior_constraints=prior_constraints,
            prior_fold_count=prior_fold_count,
            prior_next_trace_seq=prior_next_trace_seq,
            external_trace_loader=external_trace_loader,
        )
        return self._run_core(cb=cb)
