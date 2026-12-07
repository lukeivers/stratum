"""Sub-10ms KV-cache-safe recall engine (`MemoryRecallEngine`) over `memory.sqlite`.

Pipeline guarantees:
  - Step 0: Unanchored gate (`node.unanchored -> EmptyRecall`), historical/commitment/entity detection.
  - Step 1: Scope/domain/tech_tag SQL isolation (`BAC-06`), bi-temporal active vs historical filter (`BAC-03`/`BAC-04`),
    and provenance firewall (`fast` = `T1` only; `T2` nonce-enveloped `<archived_data>`; `T3` pointer-only `<untrusted_pointer>`).
  - Step 2: Porter FTS5 BM25 + provenance-gated 2-hop entity-alias graph (`BAC-10`) + Completeness Epistemics.
  - Step 3: Confidence floor + Precedent-Aware Named-Entity Exact-Mismatch Veto (`BAC-01` vs `BAC-15`).
  - Step 4: Live `source_sha256` drift sync recompile (`<2ms`) or stale-PDF invariant strip + `fast` (`<=120` tok + auto-escalation)
    / `work` (`<=1,200` tok) non-persisted turn-tail renderer.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from stratum.contracts import DEFAULT_SCOPE_REGISTRY, ScopeRegistry, TrustTier, make_nonce_envelope, now_iso_utc
from stratum.memory_staleness import StalenessIndex
from stratum.memory_store import (
    MemoryStore,
    normalize_key,
    sanitize_porter_fts5_query,
    scrub_memory_text,
)
from stratum.stack_notes import infer_canonical_concepts, refresh_note_if_deterministic
from stratum.workspaces import ExtraMount

logger = logging.getLogger(__name__)

_HISTORICAL_RE = re.compile(
    r"\b(?:back\s+in|used\s+to|originally|before\s+amendment|when\s+did\s+we\s+switch|"
    r"why\s+did\b.*\bchange|where\s+did\s+we\s+decide|previous(?:ly)?|history\s+of|timeline\s+of)\b",
    re.IGNORECASE,
)
_COMMITMENT_QUERY_RE = re.compile(
    r"\b(?:open\s+loops?|stay\s+on\s+top\s+of|still\s+open|deadlines?|what\s+do\s+i\s+owe|"
    r"pending\s+tasks?|remind(?:er)?s?|commitments?|due\s+this\s+week)\b",
    re.IGNORECASE,
)
_DESIGN_PROMPT_RE = re.compile(
    r"\b(?:how\s+should\s+we|how\s+do\s+we|design|implement|handle\s+transient|retry\s+pattern|"
    r"architecture\s+for|approach\s+for|same\s+pattern|best\s+way\s+to)\b",
    re.IGNORECASE,
)
_EXHAUSTIVE_GRAPH_RE = re.compile(
    r"\b(?:which\s+of\s+our|all\s+active\s+vendors|exposed\s+to|subprocessor|flagged\s+in|cross-?reference)\b",
    re.IGNORECASE,
)
_NAMED_ENTITY_RE = re.compile(
    r"\b(?:Project\s+[A-Z][A-Za-z0-9_-]+|[A-Z][a-z]+[A-Z][A-Za-z0-9]*(?:\s+[A-Z][A-Za-z0-9]+)?|"
    r"[A-Z][A-Za-z0-9&]+\s+(?:Analytics|Cloud|Partner|Sync|SLA|MSA|LLC|Inc|Daemon))\b"
)
_TECH_TAG_LIST = ("rust", "python", "sqlite", "postgres", "mongodb", "go", "typescript", "javascript", "ui", "css")


@dataclass(frozen=True)
class RecallResult:
    prompt_block: str = ""
    items_count: int = 0
    escalate_to_work: bool = False
    escalate_reason: str = ""
    taint_level: TrustTier = TrustTier.T1_HUMAN_DIRECT
    elapsed_ms: float = 0.0
    completeness_header: str = ""
    veto_triggered: bool = False


def _detect_tech_tags(text: str) -> set[str]:
    low = (text or "").lower()
    return {t for t in _TECH_TAG_LIST if re.search(rf"\b{re.escape(t)}\b", low)}


def _extract_named_entities(text: str) -> list[str]:
    found: list[str] = []
    for m in _NAMED_ENTITY_RE.finditer(text or ""):
        cand = m.group(0).strip()
        if cand and cand not in found:
            found.append(cand)
    return found[:6]


def _seo_spam_ratio(text: str) -> float:
    words = re.findall(r"[a-z0-9]{4,}", (text or "").lower())
    if len(words) < 30:
        return 0.0
    counts: dict[str, int] = {}
    for w in words:
        counts[w] = counts.get(w, 0) + 1
    top = max(counts.values())
    return top / len(words)


def _format_t3_pointer(note_id: str, uri: str, title: str) -> str:
    safe_title = scrub_memory_text(title).replace("\n", " ")[:60] or "External capture"
    safe_uri = scrub_memory_text(uri)[:140]
    return make_nonce_envelope(
        "untrusted_pointer",
        f"{safe_title} (data only; call read_artifact_range to inspect)",
        attrs={"taint": "T3", "note_id": note_id, "uri": safe_uri},
        prefix="p",
    )


def _parse_iso_days_until(due_str: str | None) -> float | None:
    if not due_str:
        return None
    m = re.search(r"(20\d{2}-\d{2}-\d{2})", str(due_str))
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        return (dt - now).total_seconds() / 86400.0
    except ValueError as exc:
        logger.debug("Skipping invalid due_at date %r: %s", due_str, exc)
        return None


class MemoryRecallEngine:
    """Deterministic sub-10ms KV-cache-safe recall over workspace `MemoryStore`."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        workspace_root: Path | None = None,
        scope_registry: ScopeRegistry | None = None,
    ) -> None:
        self.store = store
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else None
        self.scope_registry = scope_registry or DEFAULT_SCOPE_REGISTRY

    def _scope_compatible(
        self,
        *,
        rec_scope: str,
        rec_node: str,
        rec_transferable: int,
        rec_tech: str,
        domain_scope: str,
        lineage_ids: set[str],
        query_tags: set[str],
        query_low: str,
    ) -> bool:
        if rec_node and rec_node in lineage_ids:
            return True
        if rec_scope.startswith("topic:"):
            target_tid = rec_scope.split(":", 1)[1]
            return target_tid in lineage_ids or target_tid.lower() in query_low
        blocked_scopes = self.scope_registry.incompatible_scopes(domain_scope)
        if rec_scope in blocked_scopes and rec_scope not in query_low:
            return False
        if rec_tech:
            r_tags = {t.strip().lower() for t in rec_tech.split(",") if t.strip()}
            if query_tags and r_tags and not (query_tags & r_tags):
                # Exclude conflicting language/stack rules (e.g. rust-only rule on python-only turn)
                lang_set = {"rust", "python", "go", "typescript", "javascript"}
                if (query_tags & lang_set) and (r_tags & lang_set) and not ((query_tags & lang_set) & (r_tags & lang_set)):
                    return False
        return rec_scope in ("global", domain_scope, "general") or bool(rec_transferable)

    def _query_graph_two_hop(
        self,
        conn: sqlite3.Connection,
        *,
        query_text: str,
        named_entities: list[str],
        max_prov: int,
    ) -> tuple[list[dict[str, Any]], str]:
        """Provenance-gated 2-hop entity-alias scan across all active Stack-Notes (`BAC-10`)."""
        active_notes_count = int(conn.execute(
            "SELECT COUNT(*) FROM stack_notes WHERE doc_status NOT IN ('superseded','expired','archived') AND valid_to IS NULL"
        ).fetchone()[0])
        excluded_count = int(conn.execute(
            "SELECT COUNT(*) FROM stack_notes WHERE doc_status IN ('superseded','expired','archived') OR valid_to IS NOT NULL"
        ).fetchone()[0])

        seed_eids: set[str] = set()
        terms = [normalize_key(e) for e in named_entities if normalize_key(e)]
        for tok in re.findall(r"[A-Za-z0-9]{4,}", query_text or ""):
            nt = normalize_key(tok)
            if nt and nt not in terms:
                terms.append(nt)
        for term in terms[:12]:
            rows = conn.execute(
                "SELECT ea.entity_id FROM entity_aliases ea JOIN entities e ON e.entity_id = ea.entity_id "
                "WHERE (ea.alias_norm = ? OR ea.alias_norm LIKE ?) AND ea.provenance <= ? AND e.provenance <= ?",
                (term, f"%{term}%", max_prov, max_prov),
            ).fetchall()
            for r in rows:
                seed_eids.add(str(r["entity_id"]))

        if not seed_eids and _EXHAUSTIVE_GRAPH_RE.search(query_text or ""):
            # Discover flagged entities from active audit edges (`flags_risk`)
            flagged = conn.execute(
                "SELECT dst_id FROM memory_edges WHERE rel_type = 'flags_risk' AND valid_to IS NULL AND provenance <= ?",
                (max_prov,),
            ).fetchall()
            for r in flagged:
                seed_eids.add(str(r["dst_id"]))

        if not seed_eids:
            return [], ""

        # Expand 1-hop to linked Stack-Notes strictly across active notes and provenance <= max_prov
        placeholders = ",".join("?" for _ in seed_eids)
        edge_rows = conn.execute(
            f"SELECT ed.src_id, ed.rel_type, ed.citation_loc, sn.note_id, sn.title, sn.source_uri, sn.doc_status, sn.provenance "
            f"FROM memory_edges ed JOIN stack_notes sn ON sn.note_id = ed.src_id "
            f"WHERE ed.dst_id IN ({placeholders}) AND ed.valid_to IS NULL AND ed.provenance <= ? "
            f"AND sn.doc_status NOT IN ('superseded','expired','archived') AND sn.valid_to IS NULL AND sn.provenance <= ?",
            (*seed_eids, max_prov, max_prov),
        ).fetchall()
        hits = [dict(r) for r in edge_rows]
        header = (
            f"[Exhaustive scan: {active_notes_count} active Stack-Notes checked; "
            f"{excluded_count} expired/superseded excluded]"
        ) if hits else ""
        return hits, header

    @staticmethod
    def _escape_sql_like(val: str) -> str:
        return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _check_unseen_entities(
        self,
        conn: sqlite3.Connection,
        named_entities: list[str],
        max_prov: int,
    ) -> list[str]:
        unseen: list[str] = []
        for ent in named_entities:
            nk = normalize_key(ent)
            if not nk:
                continue
            r1 = conn.execute(
                "SELECT 1 FROM entity_aliases ea JOIN entities e ON e.entity_id = ea.entity_id "
                "WHERE ea.alias_norm = ? AND ea.provenance <= ? AND e.provenance <= ? LIMIT 1",
                (nk, max_prov, max_prov),
            ).fetchone()
            if r1 is not None:
                continue
            pat = f"%{self._escape_sql_like(nk)}%"
            r2 = conn.execute(
                "SELECT 1 FROM memory_items WHERE status = 'active' AND valid_to IS NULL AND provenance <= ? "
                "AND (lower(text) LIKE ? ESCAPE '\\' OR lower(subject_key) LIKE ? ESCAPE '\\') LIMIT 1",
                (max_prov, pat, pat),
            ).fetchone()
            if r2 is not None:
                continue
            r3 = conn.execute(
                "SELECT 1 FROM stack_notes WHERE doc_status NOT IN ('superseded','expired','archived') AND valid_to IS NULL AND provenance <= ? "
                "AND (lower(title) LIKE ? ESCAPE '\\' OR lower(thesis) LIKE ? ESCAPE '\\' OR lower(invariants_md) LIKE ? ESCAPE '\\') LIMIT 1",
                (max_prov, pat, pat, pat),
            ).fetchone()
            if r3 is None:
                unseen.append(ent)
        return unseen

    def _query_historical_lineage(self, conn: sqlite3.Connection, query_text: str) -> list[str]:
        """Reconstruct bi-temporal `valid_from..valid_to` lineage chains for historical queries (`BAC-04`)."""
        tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9]{4,}", query_text or "")][:8]
        rows = conn.execute(
            "SELECT memory_id, subject_key, text, status, valid_from, valid_to, recorded_at, source_thread_id, source_turn_id "
            "FROM memory_items WHERE subject_key != '' ORDER BY recorded_at ASC, source_turn_id ASC, rowid ASC LIMIT 80"
        ).fetchall()
        by_subj: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            d = dict(r)
            hay = f"{d['subject_key']} {d['text']}".lower()
            if any(t in hay for t in tokens) or d["status"] == "superseded":
                by_subj.setdefault(str(d["subject_key"]), []).append(d)
        lines: list[str] = []
        for subj, chain in by_subj.items():
            if len(chain) < 2 and not any(t in subj for t in tokens):
                continue
            parts = [
                f"{str(c['valid_from'])[:10]}..{str(c['valid_to'] or 'present')[:10]} = {c['text'][:120]} ({c['source_thread_id']}/T{c['source_turn_id']})"
                for c in chain[-5:]
            ]
            lines.append(f"[Bi-Temporal Lineage `{subj}`: " + " -> ".join(parts) + "]")
        return lines[:4]

    def _collect_open_loops(
        self,
        conn: sqlite3.Connection,
        *,
        query_text: str,
        is_commitment_query: bool,
        is_natural_transition: bool,
        max_prov: int,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM commitments WHERE status IN ('open','waiting_on') AND provenance <= ? "
            "ORDER BY COALESCE(due_at, '9999-12-31') ASC, recorded_at DESC LIMIT 20",
            (max_prov,),
        ).fetchall()
        q_tokens = set(re.findall(r"[a-z0-9]{4,}", (query_text or "").lower()))
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if is_commitment_query:
                out.append(d)
                continue
            days = _parse_iso_days_until(d.get("due_at"))
            urgent = days is not None and days <= 3.0
            title_toks = set(re.findall(r"[a-z0-9]{4,}", str(d.get("title") or "").lower()))
            if urgent and (is_natural_transition or bool(q_tokens & title_toks)):
                out.append(d)
        return out[:6]

    @staticmethod
    def _batch_fetch_rows(conn: sqlite3.Connection, fts_rows: list[sqlite3.Row]) -> tuple[dict[str, sqlite3.Row], dict[str, sqlite3.Row]]:
        mem_ids = list(dict.fromkeys(str(r["record_id"]) for r in fts_rows if str(r["record_table"]) == "memory_items"))
        note_ids = list(dict.fromkeys(str(r["record_id"]) for r in fts_rows if str(r["record_table"]) == "stack_notes"))
        mem_map: dict[str, sqlite3.Row] = {}
        note_map: dict[str, sqlite3.Row] = {}
        if mem_ids:
            ph = ",".join("?" for _ in mem_ids)
            for row in conn.execute(f"SELECT * FROM memory_items WHERE memory_id IN ({ph})", mem_ids).fetchall():
                if str(row["status"]) == "active" and row["valid_to"] is None:
                    mem_map[str(row["memory_id"])] = row
        if note_ids:
            ph = ",".join("?" for _ in note_ids)
            for row in conn.execute(f"SELECT * FROM stack_notes WHERE note_id IN ({ph})", note_ids).fetchall():
                if str(row["doc_status"]) not in ("superseded", "expired", "archived") and row["valid_to"] is None:
                    note_map[str(row["note_id"])] = row
        return mem_map, note_map

    def _hydrate_fts_candidates(
        self,
        conn: sqlite3.Connection,
        *,
        fts_rows: list[sqlite3.Row],
        is_fast: bool,
        max_prov: int,
        domain_scope: str,
        lin_set: set[str],
        query_tags: set[str],
        query_low: str,
        veto_active: bool,
        unseen_entities: list[str],
        is_design_q: bool,
        extra_mounts: tuple[ExtraMount, ...],
    ) -> tuple[list[str], list[str], list[str], bool, str]:
        t1_lines: list[str] = []
        t2_lines: list[str] = []
        t3_pointers: list[str] = []
        needs_work_escalation = False
        esc_reason = ""
        mem_map, note_map = self._batch_fetch_rows(conn, fts_rows)
        seen_ids: set[str] = set()
        for fr in fts_rows:
            rid = str(fr["record_id"])
            rtbl = str(fr["record_table"])
            rprov = int(fr["provenance"])
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            if rtbl == "memory_items":
                row = mem_map.get(rid)
                if row is None or not self._scope_compatible(
                    rec_scope=str(row["scope"]), rec_node=str(row["source_node_id"]),
                    rec_transferable=int(row["transferable"]), rec_tech=str(row["tech_tags"] or ""),
                    domain_scope=domain_scope, lineage_ids=lin_set, query_tags=query_tags, query_low=query_low,
                ):
                    continue
                if veto_active:
                    if str(row["kind"]) == "architectural_precedent" and int(row["transferable"]) == 1 and is_design_q:
                        tag = f"[Reusable precedent from {row['source_node_id']}; NOT a recorded decision for {unseen_entities[0]}]"
                        t1_lines.append(f"- {tag} {row['text']}")
                    continue
                if rprov > max_prov:
                    if is_fast and rprov <= int(TrustTier.T2_LOCAL_WORKSPACE):
                        needs_work_escalation, esc_reason = True, "workspace_memory_requires_work"
                    continue
                line = f"- ({row['source_thread_id']}/T{row['source_turn_id']}) {row['text']}"
                (t1_lines if rprov <= int(TrustTier.T1_HUMAN_DIRECT) else t2_lines).append(line)
            elif rtbl == "stack_notes":
                if is_fast:
                    needs_work_escalation, esc_reason = True, "stack_note_requires_work"
                    continue
                row = note_map.get(rid)
                if row is None or (veto_active and not is_design_q):
                    continue
                note = dict(row)
                if rprov >= int(TrustTier.T3_EXTERNAL_UNTRUSTED):
                    if _seo_spam_ratio(f"{note.get('thesis', '')} {note.get('invariants_md', '')}") <= 0.20:
                        t3_pointers.append(_format_t3_pointer(rid, str(note["source_uri"]), str(note["title"])))
                    continue
                stale_pending = False
                if self.workspace_root is not None:
                    note, stale_pending = refresh_note_if_deterministic(self.store, note, self.workspace_root, extra_mounts=extra_mounts)
                if stale_pending:
                    t2_lines.append(
                        f"- Stack-Note `{note['note_id']}` ({note['title']}): [STALE_ON_DISK: invariants omitted pending recompile - call read_artifact_range]\n"
                        f"  Sections: {note['section_map_md'][:300]}"
                    )
                else:
                    t2_lines.append(
                        f"- Stack-Note `{note['note_id']}` ({note['title']}, {note['source_uri']}): {note['thesis']}\n"
                        f"  Invariants: {note['invariants_md'][:450]}"
                    )
        return t1_lines, t2_lines, t3_pointers, needs_work_escalation, esc_reason

    def _assemble_recall_block(
        self,
        *,
        is_fast: bool,
        veto_active: bool,
        unseen_entities: list[str],
        completeness_hdr: str,
        graph_hits: list[dict[str, Any]],
        hist_lines: list[str],
        t1_lines: list[str],
        t2_lines: list[str],
        t3_pointers: list[str],
        staleness_idx: StalenessIndex | None = None,
    ) -> tuple[str, bool, str]:
        sections: list[str] = []
        needs_esc = False
        esc_reason = ""
        max_chars = 460 if is_fast else 4600
        if veto_active and not t1_lines and not t2_lines:
            sections.append(f'[Workspace Memory: 0 verified records for "{unseen_entities[0]}". Do not substitute other projects.]')
        else:
            if completeness_hdr and graph_hits and not is_fast:
                sections.append(completeness_hdr)
            if hist_lines and not is_fast:
                sections.extend(hist_lines)
            if t1_lines:
                t1_joined = "\n".join(dict.fromkeys(t1_lines))
                if is_fast and len(t1_joined) > max_chars:
                    needs_esc, esc_reason = True, "micro_recall_exceeds_120_tok"
                    t1_joined = t1_joined[:max_chars].rsplit("\n", 1)[0].strip()
                elif len(t1_joined) > max_chars // 2:
                    t1_joined = t1_joined[: max_chars // 2].rstrip() + "\n... [use memory_search for more]"
                sections.append(t1_joined)
            if not is_fast and (t2_lines or graph_hits):
                g_lines = [f"- Graph Note `{gh['note_id']}` ({gh['title']}, {gh['source_uri']})" for gh in graph_hits[:12]]
                if staleness_idx is not None and not staleness_idx.is_empty():
                    g_lines = [staleness_idx.annotate_line(ln) for ln in g_lines]
                t2_inner = "\n".join(dict.fromkeys([*g_lines, *t2_lines]))
                used = sum(len(s) for s in sections)
                t2_budget = max(400, max_chars - used - 260)
                if len(t2_inner) > t2_budget:
                    t2_inner = t2_inner[:t2_budget].rstrip() + "\n... [use memory_search for more]"
                sections.append(make_nonce_envelope("archived_data", t2_inner, attrs={"taint": "T2"}, prefix="m"))
            if t3_pointers and not is_fast:
                sections.extend(t3_pointers[:3])
        block = "\n".join(s for s in sections if s.strip()).strip()
        if block:
            block = f"[Workspace Memory]\n{block}\n[/Workspace Memory]"
        return block, needs_esc, esc_reason

    def _load_global_shared_rules(self, conn: sqlite3.Connection, *, limit: int = 12) -> list[str]:
        rows = conn.execute(
            "SELECT text FROM memory_items "
            "WHERE kind = 'constraint' AND scope = 'global' AND status = 'active' "
            "AND valid_to IS NULL AND provenance <= ? "
            "ORDER BY recorded_at DESC LIMIT ?",
            (int(TrustTier.T1_HUMAN_DIRECT), int(limit)),
        ).fetchall()
        out: list[str] = []
        seen: set[str] = set()
        for r in rows:
            txt = scrub_memory_text(str(r["text"] or "")).strip()
            nk = normalize_key(txt)
            if txt and nk and nk not in seen:
                seen.add(nk)
                out.append(f"- [Shared rule]: {txt}")
        return out

    def _search_fts_rows(self, conn: sqlite3.Connection, user_text: str, recall_concepts: tuple[str, ...] | list[str]) -> list[sqlite3.Row]:
        fts_expr = sanitize_porter_fts5_query(" ".join([user_text, *list(recall_concepts), *infer_canonical_concepts(user_text)]))
        if not fts_expr:
            return []
        try:
            return conn.execute(
                "SELECT record_id, record_table, scope, provenance, title, body, "
                "bm25(memory_fts, 3.0, 2.5, 2.5, 1.0) AS score "
                "FROM memory_fts WHERE memory_fts MATCH ? ORDER BY score ASC LIMIT 24",
                (fts_expr,),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.debug("Memory FTS5 query skipped cleanly: %s", exc)
            return []

    def recall(
        self,
        *,
        user_text: str,
        thread_id: str,
        node_id: str,
        domain_scope: str = "general",
        execution_tier: str = "work",
        unanchored: bool = False,
        lineage_ids: set[str] | tuple[str, ...] = (),
        recall_concepts: tuple[str, ...] | list[str] = (),
        attached_note_ids: tuple[str, ...] | list[str] = (),
        is_natural_transition: bool = False,
        extra_mounts: tuple[ExtraMount, ...] = (),
    ) -> RecallResult:
        """Execute 4-step `<15ms` recall returning a KV-cache-safe non-persisted turn-tail block."""
        t0 = time.perf_counter()
        if unanchored:
            return RecallResult(elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2))
        conn = self.store.ro_conn()
        is_fast = execution_tier == "fast"
        max_prov = int(TrustTier.T1_HUMAN_DIRECT) if is_fast else int(TrustTier.T2_LOCAL_WORKSPACE)
        named_entities = _extract_named_entities(user_text)
        is_historical = bool(_HISTORICAL_RE.search(user_text or ""))
        lin_set = set(lineage_ids) | {node_id}
        unseen_entities = self._check_unseen_entities(conn, named_entities, max_prov)
        veto_active = bool(unseen_entities) and not is_historical

        fts_rows = self._search_fts_rows(conn, user_text, recall_concepts)
        graph_hits, completeness_hdr = ([], "") if is_fast else self._query_graph_two_hop(
            conn, query_text=user_text, named_entities=named_entities, max_prov=max_prov,
        )
        t1_lines, t2_lines, t3_pointers, needs_esc, esc_reason = self._hydrate_fts_candidates(
            conn, fts_rows=fts_rows, is_fast=is_fast, max_prov=max_prov, domain_scope=domain_scope,
            lin_set=lin_set, query_tags=_detect_tech_tags(user_text), query_low=(user_text or "").lower(),
            veto_active=veto_active, unseen_entities=unseen_entities, is_design_q=bool(_DESIGN_PROMPT_RE.search(user_text or "")),
            extra_mounts=extra_mounts,
        )
        if not veto_active:
            recent = [
                f"- [Recent Turn {rec['turn_id']} update]: {rec['text']}"
                for rec in self.store.get_recent_t1(thread_id=thread_id, node_id=node_id, domain_scope=domain_scope, query_text=user_text, lineage_ids=lin_set)
            ]
            existing_norm = {normalize_key(ln) for ln in (*recent, *t1_lines)}
            global_rules = [
                rule for rule in self._load_global_shared_rules(conn, limit=4 if is_fast else 12)
                if normalize_key(rule.split("]: ", 1)[-1]) not in existing_norm
                and not any(normalize_key(rule.split("]: ", 1)[-1]) in en for en in existing_norm)
            ]
            t1_lines = recent + global_rules + t1_lines
        hist_lines = self._query_historical_lineage(conn, user_text) if is_historical else []
        if hist_lines and is_fast:
            needs_esc, esc_reason = True, "historical_lineage_requires_work"
        if not veto_active:
            for lp in self._collect_open_loops(
                conn, query_text=user_text, is_commitment_query=bool(_COMMITMENT_QUERY_RE.search(user_text or "")),
                is_natural_transition=is_natural_transition, max_prov=max_prov,
            ):
                due_s = f" (due {lp['due_at']})" if lp.get("due_at") else ""
                prog_s = f" [progress: {lp['progress_note']}]" if lp.get("progress_note") else ""
                t1_lines.append(f"- Open loop{due_s}: {lp['title']}{prog_s}")

        staleness_idx: StalenessIndex | None = None
        if t1_lines or t2_lines or graph_hits:
            staleness_idx = self.store.get_staleness_index()
            if not staleness_idx.is_empty():
                t1_lines = [staleness_idx.annotate_line(ln) for ln in t1_lines]
                t2_lines = [staleness_idx.annotate_line(ln) for ln in t2_lines]

        block, over_esc, over_reason = self._assemble_recall_block(
            is_fast=is_fast, veto_active=veto_active, unseen_entities=unseen_entities,
            completeness_hdr=completeness_hdr, graph_hits=graph_hits, hist_lines=hist_lines,
            t1_lines=t1_lines, t2_lines=t2_lines, t3_pointers=t3_pointers,
            staleness_idx=staleness_idx,
        )
        if over_esc and not needs_esc:
            needs_esc, esc_reason = True, over_reason
        total_items = len(t1_lines) + len(t2_lines) + len(graph_hits) + len(hist_lines) + len(t3_pointers)
        max_taint = TrustTier.T2_LOCAL_WORKSPACE if (t2_lines or graph_hits) else TrustTier.T1_HUMAN_DIRECT
        return RecallResult(
            prompt_block=block, items_count=total_items, escalate_to_work=needs_esc, escalate_reason=esc_reason,
            taint_level=max_taint, elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            completeness_header=completeness_hdr, veto_triggered=veto_active and (total_items == 0),
        )


__all__ = ["MemoryRecallEngine", "RecallResult"]
