"""SQLite WAL + Porter FTS5 schema DDL and text/key sanitizers for MemoryStore."""
from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path

from stratum.contracts import TrustTier
from stratum.security import scrub_secrets, strip_bidi_and_control

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 1
_MAX_FTS_QUERY_CHARS = 200
_MAX_FTS_TOKENS = 14
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_./@-]+")
_NORM_KEY_RE = re.compile(r"[^a-z0-9._-]+")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS stack_notes (
    note_id            TEXT PRIMARY KEY,
    source_uri         TEXT NOT NULL,
    source_sha256      TEXT NOT NULL,
    doc_type           TEXT NOT NULL,
    doc_status         TEXT NOT NULL DEFAULT 'effective',
    effective_date     TEXT,
    valid_from         TEXT,
    valid_to           TEXT,
    superseded_by      TEXT,
    provenance         INTEGER NOT NULL,
    scope              TEXT NOT NULL DEFAULT 'global',
    title              TEXT NOT NULL,
    thesis             TEXT NOT NULL,
    precedence_md      TEXT NOT NULL DEFAULT '',
    invariants_md      TEXT NOT NULL,
    section_map_md     TEXT NOT NULL,
    canonical_concepts TEXT NOT NULL DEFAULT '',
    token_est          INTEGER NOT NULL DEFAULT 0,
    compiled_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_items (
    memory_id          TEXT PRIMARY KEY,
    kind               TEXT NOT NULL,
    subject_key        TEXT NOT NULL DEFAULT '',
    scope              TEXT NOT NULL,
    transferable       INTEGER NOT NULL DEFAULT 0,
    tech_tags          TEXT NOT NULL DEFAULT '',
    source_thread_id   TEXT NOT NULL,
    source_node_id     TEXT NOT NULL,
    source_turn_id     INTEGER NOT NULL DEFAULT 0,
    source_sha256      TEXT,
    trace_path         TEXT NOT NULL DEFAULT '',
    provenance         INTEGER NOT NULL,
    status             TEXT NOT NULL,
    confidence         REAL NOT NULL DEFAULT 0.85,
    text               TEXT NOT NULL,
    verbatim_anchors   TEXT NOT NULL DEFAULT '[]',
    canonical_concepts TEXT NOT NULL DEFAULT '',
    fact_hash          TEXT NOT NULL DEFAULT '',
    recorded_at        TEXT NOT NULL,
    retired_at         TEXT,
    valid_from         TEXT NOT NULL,
    valid_to           TEXT,
    superseded_by      TEXT,
    pending_reconcile  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS commitments (
    commitment_id        TEXT PRIMARY KEY,
    kind                 TEXT NOT NULL DEFAULT 'user_commitment',
    title                TEXT NOT NULL,
    owner                TEXT NOT NULL,
    status               TEXT NOT NULL,
    due_at               TEXT,
    lead_warn_days       INTEGER NOT NULL DEFAULT 7,
    waiting_on           TEXT NOT NULL DEFAULT '',
    progress_note        TEXT NOT NULL DEFAULT '',
    scope                TEXT NOT NULL DEFAULT 'global',
    source_thread_id     TEXT NOT NULL,
    source_node_id       TEXT NOT NULL,
    source_turn_id       INTEGER NOT NULL DEFAULT 0,
    source_note_id       TEXT,
    provenance           INTEGER NOT NULL,
    recorded_at          TEXT NOT NULL,
    resolved_at          TEXT,
    resolution_thread_id TEXT,
    resolution_turn_id   INTEGER,
    last_surfaced_at     TEXT
);

CREATE TABLE IF NOT EXISTS entities (
    entity_id          TEXT PRIMARY KEY,
    canonical_name     TEXT NOT NULL,
    entity_type        TEXT NOT NULL,
    normalized_key     TEXT NOT NULL UNIQUE,
    provenance         INTEGER NOT NULL,
    first_seen_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entity_aliases (
    alias_norm         TEXT NOT NULL,
    entity_id          TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE CASCADE,
    raw_alias          TEXT NOT NULL,
    source_ref         TEXT NOT NULL,
    provenance         INTEGER NOT NULL,
    PRIMARY KEY (alias_norm, entity_id)
);

CREATE TABLE IF NOT EXISTS memory_edges (
    edge_id            TEXT PRIMARY KEY,
    src_type           TEXT NOT NULL,
    src_id             TEXT NOT NULL,
    rel_type           TEXT NOT NULL,
    dst_type           TEXT NOT NULL,
    dst_id             TEXT NOT NULL,
    citation_loc       TEXT NOT NULL DEFAULT '',
    valid_from         TEXT NOT NULL,
    valid_to           TEXT,
    provenance         INTEGER NOT NULL,
    confidence         REAL NOT NULL DEFAULT 0.90
);

CREATE TABLE IF NOT EXISTS forget_tombstones (
    tombstone_id       TEXT PRIMARY KEY,
    kind               TEXT NOT NULL,
    target_ref         TEXT NOT NULL,
    source_thread_id   TEXT,
    source_turn_id     INTEGER,
    fact_hash          TEXT,
    normalized_terms   TEXT NOT NULL DEFAULT '[]',
    mode               TEXT NOT NULL,
    created_at         TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    record_id UNINDEXED,
    record_table UNINDEXED,
    scope UNINDEXED,
    provenance UNINDEXED,
    title,
    canonical_concepts,
    entities_text,
    body,
    tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS memory_vectors (
    record_id          TEXT PRIMARY KEY,
    record_table       TEXT NOT NULL,
    model_id           TEXT NOT NULL,
    dims               INTEGER NOT NULL,
    vec_int8           BLOB NOT NULL,
    vec_scale          REAL NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notes_active  ON stack_notes(doc_status, valid_to, source_uri);
CREATE INDEX IF NOT EXISTS idx_items_active  ON memory_items(status, valid_to, scope, provenance);
CREATE INDEX IF NOT EXISTS idx_items_kind    ON memory_items(kind, provenance, recorded_at);
CREATE INDEX IF NOT EXISTS idx_items_global_rules ON memory_items(recorded_at DESC) WHERE kind = 'constraint' AND scope = 'global' AND status = 'active' AND valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_items_subject ON memory_items(subject_key, status, valid_to);
CREATE INDEX IF NOT EXISTS idx_items_pending ON memory_items(pending_reconcile, recorded_at);
CREATE INDEX IF NOT EXISTS idx_items_turn    ON memory_items(source_thread_id, source_turn_id);
CREATE INDEX IF NOT EXISTS idx_commit_open   ON commitments(status, due_at);
CREATE INDEX IF NOT EXISTS idx_commit_turn   ON commitments(source_thread_id, source_turn_id);
CREATE INDEX IF NOT EXISTS idx_edges_src     ON memory_edges(src_id, valid_to, rel_type, provenance);
CREATE INDEX IF NOT EXISTS idx_edges_dst     ON memory_edges(dst_id, valid_to, rel_type, provenance);
CREATE INDEX IF NOT EXISTS idx_alias_norm    ON entity_aliases(alias_norm, provenance);
CREATE INDEX IF NOT EXISTS idx_tomb_turn     ON forget_tombstones(kind, source_thread_id, source_turn_id);
"""


def normalize_key(raw: str) -> str:
    """Normalize an entity name, alias, or subject slot into a lowercase stable key."""
    clean = strip_bidi_and_control(raw or "").strip().lower()
    return _NORM_KEY_RE.sub(" ", clean).strip()


def fact_hash_for(text: str) -> str:
    """Return deterministic 16-hex hash of normalized memory text for exact turn_fact tombstones."""
    norm = " ".join(normalize_key(text).split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]




def scrub_memory_text(raw: str) -> str:
    """Strip BiDi/control chars, em dashes, and secret-like tokens from stored or rendered memory text."""
    clean = scrub_secrets(strip_bidi_and_control(raw or ""))
    return re.sub(r"\s*\u2014\s*", " - ", clean).strip()



def sanitize_porter_fts5_query(raw_query: str) -> str:
    """Build an injection-proof Porter FTS5 OR/prefix expression from untrusted query text."""
    cleaned = strip_bidi_and_control(raw_query or "").strip()[:_MAX_FTS_QUERY_CHARS]
    if not cleaned:
        return ""
    tokens: list[str] = []
    seen: set[str] = set()
    for tok in _FTS_TOKEN_RE.findall(cleaned):
        safe = tok.replace('"', "").strip(".-/")
        low = safe.lower()
        if not safe or len(safe) < 2 or low in seen:
            continue
        seen.add(low)
        tokens.append(f'"{safe}"*')
        if len(tokens) >= _MAX_FTS_TOKENS:
            break
    return " OR ".join(tokens)


def _clamp_prov(val: Any, default: int = int(TrustTier.T3_EXTERNAL_UNTRUSTED)) -> int:
    try:
        return max(0, min(3, int(val)))
    except (TypeError, ValueError):
        return default


def _chmod_0600_quiet(path: Path) -> None:
    if os.name == "posix" and path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            logger.debug("Unable to chmod 0600 on %s: %s", path.name, exc)
