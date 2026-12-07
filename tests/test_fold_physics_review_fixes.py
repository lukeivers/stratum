"""Regression tests for code-review & Polaris benchmark physics fixes (#1-#5).

Strictly $0.00 live LLM API spend: all tests run offline against local fakes and tmp_path state.
"""
from __future__ import annotations

import copy
import http.server
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from stratum.budget import TokenUsage, _lookup_model_pricing, calculate_cost_usd
from stratum.contracts import StackNode
from stratum.engine import LLMCallResponse, make_model_output_step
from stratum.fold_physics import (
    ProgressCircuitBreaker,
    estimate_distill_cost_usd,
    estimate_expected_remaining_calls,
    evaluate_boundary_breakeven,
    get_model_context_window,
    should_fold_for_physics,
)
from stratum.folding import AgentLoopRunner, DistillResult, PhaseFoldingController
from stratum.permanent_thread import (
    PermanentThreadEngine,
    _has_balanced_tool_calls,
    _select_safe_recent_tail,
    _slice_fast_prefix_steps,
)
from stratum.providers import AnthropicMessagesBackend, _anthropic_thinking_config
from stratum.tools import WorkspaceTools


def test_fix1_measured_provider_usage_drives_physics_and_inflation_guard(tmp_path: Path) -> None:
    # 1. Pre-hop-1 falls back to char/4; post-hop-1 measured usage drives should_fold_for_physics
    ctrl = PhaseFoldingController(model="gemini-4-neon", provider="gemini")
    ctrl.start("Inspect codebase")
    assert ctrl.last_input_tokens == 0
    assert ctrl.observed_cached_share() is None
    assert ctrl.measured_working_tokens() == 0

    ctrl.record_provider_usage(
        TokenUsage(total_input_tokens=850_000, total_cached_tokens=680_000, total_output_tokens=200)
    )
    assert ctrl.last_input_tokens == 850_000
    assert ctrl.last_cached_tokens == 680_000
    assert ctrl.observed_cached_share() == pytest.approx(0.80, abs=1e-6)
    # Even with tiny local step text, measured usage triggers 80% context-pressure fold!
    ctrl.record_tool_result("c1", "read_file", {"path": "a.py"}, "short text")
    assert ctrl.measured_working_tokens() >= 850_200
    assert ctrl._is_bloated() is True  # noqa: SLF001

    # 2. Inflation guard honors measured source_tokens + res.output_tokens when available
    def _small_distiller(_task: str, _reason: str, _transcript: str) -> DistillResult:
        return DistillResult(
            summary_text="## Verified Facts, Numbers & Dates\n- concise",
            model="gemini-3.5-flash-lite",
            input_tokens=10_000,
            output_tokens=500,
            cost_usd=0.004,
        )

    ctrl_guard = PhaseFoldingController(distiller=_small_distiller)
    ctrl_guard.start("Task")
    ctrl_guard.append_user_step("tiny")
    # If measured source is 400 tokens and distiller output is 500 tokens -> must abort as inflation!
    aborted = ctrl_guard.fold_now(reason="test_guard", source_tokens_override=400)
    assert aborted.aborted_inflation is True
    assert ctrl_guard.phase_folds == 0
    # If measured source is 10_000 tokens and distiller output is 500 tokens -> commits cleanly!
    committed = ctrl_guard.fold_now(reason="test_guard", source_tokens_override=10_000)
    assert committed.aborted_inflation is False
    assert ctrl_guard.phase_folds == 1
    assert ctrl_guard.last_input_tokens == 0

    # 3. StackNode round-trips measured provider usage & call counts cleanly
    node = StackNode(node_id="perf", title="Perf")
    node.record_provider_usage(
        last_input_tokens=45_000,
        last_cached_tokens=36_000,
        total_input_tokens=90_000,
        total_cached_tokens=72_000,
        model_calls=6,
        base_overhead_tokens=5_000,
    )
    reloaded = StackNode.from_dict(node.to_dict())
    assert reloaded.active_working_tokens() == 45_000
    assert reloaded.active_foldable_tokens() == 40_000
    assert reloaded.observed_cached_share() == pytest.approx(0.80, abs=1e-6)
    assert reloaded.observed_model_calls == 6
    reloaded.reset_measured_working_tokens()
    assert reloaded.last_input_tokens == 0
    assert reloaded.active_working_tokens() == reloaded.est_active_tokens()

    # 4. AgentLoopRunner wires resp.usage into controller automatically
    class _UsageBackend:
        def create_interaction(self, **kwargs: Any) -> LLMCallResponse:
            del kwargs
            return LLMCallResponse(
                steps=[make_model_output_step("Done.")],
                usage=TokenUsage(total_input_tokens=12_345, total_cached_tokens=9_876, total_output_tokens=55),
                wall_ms=3.0,
            )

    runner = AgentLoopRunner(backend=_UsageBackend(), tools=None, system_instruction="sys", model="gemini-4-neon")
    res = runner.run("Check")
    assert res.folding_stats["last_input_tokens"] == 12_345
    assert res.folding_stats["last_cached_tokens"] == 9_876
    assert res.folding_stats["observed_cached_share"] == pytest.approx(9_876 / 12_345, abs=1e-4)


def test_fix2_boundary_breakeven_expected_calls_dynamic_distill_tail_and_cached_share() -> None:
    # 1. Expected remaining calls estimated from observed calls-per-turn history
    assert estimate_expected_remaining_calls(observed_calls=18, completed_turns=3, remaining_turns=3) == 18.0
    assert estimate_expected_remaining_calls(observed_calls=0, completed_turns=0, remaining_turns=3) == 3.0

    # At 40K fold_tokens on gemini-4-neon, 3 calls is negative while 18 calls (6 calls/turn * 3 turns) breaks even
    low_calls = evaluate_boundary_breakeven(
        fold_tokens=40_000,
        est_summary_tokens=2_000,
        expected_calls=3,
        model="gemini-4-neon",
        distiller_model="gemini-3.5-flash-lite",
    )
    high_calls = evaluate_boundary_breakeven(
        fold_tokens=40_000,
        est_summary_tokens=2_000,
        expected_calls=18,
        model="gemini-4-neon",
        distiller_model="gemini-3.5-flash-lite",
    )
    assert low_calls.should_fold is False
    assert high_calls.should_fold is True
    assert high_calls.est_savings_usd > low_calls.est_savings_usd

    # 2. Dynamic distill cost scales with fold_tokens & actual distiller model pricing (not hardcoded $0.002)
    d_flash_small = estimate_distill_cost_usd(10_000, est_output_tokens=1_500, distiller_model="gemini-3.5-flash-lite")
    d_flash_large = estimate_distill_cost_usd(100_000, est_output_tokens=1_500, distiller_model="gemini-3.5-flash-lite")
    d_sonnet_large = estimate_distill_cost_usd(100_000, est_output_tokens=1_500, distiller_model="claude-sonnet-5-5")
    assert d_flash_large > d_flash_small
    assert d_sonnet_large > d_flash_large
    dec_cheap_dist = evaluate_boundary_breakeven(
        fold_tokens=80_000, est_summary_tokens=2_000, expected_calls=10, model="gemini-4-neon", distiller_model="gemini-3.5-flash-lite",
    )
    dec_expensive_dist = evaluate_boundary_breakeven(
        fold_tokens=80_000, est_summary_tokens=2_000, expected_calls=10, model="gemini-4-neon", distiller_model="claude-opus-5-5",
    )
    assert dec_expensive_dist.est_rewrite_cost_usd > dec_cheap_dist.est_rewrite_cost_usd
    assert dec_cheap_dist.should_fold is True and dec_expensive_dist.should_fold is False

    # 3. recent_tail_tokens increases rewrite cost, lowers savings, and blocks fold when no reduction remains
    no_tail = evaluate_boundary_breakeven(
        fold_tokens=30_000, est_summary_tokens=2_000, recent_tail_tokens=0, expected_calls=12, model="gemini-4-neon",
    )
    big_tail = evaluate_boundary_breakeven(
        fold_tokens=30_000, est_summary_tokens=2_000, recent_tail_tokens=10_000, expected_calls=12, model="gemini-4-neon",
    )
    assert big_tail.est_rewrite_cost_usd > no_tail.est_rewrite_cost_usd
    assert big_tail.est_savings_usd < no_tail.est_savings_usd
    too_big_tail = evaluate_boundary_breakeven(
        fold_tokens=12_000, est_summary_tokens=2_500, recent_tail_tokens=10_000, expected_calls=12, model="gemini-4-neon",
    )
    assert too_big_tail.should_fold is False and too_big_tail.reason == "no_token_reduction"

    # 4. observed_cached_share weights per-call savings (hot cache stays warm; cold cache folds sooner)
    hot_cache = evaluate_boundary_breakeven(
        fold_tokens=20_000, est_summary_tokens=2_000, expected_calls=3, observed_cached_share=0.98, model="gemini-4-neon",
    )
    cold_cache = evaluate_boundary_breakeven(
        fold_tokens=20_000, est_summary_tokens=2_000, expected_calls=3, observed_cached_share=0.10, model="gemini-4-neon",
    )
    assert hot_cache.should_fold is False
    assert cold_cache.should_fold is True
    assert cold_cache.est_savings_usd > hot_cache.est_savings_usd


def test_fix3_inter_turn_kv_warmth_rehome_scrub_and_safe_tail_slicing(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    secret_body = "\n".join(f"line {i}: SECRET_TOKEN_ALPHA_77 val={i}" for i in range(1, 220))
    (ws / "spec.txt").write_text(secret_body, encoding="utf-8")

    distill_calls: list[str] = []

    def _spy_distiller(_task: str, reason: str, _transcript: str) -> DistillResult:
        distill_calls.append(reason)
        return DistillResult(summary_text="## Verified Facts, Numbers & Dates\n- Summary", model="gemini-3.5-flash-lite", cost_usd=0.001)

    captured_calls: list[list[dict[str, Any]]] = []

    class _WarmPrefixBackend:
        provider_id = "gemini"

        def create_interaction(self, **kwargs: Any) -> LLMCallResponse:
            steps_in = copy.deepcopy(kwargs["input_steps"])
            captured_calls.append(steps_in)
            n = len(captured_calls)
            if n == 1:
                return LLMCallResponse(
                    steps=[
                        {"type": "thought", "signature": "sig_t1", "summary": [{"type": "text", "text": "Inspect SECRET_TOKEN_ALPHA_77"}]},
                        {"type": "function_call", "id": "fc_1", "name": "read_file", "arguments": {"path": "spec.txt", "start_line": 1, "end_line": 220}},
                    ],
                    usage=TokenUsage(total_input_tokens=6_200, total_cached_tokens=0, total_output_tokens=40),
                    wall_ms=5.0,
                )
            if n == 2:
                return LLMCallResponse(
                    steps=[make_model_output_step("Read spec.txt completely.")],
                    usage=TokenUsage(total_input_tokens=11_000, total_cached_tokens=6_200, total_output_tokens=30),
                    wall_ms=5.0,
                )
            return LLMCallResponse(
                steps=[make_model_output_step("Confirmed line 10 from warm prefix.")],
                usage=TokenUsage(total_input_tokens=11_300, total_cached_tokens=11_000, total_output_tokens=25),
                wall_ms=4.0,
            )

    # Physics-first mode (fold_tokens=None): must NOT fold or run heavy_tool_trace distiller on warm 11K context!
    eng = PermanentThreadEngine(tmp_path / "st", fold_tokens=None, distiller=_spy_distiller)
    tools = WorkspaceTools(ws, readonly=True)
    bk = _WarmPrefixBackend()

    r1 = eng.send_turn("[topic:polaris] Read spec.txt.", backend=bk, system_instruction="FROZEN_SYS", tools=tools)
    assert r1.folded_this_turn is False
    assert distill_calls == []

    r2 = eng.send_turn("[topic:polaris] What is on line 10?", backend=bk, system_instruction="FROZEN_SYS", tools=tools)
    assert r2.folded_this_turn is False
    assert distill_calls == []
    assert len(captured_calls) == 3

    # CRITICAL INVARIANT: Turn 2 Hop 1 prefix is BYTE-IDENTICAL to Turn 1's entire final hop + reply!
    t1_hop2 = captured_calls[1]
    t2_hop1 = captured_calls[2]
    assert t2_hop1[: len(t1_hop2)] == t1_hop2
    assert t2_hop1[len(t1_hop2)] == make_model_output_step("Read spec.txt completely.")
    assert "spec.txt" in eng.nodes["polaris"].read_ledger
    assert eng.nodes["polaris"].observed_model_calls == 3

    # Safe tail slicing & fast prefix slicing NEVER split function_call/function_result pairs
    warm_steps = eng.nodes["polaris"].steps
    assert _has_balanced_tool_calls(_select_safe_recent_tail(warm_steps, tail_cap=50_000)) is True
    assert _has_balanced_tool_calls(_slice_fast_prefix_steps(warm_steps, limit=3)) is True

    # rehome_turn moves a warm multi-hop turn atomically with pointer_move_only=True
    move_res = eng.rehome_turn(r1.turn_id, "archive_topic")
    assert move_res["moved"] is True and move_res["pointer_move_only"] is True
    assert _has_balanced_tool_calls(eng.nodes["archive_topic"].steps) is True
    assert any(st.get("type") == "function_result" for st in eng.nodes["archive_topic"].steps)

    # scrub_forgotten_spans(hard_redact=True) scrubs secrets inside raw function_result & thought summaries too!
    eng.scrub_forgotten_spans(scrub_terms=["SECRET_TOKEN_ALPHA_77"], hard_redact=True)
    dumped = json.dumps(eng.nodes["archive_topic"].steps)
    assert "SECRET_TOKEN_ALPHA_77" not in dumped
    assert all("signature" not in st for st in eng.nodes["archive_topic"].steps if st.get("type") == "thought")


def test_fix4_progress_circuit_breaker_full_hash_general_cycles_and_poll_tools() -> None:
    # 1. Full result_text hashing: outputs identical for first 1500 chars but differing at char 2000 must NOT collide
    shared_prefix = "H" * 1500
    b_hash = ProgressCircuitBreaker(max_identical_calls=3)
    for i in range(5):
        msg, halt = b_hash.record("read_file", {"path": "big.log"}, f"{shared_prefix} delta_{i}", is_error=False)
        assert msg is None and halt is False

    # 2. Generalized k=3 (A->B->C->A->B->C) and k=4 repeating cycles are caught
    b_cyc3 = ProgressCircuitBreaker()
    seq3 = [("grep", {"q": "a"}, "r1"), ("read_file", {"p": "b"}, "r2"), ("run_tests", {}, "r3")]
    for name, args, out in seq3:
        assert b_cyc3.record(name, args, out, is_error=False)[1] is False
    assert b_cyc3.record(*seq3[0], is_error=False)[1] is False
    assert b_cyc3.record(*seq3[1], is_error=False)[1] is False
    msg3, halt3 = b_cyc3.record(*seq3[2], is_error=False)
    assert halt3 is True and msg3 is not None and "repeating_cycle" in msg3

    b_cyc4 = ProgressCircuitBreaker()
    seq4 = [("t1", {}, "1"), ("t2", {}, "2"), ("t3", {}, "3"), ("t4", {}, "4")]
    for idx in range(7):
        n, a, o = seq4[idx % 4]
        assert b_cyc4.record(n, a, o, is_error=False)[1] is False
    msg4, halt4 = b_cyc4.record(*seq4[3], is_error=False)
    assert halt4 is True and msg4 is not None and "repeating_cycle" in msg4

    # 3. Poll tools (poll_tools set or is_poll=True) are NOT falsely halted at 3x, but ARE bounded at max_poll_identical_calls
    b_poll = ProgressCircuitBreaker(max_identical_calls=3, max_poll_identical_calls=6, poll_tools={"check_job"})
    for i in range(1, 6):
        msg_p, halt_p = b_poll.record("check_job", {"id": "j1"}, "status: running", is_error=False)
        assert halt_p is False
        if i >= 3:
            assert msg_p is not None and "poll_in_progress" in msg_p
    msg_limit, halt_limit = b_poll.record("check_job", {"id": "j1"}, "status: running", is_error=False)
    assert halt_limit is True and msg_limit is not None and "identical_loop" in msg_limit

    # is_poll=True works per-call too, while is_error=True still halts at max_identical_calls=3
    b_poll_flag = ProgressCircuitBreaker(max_identical_calls=3, max_poll_identical_calls=5)
    for _ in range(4):
        assert b_poll_flag.record("wait_deploy", {"id": "d1"}, "pending", is_error=False, is_poll=True)[1] is False
    assert b_poll_flag.record("wait_deploy", {"id": "d1"}, "pending", is_error=False, is_poll=True)[1] is True

    b_poll_err = ProgressCircuitBreaker(max_identical_calls=3, max_poll_identical_calls=8, poll_tools={"check_job"})
    assert b_poll_err.record("check_job", {"id": "j1"}, "500 error", is_error=True)[1] is False
    assert b_poll_err.record("check_job", {"id": "j1"}, "500 error", is_error=True)[1] is False
    assert b_poll_err.record("check_job", {"id": "j1"}, "500 error", is_error=True)[1] is True


def test_fix5_claude5_models_pricing_fallback_and_anthropic_thinking_level(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Claude 5.5 context windows (1M) + prefix matching + Claude 4.6 preserved (200K)
    assert get_model_context_window("claude-opus-5-5", "anthropic") == 1_000_000
    assert get_model_context_window("claude-sonnet-5-5", "anthropic") == 1_000_000
    assert get_model_context_window("claude-haiku-5-5", "anthropic") == 1_000_000
    assert get_model_context_window("claude-opus-5-5-20261001", "anthropic") == 1_000_000
    assert get_model_context_window("anthropic/claude-sonnet-5-5", "openrouter") == 1_000_000
    assert get_model_context_window("claude-sonnet-4-6", "anthropic") == 200_000

    # 2. Claude 5.5 pricing + unknown Claude tier fallback NEVER falls back to Gemini 4 Neon ($0.15 cached)
    p_opus5 = _lookup_model_pricing("claude-opus-5-5", provider="anthropic")
    p_sonnet5 = _lookup_model_pricing("claude-sonnet-5-5", provider="anthropic")
    p_haiku5 = _lookup_model_pricing("claude-haiku-5-5", provider="anthropic")
    assert p_opus5["input_uncached"] == 4.00 and p_opus5["input_cache_write"] == 5.00
    assert p_sonnet5["input_uncached"] == 2.00 and p_sonnet5["input_cache_write"] == 2.50
    assert p_haiku5["input_uncached"] == 0.10 and p_haiku5["input_cache_write"] == 0.125
    assert _lookup_model_pricing("claude-opus-5-5-20261001", provider="anthropic") == p_opus5
    # Unknown future Claude models stay in Claude tiers with explicit cache_write pricing!
    p_unknown_opus = _lookup_model_pricing("claude-opus-6-0", provider="anthropic")
    p_unknown_sonnet = _lookup_model_pricing("claude-next-gen", provider="anthropic")
    assert p_unknown_opus == p_opus5 and "input_cache_write" in p_unknown_opus
    assert p_unknown_sonnet == p_sonnet5 and p_unknown_sonnet["input_cached"] != 0.15
    cost = calculate_cost_usd(
        TokenUsage(total_input_tokens=1_000_000, total_cached_tokens=500_000, cache_creation_tokens=100_000, total_output_tokens=100_000),
        model="claude-opus-5-5",
        provider="anthropic",
    )
    # 400k*$4 ($1.60) + 500k*$0.20 ($0.10) + 100k*$5.00 ($0.50) + 100k*$20 ($2.00) = $4.20
    assert cost == pytest.approx(4.20, rel=1e-6)

    # 3. Anthropic thinking_level mapping + strict max_tokens > budget_tokens guard
    cfg_min, max_min = _anthropic_thinking_config("minimal", default_max_tokens=8192)
    assert cfg_min is None and max_min == 8192

    cfg_low, max_low = _anthropic_thinking_config("low", default_max_tokens=8192)
    assert cfg_low == {"type": "enabled", "budget_tokens": 2048} and max_low > 2048

    cfg_med, max_med = _anthropic_thinking_config("medium", default_max_tokens=8192)
    assert cfg_med == {"type": "enabled", "budget_tokens": 4096} and max_med > 4096

    cfg_hi, max_hi = _anthropic_thinking_config("high", default_max_tokens=8192)
    assert cfg_hi == {"type": "enabled", "budget_tokens": 16384} and max_hi > 16384

    # Budget-clamped max_output_tokens=3000 with high thinking shrinks budget_tokens strictly below max_tokens
    cfg_clamp, max_clamp = _anthropic_thinking_config("high", default_max_tokens=8192, max_output_tokens=3000)
    assert max_clamp == 3000 and cfg_clamp is not None and 1024 <= cfg_clamp["budget_tokens"] < max_clamp

    # Too-tight max_output_tokens=1200 disables thinking cleanly rather than violating budget_tokens >= 1024
    cfg_tight, max_tight = _anthropic_thinking_config("high", default_max_tokens=8192, max_output_tokens=1200)
    assert cfg_tight is None and max_tight == 1200

    # 4. Wire-level check on AnthropicMessagesBackend payload via local loopback server
    seen_bodies: list[dict[str, Any]] = []

    class _CaptureAnthropic(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length") or 0)
            seen_bodies.append(json.loads(self.rfile.read(n).decode("utf-8")))
            out = json.dumps({"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 10, "output_tokens": 5}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CaptureAnthropic)
    h, p = srv.server_address[:2]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setattr("stratum.provider_anthropic.validate_provider_base_url", lambda pid, url, resolve_dns=False: url.rstrip("/"))
        anth = AnthropicMessagesBackend("sk-ant-test-key-1234", base_url=f"http://{h}:{p}")
        anth.create_interaction(
            model="claude-opus-5-5",
            system_instruction="sys",
            tools=[],
            input_steps=[{"type": "user", "content": "think hard"}],
            thinking_level="high",
            stream=False,
        )
        anth.create_interaction(
            model="claude-haiku-5-5",
            system_instruction="sys",
            tools=[],
            input_steps=[{"type": "user", "content": "quick"}],
            thinking_level="minimal",
            stream=False,
        )
        assert seen_bodies[0]["thinking"] == {"type": "enabled", "budget_tokens": 16384}
        assert seen_bodies[0]["max_tokens"] > seen_bodies[0]["thinking"]["budget_tokens"]
        assert "thinking" not in seen_bodies[1]
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)


def test_fix6_circuit_breaker_repairs_orphaned_parallel_calls(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("alpha", encoding="utf-8")
    (ws / "b.txt").write_text("beta", encoding="utf-8")

    call_idx = 0

    class _ParallelLoopBackend:
        def create_interaction(self, **kwargs: Any) -> LLMCallResponse:
            nonlocal call_idx
            del kwargs
            call_idx += 1
            if call_idx <= 2:
                return LLMCallResponse(
                    steps=[
                        {"type": "function_call", "id": f"fc_a_{call_idx}", "name": "read_file", "arguments": {"path": "a.txt"}},
                    ],
                    usage=TokenUsage(total_input_tokens=500, total_output_tokens=20),
                    wall_ms=2.0,
                )
            # Hop 3 emits two parallel calls: fc_a_3 trips max_identical_calls=3 before fc_b_3 runs.
            return LLMCallResponse(
                steps=[
                    {"type": "function_call", "id": "fc_a_3", "name": "read_file", "arguments": {"path": "a.txt"}},
                    {"type": "function_call", "id": "fc_b_3", "name": "read_file", "arguments": {"path": "b.txt"}},
                ],
                usage=TokenUsage(total_input_tokens=700, total_output_tokens=20),
                wall_ms=2.0,
            )

    tools = WorkspaceTools(ws, readonly=True)
    runner = AgentLoopRunner(
        backend=_ParallelLoopBackend(),
        tools=tools,
        system_instruction="sys",
        model="gemini-4-neon",
    )
    res = runner.run("Read files")
    assert res.halt_reason == "circuit_breaker"
    assert res.tool_calls == 3  # fc_a_1, fc_a_2, fc_a_3 ran; fc_b_3 was skipped on halt

    steps = runner.controller.phase_steps
    assert _has_balanced_tool_calls(steps) is True
    repaired = [st for st in steps if st.get("type") == "function_result" and st.get("call_id") == "fc_b_3"]
    assert len(repaired) == 1
    assert "circuit_breaker" in json.dumps(repaired[0])


def test_fix7_boundary_breakeven_no_call1_double_count() -> None:
    # Cold cache on Gemini (rate_write == rate_uncached): rewrite_delta is 0, so rewrite_cost equals distill cost only.
    distill_cost = 0.003
    cold_gemini = evaluate_boundary_breakeven(
        fold_tokens=40_000,
        est_summary_tokens=2_000,
        expected_calls=1,
        observed_cached_share=0.0,
        model="gemini-4-neon",
        provider="gemini",
        distill_cost_usd=distill_cost,
    )
    assert cold_gemini.est_rewrite_cost_usd == pytest.approx(distill_cost, abs=1e-6)
    assert cold_gemini.should_fold is True

    # Warm cache on Gemini (observed_cached_share=1.0): rewrite_delta = rate_write - rate_cached.
    p_gem = _lookup_model_pricing("gemini-4-neon", provider="gemini")
    rate_write_g = float(p_gem.get("input_cache_write", p_gem["input_uncached"])) / 1_000_000.0
    rate_cached_g = float(p_gem["input_cached"]) / 1_000_000.0
    warm_gemini = evaluate_boundary_breakeven(
        fold_tokens=40_000,
        est_summary_tokens=2_000,
        expected_calls=10,
        observed_cached_share=1.0,
        model="gemini-4-neon",
        provider="gemini",
        distill_cost_usd=distill_cost,
    )
    expected_warm_rewrite = 2_000 * (rate_write_g - rate_cached_g) + distill_cost
    assert warm_gemini.est_rewrite_cost_usd == pytest.approx(expected_warm_rewrite, abs=1e-6)

    # Cold cache on Anthropic (rate_write > rate_uncached): charges only the 1.25x-1.0x write premium, not full 1.25x.
    p_ant = _lookup_model_pricing("claude-sonnet-5-5", provider="anthropic")
    rate_write_a = float(p_ant["input_cache_write"]) / 1_000_000.0
    rate_uncached_a = float(p_ant["input_uncached"]) / 1_000_000.0
    cold_ant = evaluate_boundary_breakeven(
        fold_tokens=40_000,
        est_summary_tokens=2_000,
        expected_calls=10,
        observed_cached_share=0.0,
        model="claude-sonnet-5-5",
        provider="anthropic",
        distill_cost_usd=distill_cost,
    )
    expected_cold_ant_rewrite = 2_000 * (rate_write_a - rate_uncached_a) + distill_cost
    assert cold_ant.est_rewrite_cost_usd == pytest.approx(expected_cold_ant_rewrite, abs=1e-6)


def test_fix8_poll_tools_alternating_cycle_budget_and_error_halt() -> None:
    # 1. Alternating healthy poll calls A <-> B must not halt at 2 cycles (4 calls); bounded by max_poll_identical_calls.
    b_alt = ProgressCircuitBreaker(max_identical_calls=3, max_poll_identical_calls=8, poll_tools={"check_job"})
    for idx in range(7):
        job_id = "job_a" if idx % 2 == 0 else "job_b"
        _msg, halt = b_alt.record("check_job", {"id": job_id}, "status: running", is_error=False)
        assert halt is False, f"unexpected early halt on alternating poll call {idx + 1}"
    msg_halt, halt_final = b_alt.record("check_job", {"id": "job_b"}, "status: running", is_error=False)
    assert halt_final is True and msg_halt is not None and "ping_pong_loop" in msg_halt

    # 2. 3-step alternating healthy poll cycle (a -> b -> c) respects ceil(9 / 3) = 3 cycles (9 calls).
    b_alt3 = ProgressCircuitBreaker(max_identical_calls=3, max_poll_identical_calls=9, poll_tools={"check_job"})
    for idx in range(8):
        job_id = ("a", "b", "c")[idx % 3]
        assert b_alt3.record("check_job", {"id": job_id}, "running", is_error=False)[1] is False
    msg3, halt3 = b_alt3.record("check_job", {"id": "c"}, "running", is_error=False)
    assert halt3 is True and msg3 is not None and "repeating_cycle" in msg3

    # 3. Erroring alternating poll calls still halt immediately at 2 cycles (4 calls).
    b_alt_err = ProgressCircuitBreaker(max_identical_calls=3, max_poll_identical_calls=10, poll_tools={"check_job"})
    for idx in range(3):
        job_id = "job_a" if idx % 2 == 0 else "job_b"
        assert b_alt_err.record("check_job", {"id": job_id}, "500 error", is_error=True)[1] is False
    msg_err, halt_err = b_alt_err.record("check_job", {"id": "job_b"}, "500 error", is_error=True)
    assert halt_err is True and msg_err is not None and "ping_pong_loop" in msg_err

    # 4. Mixed poll + non-poll alternating cycle still halts at 2 cycles (4 calls).
    b_mixed = ProgressCircuitBreaker(max_identical_calls=3, max_poll_identical_calls=10, poll_tools={"check_job"})
    seq = [("check_job", {"id": "a"}, "running"), ("read_file", {"path": "x"}, "same")]
    for idx in range(3):
        n, a, o = seq[idx % 2]
        assert b_mixed.record(n, a, o, is_error=False)[1] is False
    assert b_mixed.record(*seq[1], is_error=False)[1] is True

    # 5. record_unfold_recovery clears fingerprints and poll flags atomically (no slice desync on subsequent polls).
    b_rec = ProgressCircuitBreaker(max_identical_calls=3, max_poll_identical_calls=8, poll_tools={"check_job"})
    for _ in range(2):
        assert b_rec.record("read_file", {"path": "x"}, "same", is_error=False)[1] is False
    assert b_rec.record("read_file", {"path": "x"}, "same", is_error=False)[1] is True
    b_rec.record_unfold_recovery(fold_epoch=1)
    for idx in range(7):
        job_id = "job_a" if idx % 2 == 0 else "job_b"
        assert b_rec.record("check_job", {"id": job_id}, "status: running", is_error=False)[1] is False
    msg_rec, halt_rec = b_rec.record("check_job", {"id": "job_b"}, "status: running", is_error=False)
    assert halt_rec is True and msg_rec is not None and "ping_pong_loop" in msg_rec


def test_fix9_balanced_tool_calls_enforces_adjacency_and_unique_ids() -> None:
    def _fc(cid: str) -> dict[str, Any]:
        return {"type": "function_call", "id": cid, "name": "read_file", "arguments": {}}

    def _fr(cid: str) -> dict[str, Any]:
        return {"type": "function_result", "call_id": cid, "name": "read_file", "result": "ok"}

    u = {"type": "user_input", "content": [{"type": "text", "text": "hi"}]}
    m = make_model_output_step("done")
    th = {"type": "thought", "summary": [{"type": "text", "text": "thinking"}]}

    # Valid sequential & parallel batches (including thoughts emitted before or alongside calls in the model turn)
    assert _has_balanced_tool_calls([u, th, _fc("c1"), _fc("c2"), _fr("c2"), _fr("c1"), m]) is True
    assert _has_balanced_tool_calls([u, _fc("c1"), th, _fr("c1"), m]) is True
    assert _has_balanced_tool_calls([u, _fc("c1"), _fr("c1"), _fc("c2"), _fr("c2"), m]) is True

    # Invalid: empty ID or duplicate call ID
    assert _has_balanced_tool_calls([_fc(""), _fr("")]) is False
    assert _has_balanced_tool_calls([_fc("c1"), _fr("c1"), _fc("c1"), _fr("c1")]) is False
    assert _has_balanced_tool_calls([_fc("c1"), _fc("c1"), _fr("c1"), _fr("c1")]) is False

    # Invalid: non-adjacent user_input / model_output / thought / new call interleaved while calls pending
    assert _has_balanced_tool_calls([_fc("c1"), u, _fr("c1")]) is False
    assert _has_balanced_tool_calls([_fc("c1"), m, _fr("c1")]) is False
    assert _has_balanced_tool_calls([_fc("c1"), _fc("c2"), _fr("c1"), _fc("c3"), _fr("c2"), _fr("c3")]) is False
    assert _has_balanced_tool_calls([_fc("c1"), _fc("c2"), _fr("c1"), th, _fr("c2")]) is False
    assert _has_balanced_tool_calls([_fr("stray")]) is False
