"""Token usage accounting, pricing tables, and file-locked persistent USD budget ledger."""
from __future__ import annotations

import fcntl
import inspect
import json
import math
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from stratum.fs_atomic import atomic_write_json

EventCallback = Callable[[dict[str, Any]], None]

DEFAULT_MODEL = "gemini-4-neon"
DEFAULT_DISTILLER_MODEL = "gemini-3.5-flash-lite"
DEFAULT_THINKING_LEVEL = "medium"
DEFAULT_GLOBAL_CAP_USD = 20.00
DEFAULT_RUN_MAX_USD = 1.00
DEFAULT_MAX_CONCURRENT_RUNS = 4

# Verified official Standard Paid Tier pricing (USD per 1M tokens) from Gemini API pricing docs.
# Under the Interactions API, `total_output_tokens` and `total_thought_tokens` are reported
# separately and billed as their sum at the output rate.
# Note: `gemini-4-argon` and `gemini-4-carbon` reflect Standard Paid Tier post-Dec-1, 2026
# regular rates ($4.00 / $0.20 / $20.00 per 1M tokens).
MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "gemini-4-neon": {
        "input_uncached": 3.00,
        "input_cached": 0.15,
        "output_and_thought": 15.00,
    },
    "gemini-4-hydrogen": {
        "input_uncached": 1.50,
        "input_cached": 0.075,
        "output_and_thought": 7.50,
    },
    "gemini-4-argon": {
        "input_uncached": 4.00,
        "input_cached": 0.20,
        "output_and_thought": 20.00,
    },
    "gemini-4-carbon": {
        "input_uncached": 4.00,
        "input_cached": 0.20,
        "output_and_thought": 20.00,
    },
    "gemini-3.5-flash-lite": {
        "input_uncached": 0.30,
        "input_cached": 0.03,
        "output_and_thought": 2.50,
    },
    # Anthropic Messages API standard rates (prompt cache write 1.25x, read 90-95% off)
    "claude-opus-5-5": {
        "input_uncached": 4.00,
        "input_cached": 0.20,
        "input_cache_write": 5.00,
        "output_and_thought": 20.00,
    },
    "claude-sonnet-5-5": {
        "input_uncached": 2.00,
        "input_cached": 0.20,
        "input_cache_write": 2.50,
        "output_and_thought": 10.00,
    },
    "claude-haiku-5-5": {
        "input_uncached": 0.10,
        "input_cached": 0.01,
        "input_cache_write": 0.125,
        "output_and_thought": 0.50,
    },
    "claude-opus-4-6": {
        "input_uncached": 5.00,
        "input_cached": 0.50,
        "input_cache_write": 6.25,
        "output_and_thought": 25.00,
    },
    "claude-sonnet-4-6": {
        "input_uncached": 3.00,
        "input_cached": 0.30,
        "input_cache_write": 3.75,
        "output_and_thought": 15.00,
    },
    "claude-sonnet-4-5": {
        "input_uncached": 3.00,
        "input_cached": 0.30,
        "input_cache_write": 3.75,
        "output_and_thought": 15.00,
    },
    "claude-haiku-4-5": {
        "input_uncached": 1.00,
        "input_cached": 0.10,
        "input_cache_write": 1.25,
        "output_and_thought": 5.00,
    },
    "claude-opus-4-1": {
        "input_uncached": 15.00,
        "input_cached": 1.50,
        "input_cache_write": 18.75,
        "output_and_thought": 75.00,
    },
    # OpenAI Chat Completions standard rates
    "gpt-4.1": {
        "input_uncached": 2.00,
        "input_cached": 0.50,
        "output_and_thought": 8.00,
    },
    "gpt-4.1-mini": {
        "input_uncached": 0.40,
        "input_cached": 0.10,
        "output_and_thought": 1.60,
    },
    "gpt-4o": {
        "input_uncached": 2.50,
        "input_cached": 1.25,
        "output_and_thought": 10.00,
    },
    "gpt-4o-mini": {
        "input_uncached": 0.15,
        "input_cached": 0.075,
        "output_and_thought": 0.60,
    },
}

_LOCAL_ZERO_COST_PROVIDERS = frozenset({"ollama", "lmstudio"})


class BudgetExceededError(RuntimeError):
    """Raised when either a per-run or persistent global USD spending ceiling is reached."""


@dataclass
class TokenUsage:
    total_input_tokens: int = 0
    total_cached_tokens: int = 0
    total_output_tokens: int = 0
    total_thought_tokens: int = 0
    total_tokens: int = 0
    cache_creation_tokens: int = 0

    @classmethod
    def from_api_usage(cls, raw: Any) -> "TokenUsage":
        if raw is None:
            return cls()
        if isinstance(raw, dict):
            getter = raw.get
        else:
            getter = lambda k, default=0: getattr(raw, k, default)
        return cls(
            total_input_tokens=int(getter("total_input_tokens", 0) or 0),
            total_cached_tokens=int(getter("total_cached_tokens", 0) or 0),
            total_output_tokens=int(getter("total_output_tokens", 0) or 0),
            total_thought_tokens=int(getter("total_thought_tokens", 0) or 0),
            total_tokens=int(getter("total_tokens", 0) or 0),
            cache_creation_tokens=int(getter("cache_creation_tokens", 0) or 0),
        )


@dataclass
class LLMCallResponse:
    steps: list[dict[str, Any]]
    usage: TokenUsage
    wall_ms: float
    ttft_ms: float | None = None
    status: str = "completed"


class InteractionsBackend(Protocol):
    """Protocol shared by live GeminiInteractionsClient, BudgetedBackend, and offline fakes."""

    def create_interaction(
        self,
        *,
        model: str,
        system_instruction: str,
        tools: list[dict[str, Any]],
        input_steps: list[dict[str, Any]],
        thinking_level: str = DEFAULT_THINKING_LEVEL,
        stream: bool = False,
    ) -> LLMCallResponse: ...


def emit_event(on_event: EventCallback | None, event_type: str, **payload: Any) -> None:
    """Safely invoke an optional streaming event callback."""
    if on_event is not None:
        on_event({"type": event_type, **payload})


def _backend_accepts_kwarg(backend: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(backend.create_interaction)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Could not inspect create_interaction signature: {exc}") from exc
    if kwarg_name in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _backend_accepts_on_event(backend: Any) -> bool:
    return _backend_accepts_kwarg(backend, "on_event")


def call_backend_interaction(
    backend: InteractionsBackend,
    *,
    model: str,
    system_instruction: str,
    tools: list[dict[str, Any]],
    input_steps: list[dict[str, Any]],
    thinking_level: str = DEFAULT_THINKING_LEVEL,
    stream: bool = False,
    on_event: EventCallback | None = None,
    max_output_tokens: int | None = None,
) -> LLMCallResponse:
    """Invoke `backend.create_interaction` forwarding optional kwargs only when supported."""
    kwargs: dict[str, Any] = {
        "model": model,
        "system_instruction": system_instruction,
        "tools": tools,
        "input_steps": input_steps,
        "thinking_level": thinking_level,
        "stream": stream,
    }
    if on_event is not None and _backend_accepts_kwarg(backend, "on_event"):
        kwargs["on_event"] = on_event
    if max_output_tokens is not None and _backend_accepts_kwarg(backend, "max_output_tokens"):
        kwargs["max_output_tokens"] = int(max_output_tokens)
    return backend.create_interaction(**kwargs)



def _lookup_model_pricing(model: str, *, provider: str = "") -> dict[str, float]:
    pid = (provider or "").strip().lower()
    if pid in _LOCAL_ZERO_COST_PROVIDERS:
        return {"input_uncached": 0.0, "input_cached": 0.0, "input_cache_write": 0.0, "output_and_thought": 0.0}
    m = (model or "").strip()
    if m in MODEL_PRICING_PER_1M:
        return MODEL_PRICING_PER_1M[m]
    m_low = m.lower()
    if ":" in m_low or m_low.startswith("local-"):
        return {"input_uncached": 0.0, "input_cached": 0.0, "input_cache_write": 0.0, "output_and_thought": 0.0}
    bare = m_low.split("/", 1)[-1]
    if bare in MODEL_PRICING_PER_1M:
        return MODEL_PRICING_PER_1M[bare]
    for known in sorted(MODEL_PRICING_PER_1M, key=len, reverse=True):
        if bare.startswith(known):
            return MODEL_PRICING_PER_1M[known]
    if pid == "anthropic" or bare.startswith("claude"):
        if "opus" in bare:
            return MODEL_PRICING_PER_1M["claude-opus-5-5"]
        if "haiku" in bare:
            return MODEL_PRICING_PER_1M["claude-haiku-5-5"]
        return MODEL_PRICING_PER_1M["claude-sonnet-5-5"]
    return MODEL_PRICING_PER_1M[DEFAULT_MODEL]


def calculate_cost_usd(usage: TokenUsage, model: str = DEFAULT_MODEL, *, provider: str = "") -> float:
    """Calculate Standard Paid Tier USD cost (or $0.00 for local Ollama/LM Studio models)."""
    rates = _lookup_model_pricing(model, provider=provider)
    cached = max(0, min(usage.total_cached_tokens, usage.total_input_tokens))
    cache_write = max(0, min(usage.cache_creation_tokens, max(0, usage.total_input_tokens - cached)))
    uncached = max(0, usage.total_input_tokens - cached - cache_write)
    write_rate = rates.get("input_cache_write", rates["input_uncached"] * 1.25)
    out_and_thought = max(0, usage.total_output_tokens) + max(0, usage.total_thought_tokens)
    return (
        uncached * rates["input_uncached"]
        + cached * rates["input_cached"]
        + cache_write * write_rate
        + out_and_thought * rates["output_and_thought"]
    ) / 1_000_000.0



class BudgetLedger:
    """File-locked atomic persistent spend ledger enforcing per-run and global USD ceilings.

    Ensures cumulative API spend across all runs and sidecar distillers never exceeds
    `global_cap_usd` (default $20.00).
    """

    def __init__(
        self,
        ledger_path: Path | str = Path("budget_ledger.json"),
        *,
        global_cap_usd: float = DEFAULT_GLOBAL_CAP_USD,
    ) -> None:
        self.path = Path(ledger_path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.global_cap_usd = float(global_cap_usd)

    def _empty_state(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "global_cap_usd": round(self.global_cap_usd, 6),
            "total_spent_usd": 0.0,
            "run_totals": {},
            "reservations": {},
            "entries": [],
        }

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.path.is_file():
            return self._empty_state()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return self._empty_state()
        raw.setdefault("schema_version", 1)
        raw.setdefault("total_spent_usd", 0.0)
        raw.setdefault("run_totals", {})
        raw.setdefault("reservations", {})
        raw.setdefault("entries", [])
        raw["global_cap_usd"] = round(self.global_cap_usd, 6)
        return raw

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        atomic_write_json(self.path, data)

    def _with_lock(self, fn: Any) -> Any:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                return fn()
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _reserved_totals(self, state: dict[str, Any], run_id: str | None = None) -> tuple[float, float, set[str]]:
        reservations = state.get("reservations") or {}
        total_res = 0.0
        run_res = 0.0
        active_runs: set[str] = set()
        for entry in reservations.values():
            if not isinstance(entry, dict):
                continue
            amt = max(0.0, float(entry.get("amount_usd", 0.0)))
            rid = str(entry.get("run_id", ""))
            total_res += amt
            if rid:
                active_runs.add(rid)
                if run_id is not None and rid == run_id:
                    run_res += amt
        return total_res, run_res, active_runs

    def status(self) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            state = self._read_unlocked()
            total = float(state.get("total_spent_usd", 0.0))
            total_res, _run_res, active_runs = self._reserved_totals(state)
            return {
                "ledger_path": str(self.path),
                "global_cap_usd": round(self.global_cap_usd, 6),
                "total_spent_usd": round(total, 6),
                "reserved_usd": round(total_res, 6),
                "active_reserved_runs": len(active_runs),
                "remaining_global_usd": round(max(0.0, self.global_cap_usd - total - total_res), 6),
                "run_count": len(state.get("run_totals", {})),
                "entry_count": len(state.get("entries", [])),
                "run_totals": dict(state.get("run_totals", {})),
                "recent_entries": list(state.get("entries", []))[-10:],
            }

        return self._with_lock(_op)

    def check_budget(
        self,
        *,
        run_id: str,
        run_max_usd: float,
        estimated_cost_usd: float = 0.0,
    ) -> dict[str, float]:
        """Atomically verify both per-run and global ceilings before an API call."""
        est = max(0.0, float(estimated_cost_usd))

        def _op() -> dict[str, float]:
            state = self._read_unlocked()
            total_spent = float(state.get("total_spent_usd", 0.0))
            run_spent = float(state.get("run_totals", {}).get(run_id, 0.0))
            total_res, run_res, _ = self._reserved_totals(state, run_id)
            eff_total = total_spent + total_res
            eff_run = run_spent + run_res

            if self.global_cap_usd <= 0.0 or eff_total >= self.global_cap_usd or (eff_total + est) > self.global_cap_usd:
                raise BudgetExceededError(
                    f"Global USD cap reached: spent=${total_spent:.6f}, reserved=${total_res:.6f}, "
                    f"est_next=${est:.6f}, global_cap=${self.global_cap_usd:.2f}"
                )
            if run_max_usd <= 0.0 or eff_run >= run_max_usd or (eff_run + est) > run_max_usd:
                raise BudgetExceededError(
                    f"Per-run USD cap reached for run={run_id!r}: spent=${run_spent:.6f}, "
                    f"reserved=${run_res:.6f}, est_next=${est:.6f}, run_max=${run_max_usd:.2f}"
                )
            return {
                "total_spent_usd": round(total_spent, 6),
                "run_spent_usd": round(run_spent, 6),
                "remaining_global_usd": round(max(0.0, self.global_cap_usd - eff_total), 6),
                "remaining_run_usd": round(max(0.0, run_max_usd - eff_run), 6),
            }

        return self._with_lock(_op)

    def reserve_budget(
        self,
        *,
        run_id: str,
        node_id: str = "",
        run_max_usd: float,
        reserve_usd: float,
        max_concurrent_runs: int = DEFAULT_MAX_CONCURRENT_RUNS,
    ) -> dict[str, Any]:
        """Atomically reserve USD headroom under file lock to prevent parallel overspend races."""
        amt = max(0.0, float(reserve_usd))
        res_id = f"res_{uuid.uuid4().hex[:12]}"

        def _op() -> dict[str, Any]:
            state = self._read_unlocked()
            total_spent = float(state.get("total_spent_usd", 0.0))
            run_spent = float(state.get("run_totals", {}).get(run_id, 0.0))
            total_res, run_res, active_runs = self._reserved_totals(state, run_id)

            if run_id not in active_runs and len(active_runs) >= int(max_concurrent_runs):
                raise BudgetExceededError(
                    f"Max concurrent budgeted runs ({max_concurrent_runs}) reached."
                )
            eff_total = total_spent + total_res
            eff_run = run_spent + run_res
            if self.global_cap_usd <= 0.0 or eff_total >= self.global_cap_usd or (eff_total + amt) > self.global_cap_usd:
                raise BudgetExceededError(
                    f"Global USD cap reached: spent=${total_spent:.6f}, reserved=${total_res:.6f}, "
                    f"reserve=${amt:.6f}, global_cap=${self.global_cap_usd:.2f}"
                )
            if run_max_usd <= 0.0 or eff_run >= run_max_usd or (eff_run + amt) > run_max_usd:
                raise BudgetExceededError(
                    f"Per-run USD cap reached for run={run_id!r}: spent=${run_spent:.6f}, "
                    f"reserved=${run_res:.6f}, reserve=${amt:.6f}, run_max=${run_max_usd:.2f}"
                )

            reservations = dict(state.get("reservations") or {})
            reservations[res_id] = {
                "run_id": run_id,
                "node_id": node_id,
                "amount_usd": round(amt, 6),
                "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            state["reservations"] = reservations
            self._write_unlocked(state)
            return {
                "reservation_id": res_id,
                "reserved_usd": round(amt, 6),
                "remaining_global_usd": round(max(0.0, self.global_cap_usd - eff_total - amt), 6),
                "remaining_run_usd": round(max(0.0, run_max_usd - eff_run - amt), 6),
            }

        return self._with_lock(_op)

    def settle_reservation(
        self,
        reservation_id: str,
        *,
        run_id: str,
        model: str = DEFAULT_MODEL,
        role: str = "primary",
        provider: str = "",
        usage: TokenUsage | None = None,
        actual_cost_usd: float = 0.0,
        record_entry: bool = True,
    ) -> dict[str, float]:
        """Atomically release a reservation and commit actual call spend (or $0 on abort)."""
        spend = max(0.0, float(actual_cost_usd))

        def _op() -> dict[str, float]:
            state = self._read_unlocked()
            reservations = dict(state.get("reservations") or {})
            reservations.pop(reservation_id, None)
            state["reservations"] = reservations

            total_spent = float(state.get("total_spent_usd", 0.0))
            run_totals = dict(state.get("run_totals", {}))
            run_spent = float(run_totals.get(run_id, 0.0))

            if record_entry:
                u = usage or TokenUsage()
                total_spent = round(total_spent + spend, 6)
                run_spent = round(run_spent + spend, 6)
                run_totals[run_id] = run_spent
                entries = list(state.get("entries", []))
                rec: dict[str, Any] = {
                    "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "run_id": run_id,
                    "model": model,
                    "role": role,
                    "input_tokens": u.total_input_tokens,
                    "cached_tokens": u.total_cached_tokens,
                    "output_tokens": u.total_output_tokens,
                    "thought_tokens": u.total_thought_tokens,
                    "cost_usd": round(spend, 6),
                }
                if provider:
                    rec["provider"] = provider
                if u.cache_creation_tokens > 0:
                    rec["cache_creation_tokens"] = u.cache_creation_tokens
                entries.append(rec)
                state["total_spent_usd"] = total_spent
                state["run_totals"] = run_totals
                state["entries"] = entries

            state["global_cap_usd"] = round(self.global_cap_usd, 6)
            self._write_unlocked(state)
            total_res, _, _ = self._reserved_totals(state)
            return {
                "total_spent_usd": round(total_spent, 6),
                "run_spent_usd": round(run_spent, 6),
                "remaining_global_usd": round(max(0.0, self.global_cap_usd - total_spent - total_res), 6),
            }

        return self._with_lock(_op)

    def record_spend(
        self,
        *,
        run_id: str,
        model: str,
        role: str,
        usage: TokenUsage,
        cost_usd: float,
    ) -> dict[str, float]:
        """Atomically append a completed call's spend to `budget_ledger.json`."""
        spend = max(0.0, float(cost_usd))

        def _op() -> dict[str, float]:
            state = self._read_unlocked()
            total_spent = round(float(state.get("total_spent_usd", 0.0)) + spend, 6)
            run_totals = dict(state.get("run_totals", {}))
            run_spent = round(float(run_totals.get(run_id, 0.0)) + spend, 6)
            run_totals[run_id] = run_spent

            entries = list(state.get("entries", []))
            entries.append({
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "run_id": run_id,
                "model": model,
                "role": role,
                "input_tokens": usage.total_input_tokens,
                "cached_tokens": usage.total_cached_tokens,
                "output_tokens": usage.total_output_tokens,
                "thought_tokens": usage.total_thought_tokens,
                "cost_usd": round(spend, 6),
            })

            state["total_spent_usd"] = total_spent
            state["run_totals"] = run_totals
            state["entries"] = entries
            state["global_cap_usd"] = round(self.global_cap_usd, 6)
            self._write_unlocked(state)
            return {
                "total_spent_usd": total_spent,
                "run_spent_usd": run_spent,
                "remaining_global_usd": round(max(0.0, self.global_cap_usd - total_spent), 6),
            }

        return self._with_lock(_op)


class BudgetedBackend:
    """Wraps any InteractionsBackend with strict pre-call and post-call BudgetLedger enforcement."""

    def __init__(
        self,
        backend: InteractionsBackend,
        *,
        ledger: BudgetLedger,
        run_id: str,
        run_max_usd: float = DEFAULT_RUN_MAX_USD,
        role: str = "primary",
        provider: str = "",
    ) -> None:
        self._backend = backend
        self.ledger = ledger
        self.run_id = run_id
        self.run_max_usd = float(run_max_usd)
        self.role = role
        self.provider = (provider or str(getattr(backend, "provider_id", "") or "")).strip().lower()

    def _estimate_minimum_input_cost(
        self,
        *,
        model: str,
        system_instruction: str,
        tools: list[dict[str, Any]],
        input_steps: list[dict[str, Any]],
    ) -> float:
        from stratum.media import estimate_media_block_tokens

        text_chars = len(system_instruction) + len(json.dumps(tools))
        media_tokens = 0
        for st in input_steps:
            if isinstance(st, dict) and isinstance(st.get("content"), list):
                for item in st["content"]:
                    if isinstance(item, dict) and item.get("type") in ("image", "document"):
                        media_tokens += estimate_media_block_tokens(item)
                    else:
                        text_chars += len(json.dumps(item))
            else:
                text_chars += len(json.dumps(st))
        est_input_tokens = math.ceil(text_chars / 4) + media_tokens
        rates = _lookup_model_pricing(model, provider=self.provider)
        # Use conservative floor for pre-flight check so huge payloads cannot slip past cap.
        return (est_input_tokens * rates["input_cached"]) / 1_000_000.0

    def budget_utilization(self) -> tuple[float, float, float]:
        """Return `(max_ratio, spent_usd, cap_usd)` across active run and global USD caps."""
        st = self.ledger.status()
        g_spent = float(st.get("total_spent_usd", 0.0))
        g_cap = float(st.get("global_cap_usd", self.ledger.global_cap_usd))
        r_spent = float((st.get("run_totals") or {}).get(self.run_id, 0.0))
        r_cap = float(self.run_max_usd)
        g_ratio = (g_spent / g_cap) if g_cap > 0.0 else 0.0
        r_ratio = (r_spent / r_cap) if r_cap > 0.0 else 0.0
        if r_ratio >= g_ratio:
            return r_ratio, r_spent, r_cap
        return g_ratio, g_spent, g_cap

    def _compute_clamped_max_output_tokens(
        self,
        *,
        model: str,
        thinking_level: str,
        res_info: dict[str, Any],
        requested_max_output_tokens: int | None,
    ) -> int | None:
        """Clamp per-call `max_output_tokens` to remaining USD headroom so 1 decode cannot overshoot cap."""
        rates = _lookup_model_pricing(model, provider=self.provider)
        rate_out = float(rates.get("output_and_thought", 0.0))
        if rate_out <= 0.0:
            return requested_max_output_tokens
        rem_usd = min(
            float(res_info.get("remaining_global_usd", 0.0)),
            float(res_info.get("remaining_run_usd", 0.0)),
        )
        affordable = max(512, int((max(0.0, rem_usd) / rate_out) * 1_000_000))
        if requested_max_output_tokens is not None and int(requested_max_output_tokens) > 0:
            baseline = int(requested_max_output_tokens)
        elif str(thinking_level or "").strip().lower() in ("high", "xhigh"):
            baseline = 262144
        else:
            baseline = 65536
        if affordable < baseline:
            return affordable
        return requested_max_output_tokens

    def create_interaction(
        self,
        *,
        model: str,
        system_instruction: str,
        tools: list[dict[str, Any]],
        input_steps: list[dict[str, Any]],
        thinking_level: str = DEFAULT_THINKING_LEVEL,
        stream: bool = False,
        on_event: EventCallback | None = None,
        max_output_tokens: int | None = None,
    ) -> LLMCallResponse:
        est_floor = self._estimate_minimum_input_cost(
            model=model,
            system_instruction=system_instruction,
            tools=tools,
            input_steps=input_steps,
        )
        res_info = self.ledger.reserve_budget(
            run_id=self.run_id,
            run_max_usd=self.run_max_usd,
            reserve_usd=est_floor,
        )
        clamped_max_out = self._compute_clamped_max_output_tokens(
            model=model,
            thinking_level=thinking_level,
            res_info=res_info,
            requested_max_output_tokens=max_output_tokens,
        )
        res_id = str(res_info["reservation_id"])
        settled = False
        try:
            resp = call_backend_interaction(
                self._backend,
                model=model,
                system_instruction=system_instruction,
                tools=tools,
                input_steps=input_steps,
                thinking_level=thinking_level,
                stream=stream,
                on_event=on_event,
                max_output_tokens=clamped_max_out,
            )
            cost = calculate_cost_usd(resp.usage, model=model, provider=self.provider)
            self.ledger.settle_reservation(
                res_id,
                run_id=self.run_id,
                model=model,
                role=self.role,
                provider=self.provider,
                usage=resp.usage,
                actual_cost_usd=cost,
                record_entry=True,
            )
            settled = True
            return resp
        finally:
            if not settled:
                self.ledger.settle_reservation(
                    res_id,
                    run_id=self.run_id,
                    model=model,
                    role=self.role,
                    provider=self.provider,
                    actual_cost_usd=0.0,
                    record_entry=False,
                )
