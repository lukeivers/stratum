"""Pure L1 transition extraction and read-time multi-hop staleness indexing over `memory.sqlite`.

Guarantees:
  - Single source of truth for migration/retirement parsing shared by write-path consolidation
    (`memory_consolidator.py`) and read-time recall annotation (`memory_recall.py`).
  - Wall-3 provenance ceiling: only human-authored T1 decisions (`provenance <= T1_HUMAN_DIRECT`)
    can retire or replace values; untrusted T2/T3 workspace or web artifacts can never poison flags.
  - Non-destructive multi-hop awareness: follows replacement chains (with rollback support),
    versioned stems (guarded against same-product upgrades like Postgres 16 -> Postgres 17),
    and bounded fixpoint co-occurrence linking for aliases and downstream components, annotating
    matching recall lines with `[check: ...]` instead of silently deleting partial facts or docs.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from stratum.contracts import TrustTier
from stratum.memory_schema import normalize_key, sanitize_porter_fts5_query

logger = logging.getLogger(__name__)

_MIGRATION_PAIR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\bmoved\s+(?:(?:[a-z0-9_-]+\s+){0,3})?(?:off|from)\s+([A-Za-z0-9_. -]{2,40}?)\s+(?:to|onto)\s+([A-Za-z0-9_. -]{2,48})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bswitched\s+(?:(?:[a-z0-9_-]+\s+){0,3})?from\s+([A-Za-z0-9_. -]{2,40}?)\s+to\s+([A-Za-z0-9_. -]{2,48})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bswitched\s+(?!from\b|off\b)((?:(?!\bfrom\b)[A-Za-z0-9_. -]){2,36}?)\s+to\s+([A-Za-z0-9_. -]{2,48})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bmigrated\s+(?:(?:[a-z0-9_-]+\s+){0,3})?from\s+([A-Za-z0-9_. -]{2,40}?)\s+to\s+([A-Za-z0-9_. -]{2,48})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bmigrated\s+(?!from\b|off\b)((?:(?!\bfrom\b)[A-Za-z0-9_. -]){2,36}?)\s+to\s+([A-Za-z0-9_. -]{2,48})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\breplac(?:ed|ing)\s+([A-Za-z0-9_. -]{2,40}?)\s+with\s+([A-Za-z0-9_. -]{2,48})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bdropped\s+([A-Za-z0-9_. -]{2,40}?)\s+(?:for|in\s+favor\s+of)\s+([A-Za-z0-9_. -]{2,48})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\binstead\s+of\s+([A-Za-z0-9_. -]{2,40}?)[,\s]+(?:(?:we(?:'re|\s+are)?\s+)?(?:use|using|switched\s+to|moved\s+to))\s+([A-Za-z0-9_. -]{2,48})",
        re.IGNORECASE,
    ),
)

_RETIRED_ONLY_PAT = re.compile(
    r"\b((?:[A-Z][A-Za-z0-9_.-]{1,24}\s+)?[A-Za-z][A-Za-z0-9_.-]{1,28}(?:\s+v?\d+(?:\.\d+)*)?)"
    r"\s+(?:is|has\s+been)\s+(?:dead|retired|deprecated|gone|sunset|decommissioned)\b",
    re.IGNORECASE,
)

_TRAILING_CLAUSE_RE = re.compile(
    r"\s+(?:for|in|on|at|as|because|since|due\s+to|across|throughout|everywhere|now|today|yesterday|last\s+\w+|this\s+\w+|until|except|after|before|with|without|from|by|per|to)\b.*$",
    re.IGNORECASE,
)
_LEADING_FILLER_RE = re.compile(
    r"^(?:(?:by\s+the\s+way|btw|actually|also|note|fyi|update|yes|no|so|and|but|because|since|when|while|however|remember\s+that|from\s+now\s+on|"
    r"the|our|my|this|that|old|legacy|previous|former|current|using|use|we|all)(?:\s*[,:]\s*|\s+))+",
    re.IGNORECASE,
)
_VERSION_SUFFIX_RE = re.compile(r"^(.+?)\s+v?\d+(?:\.\d+)*$", re.IGNORECASE)
_PARTIAL_RETENTION_PAT = re.compile(
    r"\b(?:keep(?:ing)?|still\s+(?:use|uses|using|on|points?|pointing|runs?|running)|"
    r"stay(?:s|ing)?\s+on|remain(?:s|ing)?\s+(?:on|in)|until\s+|except\b|exception\b|"
    r"carve[- ]?out|only\s+for\b|for\s+legacy\b|for\s+now\b)\b",
    re.IGNORECASE,
)
_RETIREMENT_STATEMENT_PAT = re.compile(
    r"\b(?:is|has\s+been)\s+(?:dead|retired|deprecated|gone|sunset|decommissioned)\b",
    re.IGNORECASE,
)

_SPAN_STOPWORDS = frozenset({
    "it", "this", "that", "them", "they", "we", "our", "us", "you", "your", "i", "my",
    "one", "all", "old", "new", "here", "there", "now", "then", "use", "using", "used",
    "everything", "anything", "something", "nothing", "way", "default", "production",
    "prod", "staging", "dev", "main", "master", "code", "app", "service", "system",
})

# Distinctive technical identifier patterns for transitive alias/component linking.
_CAMEL_IDENT_RE = re.compile(r"\b[A-Z][a-z0-9]+[A-Z][A-Za-z0-9_]*\b")
_SNAKE_KEBAB_IDENT_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)+\b")
_ALLCAPS_IDENT_RE = re.compile(r"\b[A-Z][A-Z0-9_]{3,}\b")
_PROPER_IDENT_RE = re.compile(r"\b[A-Z][a-z][A-Za-z0-9]{1,28}\b")
_SKIP_ID_PREFIX_RE = re.compile(r"^(?:mem|sn|cmt|edg|ent|tmb|ckpt|run|turn|slot|rule)[_-]", re.IGNORECASE)

_COMMON_HYPHEN_WORDS = frozenset({
    "follow-up", "real-time", "read-only", "built-in", "long-term", "short-term",
    "end-to-end", "in-app", "up-to-date", "high-level", "low-level", "one-click",
    "two-phase", "multi-hop", "single-hop", "bi-temporal", "anti-laundering",
    "force-push", "carve-out", "opt-in", "opt-out", "on-time", "non-renewal",
    "auto-renewal", "dead-letter", "rate-limit", "cross-topic", "turn-end",
    "local-first", "zero-dep", "pre-compiled", "post-fold", "mid-turn",
})

_GENERIC_IDENT_STOPWORDS = frozenset({
    # Common sentence starters, pronouns, conjunctions, verbs, time words
    "the", "this", "that", "these", "those", "there", "their", "they", "them",
    "our", "your", "his", "her", "its", "who", "what", "when", "where", "which", "why", "how",
    "always", "never", "remember", "please", "note", "notes", "important", "warning",
    "rule", "rules", "from", "going", "forward", "instead", "switched", "moved",
    "migrated", "replaced", "dropped", "retired", "deprecated", "keep", "keeping",
    "still", "stay", "remain", "until", "except", "exception", "only", "also",
    "however", "because", "since", "during", "after", "before", "without", "within",
    "about", "above", "below", "between", "through", "across", "every", "each",
    "some", "most", "many", "more", "less", "just", "very", "well", "good", "best",
    "here", "today", "yesterday", "tomorrow", "monday", "tuesday", "wednesday",
    "thursday", "friday", "saturday", "sunday", "january", "february", "march",
    "april", "june", "july", "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
    "yes", "true", "false", "none", "null", "check", "mentions", "linked",
    # Recall block chrome & generic engineering/domain nouns (never transitive taint bridges)
    "workspace", "memory", "recent", "turn", "update", "shared", "open", "loop",
    "stack", "graph", "invariants", "sections", "summary", "section", "episode",
    "checkpoint", "reusable", "precedent", "recorded", "decision", "fact", "facts",
    "archived", "data", "untrusted", "pointer", "exhaustive", "scan", "active",
    "project", "service", "services", "server", "servers", "client", "clients",
    "system", "systems", "cluster", "region", "deploy", "deployment", "config",
    "configuration", "runbook", "policy", "policies", "docs", "document", "spec",
    "schema", "table", "index", "query", "queries", "cache", "database", "login",
    "auth", "billing", "invoice", "invoices", "payment", "payments", "analytics",
    "monitoring", "logging", "metrics", "security", "network", "storage", "queue",
    "worker", "workers", "pipeline", "pipelines", "backend", "frontend", "infra",
    "infrastructure", "prod", "production", "staging", "local", "global", "default",
    "primary", "secondary", "backup", "legacy", "admin", "user", "users", "team",
    "app", "api", "cli", "web", "test", "tests", "testing", "build", "release",
    "main", "master", "branch", "repo", "repository", "file", "files", "path",
    "error", "errors", "warning", "warnings", "status", "health", "check", "checks",
    "timeout", "retry", "retries", "limit", "limits", "quota", "budget", "cost",
    "http", "https", "json", "yaml", "toml", "html", "css", "sql", "utf", "ascii",
    "true", "false", "todo", "fixme", "note", "info", "debug", "warn",
})

_MAX_FULL_CORPUS_ROWS = 500
_MAX_FIXPOINT_HOPS = 6


@dataclass(frozen=True)
class TransitionRecord:
    old_raw: str
    old_norm: str
    new_raw: str
    new_norm: str
    date_str: str = ""


@dataclass(frozen=True)
class _RetiredTarget:
    display_old: str
    replacement: str
    date_str: str
    via_alias: str = ""


def _clean_entity_span(raw: str) -> str:
    s = (raw or "").strip(" \t\r\n.,;:!?\"'`()[]{}")
    if not s:
        return ""
    s = _TRAILING_CLAUSE_RE.sub("", s).strip(" \t\r\n.,;:!?\"'`()[]{}")
    s = _LEADING_FILLER_RE.sub("", s).strip(" \t\r\n.,;:!?\"'`()[]{}")
    s = re.sub(r"\s+", " ", s)
    if len(s) < 2 or len(s) > 40:
        return ""
    if normalize_key(s) in _SPAN_STOPWORDS:
        return ""
    if not re.search(r"[A-Za-z]", s):
        return ""
    return s


def strip_version_stem(raw: str) -> str:
    """Return base product stem if `raw` has a trailing version (e.g. `Postgres 16` -> `Postgres`)."""
    cleaned = (raw or "").strip()
    m = _VERSION_SUFFIX_RE.match(cleaned)
    if not m:
        return ""
    stem = m.group(1).strip()
    nstem = normalize_key(stem)
    if len(nstem) < 3 or nstem in _SPAN_STOPWORDS:
        return ""
    return stem


def is_partial_retention(text: str) -> bool:
    """Return True if sentence expresses a scoped carve-out or partial retention (do not hard-delete)."""
    return bool(_PARTIAL_RETENTION_PAT.search(text or ""))


def word_boundary_mentions(text: str, token: str) -> bool:
    """Case-insensitive word-boundary match for `token` inside `text`."""
    tok = (token or "").strip()
    if len(tok) < 2 or not text:
        return False
    escaped = re.escape(tok)
    pat = rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])"
    return bool(re.search(pat, text, re.IGNORECASE))


def extract_transitions(text: str, *, date_str: str = "") -> list[TransitionRecord]:
    """Extract normalized `(old -> new)` or `(old -> '')` transitions from a single sentence or note."""
    body = (text or "").strip()
    if not body:
        return []
    out: list[TransitionRecord] = []
    seen: set[tuple[str, str]] = set()
    for pat in _MIGRATION_PAIR_PATTERNS:
        for m in pat.finditer(body):
            old_raw = _clean_entity_span(m.group(1))
            new_raw = _clean_entity_span(m.group(2))
            old_norm = normalize_key(old_raw)
            new_norm = normalize_key(new_raw)
            if not old_norm or not new_norm or old_norm == new_norm:
                continue
            if len(old_norm) < 2 or len(new_norm) < 2:
                continue
            pair = (old_norm, new_norm)
            if pair not in seen:
                seen.add(pair)
                out.append(TransitionRecord(old_raw=old_raw, old_norm=old_norm, new_raw=new_raw, new_norm=new_norm, date_str=date_str))
    for m in _RETIRED_ONLY_PAT.finditer(body):
        old_raw = _clean_entity_span(m.group(1))
        old_norm = normalize_key(old_raw)
        if not old_norm or len(old_norm) < 3:
            continue
        if any(o == old_norm for o, _ in seen):
            continue
        pair = (old_norm, "")
        if pair not in seen:
            seen.add(pair)
            out.append(TransitionRecord(old_raw=old_raw, old_norm=old_norm, new_raw="", new_norm="", date_str=date_str))
    return out


def slot_slug_for_value(raw_value: str) -> str:
    """Build a deterministic `normalize_key`-safe slot identifier from a retired value."""
    nval = normalize_key(raw_value)
    slug = re.sub(r"[^a-z0-9]+", "_", nval).strip("_")[:48]
    return f"slot_{slug}" if slug else ""


def _extract_distinctive_identifiers(text: str) -> list[tuple[str, str]]:
    """Return `(norm, raw)` pairs for distinctive technical/proper identifiers in `text`."""
    if not text:
        return []
    found: dict[str, str] = {}

    def _add(tok: str) -> None:
        raw = tok.strip("._-")
        if len(raw) < 3 or len(raw) > 36:
            return
        if _SKIP_ID_PREFIX_RE.match(raw):
            return
        norm = normalize_key(raw)
        if not norm or len(norm) < 3:
            return
        if norm in _GENERIC_IDENT_STOPWORDS or norm in _COMMON_HYPHEN_WORDS or norm in _SPAN_STOPWORDS:
            return
        if norm.isdigit():
            return
        if norm not in found:
            found[norm] = raw

    for m in _CAMEL_IDENT_RE.finditer(text):
        _add(m.group(0))
    for m in _SNAKE_KEBAB_IDENT_RE.finditer(text):
        _add(m.group(0))
    for m in _ALLCAPS_IDENT_RE.finditer(text):
        _add(m.group(0))
    for m in _PROPER_IDENT_RE.finditer(text):
        _add(m.group(0))
    return list(found.items())


def _resolve_chain_targets(
    transitions: list[TransitionRecord],
) -> tuple[dict[str, _RetiredTarget], dict[str, set[str]]]:
    """Resolve multi-hop chains (including rollbacks & version stems) into active retired targets."""
    raw_edges: dict[str, tuple[str, str, str, str]] = {}
    active_values: set[str] = set()
    for tr in transitions:
        # If a previously retired value is adopted again (rollback), un-retire it.
        if tr.new_norm:
            raw_edges.pop(tr.new_norm, None)
            active_values.add(tr.new_norm)
            new_stem = normalize_key(strip_version_stem(tr.new_raw))
            if new_stem:
                active_values.add(new_stem)
        raw_edges[tr.old_norm] = (tr.old_raw, tr.new_raw, tr.new_norm, tr.date_str)
        active_values.discard(tr.old_norm)

    retired: dict[str, _RetiredTarget] = {}
    repl_norms: dict[str, set[str]] = {}
    for old_norm, (old_raw, new_raw, new_norm, date_str) in raw_edges.items():
        cur_norm = new_norm
        cur_raw = new_raw
        cur_date = date_str
        visited = {old_norm}
        while cur_norm and cur_norm in raw_edges and cur_norm not in visited:
            visited.add(cur_norm)
            _, nxt_raw, nxt_norm, nxt_date = raw_edges[cur_norm]
            cur_raw = nxt_raw or cur_raw
            cur_date = nxt_date or cur_date
            cur_norm = nxt_norm
        if cur_norm == old_norm:
            continue
        final_repl = cur_raw if cur_norm else ""
        retired[old_norm] = _RetiredTarget(display_old=old_raw, replacement=final_repl, date_str=cur_date)
        rset: set[str] = set()
        if cur_norm:
            rset.add(cur_norm)
            rstem = normalize_key(strip_version_stem(final_repl))
            if rstem:
                rset.add(rstem)
        repl_norms[old_norm] = rset

    # Add versioned base stems (e.g. Postgres 16 -> DuckDB also flags bare "Postgres",
    # EXCEPT when replacement shares the stem, e.g. Postgres 16 -> Postgres 17).
    stem_additions: dict[str, _RetiredTarget] = {}
    stem_repls: dict[str, set[str]] = {}
    for old_norm, info in retired.items():
        stem_raw = strip_version_stem(info.display_old)
        stem_norm = normalize_key(stem_raw)
        if not stem_norm or stem_norm in retired or stem_norm in active_values:
            continue
        repl_set = repl_norms.get(old_norm, set())
        if stem_norm in repl_set or any(stem_norm == rn or rn.startswith(f"{stem_norm} ") for rn in repl_set):
            continue
        stem_additions[stem_norm] = _RetiredTarget(
            display_old=f"{stem_raw} ({info.display_old})",
            replacement=info.replacement,
            date_str=info.date_str,
        )
        stem_repls[stem_norm] = repl_set
    retired.update(stem_additions)
    repl_norms.update(stem_repls)
    return retired, repl_norms


def _load_corpus_texts(conn: sqlite3.Connection, seed_terms: list[str]) -> list[str]:
    """Load relevant T1/T2 corpus texts without full-table scanning huge 10K-row stores."""
    is_large = conn.execute(
        "SELECT 1 FROM memory_items LIMIT 1 OFFSET ?",
        (_MAX_FULL_CORPUS_ROWS,),
    ).fetchone() is not None
    texts: list[str] = []
    if not is_large:
        rows = conn.execute(
            "SELECT text FROM memory_items WHERE provenance <= ? AND status IN ('active','superseded') "
            "ORDER BY recorded_at ASC",
            (int(TrustTier.T2_LOCAL_WORKSPACE),),
        ).fetchall()
        texts.extend(str(r["text"] or "") for r in rows if r["text"])
        note_rows = conn.execute(
            "SELECT title, thesis, invariants_md FROM stack_notes "
            "WHERE doc_status NOT IN ('superseded','expired','archived') AND valid_to IS NULL AND provenance <= ?",
            (int(TrustTier.T2_LOCAL_WORKSPACE),),
        ).fetchall()
        for nr in note_rows:
            blob = f"{nr['title'] or ''}\n{nr['thesis'] or ''}\n{nr['invariants_md'] or ''}".strip()
            if blob:
                texts.append(blob)
        return texts

    # Large store (>500 rows): 2-round FTS5 frontier fetch + recent superseded items.
    frontier = list(seed_terms[:12])
    seen_texts: set[str] = set()
    for _round in range(2):
        fts_q = sanitize_porter_fts5_query(" ".join(frontier[:14]))
        if not fts_q:
            break
        round_hits: list[str] = []
        try:
            fts_rows = conn.execute(
                "SELECT title, body FROM memory_fts WHERE memory_fts MATCH ? AND provenance <= ? LIMIT 120",
                (fts_q, int(TrustTier.T2_LOCAL_WORKSPACE)),
            ).fetchall()
            for fr in fts_rows:
                blob = f"{fr['title'] or ''} {fr['body'] or ''}".strip()
                if blob and blob not in seen_texts:
                    seen_texts.add(blob)
                    texts.append(blob)
                    round_hits.append(blob)
        except sqlite3.OperationalError as exc:
            logger.debug("Staleness FTS corpus seed skipped: %s", exc)
            break
        next_idents: list[str] = []
        for hit in round_hits:
            for idn, _ in _extract_distinctive_identifiers(hit):
                if idn not in frontier and idn not in next_idents:
                    next_idents.append(idn)
                    if len(next_idents) >= 14:
                        break
            if len(next_idents) >= 14:
                break
        if not next_idents:
            break
        frontier = next_idents
    sup_rows = conn.execute(
        "SELECT text FROM memory_items WHERE status = 'superseded' AND provenance <= ? ORDER BY recorded_at DESC LIMIT 120",
        (int(TrustTier.T2_LOCAL_WORKSPACE),),
    ).fetchall()
    for r in sup_rows:
        txt = str(r["text"] or "")
        if txt and txt not in seen_texts:
            seen_texts.add(txt)
            texts.append(txt)
    return texts


def _collect_cooccurrence_docs(
    corpus_texts: list[str],
    all_repls: set[str],
) -> tuple[list[tuple[str, list[tuple[str, str]], set[str]]], dict[str, int], dict[str, set[str]]]:
    """Extract non-transition docs, identifier frequencies, and replacement co-occurrences."""
    docs: list[tuple[str, list[tuple[str, str]], set[str]]] = []
    ident_doc_count: dict[str, int] = {}
    cooccurs_with_repl: dict[str, set[str]] = {}
    for txt in corpus_texts:
        trs = extract_transitions(txt)
        idents = _extract_distinctive_identifiers(txt)
        if trs:
            present_repls = {tr.new_norm for tr in trs if tr.new_norm}
            for idn, _ in idents:
                cooccurs_with_repl.setdefault(idn, set()).update(present_repls)
            continue
        id_norms = {n for n, _ in idents}
        for n in id_norms:
            ident_doc_count[n] = ident_doc_count.get(n, 0) + 1
        present_repls = {rn for rn in all_repls if word_boundary_mentions(txt, rn)}
        if present_repls:
            for idn in id_norms:
                cooccurs_with_repl.setdefault(idn, set()).update(present_repls)
        docs.append((txt, idents, id_norms))
    return docs, ident_doc_count, cooccurs_with_repl


def _propagate_cooccurrence_aliases(
    corpus_texts: list[str],
    direct_retired: dict[str, _RetiredTarget],
    repl_norms: dict[str, set[str]],
) -> dict[str, _RetiredTarget]:
    """Run bounded fixpoint tying identifiers to retired values when never co-occurring with replacement."""
    if not corpus_texts or not direct_retired:
        return {}
    all_repls: set[str] = set()
    for rset in repl_norms.values():
        all_repls.update(rset)
    docs, ident_doc_count, cooccurs_with_repl = _collect_cooccurrence_docs(corpus_texts, all_repls)
    if not docs:
        return {}

    linked: dict[str, _RetiredTarget] = {}
    tainted_terms: dict[str, tuple[str, _RetiredTarget]] = {
        rn: (rn, info) for rn, info in direct_retired.items()
    }
    direct_keys = set(direct_retired.keys())

    for _hop in range(_MAX_FIXPOINT_HOPS):
        newly_added: dict[str, tuple[str, _RetiredTarget]] = {}
        cand_hits: dict[str, dict[str, tuple[int, str, _RetiredTarget]]] = {}
        for txt, idents, id_norms in docs:
            matched_tainted = [
                (root_norm, t_info)
                for t_norm, (root_norm, t_info) in tainted_terms.items()
                if (t_norm in id_norms) or (t_norm in direct_keys and word_boundary_mentions(txt, t_norm))
            ]
            if not matched_tainted:
                continue
            for id_norm, id_raw in idents:
                if id_norm in tainted_terms or id_norm in all_repls:
                    continue
                for root_norm, t_info in matched_tainted:
                    rset = repl_norms.get(root_norm, set())
                    if rset and (cooccurs_with_repl.get(id_norm, set()) & rset):
                        continue
                    slot = cand_hits.setdefault(id_norm, {})
                    prev_cnt, _, _ = slot.get(root_norm, (0, id_raw, t_info))
                    slot[root_norm] = (prev_cnt + 1, id_raw, t_info)

        for id_norm, roots in cand_hits.items():
            if len(roots) != 1:
                continue
            root_norm, (hit_cnt, id_raw, t_info) = next(iter(roots.items()))
            total_df = ident_doc_count.get(id_norm, hit_cnt)
            if (total_df - hit_cnt) >= 10 and (hit_cnt / max(1, total_df)) < 0.15:
                continue
            target = _RetiredTarget(
                display_old=t_info.display_old,
                replacement=t_info.replacement,
                date_str=t_info.date_str,
                via_alias=id_raw,
            )
            newly_added[id_norm] = (root_norm, target)
            linked[id_norm] = target

        if not newly_added:
            break
        tainted_terms.update(newly_added)

    return linked


class StalenessIndex:
    """Read-time non-destructive staleness annotator derived from T1 transitions."""

    def __init__(
        self,
        *,
        direct_retired: dict[str, _RetiredTarget] | None = None,
        linked_retired: dict[str, _RetiredTarget] | None = None,
        repl_norms: dict[str, set[str]] | None = None,
    ) -> None:
        self._direct: dict[str, _RetiredTarget] = dict(direct_retired or {})
        self._linked: dict[str, _RetiredTarget] = dict(linked_retired or {})
        self._repl_norms: dict[str, set[str]] = dict(repl_norms or {})
        # Longest terms first so "postgres 16" matches before bare "postgres"
        self._direct_order: tuple[str, ...] = tuple(sorted(self._direct.keys(), key=len, reverse=True))
        self._linked_order: tuple[str, ...] = tuple(sorted(self._linked.keys(), key=len, reverse=True))

    @classmethod
    def build_from_conn(cls, conn: sqlite3.Connection) -> "StalenessIndex":
        """Build index from T1 transitions (`<0.05ms` early exit when no transitions exist)."""
        rows = conn.execute(
            "SELECT text, valid_from, recorded_at FROM memory_items "
            "WHERE kind IN ('decision', 'architectural_precedent') AND provenance <= ? "
            "ORDER BY recorded_at ASC, source_turn_id ASC, rowid ASC",
            (int(TrustTier.T1_HUMAN_DIRECT),),
        ).fetchall()
        if not rows:
            return cls()
        transitions: list[TransitionRecord] = []
        for r in rows:
            dstr = str(r["valid_from"] or r["recorded_at"] or "")[:10]
            transitions.extend(extract_transitions(str(r["text"] or ""), date_str=dstr))
        if not transitions:
            return cls()

        direct_retired, repl_norms = _resolve_chain_targets(transitions)
        if not direct_retired:
            return cls()
        seed_terms = list(direct_retired.keys())
        corpus = _load_corpus_texts(conn, seed_terms)
        linked_retired = _propagate_cooccurrence_aliases(corpus, direct_retired, repl_norms)
        return cls(direct_retired=direct_retired, linked_retired=linked_retired, repl_norms=repl_norms)

    def is_empty(self) -> bool:
        return not self._direct and not self._linked

    def touches_text(self, text: str) -> bool:
        """Return True if `text` mentions any retired, linked, or active replacement term."""
        if self.is_empty() or not text:
            return False
        for tok in self._direct_order:
            if word_boundary_mentions(text, tok):
                return True
        for tok in self._linked_order:
            if word_boundary_mentions(text, tok):
                return True
        for rset in self._repl_norms.values():
            for rtok in rset:
                if word_boundary_mentions(text, rtok):
                    return True
        return False

    def _format_flag_part(self, info: _RetiredTarget) -> str:
        subject = f"{info.via_alias} (linked to {info.display_old})" if info.via_alias else info.display_old
        on_date = f" on {info.date_str}" if info.date_str else ""
        if info.replacement:
            return f"mentions {subject}, replaced (now {info.replacement}){on_date}"
        return f"mentions {subject}, retired{on_date}"

    def _mentions_replacement(self, text: str, info: _RetiredTarget) -> bool:
        if not info.replacement:
            return False
        if word_boundary_mentions(text, info.replacement):
            return True
        rstem = strip_version_stem(info.replacement)
        if not rstem:
            return False
        # Do not let a shared product stem (e.g. Postgres 16 -> Postgres 17) hide a stale old version.
        if word_boundary_mentions(info.display_old, rstem):
            return False
        return word_boundary_mentions(text, rstem)

    def match_flags(self, text: str) -> list[str]:
        """Return up to 2 compact staleness check reasons for `text`, or empty list if current."""
        if self.is_empty() or not text:
            return []
        flags: list[str] = []
        seen_roots: set[str] = set()
        is_ret_stmt = bool(_RETIREMENT_STATEMENT_PAT.search(text))

        for tok in self._direct_order:
            if not word_boundary_mentions(text, tok):
                continue
            info = self._direct[tok]
            root_key = normalize_key(info.display_old)
            if root_key in seen_roots:
                continue
            if self._mentions_replacement(text, info):
                continue
            if not info.replacement and is_ret_stmt:
                continue
            seen_roots.add(root_key)
            flags.append(self._format_flag_part(info))
            if len(flags) >= 2:
                return flags

        for tok in self._linked_order:
            if not word_boundary_mentions(text, tok):
                continue
            info = self._linked[tok]
            root_key = normalize_key(info.display_old)
            if root_key in seen_roots:
                continue
            if self._mentions_replacement(text, info):
                continue
            seen_roots.add(root_key)
            flags.append(self._format_flag_part(info))
            if len(flags) >= 2:
                return flags

        return flags

    def annotate_line(self, line: str) -> str:
        """Prefix a recalled bullet or multi-line note item with `[check: ...]` if stale."""
        if self.is_empty() or not line:
            return line
        flags = self.match_flags(line)
        if not flags:
            return line
        tag = f"[check: {'; '.join(flags)}]"
        if line.startswith("- "):
            return f"- {tag} {line[2:]}"
        return f"{tag} {line}"


__all__ = [
    "StalenessIndex",
    "TransitionRecord",
    "extract_transitions",
    "is_partial_retention",
    "slot_slug_for_value",
    "strip_version_stem",
    "word_boundary_mentions",
]
