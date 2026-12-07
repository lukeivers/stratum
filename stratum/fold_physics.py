"""Real-physics KV-cache breakeven folding, active-model context windows, and behavioral progress breakers."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any

from stratum.budget import (
    DEFAULT_DISTILLER_MODEL,
    _LOCAL_ZERO_COST_PROVIDERS,
    _lookup_model_pricing,
)

MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    "gemini-4-neon": 1_048_576,
    "gemini-3.5-flash": 1_048_576,
    "gemini-3.5-flash-lite": 1_048_576,
    "gemini-3.1-pro-preview": 1_048_576,
    "gemini-3.1-flash-lite-preview": 1_048_576,
    "gemini-2.5-pro": 1_048_576,
    "gemini-2.5-flash": 1_048_576,
    "gemini-2.5-flash-lite": 1_048_576,
    "claude-opus-5-5": 1_000_000,
    "claude-sonnet-5-5": 1_000_000,
    "claude-haiku-5-5": 1_000_000,
    "claude-opus-5": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-haiku-5": 1_000_000,
    "claude-sonnet-4-6": 200_000,
    "claude-sonnet-4-5": 200_000,
    "claude-opus-4-6": 200_000,
    "claude-opus-4-5": 200_000,
    "claude-haiku-4-5": 200_000,
    "gpt-5": 400_000,
    "gpt-5-mini": 400_000,
    "gpt-4.1": 1_047_576,
    "gpt-4.1-mini": 1_047_576,
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "o3": 200_000,
    "o4-mini": 200_000,
    "ollama": 65_536,
    "lmstudio": 65_536,
    "openai_compat": 128_000,
}
DEFAULT_CONTEXT_WINDOW = 200_000
CONTEXT_PRESSURE_RATIO = 0.80
DEFAULT_CACHE_TTL_SECONDS = 300.0
PROVIDER_CACHE_TTL_SECONDS: dict[str, float] = {
    "gemini": 300.0,
    "anthropic": 300.0,
    "openai": 300.0,
    "openrouter": 300.0,
}


def get_provider_cache_ttl_seconds(provider: str = "gemini") -> float:
    """Return conservative prompt KV-cache TTL in seconds for `provider`."""
    prov = (provider or "").strip().lower()
    return float(PROVIDER_CACHE_TTL_SECONDS.get(prov, DEFAULT_CACHE_TTL_SECONDS))


def get_model_context_window(model: str, provider: str = "gemini") -> int:
    """Return the active model's effective input context window in tokens."""
    clean = (model or "").strip().lower()
    bare = clean.split("/", 1)[-1]
    if bare in MODEL_CONTEXT_WINDOWS:
        return MODEL_CONTEXT_WINDOWS[bare]
    for prefix in sorted(MODEL_CONTEXT_WINDOWS, key=len, reverse=True):
        if bare.startswith(prefix):
            return MODEL_CONTEXT_WINDOWS[prefix]
    prov = (provider or "").strip().lower()
    if prov in MODEL_CONTEXT_WINDOWS:
        return MODEL_CONTEXT_WINDOWS[prov]
    if prov == "gemini":
        return 1_048_576
    return DEFAULT_CONTEXT_WINDOW


def estimate_expected_remaining_calls(
    observed_calls: int,
    completed_turns: int,
    *,
    remaining_turns: int = 3,
) -> float:
    """Estimate expected remaining model calls from observed calls-per-turn history."""
    horizon = max(1, int(remaining_turns))
    if completed_turns > 0 and observed_calls > 0:
        calls_per_turn = max(1.0, float(observed_calls) / float(completed_turns))
    else:
        calls_per_turn = 1.0
    return round(max(1.0, calls_per_turn * horizon), 3)


def estimate_distill_cost_usd(
    fold_tokens: int,
    *,
    est_output_tokens: int,
    distiller_model: str = DEFAULT_DISTILLER_MODEL,
    distiller_provider: str = "",
) -> float:
    """Estimate real sidecar distiller USD cost from `fold_tokens` and distiller model pricing."""
    d_model = (distiller_model or DEFAULT_DISTILLER_MODEL).strip()
    d_pricing = _lookup_model_pricing(d_model, provider=distiller_provider)
    in_cost = max(0, int(fold_tokens)) * d_pricing["input_uncached"] / 1_000_000.0
    out_cost = max(0, int(est_output_tokens)) * d_pricing["output_and_thought"] / 1_000_000.0
    return in_cost + out_cost


@dataclass(frozen=True)
class FoldDecision:
    """Physics-grounded folding decision with economic, convergence, & context-window telemetry."""

    should_fold: bool
    reason: str
    working_tokens: int
    context_window: int
    pressure_ratio: float
    est_savings_usd: float = 0.0
    est_rewrite_cost_usd: float = 0.0
    convergence_mode: str = "converged"
    checkpoint_mode: str = "crystallized"


@dataclass(frozen=True)
class MaskDecision:
    """Physics-grounded batch tool-output masking decision (zero distiller spend)."""

    should_mask: bool
    reason: str
    mask_indices: tuple[int, ...] = ()
    tokens_freed: int = 0
    rewrite_suffix_tokens: int = 0
    est_savings_usd: float = 0.0
    est_rewrite_cost_usd: float = 0.0
    net_savings_usd: float = 0.0


def _mask_cut_economics(
    *,
    cands: list[int],
    start_pos: int,
    candidate_savings: dict[int, int],
    suffix_from: list[int],
    is_cold: bool,
    k_calls: float,
    rate_cached: float,
    rate_uncached: float,
    rate_write: float,
) -> tuple[int, int, float, float, float]:
    freed = sum(int(candidate_savings[i]) for i in cands[start_pos:])
    rw_tok = max(0, suffix_from[cands[start_pos]] - freed)
    if is_cold:
        sav = (freed * rate_uncached) + (max(0.0, k_calls - 1.0) * freed * rate_cached)
        rw_delta = max(0.0, rate_write - rate_uncached)
    else:
        sav = k_calls * freed * rate_cached
        rw_delta = max(0.0, rate_write - rate_cached)
    rw_cost = rw_tok * rw_delta
    return freed, rw_tok, sav, rw_cost, sav - rw_cost


def evaluate_masking_breakeven(
    *,
    step_tokens: list[int],
    candidate_savings: dict[int, int],
    working_tokens: int,
    expected_calls: float = 3.0,
    cache_cold: bool | None = None,
    idle_seconds: float | None = None,
    force_pressure: bool = False,
    model: str = "gemini-4-neon",
    provider: str = "gemini",
) -> MaskDecision:
    """Find the globally optimal prefix-preserving batch of aged tool outputs to mask at $0 distiller cost."""
    n_steps = len(step_tokens)
    cands = sorted(idx for idx, saved in candidate_savings.items() if 0 <= int(idx) < n_steps and int(saved) > 0)
    if not cands:
        return MaskDecision(False, "no_maskable_outputs")

    suffix_from = [0] * (n_steps + 1)
    for pos in range(n_steps - 1, -1, -1):
        suffix_from[pos] = suffix_from[pos + 1] + max(0, int(step_tokens[pos]))

    win = max(4096, get_model_context_window(model, provider))
    ratio = max(0, int(working_tokens)) / float(win)
    pressure = bool(force_pressure) or (ratio >= CONTEXT_PRESSURE_RATIO)

    if (provider or "").strip().lower() in _LOCAL_ZERO_COST_PROVIDERS:
        total_freed = sum(int(candidate_savings[i]) for i in cands)
        if pressure or (ratio >= 0.50 and total_freed >= 2048):
            rw = max(0, suffix_from[cands[0]] - total_freed)
            reason = "context_pressure_mask" if pressure else "local_kv_pressure_mask"
            return MaskDecision(True, reason, tuple(cands), total_freed, rw)
        return MaskDecision(False, "local_cache_warm")

    pricing = _lookup_model_pricing(model, provider=provider)
    rate_cached = pricing["input_cached"] / 1_000_000.0
    rate_uncached = pricing["input_uncached"] / 1_000_000.0
    default_write_mult = 1.25 if (provider or "").strip().lower() == "anthropic" else 1.0
    rate_write = pricing.get("input_cache_write", pricing["input_uncached"] * default_write_mult) / 1_000_000.0
    k_calls = max(1.0, float(expected_calls))
    is_cold = (
        bool(cache_cold)
        if cache_cold is not None
        else (float(idle_seconds) >= get_provider_cache_ttl_seconds(provider) if idle_seconds is not None else False)
    )
    econ_kw: dict[str, Any] = {
        "cands": cands,
        "candidate_savings": candidate_savings,
        "suffix_from": suffix_from,
        "is_cold": is_cold,
        "k_calls": k_calls,
        "rate_cached": rate_cached,
        "rate_uncached": rate_uncached,
        "rate_write": rate_write,
    }
    if pressure:
        freed, rw_tok, sav, rw_cost, net = _mask_cut_economics(start_pos=0, **econ_kw)
        return MaskDecision(
            True, "context_pressure_mask", tuple(cands), freed, rw_tok,
            round(sav, 6), round(rw_cost, 6), round(net, 6),
        )

    best_s = 0
    best_stats = _mask_cut_economics(start_pos=0, **econ_kw)
    for s in range(1, len(cands)):
        stats = _mask_cut_economics(start_pos=s, **econ_kw)
        if stats[4] > best_stats[4]:
            best_s = s
            best_stats = stats

    freed, rw_tok, sav, rw_cost, net = best_stats
    ok = net > 0.0
    return MaskDecision(
        should_mask=ok,
        reason="mask_breakeven_positive" if ok else "mask_breakeven_negative",
        mask_indices=tuple(cands[best_s:]) if ok else (),
        tokens_freed=freed,
        rewrite_suffix_tokens=rw_tok,
        est_savings_usd=round(sav, 6),
        est_rewrite_cost_usd=round(rw_cost, 6),
        net_savings_usd=round(net, 6),
    )


def evaluate_context_pressure(
    working_tokens: int,
    *,
    model: str,
    provider: str = "gemini",
    pressure_threshold: float = CONTEXT_PRESSURE_RATIO,
    convergence_mode: str = "converged",
) -> FoldDecision:
    """Mid-turn fold triggers ONLY on genuine active-model context-window pressure."""
    win = max(4096, get_model_context_window(model, provider))
    ratio = working_tokens / float(win)
    ckpt_mode = "tentative" if convergence_mode == "discovery" else "crystallized"
    if ratio >= pressure_threshold:
        return FoldDecision(
            True,
            "context_pressure",
            working_tokens,
            win,
            round(ratio, 4),
            convergence_mode=convergence_mode,
            checkpoint_mode=ckpt_mode,
        )
    return FoldDecision(
        False,
        "within_context_window",
        working_tokens,
        win,
        round(ratio, 4),
        convergence_mode=convergence_mode,
        checkpoint_mode=ckpt_mode,
    )


def evaluate_boundary_breakeven(
    *,
    fold_tokens: int,
    est_summary_tokens: int,
    expected_calls: float | None = None,
    remaining_turns: int | None = None,
    calls_per_turn: float = 1.0,
    recent_tail_tokens: int = 0,
    observed_cached_share: float | None = None,
    cache_cold: bool | None = None,
    idle_seconds: float | None = None,
    model: str = "gemini-4-neon",
    provider: str = "gemini",
    distiller_model: str = DEFAULT_DISTILLER_MODEL,
    distiller_provider: str = "",
    distill_cost_usd: float | None = None,
    working_tokens: int | None = None,
) -> FoldDecision:
    """Natural-boundary fold: fold iff true KV-cache savings over expected calls beat rewrite + distill cost."""
    # `observed_cached_share` is intentionally NOT blended into retiring-prefix savings:
    # retiring prefix tokens stay warm at `rate_cached` across calls, and blending overall
    # session cache hit share inflates savings (~7x) while creating a self-reinforcing fold loop.
    del observed_cached_share
    eff_working = working_tokens if working_tokens is not None else fold_tokens
    win = max(4096, get_model_context_window(model, provider))
    ratio = eff_working / float(win)
    summary_only = max(0, int(est_summary_tokens))
    eff_summary = summary_only + max(0, int(recent_tail_tokens))
    if fold_tokens <= 0 or eff_summary >= fold_tokens:
        return FoldDecision(False, "no_token_reduction", eff_working, win, round(ratio, 4))
    if ratio >= CONTEXT_PRESSURE_RATIO:
        return FoldDecision(True, "context_pressure", eff_working, win, round(ratio, 4))
    if (provider or "").strip().lower() in _LOCAL_ZERO_COST_PROVIDERS:
        # Local models have zero API dollar cost; fold at boundaries only under real KV-RAM pressure (>50%).
        should = ratio >= 0.50 and (fold_tokens - eff_summary) >= 4096
        return FoldDecision(should, "local_kv_pressure" if should else "local_cache_warm", eff_working, win, round(ratio, 4))

    pricing = _lookup_model_pricing(model, provider=provider)
    rate_cached = pricing["input_cached"] / 1_000_000.0
    rate_uncached = pricing["input_uncached"] / 1_000_000.0
    # Cache rewrite cost: uncached input rate (Anthropic ephemeral writes add 1.25x).
    default_write_mult = 1.25 if (provider or "").strip().lower() == "anthropic" else 1.0
    write_per_1m = pricing.get("input_cache_write", pricing["input_uncached"] * default_write_mult)
    rate_write = write_per_1m / 1_000_000.0

    if expected_calls is not None:
        k_calls = max(1.0, float(expected_calls))
    else:
        turns_rem = 3 if remaining_turns is None else max(1, int(remaining_turns))
        k_calls = max(1.0, float(turns_rem) * max(1.0, float(calls_per_turn)))

    if cache_cold is not None:
        is_cold = bool(cache_cold)
    elif idle_seconds is not None:
        is_cold = float(idle_seconds) >= get_provider_cache_ttl_seconds(provider)
    else:
        is_cold = False

    eff_distill = (
        max(0.0, float(distill_cost_usd))
        if distill_cost_usd is not None
        else estimate_distill_cost_usd(
            fold_tokens,
            est_output_tokens=summary_only,
            distiller_model=distiller_model,
            distiller_provider=distiller_provider,
        )
    )
    saved_tokens = fold_tokens - eff_summary
    if is_cold:
        # Cold boundary (TTL expired): Call 1 pays uncached either way; hops 2..k stay warm at rate_cached.
        savings = (saved_tokens * rate_uncached) + (max(0.0, k_calls - 1.0) * saved_tokens * rate_cached)
        rewrite_delta = max(0.0, rate_write - rate_uncached)
    else:
        # Warm prefix: retiring tokens would be read at rate_cached on every call; Call 1 pays write delta.
        savings = k_calls * saved_tokens * rate_cached
        rewrite_delta = max(0.0, rate_write - rate_cached)
    rewrite_cost = (eff_summary * rewrite_delta) + eff_distill
    profitable = savings > rewrite_cost
    return FoldDecision(
        should_fold=profitable,
        reason="cache_breakeven_positive" if profitable else "cache_breakeven_negative",
        working_tokens=eff_working,
        context_window=win,
        pressure_ratio=round(ratio, 4),
        est_savings_usd=round(savings, 6),
        est_rewrite_cost_usd=round(rewrite_cost, 6),
    )


def should_fold_for_physics(
    *,
    working_tokens: int,
    model: str,
    provider: str = "gemini",
    at_natural_boundary: bool = False,
    fold_tokens: int | None = None,
    est_summary_tokens: int | None = None,
    recent_tail_tokens: int = 0,
    expected_calls: float | None = None,
    remaining_turns: int | None = None,
    calls_per_turn: float = 1.0,
    observed_cached_share: float | None = None,
    cache_cold: bool | None = None,
    idle_seconds: float | None = None,
    distiller_model: str = DEFAULT_DISTILLER_MODEL,
    distiller_provider: str = "",
    distill_cost_usd: float | None = None,
    explicit_token_override: int | None = None,
    convergence_mode: str = "converged",
) -> FoldDecision:
    """Unified physics-first folding gate with Disorder/Convergence protection for discovery."""
    win = max(4096, get_model_context_window(model, provider))
    norm_conv = str(convergence_mode or "converged").strip().lower()
    ckpt_mode = "tentative" if norm_conv == "discovery" else "crystallized"
    if explicit_token_override is not None and explicit_token_override > 0:
        hit = working_tokens >= int(explicit_token_override)
        return FoldDecision(
            hit,
            "explicit_override" if hit else "below_override",
            working_tokens,
            win,
            round(working_tokens / float(win), 4),
            convergence_mode=norm_conv,
            checkpoint_mode=ckpt_mode,
        )
    if not at_natural_boundary:
        return evaluate_context_pressure(
            working_tokens, model=model, provider=provider, convergence_mode=norm_conv,
        )
    ratio = working_tokens / float(win)
    if norm_conv == "discovery" and ratio < CONTEXT_PRESSURE_RATIO:
        return FoldDecision(
            False,
            "discovery_protected_keep_warm",
            working_tokens,
            win,
            round(ratio, 4),
            convergence_mode=norm_conv,
            checkpoint_mode="tentative",
        )
    retiring = working_tokens if fold_tokens is None else int(fold_tokens)
    est_sum = est_summary_tokens if est_summary_tokens is not None else max(400, min(2500, retiring // 6))
    dec = evaluate_boundary_breakeven(
        fold_tokens=retiring,
        est_summary_tokens=est_sum,
        expected_calls=expected_calls,
        remaining_turns=remaining_turns,
        calls_per_turn=calls_per_turn,
        recent_tail_tokens=recent_tail_tokens,
        observed_cached_share=observed_cached_share,
        cache_cold=cache_cold,
        idle_seconds=idle_seconds,
        model=model,
        provider=provider,
        distiller_model=distiller_model,
        distiller_provider=distiller_provider,
        distill_cost_usd=distill_cost_usd,
        working_tokens=working_tokens,
    )
    return FoldDecision(
        should_fold=dec.should_fold,
        reason=dec.reason,
        working_tokens=dec.working_tokens,
        context_window=dec.context_window,
        pressure_ratio=dec.pressure_ratio,
        est_savings_usd=dec.est_savings_usd,
        est_rewrite_cost_usd=dec.est_rewrite_cost_usd,
        convergence_mode=norm_conv,
        checkpoint_mode=ckpt_mode,
    )


class ProgressCircuitBreaker:
    """Behavioral non-progress breaker halting identical loops, generalized cycles, error storms, and fold loops."""

    def __init__(
        self,
        *,
        max_identical_calls: int = 3,
        max_poll_identical_calls: int = 10,
        max_consecutive_errors: int = 5,
        max_fold_aborts: int = 2,
        max_unfold_recoveries_per_run: int = 2,
        poll_tools: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.max_identical_calls = max(2, int(max_identical_calls))
        self.max_poll_identical_calls = max(self.max_identical_calls + 1, int(max_poll_identical_calls))
        self.max_consecutive_errors = max(2, int(max_consecutive_errors))
        self.max_fold_aborts = max(1, int(max_fold_aborts))
        self.max_unfold_recoveries_per_run = max(1, int(max_unfold_recoveries_per_run))
        self.poll_tools: frozenset[str] = frozenset(
            str(t).strip() for t in (poll_tools or ()) if str(t).strip()
        )
        self._window_size = max(12, self.max_identical_calls * 2, (self.max_poll_identical_calls * 3) // 2 + 2)
        self._recent_events: list[tuple[str, bool]] = []
        self._consecutive_errors = 0
        self._fold_aborts = 0
        self._unfold_recoveries_total = 0
        self._unfold_recoveries_by_fold: dict[int, int] = {}
        self._recovered_stall_fingerprints: set[str] = set()
        self.last_stall_kind: str = ""
        self.last_fingerprint: str = ""

    @staticmethod
    def _fingerprint(name: str, args: dict[str, Any], result_text: str) -> str:
        args_h = hashlib.sha256(json.dumps(args or {}, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
        res_h = hashlib.sha256((result_text or "").encode("utf-8")).hexdigest()[:16]
        return f"{name}:{args_h}:{res_h}"

    def _detect_repeating_cycle(self) -> tuple[str | None, bool]:
        n_ev = len(self._recent_events)
        for period in range(2, (n_ev // 2) + 1):
            prev_ev = self._recent_events[-2 * period : -period]
            curr_ev = self._recent_events[-period:]
            prev_cycle = [fp for fp, _ in prev_ev]
            curr_cycle = [fp for fp, _ in curr_ev]
            if prev_cycle == curr_cycle and len(set(curr_cycle)) >= 2:
                if all(is_p for _, is_p in curr_ev) and all(is_p for _, is_p in prev_ev):
                    needed_reps = max(2, math.ceil(self.max_poll_identical_calls / period))
                    span = needed_reps * period
                    if n_ev < span:
                        continue
                    tail_ev = self._recent_events[-span:]
                    if not all(is_p for _, is_p in tail_ev) or any(
                        [fp for fp, _ in tail_ev[i : i + period]] != curr_cycle
                        for i in range(0, span, period)
                    ):
                        continue
                if period == 2:
                    t_a = curr_cycle[0].split(":", 1)[0]
                    t_b = curr_cycle[1].split(":", 1)[0]
                    return (
                        f"CIRCUIT_BREAKER (ping_pong_loop): Alternating repeating calls (`{t_a}` <-> "
                        f"`{t_b}`) made zero observable progress. Break the cycle and conclude or escalate.",
                        True,
                    )
                chain = " -> ".join(f"`{fp.split(':', 1)[0]}`" for fp in curr_cycle)
                return (
                    f"CIRCUIT_BREAKER (repeating_cycle): Repeating {period}-step cycle ({chain}) "
                    "made zero observable progress. Break the cycle and conclude or escalate.",
                    True,
                )
        return None, False

    def record_fold_aborted(self) -> tuple[str | None, bool]:
        """Record an aborted compaction fold; halt if repeated compaction loops occur."""
        self._fold_aborts += 1
        if self._fold_aborts >= self.max_fold_aborts:
            return (
                "CIRCUIT_BREAKER (compaction_loop): Context fold aborted repeatedly without token reduction. "
                "Stop attempting to fold and return concise verified progress.",
                True,
            )
        return None, False

    def can_attempt_unfold_recovery(self, fold_epoch: int) -> bool:
        """Return True iff one bounded post-fold unfold recovery is still permitted without oscillation."""
        if fold_epoch <= 0:
            return False
        if self._unfold_recoveries_total >= self.max_unfold_recoveries_per_run:
            return False
        if self._unfold_recoveries_by_fold.get(int(fold_epoch), 0) >= 1:
            return False
        if self.last_fingerprint and self.last_fingerprint in self._recovered_stall_fingerprints:
            return False
        return True

    def record_unfold_recovery(self, fold_epoch: int) -> None:
        """Record one targeted unfold recovery and clear the immediate stall window so the model can pivot."""
        self._unfold_recoveries_total += 1
        self._unfold_recoveries_by_fold[int(fold_epoch)] = self._unfold_recoveries_by_fold.get(int(fold_epoch), 0) + 1
        if self.last_fingerprint:
            self._recovered_stall_fingerprints.add(self.last_fingerprint)
        self._recent_events.clear()
        self._consecutive_errors = 0
        self.last_stall_kind = ""

    def record(
        self,
        name: str,
        args: dict[str, Any],
        result_text: str,
        *,
        is_error: bool,
        is_poll: bool = False,
    ) -> tuple[str | None, bool]:
        """Record one tool execution regardless of is_error; return `(message, should_halt)`."""
        effective_poll = bool(is_poll or (name in self.poll_tools)) and not is_error
        fp = self._fingerprint(name, args, result_text)
        self.last_fingerprint = fp
        self.last_stall_kind = ""
        self._recent_events.append((fp, effective_poll))
        if len(self._recent_events) > self._window_size:
            self._recent_events = self._recent_events[-self._window_size :]

        if is_error:
            self._consecutive_errors += 1
        else:
            self._consecutive_errors = 0
        ident_limit = self.max_poll_identical_calls if effective_poll else self.max_identical_calls

        # 1. Identical repeating tool call + identical outcome (bounded higher for non-error polling tools)
        tail_n = [ev_fp for ev_fp, _ in self._recent_events[-ident_limit:]]
        if len(tail_n) == ident_limit and len(set(tail_n)) == 1:
            self.last_stall_kind = "identical_loop"
            return (
                f"CIRCUIT_BREAKER (identical_loop): `{name}` repeated {ident_limit}x with identical "
                "arguments and outcome. Stop retrying the same call and change strategy or report a blocker receipt.",
                True,
            )

        # 2. General repeating cycle of period k = 2..len//2 (A->B->A->B, A->B->C->A->B->C, ...)
        cyc_msg, cyc_halt = self._detect_repeating_cycle()
        if cyc_halt:
            self.last_stall_kind = "ping_pong_loop" if (cyc_msg and "ping_pong_loop" in cyc_msg) else "repeating_cycle"
            return cyc_msg, True

        # 3. Sustained consecutive error storm across tools
        if self._consecutive_errors >= self.max_consecutive_errors:
            self.last_stall_kind = "error_storm"
            return (
                f"CIRCUIT_BREAKER (error_storm): {self._consecutive_errors} consecutive tool errors without "
                "recovery. Halt retries and return a Blocker Receipt with exact error outputs.",
                True,
            )

        # 4. Gentle warning for repeated identical poll calls below max_poll_identical_calls
        if effective_poll:
            poll_tail = [ev_fp for ev_fp, _ in self._recent_events[-self.max_identical_calls :]]
            if len(poll_tail) == self.max_identical_calls and len(set(poll_tail)) == 1:
                return (
                    f"CIRCUIT_BREAKER_WARNING (poll_in_progress): `{name}` returned unchanged status "
                    f"(will hard-halt at {ident_limit} consecutive identical polls).",
                    False,
                )
            return None, False

        # 5. Gentle warning when an identical non-poll call happens twice in a row
        if len(self._recent_events) >= 2 and self._recent_events[-1][0] == self._recent_events[-2][0]:
            return (
                f"CIRCUIT_BREAKER_WARNING (non_progress): `{name}` returned the exact same output twice in a row; "
                "vary your strategy before calling it again.",
                False,
            )
        return None, False


def format_runtime_meter(
    *,
    turn: int,
    ctx_tokens: int,
    window_tokens: int,
    cache_hit_pct: float,
    spent_usd: float,
    cap_usd: float | None = None,
    elapsed_s: float = 0.0,
) -> str:
    """Format the one-line per-hop runtime telemetry meter appended to a turn's final tool output."""
    win = max(1, int(window_tokens))
    ctx = max(0, int(ctx_tokens))
    pct = min(100.0, (ctx / float(win)) * 100.0)
    cache_pct = max(0.0, min(100.0, float(cache_hit_pct)))
    spent = max(0.0, float(spent_usd))
    elapsed = max(0.0, float(elapsed_s))
    if cap_usd is not None and float(cap_usd) > 0.0:
        spend_part = f"spend=${spent:.4f}/${float(cap_usd):.2f}"
    else:
        spend_part = f"spend=${spent:.4f}"
    return (
        f"[meter: turn={int(turn)} ctx={ctx:,}/{win:,} ({pct:.1f}%) "
        f"cache_hit={cache_pct:.1f}% {spend_part} elapsed={elapsed:.1f}s]"
    )


__all__ = [
    "CONTEXT_PRESSURE_RATIO",
    "DEFAULT_CACHE_TTL_SECONDS",
    "DEFAULT_CONTEXT_WINDOW",
    "FoldDecision",
    "MODEL_CONTEXT_WINDOWS",
    "MaskDecision",
    "PROVIDER_CACHE_TTL_SECONDS",
    "ProgressCircuitBreaker",
    "estimate_distill_cost_usd",
    "estimate_expected_remaining_calls",
    "evaluate_boundary_breakeven",
    "evaluate_context_pressure",
    "evaluate_masking_breakeven",
    "format_runtime_meter",
    "get_model_context_window",
    "get_provider_cache_ttl_seconds",
    "should_fold_for_physics",
]
