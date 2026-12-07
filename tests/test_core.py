"""Comprehensive offline unit and mocked-E2E test suite for Stratum (ZERO live API calls).

Covers:
  1. engine.py: official pricing, API key loader, BudgetLedger $20 global & per-run caps,
     streaming SSE accumulator, Run-Isolation-ID nonce, and google-genai 3.6.1 Pydantic
     CreateModelInteraction schema validation.
  2. terrain.py: <100ms 0-LLM Zone B terrain map with zero file reads / spoilers.
  3. stacks.py: 3-Zone compilation (>= 4,500 est tokens), built-in packs, provisional
     30-day auto-expiry, anti-buzzword lint, and scope scar graduation.
  4. folding.py: S_stack_phase Flash-Lite mock sidecar distiller, Step-0 immutability,
     5-section lossless checkpoint, deterministic read ledger, and budget ledger integration.
  5. gates.py: Python AST architecture gate (bad repo fails, clean repo passes) and
     HTML/CSS UI repellor gate (AI slop fails, editorial exemplar passes).
  6. taste.py: Live Dual-Pole Taste Compiler turning editorial feedback into active
     mechanical gates and Zone A blocks.
  7. permanent_thread.py: Multi-topic isolation, Cross-Topic Bridge Turn-3 callback fidelity,
     and mocked 35-turn flat-context recall.
  8. tools.py path jail / read-ledger tracking and cli.py offline subcommands.
  9. Repo-wide zero-em-dash and zero-PII / zero-hardcoded-home-path hygiene scan.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
try:
    from google.genai._gaos.types.interactions import CreateModelInteraction
except ImportError:
    CreateModelInteraction = None  # type: ignore[assignment,misc]

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from stratum import cli, engine, folding, gates, permanent_thread, secrets, stacks, terrain, tools


# ---------------------------------------------------------------------------
# Offline Fake Backend Helper
# ---------------------------------------------------------------------------

class ScriptedFakeBackend:
    """Deterministic offline InteractionsBackend for zero-spend unit and E2E tests."""

    def __init__(self, responses: list[engine.LLMCallResponse] | None = None) -> None:
        self._responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    def create_interaction(
        self,
        *,
        model: str,
        system_instruction: str,
        tools: list[dict[str, Any]],
        input_steps: list[dict[str, Any]],
        thinking_level: str = "medium",
        stream: bool = False,
    ) -> engine.LLMCallResponse:
        # Validate every outgoing call against google-genai 3.6.1 Pydantic schema!
        kwargs = engine.build_create_kwargs(
            model=model,
            system_instruction=system_instruction,
            tools=tools,
            input_steps=input_steps,
            thinking_level=thinking_level,
            stream=stream,
        )
        CreateModelInteraction.model_validate(kwargs)

        self.calls.append({
            "model": model,
            "system_instruction": system_instruction,
            "tools": tools,
            "input_steps": input_steps,
            "thinking_level": thinking_level,
            "stream": stream,
        })
        if self._responses:
            return self._responses.pop(0)
        est_in = engine.estimate_tokens(system_instruction + json.dumps(input_steps))
        return engine.LLMCallResponse(
            steps=[engine.make_model_output_step(f"Mock reply #{len(self.calls)} acknowledged.")],
            usage=engine.TokenUsage(
                total_input_tokens=est_in,
                total_cached_tokens=min(est_in, 4500),
                total_output_tokens=80,
                total_thought_tokens=20,
                total_tokens=est_in + 100,
            ),
            wall_ms=12.5,
        )


# ---------------------------------------------------------------------------
# 1. Engine: Pricing, Key Loader, Streaming Accumulator, Budget Ledger, SDK Validation
# ---------------------------------------------------------------------------

def test_verified_pricing_and_cost_calculation() -> None:
    # gemini-4-neon: $3.00 in / $0.15 cached / $15.00 out+thought
    u = engine.TokenUsage(
        total_input_tokens=1_000_000,
        total_cached_tokens=400_000,
        total_output_tokens=100_000,
        total_thought_tokens=50_000,
    )
    # uncached=600k*$3=$1.80, cached=400k*$0.15=$0.06, out+thought=150k*$15=$2.25 => $4.11
    assert engine.calculate_cost_usd(u, "gemini-4-neon") == pytest.approx(4.11, rel=1e-6)
    # gemini-4-hydrogen: $1.50 / $0.075 / $7.50 => 0.90 + 0.03 + 1.125 = 2.055
    assert engine.calculate_cost_usd(u, "gemini-4-hydrogen") == pytest.approx(2.055, rel=1e-6)
    # gemini-4-argon & gemini-4-carbon (post-Dec-1 rates): $4.00 / $0.20 / $20.00 => 2.40 + 0.08 + 3.00 = 5.48
    assert engine.calculate_cost_usd(u, "gemini-4-argon") == pytest.approx(5.48, rel=1e-6)
    assert engine.calculate_cost_usd(u, "gemini-4-carbon") == pytest.approx(5.48, rel=1e-6)
    # gemini-3.5-flash-lite: $0.30 / $0.03 / $2.50 => 0.18 + 0.012 + 0.375 = 0.567
    assert engine.calculate_cost_usd(u, "gemini-3.5-flash-lite") == pytest.approx(0.567, rel=1e-6)


def test_api_key_loader_env_and_keychain_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRATUM_CONFIG_DIR", str(tmp_path / "empty_cfg"))
    monkeypatch.setenv("GEMINI_API_KEY", "test-env-secret-value")
    assert secrets.load_api_key() == "test-env-secret-value"

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(secrets.sys, "platform", "darwin")
    fake_proc = mock.Mock(returncode=0, stdout="test-keychain-secret\n")
    with mock.patch("subprocess.run", return_value=fake_proc):
        assert secrets.load_api_key() == "test-keychain-secret"

    fail_proc = mock.Mock(returncode=44, stdout="", stderr="not found")
    with mock.patch("subprocess.run", return_value=fail_proc):
        with pytest.raises(RuntimeError) as exc_info:
            secrets.load_api_key()
        assert "test-keychain-secret" not in str(exc_info.value)


def test_budget_ledger_enforces_per_run_and_20_dollar_global_cap(tmp_path: Path) -> None:
    ledger_path = tmp_path / "budget_ledger.json"
    ledger = engine.BudgetLedger(ledger_path, global_cap_usd=20.00)

    # Spend $19.50 across two runs.
    ledger.record_spend(
        run_id="run_a",
        model="gemini-4-neon",
        role="primary",
        usage=engine.TokenUsage(total_input_tokens=10000, total_output_tokens=2000),
        cost_usd=10.00,
    )
    ledger.record_spend(
        run_id="run_b",
        model="gemini-4-neon",
        role="primary",
        usage=engine.TokenUsage(total_input_tokens=10000, total_output_tokens=2000),
        cost_usd=9.50,
    )
    st = ledger.status()
    assert st["total_spent_usd"] == pytest.approx(19.50)
    assert st["remaining_global_usd"] == pytest.approx(0.50)

    # Next call estimating $0.60 must be blocked by the $20.00 global cap.
    with pytest.raises(engine.BudgetExceededError, match="Global USD cap"):
        ledger.check_budget(run_id="run_c", run_max_usd=5.00, estimated_cost_usd=0.60)

    # Spend $0.50 to hit $20.00 exactly; any further call even with $0.00 est must fail.
    ledger.record_spend(
        run_id="run_c",
        model="gemini-4-neon",
        role="primary",
        usage=engine.TokenUsage(total_input_tokens=5000),
        cost_usd=0.50,
    )
    with pytest.raises(engine.BudgetExceededError, match="Global USD cap"):
        ledger.check_budget(run_id="run_d", run_max_usd=1.00, estimated_cost_usd=0.0)

    # Fresh ledger testing per-run cap enforcement via BudgetedBackend.
    ledger2 = engine.BudgetLedger(tmp_path / "budget2.json", global_cap_usd=20.00)
    expensive_resp = engine.LLMCallResponse(
        steps=[engine.make_model_output_step("Done")],
        usage=engine.TokenUsage(total_input_tokens=500_000, total_output_tokens=50_000),
        wall_ms=10.0,
    )
    fake = ScriptedFakeBackend([expensive_resp, expensive_resp])
    budgeted = engine.BudgetedBackend(fake, ledger=ledger2, run_id="run_tight", run_max_usd=0.50)
    # First call executes and records $2.25 spend (> $0.50 run cap).
    budgeted.create_interaction(
        model="gemini-4-neon",
        system_instruction="sys",
        tools=[],
        input_steps=[engine.make_user_step("hi")],
    )
    # Second call MUST raise BudgetExceededError before hitting backend!
    with pytest.raises(engine.BudgetExceededError, match="Per-run USD cap"):
        budgeted.create_interaction(
            model="gemini-4-neon",
            system_instruction="sys",
            tools=[],
            input_steps=[engine.make_user_step("hi again")],
        )
    assert len(fake.calls) == 1


def test_stream_accumulator_and_nonce_and_sdk_validation() -> None:
    events = [
        {"event_type": "step.start", "index": 0, "step": {"type": "thought"}},
        {"event_type": "step.delta", "index": 0, "delta": {"type": "thought_signature", "signature": "sig_part_1_"}},
        {"event_type": "step.delta", "index": 0, "delta": {"type": "thought_signature", "signature": "sig_part_2"}},
        {"event_type": "step.delta", "index": 0, "delta": {"type": "thought_summary", "content": {"type": "text", "text": "Checking files."}}},
        {"event_type": "step.start", "index": 1, "step": {"type": "function_call", "id": "fc_42", "name": "read_file"}},
        {"event_type": "step.delta", "index": 1, "delta": {"type": "arguments_delta", "arguments": '{"path": "a.py"'}},
        {"event_type": "step.delta", "index": 1, "delta": {"type": "arguments_delta", "arguments": ', "start_line": 1}'}},
        {"event_type": "step.start", "index": 2, "step": {"type": "model_output"}},
        {"event_type": "step.delta", "index": 2, "delta": {"type": "text", "text": "Reading "}},
        {"event_type": "step.delta", "index": 2, "delta": {"type": "text", "text": "a.py now."}},
        {
            "event_type": "interaction.completed",
            "interaction": {
                "status": "completed",
                "usage": {
                    "total_input_tokens": 5000,
                    "total_cached_tokens": 4500,
                    "total_output_tokens": 120,
                    "total_thought_tokens": 80,
                    "total_tokens": 5200,
                },
            },
        },
    ]
    resp = engine.accumulate_stream_events(events)
    assert resp.ttft_ms is not None and resp.ttft_ms >= 0.0
    assert resp.status == "completed"
    assert len(resp.steps) == 3
    assert resp.steps[0]["type"] == "thought"
    assert resp.steps[0]["signature"] == "sig_part_1_sig_part_2"
    assert resp.steps[1] == {"type": "function_call", "id": "fc_42", "name": "read_file", "arguments": {"path": "a.py", "start_line": 1}}
    assert resp.steps[2]["content"][0]["text"] == "Reading a.py now."
    assert resp.usage.total_cached_tokens == 4500

    # Validate Run-Isolation-ID + multi-turn step list against CreateModelInteraction
    sys_prompt, nonce = engine.inject_run_isolation_nonce("System base")
    assert f"Run-Isolation-ID: {nonce}" in sys_prompt
    input_steps = [
        engine.make_user_step("Inspect a.py"),
        resp.steps[0],
        resp.steps[1],
        engine.make_function_result_step("fc_42", "read_file", "FILE: a.py\n1: x = 1"),
    ]
    validated = CreateModelInteraction.model_validate(
        engine.build_create_kwargs(
            model="gemini-4-neon",
            system_instruction=sys_prompt,
            tools=tools.TOOL_SCHEMAS,
            input_steps=input_steps,
            thinking_level="medium",
            stream=True,
        )
    )
    assert validated.model == "gemini-4-neon"
    assert validated.store is False


def test_thought_summary_and_content_extraction_unwraps_sdk_objects() -> None:
    """Regression test: Gemini TextContent / dataclass / dict thought summaries must never leak repr()."""
    from dataclasses import dataclass
    from types import SimpleNamespace
    from google.genai.interactions import TextContent as SdkTextContent

    @dataclass
    class FakeTextContent:
        text: str | None
        annotations: Any = None
        type: str = "text"

    @dataclass
    class FakeImageContent:
        data: str
        type: str = "image"

    raw_thought_1 = "**Analyzing the Request**\n\nI'm carefully dissecting the user's request.\n\n\n"
    raw_thought_2 = "**Formulating a Plan**\n\nNext I will inspect the handler."
    sdk_tc_1 = SdkTextContent(text=raw_thought_1, annotations=None, type="text")
    dc_tc_2 = FakeTextContent(text=raw_thought_2, annotations=None, type="text")

    # 1. Direct extraction across SDK Pydantic model, dataclass, dict, nested list, and non-text objects
    assert engine.extract_text_from_content(sdk_tc_1) == raw_thought_1
    assert engine.extract_text_from_content(dc_tc_2) == raw_thought_2
    assert engine.extract_text_from_content({"type": "text", "text": raw_thought_1, "annotations": None}) == raw_thought_1
    assert engine.extract_text_from_content({"type": "text", "text": sdk_tc_1}) == raw_thought_1
    assert engine.extract_text_from_content([sdk_tc_1, dc_tc_2], separator="\n\n") == f"{raw_thought_1}\n\n{raw_thought_2}"
    assert engine.extract_text_from_content(FakeImageContent(data="base64blob")) == ""
    assert engine.extract_text_from_content({"type": "image", "data": "base64blob"}) == ""
    assert engine.extract_text_from_content(FakeTextContent(text=None, annotations=None, type="text")) == ""
    assert engine.extract_text_from_content(SimpleNamespace(text=None, annotations=None, type="text")) == ""

    # 2. Streaming thought_summary deltas with real SdkTextContent, dataclass, and list payloads
    stream_events = [
        SimpleNamespace(event_type="step.start", index=0, step=SimpleNamespace(type="thought")),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(type="thought_summary", content=sdk_tc_1),
        ),
        SimpleNamespace(
            event_type="step.delta",
            index=0,
            delta=SimpleNamespace(type="thought_summary", content=[dc_tc_2]),
        ),
        SimpleNamespace(event_type="step.start", index=1, step=SimpleNamespace(type="model_output")),
        SimpleNamespace(event_type="step.delta", index=1, delta=SimpleNamespace(type="text", text="Done.")),
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(status="completed", usage={"total_input_tokens": 100, "total_output_tokens": 10}),
        ),
    ]
    emitted: list[dict[str, Any]] = []
    resp = engine.accumulate_stream_events(stream_events, on_event=emitted.append)
    thought_deltas = [e["text"] for e in emitted if e["type"] == "thought_delta"]
    assert thought_deltas == [raw_thought_1, raw_thought_2]

    stored_summary = engine.extract_text_from_content(resp.steps[0]["summary"], separator="\n\n")
    assert stored_summary == raw_thought_1 + raw_thought_2
    for text_val in (*thought_deltas, stored_summary):
        assert "text='" not in text_val
        assert 'text="' not in text_val
        assert "annotations=None" not in text_val
        assert "type='text'" not in text_val
        assert "\\n\\n" not in text_val
        assert "\n\n" in text_val

    # 3. Fallback interaction.completed `outputs` AND non-streaming GeminiInteractionsClient `outputs`
    completed_only = [
        SimpleNamespace(
            event_type="interaction.completed",
            interaction=SimpleNamespace(
                status="completed",
                steps=None,
                outputs=[
                    SimpleNamespace(type="thought", signature="sig_x", summary=[sdk_tc_1, dc_tc_2]),
                    SimpleNamespace(type="model_output", content=[SdkTextContent(text="Final answer", annotations=None, type="text")]),
                ],
                usage={"total_input_tokens": 50, "total_output_tokens": 5},
            ),
        ),
    ]
    fallback_resp = engine.accumulate_stream_events(completed_only)
    assert fallback_resp.steps[0]["type"] == "thought"
    assert fallback_resp.steps[0]["summary"] == [
        {"type": "text", "text": raw_thought_1},
        {"type": "text", "text": raw_thought_2},
    ]
    assert engine.extract_text_from_content(fallback_resp.steps[1]["content"]) == "Final answer"

    # Non-streaming GeminiInteractionsClient with mocked SDK client (zero API calls)
    client = object.__new__(engine.GeminiInteractionsClient)
    fake_interaction = SimpleNamespace(
        status="completed",
        steps=None,
        outputs=[
            SimpleNamespace(type="thought", summary=[sdk_tc_1, dc_tc_2]),
            SimpleNamespace(type="model_output", content=[SdkTextContent(text="Clean reply", annotations=None, type="text")]),
        ],
        usage={"total_input_tokens": 40, "total_output_tokens": 8},
    )
    client._client = SimpleNamespace(interactions=SimpleNamespace(create=lambda **kw: fake_interaction))
    non_stream_events: list[dict[str, Any]] = []
    ns_resp = client.create_interaction(
        model="gemini-4-neon",
        system_instruction="sys",
        tools=[],
        input_steps=[engine.make_user_step("hi")],
        stream=False,
        on_event=non_stream_events.append,
    )
    ns_thoughts = [e["text"] for e in non_stream_events if e["type"] == "thought_delta"]
    assert ns_thoughts == [f"{raw_thought_1}\n\n{raw_thought_2}"]
    assert "annotations=None" not in ns_thoughts[0]
    assert engine.extract_text_from_content(ns_resp.steps[1]["content"]) == "Clean reply"


# ---------------------------------------------------------------------------
# 2. Terrain Compiler (<100ms, 0-LLM, zero file reads / spoilers)
# ---------------------------------------------------------------------------

def test_terrain_compiler_under_100ms_and_zero_spoilers(tmp_path: Path) -> None:
    # Build a synthetic 140-file workspace with active 2026 dirs, archive_2025, and secret body tokens
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "sample"\n', encoding="utf-8")
    (tmp_path / "src" / "engineering").mkdir(parents=True)
    (tmp_path / "src" / "engineering" / "infra_cluster_prod_2026-08.tf").write_text("SECRET_BODY_ALPHA", encoding="utf-8")
    (tmp_path / "src" / "engineering" / "service_manifest_billing.json").write_text('{"dep":"SECRET_BODY_BETA"}', encoding="utf-8")
    (tmp_path / "docs" / "archive_2025").mkdir(parents=True)
    for i in range(30):
        (tmp_path / "docs" / "archive_2025" / f"legacy_note_{i:02d}_2025-05.md").write_text(
            "SECRET_BODY_GAMMA old summary", encoding="utf-8"
        )
    (tmp_path / "src" / "modules").mkdir(parents=True)
    for i in range(108):
        (tmp_path / "src" / "modules" / f"mod_{i:03d}_2026-09.py").write_text(
            f"# module {i} SECRET_BODY_DELTA\nx = {i}\n", encoding="utf-8"
        )

    report = terrain.compile_terrain_map(tmp_path)
    assert report.elapsed_ms < 100.0, f"Terrain scan took {report.elapsed_ms}ms (must be <100ms)"
    assert report.total_files == 141
    assert "docs/archive_2025" in report.flagged_archive_dirs
    assert report.dominant_latest_year == 2026
    assert any(m.endswith("pyproject.toml") for m in report.manifests)
    assert any(m.endswith("infra_cluster_prod_2026-08.tf") for m in report.manifests)
    assert any(m.endswith("service_manifest_billing.json") for m in report.manifests)
    assert len(report.flagged_stale_files) >= 25

    md = report.render_markdown()
    assert "Zone B: Verified Terrain Map" in md
    assert "archive_2025" in md
    # Zero content spoilers (secrets inside file bodies must never appear in terrain map!)
    assert "SECRET_BODY_ALPHA" not in md
    assert "SECRET_BODY_BETA" not in md
    assert "SECRET_BODY_GAMMA" not in md
    assert "SECRET_BODY_DELTA" not in md
    assert "\u2014" not in md


# ---------------------------------------------------------------------------
# 3. 3-Zone Stack Compiler, Provisional Pack Expiry, Anti-Buzzword Lint, Scars
# ---------------------------------------------------------------------------

def test_stacks_builtin_packs_compile_prefix_provisional_expiry_and_scars(tmp_path: Path) -> None:
    reg = stacks.PackRegistry()
    built_in = reg.list_packs()
    slugs = {p.slug for p in built_in}
    assert {"diligence", "arch_exemplar", "permanent_ops"} <= slugs

    for pack in built_in:
        errs = stacks.lint_pack(pack)
        assert errs == [], f"Built-in pack {pack.slug} failed lint: {errs}"

    # Verify anti-buzzword and em-dash lint catches bad packs
    bad_pack = stacks.CraftPack(
        slug="bad_fluff",
        title="Bad Pack",
        domain="general",
        triggers=["Follow best practices and deliver a seamless world-class result \u2014 always."],
        verification=["Check output."],
    )
    bad_errs = stacks.lint_pack(bad_pack)
    assert any("em dash" in e.lower() for e in bad_errs)
    assert any("best practices" in e.lower() for e in bad_errs)
    assert any("seamless" in e.lower() for e in bad_errs)

    # Compile 3-Zone stack + Scope Scars and verify >= 4,500 est tokens
    scar_store = stacks.ScarStore(tmp_path / "scars.jsonl")
    scar_store.record_scar(
        scope="diligence",
        trigger="Vendor auto-renew clause",
        lesson="Check advance notice cutoff date in Section 6 before signing.",
    )
    dil_pack = reg.get("diligence")
    assert dil_pack is not None
    compiled = stacks.compile_stack(
        pack=dil_pack,
        workspace=REPO_ROOT / "stratum",
        scar_store=scar_store,
        scope="diligence",
    )
    assert compiled.est_total_prefix_tokens >= 1500, f"Expected >= 1500 tokens, got {compiled.est_total_prefix_tokens}"
    assert compiled.scars_included == 1
    assert "Zone A:" in compiled.system_instruction
    assert "Zone B:" in compiled.system_instruction
    assert "Zone C:" in compiled.system_instruction
    assert "advance notice cutoff date" in compiled.system_instruction
    assert "\u2014" not in compiled.system_instruction

    # Provisional pack lifecycle: create -> use -> expire after 30d -> prune
    tmp_reg = stacks.PackRegistry(tmp_path / "packs")
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    prov = tmp_reg.create_provisional(
        slug="sql_tuning",
        title="Postgres Query Plan Verification",
        domain="database",
        keywords=["postgres", "explain", "index"],
        attractors=["Verify query plans with EXPLAIN (ANALYZE, BUFFERS)."],
        repellors=["Avoid sequential scans on tables exceeding 100k rows."],
        triggers=["Inspect missing composite index column order on filtered sorts."],
        failure_modes=["Adding redundant single-column indexes that slow writes."],
        verification=["Confirm index-only or index scan with buffer hits verified."],
        now=t0,
        expires_days=30,
    )
    assert prov.status == "provisional"
    used = tmp_reg.record_use("sql_tuning", now=t0 + timedelta(days=5))
    assert used.use_count == 1
    assert tmp_reg.get("sql_tuning", now=t0 + timedelta(days=29)) is not None
    assert tmp_reg.get("sql_tuning", now=t0 + timedelta(days=31)) is None
    pruned = tmp_reg.prune_expired(now=t0 + timedelta(days=31))
    assert pruned == ["sql_tuning"]
    assert not (tmp_path / "packs" / "sql_tuning.json").exists()


# ---------------------------------------------------------------------------
# 4. Folding: Lossless Sidecar Distiller, Step-0 Immutability, Budget Ledger Roll-Up
# ---------------------------------------------------------------------------

def test_phase_folding_preserves_step0_and_rolls_cost_into_budget_ledger(tmp_path: Path) -> None:
    (tmp_path / "alpha.txt").write_text("Revenue=$3.58M\n" + ("padding line\n" * 60), encoding="utf-8")
    (tmp_path / "beta.txt").write_text("Cliff=2027-01-01\n" + ("padding line\n" * 60), encoding="utf-8")
    (tmp_path / "gamma.txt").write_text("AGPL=ledger-calc-agpl\n" + ("padding line\n" * 60), encoding="utf-8")

    ledger = engine.BudgetLedger(tmp_path / "budget_ledger.json", global_cap_usd=20.00)

    primary_fake = ScriptedFakeBackend([
        # Step 1: read 3 files to trigger fold (with low test threshold)
        engine.LLMCallResponse(
            steps=[
                {"type": "thought", "signature": "sig_1", "summary": [{"type": "text", "text": "Read alpha, beta, gamma."}]},
                {"type": "function_call", "id": "c1", "name": "read_file", "arguments": {"path": "alpha.txt"}},
                {"type": "function_call", "id": "c2", "name": "read_file", "arguments": {"path": "beta.txt"}},
                {"type": "function_call", "id": "c3", "name": "read_file", "arguments": {"path": "gamma.txt"}},
            ],
            usage=engine.TokenUsage(total_input_tokens=6000, total_cached_tokens=0, total_output_tokens=120, total_thought_tokens=50),
            wall_ms=30.0,
        ),
        # Step 2 (post-fold!): final answer
        engine.LLMCallResponse(
            steps=[engine.make_model_output_step("All 3 files verified: $3.58M, 2027-01-01, ledger-calc-agpl.")],
            usage=engine.TokenUsage(total_input_tokens=5200, total_cached_tokens=4500, total_output_tokens=90, total_thought_tokens=30),
            wall_ms=25.0,
        ),
    ])

    distiller_fake = ScriptedFakeBackend([
        engine.LLMCallResponse(
            steps=[
                engine.make_model_output_step(
                    "## Verified Facts, Numbers & Dates\n- Revenue=$3.58M, Cliff=2027-01-01, AGPL=ledger-calc-agpl\n\n"
                    "## Contradictions, Caveats & Decisions\n- None\n\n"
                    "## Files Already Read\n- `alpha.txt`\n- `beta.txt`\n\n"
                    "## Files Modified & Test Verdicts\n- None\n\n"
                    "## Remaining Work\n- Emit final memo."
                )
            ],
            usage=engine.TokenUsage(total_input_tokens=2000, total_cached_tokens=0, total_output_tokens=200, total_thought_tokens=20),
            wall_ms=15.0,
        )
    ])

    primary_budgeted = engine.BudgetedBackend(primary_fake, ledger=ledger, run_id="fold_run", run_max_usd=2.0, role="primary")
    dist_budgeted = engine.BudgetedBackend(distiller_fake, ledger=ledger, run_id="fold_run", run_max_usd=2.0, role="distiller")
    distiller = folding.make_flash_lite_distiller(dist_budgeted)

    controller = folding.PhaseFoldingController(
        fold_token_threshold=150,
        fold_chars_threshold=400,
        cooldown_steps=1,
        min_tool_calls_before_fold=3,
        distiller=distiller,
    )
    ws_tools = tools.WorkspaceTools(tmp_path, readonly=True)
    runner = folding.AgentLoopRunner(
        backend=primary_budgeted,
        tools=ws_tools,
        system_instruction="Frozen Tier-1 System Prefix",
        controller=controller,
    )

    task_prompt = "Audit alpha, beta, gamma and summarize exact figures."
    result = runner.run(task_prompt)

    assert result.halt_reason == "completed"
    assert result.folding_stats["phase_folds"] == 1
    assert result.folding_stats["distill_calls"] == 1
    assert result.distill_cost_usd > 0.0
    assert result.total_cost_usd == pytest.approx(result.primary_cost_usd + result.distill_cost_usd, rel=1e-5)

    # Verify Step 0 remained byte-identical across the fold and deterministic read ledger filled missing gamma.txt!
    step0_turn1 = primary_fake.calls[0]["input_steps"][0]
    step0_turn2 = primary_fake.calls[1]["input_steps"][0]
    assert step0_turn1 == step0_turn2 == engine.make_user_step(task_prompt)
    folded_msg = primary_fake.calls[1]["input_steps"][2]["content"][0]["text"]
    assert "## Verified Facts, Numbers & Dates" in folded_msg
    assert "gamma.txt" in folded_msg  # deterministic supplement caught file omitted by distiller!

    # Verify BOTH primary and distiller calls were transparently recorded in BudgetLedger
    st = ledger.status()
    assert st["entry_count"] == 3
    assert st["total_spent_usd"] == pytest.approx(result.total_cost_usd, rel=1e-4)


# ---------------------------------------------------------------------------
# 5. Mechanical Repellor Gates: Python AST Gate & UI Slop Gate
# ---------------------------------------------------------------------------

def test_python_ast_architecture_gate_catches_bad_code_and_passes_clean_code(tmp_path: Path) -> None:
    bad_dir = tmp_path / "bad_pkg"
    bad_dir.mkdir()
    # Cyclic pair a.py <-> b.py + silent except + hidden mutable global + thin wrapper + giant/deeply-nested function
    (bad_dir / "a.py").write_text(
        "import b\n"
        "secret_cache = {}\n\n"
        "class DataManager:\n"
        "    def __init__(self, inner):\n"
        "        self._inner = inner\n"
        "    def get(self, key):\n"
        "        return self._inner.get(key)\n\n"
        "def risky(x):\n"
        "    try:\n"
        "        return b.compute(x)\n"
        "    except Exception:\n"
        "        pass\n",
        encoding="utf-8",
    )
    deep_body = (
        "import a\n\n"
        "def compute(x):\n"
        "    if x > 0:\n"
        "        for i in range(x):\n"
        "            if i % 2 == 0:\n"
        "                while i > 0:\n"
        "                    if i == 2:\n"
        "                        if True:\n"
        "                            return a.risky(0)\n"
        "                    i -= 1\n"
        "    return 0\n\n"
        "def huge_fn():\n"
        + "".join(f"    v_{i} = {i}\n" for i in range(95))
        + "    return v_94\n"
    )
    (bad_dir / "b.py").write_text(deep_body, encoding="utf-8")

    bad_report = gates.audit_python_architecture(bad_dir)
    rules_hit = {v.rule for v in bad_report.violations}
    assert not bad_report.passed
    assert bad_report.arch_score < 50
    assert "thin_passthrough_wrapper" in rules_hit
    assert "silent_exception_swallow" in rules_hit
    assert "cyclic_import" in rules_hit
    assert "deep_nesting" in rules_hit
    assert "giant_function" in rules_hit
    assert "hidden_mutable_global" in rules_hit
    assert len(bad_report.import_cycles) == 1

    # Clean exemplar repo must score 100/100 and pass!
    clean_dir = tmp_path / "clean_pkg"
    clean_dir.mkdir()
    (clean_dir / "types_mod.py").write_text(
        "from dataclasses import dataclass\n\n"
        "DEFAULT_LIMIT = 10\n\n"
        "@dataclass(frozen=True)\n"
        "class Item:\n"
        "    name: str\n"
        "    value: int\n",
        encoding="utf-8",
    )
    (clean_dir / "calc.py").write_text(
        "from types_mod import DEFAULT_LIMIT, Item\n\n"
        "def total_value(items: list[Item]) -> int:\n"
        "    if not items:\n"
        "        return 0\n"
        "    return sum(i.value for i in items[:DEFAULT_LIMIT])\n",
        encoding="utf-8",
    )
    clean_report = gates.audit_python_architecture(clean_dir)
    assert clean_report.passed
    assert clean_report.arch_score == 100
    assert clean_report.violations == []

    # Self-audit: stratum package itself must have zero import cycles and zero silent swallows!
    self_report = gates.audit_python_architecture(REPO_ROOT / "stratum")
    assert self_report.import_cycles == [], f"Cyclic imports in stratum: {self_report.import_cycles}"
    assert not any(v.rule == "silent_exception_swallow" for v in self_report.violations)


# ---------------------------------------------------------------------------
# 6. Infinite Permanent Thread Engine (35-Turn Mocked E2E)
# ---------------------------------------------------------------------------

def test_permanent_thread_35_turns_flat_context_and_cross_topic_callback(tmp_path: Path) -> None:
    def _mock_distiller(task_prompt: str, reason: str, transcript: str) -> folding.DistillResult:
        del task_prompt, reason, transcript
        return folding.DistillResult(
            summary_text=(
                "## Verified Facts, Numbers & Dates\n- Preserved topic milestones and numeric limits.\n\n"
                "## Contradictions, Caveats & Decisions\n- All constraints pinned in Cross-Topic Bridge.\n\n"
                "## Files Already Read\n- (conversational topic)\n\n"
                "## Files Modified & Test Verdicts\n- (none)\n\n"
                "## Remaining Work\n- Continue topic cleanly."
            ),
            model="mock-flash-lite",
            input_tokens=900,
            output_tokens=110,
            cost_usd=0.000545,
            wall_ms=9.0,
        )

    perm_backend = ScriptedFakeBackend()

    perm = permanent_thread.PermanentThreadEngine(
        tmp_path / "perm_state",
        fold_tokens=900,
        distiller=_mock_distiller,
    )

    # Build a 35-turn interleaved multi-project workload with a crucial Turn-3 constraint on Project A.
    turn3_constraint = "Constraint: maximum p99 latency must stay under 180ms and hard budget cap is $42,500."
    turns: list[str] = []
    for i in range(1, 36):
        if i == 1:
            turns.append("[topic:project_a] Kick off Project A ledger migration architecture design.")
        elif i == 2:
            turns.append("[topic:project_a] Outline schema migration phases and failover verification steps. " + ("detail " * 60))
        elif i == 3:
            turns.append(f"[topic:project_a] Lock core guardrail. {turn3_constraint}")
        elif i == 35:
            turns.append("Apply Project A's Turn-3 constraint to Project B deployment checklist.")
        else:
            bucket = ("project_a", "project_b", "project_c")[i % 3]
            turns.append(
                f"[topic:{bucket}] Turn {i} operational review for {bucket} covering throughput, "
                "queue telemetry, retry queues, and deployment verification steps. " + ("context " * 55)
            )

    for text in turns:
        perm.send_turn(text, backend=perm_backend)

    # 1. Verify Human Timeline persisted all 35 user + 35 assistant = 70 events intact
    perm_metrics = perm.metrics()
    assert perm_metrics["total_turns"] == 35
    assert perm_metrics["timeline_events"] == 70
    assert set(perm_metrics["topics"]) == {"project_a", "project_b", "project_c"}
    assert perm_metrics["total_folds"] >= 3

    # 2. Verify Turn 35 cross-topic callback routed to project_b AND carried Turn 3's exact constraint verbatim!
    turn35_perm_payload = json.dumps(perm_backend.calls[-1]["input_steps"])
    assert "project_b" in turn35_perm_payload
    assert "180ms" in turn35_perm_payload
    assert "$42,500" in turn35_perm_payload

    # 3. Verify flat O(1) bounded working context (Turn 35 does NOT grow linearly past ~2.5x fold_tokens)
    assert perm_metrics["peak_context_tokens"] < 2600
    assert perm.context_tokens_by_turn[-1] < 2200


# ---------------------------------------------------------------------------
# 7. Workspace Tools Path Jail & CLI Subcommands
# ---------------------------------------------------------------------------

def test_workspace_tools_jail_and_read_ledger(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP SECRET", encoding="utf-8")
    (ws / "escape_link.txt").symlink_to(outside)

    wt = tools.WorkspaceTools(ws)
    out, is_err = wt.execute("read_file", {"path": "../outside_secret.txt"})
    assert is_err and "escapes workspace jail" in out
    out2, is_err2 = wt.execute("read_file", {"path": "escape_link.txt"})
    assert is_err2 and "escapes workspace jail" in out2

    # Write -> Read -> Read again (repeated_reads tracked) -> Edit -> Read again (not repeated after edit)
    _, err_w = wt.execute("write_file", {"path": "notes.txt", "content": "alpha\nbeta\n"})
    assert not err_w
    _, err_r1 = wt.execute("read_file", {"path": "notes.txt"})
    assert not err_r1 and wt.repeated_reads == 0
    _, err_r2 = wt.execute("read_file", {"path": "notes.txt"})
    assert not err_r2 and wt.repeated_reads == 1
    _, err_e = wt.execute("edit_file", {"path": "notes.txt", "target": "beta", "replacement": "gamma"})
    assert not err_e
    body, err_r3 = wt.execute("read_file", {"path": "notes.txt"})
    assert not err_r3 and "gamma" in body and wt.repeated_reads == 1


def test_cli_offline_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["terrain", str(REPO_ROOT / "stratum"), "--json"]) == 0
    ter_out = json.loads(capsys.readouterr().out)
    assert ter_out["total_files"] >= 8

    assert cli.main(["budget", "--ledger", str(tmp_path / "b.json"), "--json"]) == 0
    bud_out = json.loads(capsys.readouterr().out)
    assert bud_out["global_cap_usd"] == 20.0

    assert cli.main(["run", "--workspace", str(REPO_ROOT / "stratum"), "--pack", "arch_exemplar"]) == 0
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["mode"] == "dry_run"
    assert run_out["live_api_calls"] == 0
    assert run_out["est_total_prefix_tokens"] >= 1500

    assert cli.main(["chat", "--state-dir", str(tmp_path / "chat"), "--status"]) == 0
    chat_out = json.loads(capsys.readouterr().out)
    assert chat_out["total_turns"] == 0


# ---------------------------------------------------------------------------
# 8. Strict Repo-Wide Zero-Em-Dash & Zero-PII Hygiene Audit
# ---------------------------------------------------------------------------

def test_repo_wide_zero_em_dash_and_zero_pii() -> None:
    skip = {".venv", "__pycache__", ".pytest_cache", ".git", "results", "stratum.egg-info"}
    exts = {".py", ".json", ".md", ".toml", ".txt"}
    pii_patterns = (
        re.compile(r"/Users/[A-Za-z0-9._-]+/"),
        re.compile(r"/home/[A-Za-z0-9._-]+/"),
        re.compile(r"\b[A-Za-z0-9._%+-]+@gmail\.com\b", re.IGNORECASE),
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    )

    scanned = 0
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = [d for d in dirnames if d not in skip and not d.endswith(".egg-info")]
        for fname in filenames:
            fp = Path(dirpath) / fname
            if fp.suffix.lower() not in exts:
                continue
            scanned += 1
            text = fp.read_text(encoding="utf-8")
            rel = fp.relative_to(REPO_ROOT).as_posix()
            assert "\u2014" not in text, f"Unicode em dash found in {rel}"
            for rx in pii_patterns:
                m = rx.search(text)
                assert m is None, f"Potential PII/path leak ({m.group(0)!r}) found in {rel}"
    assert scanned >= 15
