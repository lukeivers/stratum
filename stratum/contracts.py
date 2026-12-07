"""Shared Stratum contracts (deep L0 module: StackNode, constraints, SSE, approvals, steering, timings, plans)."""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import math
import queue
import re
import secrets
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import IntEnum
from typing import Any, Literal

from stratum.security import (
    SECRET_SCRUB_RE,
    has_bidi_or_invisible,
    strip_bidi_and_control,
)

logger = logging.getLogger(__name__)


class TrustTier(IntEnum):
    """Monotonic 4-tier provenance & taint hierarchy for StackNode isolation."""

    T0_HARNESS = 0
    T1_HUMAN_DIRECT = 1
    T2_LOCAL_WORKSPACE = 2
    T3_EXTERNAL_UNTRUSTED = 3


def now_iso_utc(dt: datetime | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string."""
    ref = (dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return ref.strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_approval_nonce(argv: tuple[str, ...] | list[str], cwd: str, diff_preview: str) -> str:
    """Compute a single-use cryptographic binding token over canonical argv + cwd + diff."""
    salt = secrets.token_hex(6)
    payload = json.dumps({"argv": list(argv), "cwd": cwd, "diff": diff_preview, "salt": salt}, sort_keys=True)
    return f"apn_{salt}_{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]}"


_SHARED_PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key_or_token", SECRET_SCRUB_RE),
    ("local_home_path", re.compile(r"(?:/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+)")),
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("ssn_or_card", re.compile(r"\b(?:\d{3}-\d{2}-\d{4}|(?:\d{4}[-\s]?){3}\d{4})\b")),
)


def make_nonce_envelope(
    tag: str,
    body: str,
    *,
    attrs: dict[str, str] | None = None,
    prefix: str = "d",
) -> str:
    """Wrap untrusted text in a per-call randomized-nonce XML-style envelope defeating tag breakout."""
    nonce = f"{prefix}_{secrets.token_hex(8)}"
    safe_body = (body or "").replace(nonce, "[redacted_nonce]")
    safe_body = re.sub(rf"</\s*{re.escape(tag)}\b", f"&lt;/{tag}", safe_body, flags=re.IGNORECASE)
    attr_parts = [f'{k}="{strip_bidi_and_control(str(v)).replace(chr(34), chr(39))}"' for k, v in (attrs or {}).items()]
    attr_parts.append(f'nonce="{nonce}"')
    attr_str = " ".join(attr_parts)
    return f"<{tag} {attr_str}>\n{safe_body.strip()}\n</{tag} nonce=\"{nonce}\">"


def validate_privacy_scrub(query: str, urls: list[str] | None = None) -> list[str]:
    """Return privacy violations if query or URLs contain secrets, emails, or local home paths."""
    violations: list[str] = []
    text = (query or "").strip()
    if not text:
        violations.append("Search query must not be empty.")
        return violations
    for label, rx in _SHARED_PRIVACY_PATTERNS:
        if rx.search(text):
            violations.append(f"Query rejected by privacy scrubber ({label}). Strip personal/secret data first.")
    for raw_url in (urls or []):
        u = str(raw_url).strip()
        if not u.startswith("https://"):
            violations.append(f"Only public https:// URLs are allowed in web_search: {u!r}")
        for label, rx in _SHARED_PRIVACY_PATTERNS:
            if rx.search(u):
                violations.append(f"URL rejected by privacy scrubber ({label}).")
    return violations


def _estimate_json_tokens(obj: Any) -> int:
    raw = json.dumps(obj, ensure_ascii=False)
    return math.ceil(len(raw) / 4) if raw else 0


# ---------------------------------------------------------------------------
# 1. Composable StackNode & Lineage Contracts
# ---------------------------------------------------------------------------

_SCOPE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_/-]{0,47}$")


def is_valid_scope_slug(raw: str) -> bool:
    """Return True for any clean normalized domain/constraint scope slug."""
    return bool(_SCOPE_SLUG_RE.match((raw or "").strip().lower()))


def normalize_scope_slug(raw: str, *, fallback: str = "topic") -> str:
    """Normalize any open scope label into a clean slug (preserving hierarchical `/` or `_`)."""
    clean = re.sub(r"[^a-z0-9_/-]+", "_", (raw or "").strip().lower()).strip("_/-")
    if clean and _SCOPE_SLUG_RE.match(clean):
        return clean
    return fallback


@dataclass(frozen=True)
class ConstraintRecord:
    """Scoped, evidence-linked rule shared across nodes or topics."""

    constraint_id: str
    text: str
    source_node_id: str
    turn_id: int
    scope: str = "topic"
    status: Literal["active", "provisional", "superseded", "conflict", "quarantined_untrusted"] = "active"
    provenance: TrustTier = TrustTier.T1_HUMAN_DIRECT
    valid_from: str = ""
    valid_to: str | None = None
    superseded_by: str | None = None
    source_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "constraint_id": self.constraint_id,
            "text": self.text,
            "source_node_id": self.source_node_id,
            "turn_id": self.turn_id,
            "scope": self.scope,
            "status": self.status,
            "provenance": int(self.provenance),
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "superseded_by": self.superseded_by,
            "source_sha256": self.source_sha256,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ConstraintRecord":
        scope = normalize_scope_slug(str(data.get("scope", "topic")), fallback="topic")
        raw_status = str(data.get("status", "active"))
        status: Any = raw_status if raw_status in ("active", "provisional", "superseded", "conflict", "quarantined_untrusted") else "active"
        raw_prov = int(data.get("provenance", int(TrustTier.T1_HUMAN_DIRECT)))
        prov = TrustTier(max(0, min(3, raw_prov)))
        return cls(
            constraint_id=str(data.get("constraint_id") or f"c_{uuid.uuid4().hex[:8]}"),
            text=str(data.get("text", "")),
            source_node_id=str(data.get("source_node_id") or data.get("topic_id") or "general"),
            turn_id=int(data.get("turn_id", 0)),
            scope=scope,
            status=status,
            provenance=prov,
            valid_from=str(data.get("valid_from") or ""),
            valid_to=data.get("valid_to"),
            superseded_by=data.get("superseded_by"),
            source_sha256=data.get("source_sha256"),
        )


@dataclass(frozen=True)
class HandbackReceipt:
    """Compact verified receipt emitted when a child node folds back into a parent."""

    source_node_id: str
    relation: str
    status: Literal["completed", "partial", "cancelled", "blocked", "failed"]
    summary_5_section: str
    artifacts_modified: tuple[str, ...] = ()
    proposed_constraints: tuple[ConstraintRecord, ...] = ()
    test_verdicts: tuple[str, ...] = ()
    cost_usd: float = 0.0
    trace_path: str = ""
    provenance: TrustTier = TrustTier.T2_LOCAL_WORKSPACE

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_node_id": self.source_node_id,
            "relation": self.relation,
            "status": self.status,
            "summary_5_section": self.summary_5_section,
            "artifacts_modified": list(self.artifacts_modified),
            "proposed_constraints": [c.to_dict() for c in self.proposed_constraints],
            "test_verdicts": list(self.test_verdicts),
            "cost_usd": round(self.cost_usd, 6),
            "trace_path": self.trace_path,
            "provenance": int(self.provenance),
        }


@dataclass
class StackNode:
    """Unified composable primitive for topics, branches, and worker nodes."""

    node_id: str
    title: str
    parent_ids: tuple[str, ...] = ()
    relation: Literal["root", "fork", "merge", "delegate", "relay_stage"] = "root"
    visibility: Literal["ephemeral", "inline", "subagent", "thread"] = "inline"
    role: Literal["topic", "explorer", "worker", "verifier", "reviewer"] = "topic"
    status: Literal["active", "running", "folded", "archived"] = "active"
    unanchored: bool = False
    pack_slug: str = "permanent_ops"
    tools_mode: Literal["none", "readonly", "full"] = "full"
    write_scope: Literal["readonly", "shared_leased"] = "shared_leased"
    auto_fold_back: bool = False
    budget_cap_usd: float = 1.00
    turn_count: int = 0
    fold_count: int = 0
    keywords: list[str] = field(default_factory=list)
    pinned_to_index: bool = False
    needs_refold: bool = False
    taint_level: TrustTier = TrustTier.T1_HUMAN_DIRECT
    taint_sources: list[str] = field(default_factory=list)
    seed_steps: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: list[str] = field(default_factory=list)
    contact_map: dict[str, Any] = field(default_factory=dict)
    verified_units: list[dict[str, Any]] = field(default_factory=list)
    fold_archives: list[dict[str, Any]] = field(default_factory=list)
    read_ledger: dict[str, dict[str, Any]] = field(default_factory=dict)
    modified_files: list[str] = field(default_factory=list)
    pinned_constraints: list[ConstraintRecord] = field(default_factory=list)
    unresolved_conflicts: list[dict[str, Any]] = field(default_factory=list)
    taint_crossing_notice: str = ""
    attached_note_ids: list[str] = field(default_factory=list)
    domain_scope: str = "general"
    ephemeral: bool = False
    last_input_tokens: int = 0
    last_cached_tokens: int = 0
    base_overhead_tokens: int = 0
    observed_input_tokens: int = 0
    observed_cached_tokens: int = 0
    observed_cacheable_tokens: int = 0
    observed_prefix_cached_tokens: int = 0
    observed_model_calls: int = 0
    next_trace_seq: int = 0
    last_active_at: str = field(default_factory=now_iso_utc)

    def escalate_taint(self, tier: TrustTier | int, source: str = "") -> TrustTier:
        """Monotonically raise node taint_level (never decays silently)."""
        next_tier = TrustTier(max(int(self.taint_level), max(0, min(3, int(tier)))))
        self.taint_level = next_tier
        clean_src = strip_bidi_and_control(source).strip()[:120]
        if clean_src and clean_src not in self.taint_sources:
            self.taint_sources.append(clean_src)
        return self.taint_level

    @property
    def pinned_facts(self) -> list[str]:
        """Derived read-only view of active pinned constraint texts (single source of truth)."""
        return [c.text for c in self.pinned_constraints if c.status == "active"]

    def add_pinned_constraint(
        self,
        text: str,
        *,
        turn_id: int = 0,
        scope: str = "topic",
        status: Literal["active", "provisional", "superseded", "conflict", "quarantined_untrusted"] = "active",
        provenance: TrustTier = TrustTier.T1_HUMAN_DIRECT,
        constraint_id: str | None = None,
    ) -> ConstraintRecord | None:
        """Append a deduplicated ConstraintRecord into `pinned_constraints`."""
        clean = (text or "").strip()
        if not clean:
            return None
        if any(c.text.strip().lower() == clean.lower() and c.status == status for c in self.pinned_constraints):
            return None
        rec = ConstraintRecord(
            constraint_id=constraint_id or f"c_{uuid.uuid4().hex[:8]}",
            text=clean,
            source_node_id=self.node_id,
            turn_id=turn_id,
            scope=normalize_scope_slug(scope, fallback="topic"),
            status=status,
            provenance=provenance,
            valid_from=now_iso_utc(),
        )
        self.pinned_constraints.append(rec)
        return rec

    @property
    def index_visible(self) -> bool:
        """Left Index visibility: active non-ephemeral topics (`turn_count >= 1`) show immediately; ephemeral Relay stages stay hidden."""
        if self.relation == "relay_stage" and self.visibility == "ephemeral":
            return False
        if self.visibility == "ephemeral" or self.ephemeral:
            return False
        return (
            self.visibility == "thread"
            or self.pinned_to_index
            or self.status == "running"
            or self.turn_count >= 1
            or bool(self.modified_files)
            or bool(self.pinned_constraints)
        )

    def est_active_tokens(self) -> int:
        return _estimate_json_tokens(self.seed_steps) + _estimate_json_tokens(self.steps)

    def est_steps_tokens(self) -> int:
        return _estimate_json_tokens(self.steps)

    def active_working_tokens(self) -> int:
        """Return provider-measured working context tokens when available, else char/4 estimate."""
        if self.last_input_tokens > 0:
            return int(self.last_input_tokens)
        return self.est_active_tokens()

    def active_foldable_tokens(self) -> int:
        """Return provider-measured foldable `steps` tokens (excluding fixed prefix overhead) when available."""
        if self.last_input_tokens > 0:
            if self.base_overhead_tokens > 0 and self.last_input_tokens > self.base_overhead_tokens:
                return int(self.last_input_tokens - self.base_overhead_tokens)
            return int(self.last_input_tokens)
        return self.est_steps_tokens() if self.steps else self.est_active_tokens()

    def observed_cached_share(self) -> float | None:
        """Return observed prefix KV-cache hit share in [0.0, 1.0], or None before first warm measurement."""
        if self.observed_cacheable_tokens > 0:
            return max(0.0, min(1.0, self.observed_prefix_cached_tokens / float(self.observed_cacheable_tokens)))
        if self.observed_input_tokens > 0 and self.observed_cached_tokens > 0:
            return max(0.0, min(1.0, self.observed_cached_tokens / float(self.observed_input_tokens)))
        if self.last_input_tokens > 0 and self.last_cached_tokens > 0:
            return max(0.0, min(1.0, self.last_cached_tokens / float(self.last_input_tokens)))
        return None

    def record_provider_usage(
        self,
        *,
        last_input_tokens: int = 0,
        last_cached_tokens: int = 0,
        total_input_tokens: int = 0,
        total_cached_tokens: int = 0,
        cacheable_tokens: int = 0,
        prefix_cached_tokens: int = 0,
        model_calls: int = 0,
        base_overhead_tokens: int | None = None,
    ) -> None:
        """Update measured provider token usage, prefix cache retention, and call-count telemetry."""
        if last_input_tokens > 0:
            self.last_input_tokens = int(last_input_tokens)
            self.last_cached_tokens = max(0, min(int(last_cached_tokens), self.last_input_tokens))
        if base_overhead_tokens is not None and int(base_overhead_tokens) > 0:
            self.base_overhead_tokens = int(base_overhead_tokens)
        if total_input_tokens > 0:
            self.observed_input_tokens += int(total_input_tokens)
            self.observed_cached_tokens += max(0, min(int(total_cached_tokens), int(total_input_tokens)))
        if cacheable_tokens > 0:
            self.observed_cacheable_tokens += int(cacheable_tokens)
            self.observed_prefix_cached_tokens += max(0, min(int(prefix_cached_tokens), int(cacheable_tokens)))
        if model_calls > 0:
            self.observed_model_calls += int(model_calls)

    def reset_measured_working_tokens(self) -> None:
        """Clear stale working-token measurement after a fold replaces `steps`."""
        self.last_input_tokens = 0
        self.last_cached_tokens = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "title": self.title,
            "parent_ids": list(self.parent_ids),
            "relation": self.relation,
            "visibility": self.visibility,
            "role": self.role,
            "status": self.status,
            "unanchored": self.unanchored,
            "pack_slug": self.pack_slug,
            "tools_mode": self.tools_mode,
            "write_scope": self.write_scope,
            "auto_fold_back": self.auto_fold_back,
            "budget_cap_usd": self.budget_cap_usd,
            "turn_count": self.turn_count,
            "fold_count": self.fold_count,
            "keywords": list(self.keywords),
            "pinned_to_index": self.pinned_to_index,
            "needs_refold": self.needs_refold,
            "taint_level": int(self.taint_level),
            "taint_label": self.taint_level.name,
            "taint_sources": list(self.taint_sources),
            "is_external_tainted": int(self.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED),
            "seed_steps": list(self.seed_steps),
            "steps": list(self.steps),
            "checkpoints": list(self.checkpoints),
            "contact_map": dict(self.contact_map),
            "verified_units": list(self.verified_units),
            "fold_archives": list(self.fold_archives),
            "read_ledger": dict(self.read_ledger),
            "modified_files": list(self.modified_files),
            "pinned_constraints": [c.to_dict() for c in self.pinned_constraints],
            "pinned_facts": self.pinned_facts,
            "unresolved_conflicts": list(self.unresolved_conflicts),
            "taint_crossing_notice": self.taint_crossing_notice,
            "attached_note_ids": list(self.attached_note_ids),
            "domain_scope": self.domain_scope,
            "ephemeral": self.ephemeral,
            "last_input_tokens": self.last_input_tokens,
            "last_cached_tokens": self.last_cached_tokens,
            "base_overhead_tokens": self.base_overhead_tokens,
            "observed_input_tokens": self.observed_input_tokens,
            "observed_cached_tokens": self.observed_cached_tokens,
            "observed_cacheable_tokens": self.observed_cacheable_tokens,
            "observed_prefix_cached_tokens": self.observed_prefix_cached_tokens,
            "observed_model_calls": self.observed_model_calls,
            "next_trace_seq": self.next_trace_seq,
            "last_active_at": self.last_active_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StackNode":
        nid = str(data.get("node_id") or data.get("topic_id") or "general")
        raw_ledger = data.get("read_ledger") or {}
        norm_ledger: dict[str, dict[str, Any]] = {}
        for k, v in raw_ledger.items():
            if isinstance(v, dict):
                norm_ledger[str(k)] = {"ranges": list(v.get("ranges", [])), "sha256": str(v.get("sha256", ""))}
            elif isinstance(v, list):
                norm_ledger[str(k)] = {"ranges": [str(x) for x in v], "sha256": ""}
        raw_constraints = [ConstraintRecord.from_dict(c) for c in data.get("pinned_constraints", []) if isinstance(c, dict)]
        if not raw_constraints and data.get("pinned_facts"):
            for txt in data.get("pinned_facts", []):
                clean = str(txt or "").strip()
                if clean:
                    raw_constraints.append(ConstraintRecord(
                        constraint_id=f"c_{uuid.uuid4().hex[:8]}",
                        text=clean,
                        source_node_id=nid,
                        turn_id=0,
                    ))
        raw_taint = int(data.get("taint_level", int(TrustTier.T1_HUMAN_DIRECT)))
        taint_tier = TrustTier(max(0, min(3, raw_taint)))
        raw_rel = str(data.get("relation", "root"))
        rel_val: Any = raw_rel if raw_rel in ("root", "fork", "merge", "delegate", "relay_stage") else "root"
        raw_role = str(data.get("role", "topic"))
        role_val: Any = raw_role if raw_role in ("topic", "explorer", "worker", "verifier", "reviewer") else "topic"
        raw_ws = str(data.get("write_scope", "shared_leased"))
        ws_val: Any = raw_ws if raw_ws in ("readonly", "shared_leased") else "shared_leased"
        return cls(
            node_id=nid,
            title=str(data.get("title") or nid.replace("_", " ").title()),
            parent_ids=tuple(str(p) for p in data.get("parent_ids", ())),
            relation=rel_val,
            visibility=data.get("visibility", "inline"),
            role=role_val,
            status=data.get("status", "active"),
            unanchored=bool(data.get("unanchored", False)),
            pack_slug=str(data.get("pack_slug", "permanent_ops")),
            tools_mode=data.get("tools_mode", "full"),
            write_scope=ws_val,
            auto_fold_back=bool(data.get("auto_fold_back", False)),
            budget_cap_usd=float(data.get("budget_cap_usd", 1.00)),
            turn_count=int(data.get("turn_count", 0)),
            fold_count=int(data.get("fold_count", 0)),
            keywords=[str(k) for k in data.get("keywords", [])],
            pinned_to_index=bool(data.get("pinned_to_index", False)),
            needs_refold=bool(data.get("needs_refold", False)),
            taint_level=taint_tier,
            taint_sources=[str(s) for s in data.get("taint_sources", []) if str(s).strip()],
            seed_steps=list(data.get("seed_steps", [])),
            steps=list(data.get("steps", [])),
            checkpoints=[str(c) for c in data.get("checkpoints", [])],
            contact_map=dict(data["contact_map"]) if isinstance(data.get("contact_map"), dict) else {},
            verified_units=[dict(u) for u in data.get("verified_units", []) if isinstance(u, dict)],
            fold_archives=[dict(a) for a in data.get("fold_archives", []) if isinstance(a, dict)],
            read_ledger=norm_ledger,
            modified_files=[str(m) for m in data.get("modified_files", [])],
            pinned_constraints=raw_constraints,
            unresolved_conflicts=[dict(x) for x in data.get("unresolved_conflicts", []) if isinstance(x, dict)],
            taint_crossing_notice=str(data.get("taint_crossing_notice") or ""),
            attached_note_ids=[str(x) for x in data.get("attached_note_ids", []) if str(x).strip()],
            domain_scope=re.sub(r"[^a-z0-9_-]+", "_", str(data.get("domain_scope") or "general").strip().lower()).strip("_") or "general",
            ephemeral=bool(data.get("ephemeral", False)),
            last_input_tokens=max(0, int(data.get("last_input_tokens", 0) or 0)),
            last_cached_tokens=max(0, int(data.get("last_cached_tokens", 0) or 0)),
            base_overhead_tokens=max(0, int(data.get("base_overhead_tokens", 0) or 0)),
            observed_input_tokens=max(0, int(data.get("observed_input_tokens", 0) or 0)),
            observed_cached_tokens=max(0, int(data.get("observed_cached_tokens", 0) or 0)),
            observed_cacheable_tokens=max(0, int(data.get("observed_cacheable_tokens", 0) or 0)),
            observed_prefix_cached_tokens=max(0, int(data.get("observed_prefix_cached_tokens", 0) or 0)),
            observed_model_calls=max(0, int(data.get("observed_model_calls", 0) or 0)),
            next_trace_seq=max(0, int(data.get("next_trace_seq", 0) or 0)),
            last_active_at=str(data.get("last_active_at") or data.get("last_updated") or now_iso_utc()),
        )


class ScopeRegistry:
    """Extensible, domain-agnostic topic and memory scope registry."""

    def __init__(self) -> None:
        self._hints: dict[str, tuple[str, ...]] = {}
        self._incompatible: dict[str, set[str]] = {}
        self._order: list[str] = []

    def register_scope(
        self,
        name: str,
        keywords: tuple[str, ...] | list[str] = (),
        *,
        incompatible_with: tuple[str, ...] | list[str] = (),
    ) -> None:
        clean = re.sub(r"[^a-z0-9_-]+", "_", (name or "").strip().lower()).strip("_")
        if not clean or clean in ("general", "global"):
            return
        kw_tuple = tuple(k.strip().lower() for k in keywords if k and k.strip())
        if clean not in self._order:
            self._order.append(clean)
        self._hints[clean] = kw_tuple
        incompat = self._incompatible.setdefault(clean, set())
        for other in incompatible_with:
            o_clean = re.sub(r"[^a-z0-9_-]+", "_", (other or "").strip().lower()).strip("_")
            if o_clean and o_clean != clean:
                incompat.add(o_clean)
                self._incompatible.setdefault(o_clean, set()).add(clean)

    def classify(self, text: str, *, fallback: str = "general") -> str:
        low = (text or "").lower()
        for scope in self._order:
            hints = self._hints.get(scope, ())
            if any(h in low for h in hints):
                return scope
        return fallback

    def incompatible_scopes(self, scope: str) -> frozenset[str]:
        clean = (scope or "").strip().lower()
        return frozenset(self._incompatible.get(clean, ()))

    def valid_scopes(self) -> frozenset[str]:
        return frozenset({"general", "global", *self._order})


DEFAULT_SCOPE_REGISTRY = ScopeRegistry()
DEFAULT_SCOPE_REGISTRY.register_scope(
    "ui",
    ("serif", "hairline", "css", "typography", "padding", "box-shadow", "button", "layout", "modal", "drawer"),
    incompatible_with=("code", "coding", "ops", "medical", "finance", "legal"),
)
DEFAULT_SCOPE_REGISTRY.register_scope(
    "writing",
    ("essay", "blog", "memo", "draft email", "newsletter", "copywriting"),
    incompatible_with=("code", "coding", "ops", "medical", "finance", "legal"),
)
DEFAULT_SCOPE_REGISTRY.register_scope(
    "ops",
    ("deploy", "cloud run", "region", "kubernetes", "terraform", "tls", "webhook", "staging", "incident", "sla"),
    incompatible_with=("ui", "writing", "medical"),
)
DEFAULT_SCOPE_REGISTRY.register_scope(
    "research",
    ("theorem", "lemma", "conjecture", "proof", "corollary", "erdos", "divisor", "number theory", "experiment", "hypothesis"),
    incompatible_with=("ui",),
)
DEFAULT_SCOPE_REGISTRY.register_scope(
    "finance",
    ("invoice", "tax", "taxes", "filing", "payroll", "accounting", "audit", "balance sheet"),
    incompatible_with=("code", "coding", "ui", "writing"),
)
DEFAULT_SCOPE_REGISTRY.register_scope(
    "legal",
    ("contract", "agreement", "exhibit", "indemnity", "clause", "msa", "dpa", "counsel"),
    incompatible_with=("code", "coding", "ui", "writing"),
)
DEFAULT_SCOPE_REGISTRY.register_scope(
    "medical",
    ("clinic", "patient", "allergy", "prescription", "diagnosis", "appointment", "doctor", "dentist"),
    incompatible_with=("code", "coding", "ui", "writing", "ops"),
)
DEFAULT_SCOPE_REGISTRY.register_scope(
    "code",
    ("python", "rust", "pytest", "refactor", "parser", "sql", "sqlite", "postgres", "mongodb", "api", "function", "bug"),
    incompatible_with=("ui", "writing", "finance", "legal", "medical"),
)
DEFAULT_SCOPE_REGISTRY.register_scope(
    "coding",
    (),
    incompatible_with=("ui", "writing", "finance", "legal", "medical"),
)


def classify_domain_scope_offline(
    text: str,
    *,
    fallback: str = "general",
    registry: ScopeRegistry | None = None,
) -> str:
    """Deterministic `<0.5ms` domain-agnostic scope classifier via `ScopeRegistry`."""
    return (registry or DEFAULT_SCOPE_REGISTRY).classify(text, fallback=fallback)


# ---------------------------------------------------------------------------
# 2. Versioned SSE Envelope, Steering & Cancellation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class HarnessEvent:
    """Versioned SSE event envelope shared across runtime streams."""

    type: str
    run_id: str
    seq: int
    ts: str = field(default_factory=now_iso_utc)
    stage_id: str = "stage_1"
    turn_id: int | None = None
    node_id: str = ""
    parent_node_id: str = ""
    node_title: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    def to_sse_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": self.type,
            "run_id": self.run_id,
            "stage_id": self.stage_id,
            "seq": self.seq,
            "ts": self.ts,
        }
        if self.turn_id is not None:
            out["turn_id"] = self.turn_id
        if self.node_id:
            out["node_id"] = self.node_id
            out.setdefault("topic_id", self.node_id)
        if self.parent_node_id:
            out["parent_node_id"] = self.parent_node_id
        if self.node_title:
            out["node_title"] = self.node_title
        out.update(self.payload)
        return out


@dataclass(frozen=True)
class SteerMessage:
    """Single steering or lifecycle control signal sent to an active run."""

    steer_id: str
    kind: Literal["guidance", "pause", "resume", "abort"]
    text: str = ""
    preserve_partial: bool = True
    created_at: str = field(default_factory=now_iso_utc)


class CancellationToken:
    """Thread-safe cancellation flag checked at every LLM, tool, and approval seam."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._preserve_partial = True

    def cancel(self, *, preserve_partial: bool = True) -> None:
        with self._lock:
            self._preserve_partial = bool(preserve_partial)
            self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def preserve_partial(self) -> bool:
        with self._lock:
            return self._preserve_partial


class SteerQueue:
    """Thread-safe mid-stream steering and pause/abort channel checked at every loop seam."""

    def __init__(self, cancel_token: CancellationToken | None = None) -> None:
        self._lock = threading.Lock()
        self._guidance: list[SteerMessage] = []
        self._paused = False
        self._resume_event = threading.Event()
        self._resume_event.set()
        self.cancel_token = cancel_token or CancellationToken()

    def push(self, msg: SteerMessage) -> None:
        with self._lock:
            if msg.kind == "abort":
                self._paused = False
                self._resume_event.set()
                self.cancel_token.cancel(preserve_partial=msg.preserve_partial)
                return
            if msg.kind == "pause":
                self._paused = True
                self._resume_event.clear()
                return
            if msg.kind == "resume":
                self._paused = False
                self._resume_event.set()
                return
            if msg.text.strip():
                self._guidance.append(msg)

    def push_guidance(self, text: str) -> SteerMessage:
        msg = SteerMessage(steer_id=f"st_{uuid.uuid4().hex[:8]}", kind="guidance", text=text.strip())
        self.push(msg)
        return msg

    def drain_guidance(self) -> list[SteerMessage]:
        with self._lock:
            items = list(self._guidance)
            self._guidance.clear()
            return items

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def is_aborted(self) -> bool:
        return self.cancel_token.is_cancelled()

    def abort(self, *, preserve_partial: bool = True) -> None:
        self.push(SteerMessage(steer_id=f"ab_{uuid.uuid4().hex[:8]}", kind="abort", preserve_partial=preserve_partial))

    def wait_if_paused(self, poll_s: float = 0.05) -> bool:
        """Block while paused; return False if aborted while waiting, else True."""
        while self.is_paused():
            if self.is_aborted():
                return False
            self._resume_event.wait(timeout=poll_s)
        return not self.is_aborted()


# ---------------------------------------------------------------------------
# 3. Approval, Router, Timing, Review & Active Run Contracts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ApprovalRequest:
    """Interactive approval prompt metadata emitted over SSE or CLI."""

    approval_id: str
    run_id: str
    node_id: str
    node_title: str
    tool: str
    risk_tier: int
    risk_reasons: tuple[str, ...] = ()
    command: str = ""
    cwd: str = ""
    diff_preview: str = ""
    suggested_pattern: str = ""
    expires_in_s: int = 300
    argv: tuple[str, ...] = ()
    capability_badges: tuple[str, ...] = ()
    taint_level: int = int(TrustTier.T1_HUMAN_DIRECT)
    taint_sources: tuple[str, ...] = ()
    allow_session_pattern_enabled: bool = True
    is_external_elicitation: bool = False
    external_server: str = ""
    approval_nonce: str = ""
    thread_id: str = ""
    thread_title: str = ""

    def to_dict(self) -> dict[str, Any]:
        nonce = self.approval_nonce or compute_approval_nonce(self.argv or (self.command,), self.cwd, self.diff_preview)
        return {
            "approval_id": self.approval_id,
            "run_id": self.run_id,
            "node_id": self.node_id,
            "node_title": self.node_title,
            "thread_id": self.thread_id,
            "thread_title": self.thread_title,
            "tool": self.tool,
            "risk_tier": self.risk_tier,
            "risk_reasons": list(self.risk_reasons),
            "command": self.command,
            "cwd": self.cwd,
            "diff_preview": self.diff_preview,
            "suggested_pattern": self.suggested_pattern,
            "expires_in_s": self.expires_in_s,
            "argv": list(self.argv),
            "capability_badges": list(self.capability_badges),
            "taint_level": int(self.taint_level),
            "taint_sources": list(self.taint_sources),
            "allow_session_pattern_enabled": bool(self.allow_session_pattern_enabled),
            "is_external_elicitation": bool(self.is_external_elicitation),
            "external_server": self.external_server,
            "approval_nonce": nonce,
        }


@dataclass(frozen=True)
class ApprovalDecision:
    """User or policy response to an ApprovalRequest."""

    decision: Literal["allow_once", "allow_session_pattern", "deny"]
    note: str = ""
    pattern: str = ""
    approval_nonce: str = ""
    timed_out: bool = False


@dataclass(frozen=True)
class RouterDecision:
    """Front-door semantic topic + execution-tier (`fast` vs `work`) routing decision."""

    topic_action: Literal["continue", "new", "steer", "parallel_fork"]
    target_node_id: str
    execution_tier: Literal["fast", "work"] = "work"
    reason: str = ""
    used_llm: bool = False
    parent_node_id: str = ""
    domain_scope: str = "general"
    recall_concepts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_action": self.topic_action,
            "target_node_id": self.target_node_id,
            "parent_node_id": self.parent_node_id,
            "execution_tier": self.execution_tier,
            "reason": self.reason,
            "used_llm": self.used_llm,
            "domain_scope": self.domain_scope,
            "recall_concepts": list(self.recall_concepts),
        }


@dataclass(frozen=True)
class HopTiming:
    """Per-LLM-hop latency, token, cache, and USD timing record."""

    hop: int
    model: str
    ttft_ms: float | None = None
    llm_ms: float = 0.0
    input_tokens: int = 0
    cached_tokens: int = 0
    thought_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "hop": self.hop,
            "model": self.model,
            "ttft_ms": round(self.ttft_ms, 2) if self.ttft_ms is not None else None,
            "llm_ms": round(self.llm_ms, 2),
            "input_tokens": self.input_tokens,
            "cached_tokens": self.cached_tokens,
            "thought_tokens": self.thought_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": round(self.cost_usd, 6),
        }


@dataclass(frozen=True)
class ToolTiming:
    """Per-tool-call wall-clock timing record."""

    name: str
    elapsed_ms: float
    is_error: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "is_error": self.is_error,
        }


@dataclass(frozen=True)
class TurnTiming:
    """Complete per-turn waterfall persisted to `timings.jsonl` and emitted in SSE/API."""

    run_id: str
    turn_id: int
    node_id: str
    ts: str = field(default_factory=now_iso_utc)
    route_ms: float = 0.0
    router_decision: RouterDecision | None = None
    execution_tier: Literal["fast", "work"] = "work"
    model: str = ""
    hops: tuple[HopTiming, ...] = ()
    tools: tuple[ToolTiming, ...] = ()
    tool_ms: float = 0.0
    review_ms: float = 0.0
    total_ms: float = 0.0
    cache_hit_pct: float = 0.0
    cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "turn_id": self.turn_id,
            "node_id": self.node_id,
            "ts": self.ts,
            "route_ms": round(self.route_ms, 2),
            "router_decision": self.router_decision.to_dict() if self.router_decision else None,
            "execution_tier": self.execution_tier,
            "model": self.model,
            "hops": [h.to_dict() for h in self.hops],
            "tools": [t.to_dict() for t in self.tools],
            "tool_ms": round(self.tool_ms, 2),
            "review_ms": round(self.review_ms, 2),
            "total_ms": round(self.total_ms, 2),
            "cache_hit_pct": round(self.cache_hit_pct, 2),
            "cost_usd": round(self.cost_usd, 6),
        }


@dataclass(frozen=True)
class ReviewIssue:
    """Single structural or blindside issue identified by an unanchored reviewer."""

    category: str
    severity: Literal["blocker", "polish"]
    detail: str
    surgical_fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "severity": self.severity,
            "detail": self.detail,
            "surgical_fix": self.surgical_fix,
        }


@dataclass(frozen=True)
class ReviewVerdict:
    """Structured result of an unanchored Recipient-Experience Review pass."""

    verdict: Literal["pass", "revise_presentation", "flag_blindside", "skipped"]
    recipient_friction_score: int = 0
    matched_traits: tuple[str, ...] = ()
    issues: tuple[ReviewIssue, ...] = ()
    revised_text: str = ""
    original_draft: str = ""
    cost_usd: float = 0.0
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "recipient_friction_score": self.recipient_friction_score,
            "matched_traits": list(self.matched_traits),
            "issues": [i.to_dict() for i in self.issues],
            "has_revision": bool(self.revised_text and self.revised_text != self.original_draft),
            "cost_usd": round(self.cost_usd, 6),
            "reason": self.reason,
        }


@dataclass
class ActiveRunHandle:
    """Live handle for an in-flight turn supporting steer, cancel, and status inspection."""

    run_id: str
    node_id: str
    node_title: str
    steer_queue: SteerQueue
    cancel_token: CancellationToken
    started_at: str = field(default_factory=now_iso_utc)
    phase: str = "starting"
    turn_id: int | None = None
    execution_tier: str = "work"
    tool_count: int = 0
    last_snippet: str = ""
    thread_id: str = "main"

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "thread_id": self.thread_id,
            "node_id": self.node_id,
            "node_title": self.node_title,
            "started_at": self.started_at,
            "phase": self.phase,
            "turn_id": self.turn_id,
            "execution_tier": self.execution_tier,
            "tool_count": self.tool_count,
            "last_snippet": self.last_snippet,
            "paused": self.steer_queue.is_paused(),
            "aborted": self.cancel_token.is_cancelled(),
        }


class ActiveRunRegistry:
    """Thread-safe registry of concurrent in-flight runs keyed by run_id and node_id."""

    def __init__(self, *, max_concurrent_runs: int = 4) -> None:
        self._lock = threading.Lock()
        self._runs: dict[str, ActiveRunHandle] = {}
        self._event_buffers: dict[str, collections.deque[dict[str, Any]]] = {}
        self._recent_events: collections.deque[dict[str, Any]] = collections.deque(maxlen=400)
        self._event_seq = 0
        self._subscribers: set[queue.Queue[dict[str, Any] | None]] = set()
        self.max_concurrent_runs = int(max_concurrent_runs)

    def register(self, handle: ActiveRunHandle) -> ActiveRunHandle:
        with self._lock:
            if len(self._runs) >= self.max_concurrent_runs:
                raise RuntimeError(
                    f"Maximum concurrent runs ({self.max_concurrent_runs}) reached; wait for an active task to finish."
                )
            self._runs[handle.run_id] = handle
            self._event_buffers[handle.run_id] = collections.deque(maxlen=200)
            return handle

    def update_node(
        self,
        run_id: str,
        node_id: str,
        node_title: str,
        *,
        turn_id: int | None = None,
        execution_tier: str | None = None,
    ) -> None:
        with self._lock:
            h = self._runs.get(run_id)
            if h is not None:
                h.node_id = node_id
                h.node_title = node_title
                if turn_id is not None:
                    h.turn_id = turn_id
                if execution_tier in ("fast", "work"):
                    h.execution_tier = execution_tier

    def update_phase(self, run_id: str, phase: str) -> None:
        with self._lock:
            h = self._runs.get(run_id)
            if h is not None:
                h.phase = phase

    def record_tool(self, run_id: str, tool_name: str) -> None:
        with self._lock:
            h = self._runs.get(run_id)
            if h is not None:
                h.tool_count += 1
                h.phase = f"running {tool_name} ({h.tool_count} tool{'s' if h.tool_count != 1 else ''})"

    def update_snippet(self, run_id: str, snippet: str) -> None:
        clean = " ".join((snippet or "").split())[-140:]
        if not clean:
            return
        with self._lock:
            h = self._runs.get(run_id)
            if h is not None:
                h.last_snippet = clean

    def unregister(self, run_id: str) -> ActiveRunHandle | None:
        with self._lock:
            self._event_buffers.pop(run_id, None)
            return self._runs.pop(run_id, None)

    @staticmethod
    def _push_nonblocking(sub_q: queue.Queue[dict[str, Any] | None], item: dict[str, Any] | None) -> bool:
        try:
            sub_q.put_nowait(item)
            return True
        except queue.Full:
            try:
                sub_q.get_nowait()
                sub_q.put_nowait(item)
                return True
            except (queue.Empty, queue.Full) as exc:
                logger.debug("Observer subscriber queue saturated; dropping event: %s", exc)
                return False

    def publish_event(self, run_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """Assign monotonic event_id, buffer for catch-up/post-completion replay, and fan out."""
        with self._lock:
            self._event_seq += 1
            payload = {**event, "event_id": self._event_seq}
            buf = self._event_buffers.get(run_id)
            if buf is not None:
                buf.append(payload)
            self._recent_events.append(payload)
            subs = list(self._subscribers)
        for sub_q in subs:
            self._push_nonblocking(sub_q, payload)
        return payload

    def subscribe(
        self,
        *,
        replay_active: bool = True,
        after_event_id: int = 0,
    ) -> tuple[queue.Queue[dict[str, Any] | None], list[dict[str, Any]]]:
        """Register an observer queue and atomically snapshot missed or active-run events."""
        sub_q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=256)
        replay: list[dict[str, Any]] = []
        with self._lock:
            if after_event_id > 0:
                replay = [e for e in self._recent_events if int(e.get("event_id") or 0) > after_event_id]
            elif replay_active:
                for rid in self._runs:
                    replay.extend(self._event_buffers.get(rid, ()))
            self._subscribers.add(sub_q)
        return sub_q, replay

    def unsubscribe(self, sub_q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            self._subscribers.discard(sub_q)

    def close_subscribers(self) -> None:
        with self._lock:
            subs = list(self._subscribers)
            self._subscribers.clear()
        for sub_q in subs:
            self._push_nonblocking(sub_q, None)

    def get(self, run_id: str) -> ActiveRunHandle | None:
        with self._lock:
            return self._runs.get(run_id)

    def get_by_node(
        self, node_id: str, *, thread_id: str | None = None, exclude_run_id: str | None = None,
    ) -> ActiveRunHandle | None:
        with self._lock:
            for handle in self._runs.values():
                if handle.node_id != node_id:
                    continue
                if thread_id is not None and handle.thread_id != thread_id:
                    continue
                if exclude_run_id is not None and handle.run_id == exclude_run_id:
                    continue
                return handle
            return None

    def active_count_for_thread(self, thread_id: str) -> int:
        with self._lock:
            return sum(1 for h in self._runs.values() if h.thread_id == thread_id)

    def list_active(self) -> list[dict[str, Any]]:
        with self._lock:
            return [h.to_dict() for h in self._runs.values()]

    def active_count(self) -> int:
        with self._lock:
            return len(self._runs)


@dataclass(frozen=True)
class StageSpec:
    """Ordered typed execution stage within a StackExecutionPlan."""

    stage_id: str
    role: Literal["explorer", "worker", "verifier", "reviewer"]
    pack_slug: str
    skill_slugs: tuple[str, ...] = ()
    model: str = "gemini-4-neon"
    thinking_level: str = "medium"
    tools_mode: Literal["none", "readonly", "full"] = "full"
    unanchored: bool = False
    max_steps: int = 12
    budget_cap_usd: float = 0.50
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class StackExecutionPlan:
    """Deterministic control-plane execution plan shared across orchestration pipelines."""

    plan_id: str
    run_id: str
    node_id: str
    turn_id: int
    total_budget_cap_usd: float
    stages: tuple[StageSpec, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "run_id": self.run_id,
            "node_id": self.node_id,
            "turn_id": self.turn_id,
            "total_budget_cap_usd": round(self.total_budget_cap_usd, 6),
            "stages": [
                {
                    "stage_id": s.stage_id,
                    "role": s.role,
                    "pack_slug": s.pack_slug,
                    "skill_slugs": list(s.skill_slugs),
                    "model": s.model,
                    "tools_mode": s.tools_mode,
                    "unanchored": s.unanchored,
                }
                for s in self.stages
            ],
        }
