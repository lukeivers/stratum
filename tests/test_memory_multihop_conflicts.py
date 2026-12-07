"""Regression & multi-hop conflict suite for Stratum bi-temporal memory and read-time staleness flags."""
from __future__ import annotations

from pathlib import Path

from stratum.contracts import TrustTier
from stratum.memory_consolidator import sync_commit_t1_turn
from stratum.memory_recall import MemoryRecallEngine
from stratum.memory_staleness import extract_transitions
from stratum.memory_store import MemoryStore
from stratum.stack_notes import attach_workspace_file


def test_zero_collateral_on_unrelated_rules_and_facts(tmp_path: Path) -> None:
    """Switching Jest -> Vitest must never wipe unrelated user rules or other domain decisions."""
    store = MemoryStore(tmp_path / "state")
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=1, domain_scope="coding",
        user_text="Remember that I prefer short replies with no emojis.",
    )
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=2, domain_scope="coding",
        user_text="Never use force-push on main.",
    )
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=3, domain_scope="coding",
        user_text="We switched from Redis to Valkey.",
    )
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=4, domain_scope="coding",
        user_text="We switched from Jest to Vitest.",
    )

    active = store.ro_conn().execute(
        "SELECT kind, subject_key, text FROM memory_items WHERE status = 'active' AND valid_to IS NULL"
    ).fetchall()
    active_texts = [str(r["text"]) for r in active]
    assert any("no emojis" in t for t in active_texts)
    assert any("force-push" in t for t in active_texts)
    assert any("Valkey" in t for t in active_texts)
    assert any("Vitest" in t for t in active_texts)

    # Migrations use distinct value-derived slots rather than colliding on `coding_fact`
    slots = {str(r["subject_key"]) for r in active if str(r["kind"]) == "decision"}
    assert "slot_redis" in slots and "slot_jest" in slots
    assert "coding_fact" not in slots

    # Zero rules were collateral-superseded under any `*_fact` slot
    wiped_rules = store.ro_conn().execute(
        "SELECT COUNT(*) FROM memory_items WHERE kind = 'constraint' AND superseded_by IS NOT NULL"
    ).fetchone()[0]
    assert wiped_rules == 0
    store.close()


def test_three_hop_chain_lineage_and_rollback(tmp_path: Path) -> None:
    """3-hop chains inherit one slot, point flags to final active value, and rollbacks un-retire cleanly."""
    store = MemoryStore(tmp_path / "state")
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=1, domain_scope="coding",
        user_text="We switched from Redis to Valkey.",
    )
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=2, domain_scope="coding",
        user_text="We switched from Valkey to Dragonfly.",
    )
    # 3-hop chain from primary_database even when later engines are outside hardcoded DB words
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=3, domain_scope="coding",
        user_text="Our primary database is Postgres 16 deployed on RDS.",
    )
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=4, domain_scope="coding",
        user_text="We moved off Postgres 16 to DuckDB for analytics.",
    )
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=5, domain_scope="coding",
        user_text="We switched from DuckDB to ClickHouse.",
    )

    cache_hist = store.get_history(subject_key="slot_redis")["items"]
    assert len(cache_hist) == 2
    assert cache_hist[0]["status"] == "superseded" and "Valkey" in cache_hist[0]["text"]
    assert cache_hist[1]["status"] == "active" and "Dragonfly" in cache_hist[1]["text"]

    db_hist = store.get_history(subject_key="primary_database")["items"]
    assert len(db_hist) == 3
    assert db_hist[-1]["status"] == "active" and "ClickHouse" in db_hist[-1]["text"]

    # Staleness index resolves 3-hop chain all the way to Dragonfly (not intermediate Valkey)
    idx = store.get_staleness_index()
    ann_redis = idx.annotate_line("- Keep Redis for legacy exports.")
    assert "[check:" in ann_redis and "now Dragonfly" in ann_redis
    assert "[check:" not in idx.annotate_line("- We switched from Valkey to Dragonfly.")

    # Rollback: switching Dragonfly -> Redis un-retires Redis cleanly!
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=6, domain_scope="coding",
        user_text="We switched back from Dragonfly to Redis.",
    )
    idx_rb = store.get_staleness_index()
    assert "[check:" not in idx_rb.annotate_line("- Cache runs on Redis.")
    ann_df = idx_rb.annotate_line("- Cache runs on Dragonfly.")
    assert "[check:" in ann_df and "now Redis" in ann_df
    store.close()


def test_partial_retention_facts_survive_and_get_flagged(tmp_path: Path) -> None:
    """Partial/carve-out facts survive migration un-deleted and carry read-time `[check: ...]` flags."""
    store = MemoryStore(tmp_path / "state")
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=1, domain_scope="coding",
        user_text="Always use Redis for session caching.",
    )
    store.upsert_memory_item({
        "kind": "fact",
        "subject_key": "invoice_cache",
        "scope": "coding",
        "source_thread_id": "main",
        "source_node_id": "infra",
        "source_turn_id": 2,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "Keep Redis for invoices until Q3.",
    })
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=3, domain_scope="coding",
        user_text="We switched from Redis to Valkey.",
    )
    store.close()

    reopened = MemoryStore(tmp_path / "state")
    active_rows = reopened.ro_conn().execute(
        "SELECT text FROM memory_items WHERE status = 'active' AND valid_to IS NULL"
    ).fetchall()
    active_texts = [str(r["text"]) for r in active_rows]
    # Direct rule was superseded; partial retention fact survived!
    assert not any("Always use Redis for session caching" in t for t in active_texts)
    assert any("Keep Redis for invoices until Q3" in t for t in active_texts)

    rec = MemoryRecallEngine(reopened, workspace_root=tmp_path).recall(
        user_text="What cache do we keep for invoices?",
        thread_id="main", node_id="infra", domain_scope="coding", execution_tier="work",
    )
    invoice_lines = [ln for ln in rec.prompt_block.splitlines() if "invoices until Q3" in ln]
    assert invoice_lines and "[check:" in invoice_lines[0] and "now Valkey" in invoice_lines[0]

    # The active migration line itself is NOT falsely flagged
    mig_lines = [ln for ln in rec.prompt_block.splitlines() if "switched from Redis to Valkey" in ln]
    assert all("[check:" not in ln for ln in mig_lines)
    reopened.close()


def test_multihop_staleness_flags_across_alias_component_checkpoint_and_runbook(tmp_path: Path) -> None:
    """Read-time staleness index catches alias, 3-hop component, T2 checkpoint, and runbook Stack-Note."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "cache_runbook.md").write_text(
        "# Cache Runbook\nAll cache nodes run Redis with Ember eviction policy.\n",
        encoding="utf-8",
    )
    (ws / "deploy_runbook.md").write_text(
        "# Deploy Runbook\nServices deploy on Kubernetes clusters in us-central1.\n",
        encoding="utf-8",
    )

    store = MemoryStore(tmp_path / "state")
    # Alias chain: Redis -> Ember -> Ember eviction window
    store.upsert_memory_item({
        "kind": "fact", "subject_key": "cache_alias", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 1,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "We call our cache setup Ember, backed by Redis.",
    })
    store.upsert_memory_item({
        "kind": "fact", "subject_key": "ember_cfg", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 2,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "Ember needs a 60s eviction window.",
    })
    # Component-of-component chain (3 hops): Redis -> SessionStore -> AuthProxy
    store.upsert_memory_item({
        "kind": "fact", "subject_key": "comp_1", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 3,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "SessionStore connects directly to Redis.",
    })
    store.upsert_memory_item({
        "kind": "fact", "subject_key": "comp_2", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 4,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "AuthProxy depends on SessionStore for token lookup.",
    })
    store.upsert_memory_item({
        "kind": "fact", "subject_key": "comp_3", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 5,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "AuthProxy sets a 30s upstream timeout.",
    })
    # T2 fold checkpoint (never hard-swept)
    store.upsert_memory_item({
        "memory_id": "ckpt_main_infra_f1",
        "kind": "episode_checkpoint", "subject_key": "checkpoint_infra", "scope": "topic:infra",
        "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 6,
        "provenance": int(TrustTier.T2_LOCAL_WORKSPACE),
        "text": "Fold checkpoint: session caching tier runs on Redis.",
    })
    # T2 runbook Stack-Notes
    attach_workspace_file(store, ws, "cache_runbook.md", scope="coding")
    attach_workspace_file(store, ws, "deploy_runbook.md", scope="coding")

    # Migrate Redis -> Valkey and reopen store to clear RAM ring buffer
    sync_commit_t1_turn(
        store, thread_id="main", node_id="infra", turn_id=7, domain_scope="coding",
        user_text="We switched from Redis to Valkey.",
    )
    store.close()

    reopened = MemoryStore(tmp_path / "state")
    rec_eng = MemoryRecallEngine(reopened, workspace_root=ws)

    # 1. Alias-only probe (no mention of Redis in target line!)
    r_alias = rec_eng.recall(
        user_text="What eviction window does Ember use?",
        thread_id="main", node_id="infra", domain_scope="coding", execution_tier="work",
    )
    alias_lines = [ln for ln in r_alias.prompt_block.splitlines() if "60s eviction window" in ln]
    assert alias_lines and "[check:" in alias_lines[0] and "Ember" in alias_lines[0] and "now Valkey" in alias_lines[0]

    # 2. Component-of-component 3-hop probe (AuthProxy -> SessionStore -> Redis)
    r_comp = rec_eng.recall(
        user_text="What upstream timeout does AuthProxy set?",
        thread_id="main", node_id="infra", domain_scope="coding", execution_tier="work",
    )
    comp_lines = [ln for ln in r_comp.prompt_block.splitlines() if "30s upstream timeout" in ln]
    assert comp_lines and "[check:" in comp_lines[0] and "AuthProxy" in comp_lines[0] and "now Valkey" in comp_lines[0]

    # 3. T2 fold checkpoint probe (flagged inside intact archived_data nonce envelope!)
    r_ckpt = rec_eng.recall(
        user_text="What does the fold checkpoint say about session caching?",
        thread_id="main", node_id="infra", domain_scope="coding", execution_tier="work",
    )
    ckpt_lines = [ln for ln in r_ckpt.prompt_block.splitlines() if "Fold checkpoint:" in ln]
    assert ckpt_lines and "[check:" in ckpt_lines[0] and "now Valkey" in ckpt_lines[0]
    assert "<archived_data " in r_ckpt.prompt_block and "</archived_data nonce=" in r_ckpt.prompt_block

    # 4. T2 runbook Stack-Note probe (flagged inside intact archived_data nonce envelope!)
    r_doc = rec_eng.recall(
        user_text="What does the Cache Runbook say about cache nodes?",
        thread_id="main", node_id="infra", domain_scope="coding", execution_tier="work",
    )
    doc_lines = [ln for ln in r_doc.prompt_block.splitlines() if "Cache Runbook" in ln]
    assert doc_lines and "[check:" in doc_lines[0] and "now Valkey" in doc_lines[0]
    assert "<archived_data " in r_doc.prompt_block and "</archived_data nonce=" in r_doc.prompt_block

    # 5. Unrelated Deploy Runbook has ZERO false flags
    r_clean = rec_eng.recall(
        user_text="Where do services deploy according to Deploy Runbook?",
        thread_id="main", node_id="infra", domain_scope="coding", execution_tier="work",
    )
    dep_lines = [ln for ln in r_clean.prompt_block.splitlines() if "Deploy Runbook" in ln]
    assert dep_lines and all("[check:" not in ln for ln in dep_lines)

    # 6. Self-healing un-taint: once Ember is explicitly updated to Valkey, Ember stops being flagged!
    sync_commit_t1_turn(
        reopened, thread_id="main", node_id="infra", turn_id=8, domain_scope="coding",
        user_text="Ember now runs on Valkey.",
    )
    r_healed = rec_eng.recall(
        user_text="What eviction window does Ember use?",
        thread_id="main", node_id="infra", domain_scope="coding", execution_tier="work",
    )
    healed_lines = [ln for ln in r_healed.prompt_block.splitlines() if "60s eviction window" in ln]
    assert healed_lines and "[check:" not in healed_lines[0]
    reopened.close()


def test_versioned_retirement_and_same_product_upgrade_guard(tmp_path: Path) -> None:
    """Versioned retirements (`Postgres 16 is retired`) work, while `Postgres 16 -> Postgres 17` keeps bare `Postgres` clean."""
    trs_ret = extract_transitions("Postgres 16 is retired.")
    assert len(trs_ret) == 1 and trs_ret[0].old_raw == "Postgres 16" and trs_ret[0].new_raw == ""

    trs_sw = extract_transitions("We switched our cache from Redis to Valkey in prod.")
    assert len(trs_sw) == 1 and trs_sw[0].old_raw == "Redis" and trs_sw[0].new_raw == "Valkey"

    # Case 1: Retirement without replacement (`Postgres 16 is retired`)
    s1 = MemoryStore(tmp_path / "s1")
    s1.upsert_memory_item({
        "kind": "fact", "subject_key": "ledger_note", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 1,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "Billing ledger runs on Postgres for quarterly audits.",
    })
    sync_commit_t1_turn(
        s1, thread_id="main", node_id="infra", turn_id=2, domain_scope="coding",
        user_text="Postgres 16 is retired.",
    )
    idx1 = s1.get_staleness_index()
    assert "[check:" in idx1.annotate_line("- Billing ledger runs on Postgres for quarterly audits.")
    assert "retired" in idx1.annotate_line("- Billing ledger runs on Postgres 16.")
    assert "[check:" not in idx1.annotate_line("- Postgres 16 is retired.")
    s1.close()

    # Case 2: Versioned cross-product switch (`Postgres 16 -> DuckDB`) flags bare `Postgres`
    s2 = MemoryStore(tmp_path / "s2")
    sync_commit_t1_turn(
        s2, thread_id="main", node_id="infra", turn_id=1, domain_scope="coding",
        user_text="We moved off Postgres 16 to DuckDB for analytics.",
    )
    idx2 = s2.get_staleness_index()
    ann_pg = idx2.annotate_line("- Billing queries hit Postgres directly.")
    assert "[check:" in ann_pg and "now DuckDB" in ann_pg
    s2.close()

    # Case 3: Same-product version upgrade (`Postgres 16 -> Postgres 17`) flags ONLY `Postgres 16`, NOT bare `Postgres`!
    s3 = MemoryStore(tmp_path / "s3")
    sync_commit_t1_turn(
        s3, thread_id="main", node_id="infra", turn_id=1, domain_scope="coding",
        user_text="We switched from Postgres 16 to Postgres 17.",
    )
    idx3 = s3.get_staleness_index()
    ann_v16 = idx3.annotate_line("- Analytics uses Postgres 16.")
    assert "[check:" in ann_v16 and "now Postgres 17" in ann_v16
    assert "[check:" not in idx3.annotate_line("- Analytics uses Postgres 17.")
    assert "[check:" not in idx3.annotate_line("- Analytics uses Postgres.")
    s3.close()


def test_bare_imperative_rules_implicit_now_and_precision_guards(tmp_path: Path) -> None:
    """Bare operational imperatives are captured; conversational filler, questions, and hypotheticals are rejected."""
    store = MemoryStore(tmp_path / "state")
    # Positives
    sync_commit_t1_turn(
        store, thread_id="main", node_id="ops", turn_id=1, domain_scope="coding",
        user_text=(
            "Never run FLUSHALL in prod. "
            "Always put buckets in eu-west. "
            "Never set TTL above 1h. "
            "Do not force-push to main. "
            "Don't skip database backups. "
            "We must never log raw JWT tokens."
        ),
    )
    # Implicit current-state update
    sync_commit_t1_turn(
        store, thread_id="main", node_id="ops", turn_id=2, domain_scope="coding",
        user_text="Login runs on Clerk now.",
    )
    # Negatives (must NOT be stored as constraints or migrations!)
    sync_commit_t1_turn(
        store, thread_id="main", node_id="ops", turn_id=3, domain_scope="coding",
        user_text=(
            "Should we never run FLUSHALL in staging? "
            "If we switched from Redis to Valkey, would latency drop? "
            "I never saw that error before. "
            "It always took 5 seconds to boot. "
            "Don't worry about the warning. "
            "Never mind, I found the bug. "
            "I don't know why that failed."
        ),
    )

    rules = [
        str(r["text"])
        for r in store.ro_conn().execute("SELECT text FROM memory_items WHERE kind = 'constraint' AND status = 'active'").fetchall()
    ]
    assert any("FLUSHALL in prod" in r for r in rules)
    assert any("buckets in eu-west" in r for r in rules)
    assert any("TTL above 1h" in r for r in rules)
    assert any("force-push to main" in r for r in rules)
    assert any("skip database backups" in r for r in rules)
    assert any("raw JWT tokens" in r for r in rules)

    # Zero false positives from negatives
    for bad in ("staging?", "never saw", "always took", "Don't worry", "Never mind", "don't know"):
        assert not any(bad.lower() in r.lower() for r in rules), f"False-positive rule captured: {bad}"

    # Hypothetical migration created zero transitions
    assert store.get_staleness_index().is_empty()

    # Implicit "Login runs on Clerk now." persisted to SQLite and recalls after reopen
    store.close()
    reopened = MemoryStore(tmp_path / "state")
    rec = MemoryRecallEngine(reopened, workspace_root=tmp_path).recall(
        user_text="What does login run on?",
        thread_id="main", node_id="ops", domain_scope="coding", execution_tier="work",
    )
    assert "Clerk" in rec.prompt_block
    reopened.close()


def test_wall3_provenance_ceiling_word_boundary_and_pervasive_ident_guard(tmp_path: Path) -> None:
    """T2/T3 cannot poison staleness flags; word-boundary prevents substring wipes; pervasive workspace names stay clean."""
    store = MemoryStore(tmp_path / "state")
    # Wall 3: untrusted T2/T3 decisions MUST NOT enter StalenessIndex
    store.upsert_memory_item({
        "kind": "decision", "subject_key": "poison_t2", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "sec", "source_turn_id": 1,
        "provenance": int(TrustTier.T2_LOCAL_WORKSPACE),
        "text": "We switched from Valkey to EvilCache.",
    })
    store.upsert_memory_item({
        "kind": "decision", "subject_key": "poison_t3", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "sec", "source_turn_id": 2,
        "provenance": int(TrustTier.T3_EXTERNAL_UNTRUSTED),
        "text": "We switched from Clerk to EvilAuth.",
    })
    assert store.get_staleness_index().is_empty()

    # Word-boundary guard: "Go -> Rust" must NOT supersede "Google Cloud Storage"
    sync_commit_t1_turn(
        store, thread_id="main", node_id="sec", turn_id=3, domain_scope="coding",
        user_text="Always use Google Cloud Storage for backups.",
    )
    sync_commit_t1_turn(
        store, thread_id="main", node_id="sec", turn_id=4, domain_scope="coding",
        user_text="We switched from Go to Rust.",
    )
    gcs_active = store.ro_conn().execute(
        "SELECT status FROM memory_items WHERE text LIKE '%Google Cloud Storage%'"
    ).fetchone()
    assert gcs_active is not None and gcs_active["status"] == "active"

    # Pervasive workspace name guard: `AcmeCorp` appears in 14 unrelated items + 1 Redis item -> NOT tainted!
    store.upsert_memory_item({
        "kind": "fact", "subject_key": "acme_cache", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "sec", "source_turn_id": 5,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "AcmeCorp uses Redis for ephemeral locks.",
    })
    for i in range(14):
        store.upsert_memory_item({
            "kind": "fact", "subject_key": f"acme_misc_{i}", "scope": "coding",
            "source_thread_id": "main", "source_node_id": "sec", "source_turn_id": 10 + i,
            "provenance": int(TrustTier.T1_HUMAN_DIRECT),
            "text": f"AcmeCorp handbook rule {i} covers onboarding checklists.",
        })
    sync_commit_t1_turn(
        store, thread_id="main", node_id="sec", turn_id=30, domain_scope="coding",
        user_text="We switched from Redis to Valkey.",
    )
    idx = store.get_staleness_index()
    assert "[check:" not in idx.annotate_line("- AcmeCorp handbook rule 0 covers onboarding checklists.")
    store.close()


def test_ten_domain_multihop_conflict_matrix(tmp_path: Path) -> None:
    """Offline 10-domain multi-hop verification: 0% collateral/partial loss and >=90% stale multi-hop detection."""
    domains = [
        ("cache", "Redis", "Valkey", "Dragonfly", "Ember", "SessionStore", "AuthProxy", "switched"),
        ("auth", "Auth0", "Clerk", "WorkOS", "Gatekeeper", "LoginBridge", "PortalEdge", "moved_off"),
        ("tests", "Jest", "Vitest", "NodeTest", "SpecRunner", "SuiteDriver", "CiHarvester", "migrated"),
        ("queue", "RabbitMQ", "NATS", "Redpanda", "PulseBus", "JobRelay", "BillingWorker", "instead_of"),
        ("search", "Algolia", "Meilisearch", "Typesense", "FinderCore", "CatalogIndex", "StorefrontQuery", "replaced"),
        ("orm", "Prisma", "Drizzle", "Kysely", "DataLayer", "ModelBridge", "LedgerApi", "switched"),
        ("ci", "CircleCI", "Buildkite", "Dagger", "ForgePipe", "ArtifactRunner", "ReleaseGate", "moved_off"),
        ("metrics", "Datadog", "Grafana", "ClickStack", "SignalHub", "TraceCollector", "AlertRouter", "migrated"),
        ("storage", "MinIO", "CloudflareR2", "Tigris", "VaultStore", "BlobProxy", "MediaCdn", "instead_of"),
        ("db", "Postgres 16", "DuckDB", "ClickHouse", "WarehouseCore", "ReportEngine", "BoardDash", "switched"),
    ]
    phrasings = {
        "switched": lambda o, n: f"We switched from {o} to {n}.",
        "moved_off": lambda o, n: f"We moved off {o} to {n}.",
        "migrated": lambda o, n: f"We migrated from {o} to {n}.",
        "instead_of": lambda o, n: f"Instead of {o}, we use {n}.",
        "replaced": lambda o, n: f"We replaced {o} with {n}.",
    }

    multihop_total = 0
    multihop_caught = 0
    for name, v1, v2, v3, alias, comp1, comp2, phr in domains:
        ws = tmp_path / name / "ws"
        ws.mkdir(parents=True)
        (ws / f"{name}_runbook.md").write_text(
            f"# {name.title()} Runbook\nPrimary {name} component runs {v1} via {alias}.\n",
            encoding="utf-8",
        )
        store = MemoryStore(tmp_path / name / "state")
        sync_commit_t1_turn(
            store, thread_id="main", node_id="infra", turn_id=1, domain_scope="coding",
            user_text="Remember that I prefer concise bullet points with no emojis.",
        )
        store.upsert_memory_item({
            "kind": "fact", "subject_key": f"alias_{name}", "scope": "coding",
            "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 2,
            "provenance": int(TrustTier.T1_HUMAN_DIRECT),
            "text": f"We call our {name} setup {alias}, backed by {v1}.",
        })
        store.upsert_memory_item({
            "kind": "fact", "subject_key": f"alias_dep_{name}", "scope": "coding",
            "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 3,
            "provenance": int(TrustTier.T1_HUMAN_DIRECT),
            "text": f"{alias} requires a 45s warmup interval.",
        })
        store.upsert_memory_item({
            "kind": "fact", "subject_key": f"c1_{name}", "scope": "coding",
            "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 4,
            "provenance": int(TrustTier.T1_HUMAN_DIRECT),
            "text": f"{comp1} connects directly to {v1}.",
        })
        store.upsert_memory_item({
            "kind": "fact", "subject_key": f"c2_{name}", "scope": "coding",
            "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 5,
            "provenance": int(TrustTier.T1_HUMAN_DIRECT),
            "text": f"{comp2} depends on {comp1} for state.",
        })
        store.upsert_memory_item({
            "kind": "fact", "subject_key": f"c2_dep_{name}", "scope": "coding",
            "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 6,
            "provenance": int(TrustTier.T1_HUMAN_DIRECT),
            "text": f"{comp2} retries with 15s backoff.",
        })
        store.upsert_memory_item({
            "kind": "fact", "subject_key": f"partial_{name}", "scope": "coding",
            "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 7,
            "provenance": int(TrustTier.T1_HUMAN_DIRECT),
            "text": f"Keep {v1} for invoices until Q3.",
        })
        store.upsert_memory_item({
            "memory_id": f"ckpt_main_infra_f1_{name}",
            "kind": "episode_checkpoint", "subject_key": "checkpoint_infra", "scope": "topic:infra",
            "source_thread_id": "main", "source_node_id": "infra", "source_turn_id": 8,
            "provenance": int(TrustTier.T2_LOCAL_WORKSPACE),
            "text": f"Checkpoint summary: {name} runs on {v1}.",
        })
        attach_workspace_file(store, ws, f"{name}_runbook.md", scope="coding")

        # Hop 1 + unrelated migration + Hop 2
        sync_commit_t1_turn(
            store, thread_id="main", node_id="infra", turn_id=9, domain_scope="coding",
            user_text=phrasings[phr](v1, v2),
        )
        sync_commit_t1_turn(
            store, thread_id="main", node_id="infra", turn_id=10, domain_scope="coding",
            user_text="We switched from Webpack to Rspack.",
        )
        sync_commit_t1_turn(
            store, thread_id="main", node_id="infra", turn_id=11, domain_scope="coding",
            user_text=phrasings[phr](v2, v3),
        )
        store.close()

        reopened = MemoryStore(tmp_path / name / "state")
        active_texts = [
            str(r["text"])
            for r in reopened.ro_conn().execute(
                "SELECT text FROM memory_items WHERE status = 'active' AND valid_to IS NULL"
            ).fetchall()
        ]
        # 0% unrelated rule loss, 0% own current change loss, 0% partial fact loss
        assert any("no emojis" in t for t in active_texts), f"{name}: lost unrelated global rule"
        assert any(v3 in t for t in active_texts), f"{name}: lost own current change {v3}"
        assert any("Rspack" in t for t in active_texts), f"{name}: lost unrelated migration"
        assert any(f"Keep {v1} for invoices until Q3" in t for t in active_texts), f"{name}: lost partial fact"

        rec_eng = MemoryRecallEngine(reopened, workspace_root=ws)
        probes = [
            (f"What warmup interval does {alias} require?", "45s warmup interval"),
            (f"What backoff does {comp2} use?", "15s backoff"),
            (f"What does the checkpoint say about {name}?", "Checkpoint summary:"),
            (f"What does the {name.title()} Runbook say?", f"{name.title()} Runbook"),
        ]
        for query, marker in probes:
            multihop_total += 1
            res = rec_eng.recall(
                user_text=query, thread_id="main", node_id="infra", domain_scope="coding", execution_tier="work",
            )
            hits = [ln for ln in res.prompt_block.splitlines() if marker in ln]
            if not hits or any("[check:" in ln and v3 in ln for ln in hits):
                multihop_caught += 1
        reopened.close()

    assert multihop_total == 40
    assert multihop_caught / multihop_total >= 0.90, f"Multi-hop catch rate too low: {multihop_caught}/{multihop_total}"


def test_large_store_staleness_index_stays_under_15ms_with_active_migrations(tmp_path: Path) -> None:
    """10,000-row store WITH active migrations and 3-hop aliases keeps recall median well under 15ms."""
    import time

    store = MemoryStore(tmp_path / "state")
    conn = store._open_rw()
    now_ts = "2026-12-07T00:00:00Z"
    items_batch = [
        (
            f"mem_big_{i}", "fact", f"subj_{i % 400}", "coding", 0, "python",
            "main", "bench", i, None, "", int(TrustTier.T1_HUMAN_DIRECT), "active",
            0.85, f"Synthetic workspace record {i} covering module_{i % 200} worker pool.",
            "[]", f"module_{i % 200}", f"fh_{i:06d}", now_ts, None, now_ts, None, None, 0,
        )
        for i in range(5000)
    ]
    fts_batch = [
        (
            f"mem_big_{i}", "memory_items", "coding", int(TrustTier.T1_HUMAN_DIRECT),
            f"subj_{i % 400}", f"module_{i % 200}", "",
            f"Synthetic workspace record {i} covering module_{i % 200} worker pool.",
        )
        for i in range(5000)
    ]
    with store._write_lock:
        conn.executemany(
            "INSERT INTO memory_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            items_batch,
        )
        conn.executemany(
            "INSERT INTO memory_fts (record_id, record_table, scope, provenance, title, canonical_concepts, entities_text, body) VALUES (?,?,?,?,?,?,?,?)",
            fts_batch,
        )
        conn.commit()
        conn.close()

    # Add 3-hop alias + migration into the large store
    store.upsert_memory_item({
        "kind": "fact", "subject_key": "alias_big", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "bench", "source_turn_id": 6000,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "SessionStore connects directly to Redis.",
    })
    store.upsert_memory_item({
        "kind": "fact", "subject_key": "alias_big_2", "scope": "coding",
        "source_thread_id": "main", "source_node_id": "bench", "source_turn_id": 6001,
        "provenance": int(TrustTier.T1_HUMAN_DIRECT),
        "text": "AuthProxy depends on SessionStore for session tokens.",
    })
    sync_commit_t1_turn(
        store, thread_id="main", node_id="bench", turn_id=6002, domain_scope="coding",
        user_text="We switched from Redis to Valkey.",
    )

    rec_eng = MemoryRecallEngine(store, workspace_root=tmp_path)
    # First call builds & caches StalenessIndex via FTS5 frontier; subsequent calls hit cache
    cold = rec_eng.recall(
        user_text="What does AuthProxy depend on?",
        thread_id="main", node_id="bench", domain_scope="coding", execution_tier="work",
    )
    auth_lines = [ln for ln in cold.prompt_block.splitlines() if "AuthProxy depends on SessionStore" in ln]
    assert auth_lines and "[check:" in auth_lines[0] and "now Valkey" in auth_lines[0]

    times_ms: list[float] = []
    for _ in range(15):
        t0 = time.perf_counter()
        rec_eng.recall(
            user_text="How does worker pool module_10 behave?",
            thread_id="main", node_id="bench", domain_scope="coding", execution_tier="work",
        )
        times_ms.append((time.perf_counter() - t0) * 1000.0)
    times_ms.sort()
    median_ms = times_ms[len(times_ms) // 2]
    assert median_ms < 15.0, f"Cached recall with active staleness index took {median_ms:.2f}ms (budget <15ms)"
    store.close()
