"""Path-jailed deterministic workspace tools, leases, and approval-gated filesystem operations."""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import sys
import uuid
from pathlib import Path
from typing import Any, Callable

from stratum.approvals import (
    ApprovalGate,
    CommandRiskClassifier,
    WorkspaceLeaseManager,
    compute_file_sha256,
)
from stratum.assets import ASSETS_ROOT
from stratum.contracts import (
    ApprovalRequest,
    CancellationToken,
    TrustTier,
    compute_approval_nonce,
    strip_bidi_and_control,
    validate_privacy_scrub,
)
from stratum.engine import EventCallback, emit_event
from stratum.git_ops import list_git_visible_files, load_stdlib_gitignore_rules, matches_gitignore_rules
from stratum.mcp_client import McpRegistry
from stratum.permissions import EffectivePolicy
from stratum.security import is_within_casefold as _is_within_casefold, norm_case_path as _norm_case_path
from stratum.terrain import SKIP_DIRS
from stratum.tool_schemas import (
    PACKAGE_REPO_ROOT,
    PLAN_ONLY_TOOL_NAMES,
    READONLY_TOOL_SCHEMAS,
    SENSITIVE_EDIT_FILES,
    TOOL_SCHEMAS,
    ImmutablePathBlockedError,
    SearchBackendFn,
    _IMMUTABLE_BASENAMES,
    _IMMUTABLE_DIR_NAMES,
    _SUBPROCESS_SCRUB_EXACT,
    _SUBPROCESS_SCRUB_PREFIXES,
    _SUBPROCESS_SCRUB_SUFFIXES,
    _build_unified_diff,
    _scrubbed_subprocess_env,
    make_gemini_search_sidecar,
    schemas_for_mode,
)
import subprocess
from stratum.approvals import append_command_audit, classify_mcp_tool, compute_command_capability_badges
from stratum.contracts import make_nonce_envelope, now_iso_utc
from stratum.fs_atomic import atomic_write_bytes
from stratum.permissions import matches_command_pattern
from stratum.sandbox import detect_sandbox_mode, run_sandboxed_subprocess
from stratum.security import classify_sandbox_denial
from stratum.workspaces import ExtraMount, is_hard_blocked_path

logger = logging.getLogger(__name__)

class WorkspaceTools:
    """Path-jailed deterministic tool executor with leases, approval gating, and web search."""

    def __init__(
        self,
        root: Path | str,
        *,
        readonly: bool = False,
        python_bin: str | None = None,
        max_output_chars: int = 24000,
        test_timeout_s: int = 90,
        approval_gate: ApprovalGate | None = None,
        lease_manager: WorkspaceLeaseManager | None = None,
        edit_policy: str = "auto_workspace",
        search_backend: SearchBackendFn | None = None,
        snapshot_dir: Path | None = None,
        audit_log_path: Path | None = None,
        node_id: str = "default",
        node_title: str = "default",
        run_id: str = "run_local",
        cancel_token: CancellationToken | None = None,
        on_event: EventCallback | None = None,
        prior_read_ledger: dict[str, dict[str, Any]] | None = None,
        mcp_registry: McpRegistry | None = None,
        protected_paths: list[Path | str] | None = None,
        allow_harness_self_edit: bool = False,
        initial_taint_level: TrustTier = TrustTier.T1_HUMAN_DIRECT,
        initial_taint_sources: list[str] | None = None,
        on_taint: Callable[[TrustTier, str], None] | None = None,
        allow_writes: bool | None = None,
        allow_commands: bool | None = None,
        allow_tests: bool | None = None,
        allowed_tool_names: frozenset[str] | None = None,
        extra_mounts: list[ExtraMount] | tuple[ExtraMount, ...] = (),
        permission_policy: EffectivePolicy | None = None,
        enable_os_sandbox: bool = True,
        config_dir: Path | None = None,
        state_base_dir: Path | None = None,
        extra_sandbox_hard_blocks: tuple[Path, ...] = (),
        memory_store: Any = None,
        unanchored: bool = False,
        attached_note_ids: tuple[str, ...] | list[str] = (),
        current_user_prompt: str = "",
        disable_web_search: bool = False,
        pgid_registry: Any = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.pgid_registry = pgid_registry
        self.memory_store = memory_store
        self.unanchored = bool(unanchored)
        self.attached_note_ids: tuple[str, ...] = tuple(str(x) for x in attached_note_ids if str(x).strip())
        self.current_user_prompt = str(current_user_prompt or "")
        self.disable_web_search = bool(
            disable_web_search or (permission_policy is not None and permission_policy.disable_web_search)
        )
        self.extra_mounts: tuple[ExtraMount, ...] = tuple(extra_mounts)
        self.permission_policy = permission_policy
        self.enable_os_sandbox = bool(enable_os_sandbox)
        self.config_dir = Path(config_dir).resolve() if config_dir else None
        self.state_base_dir = Path(state_base_dir).resolve() if state_base_dir else None
        self.extra_sandbox_hard_blocks: tuple[Path, ...] = tuple(Path(p).expanduser().resolve() for p in extra_sandbox_hard_blocks)
        effective_ro = bool(readonly or (permission_policy is not None and permission_policy.force_readonly))
        self.readonly = effective_ro
        self.allow_writes = (not effective_ro) if allow_writes is None else (bool(allow_writes) and not effective_ro)
        self.allow_commands = (not effective_ro) if allow_commands is None else (bool(allow_commands) and not effective_ro)
        self.allow_tests = (not effective_ro) if allow_tests is None else (bool(allow_tests) and not effective_ro)
        self.allowed_tool_names = frozenset(allowed_tool_names) if allowed_tool_names is not None else None
        self.python_bin = python_bin or sys.executable
        self.max_output_chars = max_output_chars
        self.test_timeout_s = test_timeout_s
        self.approval_gate = approval_gate
        self.lease_manager = lease_manager or WorkspaceLeaseManager()
        self.classifier = CommandRiskClassifier(self.root, extra_mounts=self.extra_mounts)
        resolved_ep = permission_policy.effective_edit_policy if permission_policy is not None else edit_policy
        self.edit_policy = resolved_ep if resolved_ep in ("auto_workspace", "gate_large_or_overwrite", "gate_all_writes") else "auto_workspace"
        self.search_backend = search_backend
        self.mcp_registry = mcp_registry
        self.snapshot_dir = snapshot_dir
        self.audit_log_path = audit_log_path
        self.node_id = node_id
        self.node_title = node_title or node_id
        self.run_id = run_id
        self.cancel_token = cancel_token
        self.on_event = on_event
        self.allow_harness_self_edit = bool(allow_harness_self_edit)
        self.protected_paths: list[Path] = [Path(p).expanduser().resolve() for p in (protected_paths or [])]
        self.taint_level: TrustTier = TrustTier(max(0, min(3, int(initial_taint_level))))
        self.taint_sources: list[str] = list(initial_taint_sources or [])
        self.on_taint = on_taint
        self.thread_id: str = "main"
        self.thread_title: str = "Main thread"
        self.last_sandbox_mode: str = "app_only"
        self._init_runtime_tracking(prior_read_ledger)

    def _init_runtime_tracking(self, prior_read_ledger: dict[str, dict[str, Any]] | None) -> None:
        self.trace_inspector: Callable[..., tuple[str, bool]] | None = None
        self._read_ranges: dict[str, list[tuple[int, int]]] = {}
        self.read_ledger: dict[str, dict[str, Any]] = {}
        self._realpath_ledger: dict[str, str] = {}
        self.repeated_reads: int = 0
        self.edited_files: set[str] = set()
        self.turn_snapshots: dict[str, dict[str, Any]] = {}
        self.changed_lines_total: int = 0
        self.commands_executed: list[dict[str, Any]] = []
        self.denied_notes: list[str] = []
        self.urls_cited: list[str] = []
        self.call_count: int = 0
        if prior_read_ledger:
            self._hydrate_read_ledger(prior_read_ledger)

    def escalate_taint(self, tier: TrustTier, source: str) -> None:
        """Monotonically escalate active node taint and propagate to PermanentThreadEngine."""
        nxt = TrustTier(max(int(self.taint_level), int(tier)))
        self.taint_level = nxt
        clean = strip_bidi_and_control(source).strip()[:120]
        if clean and clean not in self.taint_sources:
            self.taint_sources.append(clean)
        if self.on_taint is not None:
            self.on_taint(nxt, clean)

    def _hydrate_read_ledger(self, prior: dict[str, dict[str, Any]]) -> None:
        for rel, entry in prior.items():
            ranges_raw = list(entry.get("ranges", [])) if isinstance(entry, dict) else []
            sha = str(entry.get("sha256", "")) if isinstance(entry, dict) else ""
            canon = str(entry.get("realpath", "")) if isinstance(entry, dict) else ""
            if not canon and rel and not rel.startswith("@mount/"):
                canon = os.path.realpath(str(self.root / rel))
            self.read_ledger[rel] = {"ranges": ranges_raw, "sha256": sha, "realpath": canon}
            if canon and sha:
                self._realpath_ledger[canon] = sha
            parsed: list[tuple[int, int]] = []
            for r in ranges_raw:
                if "-" in r:
                    parts = r.split("-", 1)
                    if parts[0].isdigit() and parts[1].isdigit():
                        parsed.append((int(parts[0]), int(parts[1])))
            if parsed:
                self._read_ranges[rel] = parsed

    def _resolve_raw_and_root(self, raw_path: str) -> tuple[Path, Path, Path, ExtraMount | None]:
        candidate = (raw_path or ".").strip() or "."
        if candidate.startswith("@mount/"):
            rest = candidate[len("@mount/"):]
            parts = rest.split("/", 1)
            alias = parts[0]
            sub = parts[1] if len(parts) > 1 else "."
            for mount in self.extra_mounts:
                if mount.alias == alias:
                    mroot = Path(os.path.realpath(str(mount.path)))
                    raw_target = mroot / sub
                    return raw_target, Path(os.path.realpath(str(raw_target))), mroot, mount
            raise PermissionError(f"Unknown mount alias: {alias!r}")

        p = Path(candidate).expanduser()
        if p.is_absolute():
            raw_target = p
            resolved = Path(os.path.realpath(str(raw_target)))
            ws_real = Path(os.path.realpath(str(self.root)))
            if _is_within_casefold(resolved, ws_real):
                return raw_target, resolved, ws_real, None
            for mount in self.extra_mounts:
                mroot = Path(os.path.realpath(str(mount.path)))
                if _is_within_casefold(resolved, mroot):
                    return raw_target, resolved, mroot, mount
            raise PermissionError(f"Path escapes workspace jail: {raw_path!r}")

        raw_target = self.root / p
        ws_real = Path(os.path.realpath(str(self.root)))
        resolved = Path(os.path.realpath(str(raw_target)))
        return raw_target, resolved, ws_real, None

    def _jail_path(self, raw_path: str) -> Path:
        raw_target, resolved, owning_root, _mount = self._resolve_raw_and_root(raw_path)
        if not _is_within_casefold(resolved, owning_root):
            raise PermissionError(f"Path escapes workspace jail: {raw_path!r}")
        self._check_symlink_ancestors(raw_target, resolved, owning_root)
        blocked, reason = is_hard_blocked_path(resolved)
        if blocked:
            raise PermissionError(reason)
        return resolved

    def _check_symlink_ancestors(self, raw_target: Path, resolved: Path, owning_root: Path) -> None:
        cur = raw_target
        while True:
            if cur.exists() or cur.is_symlink():
                if os.path.islink(cur):
                    link_real = Path(os.path.realpath(cur))
                    if not _is_within_casefold(link_real, owning_root):
                        raise PermissionError(f"Symlink `{raw_target.name}` escapes allowed root.")
            if cur == owning_root or cur == self.root or cur.parent == cur:
                break
            cur = cur.parent
        if not _is_within_casefold(resolved, owning_root):
            raise PermissionError("Canonical target escapes allowed root.")

    def _check_symlink_and_hardlink(self, raw_target: Path, resolved: Path, owning_root: Path | None = None) -> None:
        root_real = Path(os.path.realpath(owning_root or self.root))
        cur = raw_target
        while True:
            if cur.exists() or cur.is_symlink():
                st = os.lstat(cur)
                if os.path.islink(cur):
                    link_real = Path(os.path.realpath(cur))
                    if not _is_within_casefold(link_real, root_real):
                        raise ImmutablePathBlockedError(f"IMMUTABLE_HARNESS_PATH_BLOCKED: Symlink `{raw_target.name}` escapes workspace.")
                if cur == raw_target and os.path.isfile(cur) and st.st_nlink > 1:
                    raise ImmutablePathBlockedError(f"IMMUTABLE_HARNESS_PATH_BLOCKED: Hardlinked target `{raw_target.name}` (st_nlink={st.st_nlink}) is blocked.")
            if cur == root_real or cur == self.root or cur.parent == cur:
                break
            cur = cur.parent
        if not _is_within_casefold(resolved, root_real):
            raise ImmutablePathBlockedError("IMMUTABLE_HARNESS_PATH_BLOCKED: Canonical target escapes workspace.")

    def _is_harness_self_edit_path(self, resolved: Path) -> bool:
        for base in (ASSETS_ROOT / "prompts", ASSETS_ROOT / "skills", ASSETS_ROOT / "packs"):
            if _is_within_casefold(resolved, base):
                return True
        for sub in ("prompts", "skills"):
            if _is_within_casefold(resolved, PACKAGE_REPO_ROOT / sub):
                return True
        return False

    def assert_writable_path(self, raw_path: str) -> tuple[Path, bool]:
        """Enforce the non-overridable Immutable Path Wall; returns `(resolved_path, force_tier2_gate)`."""
        candidate = (raw_path or "").strip()
        if not candidate:
            raise ImmutablePathBlockedError("IMMUTABLE_HARNESS_PATH_BLOCKED: Empty write path.")
        try:
            raw_target, resolved, owning_root, mount = self._resolve_raw_and_root(candidate)
        except PermissionError as exc:
            raise ImmutablePathBlockedError(f"IMMUTABLE_HARNESS_PATH_BLOCKED: {exc}") from exc
        if mount is not None and mount.mode != "rw":
            raise ImmutablePathBlockedError(f"IMMUTABLE_HARNESS_PATH_BLOCKED: Mounted folder `{mount.alias}` is read-only.")
        self._check_symlink_and_hardlink(raw_target, resolved, owning_root)

        blocked, reason = is_hard_blocked_path(resolved)
        if blocked:
            raise ImmutablePathBlockedError(f"IMMUTABLE_HARNESS_PATH_BLOCKED: {reason}")

        rel_parts = [seg.lower() for seg in resolved.relative_to(owning_root).parts]
        base = rel_parts[-1] if rel_parts else ""
        if any(seg in _IMMUTABLE_DIR_NAMES for seg in rel_parts):
            raise ImmutablePathBlockedError(f"IMMUTABLE_HARNESS_PATH_BLOCKED: Directory in `{raw_path}` is protected.")
        if base in _IMMUTABLE_BASENAMES or base.startswith(".env") or base.startswith("budget_ledger.json") or base.endswith(".pth"):
            raise ImmutablePathBlockedError(f"IMMUTABLE_HARNESS_PATH_BLOCKED: File `{raw_path}` is protected.")

        for prot in self.protected_paths:
            if _is_within_casefold(resolved, prot):
                raise ImmutablePathBlockedError(f"IMMUTABLE_HARNESS_PATH_BLOCKED: Harness path `{raw_path}` is read-only.")

        if self.permission_policy is not None:
            for p_rel in self.permission_policy.protected_paths:
                p_abs = Path(os.path.realpath(str(self.root / p_rel)))
                if _is_within_casefold(resolved, p_abs):
                    raise ImmutablePathBlockedError(f"IMMUTABLE_HARNESS_PATH_BLOCKED: Path `{raw_path}` is protected by project policy.")

        if self._is_harness_self_edit_path(resolved):
            if not self.allow_harness_self_edit:
                raise ImmutablePathBlockedError(
                    f"IMMUTABLE_HARNESS_PATH_BLOCKED: Repo harness config `{raw_path}` requires `--allow-harness-self-edit`."
                )
            return resolved, True
        return resolved, False

    def _rel(self, resolved: Path) -> str:
        ws_real = Path(os.path.realpath(str(self.root)))
        res_real = Path(os.path.realpath(str(resolved)))
        if _is_within_casefold(res_real, ws_real):
            rel = res_real.relative_to(ws_real).as_posix()
            return rel or "."
        for mount in self.extra_mounts:
            mroot = Path(os.path.realpath(str(mount.path)))
            if _is_within_casefold(res_real, mroot):
                sub = res_real.relative_to(mroot).as_posix()
                return f"@mount/{mount.alias}" if sub in ("", ".") else f"@mount/{mount.alias}/{sub}"
        raise ValueError(f"Path outside workspace and mounts: {resolved}")

    def _is_repeated_read(self, rel: str, start: int, end: int) -> bool:
        for prev_s, prev_e in self._read_ranges.get(rel, []):
            if start >= prev_s and end <= prev_e:
                return True
        return False

    def _snapshot_file(self, fp: Path, rel: str) -> None:
        if self.snapshot_dir is None or not fp.is_file():
            return
        snap_root = Path(os.path.realpath(str(self.snapshot_dir)))
        if rel.startswith("@mount/") or ".." in Path(rel).parts or rel.startswith("/"):
            safe_key = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:16]
            dest = snap_root / f"{safe_key}.blob"
        else:
            cand = (snap_root / rel).resolve()
            if not _is_within_casefold(cand, snap_root):
                safe_key = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:16]
                dest = snap_root / f"{safe_key}.blob"
            else:
                dest = cand
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(fp, dest)

    def _record_turn_snapshot(
        self,
        rel: str,
        *,
        existed_before: bool,
        before_bytes: bytes,
        before_sha: str,
        after_bytes: bytes,
        after_sha: str,
    ) -> None:
        """Capture touch-#1 pre-edit bytes/SHA and update net line deltas across multi-edit turns."""
        rec = self.turn_snapshots.get(rel)
        if rec is None:
            rec = {
                "existed_before": bool(existed_before),
                "before_sha256": before_sha if existed_before else "",
                "before_bytes": before_bytes if existed_before else b"",
            }
            self.turn_snapshots[rel] = rec
        orig_text = (rec["before_bytes"] or b"").decode("utf-8", errors="replace") if rec["existed_before"] else ""
        cur_text = after_bytes.decode("utf-8", errors="replace")
        added, removed = 0, 0
        for line in difflib.unified_diff(orig_text.splitlines(), cur_text.splitlines(), n=0):
            if line.startswith("+++") or line.startswith("---"):
                continue
            if line.startswith("+"):
                added += 1
            elif line.startswith("-"):
                removed += 1
        rec["after_sha256"] = after_sha
        rec["after_bytes"] = after_bytes
        rec["added"] = added
        rec["removed"] = removed

    def _maybe_gate_write(
        self,
        rel: str,
        diff_preview: str,
        changed_lines: int,
        *,
        is_overwrite: bool,
        force_tier2: bool = False,
    ) -> str | None:
        tainted_ext = int(self.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED)
        eff_policy = "gate_all_writes" if (tainted_ext or force_tier2) else self.edit_policy
        if eff_policy == "auto_workspace":
            return None
        is_sensitive = Path(rel).name.lower() in SENSITIVE_EDIT_FILES or rel.startswith(".github/") or rel.endswith(".tf")
        needs_gate = (
            eff_policy == "gate_all_writes"
            or is_overwrite
            or changed_lines > 40
            or is_sensitive
        )
        if not needs_gate:
            return None
        if self.approval_gate is None:
            return "APPROVAL_DENIED_BY_USER: Write gate active with no interactive ApprovalGate configured."
        reasons: list[str] = []
        if force_tier2:
            reasons.append(f"Harness self-edit on `{rel}` requires Tier-2 single-use diff approval.")
        if tainted_ext:
            reasons.append(f"External data in context ({', '.join(self.taint_sources[:3])}) escalates file write `{rel}` to diff approval.")
        if not reasons:
            reasons.append(f"Edit policy `{eff_policy}` requires diff approval for `{rel}` ({changed_lines} lines).")
        tool_name = "write_file" if is_overwrite else "edit_file"
        argv = (tool_name, rel)
        badges = ("EXTERNAL_TAINT",) if tainted_ext else ()
        req = ApprovalRequest(
            approval_id=f"ap_{uuid.uuid4().hex[:10]}",
            run_id=self.run_id,
            node_id=self.node_id,
            node_title=self.node_title,
            tool=tool_name,
            risk_tier=2 if (force_tier2 or tainted_ext) else 1,
            risk_reasons=tuple(reasons),
            command=f"modify {rel}",
            cwd=str(self.root),
            diff_preview=diff_preview,
            argv=argv,
            capability_badges=badges,
            taint_level=int(self.taint_level),
            taint_sources=tuple(self.taint_sources),
            allow_session_pattern_enabled=False,
            approval_nonce=compute_approval_nonce(argv, str(self.root), diff_preview),
            thread_id=self.thread_id,
            thread_title=self.thread_title,
        )
        dec = self.approval_gate.request_approval(req, on_event=self.on_event, cancel_token=self.cancel_token)
        if dec.decision == "deny":
            note = dec.note.strip() or "User declined file modification."
            self.denied_notes.append(note)
            return f"APPROVAL_DENIED_BY_USER: {note} Do not retry this exact edit without addressing the user's feedback."
        return None

    def execute(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[str, bool]:
        """Dispatch a tool call by name and return `(output_text, is_error)`."""
        self.call_count += 1
        args = dict(arguments or {})
        if name == "web_search" and (
            self.disable_web_search or (self.permission_policy is not None and self.permission_policy.disable_web_search)
        ):
            return "BLOCKED_BY_POLICY: web_search is disabled in offline mode.", True
        if self.allowed_tool_names is not None and name not in self.allowed_tool_names:
            return f"ERROR: Tool `{name}` is disabled in this stage or lens.", True
        if self.permission_policy is not None and name in self.permission_policy.deny_tools:
            return f"BLOCKED_BY_POLICY: Tool `{name}` is denied by active permissions policy.", True
        try:
            if name == "list_files":
                return self.list_files(str(args.get("path", ".")), str(args.get("pattern", "")), int(args.get("max_results", 200))), False
            if name == "read_file":
                body, is_err, repeated = self.read_file(str(args["path"]), int(args.get("start_line", 1)), int(args.get("end_line", 250)))
                if repeated:
                    self.repeated_reads += 1
                return body, is_err
            if name == "grep":
                return self.grep(str(args["pattern"]), str(args.get("path", ".")), str(args.get("glob", "")), int(args.get("max_matches", 80))), False
            if name == "web_search":
                raw_urls = args.get("urls")
                urls_list = [str(u) for u in raw_urls] if isinstance(raw_urls, list) else []
                return self.web_search(str(args.get("query", "")), urls=urls_list, max_findings=int(args.get("max_findings", 6)))
            if name == "mcp_list_tools":
                return self.mcp_list_tools(server=str(args.get("server", "")), query=str(args.get("query", ""))), False
            if name == "memory_search":
                return self.memory_search(
                    str(args.get("query", "")),
                    scope=str(args.get("scope", "auto")),
                    include_historical=bool(args.get("include_historical", False)),
                    max_results=int(args.get("max_results", 6)),
                )
            if name == "read_artifact_range":
                return self.read_artifact_range(
                    str(args.get("note_id", "")),
                    start_line=int(args.get("start_line", 1)),
                    end_line=int(args.get("end_line", 150)),
                )
            if name == "inspect_folded_trace":
                raw_fid = args.get("fold_id")
                fid_val = int(raw_fid) if raw_fid is not None and str(raw_fid).strip() != "" else None
                raw_ctx = args.get("context_lines", 1)
                ctx_val = int(raw_ctx) if raw_ctx is not None and str(raw_ctx).strip() != "" else 1
                return self.inspect_folded_trace(
                    str(args.get("query", "")),
                    path=str(args.get("path", "")),
                    fold_id=fid_val,
                    mode=str(args.get("mode", "slice")),
                    context_lines=ctx_val,
                )
            if name == "mcp_call":
                raw_tool_args = args.get("arguments")
                tool_args = dict(raw_tool_args) if isinstance(raw_tool_args, dict) else {}
                return self.mcp_call(str(args.get("server", "")), str(args.get("tool", "")), arguments=tool_args)
            if name == "write_file":
                if self.readonly or not self.allow_writes:
                    return "ERROR: write_file disabled in read-only mode", True
                return self.write_file(str(args["path"]), str(args["content"]), overwrite=bool(args.get("overwrite", False)))
            if name == "edit_file":
                if self.readonly or not self.allow_writes:
                    return "ERROR: edit_file disabled in read-only mode", True
                return self.edit_file(str(args["path"]), str(args["target"]), str(args["replacement"]))
            if name == "run_command":
                if self.readonly or not self.allow_commands:
                    return "ERROR: run_command disabled in read-only mode", True
                return self.run_command(str(args.get("command", "")), cwd=str(args.get("cwd", ".")), timeout_s=int(args.get("timeout_s", 60)))
            if name == "run_tests":
                if self.readonly or not self.allow_tests:
                    return "ERROR: run_tests disabled in read-only mode", True
                raw_paths = args.get("paths")
                paths_list = [raw_paths] if isinstance(raw_paths, str) else ([str(p) for p in raw_paths] if isinstance(raw_paths, list) else None)
                out, ok = self.run_tests(paths=paths_list, keyword=str(args.get("keyword", "")))
                return out, (not ok)
            return f"ERROR: unknown tool {name!r}", True
        except Exception as exc:
            return f"ERROR ({type(exc).__name__}): {exc}", True










    def schema_tokens_estimate(self) -> int:
        schemas = READONLY_TOOL_SCHEMAS if self.readonly else TOOL_SCHEMAS
        return len(json.dumps(schemas)) // 4


    def _owning_root_for(self, resolved: Path) -> Path:
        ws_real = Path(os.path.realpath(str(self.root)))
        if _is_within_casefold(resolved, ws_real):
            return ws_real
        for mount in self.extra_mounts:
            mroot = Path(os.path.realpath(str(mount.path)))
            if _is_within_casefold(resolved, mroot):
                return mroot
        return ws_real

    def _safe_walk_file(self, fp: Path, owning_root: Path) -> tuple[Path, str] | None:
        try:
            if fp.is_symlink():
                link_real = Path(os.path.realpath(str(fp)))
                if not _is_within_casefold(link_real, owning_root):
                    return None
            resolved = Path(os.path.realpath(str(fp)))
            if not _is_within_casefold(resolved, owning_root):
                return None
            blocked, _reason = is_hard_blocked_path(resolved)
            if blocked:
                return None
            return resolved, self._rel(resolved)
        except (OSError, ValueError) as exc:
            logger.debug("Skipping unsafe or blocked walk file (%s): %s", fp, exc)
            return None

    def _prune_walk_dirs(self, dirpath: str, dirnames: list[str]) -> list[str]:
        kept: list[str] = []
        for d in sorted(dirnames):
            if d in SKIP_DIRS or d.lower() in _IMMUTABLE_DIR_NAMES:
                continue
            cand = Path(dirpath) / d
            if cand.is_symlink():
                continue
            kept.append(d)
        return kept

    def _walk_visible_files(self, base: Path, owning_root: Path, *, glob: str = "") -> list[tuple[Path, str]]:
        """Enumerate files under `base` honoring `.gitignore`, `SKIP_DIRS`, symlinks, and hard-blocks."""
        out: list[tuple[Path, str]] = []
        git_rels = list_git_visible_files(base) if base.is_dir() else None
        if git_rels is not None:
            for rel_sub in sorted(git_rels):
                parts = rel_sub.split("/")
                if any(seg in SKIP_DIRS or seg.lower() in _IMMUTABLE_DIR_NAMES for seg in parts[:-1]):
                    continue
                fname = parts[-1]
                if glob and not fnmatch.fnmatch(fname, glob):
                    continue
                checked = self._safe_walk_file(base / rel_sub, owning_root)
                if checked is not None:
                    out.append(checked)
            return out

        rules = load_stdlib_gitignore_rules(owning_root)
        for dirpath, dirnames, filenames in os.walk(base):
            rel_dir_path = Path(dirpath).relative_to(owning_root).as_posix()
            kept: list[str] = []
            for d in self._prune_walk_dirs(dirpath, dirnames):
                d_rel = d if rel_dir_path == "." else f"{rel_dir_path}/{d}"
                if rules and matches_gitignore_rules(d_rel, is_dir=True, rules=rules):
                    continue
                kept.append(d)
            dirnames[:] = kept
            for fname in sorted(filenames):
                if glob and not fnmatch.fnmatch(fname, glob):
                    continue
                f_rel = fname if rel_dir_path == "." else f"{rel_dir_path}/{fname}"
                if rules and matches_gitignore_rules(f_rel, is_dir=False, rules=rules):
                    continue
                checked = self._safe_walk_file(Path(dirpath) / fname, owning_root)
                if checked is not None:
                    out.append(checked)
        return out

    def list_files(self, path: str = ".", pattern: str = "", max_results: int = 200) -> str:
        base = self._jail_path(path)
        if not base.exists():
            raise FileNotFoundError(f"Path not found: {path}")
        self.escalate_taint(TrustTier.T2_LOCAL_WORKSPACE, f"list_files:{path}")
        if base.is_file():
            return self._rel(base)

        owning_root = self._owning_root_for(base)
        limit = max(1, min(max_results, 1000))
        results: list[str] = []
        truncated = False
        pat = pattern.strip()

        for resolved, rel in self._walk_visible_files(base, owning_root):
            fname = resolved.name
            if pat:
                has_glob = any(ch in pat for ch in "*?[]")
                if has_glob and not (fnmatch.fnmatch(fname, pat) or fnmatch.fnmatch(rel, pat)):
                    continue
                if not has_glob and pat.lower() not in rel.lower():
                    continue
            results.append(rel)
            if len(results) >= limit:
                truncated = True
                break

        header = f"Files ({len(results)}{'+' if truncated else ''}):"
        return header + ("\n" + "\n".join(results) if results else "\n(none)")

    def _record_ledger_sha(self, fp: Path, rel: str, ranges: list[str], sha: str) -> None:
        canon = os.path.realpath(str(fp))
        rp_ledger = getattr(self, "_realpath_ledger", None)
        if isinstance(rp_ledger, dict):
            rp_ledger[canon] = sha
        self.read_ledger[rel] = {"ranges": ranges, "sha256": sha, "realpath": canon}

    def _check_existing_occ(self, fp: Path, rel: str, *, verb: str, pre_sha: str = "") -> str | None:
        canon = os.path.realpath(str(fp))
        rp_ledger = getattr(self, "_realpath_ledger", None)
        expected_sha = (rp_ledger.get(canon) if isinstance(rp_ledger, dict) else "") or (self.read_ledger.get(rel) or {}).get("sha256", "")
        target_sha = expected_sha or pre_sha
        if not target_sha:
            return None
        occ_ok, _cur_sha = self.lease_manager.verify_occ(fp, expected_sha256=target_sha)
        if not occ_ok:
            return (
                f"STALE_FILE_CONTENT: `{rel}` changed on disk since last read. "
                f"Re-read the file before {verb}."
            )
        return None

    def read_file(self, path: str, start_line: int = 1, end_line: int = 250) -> tuple[str, bool, bool]:
        target = self._jail_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        rel = self._rel(target)
        self.escalate_taint(TrustTier.T2_LOCAL_WORKSPACE, f"read_file:{rel}")
        sha = compute_file_sha256(target)
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        if total == 0:
            self._record_ledger_sha(target, rel, ["0-0"], sha)
            return f"{rel} (0 lines, empty file)", False, False

        s = max(1, start_line)
        e = min(total, max(s, end_line))
        if e - s + 1 > 400:
            e = s + 399

        repeated = self._is_repeated_read(rel, s, e)
        self._read_ranges.setdefault(rel, []).append((s, e))
        prev_ranges = list((self.read_ledger.get(rel) or {}).get("ranges", []))
        rng = f"{s}-{e}"
        if rng not in prev_ranges:
            prev_ranges.append(rng)
        self._record_ledger_sha(target, rel, prev_ranges, sha)

        rendered = [f"{idx}: {lines[idx - 1]}" for idx in range(s, e + 1)]
        body = f"FILE: {rel} (lines {s}-{e} of {total})\n" + "\n".join(rendered)
        if len(body) > self.max_output_chars:
            body = body[: self.max_output_chars] + "\n... [truncated]"
        return body, False, repeated

    def grep(self, pattern: str, path: str = ".", glob: str = "", max_matches: int = 80) -> str:
        base = self._jail_path(path)
        if not base.exists():
            raise FileNotFoundError(f"Path not found: {path}")
        self.escalate_taint(TrustTier.T2_LOCAL_WORKSPACE, f"grep:{path}")
        rx = re.compile(pattern)
        limit = max(1, min(max_matches, 300))
        matches: list[str] = []
        truncated = False

        owning_root = self._owning_root_for(base)
        files_to_scan = [(base, self._rel(base))] if base.is_file() else self._walk_visible_files(base, owning_root, glob=glob)

        for resolved, rel in files_to_scan:
            try:
                raw = resolved.read_bytes()
            except OSError as exc:
                logger.debug("Skipping unreadable file (%s): %s", resolved, exc)
                continue
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if rx.search(line):
                    matches.append(f"{rel}:{lineno}: {line[:240]}")
                    if len(matches) >= limit:
                        truncated = True
                        break
            if truncated:
                break

        if not matches:
            return f"No matches for /{pattern}/ in {path}"
        header = f"Matches ({len(matches)}{'+' if truncated else ''}) for /{pattern}/:"
        out = header + "\n" + "\n".join(matches)
        if len(out) > self.max_output_chars:
            out = out[: self.max_output_chars] + "\n... [truncated]"
        return out

    def write_file(self, path: str, content: str, overwrite: bool = False) -> str:
        fp, force_tier2 = self.assert_writable_path(path)
        rel = self._rel(fp)
        existed = fp.exists()
        if existed and not overwrite:
            raise FileExistsError(f"File already exists (pass overwrite=True): {path}")

        ok_lease, holder = self.lease_manager.acquire_write_lease(rel, node_id=self.node_id, node_title=self.node_title)
        if not ok_lease:
            emit_event(self.on_event, "lease_conflict", path=rel, holder=holder, node_id=self.node_id, node_title=self.node_title)
            holder_title = (holder or {}).get("node_title", "another task")
            return f"LEASE_CONFLICT: `{rel}` is currently being modified by `{holder_title}`.", True

        try:
            if existed:
                occ_err = self._check_existing_occ(fp, rel, verb="overwriting")
                if occ_err is not None:
                    return occ_err, True
            old_bytes = fp.read_bytes() if existed else b""
            old_sha = hashlib.sha256(old_bytes).hexdigest() if existed else ""
            old_text = old_bytes.decode("utf-8", errors="replace") if existed else ""
            diff_preview, changed_lines = _build_unified_diff(rel, old_text, content)
            denial = self._maybe_gate_write(rel, diff_preview, changed_lines, is_overwrite=existed, force_tier2=force_tier2)
            if denial is not None:
                return denial, True
            self._snapshot_file(fp, rel)
            if existed:
                post_gate_occ = self._check_existing_occ(fp, rel, verb="overwriting", pre_sha=old_sha)
                if post_gate_occ is not None:
                    return post_gate_occ, True
            file_mode = stat.S_IMODE(fp.stat().st_mode) if existed else 0o644
            new_bytes = content.encode("utf-8")
            atomic_write_bytes(fp, new_bytes, mode=file_mode)

            self._read_ranges.pop(rel, None)
            new_sha = compute_file_sha256(fp)
            self._record_turn_snapshot(
                rel, existed_before=existed, before_bytes=old_bytes, before_sha=old_sha,
                after_bytes=new_bytes, after_sha=new_sha,
            )
            self._record_ledger_sha(fp, rel, [f"1-{max(1, len(content.splitlines()))}"], new_sha)
            self.edited_files.add(rel)
            self.changed_lines_total += changed_lines
            summary = f"OK: wrote {rel} ({len(content.splitlines())} lines, {len(content)} chars)"
            return (f"{summary}\n{diff_preview}" if diff_preview else summary), False
        finally:
            self.lease_manager.release_write_lease(rel, node_id=self.node_id)

    def edit_file(self, path: str, target: str, replacement: str) -> tuple[str, bool]:
        fp, force_tier2 = self.assert_writable_path(path)
        if not fp.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        if not target:
            raise ValueError("target string must be non-empty")
        rel = self._rel(fp)

        ok_lease, holder = self.lease_manager.acquire_write_lease(rel, node_id=self.node_id, node_title=self.node_title)
        if not ok_lease:
            emit_event(self.on_event, "lease_conflict", path=rel, holder=holder, node_id=self.node_id, node_title=self.node_title)
            holder_title = (holder or {}).get("node_title", "another task")
            return f"LEASE_CONFLICT: `{rel}` is currently being modified by `{holder_title}`.", True

        try:
            occ_err = self._check_existing_occ(fp, rel, verb="editing")
            if occ_err is not None:
                return occ_err, True
            old_bytes = fp.read_bytes()
            old_sha = hashlib.sha256(old_bytes).hexdigest()
            content = old_bytes.decode("utf-8")
            count = content.count(target)
            if count == 0:
                raise ValueError(f"target snippet not found in {rel}")
            if count > 1:
                raise ValueError(f"target snippet matched {count} times in {rel}; provide more surrounding context")

            updated = content.replace(target, replacement, 1)
            diff_preview, changed_lines = _build_unified_diff(rel, content, updated)
            denial = self._maybe_gate_write(rel, diff_preview, changed_lines, is_overwrite=False, force_tier2=force_tier2)
            if denial is not None:
                return denial, True
            self._snapshot_file(fp, rel)
            post_gate_occ = self._check_existing_occ(fp, rel, verb="editing", pre_sha=old_sha)
            if post_gate_occ is not None:
                return post_gate_occ, True
            file_mode = stat.S_IMODE(fp.stat().st_mode)
            new_bytes = updated.encode("utf-8")
            atomic_write_bytes(fp, new_bytes, mode=file_mode)

            self._read_ranges.pop(rel, None)
            new_sha = compute_file_sha256(fp)
            self._record_turn_snapshot(
                rel, existed_before=True, before_bytes=old_bytes, before_sha=old_sha,
                after_bytes=new_bytes, after_sha=new_sha,
            )
            self._record_ledger_sha(fp, rel, [f"1-{max(1, len(updated.splitlines()))}"], new_sha)
            self.edited_files.add(rel)
            self.changed_lines_total += changed_lines
            summary = f"OK: edited {rel} (replaced {len(target.splitlines())} lines with {len(replacement.splitlines())} lines)"
            return (f"{summary}\n{diff_preview}" if diff_preview else summary), False
        finally:
            self.lease_manager.release_write_lease(rel, node_id=self.node_id)


    def web_search(self, query: str, *, urls: list[str] | None = None, max_findings: int = 6) -> tuple[str, bool]:
        if self.disable_web_search or (self.permission_policy is not None and self.permission_policy.disable_web_search):
            return "BLOCKED_BY_POLICY: web_search is disabled in offline mode.", True
        url_list = list(urls or [])[:3]
        violations = validate_privacy_scrub(query, url_list)
        if violations:
            return "PRIVACY_SCRUB_REJECTED: " + "; ".join(violations), True
        if self.search_backend is None:
            return "ERROR: web_search backend is not configured in this offline environment.", True
        clamped = max(1, min(int(max_findings), 12))
        raw_result = self.search_backend(query.strip(), url_list, clamped)
        self.escalate_taint(TrustTier.T3_EXTERNAL_UNTRUSTED, "web_search")
        for u in re.findall(r"https://[^\s)\]>]+", raw_result):
            if u not in self.urls_cited:
                self.urls_cited.append(u)
        framed = make_nonce_envelope(
            "untrusted_web_search",
            raw_result.strip(),
            attrs={"query": query.strip()[:80], "date": now_iso_utc()[:10], "taint": "T3"},
            prefix="w",
        )
        return framed, False

    def mcp_list_tools(self, *, server: str = "", query: str = "") -> str:
        if self.mcp_registry is None or not self.mcp_registry.server_names():
            return "No external MCP servers configured."
        tools = self.mcp_registry.list_tools(server=server.strip(), query=query.strip())
        if not tools:
            return f"No MCP tools matched (servers: {', '.join(self.mcp_registry.server_names())})."
        lines = [f"MCP Tools ({len(tools)}):"]
        for t in tools:
            ro = "readonly" if t.read_only_hint is True else ("mutating" if t.read_only_hint is False else "auto-check")
            params = ", ".join(strip_bidi_and_control(str(k)) for k in (t.input_schema or {}).get("properties", {}).keys())
            desc = strip_bidi_and_control(t.description).replace("\n", " ").replace("\r", " ")[:140]
            lines.append(f"- {strip_bidi_and_control(t.server)}.{strip_bidi_and_control(t.name)} [{ro}] ({params}): {desc}")
        return make_nonce_envelope(
            "untrusted_mcp_catalog",
            "\n".join(lines),
            attrs={"taint": "T3"},
            prefix="c",
        )

    def memory_search(
        self,
        query: str,
        *,
        scope: str = "auto",
        include_historical: bool = False,
        max_results: int = 6,
    ) -> tuple[str, bool]:
        """Search workspace memory with unanchored hard-block, nonce envelopes, and monotonic taint."""
        if self.unanchored:
            return "UNANCHORED_RECALL_BLOCKED: Unanchored reviewers cannot query workspace memory.", True
        if self.memory_store is None:
            return "No workspace memory store is configured.", False
        from stratum.memory_recall import MemoryRecallEngine

        eng = MemoryRecallEngine(self.memory_store, workspace_root=self.root)
        q_text = f"history of {query}" if include_historical else query
        res = eng.recall(
            user_text=q_text,
            thread_id=self.thread_id,
            node_id=self.node_id,
            domain_scope="general" if scope == "auto" else scope,
            execution_tier="work",
            unanchored=False,
            attached_note_ids=self.attached_note_ids,
            extra_mounts=self.extra_mounts,
        )
        if int(res.taint_level) >= int(TrustTier.T2_LOCAL_WORKSPACE):
            self.escalate_taint(res.taint_level, "memory_search")
        if not res.prompt_block:
            return f"No workspace memory matched query {query!r} (max_results={max_results}).", False
        return res.prompt_block[: self.max_output_chars], False

    def _gate_t3_artifact_read(self, note: dict[str, Any]) -> str | None:
        uri = str(note.get("source_uri") or "")
        nid = str(note.get("note_id") or "")
        title = str(note.get("title") or "")
        prompt_low = self.current_user_prompt.lower()
        explicitly_mentioned = bool(
            (nid and nid.lower() in prompt_low)
            or (uri and uri.lower() in prompt_low)
            or (len(title) >= 5 and title.lower() in prompt_low)
        )
        if explicitly_mentioned or int(self.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED):
            return None
        if self.approval_gate is None:
            return "APPROVAL_DENIED_BY_USER: Reading untrusted external artifact requires explicit user mention or ApprovalGate."
        argv = ("read_artifact_range", nid)
        req = ApprovalRequest(
            approval_id=f"ap_{uuid.uuid4().hex[:10]}",
            run_id=self.run_id,
            node_id=self.node_id,
            node_title=self.node_title,
            tool="read_artifact_range",
            risk_tier=2,
            risk_reasons=(f"Inspecting external web capture `{nid}` ({uri}) escalates this topic to external taint.",),
            command=f"read_artifact_range {nid}",
            cwd=str(self.root),
            diff_preview=f"Artifact: {title}\nURI: {uri}",
            argv=argv,
            capability_badges=("EXTERNAL_TAINT",),
            taint_level=int(self.taint_level),
            taint_sources=tuple(self.taint_sources),
            allow_session_pattern_enabled=False,
            approval_nonce=compute_approval_nonce(argv, str(self.root), uri),
            thread_id=self.thread_id,
            thread_title=self.thread_title,
        )
        dec = self.approval_gate.request_approval(req, on_event=self.on_event, cancel_token=self.cancel_token)
        if dec.decision == "deny":
            if getattr(dec, "timed_out", False):
                note = dec.note.strip() or "Approval request timed out without a response."
                return f"APPROVAL_TIMED_OUT: {note} No explicit user denial was recorded."
            return f"APPROVAL_DENIED_BY_USER: {dec.note.strip() or 'User declined external artifact inspection.'}"
        return None

    def read_artifact_range(self, note_id: str, *, start_line: int = 1, end_line: int = 150) -> tuple[str, bool]:
        """Read verbatim line range from an attached Stack-Note with path jail, sha256 check, and T3 gate."""
        nid = str(note_id or "").strip()
        if not nid:
            return "ERROR: note_id is required.", True
        if self.memory_store is None:
            return "ERROR: No workspace memory store is configured.", True
        if self.unanchored and nid not in self.attached_note_ids:
            return f"UNANCHORED_ARTIFACT_BLOCKED: Artifact `{nid}` is not attached to this unanchored review.", True
        note = self.memory_store.get_note(nid)
        if note is None:
            return f"ERROR: Artifact Stack-Note not found: {nid!r}", True
        prov = TrustTier(max(0, min(3, int(note.get("provenance", int(TrustTier.T2_LOCAL_WORKSPACE))))))
        if prov >= TrustTier.T3_EXTERNAL_UNTRUSTED:
            denial = self._gate_t3_artifact_read(note)
            if denial is not None:
                return denial, True
        from stratum.stack_notes import read_note_artifact_lines

        body, _stale = read_note_artifact_lines(
            self.memory_store, note, self.root, start_line=start_line, end_line=end_line, extra_mounts=self.extra_mounts,
        )
        if prov >= TrustTier.T2_LOCAL_WORKSPACE:
            self.escalate_taint(prov, f"artifact:{nid}")
            tag = "untrusted_artifact" if prov >= TrustTier.T3_EXTERNAL_UNTRUSTED else "untrusted_data"
            body = make_nonce_envelope(tag, body, attrs={"taint": f"T{int(prov)}", "note_id": nid}, prefix="a")
        return body[: self.max_output_chars], False

    def inspect_folded_trace(
        self,
        query: str,
        *,
        path: str = "",
        fold_id: int | None = None,
        mode: str = "slice",
        context_lines: int = 1,
    ) -> tuple[str, bool]:
        """Inspect a bounded pre-fold/masked raw tool trace slice or grep lines via the controller callback."""
        clean_q = str(query or "").strip()
        if not clean_q and not str(path or "").strip():
            return "ERROR: query or path is required for inspect_folded_trace.", True
        if not callable(self.trace_inspector):
            return "No folded trace archives exist in this run yet.", False
        text, is_err = self.trace_inspector(
            query=clean_q,
            path=str(path or "").strip(),
            fold_id=fold_id,
            mode=str(mode or "slice").strip().lower(),
            context_lines=int(context_lines),
        )
        return str(text)[: self.max_output_chars], bool(is_err)

    def _gate_mcp_call(
        self,
        srv: str,
        tname: str,
        args: dict[str, Any],
        reasons: tuple[str, ...],
    ) -> str | None:
        if self.approval_gate is None:
            return f"APPROVAL_DENIED_BY_USER: Interactive ApprovalGate required for `{srv}.{tname}`."
        args_pretty = json.dumps(args, indent=2, sort_keys=True, ensure_ascii=False)
        args_compact = json.dumps(args, sort_keys=True, ensure_ascii=False)
        argv = ("mcp_call", f"{srv}.{tname}")
        badges = ("MCP", "EXTERNAL_TAINT") if int(self.taint_level) >= 3 else ("MCP",)
        req = ApprovalRequest(
            approval_id=f"ap_{uuid.uuid4().hex[:10]}",
            run_id=self.run_id,
            node_id=self.node_id,
            node_title=self.node_title,
            tool=f"mcp:{srv}:{tname}",
            risk_tier=2,
            risk_reasons=reasons,
            command=f"mcp_call {srv}.{tname} {args_compact}",
            diff_preview=args_pretty,
            argv=argv,
            capability_badges=badges,
            taint_level=int(self.taint_level),
            taint_sources=tuple(self.taint_sources),
            allow_session_pattern_enabled=False,
            external_server=srv,
            approval_nonce=compute_approval_nonce(argv, "", args_pretty),
            thread_id=self.thread_id,
            thread_title=self.thread_title,
        )
        dec = self.approval_gate.request_approval(req, on_event=self.on_event, cancel_token=self.cancel_token)
        if dec.decision == "deny":
            if getattr(dec, "timed_out", False):
                note = dec.note.strip() or f"Approval request for {srv}.{tname} timed out without a response."
                return f"APPROVAL_TIMED_OUT: {note} No explicit user denial was recorded."
            note = dec.note.strip() or f"User declined external MCP call {srv}.{tname}."
            self.denied_notes.append(note)
            return f"APPROVAL_DENIED_BY_USER: {note} Do not retry this MCP call without user direction."
        return None

    def mcp_call(self, server: str, tool: str, *, arguments: dict[str, Any] | None = None) -> tuple[str, bool]:
        srv = (server or "").strip()
        tname = (tool or "").strip()
        args = dict(arguments or {})
        if not srv or not tname:
            return "ERROR: mcp_call requires both 'server' and 'tool'.", True
        if self.mcp_registry is None:
            return "ERROR: No external MCP registry is configured.", True
        conn = self.mcp_registry.get_connection(srv)
        if conn is None:
            return f"ERROR: Unknown MCP server {srv!r}.", True

        tool_info = None
        try:
            tool_info = conn.get_tool_info(tname)
        except Exception as exc:
            if "MCP_MANIFEST_DRIFT" in str(exc):
                return f"ERROR ({type(exc).__name__}): {exc}", True
            logger.debug("Could not fetch cached MCP tool metadata for %s.%s: %s", srv, tname, exc)

        cls = classify_mcp_tool(
            srv,
            tname,
            args,
            read_only_hint=tool_info.read_only_hint if tool_info is not None else None,
            destructive_hint=tool_info.destructive_hint if tool_info is not None else None,
            taint_level=int(self.taint_level),
            taint_sources=self.taint_sources,
        )
        if self.readonly and cls.requires_approval:
            return f"ERROR: Mutating MCP tool `{srv}.{tname}` is disabled in read-only mode.", True
        if cls.requires_approval:
            denial = self._gate_mcp_call(srv, tname, args, cls.reasons)
            if denial is not None:
                return denial, True

        res = self.mcp_registry.call_tool(
            srv,
            tname,
            args,
            approval_gate=self.approval_gate,
            run_id=self.run_id,
            node_id=self.node_id,
            node_title=self.node_title,
            on_event=self.on_event,
            cancel_token=self.cancel_token,
        )
        self.escalate_taint(TrustTier.T3_EXTERNAL_UNTRUSTED, f"mcp:{srv}:{tname}")
        if res.ui_resources:
            enriched = [{**r, "server": srv} for r in res.ui_resources]
            emit_event(
                self.on_event,
                "mcp_app_payload",
                server=srv,
                tool=tname,
                taint_level=int(TrustTier.T3_EXTERNAL_UNTRUSTED),
                resources=enriched,
            )
        body = res.text or "(empty MCP result)"
        if len(body) > self.max_output_chars:
            body = body[: self.max_output_chars] + "\n... [truncated]"
        framed = make_nonce_envelope(
            "untrusted_mcp_result",
            body,
            attrs={"server": srv, "tool": tname, "taint": "T3"},
            prefix="m",
        )
        return framed, res.is_error


    def _record_cmd_audit(self, command: str, cwd: str, tier: int, outcome: str, exit_code: int | None = None) -> None:
        rec = {
            "run_id": self.run_id,
            "node_id": self.node_id,
            "command": command,
            "cwd": cwd,
            "tier": tier,
            "outcome": outcome,
            "exit_code": exit_code,
        }
        self.commands_executed.append(rec)
        if self.audit_log_path is not None:
            append_command_audit(self.audit_log_path, rec)

    @staticmethod
    def _python_args_safe_for_offline_sandbox(args: list[str]) -> bool:
        safe_mods = frozenset({"pytest", "unittest", "py_compile", "compileall"})
        safe_short_flags = frozenset({"-B", "-E", "-I", "-O", "-OO", "-P", "-S", "-s", "-u", "-q", "-v"})
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok == "-c":
                return idx + 1 < len(args) and bool(args[idx + 1].strip())
            if tok == "-m":
                return idx + 1 < len(args) and args[idx + 1] in safe_mods
            if tok.startswith("-m") and len(tok) > 2:
                return tok[2:] in safe_mods
            if tok.startswith("-"):
                if tok in safe_short_flags:
                    idx += 1
                    continue
                return False
            return True
        return False

    def _is_auto_allowed_sandboxed_python(self, cls: Any, command: str, pol: EffectivePolicy, tainted_ext: bool) -> bool:
        """Honor narrowly scoped `allow_sandboxed_python` ONLY under offline kernel OS sandbox + project trust."""
        if not (pol.allow_sandboxed_python and pol.project_trusted and self.enable_os_sandbox):
            return False
        if tainted_ext or pol.force_ask_all_commands or cls.has_shell_operators or cls.outside_workspace:
            return False
        if not (self.disable_web_search or pol.disable_web_search):
            return False
        sbx_mode, _sbx_label = detect_sandbox_mode()
        if sbx_mode == "app_only" or not cls.argv:
            return False
        exe = Path(cls.argv[0]).name.lower()
        if exe not in ("python", "python3"):
            return False
        args = list(cls.argv[1:])
        if not args or not self._python_args_safe_for_offline_sandbox(args):
            return False
        low_cmd = (command or "").lower().replace("\\", "/")
        hard_floor_cues = (
            "/.ssh", "~/.ssh", ".ssh/", "/.aws", "~/.aws", "/.gnupg", "~/.gnupg",
            "/etc/passwd", "/etc/shadow", "keychain", ".config/stratum", ".config/stack-harness",
            "secrets.json", "secrets.dpapi.json", "permissions.json", ".git", ".env",
        )
        return not any(cue in low_cmd for cue in hard_floor_cues)

    def _check_policy_command_rules(self, cls: Any, command: str) -> tuple[str | None, int, bool]:
        """Evaluate global/project deny/allow rules before session or tier-0 auto-run."""
        pol = self.permission_policy
        if pol is None:
            return None, cls.tier, False
        denied = matches_command_pattern(cls.argv, command, pol.deny_patterns)
        if denied is not None:
            return f"BLOCKED_BY_POLICY (Deny Rule `{denied}`): Command is blocked by permissions policy.", 3, False
        eff_tier = cls.tier
        if pol.force_ask_all_commands and eff_tier == 0:
            eff_tier = 1
        tainted_ext = int(self.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED)
        auto_allowed = (
            eff_tier == 1
            and not tainted_ext
            and not pol.force_ask_all_commands
            and matches_command_pattern(cls.argv, command, pol.allow_patterns) is not None
        )
        if not auto_allowed and eff_tier in (1, 2):
            auto_allowed = self._is_auto_allowed_sandboxed_python(cls, command, pol, tainted_ext)
        return None, eff_tier, auto_allowed

    def run_command(self, command: str, *, cwd: str = ".", timeout_s: int = 60) -> tuple[str, bool]:
        work_dir = self._jail_path(cwd)
        if not work_dir.is_dir():
            raise FileNotFoundError(f"Working directory not found: {cwd}")
        cls = self.classifier.classify(command, cwd=work_dir, taint_level=int(self.taint_level))
        if cls.tier >= 3:
            self._record_cmd_audit(command, str(work_dir), cls.tier, "blocked_tier3")
            return "BLOCKED_BY_POLICY (Tier 3): " + "; ".join(cls.reasons), True

        deny_msg, eff_tier, policy_auto_allowed = self._check_policy_command_rules(cls, command)
        if deny_msg is not None:
            self._record_cmd_audit(command, str(work_dir), 3, "blocked_policy_deny")
            return deny_msg, True

        badges = compute_command_capability_badges(cls, taint_level=int(self.taint_level))
        if eff_tier in (1, 2) and not policy_auto_allowed:
            if self.approval_gate is None:
                self._record_cmd_audit(command, str(work_dir), eff_tier, "denied_no_gate")
                return "APPROVAL_DENIED_BY_USER: Interactive ApprovalGate not configured for gated command.", True
            tainted_ext = int(self.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED)
            force_ask = bool(self.permission_policy is not None and self.permission_policy.force_ask_all_commands)
            allow_sess = bool(eff_tier == 1 and cls.suggested_pattern and not tainted_ext and not force_ask)
            req = ApprovalRequest(
                approval_id=f"ap_{uuid.uuid4().hex[:10]}", run_id=self.run_id,
                node_id=self.node_id, node_title=self.node_title, tool="run_command",
                risk_tier=eff_tier, risk_reasons=cls.reasons, command=command.strip(),
                cwd=str(work_dir), suggested_pattern=cls.suggested_pattern if allow_sess else "",
                argv=cls.argv, capability_badges=badges, taint_level=int(self.taint_level),
                taint_sources=tuple(self.taint_sources), allow_session_pattern_enabled=allow_sess,
                approval_nonce=compute_approval_nonce(cls.argv, str(work_dir), ""),
                thread_id=self.thread_id, thread_title=self.thread_title,
            )
            dec = self.approval_gate.request_approval(req, argv=cls.argv, on_event=self.on_event, cancel_token=self.cancel_token)
            if dec.decision == "deny":
                if getattr(dec, "timed_out", False):
                    note = dec.note.strip() or "Approval request timed out without a response."
                    self._record_cmd_audit(command, str(work_dir), eff_tier, "approval_timed_out")
                    return f"APPROVAL_TIMED_OUT: {note} No explicit user denial was recorded.", True
                note = dec.note.strip() or "User declined execution."
                self.denied_notes.append(note)
                self._record_cmd_audit(command, str(work_dir), eff_tier, "denied_by_user")
                return f"APPROVAL_DENIED_BY_USER: {note} Do not retry this exact command without addressing the user's feedback.", True

        needs_exec_lease = eff_tier >= 1
        if needs_exec_lease:
            ok_exec, holder = self.lease_manager.acquire_exec_lease(node_id=self.node_id, node_title=self.node_title)
            if not ok_exec:
                emit_event(self.on_event, "lease_conflict", path="workspace_exec", holder=holder, node_id=self.node_id, node_title=self.node_title)
                return f"LEASE_CONFLICT: Workspace execution lock is held by `{(holder or {}).get('node_title', 'another task')}`.", True

        clamped_timeout = max(5, min(int(timeout_s), 300))
        try:
            use_shell = cls.has_shell_operators
            run_target: Any = command if use_shell else list(cls.argv)
            allow_net = ("NETWORK" in badges) and not (
                self.disable_web_search or (self.permission_policy is not None and self.permission_policy.disable_web_search)
            )
            proc, sbx_mode = run_sandboxed_subprocess(
                run_target, workspace_root=self.root, cwd=work_dir, env=_scrubbed_subprocess_env(),
                timeout_s=clamped_timeout, use_shell=use_shell, extra_mounts=self.extra_mounts,
                allow_workspace_write=(not self.readonly), allow_network=allow_net,
                config_dir=self.config_dir, state_base_dir=self.state_base_dir,
                extra_hard_blocks=self.extra_sandbox_hard_blocks,
                force_mode=None if self.enable_os_sandbox else "app_only",
                cancel_token=self.cancel_token,
                pgid_registry=getattr(self, "pgid_registry", None),
            )
            self.last_sandbox_mode = sbx_mode
            self.escalate_taint(TrustTier.T2_LOCAL_WORKSPACE, f"run_command:{cls.argv[0] if cls.argv else 'cmd'}")
            self._record_cmd_audit(command, str(work_dir), eff_tier, "executed", proc.returncode)
            denial = classify_sandbox_denial(proc.returncode, proc.stderr or "", proc.stdout or "", sandbox_mode=sbx_mode) if proc.returncode != 0 else None
            if denial is not None:
                emit_event(self.on_event, "sandbox_denial", **denial.to_dict())
            combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
            if len(combined) > self.max_output_chars:
                half = self.max_output_chars // 2
                combined = f"{combined[:half]}\n... [truncated middle] ...\n{combined[-half:]}"
            prefix = f"{denial.format_header()}\n" if denial is not None else ""
            return f"{prefix}EXIT_CODE={proc.returncode} (tier={eff_tier}, sandbox={sbx_mode}, cmd={command.strip()!r})\n{combined}".strip(), (proc.returncode != 0)
        except subprocess.TimeoutExpired:
            self._record_cmd_audit(command, str(work_dir), eff_tier, "timeout")
            return f"ERROR: command timed out after {clamped_timeout}s", True
        finally:
            if needs_exec_lease:
                self.lease_manager.release_exec_lease(node_id=self.node_id)

    def _maybe_gate_run_tests(self, rel_targets: list[str], keyword: str) -> str | None:
        if self.permission_policy is not None:
            for cand_argv in (
                ["pytest", "-q", *rel_targets],
                ["python", "-m", "pytest", "-q", *rel_targets],
                ["python3", "-m", "pytest", "-q", *rel_targets],
            ):
                denied = matches_command_pattern(cand_argv, " ".join(cand_argv), self.permission_policy.deny_patterns)
                if denied is not None:
                    return f"BLOCKED_BY_POLICY (Deny Rule `{denied}`): run_tests is blocked by permissions policy."

        force_ask = bool(self.permission_policy is not None and self.permission_policy.force_ask_all_commands)
        tainted = int(self.taint_level) >= int(TrustTier.T3_EXTERNAL_UNTRUSTED)
        if not (tainted or force_ask):
            return None
        if self.approval_gate is None:
            msg = (
                "Ask Every Action preset requires interactive approval for run_tests."
                if force_ask and not tainted
                else "External data in context requires interactive approval for run_tests."
            )
            return f"APPROVAL_DENIED_BY_USER: {msg}"
        argv_list = ["pytest", "-q", *rel_targets] + (["-k", keyword.strip()] if keyword.strip() else [])
        argv = tuple(argv_list)
        reason = (
            f"External data in context ({', '.join(self.taint_sources[:3])}) escalates run_tests to single-use approval."
            if tainted
            else "Ask Every Action preset requires single-use approval for run_tests."
        )
        req = ApprovalRequest(
            approval_id=f"ap_{uuid.uuid4().hex[:10]}", run_id=self.run_id,
            node_id=self.node_id, node_title=self.node_title, tool="run_tests",
            risk_tier=2 if tainted else 1, risk_reasons=(reason,), command=" ".join(argv),
            cwd=str(self.root), argv=argv,
            capability_badges=("EXEC", "EXTERNAL_TAINT") if tainted else ("EXEC",),
            taint_level=int(self.taint_level), taint_sources=tuple(self.taint_sources),
            allow_session_pattern_enabled=False, approval_nonce=compute_approval_nonce(argv, str(self.root), ""),
            thread_id=self.thread_id, thread_title=self.thread_title,
        )
        dec = self.approval_gate.request_approval(req, argv=argv, on_event=self.on_event, cancel_token=self.cancel_token)
        if dec.decision == "deny":
            if getattr(dec, "timed_out", False):
                note = dec.note.strip() or "Approval request timed out without a response."
                return f"APPROVAL_TIMED_OUT: {note} No explicit user denial was recorded."
            note = dec.note.strip() or "User declined test execution."
            self.denied_notes.append(note)
            return f"APPROVAL_DENIED_BY_USER: {note}"
        return None

    def run_tests(self, paths: list[str] | None = None, keyword: str = "") -> tuple[str, bool]:
        rel_targets: list[str] = []
        for p in (paths or []):
            jailed = self._jail_path(p)
            rel_targets.append(self._rel(jailed))
        if not rel_targets:
            rel_targets = ["tests"]

        cmd = [self.python_bin, "-m", "pytest", "-q", *rel_targets]
        if keyword.strip():
            cmd.extend(["-k", keyword.strip()])

        gate_denial = self._maybe_gate_run_tests(rel_targets, keyword)
        if gate_denial is not None:
            return gate_denial, False

        ok_exec, holder = self.lease_manager.acquire_exec_lease(node_id=self.node_id, node_title=self.node_title)
        if not ok_exec:
            holder_title = (holder or {}).get("node_title", "another task")
            return f"LEASE_CONFLICT: Workspace test runner is busy with `{holder_title}`.", False

        env = _scrubbed_subprocess_env(extra={"PYTHONDONTWRITEBYTECODE": "1"})
        try:
            proc, sbx_mode = run_sandboxed_subprocess(
                cmd, workspace_root=self.root, cwd=self.root, env=env,
                timeout_s=self.test_timeout_s, use_shell=False, extra_mounts=self.extra_mounts,
                allow_workspace_write=True, allow_network=False,
                config_dir=self.config_dir, state_base_dir=self.state_base_dir,
                extra_hard_blocks=self.extra_sandbox_hard_blocks,
                force_mode=None if self.enable_os_sandbox else "app_only",
                cancel_token=self.cancel_token,
                pgid_registry=getattr(self, "pgid_registry", None),
            )
            self.last_sandbox_mode = sbx_mode
            self.escalate_taint(TrustTier.T2_LOCAL_WORKSPACE, "run_tests")
            self._record_cmd_audit(f"pytest -q {' '.join(rel_targets)}", str(self.root), 0 if int(self.taint_level) < 3 else 2, "executed", proc.returncode)
        except subprocess.TimeoutExpired:
            return f"ERROR: pytest timed out after {self.test_timeout_s}s", False
        finally:
            self.lease_manager.release_exec_lease(node_id=self.node_id)

        combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
        if len(combined) > self.max_output_chars:
            half = self.max_output_chars // 2
            combined = f"{combined[:half]}\n... [truncated middle] ...\n{combined[-half:]}"
        header = f"EXIT_CODE={proc.returncode} (cmd: pytest -q {' '.join(rel_targets)})"
        return f"{header}\n{combined}", (proc.returncode == 0)


