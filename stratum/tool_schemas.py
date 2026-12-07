"""Static tool schemas, Gemini search sidecar builder, unified diffs, and subprocess env scrubbing."""
from __future__ import annotations

import difflib
import os
from pathlib import Path
from typing import Any, Callable

from stratum.contracts import now_iso_utc
from stratum.engine import (
    DEFAULT_DISTILLER_MODEL,
    InteractionsBackend,
    extract_text_from_content,
    make_user_step,
)

SearchBackendFn = Callable[[str, list[str], int], str]

PLAN_ONLY_TOOL_NAMES: frozenset[str] = frozenset({
    "list_files", "read_file", "grep", "web_search", "mcp_list_tools", "mcp_call",
    "memory_search", "read_artifact_range", "inspect_folded_trace",
})

SENSITIVE_EDIT_FILES = frozenset({"pyproject.toml", "package.json", "cargo.toml", "go.mod"})
PACKAGE_REPO_ROOT = Path(__file__).resolve().parent.parent

_IMMUTABLE_BASENAMES = frozenset({
    "sitecustomize.py",
    "usercustomize.py",
    "conftest.py",
    ".mcp.json",
    "mcp_config.json",
    "scars.jsonl",
    "user_profile.json",
    "mcp_manifest_lock.json",
    "secrets.json",
    "secrets.dpapi.json",
    "onboarding.json",
    "permissions.json",
    "memory.sqlite",
    "memory.sqlite-wal",
    "memory.sqlite-shm",
    "search_index.sqlite",
    "search_index.sqlite-wal",
    "search_index.sqlite-shm",
})

from stratum.security import (
    IMMUTABLE_HARNESS_DIRS,
    SUBPROCESS_SCRUB_ENV_EXACT as _SUBPROCESS_SCRUB_EXACT,
    SUBPROCESS_SCRUB_ENV_PREFIXES as _SUBPROCESS_SCRUB_PREFIXES,
    SUBPROCESS_SCRUB_ENV_TOKENS as _SUBPROCESS_SCRUB_TOKENS,
    scrubbed_subprocess_env as _scrubbed_subprocess_env,
)

_IMMUTABLE_DIR_NAMES = IMMUTABLE_HARNESS_DIRS | frozenset({".vscode"})
_SUBPROCESS_SCRUB_SUFFIXES = _SUBPROCESS_SCRUB_TOKENS



class ImmutablePathBlockedError(PermissionError):
    """Raised when an agent attempts to write to a harness-owned or execution-hijack path."""


READONLY_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "list_files",
        "description": "List relative file paths inside the workspace, skipping build/cache folders.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative directory inside the workspace (default '.')."},
                "pattern": {"type": "string", "description": "Optional filename glob or substring filter."},
                "max_results": {"type": "integer", "description": "Maximum number of paths to return (default 200, max 1000)."},
            },
        },
    },
    {
        "type": "function",
        "name": "read_file",
        "description": "Read a 1-indexed inclusive line range from a file inside the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path of the file to read."},
                "start_line": {"type": "integer", "description": "1-indexed start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-indexed inclusive end line (default 250, max window 400)."},
            },
            "required": ["path"],
        },
    },
    {
        "type": "function",
        "name": "grep",
        "description": "Search workspace text files with a Python regular expression and return relpath:lineno:line matches.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Python regex pattern to search for."},
                "path": {"type": "string", "description": "Relative file or directory scope (default '.')."},
                "glob": {"type": "string", "description": "Optional filename glob filter such as '*.py' or '*.md'."},
                "max_matches": {"type": "integer", "description": "Maximum matches to return (default 80, max 300)."},
            },
            "required": ["pattern"],
        },
    },
    {
        "type": "function",
        "name": "web_search",
        "description": "Search live public web sources via Gemini Search Grounding (and optional URL Context) and return concise, dated, URL-cited findings. Never include private names, secrets, or local file paths in queries.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Generic, privacy-stripped search query."},
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional specific public HTTPS URLs to inspect via URL Context (max 3).",
                },
                "max_findings": {"type": "integer", "description": "Max bulleted findings to return (default 6, max 12)."},
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "mcp_list_tools",
        "description": "List configured external MCP servers and their cached tools (name, server, read-only hint, description, parameters).",
        "parameters": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "Optional MCP server name filter."},
                "query": {"type": "string", "description": "Optional case-insensitive substring filter over tool names or descriptions."},
            },
        },
    },
    {
        "type": "function",
        "name": "memory_search",
        "description": "Search workspace-wide memory (rules, decisions, Stack-Notes, open loops, and optional bi-temporal history).",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query over workspace memory."},
                "scope": {"type": "string", "description": "Optional scope filter ('auto', 'global', 'code', 'ui', 'ops')."},
                "include_historical": {"type": "boolean", "description": "Include superseded bi-temporal history (default false)."},
                "max_results": {"type": "integer", "description": "Maximum memory items to return (default 6, max 15)."},
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "read_artifact_range",
        "description": "Read a 1-indexed verbatim line range from an attached Stack-Note artifact verified against live disk sha256.",
        "parameters": {
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "Stack-Note ID (e.g. 'sn_...')."},
                "start_line": {"type": "integer", "description": "1-indexed start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-indexed inclusive end line (default 150, max window 400)."},
            },
            "required": ["note_id"],
        },
    },
    {
        "type": "function",
        "name": "inspect_folded_trace",
        "description": "Search or retrieve raw pre-fold or masked tool outputs from the lossless trace archive. Use mode='grep' for compact exact/regex line matches (IDs, log lines, error codes); use mode='slice' (default) for broader context around a file, symbol, or topic.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Exact token, regex pattern (in grep mode), symbol, error snippet, or keyword to locate in archived traces."},
                "path": {"type": "string", "description": "Optional workspace-relative file path filter."},
                "fold_id": {"type": "integer", "description": "Optional specific fold number to inspect."},
                "mode": {"type": "string", "enum": ["grep", "slice"], "description": "Use 'grep' for exact/regex matching lines with +/- context (ultra-compact); 'slice' for ranked entry slices (default)."},
                "context_lines": {"type": "integer", "description": "Context lines before/after each match in grep mode (0-5, default 1)."},
            },
            "required": ["query"],
        },
    },
]

TOOL_SCHEMAS: list[dict[str, Any]] = [
    *READONLY_TOOL_SCHEMAS,
    {
        "type": "function",
        "name": "mcp_call",
        "description": "Invoke a tool on a configured external MCP server. Read-only tools auto-run; mutating or external actions pause for user approval.",
        "parameters": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "Configured MCP server name."},
                "tool": {"type": "string", "description": "Exact MCP tool name from mcp_list_tools."},
                "arguments": {"type": "object", "description": "JSON object of tool arguments."},
            },
            "required": ["server", "tool"],
        },
    },
    {
        "type": "function",
        "name": "write_file",
        "description": "Create or overwrite a UTF-8 file inside the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path of the file to write."},
                "content": {"type": "string", "description": "Full UTF-8 file contents to write."},
                "overwrite": {"type": "boolean", "description": "Allow overwriting an existing file (default false)."},
            },
            "required": ["path", "content"],
        },
    },
    {
        "type": "function",
        "name": "edit_file",
        "description": "Replace one exact unique snippet in an existing workspace file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path of the file to modify."},
                "target": {"type": "string", "description": "Exact existing snippet (must appear exactly once in the file)."},
                "replacement": {"type": "string", "description": "Replacement text."},
            },
            "required": ["path", "target", "replacement"],
        },
    },
    {
        "type": "function",
        "name": "run_command",
        "description": "Run a shell command inside the workspace subject to 4-tier deterministic risk classification and approval gating.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run inside the workspace."},
                "cwd": {"type": "string", "description": "Optional workspace-relative working directory (default '.')."},
                "timeout_s": {"type": "integer", "description": "Optional timeout in seconds (default 60, max 300)."},
            },
            "required": ["command"],
        },
    },
    {
        "type": "function",
        "name": "run_tests",
        "description": "Execute pytest inside the workspace and return exit code plus combined output.",
        "parameters": {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional relative test files or directories (default ['tests']).",
                },
                "keyword": {"type": "string", "description": "Optional pytest -k keyword filter."},
            },
        },
    },
]


def schemas_for_mode(tools_mode: str, *, disable_web_search: bool = False) -> list[dict[str, Any]]:
    """Return static tool declarations for `none`, `readonly`, `fast`, or `full` mode."""
    if tools_mode == "none":
        return []
    if tools_mode == "fast":
        base = [s for s in READONLY_TOOL_SCHEMAS if s["name"] == "web_search"]
    elif tools_mode == "readonly":
        base = READONLY_TOOL_SCHEMAS
    else:
        base = TOOL_SCHEMAS
    if disable_web_search:
        return [s for s in base if s.get("name") != "web_search"]
    return base


def make_gemini_search_sidecar(
    backend: InteractionsBackend,
    *,
    default_model: str = DEFAULT_DISTILLER_MODEL,
    url_model: str = "gemini-4-hydrogen",
) -> SearchBackendFn:
    """Create a Gemini Interactions Search Grounding + URL Context sidecar function."""

    def _search(query: str, urls: list[str], max_findings: int) -> str:
        clean_urls = [u.strip() for u in urls[:3] if u.strip()]
        sidecar_tools: list[dict[str, Any]] = [{"type": "google_search"}]
        if clean_urls:
            sidecar_tools.append({"type": "url_context"})
        chosen_model = url_model if clean_urls else default_model
        url_block = ("\nInspect URLs: " + ", ".join(clean_urls)) if clean_urls else ""
        prompt = (
            f"UTC Date: {now_iso_utc()[:10]}\n"
            f"Query: {query}{url_block}\n\n"
            f"Return ONLY up to {max_findings} concise bulleted factual claims with exact numbers/dates "
            "and inline [Title](URL) citations. Zero filler and zero Unicode em dashes."
        )
        resp = backend.create_interaction(
            model=chosen_model,
            system_instruction="You are a concise web research sidecar. Return dated, URL-cited factual bullets only.",
            tools=sidecar_tools,
            input_steps=[make_user_step(prompt)],
            thinking_level="minimal",
            stream=False,
        )
        parts = [
            extract_text_from_content(st.get("content"))
            for st in resp.steps
            if st.get("type") == "model_output"
        ]
        summary = "\n".join(p for p in parts if p).strip().replace("\u2014", " - ")
        return summary or "(no grounded findings returned)"

    return _search


def _build_unified_diff(rel: str, old_text: str, new_text: str, max_lines: int = 40) -> tuple[str, int]:
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            lineterm="",
            n=2,
        )
    )
    changed = sum(1 for ln in diff_lines if (ln.startswith("+") or ln.startswith("-")) and not ln.startswith(("+++", "---")))
    if len(diff_lines) > max_lines:
        preview = "\n".join(diff_lines[:max_lines]) + f"\n... ({len(diff_lines) - max_lines} more diff lines)"
    else:
        preview = "\n".join(diff_lines)
    return preview, changed
