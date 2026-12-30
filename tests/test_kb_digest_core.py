"""Comprehensive stdlib unit & integration tests for `kb_digest_core` (Python >=3.11, zero network/third-party deps)."""
from __future__ import annotations

import asyncio
import calendar
import contextlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from kb_digest_core.audit import (
    AUDIT_LEGACY_FILENAME,
    AuditError,
    MonthlyAuditStore,
    available_months,
    load_detail,
    load_recent,
    make_change,
    public_row,
    record_audit,
)
from kb_digest_core.cli import main as cli_main
from kb_digest_core.common import REDACTED, Deferred, Failed, has_secret, redact
from kb_digest_core.config import (
    AccessPolicy,
    DigestConfig,
    LLMConfig,
    SourcesConfig,
    load_config,
    resolve_kb_roots,
    save_config,
    validate_safe_paths,
)
from kb_digest_core.guards import (
    apply_unified_replaces,
    check_cairn_text_safety,
    extract_relevant_body,
    has_content_shrink_regression,
    validate_sanitized_markdown,
)
from kb_digest_core.kb_compiler import _validate_target_dir
from kb_digest_core.kb_store import (
    InMemoryKBStore,
    KBConflictError,
    KBStore,
    KBWriteRequest,
    LocalMarkdownKBStore,
)
from kb_digest_core.llm import (
    CallableLLMClient,
    ConfiguredLLMClient,
    LLMResult,
    _UnixJSONToolBridge,
    parse_json_reply,
)
from kb_digest_core.search_engine import (
    ListFolderState,
    SearchBudgets,
    _format_list_folder_result,
    akb_search,
    kb_search,
)
from kb_digest_core.pipeline import (
    PlannedWrite,
    _write_allowed,
    digest_snapshot,
    plan_incremental_window,
    policy_version,
    run_background_once,
)
from kb_digest_core.sources import discover_sessions, load_snapshot, snapshot_from_manual_dict
from kb_digest_core.store import Store, writer_lock
from kb_digest_core.agent_digest import (
    AGENT_DIGEST_SYSTEM_PROMPT,
    AGENT_DIGEST_TOOL_REGISTRY,
    build_agent_digest_system_prompt,
    compile_kb_agentic,
)
from kb_digest_core.agent_runtime import (
    AgentRuntimeRun,
    ClaudeCodeAgentRuntime,
    CodexCLIAgentRuntime,
    OpenAINativeAgentRuntime,
    PiNativeAgentRuntime,
    _StdioMCPServer,
    _is_exec_available,
    arun_agent_tool_session,
    detect_available_runtimes,
    resolve_agent_runtime,
    run_agent_tool_session,
)
from kb_digest_core.critic import (
    LOCAL_CAIRN_CRITIC_POLICY,
    TEAM_SHARED_CRITIC_POLICY,
    aevaluate_critic_verdicts,
    evaluate_critic_verdicts,
)
from kb_digest_core.guards import has_local_home_path
from kb_digest_core.tool_protocol import (
    FieldSpec,
    SEARCH_PHASE2_TOOL_REGISTRY,
    SEARCH_TOOL_REGISTRY,
    ToolCall,
    ToolExecutionResult,
    ToolLoopBudgets,
    ToolRegistry,
    ToolSpec,
)
from kb_digest_core.work_items import (
    PERSONAL_TASK_STATES,
    TEAM_FOLLOWUP_STATES,
    has_completion_evidence,
    is_delegated_active,
    map_followup_to_task_state,
    map_task_state_to_followup,
    normalize_work_item_key,
)


class _CallbackNativeClient:
    """Test helper exposing a `(stage, sys, msg) -> dict` callback as a native `AgentRuntime` + `LLMClient`."""

    name = "mock-native"
    native_tools = True

    def __init__(self, fn):
        self.fn = fn
        self.last_tool_names: list[str] = []

    def is_available(self) -> bool:
        return True

    def complete_json(self, stage: str, system_prompt: str, user_message: str, *, retries: int = 1) -> LLMResult:
        del retries
        raw = self.fn(stage, system_prompt, user_message)
        data = raw if isinstance(raw, dict) else parse_json_reply(str(raw))
        return LLMResult(data, {"input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0}, 0.0, "mock-native", "mock", "off")

    def run_tool_session(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict],
        tool_executor,
        max_turns: int = 12,
        deadline_seconds: float = 600.0,
    ) -> AgentRuntimeRun:
        del deadline_seconds
        self.last_tool_names = [str(s.get("name") or "") for s in tool_schemas]
        msg = initial_message
        turns = 0
        calls = 0
        for _ in range(max(1, max_turns)):
            turns += 1
            raw = self.fn(stage, system_prompt, msg)
            if not isinstance(raw, dict):
                raw = parse_json_reply(str(raw))
            batch = raw.get("actions") if isinstance(raw.get("actions"), list) else [raw]
            obs_parts: list[str] = []
            terminated = False
            for item in batch:
                name = str(item.get("action") or "")
                params = {k: v for k, v in item.items() if k != "action"}
                calls += 1
                out = tool_executor(name, params)
                obs_parts.append(str(out.get("text") or ""))
                if out.get("terminate"):
                    terminated = True
                    break
            if terminated:
                break
            msg = "\n\n".join(obs_parts)
        return AgentRuntimeRun(
            runtime=self.name,
            turns=turns,
            tool_calls=calls,
            usage={"input": 10 * turns, "output": 5 * turns, "cacheRead": 0, "cacheWrite": 0},
            stop_reason="finish",
        )
from kb_digest_core.task_compiler import compile_task_channel
from kb_digest_core.team_lifecycle import (
    TeamKBError,
    critic_validate_team_updates,
    merge_and_compact_sources,
    normalize_folder,
    normalize_followup_state,
    normalize_tags,
    resolve_team_article_body,
    validate_and_build_stage_item,
)
from kb_digest_core.trajectory_compiler import synthesize_growth_trajectory
from kb_digest_core.vault_index import VaultIndex


class FakeLLM:
    name = "fake-native"
    native_tools = True

    def __init__(self, responses: dict[str, list[dict]], *, fail_stage: str | None = None):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.fail_stage = fail_stage
        self.calls: list[tuple[str, str]] = []
        self.stage_calls: dict[str, int] = {}
        self.stage_usage: dict[str, dict[str, int]] = {}

    def is_available(self) -> bool:
        return True

    def run_tool_session(
        self,
        *,
        stage: str,
        system_prompt: str,
        initial_message: str,
        tool_schemas: list[dict],
        tool_executor,
        max_turns: int = 12,
        deadline_seconds: float = 600.0,
    ) -> AgentRuntimeRun:
        del system_prompt, tool_schemas, deadline_seconds
        msg = initial_message
        turns = 0
        calls = 0
        for _ in range(max(1, max_turns)):
            turns += 1
            raw = self.complete_json(stage, "", msg).data
            batch = raw.get("actions") if isinstance(raw.get("actions"), list) else [raw]
            obs_parts: list[str] = []
            terminated = False
            for item in batch:
                name = str(item.get("action") or "")
                params = {k: v for k, v in item.items() if k != "action"}
                calls += 1
                out = tool_executor(name, params)
                obs_parts.append(str(out.get("text") or ""))
                if out.get("terminate"):
                    terminated = True
                    break
            if terminated:
                break
            msg = "\n\n".join(obs_parts)
        return AgentRuntimeRun(
            runtime=self.name,
            turns=turns,
            tool_calls=calls,
            usage={"input": 100 * turns, "output": 50 * turns, "cacheRead": 0, "cacheWrite": 0},
            stop_reason="finish",
        )

    def complete_json(self, stage: str, system_prompt: str, user_message: str, *, retries: int = 1) -> LLMResult:
        self.calls.append((stage, user_message))
        self.stage_calls[stage] = self.stage_calls.get(stage, 0) + 1
        self.stage_usage.setdefault(stage, {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0})["input"] += 100
        if self.fail_stage == stage:
            raise Failed(f"simulated-{stage}-failure")
        queue = self.responses.get(stage)
        if not queue:
            raise AssertionError(f"Unexpected LLM call for stage={stage!r}")
        data = queue.pop(0) if len(queue) > 1 else queue[0]
        return LLMResult(
            data=data,
            usage={"input": 100, "output": 50, "cacheRead": 0, "cacheWrite": 0},
            elapsed=0.01,
            backend="fake",
            model="fake/test",
            thinking="low",
        )


class TestRedactorGuardsAndSlicer(unittest.TestCase):
    def test_redactor_and_has_secret_fix_underscore_boundary_bypass(self):
        # These all bypassed the legacy `\b(?:secret|password|access_token)\b` regex!
        for secret_sample in (
            "client_secret=aB3x9K!mPq7Rz2Vw8Lp4",
            "db_password=MyP@ss(2026)!",
            "entra_access_token=9f8e7d6c5b4a3210fedcba9876543210",
            "Authorization: Bearer xY9zK2mP7qR4vW8nL3bT",
            "postgres://admin:S3cr3tP@ss99@db.internal:5432/app",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            "github_pat_11ABCDEF0123456789_xyzXYZ0123456789abcdef0123456789",
        ):
            self.assertTrue(has_secret(secret_sample), f"Failed to detect secret: {secret_sample}")
            self.assertIn(REDACTED, redact(secret_sample))

        benign = (
            "def auth(client_secret: str, password: null, api_key: Optional[str]) -> bool:\n"
            '    api_key = os.environ["APP_API_KEY"]\n'
            "    Authorization: Bearer <token>\n"
            "    password: false\n"
        )
        self.assertFalse(has_secret(benign))
        self.assertEqual(redact(benign), benign)

    def test_table_header_preserving_section_slicer(self):
        rows = "\n".join(f"| col_{i} | int | Description for column {i} |" for i in range(1, 80))
        body = (
            "# Schema Reference\n\nIntro summary.\n\n"
            "## Events Table\n\n"
            "| Column | Type | Notes |\n"
            "|---|---|---|\n"
            f"{rows}\n"
            "| target_special_flag | bool | Controls retry backoff |\n\n"
            "## Unrelated Section\n\nLots of unrelated prose.\n" * 40
        )
        excerpt, truncated, omitted = extract_relevant_body(body, "target_special_flag", cap=700)
        self.assertTrue(truncated)
        self.assertIn("| Column | Type | Notes |", excerpt)
        self.assertIn("|---|---|---|", excerpt)
        self.assertIn("target_special_flag", excerpt)
        self.assertIn("## Unrelated Section", omitted)

    def test_unified_replaces_and_shrink_guard(self):
        doc = "---\ntitle: T\n---\n\n# Doc\n\n| K | V |\n|---|---|\n| a | 1 |\n| b | 2 |\n\nSee [[ref-1]].\n"
        _, app, rej = apply_unified_replaces("cairn:a.md", doc, [{"old_text": "| a | 1 |", "new_text": "| a | 1 |\n\nBreak!"}])
        self.assertEqual(len(app), 0)
        self.assertTrue(any("breaks-markdown-table" in r for r in rej))
        after, app, rej = apply_unified_replaces("cairn:a.md", doc, [{"old_text": "| b | 2 |", "new_text": "| b | 2 |\n| c | 3 |"}])
        self.assertEqual((len(app), rej), (1, []))
        self.assertIn("| c | 3 |", after)
        self.assertTrue(has_content_shrink_regression("x" * 1000, "x" * 300))
        self.assertFalse(has_content_shrink_regression("x" * 1000, "x" * 900))
        self.assertIn("dropped-frontmatter", validate_sanitized_markdown(doc, doc, "Body only", created=False))
        self.assertIn("secret-detected-in-team-article", check_cairn_text_safety("db_password=SuperSecret2026!"))


class TestUnifiedAuditTrail(unittest.TestCase):
    def test_monthly_rotation_legacy_migration_truncation_flag_and_short_circuit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "audit"
            jan = float(calendar.timegm((2026, 1, 15, 12, 0, 0)))
            feb = float(calendar.timegm((2026, 2, 10, 8, 0, 0)))

            # Seed an older-schema legacy `.kb-audit.sqlite3` file
            root.mkdir(mode=0o700, parents=True)
            legacy = root / AUDIT_LEGACY_FILENAME
            conn = sqlite3.connect(str(legacy))
            conn.executescript("""
                CREATE TABLE kb_writes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_at REAL NOT NULL, batch_id TEXT NOT NULL, trigger TEXT NOT NULL,
                    actor_id TEXT NOT NULL, actor_name TEXT NOT NULL, chat_id TEXT NOT NULL,
                    chat_type TEXT NOT NULL, chat_name TEXT NOT NULL, trigger_message_id TEXT NOT NULL,
                    focus TEXT NOT NULL, note TEXT NOT NULL, article_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, previous_revision INTEGER NOT NULL, action TEXT NOT NULL,
                    title TEXT NOT NULL, previous_title TEXT, description TEXT NOT NULL,
                    previous_description TEXT, body TEXT, previous_body TEXT, body_sha256 TEXT NOT NULL,
                    previous_body_sha256 TEXT, tags_json TEXT NOT NULL, previous_tags_json TEXT,
                    status TEXT NOT NULL, previous_status TEXT, folder TEXT NOT NULL, previous_folder TEXT,
                    changed_fields_json TEXT NOT NULL, source_message_ids_json TEXT NOT NULL,
                    UNIQUE(batch_id, article_id, revision)
                )
            """)
            with conn:
                conn.execute(
                    """INSERT INTO kb_writes (
                        recorded_at, batch_id, trigger, actor_id, actor_name, chat_id, chat_type,
                        chat_name, trigger_message_id, focus, note, article_id, revision,
                        previous_revision, action, title, description, body, body_sha256,
                        tags_json, status, folder, changed_fields_json, source_message_ids_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (jan, "b-old", "kb_digest_command", "u1", "Alice", "c1", "group",
                     "Team", "m1", "", "", "legacy-art", 1, 0, "created", "Legacy",
                     "Desc", "Legacy body", "sha", "[]", "confirmed", "articles", "[]", '["m1"]'),
                )
            conn.close()
            os.chmod(legacy, 0o600)

            self.assertEqual(available_months(root), ["2026-01"])

            # Write a >32KB body in Feb -> migrates legacy + records `body_truncated=True` + keeps full SHA-256!
            huge_body = "A" * 40_000
            chg = make_change(None, {
                "article_id": "huge-doc", "revision": 1, "title": "Huge",
                "body": huge_body, "status": "confirmed", "folder": "articles",
                "sources": [{"id": "m2", "chat_id": "c1"}],
            })
            self.assertTrue(chg["body_truncated"])
            self.assertEqual(len(chg["body"]), 32_000)
            record_audit(root, "b-feb", {"meta": {"trigger": "local_auto_digest", "recorded_at": feb}, "changes": [chg]})
            # Idempotent replay
            record_audit(root, "b-feb", {"meta": {"trigger": "local_auto_digest", "recorded_at": feb}, "changes": [chg]})

            self.assertFalse(legacy.exists())
            self.assertEqual(available_months(root), ["2026-02", "2026-01"])
            rows = load_recent(root, limit=10)
            self.assertEqual([r["article_id"] for r in rows], ["huge-doc", "legacy-art"])
            pub = public_row(load_detail(root, "2026-02", rows[0]["id"]), include_bodies=True)
            self.assertTrue(pub["body_truncated"])
            self.assertIn("+AAAA", pub["body_diff"])

            # Test MonthlyAuditStore facade
            ms = MonthlyAuditStore(root)
            self.assertEqual(len(ms.query(limit=1)), 1)


class TestTeamLifecycleEngine(unittest.TestCase):
    def test_surgical_edits_96kb_support_source_compaction_rbac_and_fail_closed_critic(self):
        # 1. Surgical edit on >12KB existing article succeeds with zero 12K write cliff!
        big_body = "# Large Reference\n\n" + ("Detail line.\n" * 1500) + "\n## Footer\nOld footer line.\n"
        self.assertGreater(len(big_body), 18_000)
        patched = resolve_team_article_body(
            article_id="large-ref",
            existing_body=big_body,
            edits=[{"old_text": "Old footer line.", "new_text": "Old footer line.\nNew verified footer line."}],
        )
        self.assertIn("New verified footer line.", patched)
        self.assertGreater(len(patched), 18_000)

        # 2. Full-body accidental truncation triggers shrink regression guard!
        with self.assertRaises(TeamKBError) as ctx:
            resolve_team_article_body(article_id="large-ref", existing_body=big_body, body="Oops truncated.")
        self.assertEqual(str(ctx.exception), "body_shrink_regression")

        # 3. Source compaction > 1000 never wedges!
        old_s = [{"id": f"m{i}", "chat_id": "c1", "created_at": float(i)} for i in range(995)]
        new_s = [{"id": f"m{i}", "chat_id": "c1", "created_at": float(i)} for i in range(995, 1020)]
        merged = merge_and_compact_sources(old_s, new_s, max_sources=1000)
        self.assertEqual(len(merged), 1000)
        self.assertEqual(merged[0]["id"], "m0")
        self.assertEqual(merged[-1]["id"], "m1019")

        # 4. Stage validator enforces AccessPolicy, underscore credential bypass, and bot-echo provenance
        policy = AccessPolicy(can_write_folder=lambda _ns, f: f.startswith("projects/alpha"))
        sources = {
            "m1": {"id": "m1", "chat_id": "c1", "author": "Alice", "created_at": 100.0},
            "m_bot": {"id": "m_bot", "chat_id": "c1", "author": "Bot", "created_at": 101.0},
        }
        with self.assertRaises(TeamKBError) as e_rbac:
            validate_and_build_stage_item(
                article_id="doc-a", title="Doc A", body="Clean text.", expected_revision=0,
                source_ids=["m1"], sources_map=sources, new_ids={"m1"}, existing_updates=[],
                read_revisions={}, searched=True, folder="projects/beta", access_policy=policy,
            )
        self.assertEqual(str(e_rbac.exception), "folder_permission_denied")

        # Context-human + new-bot MUST ALSO be rejected (`(source_ids & new_ids) - bot_message_ids` is empty!)
        with self.assertRaises(TeamKBError) as e_bot_ctx:
            validate_and_build_stage_item(
                article_id="doc-a", title="Doc A", body="Clean text.", expected_revision=0,
                source_ids=["m1", "m_bot"], sources_map=sources, new_ids={"m_bot"}, existing_updates=[],
                read_revisions={}, searched=True, folder="projects/alpha", access_policy=policy,
                bot_message_ids={"m_bot"},
            )
        self.assertEqual(str(e_bot_ctx.exception), "bot_echo_only_source")

        with self.assertRaises(TeamKBError) as e_bot:
            validate_and_build_stage_item(
                article_id="doc-a", title="Doc A", body="Clean text.", expected_revision=0,
                source_ids=["m_bot"], sources_map=sources, new_ids={"m_bot"}, existing_updates=[],
                read_revisions={}, searched=True, folder="projects/alpha", access_policy=policy,
                bot_message_ids={"m_bot"},
            )
        self.assertEqual(str(e_bot.exception), "bot_echo_only_source")

        with self.assertRaises(TeamKBError) as e_sec:
            validate_and_build_stage_item(
                article_id="doc-a", title="Doc A", body="Use client_secret=aB3x9K!mPq7Rz2Vw8Lp4",
                expected_revision=0, source_ids=["m1"], sources_map=sources, new_ids={"m1"},
                existing_updates=[], read_revisions={}, searched=True, folder="projects/alpha",
            )
        self.assertEqual(str(e_sec.exception), "credential_detected")

        # 5. Fail-closed LLM Critic via CallableLLMClient
        valid_item = validate_and_build_stage_item(
            article_id="doc-a", title="Doc A", body="Clean engineering note.",
            expected_revision=0, source_ids=["m1"], sources_map=sources, new_ids={"m1"},
            existing_updates=[], read_revisions={}, searched=True, folder="open/tasks/alpha",
            status="open", open_kind="task", followup_state="in_progress",
            access_policy=AccessPolicy(can_write_folder=lambda _ns, f: f.startswith("open/tasks")),
        )
        self.assertEqual(valid_item["folder"], "open/tasks/alpha")
        self.assertEqual(valid_item["followup_state"], "in_progress")
        self.assertEqual(normalize_folder("projects/alpha", status="open", open_kind="task"), "open/tasks/projects")

        # Critic omits article -> fail-closed drops it!
        omitting_critic = CallableLLMClient(lambda _st, _sys, _usr: {"verdicts": []})
        kept, verdicts = critic_validate_team_updates([valid_item], critic_llm=omitting_critic)
        self.assertEqual(kept, [])
        self.assertEqual(verdicts[0]["reason"], "critic_omitted_fail_closed")

        # Critic keeps article -> preserved!
        keeping_critic = CallableLLMClient(lambda _st, _sys, _usr: {"verdicts": [{"article_id": "doc-a", "action": "keep", "reason": "ok"}]})
        kept2, _ = critic_validate_team_updates([valid_item], critic_llm=keeping_critic)
        self.assertEqual(len(kept2), 1)

        # Critic blocks cross-folder move OUT of a disallowed source folder!
        move_pol = AccessPolicy(can_write_folder=lambda _ns, f: f.startswith("projects/public"))
        kept_mv, mv_verdicts = critic_validate_team_updates(
            [{**valid_item, "folder": "projects/public", "status": "confirmed"}],
            existing_by_id={"doc-a": {"article_id": "doc-a", "folder": "open/tasks/secret", "status": "open", "body": "old"}},
            access_policy=move_pol,
        )
        self.assertEqual(kept_mv, [])
        self.assertEqual(mv_verdicts[0]["reason"], "folder_permission_denied")


class TestDualTriggerPipelineAndCLI(unittest.TestCase):
    def _make_vault(self, root: Path) -> dict[str, Path]:
        cairn = root / "cairn"
        personal = root / "personal"
        (cairn / "projects/demo").mkdir(parents=True)
        (personal / "tasks").mkdir(parents=True)
        (personal / "weekly").mkdir(parents=True)
        (personal / "private").mkdir(parents=True)
        (cairn / "log.md").write_text("# Wiki Log\n", encoding="utf-8")
        (personal / "log.md").write_text("# Personal Log\n", encoding="utf-8")
        (cairn / "projects/demo/service.md").write_text(
            "---\ntitle: \"Demo Service\"\ndescription: \"Core flow\"\ntags: [demo]\nsources: []\nupdated: 2026-12-10\n---\n\n"
            "# Demo Service\n\n## Overview\n\nBaseline overview.\n",
            encoding="utf-8",
        )
        return {"cairn": cairn, "personal": personal}

    def test_dual_trigger_max_age_seconds_and_audit_and_doctor_cli(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            code_dir = root / "code" / "repo"
            code_dir.mkdir(parents=True)
            pi_dir = root / "pi"
            pi_dir.mkdir()

            sf = pi_dir / "active.jsonl"
            sf.write_text("\n".join([
                json.dumps({"type": "session", "version": 3, "id": "active-1", "cwd": str(code_dir)}),
                json.dumps({"type": "message", "id": "m1", "parentId": None, "timestamp": "2026-12-18T10:00:00Z", "message": {"role": "user", "content": "working..."}}),
                json.dumps({"type": "message", "id": "m2", "parentId": "m1", "timestamp": "2026-12-18T10:01:00Z", "message": {"role": "assistant", "stopReason": "stop", "content": "updated demo service"}}),
            ]) + "\n", encoding="utf-8")

            t0 = 1797000000.0
            os.utime(sf, (t0, t0))

            kbc = root / "kb-config.json"
            kbc.write_text(json.dumps({
                "version": 2,
                "vault_path": str(root),
                "namespaces": {"cairn": {"path": "cairn"}, "personal": {"path": "personal"}},
            }), encoding="utf-8")

            state_dir = root / "state"
            cfg = DigestConfig(
                idle_seconds=3600,
                max_age_seconds=18000,
                allowed_cwds=(root / "code",),
                exact_cwds=(),
                write_scope=("cairn", "personal"),
                update_kb_index=False,
                kb_config_path=kbc,
                sources=SourcesConfig(enabled=("pi",), pi_sessions=pi_dir),
                llm=LLMConfig(default_backend="openai-compat", default_model="gpt-test"),
            )
            save_config(state_dir / "config.json", cfg)

            def make_llm():
                return FakeLLM({
                    "agent_digest": [
                        {"action": "read_article", "refs": ["cairn:projects/demo/service.md"]},
                        {
                            "action": "stage_kb_edit",
                            "ref": "cairn:projects/demo/service.md",
                            "edits": [{
                                "old_text": "Baseline overview.",
                                "new_text": "Baseline overview.\n\n- Use exponential backoff.",
                                "reason": "add",
                            }],
                        },
                        {
                            "action": "stage_trajectory_signals",
                            "weekly_item": {"eligible": True, "project": "Demo", "summary": "Added backoff."},
                        },
                        {"action": "finish", "summary": "Added backoff"},
                    ],
                    "critic": [{"verdicts": [{"path": "cairn:projects/demo/service.md", "action": "keep", "reason": "ok"}]}],
                })

            # Tick 1 at t0 + 100s: not idle (<3600s) and <5h old -> skipped, BUT records `pending_since = t0`!
            r1 = run_background_once(state_dir=state_dir, cfg=cfg, kb_roots=roots, llm_factory=make_llm, now=t0 + 100)
            self.assertEqual(r1["processed"], 0)
            with Store(state_dir, write=False) as st:
                self.assertEqual(st.pending_map().get("pi:active-1"), t0)

            # Session keeps being actively modified right up to t0 + 18050s (never idle for 1h!)
            os.utime(sf, (t0 + 18040, t0 + 18040))
            r2 = run_background_once(state_dir=state_dir, cfg=cfg, kb_roots=roots, llm_factory=make_llm, now=t0 + 18050)
            # Triggered by `max_age_seconds` (18000s)!
            self.assertEqual(r2["processed"], 1)
            self.assertEqual(r2["reports"][0]["status"], "applied")
            self.assertEqual(r2["reports"][0]["agent_stop_reason"], "finish")
            self.assertIn("Use exponential backoff.", (roots["cairn"] / "projects/demo/service.md").read_text())

            # Audit DB recorded the local write (and weekly log was updated in the same single pass)!
            self.assertTrue(list((roots["personal"] / "weekly").glob("*.md")))
            audit_rows = MonthlyAuditStore(state_dir / "audit").query(limit=10, include_bodies=True)
            self.assertGreaterEqual(len(audit_rows), 1)
            self.assertEqual(audit_rows[0]["trigger"], "local_auto_digest")

            # CLI `audit`, `status`, and `doctor` all succeed cleanly!
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli_main(["--state-dir", str(state_dir), "audit", "--diff"]), 0)
            aud_json = json.loads(buf.getvalue())
            self.assertGreaterEqual(len(aud_json["rows"]), 1)

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                self.assertEqual(cli_main(["--state-dir", str(state_dir), "doctor", "--plist", str(root / "none.plist")]), 0)
            doc_json = json.loads(buf2.getvalue())
            self.assertTrue(doc_json["healthy"])

    def test_sync_vendor_script_and_drift_check(self):
        script = ROOT_DIR / "scripts" / "sync_vendor.py"
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "vendored_core"
            r1 = subprocess.run([sys.executable, "-B", str(script), str(dst), "--allow-dirty"], capture_output=True, text=True, check=False)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertTrue((dst / "_VENDOR_MANIFEST.json").is_file())
            r2 = subprocess.run([sys.executable, "-B", str(script), str(dst), "--check"], capture_output=True, text=True, check=False)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            # Mutate a vendored file -> `--check` MUST fail!
            (dst / "common.py").write_text("# tampered\n", encoding="utf-8")
            r3 = subprocess.run([sys.executable, "-B", str(script), str(dst), "--check"], capture_output=True, text=True, check=False)
            self.assertEqual(r3.returncode, 1)

    def test_access_policy_blocks_disallowed_folders_in_vault_index(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            (roots["cairn"] / "projects/secret").mkdir(parents=True)
            (roots["cairn"] / "projects/secret/doc.md").write_text("---\ntitle: S\n---\nSecret.\n", encoding="utf-8")
            pol = AccessPolicy(
                can_read_folder=lambda ns, f: ns != "cairn" or not f.startswith("projects/secret"),
                can_write_folder=lambda ns, f: ns != "cairn" or f.startswith("projects/demo"),
            )
            vi = VaultIndex(roots, access_policy=pol)
            self.assertIn("cairn:projects/demo/service.md", vi.texts)
            self.assertNotIn("cairn:projects/secret/doc.md", vi.texts)
            self.assertIsNone(_validate_target_dir("cairn", "projects/secret", vi))
            self.assertEqual(_validate_target_dir("cairn", "projects/demo", vi), "projects/demo")
            cfg = DigestConfig(write_scope=("cairn", "personal"))
            self.assertFalse(_write_allowed(PlannedWrite("kb", "cairn", "projects/other/x.md", True, "", "", [], ""), cfg, pol))
            self.assertTrue(_write_allowed(PlannedWrite("kb", "cairn", "projects/demo/x.md", True, "", "", [], ""), cfg, pol))

    def test_search_and_focused_read_deep_body_camelcase_graph_confidence_and_cli(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            # Create a >12KB doc whose key table/section sits strictly past byte 8,000 + links to a companion doc
            filler = ("Background architecture note line for filler.\n" * 240)
            self.assertGreater(len(filler), 9_000)
            deep_doc = (
                "---\ntitle: \"Policy Filter Schema\"\ndescription: \"Main DB policy tables\"\n"
                "tags: [db, schema, policy]\nupdated: 2026-12-20\n---\n\n"
                "# Policy Filter Schema\n\n## Intro\n\nSee also [[companion-runbook]].\n\n"
                f"{filler}\n"
                "### app_policy_version\n\n"
                "| Column | Type | Notes |\n|---|---|---|\n"
                "| content_update_at | datetime | Null still compiles via PolicySyncService |\n"
                "| anomaly_rule_scope | int | Scope bitmask |\n"
            )
            (roots["cairn"] / "projects/demo/policy-schema.md").write_text(deep_doc, encoding="utf-8")
            (roots["cairn"] / "projects/demo/companion-runbook.md").write_text(
                "---\ntitle: \"Companion Runbook\"\ndescription: \"Recovery steps\"\ntags: [runbook]\n---\n\n"
                "# Companion Runbook\n\nFollow steps when schema migration stalls.\n",
                encoding="utf-8",
            )
            # Also create weekly noise that mentions the same words — MUST be excluded by default!
            (roots["personal"] / "weekly/2026-12.md").write_text(
                "## 2026-12\n### W51\n- Checked app_policy_version content_update_at PolicySyncService.\n",
                encoding="utf-8",
            )

            vi = VaultIndex(roots)
            # 1. Deep-body >8KB + camelCase↔snake_case query hits #1 with zero weekly noise AND surfaces 1-hop companion!
            res = vi.search("contentUpdateAt app_policy_version PolicySyncService")
            self.assertEqual(res["hits"][0]["ref"], "cairn:projects/demo/policy-schema.md")
            self.assertIn(res["confidence"], ("high", "medium"))
            self.assertTrue(all("weekly/" not in h["ref"] for h in res["hits"]))
            self.assertIn("cairn:projects/demo/companion-runbook.md", [r["ref"] for r in res["related"]])

            # 2. Out-of-KB negative query MUST NOT return `high` confidence!
            neg = vi.search("Rust tokio async work stealing scheduler")
            self.assertNotEqual(neg["confidence"], "high")

            # 3. Focused read preserves Markdown table header, finds deep section, and slashes bytes!
            focused = vi.read_focused("cairn:projects/demo/policy-schema.md", focus="contentUpdateAt app_policy_version", budget_bytes=2000)
            self.assertTrue(focused["truncated"])
            self.assertIn("| Column | Type | Notes |", focused["body"])
            self.assertIn("content_update_at", focused["body"])
            self.assertLess(focused["returned_bytes"], 2200)

            # 4. CLI `search` and `read` work cleanly end-to-end
            state_dir = root / "state"
            buf_s = io.StringIO()
            with contextlib.redirect_stdout(buf_s):
                self.assertEqual(
                    cli_main(["--state-dir", str(state_dir), "search", "app_policy_version", "--vault-dir", str(root)]),
                    0,
                )
            s_out = json.loads(buf_s.getvalue())
            self.assertEqual(s_out["hits"][0]["ref"], "cairn:projects/demo/policy-schema.md")

            buf_r = io.StringIO()
            with contextlib.redirect_stdout(buf_r):
                self.assertEqual(
                    cli_main([
                        "--state-dir", str(state_dir), "read", "cairn:projects/demo/policy-schema.md",
                        "--focus", "anomaly_rule_scope", "--budget", "2000", "--vault-dir", str(root),
                    ]),
                    0,
                )
            r_out = json.loads(buf_r.getvalue())
            self.assertIn("anomaly_rule_scope", r_out["body"])

    def test_multi_turn_chat_sessions_and_hierarchical_vault_helpers(self):
        # 1. OpenAINativeAgentRuntime retry (429/503), multimodal tool images, async, and complete_json
        import unittest.mock as mock
        import urllib.error

        captured_bodies: list[dict] = []
        seq = {"n": 0}

        class _FakeResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self, _n: int = -1) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

        def fake_urlopen(req, timeout=30):
            del timeout
            body = json.loads(req.data.decode("utf-8"))
            captured_bodies.append(body)
            seq["n"] += 1
            if seq["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "Rate limit", {"Retry-After": "0"}, io.BytesIO(b"busy"))
            if seq["n"] == 2:
                return _FakeResp({
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "inspect_img", "arguments": '{"id":"img-1"}'},
                            }],
                        },
                    }],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 6}},
                })
            return _FakeResp({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Image verified."},
                }],
                "usage": {"prompt_tokens": 18, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 10}},
            })

        cfg = LLMConfig(default_backend="openai-compat", default_model="gpt-4o-mini")
        cli_llm = ConfiguredLLMClient(cfg)
        rt = OpenAINativeAgentRuntime(cli_llm)

        async def _async_exec(name: str, params: dict) -> dict:
            await asyncio.sleep(0)
            self.assertEqual(name, "inspect_img")
            return {
                "text": f"loaded:{params['id']}",
                "images": [{"mime_type": "image/png", "data_b64": "AAAA"}],
                "terminate": False,
            }

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            run_out = asyncio.run(rt.arun_tool_session(
                stage="agent_digest",
                system_prompt="SYS",
                initial_message="Check image",
                tool_schemas=[{"name": "inspect_img", "description": "Read img", "parameters": {"type": "object", "properties": {}}}],
                tool_executor=_async_exec,
                max_turns=3,
                deadline_seconds=30.0,
            ))
        self.assertEqual(run_out.turns, 2)
        self.assertEqual(run_out.usage["cacheRead"], 16)
        self.assertEqual(run_out.final_text, "Image verified.")
        # Turn 2 messages MUST include follow-up user message with image_url content!
        t2_msgs = captured_bodies[-1]["messages"]
        self.assertEqual(t2_msgs[-2]["role"], "tool")
        self.assertEqual(t2_msgs[-1]["role"], "user")
        self.assertEqual(t2_msgs[-1]["content"][1]["type"], "image_url")
        self.assertTrue(t2_msgs[-1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))

        # 2. Hierarchical directory tree + evenly spaced stems + index.md desc + resolve_folder_keys + search_in_folder
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            for sub in ("api", "ops"):
                d = roots["cairn"] / "projects" / "core" / sub
                d.mkdir(parents=True)
                (d / "index.md").write_text(f"---\ndescription: \"Core {sub} reference notes\"\n---\n# {sub}\n", encoding="utf-8")
                for ch in "abcdefg":
                    (d / f"{sub}-{ch}.md").write_text(
                        f"---\ntitle: \"{sub.upper()} {ch}\"\ndescription: \"Detail {sub} {ch}\"\ntags: [core, {sub}]\n---\n"
                        f"# {sub.upper()} {ch}\n\nUnique token needle_{sub}_{ch}.\n",
                        encoding="utf-8",
                    )
            vi = VaultIndex(roots)
            tree_text, groups = vi.build_folder_directory_index("cairn")
            self.assertIn("cairn:projects/core/", tree_text)
            self.assertIn("Core api reference notes", tree_text)
            self.assertIn("api-g", tree_text)  # evenly spaced picks tail stem, not only first 5!
            self.assertEqual(
                vi.resolve_folder_keys("cairn:projects/core/", groups),
                ["cairn:projects/core/api", "cairn:projects/core/ops"],
            )
            self.assertEqual(vi.resolve_folder_keys("projects/core/ops", groups), ["cairn:projects/core/ops"])
            scoped = vi.search_in_folder("needle_ops_g", folder_prefix="cairn:projects/core/ops")
            self.assertEqual(scoped[0]["ref"], "cairn:projects/core/ops/ops-g.md")
            self.assertTrue(all(h["ref"].startswith("cairn:projects/core/ops/") for h in scoped))
            api_only = vi.search_in_folder("needle_ops_g", folder_prefix="cairn:projects/core/api")
            self.assertTrue(all(h["ref"].startswith("cairn:projects/core/api/") for h in api_only))
            self.assertNotIn("cairn:projects/core/ops/ops-g.md", [h["ref"] for h in api_only])

    def test_progressive_search_rerank_answer_grounding_and_fail_soft(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            # Build 160+ docs (> SINGLE_PASS_MAX_DOCS=150) across folders to force ReAct progressive loading!
            (roots["cairn"] / "patterns/backend").mkdir(parents=True)
            (roots["cairn"] / "patterns/frontend").mkdir(parents=True)
            (roots["cairn"] / "projects/misc").mkdir(parents=True)

            # Pure-English doc inside cairn:patterns/backend with ZERO lexical overlap with the Chinese query
            (roots["cairn"] / "patterns/backend/check-then-insert-race.md").write_text(
                "---\ntitle: \"Check-Then-Insert Without Unique Constraint\"\n"
                "description: \"Race condition when checking existence before insert under concurrency\"\n"
                "tags: [concurrency, sql, database, race-condition]\n---\n\n"
                "# Check-Then-Insert Without Unique Constraint\n\n"
                "Use an atomic DB unique constraint or upsert instead of SELECT-then-INSERT under concurrent load. "
                "See [[companion-lock-note]].\n",
                encoding="utf-8",
            )
            (roots["cairn"] / "patterns/backend/companion-lock-note.md").write_text(
                "---\ntitle: \"Companion Lock Note\"\ndescription: \"Lock adjacent edges\"\ntags: [locking, concurrency]\n---\n\n"
                "# Companion Lock Note\n\nAlways lock adjacent entities inside a transaction.\n",
                encoding="utf-8",
            )
            # Deep-body doc missed if Phase 1 only checks patterns/frontend, surfaced by Phase 2 bm25_delta!
            (roots["cairn"] / "projects/misc/deep-delta-doc.md").write_text(
                "---\ntitle: \"Misc Operations Runbook\"\ndescription: \"General checklist\"\ntags: [misc]\n---\n\n"
                "# Misc Operations Runbook\n\n"
                + ("General operational background. " * 120)
                + "\n\n### Special Delta Section\n\nMagic token `XYZZY_DELTA_991` enables delta fallback.\n",
                encoding="utf-8",
            )
            for i in range(158):
                folder = "projects/misc" if i < 150 else "patterns/frontend"
                (roots["cairn"] / folder / f"filler-doc-{i:03d}.md").write_text(
                    f"---\ntitle: \"Filler Doc {i}\"\ndescription: \"Routine unrelated note {i}\"\ntags: [filler]\n---\n\n"
                    f"# Filler Doc {i}\n\nUnrelated filler text number {i}.\n",
                    encoding="utf-8",
                )

            vi = VaultIndex(roots)
            self.assertGreater(len(vi.texts), 150)
            zh_query = "高并发 先查后插 没有唯一约束 竞态条件"

            # Verify fast lexical search misses the zero-overlap English doc!
            fast = kb_search(vi, zh_query, mode="fast")
            self.assertEqual(fast["mode"], "fast")
            self.assertFalse(fast["llm_used"])
            self.assertNotIn("cairn:patterns/backend/check-then-insert-race.md", [h["ref"] for h in fast["hits"]])

            # 1. `mode="rerank"` starts UNANCHORED, backtracks folders, uses search_in_kb, filters hallucinated refs!
            rr_turns: list[str] = []

            def rerank_fn(stage: str, sys_p: str, usr_m: str) -> dict:
                rr_turns.append(usr_m)
                n = len(rr_turns)
                if n == 1:
                    self.assertIn("HIERARCHICAL FOLDER DIRECTORY INDEX", usr_m)
                    self.assertNotIn("TOP LEXICAL SEEDS", usr_m)  # ZERO BM25F anchoring in Phase 1!
                    return {"action": "list_folder", "folders": ["cairn:patterns/frontend"]}
                if n == 2:
                    # Backtrack to sibling folder!
                    return {"action": "list_folder", "folders": ["cairn:patterns/backend", "cairn:nonexistent/fake"]}
                if n == 3:
                    self.assertIn("cairn:patterns/backend/check-then-insert-race.md", usr_m)
                    return {"action": "search_in_kb", "query": "unique constraint", "folder": "cairn:patterns/backend"}
                return {
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [
                        {"ref": "cairn:patterns/backend/check-then-insert-race.md", "reason": "Direct match"},
                        {"ref": "cairn:hallucinated/does-not-exist.md", "reason": "Must be filtered out"},
                    ],
                }

            rr = kb_search(vi, zh_query, mode="rerank", llm=_CallbackNativeClient(rerank_fn))
            self.assertEqual(rr["catalog_stage"], "react_progressive")
            self.assertEqual(rr["progressive_folders_loaded"], ["cairn:patterns/frontend", "cairn:patterns/backend"])
            self.assertEqual(rr["hits"][0]["ref"], "cairn:patterns/backend/check-then-insert-race.md")
            self.assertEqual(len(rr["hits"]), 1)
            self.assertIn("cairn:patterns/backend/companion-lock-note.md", [r["ref"] for r in rr["related"]])
            self.assertEqual(rr["telemetry"]["stop_reason"], "fast_exit_no_delta")
            self.assertEqual(rr["telemetry"]["search_in_kb_calls"], 1)

            # 2. `mode="answer"` reads article, intercepts duplicate read (0 bytes re-read!), enforces grounding guard!
            ans_step = {"n": 0}

            def answer_fn(stage: str, sys_p: str, usr_m: str) -> dict:
                ans_step["n"] += 1
                if ans_step["n"] == 1:
                    return {"action": "list_folder", "folders": ["cairn:patterns/backend"]}
                if ans_step["n"] == 2:
                    return {"action": "read_article", "refs": ["cairn:patterns/backend/check-then-insert-race.md"]}
                if ans_step["n"] == 3:
                    # Attempt duplicate read — MUST be blocked locally!
                    return {"action": "read_article", "refs": ["cairn:patterns/backend/check-then-insert-race.md"]}
                self.assertIn("ALREADY READ", usr_m)
                return {
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:patterns/backend/check-then-insert-race.md", "reason": "Exact"}],
                    "answer": "并发下不要先 SELECT 再 INSERT，应使用唯一约束或原子 upsert [cairn:patterns/backend/check-then-insert-race.md]。",
                    "answer_sufficient": True,
                    "citations": ["cairn:patterns/backend/check-then-insert-race.md", "cairn:fake/unread.md"],
                }

            ans = kb_search(vi, zh_query, mode="answer", llm=_CallbackNativeClient(answer_fn))
            self.assertTrue(ans["answer_sufficient"])
            self.assertEqual(ans["citations"], ["cairn:patterns/backend/check-then-insert-race.md"])
            self.assertEqual(ans["telemetry"]["duplicate_read_blocks"], 1)
            self.assertEqual(ans["telemetry"]["stop_reason"], "fast_exit_grounded")

            # 2b. Phase 2 continuing-session BM25F delta surfaces deep-body doc missed in Phase 1!
            delta_turns: list[str] = []

            def delta_fn(stage: str, sys_p: str, usr_m: str) -> dict:
                delta_turns.append(usr_m)
                if len(delta_turns) == 1:
                    return {"action": "list_folder", "folders": ["cairn:patterns/frontend"]}
                if len(delta_turns) == 2:
                    return {"action": "finish", "has_relevant_match": False, "matches": []}
                self.assertIn("PHASE 2: ORTHOGONAL LEXICAL BM25F DELTA", usr_m)
                self.assertIn("cairn:projects/misc/deep-delta-doc.md", usr_m)
                self.assertIn("[matched sections:", usr_m)
                return {
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:projects/misc/deep-delta-doc.md", "reason": "Matched delta token"}],
                }

            dr = kb_search(vi, "XYZZY_DELTA_991", mode="rerank", llm=_CallbackNativeClient(delta_fn))
            self.assertEqual(dr["hits"][0]["ref"], "cairn:projects/misc/deep-delta-doc.md")
            self.assertEqual(dr["telemetry"]["bm25_delta_promoted"], ["cairn:projects/misc/deep-delta-doc.md"])
            self.assertEqual(dr["telemetry"]["stop_reason"], "phase2_finish")

            # 2c. Grounding Guard accepts backticked verbatim ref and rejects unread/fabricated ref!
            def make_ans_cb(answer_payload: dict):
                st = {"n": 0}

                def _cb(_stage: str, _sys_p: str, _usr_m: str) -> dict:
                    st["n"] += 1
                    if st["n"] == 1:
                        return {"action": "list_folder", "folders": ["cairn:patterns/backend"]}
                    if st["n"] == 2:
                        return {"action": "read_article", "refs": ["cairn:patterns/backend/check-then-insert-race.md"]}
                    return answer_payload

                return _cb

            bt = kb_search(
                vi,
                zh_query,
                mode="answer",
                llm=_CallbackNativeClient(make_ans_cb({
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:patterns/backend/check-then-insert-race.md", "reason": "Exact"}],
                    "answer": "使用唯一约束或原子 upsert，见 `cairn:patterns/backend/check-then-insert-race.md`。",
                    "answer_sufficient": True,
                    "citations": [],
                })),
            )
            self.assertTrue(bt["answer_sufficient"])
            self.assertEqual(bt["citations"], ["cairn:patterns/backend/check-then-insert-race.md"])

            bad = kb_search(
                vi,
                zh_query,
                mode="answer",
                llm=_CallbackNativeClient(make_ans_cb({
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:patterns/backend/check-then-insert-race.md", "reason": "Exact"}],
                    "answer": "Fabricated citing [cairn:projects/misc/unread-999.md].",
                    "answer_sufficient": True,
                    "citations": ["cairn:projects/misc/unread-999.md"],
                })),
            )
            self.assertEqual(bad["answer"], "")
            self.assertFalse(bad["answer_sufficient"])
            self.assertEqual(bad["citations"], [])

            # 2d. `.md`-omitted refs normalize cleanly across read_article, finish.matches, AND finish.citations!
            no_ext_step = {"n": 0}

            def no_ext_fn(_stage: str, _sys_p: str, _usr_m: str) -> dict:
                no_ext_step["n"] += 1
                if no_ext_step["n"] == 1:
                    return {"action": "read_article", "refs": ["cairn:patterns/backend/check-then-insert-race"]}
                return {
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:patterns/backend/check-then-insert-race", "reason": "No .md"}],
                    "answer": "使用唯一约束 [cairn:patterns/backend/check-then-insert-race]。",
                    "answer_sufficient": True,
                    "citations": ["cairn:patterns/backend/check-then-insert-race"],
                }

            ne = kb_search(vi, zh_query, mode="answer", llm=_CallbackNativeClient(no_ext_fn))
            self.assertEqual(ne["hits"][0]["ref"], "cairn:patterns/backend/check-then-insert-race.md")
            self.assertEqual(ne["citations"], ["cairn:patterns/backend/check-then-insert-race.md"])
            self.assertTrue(ne["answer_sufficient"])

            # 2e. `max_search_in_kb_calls` budget cap redirects model to list_folder/finish
            cap_turns: list[str] = []

            def cap_fn(_stage: str, _sys_p: str, usr_m: str) -> dict:
                cap_turns.append(usr_m)
                n = len(cap_turns)
                if n == 1:
                    return {"action": "search_in_kb", "query": "race"}
                if n == 2:
                    return {"action": "search_in_kb", "query": "unique"}
                if n == 3:
                    return {"action": "search_in_kb", "query": "constraint"}
                self.assertIn("search_in_kb budget reached", usr_m)
                return {"action": "finish", "has_relevant_match": False, "matches": []}

            cr = kb_search(vi, "Rust tokio async runtime", mode="rerank", llm=_CallbackNativeClient(cap_fn), budgets=SearchBudgets(max_search_in_kb_calls=2))
            self.assertEqual(cr["telemetry"]["search_in_kb_calls"], 2)
            self.assertTrue(any(a.get("detail") == "budget_cap" for a in cr["telemetry"]["actions"]))

            # 2f. Phase 2 omitting `"answer"` preserves Phase 1's valid grounded answer!
            p2_step = {"n": 0}

            def keep_p1_ans_fn(_stage: str, _sys_p: str, usr_m: str) -> dict:
                p2_step["n"] += 1
                if p2_step["n"] == 1:
                    return {"action": "read_article", "refs": ["cairn:patterns/backend/check-then-insert-race.md"]}
                if p2_step["n"] == 2:
                    return {
                        "action": "finish",
                        "has_relevant_match": True,
                        "matches": [{"ref": "cairn:patterns/backend/check-then-insert-race.md", "reason": "Exact"}],
                        "answer": "并发写入必须加唯一约束 [cairn:patterns/backend/check-then-insert-race.md]。",
                        "answer_sufficient": True,
                        "citations": ["cairn:patterns/backend/check-then-insert-race.md"],
                    }
                self.assertIn("MUST include the complete grounded answer", usr_m)
                # Phase 2 updates matches and omits `answer`
                return {
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:patterns/backend/check-then-insert-race.md", "reason": "Kept"}],
                }

            kp = kb_search(vi, "XYZZY_DELTA_991", mode="answer", llm=_CallbackNativeClient(keep_p1_ans_fn))
            self.assertTrue(kp["answer_sufficient"])
            self.assertIn("唯一约束", kp["answer"])
            self.assertEqual(kp["citations"], ["cairn:patterns/backend/check-then-insert-race.md"])

            # 3. Negative out-of-KB -> 1-turn fast exit (`fast_exit_no_match`), 0 FP!
            neg_calls = {"n": 0}

            def neg_fn(_stage: str, _sys_p: str, _usr_m: str) -> dict:
                neg_calls["n"] += 1
                return {"action": "finish", "has_relevant_match": False, "matches": []}

            neg = kb_search(vi, "Rust tokio async runtime", mode="answer", llm=_CallbackNativeClient(neg_fn))
            self.assertEqual(neg_calls["n"], 1)
            self.assertEqual(neg["confidence"], "none")
            self.assertFalse(neg["has_relevant_match"])
            self.assertEqual(neg["answer"], "")
            self.assertEqual(neg["hits"], [])
            self.assertEqual(neg["telemetry"]["stop_reason"], "fast_exit_no_match")

            # 4. Fail-soft: broken LLM falls back cleanly to `fast` results with `llm_fallback=True`
            def boom_fn(_stage: str, _sys_p: str, _usr_m: str) -> dict:
                raise RuntimeError("llm-down")

            fb = kb_search(vi, "XYZZY_DELTA_991", mode="answer", llm=_CallbackNativeClient(boom_fn))
            self.assertTrue(fb["llm_fallback"])
            self.assertFalse(fb["llm_used"])
            self.assertEqual(fb["catalog_stage"], "lexical_only")
            self.assertEqual(fb["telemetry"]["stop_reason"], "error_fallback")

            # 5. CLI `search --mode fast`, `--max-steps`, `--deadline` (fail-soft on missing backend)
            state_dir = root / "state"
            buf_f = io.StringIO()
            with contextlib.redirect_stdout(buf_f):
                self.assertEqual(cli_main(["--state-dir", str(state_dir), "search", "Filler Doc 1", "--mode", "fast", "--vault-dir", str(root)]), 0)
            self.assertEqual(json.loads(buf_f.getvalue())["mode"], "fast")

            buf_r = io.StringIO()
            with contextlib.redirect_stdout(buf_r):
                self.assertEqual(
                    cli_main([
                        "--state-dir", str(state_dir), "search", "Filler Doc 1",
                        "--mode", "rerank", "--backend", "claude-cli",
                        "--max-steps", "4", "--deadline", "60",
                        "--vault-dir", str(root),
                    ]),
                    0,
                )
            r_json = json.loads(buf_r.getvalue())
            self.assertIn("hits", r_json)

    def test_list_folder_pagination_nested_mixed_fair_share_and_rbac(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            cairn = roots["cairn"]

            def write_doc(rel: str, title: str, desc: str, tags: str, body: str) -> None:
                fp = cairn / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(
                    f'---\ntitle: "{title}"\ndescription: "{desc}"\ntags: [{tags}]\n---\n\n{body}\n',
                    encoding="utf-8",
                )

            # cairn:projects/search — 70 docs (pages: 1–30, 31–60, 61–70)
            long_desc = "Long architectural summary " + ("detail " * 60)
            for i in range(70):
                if i == 0:
                    write_doc(
                        f"projects/search/doc-{i:03d}.md",
                        "Search Long Desc Doc",
                        long_desc.strip(),
                        "search, architecture",
                        "# Search Long Desc Doc\n\n" + ("Paragraph content line. " * 100),
                    )
                elif i == 45:
                    write_doc(
                        f"projects/search/doc-{i:03d}.md",
                        "Page Two Target",
                        "Hidden page-2 design decision for sharded ingestion",
                        "search, page2",
                        "# Page Two Target\n\nUnique marker `PAGE2_TARGET_45` lives on the second page.",
                    )
                else:
                    write_doc(
                        f"projects/search/doc-{i:03d}.md",
                        f"Search Doc {i:03d}",
                        f"Routine search note {i:03d}",
                        "search",
                        f"# Search Doc {i:03d}\n\nShort body {i:03d}.",
                    )

            # cairn:projects/core/{bff(20), sync(15), cicd(5)} -> 40 docs (> 30 -> S6)
            for sub, count in (("bff", 20), ("sync", 15), ("cicd", 5)):
                for i in range(count):
                    write_doc(
                        f"projects/core/{sub}/{sub}-{i:02d}.md",
                        f"Core {sub} {i:02d}",
                        f"Core {sub} doc {i:02d}",
                        f"core, {sub}",
                        f"# Core {sub} {i:02d}\n\nBody {sub} {i:02d}.",
                    )

            # Multi-level nested: cairn:projects/deep/{backend/api(20), backend/worker(15), frontend/web(10)} -> 45 docs
            for sub, count in (("backend/api", 20), ("backend/worker", 15), ("frontend/web", 10)):
                for i in range(count):
                    slug = sub.replace("/", "-")
                    write_doc(
                        f"projects/deep/{sub}/{slug}-{i:02d}.md",
                        f"Deep {sub} {i:02d}",
                        f"Nested doc {sub} {i:02d}",
                        f"deep, {slug}",
                        f"# Deep {sub} {i:02d}\n\nNested body {i:02d}.",
                    )

            # Small parent: cairn:patterns/{caching(5), retry(4)} -> 9 docs (<= 30 -> S7)
            for sub, count in (("caching", 5), ("retry", 4)):
                for i in range(count):
                    write_doc(
                        f"patterns/{sub}/{sub}-{i:02d}.md",
                        f"Pattern {sub} {i:02d}",
                        f"Reusable {sub} pattern {i:02d}",
                        f"pattern, {sub}",
                        f"# Pattern {sub} {i:02d}\n\nPattern body {i:02d}.",
                    )

            # Small leaf: cairn:gotchas (12 docs -> S1)
            for i in range(12):
                write_doc(
                    f"gotchas/gotcha-{i:02d}.md",
                    f"Gotcha {i:02d}",
                    f"Gotcha note {i:02d}",
                    "gotcha",
                    f"# Gotcha {i:02d}\n\nWatch out for case {i:02d}.",
                )

            # Mixed folder: cairn:services (6 direct + auth(14) + billing(9) -> S8)
            for i in range(6):
                write_doc(
                    f"services/svc-{i:02d}.md",
                    f"Service Overview {i:02d}",
                    f"Direct service doc {i:02d}",
                    "service",
                    f"# Service Overview {i:02d}\n\nDirect token MIXED_NEEDLE_DIRECT_{i}.",
                )
            for sub, count in (("auth", 14), ("billing", 9)):
                for i in range(count):
                    write_doc(
                        f"services/{sub}/{sub}-{i:02d}.md",
                        f"Service {sub} {i:02d}",
                        f"Subdir {sub} doc {i:02d}",
                        f"service, {sub}",
                        f"# Service {sub} {i:02d}\n\nSubdir token MIXED_NEEDLE_{sub.upper()}_{i}.",
                    )

            # RBAC-blocked folder -> S14
            for i in range(3):
                write_doc(
                    f"projects/secret/sec-{i}.md",
                    f"Secret {i}",
                    f"Restricted doc {i}",
                    "secret",
                    f"# Secret {i}\n\nTop secret.",
                )

            pol = AccessPolicy(
                can_read_folder=lambda ns, f: not (ns == "cairn" and f.startswith("projects/secret")),
                can_write_folder=lambda ns, f: True,
            )
            vi = VaultIndex(roots, access_policy=pol)
            self.assertGreater(len(vi.texts), 150)
            _, groups = vi.build_folder_directory_index("cairn")
            self.assertNotIn("cairn:projects/secret", groups)

            # P5 fix: resolve_folder_keys and search_in_folder cover both direct docs and descendants of mixed folders
            self.assertEqual(
                vi.resolve_folder_keys("cairn:services", groups),
                ["cairn:services", "cairn:services/auth", "cairn:services/billing"],
            )
            mixed_hits = vi.search_in_folder("MIXED_NEEDLE_AUTH_3", folder_prefix="cairn:services")
            self.assertEqual(mixed_hits[0]["ref"], "cairn:services/auth/auth-03.md")
            mixed_direct_hits = vi.search_in_folder("MIXED_NEEDLE_DIRECT_2", folder_prefix="cairn:services")
            self.assertEqual(mixed_direct_hits[0]["ref"], "cairn:services/svc-02.md")

            budgets = SearchBudgets(list_page_size=30, max_list_chars_per_turn=12_000, max_total_list_docs=300)
            state = ListFolderState()
            seen_refs: set[str] = set()

            # S1: Small leaf + size hints
            obs_s1, d_s1, _ = _format_list_folder_result(vi, ["cairn:gotchas"], groups, state, seen_refs, budgets)
            self.assertEqual(d_s1, 12)
            self.assertIn("[cairn:gotchas] docs 1–12 of 12 · end of folder", obs_s1)
            self.assertIn("chars]", obs_s1)

            # S2 + S13: Large leaf page 1 + accurate description truncation marker (>360 chars preserved)
            obs_s2, d_s2, _ = _format_list_folder_result(vi, ["cairn:projects/search"], groups, state, seen_refs, budgets)
            self.assertEqual(d_s2, 30)
            self.assertIn("[cairn:projects/search] docs 1–30 of 70 · next_offset=30", obs_s2)
            self.assertIn('Request {"key":"cairn:projects/search","offset":30}', obs_s2)
            full_s0 = vi.summaries["cairn:projects/search/doc-000.md"]
            expected_extra = len(full_s0) - 320
            self.assertGreater(expected_extra, 100)
            self.assertIn(f"…(+{expected_extra} chars)", obs_s2)
            self.assertIn("[~2.", obs_s2)  # large body rendered in K chars

            # S3: Page 2 via dict syntax
            obs_s3, d_s3, _ = _format_list_folder_result(
                vi, [{"key": "cairn:projects/search", "offset": 30}], groups, state, seen_refs, budgets
            )
            self.assertEqual(d_s3, 30)
            self.assertIn("[cairn:projects/search] docs 31–60 of 70 · next_offset=60", obs_s3)
            self.assertIn("cairn:projects/search/doc-045.md", obs_s3)

            # S4: Last page
            obs_s4, d_s4, _ = _format_list_folder_result(
                vi, [{"key": "cairn:projects/search", "offset": 60}], groups, state, seen_refs, budgets
            )
            self.assertEqual(d_s4, 10)
            self.assertIn("[cairn:projects/search] docs 61–70 of 70 · end of folder", obs_s4)
            self.assertNotIn("next_offset=", obs_s4)

            # S5: Out-of-bounds offset
            obs_s5, d_s5, _ = _format_list_folder_result(
                vi, [{"key": "cairn:projects/search", "offset": 70}], groups, state, seen_refs, budgets
            )
            self.assertEqual(d_s5, 0)
            self.assertIn("offset 70 ≥ total 70 · nothing more. Folder fully listed.", obs_s5)

            # S10: Repeat request returns full page normally (dedupes listed_order, counts emitted docs)
            emitted_before = state.total_docs_emitted
            listed_before = list(state.listed_order)
            obs_s10, d_s10, _ = _format_list_folder_result(
                vi, [{"key": "cairn:projects/search", "offset": 0}], groups, state, seen_refs, budgets
            )
            self.assertEqual(d_s10, 30)
            self.assertIn("[cairn:projects/search] docs 1–30 of 70 · next_offset=30", obs_s10)
            self.assertIn("cairn:projects/search/doc-000.md", obs_s10)
            self.assertEqual(state.listed_order, listed_before)
            self.assertEqual(state.total_docs_emitted, emitted_before + 30)

            # S6: Large parent prefix + multi-level nested parent prefix
            obs_s6, d_s6, _ = _format_list_folder_result(vi, ["cairn:projects/core"], groups, state, seen_refs, budgets)
            self.assertGreater(d_s6, 0)
            self.assertIn("[cairn:projects/core/] 40 docs in 3 subfolders", obs_s6)
            self.assertIn("cairn:projects/core/bff (20 docs)", obs_s6)
            self.assertNotIn("cairn:projects/core/bff/bff-00.md", obs_s6)

            obs_s6_deep, d_s6_deep, _ = _format_list_folder_result(
                vi, ["cairn:projects/deep"], groups, state, seen_refs, budgets
            )
            self.assertGreater(d_s6_deep, 0)
            self.assertIn("[cairn:projects/deep/] 45 docs in 2 subfolders", obs_s6_deep)
            self.assertIn("cairn:projects/deep/backend/ (35 docs in 2 subfolders)", obs_s6_deep)
            self.assertIn("cairn:projects/deep/frontend/web (10 docs)", obs_s6_deep)  # single-child collapsed

            # S7: Small parent prefix auto-expands leaves
            obs_s7, d_s7, _ = _format_list_folder_result(vi, ["cairn:patterns"], groups, state, seen_refs, budgets)
            self.assertEqual(d_s7, 9)
            self.assertIn("[cairn:patterns/caching] docs 1–5 of 5 · end of folder", obs_s7)
            self.assertIn("[cairn:patterns/retry] docs 1–4 of 4 · end of folder", obs_s7)

            # S8: Mixed folder shows direct docs + subfolder summaries, and offset>0 paginates direct docs
            obs_s8, d_s8, _ = _format_list_folder_result(vi, ["cairn:services"], groups, state, seen_refs, budgets)
            self.assertEqual(d_s8, 7)  # 6 direct docs + 1 nav_progress
            self.assertIn("[cairn:services] direct docs 1–6 of 6 · end of direct docs", obs_s8)
            self.assertIn("Subfolders of cairn:services:", obs_s8)
            self.assertIn("cairn:services/auth (14 docs)", obs_s8)
            self.assertIn("cairn:services/billing (9 docs)", obs_s8)
            obs_s8_p2, d_s8_p2, _ = _format_list_folder_result(
                vi, [{"key": "cairn:services", "offset": 3}], groups, state, seen_refs, budgets
            )
            self.assertEqual(d_s8_p2, 3)
            self.assertIn("[cairn:services] direct docs 4–6 of 6 · end of direct docs", obs_s8_p2)
            self.assertNotIn("Subfolders of cairn:services:", obs_s8_p2)

            # S9: Fair-share round-robin split across 3 folders + tight budget leaves unshown cursor unchanged (P2 fix)
            st_fair = ListFolderState()
            obs_fair, d_fair, _ = _format_list_folder_result(
                vi,
                ["cairn:projects/search", "cairn:projects/core/bff", "cairn:projects/deep/backend/api"],
                groups,
                st_fair,
                set(),
                SearchBudgets(list_page_size=30, max_list_docs_per_turn=45, max_list_chars_per_turn=20_000, max_total_list_docs=300),
            )
            self.assertEqual(d_fair, 45)
            self.assertIn("[cairn:projects/search] docs 1–15 of 70 · next_offset=15", obs_fair)
            self.assertIn("[cairn:projects/core/bff] docs 1–15 of 20 · next_offset=15", obs_fair)
            self.assertIn("[cairn:projects/deep/backend/api] docs 1–15 of 20 · next_offset=15", obs_fair)
            self.assertIn("Per-turn budget shared across 3 folders", obs_fair)

            st_tight = ListFolderState()
            obs_tight, d_tight, _ = _format_list_folder_result(
                vi,
                ["cairn:projects/search", "cairn:projects/core/bff", "cairn:gotchas"],
                groups,
                st_tight,
                set(),
                SearchBudgets(list_page_size=30, max_list_docs_per_turn=65, max_list_chars_per_turn=300, max_total_list_docs=300),
            )
            self.assertEqual(d_tight, 1)
            self.assertIn("[cairn:gotchas] not shown this turn (turn budget exhausted). Cursor unchanged; re-request it.", obs_tight)
            self.assertNotIn("cairn:gotchas", st_tight.listed_order)
            self.assertNotIn("cairn:gotchas", st_tight.cursors)

            # S11: Unknown key returns closest visible folders
            obs_s11, d_s11, _ = _format_list_folder_result(vi, ["cairn:project/search"], groups, state, seen_refs, budgets)
            self.assertEqual(d_s11, 0)
            self.assertIn('Unknown folder key "cairn:project/search". Closest:', obs_s11)
            self.assertIn("cairn:projects/search", obs_s11)

            # S14: RBAC-hidden folder looks identical to unknown and never leaks in Closest
            obs_s14, d_s14, _ = _format_list_folder_result(vi, ["cairn:projects/secret"], groups, state, seen_refs, budgets)
            self.assertEqual(d_s14, 0)
            self.assertIn('Unknown folder key "cairn:projects/secret".', obs_s14)
            self.assertNotIn("projects/secret", obs_s14.split("Closest:")[1] if "Closest:" in obs_s14 else "")

            # S12: Session total doc cap
            st_cap = ListFolderState(total_docs_emitted=300)
            obs_s12, d_s12, det_s12 = _format_list_folder_result(vi, ["cairn:gotchas"], groups, st_cap, set(), budgets)
            self.assertEqual(d_s12, 0)
            self.assertEqual(det_s12, "session_doc_cap")
            self.assertIn("Session listing budget reached (300 docs listed).", obs_s12)

            # End-to-end ReAct pagination: kb_search(rerank) finds doc on page 2 (offset=30)
            p2_turns: list[str] = []

            def rerank_p2_cb(_stage: str, _sys_p: str, usr_m: str) -> dict:
                p2_turns.append(usr_m)
                if len(p2_turns) == 1:
                    return {"action": "list_folder", "folders": ["cairn:projects/search"]}
                if len(p2_turns) == 2:
                    self.assertIn("next_offset=30", usr_m)
                    self.assertNotIn("doc-045.md", usr_m)
                    return {"action": "list_folder", "folders": [{"key": "cairn:projects/search", "offset": 30}]}
                self.assertIn("cairn:projects/search/doc-045.md", usr_m)
                return {
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:projects/search/doc-045.md", "reason": "Found on page 2"}],
                }

            rr_p2 = kb_search(
                vi,
                "分片摄入第二页决策",
                mode="rerank",
                namespace="cairn",
                llm=_CallbackNativeClient(rerank_p2_cb),
                budgets=budgets,
            )
            self.assertEqual(rr_p2["hits"][0]["ref"], "cairn:projects/search/doc-045.md")
            self.assertEqual(rr_p2["telemetry"]["list_docs_emitted"], 60)

    def test_kb_store_protocol_local_sha_and_inmemory_revision_backends(self):
        # 1. LocalMarkdownKBStore satisfies KBStore and enforces SHA-256 / path / RBAC / symlink guards
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            local_store = LocalMarkdownKBStore(roots)
            self.assertIsInstance(local_store, KBStore)

            svc_ref = "cairn:projects/demo/service.md"
            doc = local_store.read_document(svc_ref)
            self.assertIsNotNone(doc)
            assert doc is not None
            self.assertTrue(doc.version_token.startswith("sha256:"))

            # Version mismatch, create-exists, target-missing, permission-denied, symlink-target
            self.assertEqual(
                local_store.check_write(KBWriteRequest(svc_ref, "x", created=False, expected_version="sha256:bad")),
                "version-mismatch",
            )
            self.assertEqual(
                local_store.check_write(KBWriteRequest(svc_ref, "x", created=True)),
                "target-already-exists",
            )
            self.assertEqual(
                local_store.check_write(KBWriteRequest("cairn:projects/demo/missing.md", "x", created=False)),
                "target-missing",
            )
            deny_pol = AccessPolicy(can_read_folder=lambda _ns, _f: True, can_write_folder=lambda _ns, _f: False)
            self.assertEqual(
                local_store.check_write(
                    KBWriteRequest(svc_ref, "x", created=False, expected_version=doc.version_token),
                    access_policy=deny_pol,
                ),
                "permission-denied",
            )
            sym_path = roots["cairn"] / "projects/demo/link.md"
            sym_path.symlink_to(roots["cairn"] / "projects/demo/service.md")
            self.assertEqual(
                local_store.check_write(KBWriteRequest("cairn:projects/demo/link.md", "x", created=True)),
                "symlink-target",
            )
            with self.assertRaises(KBConflictError) as ctx:
                local_store.write_document(KBWriteRequest(svc_ref, "x", created=False, expected_version="sha256:bad"))
            self.assertEqual(ctx.exception.code, "version-mismatch")

            # Valid update bumps SHA-256 token
            wres = local_store.write_document(
                KBWriteRequest(svc_ref, doc.content + "\nUpdated line.\n", created=False, expected_version=doc.version_token)
            )
            self.assertTrue(wres.version_token.startswith("sha256:"))
            self.assertNotEqual(wres.version_token, doc.version_token)

        # 2. InMemoryKBStore(version_mode="revision") works completely without filesystem
        mem_store = InMemoryKBStore(
            ("cairn", "personal"),
            version_mode="revision",
            folder_descriptions={"cairn:projects/alpha": "Alpha service reference docs"},
        )
        self.assertIsInstance(mem_store, KBStore)
        d_alpha = mem_store.put(
            "cairn:projects/alpha/service.md",
            '---\ntitle: "Alpha Service"\ndescription: "Core alpha pipeline"\ntags: [alpha]\n---\n\n'
            "# Alpha Service\n\n## Behavior\n\nOld behavior line.\n\nSee [[alpha-ops]].\n",
        )
        mem_store.put(
            "cairn:projects/alpha/alpha-ops.md",
            '---\ntitle: "Alpha Ops"\ndescription: "Alpha runbook"\ntags: [alpha, ops]\n---\n\n'
            "# Alpha Ops\n\nRestart worker safely.\n",
        )
        mem_store.put(
            "cairn:projects/secret/hidden.md",
            '---\ntitle: "Hidden"\ndescription: "Restricted"\ntags: [secret]\n---\n\n# Hidden\n\nSecret note.\n',
        )
        mem_store.put(
            "personal:notes/scratch.md",
            '---\ntitle: "Scratch"\ndescription: "Private note"\ntags: [private]\n---\n\n# Scratch\n\nPersonal memo.\n',
        )
        self.assertEqual(d_alpha.version_token, "rev:1")

        pol = AccessPolicy(
            can_read_folder=lambda ns, f: not (ns == "cairn" and f.startswith("projects/secret")),
            can_write_folder=lambda ns, f: not (ns == "cairn" and f.startswith("projects/secret")),
        )
        vi = VaultIndex(mem_store, access_policy=pol)
        self.assertIn("cairn:projects/alpha/service.md", vi.texts)
        self.assertNotIn("cairn:projects/secret/hidden.md", vi.texts)
        self.assertEqual(vi.version_of("cairn:projects/alpha/service.md"), "rev:1")
        self.assertEqual(vi.location_of("cairn:projects/alpha/service.md"), "cairn:projects/alpha/service.md")
        tree_txt, groups = vi.build_folder_directory_index("cairn")
        self.assertIn("Alpha service reference docs", tree_txt)
        self.assertNotIn("projects/secret", groups)

        # Fast search + wikilink related[] work without disk paths
        fast = kb_search(vi, "Core pipeline behavior", mode="fast", namespace="cairn")
        self.assertEqual(fast["hits"][0]["ref"], "cairn:projects/alpha/service.md")
        self.assertEqual(fast["hits"][0]["path"], "cairn:projects/alpha/service.md")
        self.assertIn("cairn:projects/alpha/alpha-ops.md", [r["ref"] for r in fast["related"]])

        # Rerank works against in-memory revision store
        rr = kb_search(
            vi,
            "Alpha pipeline",
            mode="rerank",
            namespace="cairn",
            llm=_CallbackNativeClient(lambda _s, _sys, _u: {
                "action": "finish",
                "has_relevant_match": True,
                "matches": [{"ref": "cairn:projects/alpha/service.md", "reason": "Direct"}],
            }),
        )
        self.assertEqual(rr["hits"][0]["ref"], "cairn:projects/alpha/service.md")

        # End-to-end digest_snapshot against InMemoryKBStore (update rev:1 -> rev:2 + create rev:1)
        snap = snapshot_from_manual_dict({
            "session": "manual:mem-test-1",
            "cwd": "/virtual/alpha",
            "turns": [{"user": "Alpha now uses New behavior line.", "assistant": "Also document Alpha Cache Note."}],
        })
        cfg = DigestConfig(write_scope=("cairn", "personal"), create_scope=("cairn", "personal"), update_kb_index=False)
        agent_turn = {"n": 0}

        def digest_mem_cb(stage: str, _sys: str, usr_m: str) -> dict:
            if stage == "extract":
                raise AssertionError("extract stage must not be called")
            if stage == "agent_digest":
                agent_turn["n"] += 1
                if agent_turn["n"] == 1:
                    return {
                        "actions": [
                            {"action": "list_folder", "folders": ["cairn:projects/alpha"]},
                            {"action": "read_article", "refs": ["cairn:projects/alpha/service.md"]},
                        ]
                    }
                if agent_turn["n"] == 2:
                    return {
                        "actions": [
                            {
                                "action": "stage_kb_edit",
                                "ref": "cairn:projects/alpha/service.md",
                                "edits": [{"old_text": "Old behavior line.", "new_text": "New behavior line."}],
                            },
                            {
                                "action": "stage_kb_create",
                                "namespace": "cairn",
                                "target_dir": "projects/alpha",
                                "slug": "alpha-cache-note",
                                "title": "Alpha Cache Note",
                                "description": "Alpha in-memory manifest caching behavior",
                                "tags": ["alpha", "cache"],
                                "body": (
                                    "## Key Points\n\n"
                                    "- Alpha caches manifests in memory for 60s before refreshing from storage.\n"
                                    "- Cache entries are invalidated when a manifest write updates the document revision."
                                ),
                            },
                        ]
                    }
                if "HOLD (anti-over-creation check)" in usr_m:
                    return {
                        "action": "stage_kb_create",
                        "namespace": "cairn",
                        "target_dir": "projects/alpha",
                        "slug": "alpha-cache-note",
                        "title": "Alpha Cache Note",
                        "description": "Alpha in-memory manifest caching behavior",
                        "tags": ["alpha", "cache"],
                        "confirm_new": True,
                        "body": (
                            "## Key Points\n\n"
                            "- Alpha caches manifests in memory for 60s before refreshing from storage.\n"
                            "- Cache entries are invalidated when a manifest write updates the document revision."
                        ),
                    }
                return {"action": "finish", "summary": "updated service and created cache note"}
            if stage == "critic":
                payload = json.loads(usr_m)
                return {
                    "verdicts": [
                        {"path": ch["path"], "action": "keep", "reason": "ok"}
                        for ch in payload["cairn_changes"]
                    ]
                }
            return {}

        rep = digest_snapshot(
            snap=snap,
            cfg=cfg,
            kb_store=mem_store,
            llm=_CallbackNativeClient(digest_mem_cb),
            origin="manual",
            access_policy=pol,
        )
        self.assertEqual(rep.status, "applied")
        self.assertIn("cairn:projects/alpha/service.md", rep.written_refs)
        self.assertIn("cairn:projects/alpha/alpha-cache-note.md", rep.written_refs)
        updated_doc = mem_store.read_document("cairn:projects/alpha/service.md")
        created_doc = mem_store.read_document("cairn:projects/alpha/alpha-cache-note.md")
        assert updated_doc is not None and created_doc is not None
        self.assertEqual(updated_doc.version_token, "rev:2")
        self.assertIn("New behavior line.", updated_doc.content)
        self.assertEqual(created_doc.version_token, "rev:1")

        # Stale expected_version rev:1 MUST conflict
        with self.assertRaises(KBConflictError) as ctx2:
            mem_store.write_document(
                KBWriteRequest("cairn:projects/alpha/service.md", "stale", created=False, expected_version="rev:1")
            )
        self.assertEqual(ctx2.exception.code, "version-mismatch")

    def test_unified_tool_protocol_strict_validation_repair_retry_and_multi_action(self):
        # 1. Unit tests on ToolRegistry.parse_turn
        self.assertFalse(SEARCH_TOOL_REGISTRY.parse_turn({"folders": ["a"]}).ok)  # missing action
        self.assertFalse(SEARCH_TOOL_REGISTRY.parse_turn({"action": "grep", "query": "x"}).ok)  # unknown action
        self.assertFalse(SEARCH_TOOL_REGISTRY.parse_turn({"action": "list_folder", "folder": "a"}).ok)  # typoed key
        self.assertFalse(SEARCH_TOOL_REGISTRY.parse_turn({"action": "list_folder", "folders": ["a"], "offset": True}).ok)  # bool != int
        self.assertFalse(SEARCH_TOOL_REGISTRY.parse_turn({"action": "list_folder", "folders": ["a"], "actions": []}).ok)  # both
        self.assertFalse(SEARCH_TOOL_REGISTRY.parse_turn({"actions": []}).ok)  # empty batch
        ok_meta = SEARCH_TOOL_REGISTRY.parse_turn({"thought": "browse first", "action": "list_folder", "folders": ["cairn:a"]})
        self.assertTrue(ok_meta.ok)
        self.assertEqual(ok_meta.calls[0].action, "list_folder")
        capped = SEARCH_TOOL_REGISTRY.parse_turn(
            {"actions": [{"action": "list_folder", "folders": [f"f{i}"]} for i in range(5)]},
            max_actions=3,
        )
        self.assertTrue(capped.ok)
        self.assertEqual(len(capped.calls), 3)
        self.assertEqual(capped.truncated_actions, 2)
        self.assertEqual(SEARCH_PHASE2_TOOL_REGISTRY.names, ("read_article", "finish"))
        self.assertFalse(SEARCH_PHASE2_TOOL_REGISTRY.parse_turn({"action": "list_folder", "folders": ["a"]}).ok)
        self.assertEqual(len(AGENT_DIGEST_TOOL_REGISTRY.render_json_schemas()), 7)

        # 2. Integration tests against a >150 doc vault forcing progressive ReAct mode
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            (roots["cairn"] / "patterns/backend").mkdir(parents=True)
            (roots["cairn"] / "projects/misc").mkdir(parents=True)
            (roots["cairn"] / "patterns/backend/check-then-insert-race.md").write_text(
                '---\ntitle: "Check-Then-Insert Race"\ndescription: "Use atomic unique constraint"\ntags: [sql, race]\n---\n\n'
                "# Check-Then-Insert Race\n\nUse an atomic unique constraint or upsert.\n",
                encoding="utf-8",
            )
            (roots["cairn"] / "projects/misc/deep-delta.md").write_text(
                '---\ntitle: "Deep Delta"\ndescription: "General note"\ntags: [misc]\n---\n\n'
                "# Deep Delta\n\n" + ("Filler. " * 200) + "\n\n### Special\n\nToken `XYZZY_PROTO_77`.\n",
                encoding="utf-8",
            )
            for i in range(155):
                (roots["cairn"] / "projects/misc" / f"f-{i:03d}.md").write_text(
                    f'---\ntitle: "F {i}"\ndescription: "Note {i}"\ntags: [filler]\n---\n\n# F {i}\n\nFiller {i}.\n',
                    encoding="utf-8",
                )
            vi = VaultIndex(roots)

            # 2a. Phase 1: typoed `folder` triggers 1 repair retry -> repaired to multi-action batch!
            rr_msgs: list[str] = []

            def repair_and_batch_cb(_stage: str, _sys: str, usr_m: str) -> dict:
                rr_msgs.append(usr_m)
                if len(rr_msgs) == 1:
                    return {"action": "list_folder", "folder": "cairn:patterns/backend"}  # invalid: typo
                if len(rr_msgs) == 2:
                    self.assertIn("SCHEMA VALIDATION ERROR", usr_m)
                    self.assertIn("unknown field", usr_m)
                    return {
                        "actions": [
                            {"action": "list_folder", "folders": ["cairn:patterns/backend"]},
                            {"action": "search_in_kb", "query": "unique constraint", "folder": "cairn:patterns/backend"},
                        ]
                    }
                self.assertIn("TOOL OBSERVATION (list_folder)", usr_m)
                self.assertIn("TOOL OBSERVATION (search_in_kb", usr_m)
                return {
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:patterns/backend/check-then-insert-race.md", "reason": "Repaired batch hit"}],
                }

            rr = kb_search(vi, "高并发 唯一约束 竞态", mode="rerank", llm=_CallbackNativeClient(repair_and_batch_cb))
            self.assertEqual(rr["telemetry"]["schema_repairs"], 1)
            self.assertEqual(rr["telemetry"]["phase1_steps"], 3)
            self.assertEqual(rr["telemetry"]["search_in_kb_calls"], 1)
            self.assertEqual(rr["hits"][0]["ref"], "cairn:patterns/backend/check-then-insert-race.md")

            # 2b. Phase 2: `list_folder` is rejected by SEARCH_PHASE2_TOOL_REGISTRY and repaired to `finish`
            p2_msgs: list[str] = []

            def p2_repair_cb(_stage: str, _sys: str, usr_m: str) -> dict:
                p2_msgs.append(usr_m)
                if len(p2_msgs) == 1:
                    return {"action": "finish", "has_relevant_match": False, "matches": []}
                if len(p2_msgs) == 2:
                    self.assertIn("PHASE 2: ORTHOGONAL LEXICAL BM25F DELTA", usr_m)
                    return {"action": "list_folder", "folders": ["cairn:projects/misc"]}  # disallowed in Phase 2
                self.assertIn("SCHEMA VALIDATION ERROR", usr_m)
                return {
                    "action": "finish",
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:projects/misc/deep-delta.md", "reason": "Phase 2 delta"}],
                }

            p2r = kb_search(vi, "XYZZY_PROTO_77", mode="rerank", llm=_CallbackNativeClient(p2_repair_cb))
            self.assertEqual(p2r["telemetry"]["schema_repairs"], 1)
            self.assertEqual(p2r["hits"][0]["ref"], "cairn:projects/misc/deep-delta.md")

    def test_unified_async_tool_session_and_akb_search(self):
        # 1. Async arun_agent_tool_session with async runtime & async tool handler
        class _AsyncNativeRT:
            name = "async-mock"
            native_tools = True

            def is_available(self) -> bool:
                return True

            async def arun_tool_session(self, *, stage, system_prompt, initial_message, tool_schemas, tool_executor, max_turns=12, deadline_seconds=600.0):
                del stage, system_prompt, initial_message, tool_schemas, max_turns, deadline_seconds
                o1 = await tool_executor("read_att", {"id": "att-1"})
                assert not o1["terminate"]
                assert o1["text"] == "attachment:att-1"
                o2 = await tool_executor("done", {"ok": True})
                assert o2["terminate"]
                return AgentRuntimeRun(runtime=self.name, turns=2, tool_calls=2, usage={"input": 5, "output": 2, "cacheRead": 0, "cacheWrite": 0}, stop_reason="finish")

            def run_tool_session(self, **_kw):
                raise AssertionError("sync path should not be used")

        areg = ToolRegistry([
            ToolSpec("read_att", "Read attachment", (FieldSpec("id", (str,), required=True, non_empty=True),)),
            ToolSpec("done", "Finish", (FieldSpec("ok", (bool,), required=True),)),
        ])

        async def _ahandler(call: ToolCall, _step: int) -> ToolExecutionResult:
            await asyncio.sleep(0)
            if call.action == "done":
                return ToolExecutionResult("", is_finish=True, finish_payload=call.raw, detail="done")
            return ToolExecutionResult(f"attachment:{call.args['id']}", progress_delta=1, detail=call.args["id"])

        usage: dict[str, int] = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        res_async = asyncio.run(arun_agent_tool_session(
            llm=CallableLLMClient(lambda _s, _sys, _u: {}),
            stage="agent_digest",
            runtime=_AsyncNativeRT(),
            registry=areg,
            system_prompt="sys",
            initial_message="start",
            handler=_ahandler,
            budgets=ToolLoopBudgets(max_steps=4),
            usage_acc=usage,
        ))
        self.assertTrue(res_async.finished)
        self.assertEqual(res_async.steps, 2)
        self.assertEqual(usage["input"], 5)

        # 2. Async akb_search fast-exit + Phase 1->2 transition
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            (roots["cairn"] / "projects/misc").mkdir(parents=True)
            (roots["cairn"] / "projects/misc/async-delta.md").write_text(
                '---\ntitle: "Async Delta"\ndescription: "Note"\ntags: [async]\n---\n\n# Async Delta\n\nMarker `ASYNC_TOK_88`.\n',
                encoding="utf-8",
            )
            vi = VaultIndex(roots)

            class _AsyncSearchRT:
                name = "async-search"
                native_tools = True

                def is_available(self) -> bool:
                    return True

                async def arun_tool_session(self, *, stage, system_prompt, initial_message, tool_schemas, tool_executor, max_turns=12, deadline_seconds=600.0):
                    del stage, system_prompt, initial_message, tool_schemas, max_turns, deadline_seconds
                    o1 = await tool_executor("finish", {"has_relevant_match": False, "matches": []})
                    if not o1["terminate"]:
                        assert "PHASE 2: ORTHOGONAL LEXICAL BM25F DELTA" in o1["text"]
                        o2 = await tool_executor("finish", {
                            "has_relevant_match": True,
                            "matches": [{"ref": "cairn:projects/misc/async-delta.md", "reason": "delta"}],
                        })
                        assert o2["terminate"]
                        return AgentRuntimeRun(runtime=self.name, turns=2, tool_calls=2, stop_reason="finish")
                    return AgentRuntimeRun(runtime=self.name, turns=1, tool_calls=1, stop_reason="finish")

            ares = asyncio.run(akb_search(vi, "ASYNC_TOK_88", mode="rerank", llm=CallableLLMClient(lambda _s, _sys, _u: {}), runtime=_AsyncSearchRT()))
            self.assertEqual(ares["telemetry"]["runtime"], "async-search")
            self.assertEqual(ares["hits"][0]["ref"], "cairn:projects/misc/async-delta.md")

    def test_constrained_agentic_digest_guards_anti_overcreation_extra_tools_and_critic(self):
        mem = InMemoryKBStore(("cairn", "personal"), version_mode="revision")
        mem.put(
            "cairn:projects/alpha/service.md",
            '---\ntitle: "Alpha Service"\ndescription: "Alpha core"\ntags: [alpha]\nupdated: 2026-12-01\n---\n\n'
            "# Alpha Service\n\n## Behavior\n\n- Old timeout is 5s.\n\nSee [[alpha-ops]].\n",
        )
        mem.put(
            "cairn:projects/alpha/alpha-ops.md",
            '---\ntitle: "Alpha Ops"\ndescription: "Alpha operations"\ntags: [alpha, ops]\nupdated: 2026-12-01\n---\n\n'
            "# Alpha Ops\n\n- Check worker queue.\n",
        )
        mem.put(
            "personal:private/alpha-notes.md",
            '---\ntitle: "Alpha Private"\ndescription: "Private notes"\ntags: [private]\nupdated: 2026-12-01\n---\n\n'
            "# Alpha Private\n\n- Private handoff.\n",
        )
        vi = VaultIndex(mem)

        # Extra pluggable tool (e.g. fetch_older)
        extra_spec = ToolSpec("fetch_older", "Fetch earlier messages", ())
        extra_called = {"n": 0}

        def _extra_fn(_call: ToolCall, _step: int) -> ToolExecutionResult:
            extra_called["n"] += 1
            return ToolExecutionResult("OLDER_MSG: confirmed new timeout is 30s (M1 human)", progress_delta=1, detail="fetched")

        seen_obs: list[str] = []
        seen_sys: list[str] = []

        def _agent_cb(stage: str, sys_p: str, usr_m: str) -> dict:
            if stage == "critic":
                payload = json.loads(usr_m)
                verdicts = []
                for ch in payload["cairn_changes"]:
                    if ch["created"]:
                        verdicts.append({"path": ch["path"], "action": "divert_to_personal", "reason": "Keep private"})
                    else:
                        verdicts.append({"path": ch["path"], "action": "keep", "reason": "Valid team update"})
                return {"verdicts": verdicts}

            seen_obs.append(usr_m)
            seen_sys.append(sys_p)
            n = len(seen_obs)
            if n == 1:
                for token in (
                    "stage_kb_edit",
                    "stage_kb_create",
                    "list_folder",
                    "finish",
                    "evidence_ids",
                ):
                    self.assertIn(token, sys_p)
                self.assertIn("fetch_older", agent_client.last_tool_names)
                # 1. Try blind edit before reading + call extra tool + try create before exploring KB
                return {
                    "actions": [
                        {"action": "stage_kb_edit", "ref": "cairn:projects/alpha/service.md", "edits": [{"old_text": "5s", "new_text": "30s"}]},
                        {"action": "fetch_older"},
                        {
                            "action": "stage_kb_create",
                            "namespace": "cairn",
                            "target_dir": "projects/alpha",
                            "slug": "alpha-extra-note",
                            "title": "Alpha Extra",
                            "description": "Extra note",
                            "body": "## Key Points\n\n- Substantive extra note body exceeding sixty characters for testing.",
                        },
                    ]
                }
            if n == 2:
                self.assertIn("MUST call read_article", usr_m)
                self.assertIn("OLDER_MSG:", usr_m)
                self.assertIn("Explore the KB with list_folder or search_in_kb BEFORE creating", usr_m)
                return {"action": "read_article", "refs": ["cairn:projects/alpha/service.md"]}
            if n == 3:
                self.assertIn("1-hop [[wikilink]] neighbors", usr_m)
                self.assertIn("alpha-ops.md", usr_m)
                # Try broken anchor + cairn safety violation + bot-only evidence_ids + create in uninspected non-empty folder
                return {
                    "actions": [
                        {"action": "stage_kb_edit", "ref": "cairn:projects/alpha/service.md", "edits": [{"old_text": "NO_MATCH", "new_text": "30s"}], "evidence_ids": ["M1"]},
                        {"action": "stage_kb_edit", "ref": "cairn:projects/alpha/service.md", "edits": [{"old_text": "5s.", "new_text": "30s at 10.0.0.9."}], "evidence_ids": ["M1"]},
                        {"action": "stage_kb_edit", "ref": "cairn:projects/alpha/service.md", "edits": [{"old_text": "5s.", "new_text": "30s."}], "evidence_ids": ["BOT1"]},
                        {
                            "action": "stage_kb_create",
                            "namespace": "cairn",
                            "target_dir": "projects/alpha",
                            "slug": "alpha-extra-note",
                            "title": "Alpha Extra",
                            "description": "Extra note",
                            "body": "## Key Points\n\n- Substantive extra note body exceeding sixty characters for testing.",
                            "evidence_ids": ["M1"],
                        },
                    ]
                }
            if n == 4:
                self.assertIn("0 edits applied", usr_m)
                self.assertIn("private-ip-in-team-article", usr_m)
                self.assertIn("bot_echo_only_source", usr_m)
                self.assertIn("HOLD (anti-over-creation check)", usr_m)
                # Repair edit with clean text & human evidence + confirm create
                return {
                    "actions": [
                        {"action": "stage_kb_edit", "ref": "cairn:projects/alpha/service.md", "edits": [{"old_text": "Old timeout is 5s.", "new_text": "New timeout is 30s."}], "evidence_ids": ["M1"]},
                        {
                            "action": "stage_kb_create",
                            "namespace": "cairn",
                            "target_dir": "projects/alpha",
                            "slug": "alpha-extra-note",
                            "title": "Alpha Extra",
                            "description": "Extra note",
                            "body": "## Key Points\n\n- Substantive extra note body exceeding sixty characters for testing.",
                            "confirm_new": True,
                            "evidence_ids": ["M1"],
                        },
                    ]
                }
            if n == 5:
                self.assertIn("STAGED CREATE [cairn:projects/alpha/alpha-extra-note.md]", usr_m)
                return {
                    "action": "stage_kb_edit",
                    "ref": "cairn:projects/alpha/alpha-extra-note.md",
                    "edits": [
                        {
                            "old_text": "exceeding sixty characters for testing.",
                            "new_text": "exceeding sixty characters for testing and refined.",
                        }
                    ],
                    "evidence_ids": ["M1"],
                }
            if n == 6:
                self.assertIn("STAGED EDIT [cairn:projects/alpha/alpha-extra-note.md]", usr_m)
                return {
                    "action": "stage_kb_create",
                    "namespace": "cairn",
                    "target_dir": "projects/alpha",
                    "slug": "proj-9999-foo",
                    "title": "PROJ-9999 Ticket Summary",
                    "description": "Ticket summary splinter",
                    "body": "## Key Points\n\n- Ticket splinter body exceeding sixty characters to verify HOLD cannot be bypassed.",
                    "confirm_new": True,
                    "evidence_ids": ["M1"],
                }
            if n == 7:
                self.assertIn("HOLD (anti-over-creation check)", usr_m)
                self.assertIn("Ticket/PR-prefixed slug `proj-9999-foo`", usr_m)
                return {
                    "action": "stage_kb_create",
                    "namespace": "cairn",
                    "target_dir": "projects/alpha",
                    "slug": "proj-9999-foo",
                    "title": "PROJ-9999 Ticket Summary",
                    "description": "Ticket summary splinter",
                    "body": "## Key Points\n\n- Ticket splinter body exceeding sixty characters to verify HOLD cannot be bypassed.",
                    "confirm_new": True,
                    "evidence_ids": ["M1"],
                }
            self.assertIn("STAGED CREATE [cairn:projects/alpha/proj-9999-foo.md]", usr_m)
            return {
                "actions": [
                    {"action": "unstage_kb_change", "ref": "cairn:projects/alpha/proj-9999-foo.md"},
                    {"action": "finish", "summary": "Updated service and created note"},
                ]
            }

        agent_client = _CallbackNativeClient(_agent_cb)
        res = compile_kb_agentic(
            conversation_text="M1 (human): Let's update Alpha timeout to 30s.\nBOT1 (bot): ack.",
            project_cwd="/virtual/alpha",
            vault=vi,
            llm=agent_client,
            session_date="2026-12-25",
            owner_name="Alex Morgan",
            extra_tools=[(extra_spec, _extra_fn)],
            require_human_new_evidence=True,
            human_evidence_ids={"M1"},
            budgets=ToolLoopBudgets(max_steps=8, max_actions_per_turn=4, max_noop_streak=6),
        )
        self.assertEqual(extra_called["n"], 1)
        self.assertIn("cairn:projects/alpha/service.md", res.changes)
        self.assertIn("New timeout is 30s.", res.changes["cairn:projects/alpha/service.md"].after)
        # Created cairn doc diverted by Phase B Critic -> landed in personal: without owners:
        diverted_keys = [k for k in res.changes if k.startswith("personal:") and res.changes[k].created]
        self.assertEqual(len(diverted_keys), 1)
        diverted_text = res.changes[diverted_keys[0]].after
        self.assertTrue(diverted_text.startswith("---\n"))
        self.assertFalse(diverted_text.startswith("---\n---"))
        self.assertIn("and refined.", diverted_text)
        self.assertNotIn("owners:", diverted_text)

    def test_unified_critic_policy_and_work_items_and_runtime_complete_json(self):
        import unittest.mock as mock

        # 1. Unified CriticPolicy (local divert vs team reject, fail-closed on exception/omission, async)
        updates = [{"article_id": "a1", "title": "A1", "body": "Clean decision.", "status": "confirmed", "folder": "projects/x", "expected_revision": 0}]
        self.assertIn("divert_to_personal", LOCAL_CAIRN_CRITIC_POLICY.system_prompt())
        self.assertIn("fail-closed privacy, provenance", TEAM_SHARED_CRITIC_POLICY.system_prompt())

        kept_fail, verd_fail = evaluate_critic_verdicts(
            updates,
            policy=TEAM_SHARED_CRITIC_POLICY,
            critic_target=CallableLLMClient(lambda _s, _sys, _u: (_ for _ in ()).throw(RuntimeError("boom"))),
        )
        self.assertEqual(kept_fail, [])
        self.assertEqual(verd_fail[0]["action"], "reject_unsafe")

        class _AsyncCriticRT:
            async def acomplete_json(self, stage, system_prompt, user_message, *, retries=1):
                del stage, system_prompt, user_message, retries
                await asyncio.sleep(0)
                return LLMResult({"verdicts": [{"article_id": "a1", "action": "keep", "reason": "ok"}]}, {"input": 2, "output": 1, "cacheRead": 0, "cacheWrite": 0}, 0.0, "async-critic", "m", "off")

        kept_ok, verd_ok = asyncio.run(aevaluate_critic_verdicts(
            updates,
            policy=TEAM_SHARED_CRITIC_POLICY,
            critic_target=_AsyncCriticRT(),
        ))
        self.assertEqual(len(kept_ok), 1)
        self.assertEqual(verd_ok[0]["action"], "keep")

        # Regression: AccessPolicy destination check passes keyword args to resolve_effective_folder
        write_pol = AccessPolicy(can_write_folder=lambda _ns, f: f.startswith("projects/allowed"))
        allowed_item = {**updates[0], "folder": "projects/allowed"}
        denied_item = {**updates[0], "article_id": "a2", "folder": "projects/secret"}
        kept_pol, verd_pol = critic_validate_team_updates(
            [allowed_item, denied_item],
            access_policy=write_pol,
        )
        self.assertEqual([u["article_id"] for u in kept_pol], ["a1"])
        self.assertEqual(
            {v["article_id"]: v["reason"] for v in verd_pol},
            {"a1": "deterministic_pass", "a2": "folder_permission_denied"},
        )

        # 2. Shared WorkItem state machine (Paradigm A)
        self.assertTrue(is_delegated_active("Alice", "Bob", None))
        self.assertTrue(is_delegated_active("Alice", "Alice", "delegated"))
        self.assertFalse(is_delegated_active("Alice", "Alice", None))
        self.assertTrue(has_completion_evidence("shipped", None))
        self.assertFalse(has_completion_evidence("null", ""))
        self.assertEqual(map_task_state_to_followup("waiting_review"), "winding_down")
        self.assertEqual(map_followup_to_task_state("in_progress"), "in_progress")
        self.assertEqual(normalize_work_item_key("PROJ-42", "Title"), "PROJ-42")
        self.assertEqual(normalize_work_item_key("", "Fix Cache Miss"), "fix-cache-miss")
        self.assertIn("blocked", PERSONAL_TASK_STATES)
        self.assertIn("winding_down", TEAM_FOLLOWUP_STATES)

        # 3. Legacy `json-loop` config coerces gracefully to `auto`
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(json.dumps({"agent_runtime": "json-loop"}), encoding="utf-8")
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.agent_runtime, "auto")

        # 4. All native runtimes expose `complete_json`
        base_cfg = LLMConfig(default_backend="openai-compat", default_model="gpt-4o-mini")
        cli_llm = ConfiguredLLMClient(base_cfg)
        with mock.patch("kb_digest_core.agent_runtime._call_pi_rpc", return_value=({"ok": "pi"}, {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0})):
            self.assertEqual(PiNativeAgentRuntime(cli_llm).complete_json("critic", "s", "u").data, {"ok": "pi"})
        with mock.patch("kb_digest_core.agent_runtime._call_claude_cli", return_value=({"ok": "claude"}, {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0})):
            self.assertEqual(ClaudeCodeAgentRuntime(cli_llm).complete_json("critic", "s", "u").data, {"ok": "claude"})
        with mock.patch("kb_digest_core.agent_runtime._call_codex_cli", return_value=({"ok": "codex"}, {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0})):
            self.assertEqual(CodexCLIAgentRuntime(cli_llm).complete_json("critic", "s", "u").data, {"ok": "codex"})

    def test_parse_json_reply_multi_object(self):
        self.assertEqual(
            parse_json_reply('{"thought": "plan"}\n{"actions": [{"action": "finish"}]}'),
            {"actions": [{"action": "finish"}], "thought": "plan"},
        )
        self.assertEqual(
            parse_json_reply('{"action": "a"}\n{"action": "b"}'),
            {"actions": [{"action": "a"}, {"action": "b"}]},
        )

    def test_agentic_digest_fact_guided_mode_reread_and_repair_hints(self):
        mem = InMemoryKBStore(("cairn", "personal"), version_mode="revision")
        mem.put(
            "cairn:projects/beta/service.md",
            '---\ntitle: "Beta Service"\ndescription: "Beta service behavior"\ntags: [beta]\nupdated: 2026-12-01\n---\n\n'
            "# Beta Service\n\n## Limits\n\n- Current retry cap is 3 attempts.\n",
        )
        vi = VaultIndex(mem)

        # 1. Empty facts short-circuits with 0 LLM calls
        zero_calls = {"n": 0}

        def _never_called(_s: str, _sys: str, _u: str) -> dict:
            zero_calls["n"] += 1
            return {}

        res_empty = compile_kb_agentic(
            conversation_text="",
            facts=[],
            project_cwd="/virtual/beta",
            vault=vi,
            llm=_CallbackNativeClient(_never_called),
            run_critic=False,
        )
        self.assertEqual(zero_calls["n"], 0)
        self.assertEqual(res_empty.stop_reason, "no_facts")
        self.assertEqual(res_empty.changes, {})

        # 2. Fact-guided mode: anchor hint, safety line hint, re-read after edit + focus, source_facts tracking
        facts = [
            {
                "id": "F1",
                "subject_entities": ["beta-service"],
                "subject": "Retry cap",
                "fact": "Beta retry cap raised from 3 to 5 attempts.",
                "audience": "team",
                "doc_role": "operations-troubleshooting",
            }
        ]
        seen_msgs: list[str] = []

        def _cb(_s: str, _sys: str, usr_m: str) -> dict:
            seen_msgs.append(usr_m)
            n = len(seen_msgs)
            if n == 1:
                self.assertIn("EXTRACTED ATOMIC FACTS TO DISPOSE (1 facts)", usr_m)
                self.assertIn("fact_ids", usr_m)
                return {"action": "read_article", "refs": ["cairn:projects/beta/service.md"]}
            if n == 2:
                # Trigger anchor-not-found (slightly typoed line) + safety_violation (private IP)
                return {
                    "actions": [
                        {
                            "action": "stage_kb_edit",
                            "ref": "cairn:projects/beta/service.md",
                            "edits": [{"old_text": "Current retry cap is 3 atempts.", "new_text": "Current retry cap is 5 attempts."}],
                            "fact_ids": ["F1"],
                        },
                        {
                            "action": "stage_kb_edit",
                            "ref": "cairn:projects/beta/service.md",
                            "edits": [{"old_text": "Current retry cap is 3 attempts.", "new_text": "Current retry cap is 5 attempts on host 10.22.33.44."}],
                            "fact_ids": ["F1"],
                        },
                    ]
                }
            if n == 3:
                self.assertIn("Closest lines in article body:", usr_m)
                self.assertIn("Current retry cap is 3 attempts.", usr_m)
                self.assertIn("Flagged added line(s) (redacted):", usr_m)
                self.assertIn("10.22.33.44", usr_m)
                # Apply clean edit
                return {
                    "action": "stage_kb_edit",
                    "ref": "cairn:projects/beta/service.md",
                    "edits": [{"old_text": "Current retry cap is 3 attempts.", "new_text": "Current retry cap is 5 attempts."}],
                    "fact_ids": ["F1"],
                }
            if n == 4:
                # Re-read allowed after stage_kb_edit (and also allowed with focus)
                return {"action": "read_article", "refs": ["cairn:projects/beta/service.md"]}
            if n == 5:
                cur_turn = usr_m.split("=== CURRENT TURN ===")[-1]
                self.assertIn("Current retry cap is 5 attempts.", cur_turn)
                self.assertNotIn("ALREADY READ", cur_turn)
                return {"action": "read_article", "refs": ["cairn:projects/beta/service.md"], "focus": "Limits"}
            cur_turn = usr_m.split("=== CURRENT TURN ===")[-1]
            self.assertNotIn("ALREADY READ", cur_turn)
            return {"action": "finish", "summary": "Updated retry cap"}

        res = compile_kb_agentic(
            conversation_text="",
            facts=facts,
            project_cwd="/virtual/beta",
            vault=vi,
            llm=_CallbackNativeClient(_cb),
            session_date="2026-12-25",
            run_critic=False,
        )
        ch = res.changes["cairn:projects/beta/service.md"]
        self.assertIn("Current retry cap is 5 attempts.", ch.after)
        self.assertEqual([f["id"] for f in ch.source_facts], ["F1"])

    def test_nested_tool_json_schema_and_unix_tool_bridge_and_native_agent_mode(self):
        schemas = {s["name"]: s for s in AGENT_DIGEST_TOOL_REGISTRY.render_json_schemas()}
        edits_items = schemas["stage_kb_edit"]["parameters"]["properties"]["edits"]["items"]
        self.assertEqual(edits_items["required"], ["old_text", "new_text"])
        self.assertEqual(
            schemas["stage_kb_create"]["parameters"]["properties"]["namespace"]["enum"],
            ["cairn", "personal"],
        )

        # Verify _UnixJSONToolBridge token auth, callback dispatch, and cleanup
        bridge = _UnixJSONToolBridge(lambda name, params: {"text": f"{name}:{params.get('x')}", "isError": False, "terminate": False, "details": {"ok": True}})
        sock_dir = Path(bridge.sock_dir)
        sock_path = bridge.sock_path
        try:
            self.assertTrue(sock_dir.is_dir())
            def _rpc(payload: dict) -> dict:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.connect(sock_path)
                    s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                    buf = b""
                    while b"\n" not in buf:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                return json.loads(buf.decode("utf-8"))

            try:
                bad = _rpc({"token": "wrong", "name": "ping", "params": {"x": 1}})
                self.assertFalse(bad["ok"])
                self.assertTrue(bad["isError"])

                good = _rpc({"token": bridge.token, "name": "ping", "params": {"x": 7}})
                self.assertTrue(good["ok"])
                self.assertEqual(good["text"], "ping:7")
                self.assertEqual(good["details"], {"ok": True})
            except PermissionError:
                # Some sandboxes disallow AF_UNIX connect(); verify dispatch directly.
                direct = bridge._dispatch_fn("ping", {"x": 7})
                self.assertEqual(direct["text"], "ping:7")
                self.assertEqual(direct["details"], {"ok": True})
        finally:
            bridge.close()
        self.assertFalse(sock_dir.exists())

        # Verify compile_kb_agentic uses native mode when supported by the client
        mem = InMemoryKBStore(("cairn", "personal"), version_mode="revision")
        mem.put(
            "cairn:projects/gamma/api.md",
            '---\ntitle: "Gamma API"\ndescription: "Gamma endpoint"\ntags: [gamma]\nupdated: 2026-12-01\n---\n\n'
            "# Gamma API\n\n## Limits\n\n- Rate limit is 10 rps.\n",
        )
        vi = VaultIndex(mem)

        class _NativeMockClient:
            def __init__(self):
                self.saw_system = ""
                self.critic_called = False

            def supports_native_tool_loop(self, _stage: str) -> bool:
                return True

            def run_native_tool_loop(self, *, stage, system_prompt, initial_message, tool_schemas, tool_executor, max_turns, deadline_seconds):
                self.saw_system = system_prompt
                assert "NO native function/tool calls" not in system_prompt
                assert "NO native function/tool calls" not in initial_message
                assert any(t["name"] == "stage_kb_edit" for t in tool_schemas)
                r1 = tool_executor("read_article", {"refs": ["cairn:projects/gamma/api.md"]})
                assert "Rate limit is 10 rps." in r1["text"]
                r2 = tool_executor("stage_kb_edit", {
                    "ref": "cairn:projects/gamma/api.md",
                    "edits": [{"old_text": "Rate limit is 10 rps.", "new_text": "Rate limit is 25 rps."}],
                })
                assert "STAGED EDIT" in r2["text"]
                r3 = tool_executor("finish", {"summary": "Raised Gamma rate limit"})
                assert r3["terminate"] is True
                return {"turns": 2, "usage": {"input": 100, "output": 20, "cacheRead": 50, "cacheWrite": 0}, "final_text": "", "aborted": False}

            def complete_json(self, stage: str, _sys: str, usr_m: str, *, retries: int = 1):
                self.critic_called = (stage == "critic")
                payload = json.loads(usr_m)
                return LLMResult(
                    data={"verdicts": [{"path": c["path"], "action": "keep", "reason": "ok"} for c in payload["cairn_changes"]]},
                    usage={"input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0},
                    elapsed=0.0,
                    backend="mock-native",
                    model="m",
                    thinking="medium",
                )

        nc = _NativeMockClient()
        res_n = compile_kb_agentic(
            conversation_text="Gamma rate limit was bumped to 25 rps.",
            project_cwd="/virtual/gamma",
            vault=vi,
            llm=nc,
            session_date="2026-12-26",
        )
        self.assertTrue(nc.critic_called)
        self.assertEqual(res_n.stop_reason, "finish")
        self.assertEqual(res_n.steps, 2)
        self.assertEqual(res_n.usage["input"], 100)
        self.assertIn("Rate limit is 25 rps.", res_n.changes["cairn:projects/gamma/api.md"].after)
        self.assertEqual(res_n.runtime, "native-client")

    def test_home_path_guard_rest_api_and_preexisting_diff_subtraction(self):
        # REST API lowercase `/users/...` MUST NOT false-positive
        for benign_rest in (
            "Query Gmail history API (`/users/history/list`) for MessagesAdded.",
            "Call `/users/messages` and `/users/watch` after OAuth refresh.",
        ):
            self.assertFalse(has_local_home_path(benign_rest), benign_rest)

        # Real OS home paths & file:// URIs MUST be caught
        for bad_path in (
            "Opened /Users/alice/code/secret.txt",
            "Check /home/bob/.ssh/config",
            r"Path C:\Users\alice\Desktop\note.md",
            "Link file:///users/alice/notes.md",
        ):
            self.assertTrue(has_local_home_path(bad_path), bad_path)

        # Pre-existing home path and REDACTED marker subtracted; new ones still blocked
        existing = "Legacy note mentions /Users/legacy/app and " + REDACTED + ".\n"
        self.assertEqual(check_cairn_text_safety(existing + "Clean delta.\n", existing), [])
        self.assertIn("personal-path-in-team-article", check_cairn_text_safety(existing + "/Users/newuser/x\n", existing))

        # apply_unified_replaces allows keeping an anchor with a pre-existing path, blocks newly added path
        doc = "---\ntitle: T\n---\n\n# Doc\n\nLegacy /Users/legacy/app note.\n"
        after_ok, app_ok, rej_ok = apply_unified_replaces(
            "cairn:doc.md",
            doc,
            [{"old_text": "Legacy /Users/legacy/app note.", "new_text": "Legacy /Users/legacy/app note.\nAdded clean detail."}],
        )
        self.assertEqual((len(app_ok), rej_ok), (1, []))
        self.assertIn("Added clean detail.", after_ok)
        _, app_bad, rej_bad = apply_unified_replaces(
            "cairn:doc.md",
            doc,
            [{"old_text": "Legacy /Users/legacy/app note.", "new_text": "Legacy /Users/legacy/app note.\nSee /Users/bob/private."}],
        )
        self.assertEqual(len(app_bad), 0)
        self.assertTrue(any("personal-path-in-team-article" in r for r in rej_bad))

    def test_agent_runtimes_openai_mcp_claude_codex_and_discovery(self):
        import unittest.mock as mock

        # 1. OpenAINativeAgentRuntime: parallel calls, malformed JSON self-repair, cached_tokens, terminate=True
        oai_cfg = LLMConfig(default_backend="openai-compat", default_model="gpt-4o-mini", openai_api_key_env="TEST_KBD_OAI_KEY")
        oai_llm = ConfiguredLLMClient(oai_cfg)
        seen_reqs: list[dict] = []
        responses = [
            {
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "c1", "type": "function", "function": {"name": "ping", "arguments": "{bad-json"}},
                            {"id": "c2", "type": "function", "function": {"name": "ping", "arguments": '{"value": "ok"}'}},
                        ],
                    },
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 10}},
            },
            {
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "all done",
                        "tool_calls": [
                            {"id": "c3", "type": "function", "function": {"name": "finish", "arguments": '{"summary": "done"}'}},
                        ],
                    },
                }],
                "usage": {"prompt_tokens": 30, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 20}},
            },
        ]

        class _FakeHTTPResp:
            def __init__(self, body_dict: dict):
                self._raw = json.dumps(body_dict).encode("utf-8")

            def read(self, _n: int = -1) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

        def _fake_urlopen(req, timeout=30):
            del timeout
            seen_reqs.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResp(responses.pop(0))

        calls_seen: list[tuple[str, dict]] = []

        def _exec(name: str, params: dict) -> dict:
            calls_seen.append((name, params))
            return {"text": f"{name}:{params}", "isError": False, "terminate": name == "finish"}

        with mock.patch.dict(os.environ, {"TEST_KBD_OAI_KEY": "sk-dummy-test-only"}, clear=False):
            with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                rt = OpenAINativeAgentRuntime(oai_llm)
                self.assertTrue(rt.is_available())
                run_res = rt.run_tool_session(
                    stage="agent_digest",
                    system_prompt="SYS",
                    initial_message="GO",
                    tool_schemas=[{"name": "ping", "description": "Ping", "parameters": {"type": "object", "properties": {}}}],
                    tool_executor=_exec,
                    max_turns=4,
                    deadline_seconds=30.0,
                )
        self.assertEqual(run_res.runtime, "openai")
        self.assertEqual(run_res.turns, 2)
        self.assertEqual(run_res.schema_repairs, 1)
        self.assertEqual(run_res.usage["cacheRead"], 30)
        self.assertEqual(oai_llm.stage_usage["agent_digest"]["cacheRead"], 30)
        self.assertEqual(calls_seen, [("ping", {"value": "ok"}), ("finish", {"summary": "done"})])
        self.assertIn("SCHEMA ERROR", seen_reqs[1]["messages"][3]["content"])

        # OpenAINativeAgentRuntime respects max_turns
        loop_resps = [
            {
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [{"id": "x", "type": "function", "function": {"name": "ping", "arguments": '{"value":"a"}'}}],
                    },
                }],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            }
            for _ in range(3)
        ]
        with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout=30: _FakeHTTPResp(loop_resps.pop(0))):
            cap_res = OpenAINativeAgentRuntime(oai_llm).run_tool_session(
                stage="agent_digest",
                system_prompt="SYS",
                initial_message="GO",
                tool_schemas=[],
                tool_executor=lambda _n, _p: {"text": "ok", "isError": False, "terminate": False},
                max_turns=2,
                deadline_seconds=30.0,
            )
        self.assertEqual(cap_res.turns, 2)

        # 2. _StdioMCPServer: newline-delimited AND Content-Length framing
        mcp_tools = [{"name": "read_article", "description": "Read", "parameters": {"type": "object", "properties": {}}}]
        mcp = _StdioMCPServer(mcp_tools, lambda n, p: {"text": f"called:{n}:{p.get('ref')}", "isError": False})
        line_in = io.BytesIO(
            (
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "read_article", "arguments": {"ref": "cairn:a.md"}}}) + "\n"
            ).encode("utf-8")
        )
        line_out = io.BytesIO()
        mcp.serve(line_in, line_out)
        line_replies = [json.loads(ln) for ln in line_out.getvalue().decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual([r["id"] for r in line_replies], [1, 2, 3, 4])
        self.assertEqual(line_replies[2]["result"]["tools"][0]["name"], "read_article")
        self.assertEqual(line_replies[3]["result"]["content"][0]["text"], "called:read_article:cairn:a.md")

        def _lsp_frame(obj: dict) -> bytes:
            b = json.dumps(obj).encode("utf-8")
            return f"Content-Length: {len(b)}\r\n\r\n".encode("ascii") + b

        lsp_in = io.BytesIO(
            _lsp_frame({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
            + _lsp_frame({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "read_article", "arguments": {"ref": "cairn:b.md"}}})
        )
        lsp_out = io.BytesIO()
        mcp.serve(lsp_in, lsp_out)
        raw_lsp = lsp_out.getvalue()
        self.assertTrue(raw_lsp.startswith(b"Content-Length: "))
        self.assertIn(b"called:read_article:cairn:b.md", raw_lsp)

        # 3. ClaudeCodeAgentRuntime & CodexCLIAgentRuntime command args, parsing, and temp cleanup
        captured_cmds: list[dict] = []

        def _fake_run(args, input=b"", capture_output=True, timeout=60, cwd=None, env=None, check=False):
            del capture_output, timeout, check
            captured_cmds.append({"args": list(args), "input": input.decode("utf-8"), "cwd": cwd, "env": dict(env or {})})
            if "claude" in args[0]:
                out = json.dumps({
                    "result": "claude finished",
                    "num_turns": 3,
                    "usage": {"input_tokens": 11, "output_tokens": 7, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 2},
                }).encode("utf-8")
                return subprocess.CompletedProcess(args, 0, stdout=out, stderr=b"")
            o_idx = args.index("-o") + 1
            Path(args[o_idx]).write_text("codex final summary", encoding="utf-8")
            out = (
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 15, "output_tokens": 6, "cached_input_tokens": 9}}) + "\n"
            ).encode("utf-8")
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr=b"")

        cli_cfg = LLMConfig(default_backend="claude-cli", default_model="test-model", claude_bin="/fake/claude", codex_bin="/fake/codex")
        cli_llm = ConfiguredLLMClient(cli_cfg)
        with mock.patch("kb_digest_core.agent_runtime._is_exec_available", return_value=True):
            with mock.patch("kb_digest_core.agent_runtime.resolve_claude_bin", return_value="/fake/claude"):
                with mock.patch("kb_digest_core.agent_runtime.resolve_codex_bin", return_value="/fake/codex"):
                    with mock.patch("subprocess.run", side_effect=_fake_run):
                        c_res = ClaudeCodeAgentRuntime(cli_llm).run_tool_session(
                            stage="agent_digest",
                            system_prompt="CLAUDE_SYS",
                            initial_message="CLAUDE_MSG",
                            tool_schemas=mcp_tools,
                            tool_executor=lambda _n, _p: {"text": "ok", "isError": False, "terminate": False},
                            max_turns=5,
                            deadline_seconds=30.0,
                        )
                        x_res = CodexCLIAgentRuntime(cli_llm).run_tool_session(
                            stage="agent_digest",
                            system_prompt="CODEX_SYS",
                            initial_message="CODEX_MSG",
                            tool_schemas=mcp_tools,
                            tool_executor=lambda _n, _p: {"text": "ok", "isError": False, "terminate": False},
                            max_turns=5,
                            deadline_seconds=30.0,
                        )
        c_args = captured_cmds[0]["args"]
        self.assertIn("--no-session-persistence", c_args)
        self.assertIn("--strict-mcp-config", c_args)
        self.assertNotIn("--max-turns", c_args)
        self.assertEqual(c_args[c_args.index("--tools") + 1], "")
        self.assertEqual(c_args[c_args.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(c_args[c_args.index("--allowedTools") + 1], "mcp__kb_digest__read_article")
        self.assertEqual(c_args[c_args.index("--effort") + 1], "medium")
        self.assertEqual(c_res.turns, 3)
        self.assertEqual(c_res.usage["input"], 11)
        self.assertFalse(Path(captured_cmds[0]["cwd"]).exists())

        x_args = captured_cmds[1]["args"]
        self.assertIn("--ephemeral", x_args)
        self.assertNotIn("--ignore-user-config", x_args)
        self.assertIn("--ignore-rules", x_args)
        self.assertEqual(x_args[x_args.index("-s") + 1], "read-only")
        self.assertTrue(any("mcp_servers={kb_digest = " in a for a in x_args))
        self.assertTrue(any("PYTHONPATH = " in a for a in x_args))
        self.assertEqual(x_res.final_text, "codex final summary")
        self.assertEqual(x_res.usage["cacheRead"], 9)
        self.assertFalse(Path(captured_cmds[1]["cwd"]).exists())

        # Regression: a directory named "pi" in cwd must NOT make _is_exec_available("pi") return True!
        with tempfile.TemporaryDirectory() as cwd_td:
            fake_pi_dir = Path(cwd_td) / "pi"
            fake_pi_dir.mkdir(mode=0o755)
            prev_cwd = os.getcwd()
            try:
                os.chdir(cwd_td)
                with mock.patch("shutil.which", return_value=None):
                    self.assertFalse(_is_exec_available("pi"))
                    self.assertFalse(_is_exec_available(str(fake_pi_dir)))
            finally:
                os.chdir(prev_cwd)

        # 4. detect_available_runtimes (no secret value leaked) & resolve_agent_runtime
        with mock.patch.dict(os.environ, {"TEST_KBD_OAI_KEY": "SUPER_SECRET_SHOULD_NOT_APPEAR"}, clear=False):
            detected = detect_available_runtimes(oai_cfg)
            self.assertNotIn("SUPER_SECRET_SHOULD_NOT_APPEAR", json.dumps(detected))
            self.assertTrue(detected["openai"]["available"])
            self.assertNotIn("json-loop", detected)
            self.assertIsInstance(resolve_agent_runtime(oai_llm, "agent_digest", "auto"), OpenAINativeAgentRuntime)
            with self.assertRaises(Deferred):
                resolve_agent_runtime(oai_llm, "agent_digest", "json-loop")

        class _CustomRT:
            name = "custom-rt"
            native_tools = True

            def is_available(self) -> bool:
                return True

            def run_tool_session(self, **_kw):
                return AgentRuntimeRun(runtime="custom-rt", turns=1, tool_calls=0)

        custom_rt = _CustomRT()
        self.assertIs(resolve_agent_runtime(oai_llm, "agent_digest", custom_rt), custom_rt)
        with mock.patch("kb_digest_core.agent_runtime._is_exec_available", return_value=False):
            with self.assertRaises(Deferred):
                resolve_agent_runtime(oai_llm, "agent_digest", "codex")

    def test_pipeline_agent_engine_and_cli_runtime_flags(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            code_dir = root / "code"
            code_dir.mkdir()
            snap = snapshot_from_manual_dict({
                "key": "pi:agent-pipe-1",
                "cwd": str(code_dir),
                "turns": [{"user": "Update demo retry to 5.", "assistant": "Done, retry is now 5."}],
            })

            # 1. KB-only with kb_engine="agent" MUST make 0 extract calls!
            from kb_digest_core.config import ChannelsConfig

            cfg_kb_only = DigestConfig(
                write_scope=("cairn", "personal"),
                update_kb_index=False,
                kb_engine="agent",
                agent_runtime="auto",
                require_human_new_evidence=True,
                channels=ChannelsConfig(kb=True, tasks=False, weekly=False, learning_profile=False, contacts_owners=False),
                llm=LLMConfig(default_backend="openai-compat", default_model="gpt-test"),
            )
            seen_stages: list[str] = []
            seen_tool_names: list[list[str]] = []

            class _AgentOnlyLLM:
                def __init__(self, *, expect_human_gate: bool = True, emit_non_kb: bool = False, kb_enabled: bool = True, sanitize_once: bool = False):
                    self.stage_calls: dict[str, int] = {}
                    self.stage_usage: dict[str, dict[str, int]] = {}
                    self._expect_human_gate = expect_human_gate
                    self._emit_non_kb = emit_non_kb
                    self._kb_enabled = kb_enabled
                    self._sanitize_once = sanitize_once

                def supports_native_tool_loop(self, _stage: str) -> bool:
                    return True

                def run_native_tool_loop(self, *, stage, system_prompt, initial_message, tool_schemas, tool_executor, max_turns, deadline_seconds):
                    del system_prompt, initial_message, max_turns, deadline_seconds
                    seen_stages.append(stage)
                    seen_tool_names.append([s["name"] for s in tool_schemas])
                    if self._kb_enabled:
                        r_bot = tool_executor("stage_kb_edit", {
                            "ref": "cairn:projects/demo/service.md",
                            "edits": [{"old_text": "Baseline overview.", "new_text": "Retry=5."}],
                            "evidence_ids": ["BOT1"],
                        })
                        assert "read_article" in r_bot["text"]
                        tool_executor("read_article", {"refs": ["cairn:projects/demo/service.md"]})
                        if self._expect_human_gate:
                            r_bot2 = tool_executor("stage_kb_edit", {
                                "ref": "cairn:projects/demo/service.md",
                                "edits": [{"old_text": "Baseline overview.", "new_text": "Retry=5."}],
                                "evidence_ids": ["BOT1"],
                            })
                            assert "bot_echo_only_source" in r_bot2["text"]
                        r_ok = tool_executor("stage_kb_edit", {
                            "ref": "cairn:projects/demo/service.md",
                            "edits": [{"old_text": "Baseline overview.", "new_text": "Baseline overview.\nRetry is now 5."}],
                            "evidence_ids": ["U1"],
                        })
                        assert "STAGED EDIT" in r_ok["text"]
                    if self._emit_non_kb:
                        r_t = tool_executor("stage_task_events", {
                            "events": [{
                                "op": "create",
                                "match_key": "DEMO-42",
                                "title": "Verify retry backoff",
                                "status": "todo",
                                "owner": None,
                                "services": ["demo-service"],
                                "members": ["Alice Example"],
                                "progress": "Config updated to 5",
                                "next": "Check staging metrics",
                            }],
                        })
                        assert "STAGED 1 task event" in r_t["text"]
                        r_w = tool_executor("stage_trajectory_signals", {
                            "weekly_item": {
                                "eligible": True,
                                "project": "Demo",
                                "summary": "Raised retry limit to 5.",
                                "tickets": ["DEMO-42"],
                                "key_decision": None,
                            },
                        })
                        assert "STAGED trajectory signals" in r_w["text"]
                    tool_executor("finish", {"summary": "updated"})
                    return {"turns": 2, "usage": {"input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0}, "final_text": "", "aborted": False}

                def complete_json(self, stage: str, sys_m: str, usr_m: str, *, retries: int = 1):
                    del retries
                    seen_stages.append(stage)
                    if "sanitized_markdown" in sys_m:
                        p_san = json.loads(usr_m)
                        return LLMResult({"sanitized_markdown": p_san["markdown"]}, {"input": 5, "output": 2, "cacheRead": 0, "cacheWrite": 0}, 0.0, "fake", "m", "off")
                    payload = json.loads(usr_m)
                    action = "sanitize_in_place" if self._sanitize_once else "keep"
                    return LLMResult({"verdicts": [{"path": c["path"], "action": action, "reason": "ok"} for c in payload["cairn_changes"]]}, {"input": 5, "output": 2, "cacheRead": 0, "cacheWrite": 0}, 0.0, "fake", "m", "off")

            rep1 = digest_snapshot(
                snap=snap,
                cfg=cfg_kb_only,
                kb_roots=roots,
                llm=_AgentOnlyLLM(expect_human_gate=True, sanitize_once=True),
                human_evidence_ids={"U1"},
            )
            self.assertEqual(rep1.status, "applied")
            for dead in ("extract", "edit", "reconcile"):
                self.assertNotIn(dead, seen_stages)
            self.assertIn("agent_digest", seen_stages)
            self.assertIn("critic", seen_stages)
            self.assertNotIn("stage_task_events", seen_tool_names[0])
            self.assertNotIn("stage_trajectory_signals", seen_tool_names[0])
            self.assertIn("Retry is now 5.", (roots["cairn"] / "projects/demo/service.md").read_text(encoding="utf-8"))

            # 2. KB + tasks + weekly in ONE single `agent_digest` pass (0 extract / reconcile / edit calls)
            seen_stages.clear()
            seen_tool_names.clear()
            cfg_kb_tasks = DigestConfig(
                write_scope=("cairn", "personal"),
                kb_engine="agent",
                channels=ChannelsConfig(kb=True, tasks=True, weekly=True, learning_profile=True, contacts_owners=True),
                llm=LLMConfig(default_backend="openai-compat", default_model="gpt-test"),
            )
            rep2 = digest_snapshot(
                snap=snap,
                cfg=cfg_kb_tasks,
                kb_roots=roots,
                llm=_AgentOnlyLLM(expect_human_gate=False, emit_non_kb=True),
                dry_run=True,
            )
            for dead in ("extract", "edit", "reconcile"):
                self.assertNotIn(dead, seen_stages)
            self.assertIn("agent_digest", seen_stages)
            self.assertIn("stage_task_events", seen_tool_names[0])
            self.assertIn("stage_trajectory_signals", seen_tool_names[0])
            planned_refs2 = [p["ref"] for p in rep2.to_dict()["planned_writes"]]
            self.assertIn("personal:tasks/active.md", planned_refs2)
            self.assertTrue(any(r.startswith("personal:weekly/") for r in planned_refs2))
            self.assertIn(rep2.status, ("dry-run", "no-change"))

            # 2b. Non-KB-only mode (`kb=False, tasks=True, weekly=True`) omits KB tools
            seen_stages.clear()
            seen_tool_names.clear()
            cfg_nonkb = DigestConfig(
                write_scope=("personal",),
                kb_engine="agent",
                channels=ChannelsConfig(kb=False, tasks=True, weekly=True, learning_profile=False, contacts_owners=False),
                llm=LLMConfig(default_backend="openai-compat", default_model="gpt-test"),
            )
            rep_nk = digest_snapshot(
                snap=snap,
                cfg=cfg_nonkb,
                kb_roots=roots,
                llm=_AgentOnlyLLM(expect_human_gate=False, emit_non_kb=True, kb_enabled=False),
                dry_run=True,
            )
            self.assertEqual(set(seen_tool_names[0]), {"stage_task_events", "stage_trajectory_signals", "finish"})
            planned_nk = [p["ref"] for p in rep_nk.to_dict()["planned_writes"]]
            self.assertIn("personal:tasks/active.md", planned_nk)
            self.assertTrue(any(r.startswith("personal:weekly/") for r in planned_nk))
            self.assertNotIn("cairn:projects/demo/service.md", planned_nk)

            # 3. Config default + round-trip + legacy workflow coercion + unknown engine rejection
            self.assertEqual(DigestConfig().kb_engine, "agent")
            self.assertIn(
                "personal:private/*` handoff doc holds ONLY private deployment status",
                AGENT_DIGEST_SYSTEM_PROMPT,
            )
            self.assertIn(
                "personal:private/*` handoff doc holds ONLY private deployment status",
                build_agent_digest_system_prompt(AGENT_DIGEST_TOOL_REGISTRY, native_tools=True),
            )
            cfg_path = root / "state" / "cfg.json"
            save_config(cfg_path, cfg_kb_only)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.kb_engine, "agent")
            self.assertEqual(loaded.agent_runtime, "auto")
            self.assertTrue(loaded.require_human_new_evidence)
            raw_old = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw_old["kb_engine"] = "workflow"
            raw_old["llm"]["stages"]["recall"] = {"model": "legacy-r"}
            raw_old["llm"]["stages"]["route"] = {"model": "legacy-rt"}
            raw_old["llm"]["stages"]["verify"] = {"model": "legacy-v"}
            raw_old["llm"]["stages"]["extract"] = {"model": "legacy-ex"}
            raw_old["llm"]["stages"]["edit"] = {"model": "legacy-ed"}
            raw_old["llm"]["stages"]["reconcile"] = {"model": "legacy-rc"}
            raw_old.pop("agent_runtime", None)
            raw_old.pop("require_human_new_evidence", None)
            raw_old["llm"].pop("codex_bin", None)
            cfg_path.write_text(json.dumps(raw_old), encoding="utf-8")
            loaded_old = load_config(cfg_path)
            self.assertEqual(loaded_old.kb_engine, "agent")
            self.assertEqual(loaded_old.agent_runtime, "auto")
            self.assertFalse(loaded_old.require_human_new_evidence)
            for dead_st in ("recall", "route", "verify", "extract", "edit", "reconcile"):
                self.assertNotIn(dead_st, loaded_old.llm.stages)
            self.assertEqual(
                set(loaded_old.llm.stages.keys()),
                {"agent_digest", "critic", "growth", "search_route", "search_answer"},
            )

            raw_missing = dict(raw_old)
            raw_missing.pop("kb_engine", None)
            cfg_path.write_text(json.dumps(raw_missing), encoding="utf-8")
            self.assertEqual(load_config(cfg_path).kb_engine, "agent")

            raw_bad = dict(raw_old)
            raw_bad["kb_engine"] = "bogus"
            cfg_path.write_text(json.dumps(raw_bad), encoding="utf-8")
            with self.assertRaises(Deferred):
                load_config(cfg_path)

            # 4. CLI init/status/doctor (agent is sole default; no --kb-engine flag)
            import unittest.mock as mock

            state_dir = root / "cli_state"
            buf_init = io.StringIO()
            with mock.patch("kb_digest_core.cli.resolve_kb_roots", side_effect=Deferred("isolated-test")):
                with contextlib.redirect_stdout(buf_init):
                    self.assertEqual(
                        cli_main([
                            "--state-dir", str(state_dir), "init",
                            "--backend", "openai-compat", "--model", "gpt-test",
                            "--agent-runtime", "auto",
                            "--require-human-new-evidence",
                            "--allowed-cwd", str(code_dir),
                        ]),
                        0,
                    )
            init_out = json.loads(buf_init.getvalue())
            self.assertEqual(init_out["config"]["kb_engine"], "agent")
            self.assertTrue(init_out["config"]["require_human_new_evidence"])

            buf_st = io.StringIO()
            with contextlib.redirect_stdout(buf_st):
                self.assertEqual(cli_main(["--state-dir", str(state_dir), "status"]), 0)
            st_out = json.loads(buf_st.getvalue())
            self.assertEqual(st_out["kb_engine"], "agent")
            self.assertIn("agent_digest", st_out["resolved_stage_llm"])
            for dead_st in ("recall", "route", "verify"):
                self.assertNotIn(dead_st, st_out["resolved_stage_llm"])
            self.assertNotIn("json-loop", st_out["available_agent_runtimes"])

            kbc = root / "kb-config.json"
            kbc.write_text(json.dumps({
                "version": 2,
                "vault_path": str(root),
                "namespaces": {"cairn": {"path": "cairn"}, "personal": {"path": "personal"}},
            }), encoding="utf-8")
            init_cfg_path = state_dir / "config.json"
            init_cfg_data = json.loads(init_cfg_path.read_text(encoding="utf-8"))
            init_cfg_data["kb_config_path"] = str(kbc)
            init_cfg_path.write_text(json.dumps(init_cfg_data), encoding="utf-8")

            buf_doc = io.StringIO()
            with contextlib.redirect_stdout(buf_doc):
                self.assertEqual(cli_main(["--state-dir", str(state_dir), "doctor", "--plist", str(root / "none.plist")]), 0)
            doc_out = json.loads(buf_doc.getvalue())
            rt_check = next(c for c in doc_out["checks"] if c["check"] == "agent_runtimes")
            self.assertEqual(rt_check["status"], "ok")

            # Explicit unavailable runtime + kb_engine="agent" -> doctor fails cleanly
            import unittest.mock as mock

            with mock.patch("kb_digest_core.agent_runtime._is_exec_available", return_value=False):
                bad_cfg = load_config(state_dir / "config.json")
                save_config(state_dir / "config.json", DigestConfig(**{**bad_cfg.__dict__, "agent_runtime": "codex"}))
                buf_doc2 = io.StringIO()
                with contextlib.redirect_stdout(buf_doc2):
                    rc = cli_main(["--state-dir", str(state_dir), "doctor", "--plist", str(root / "none.plist")])
                self.assertEqual(rc, 1)
                doc_out2 = json.loads(buf_doc2.getvalue())
                rt_check2 = next(c for c in doc_out2["checks"] if c["check"] == "agent_runtimes")
                self.assertEqual(rt_check2["status"], "fail")

    def test_unread_high_overlap_cairn_create_guard_and_personal_exempt(self):
        mem = InMemoryKBStore(("cairn", "personal"), version_mode="revision")
        mem.put(
            "cairn:projects/omega/retry-reconcile.md",
            '---\ntitle: "Omega Retry Reconcile Guide"\ndescription: "Omega retry reconcile lock expiry and cursor guide"\n'
            "tags: [omega, retry, reconcile, lock]\nupdated: 2026-12-01\n---\n\n"
            "# Omega Retry Reconcile Guide\n\n- Canonical details for Omega retry reconcile lock expiry.\n",
        )
        mem.put(
            "personal:security/existing.md",
            '---\ntitle: "Existing Security"\ndescription: "Baseline"\ntags: [security]\nupdated: 2026-12-01\n---\n\n'
            "# Existing Security\n\n- Baseline.\n",
        )
        vi = VaultIndex(mem)
        seen_obs: list[str] = []

        def _cb(_stage: str, _sys: str, usr_m: str) -> dict:
            seen_obs.append(usr_m)
            n = len(seen_obs)
            if n == 1:
                return {"action": "list_folder", "folders": ["cairn:projects/omega"]}
            if n == 2:
                return {
                    "action": "stage_kb_create",
                    "namespace": "cairn",
                    "target_dir": "projects/omega",
                    "slug": "omega-retry-reconcile-alt",
                    "title": "Omega Retry Reconcile Notes",
                    "description": "Omega retry reconcile lock expiry",
                    "tags": ["omega", "retry", "reconcile"],
                    "body": "## Key Points\n\n- Substantive notes covering Omega retry reconcile lock expiry edge cases.",
                }
            if n == 3:
                self.assertIn("HOLD (anti-over-creation check)", usr_m)
                return {
                    "action": "stage_kb_create",
                    "namespace": "cairn",
                    "target_dir": "projects/omega",
                    "slug": "omega-retry-reconcile-alt",
                    "title": "Omega Retry Reconcile Notes",
                    "description": "Omega retry reconcile lock expiry",
                    "tags": ["omega", "retry", "reconcile"],
                    "body": "## Key Points\n\n- Substantive notes covering Omega retry reconcile lock expiry edge cases.",
                    "confirm_new": True,
                }
            if n == 4:
                self.assertIn("HOLD (unread canonical candidate)", usr_m)
                self.assertIn("cairn:projects/omega/retry-reconcile.md", usr_m)
                return {"action": "read_article", "refs": ["cairn:projects/omega/retry-reconcile.md"]}
            if n == 5:
                return {
                    "action": "stage_kb_create",
                    "namespace": "cairn",
                    "target_dir": "projects/omega",
                    "slug": "omega-retry-reconcile-alt",
                    "title": "Omega Retry Reconcile Notes",
                    "description": "Omega retry reconcile lock expiry",
                    "tags": ["omega", "retry", "reconcile"],
                    "body": "## Key Points\n\n- Substantive notes covering Omega retry reconcile lock expiry edge cases.",
                    "confirm_new": True,
                }
            if n == 6:
                self.assertIn("STAGED CREATE [cairn:projects/omega/omega-retry-reconcile-alt.md]", usr_m)
                return {
                    "action": "stage_kb_create",
                    "namespace": "personal",
                    "target_dir": "security",
                    "slug": "omega-retry-reconcile-private",
                    "title": "Omega Retry Reconcile Private Exposure",
                    "description": "Private omega retry reconcile posture",
                    "tags": ["omega", "retry"],
                    "body": "## Key Points\n\n- Private omega retry reconcile posture notes kept strictly in personal.",
                }
            if n == 7:
                self.assertIn("HOLD (anti-over-creation check)", usr_m)
                return {
                    "action": "stage_kb_create",
                    "namespace": "personal",
                    "target_dir": "security",
                    "slug": "omega-retry-reconcile-private",
                    "title": "Omega Retry Reconcile Private Exposure",
                    "description": "Private omega retry reconcile posture",
                    "tags": ["omega", "retry"],
                    "body": "## Key Points\n\n- Private omega retry reconcile posture notes kept strictly in personal.",
                    "confirm_new": True,
                }
            self.assertIn("STAGED CREATE [personal:security/omega-retry-reconcile-private.md]", usr_m)
            return {"action": "finish", "summary": "done"}

        res = compile_kb_agentic(
            conversation_text="Omega retry reconcile discussion.",
            project_cwd="/virtual/omega",
            vault=vi,
            llm=_CallbackNativeClient(_cb),
            session_date="2026-12-29",
            run_critic=False,
        )
        self.assertIn("cairn:projects/omega/omega-retry-reconcile-alt.md", res.changes)
        self.assertIn("personal:security/omega-retry-reconcile-private.md", res.changes)
        self.assertTrue(any(a["detail"].startswith("unread_canonical_required:") for a in res.actions_log))

    def test_cross_platform_tcp_bridge_windows_path_guards_and_scheduler(self):
        import unittest.mock as mock
        from kb_digest_core.agent_runtime import _call_unix_bridge
        from kb_digest_core.config import ensure_node_in_path

        # 1. Loopback TCP bridge fallback works identically to AF_UNIX (for Windows compatibility)
        bridge = _UnixJSONToolBridge(
            lambda name, params: {"text": f"echo:{name}:{params.get('x')}", "isError": False, "details": {"ok": True}},
            prefer_tcp=True,
        )
        try:
            self.assertTrue(bridge.sock_path.startswith("tcp://127.0.0.1:"))
            self.assertTrue(Path(bridge.sock_dir).is_dir())
            # Exercise the TCP RequestHandler directly + _call_unix_bridge framing (hermetic even when loopback connect is blocked)
            expected_port = int(bridge.sock_path.rsplit(":", 1)[1])

            class _KeepOpenBytesIO(io.BytesIO):
                def close(self) -> None:
                    self.flush()

            def _dispatch_to_handler(addr, timeout=None):
                del timeout
                self.assertEqual(addr, ("127.0.0.1", expected_port))
                conn_holder: dict[str, _KeepOpenBytesIO] = {}

                class _FakeTCPConn:
                    def __init__(self, payload: bytes):
                        self._r = _KeepOpenBytesIO(payload)
                        self._w = _KeepOpenBytesIO()
                    def makefile(self, mode: str, *_a, **_kw):
                        return self._r if "r" in mode else self._w
                    def sendall(self, out_bytes: bytes):
                        self._w.write(out_bytes)
                    def __enter__(self):
                        return self
                    def __exit__(self, *_a):
                        return False

                class _BridgedSock:
                    def sendall(self, data: bytes):
                        fake = _FakeTCPConn(data)
                        bridge._server.RequestHandlerClass(fake, ("127.0.0.1", 0), bridge._server)
                        conn_holder["w"] = fake._w
                    def recv(self, _n: int) -> bytes:
                        buf = conn_holder["w"]
                        data = buf.getvalue()
                        buf.seek(0)
                        buf.truncate(0)
                        return data
                    def __enter__(self):
                        return self
                    def __exit__(self, *_a):
                        return False

                return _BridgedSock()

            with mock.patch("kb_digest_core.agent_runtime.socket.create_connection", side_effect=_dispatch_to_handler):
                ok_rep = _call_unix_bridge(bridge.sock_path, bridge.token, "ping", {"x": 42})
                self.assertTrue(ok_rep["ok"])
                self.assertEqual(ok_rep["text"], "echo:ping:42")
                bad_rep = _call_unix_bridge(bridge.sock_path, "wrong-token", "ping", {"x": 1})
                self.assertFalse(bad_rep["ok"])
                self.assertEqual(bad_rep["text"], "unauthorized-bridge-call")
        finally:
            bridge.close()
        self.assertFalse(Path(bridge.sock_dir).exists())

        # 2. ensure_node_in_path uses os.pathsep cleanly and validate_safe_paths blocks root & home
        env_p = ensure_node_in_path()
        self.assertIn("PATH", env_p)
        if os.name != "nt":
            self.assertIn(":", env_p["PATH"])
        with tempfile.TemporaryDirectory() as td:
            st_dir = Path(td) / "state"
            with self.assertRaises(Deferred):
                validate_safe_paths(st_dir, DigestConfig(allowed_cwds=(Path(st_dir.resolve().anchor),), exact_cwds=()))
            with self.assertRaises(Deferred):
                validate_safe_paths(st_dir, DigestConfig(allowed_cwds=(Path.home(),), exact_cwds=()))

            # 3. Cross-platform `install --dry-run`: Windows schtasks, Linux cron/systemd & macOS LaunchAgent plist
            import plistlib

            repo_root = str(Path(__file__).resolve().parents[1])
            buf_win = io.StringIO()
            with mock.patch("kb_digest_core.cli.sys.platform", "win32"):
                with contextlib.redirect_stdout(buf_win):
                    self.assertEqual(cli_main(["--home", str(st_dir), "install", "--interval", "300", "--dry-run"]), 0)
            win_out = json.loads(buf_win.getvalue())
            self.assertEqual(win_out["platform"], "win32")
            self.assertEqual(win_out["command"][0], "schtasks")
            self.assertIn("5", win_out["command"])
            self.assertIn(f'PYTHONPATH={repo_root}', " ".join(win_out["command"]))

            buf_lin = io.StringIO()
            with mock.patch("kb_digest_core.cli.sys.platform", "linux"):
                with contextlib.redirect_stdout(buf_lin):
                    self.assertEqual(cli_main(["--home", str(st_dir), "install", "--interval", "600", "--dry-run"]), 0)
            lin_out = json.loads(buf_lin.getvalue())
            self.assertEqual(lin_out["platform"], "linux")
            self.assertIn("*/10 * * * *", lin_out["crontab"])
            self.assertIn(f'PYTHONPATH="{repo_root}"', lin_out["crontab"])
            self.assertEqual(lin_out["systemd_environment"], f"PYTHONPATH={repo_root}")

            buf_mac = io.StringIO()
            with mock.patch("kb_digest_core.cli.sys.platform", "darwin"):
                with contextlib.redirect_stdout(buf_mac):
                    self.assertEqual(
                        cli_main(["--home", str(st_dir), "install", "--plist", str(Path(td) / "test.plist"), "--interval", "300", "--dry-run"]),
                        0,
                    )
            plist_data = plistlib.loads(buf_mac.getvalue().encode("utf-8"))
            self.assertEqual(plist_data["EnvironmentVariables"]["PYTHONPATH"], repo_root)

    def test_standalone_kb_home_bundled_kb_tools_and_multi_agent_installer(self):
        import unittest.mock as mock
        from kb_digest_core import default_home_dir, default_kb_config_path
        from kb_digest_core.agents import (
            KB_SKILL_NAMES,
            build_default_kb_config,
            find_bundled_skills_dir,
            inspect_agent_skills,
            install_agent_skills,
            remove_agent_skills,
            sync_capability_targets,
            write_kb_config,
        )

        # 1. Default standalone home & env overrides (no ~/.claude fallback)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KB_DIGEST_HOME", None)
            os.environ.pop("KB_CONFIG_PATH", None)
            self.assertEqual(default_home_dir(), Path.home() / ".kb-digest")
            self.assertEqual(default_kb_config_path(), Path.home() / ".kb-digest" / "kb-config.json")
        with mock.patch.dict(os.environ, {"KB_DIGEST_HOME": "/tmp/custom-kbd", "KB_CONFIG_PATH": "/tmp/custom-kbc.json"}):
            self.assertEqual(default_home_dir(), Path("/tmp/custom-kbd"))
            self.assertEqual(default_kb_config_path(), Path("/tmp/custom-kbc.json"))

        # 2. Bundled kb-tools.py works standalone via KB_CONFIG_PATH (zero ~/.claude dependency)
        skills_src = find_bundled_skills_dir()
        self.assertIsNotNone(skills_src)
        assert skills_src is not None
        kb_tools = skills_src / "kb" / "scripts" / "kb-tools.py"
        self.assertTrue(kb_tools.is_file())
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            (roots["cairn"] / "index.md").write_text("# Cairn Index\n", encoding="utf-8")
            (roots["personal"] / "index.md").write_text("# Personal Index\n", encoding="utf-8")
            kbc_path = root / "kb-home" / "kb-config.json"
            write_kb_config(kbc_path, build_default_kb_config(root))
            child_env = {**os.environ, "KB_CONFIG_PATH": str(kbc_path)}
            for subcmd in (["config", "--validate"], ["config", "--paths"], ["doctor"]):
                proc = subprocess.run(
                    [sys.executable, "-B", "-W", "error", str(kb_tools), *subcmd],
                    env=child_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                parsed = json.loads(proc.stdout)
                if subcmd[0] == "doctor":
                    self.assertTrue(parsed["ok"])
                if subcmd == ["config", "--paths"]:
                    self.assertEqual(Path(parsed["cairn"]).resolve(), roots["cairn"].resolve())

            # 3. Multi-agent installer: copy mode (Windows-safe), conflict guard, symlink mode, remove & capability_targets sync
            copy_dir = root / "agent_copy_skills"
            unmanaged = copy_dir / "kb"
            unmanaged.mkdir(parents=True)
            (unmanaged / "keep.txt").write_text("user data", encoding="utf-8")
            rep_copy = install_agent_skills("codex", skills_src=skills_src, target_skills_dir=copy_dir, mode="copy")
            by_sk = {r["skill"]: r["status"] for r in rep_copy["skills"]}
            self.assertEqual(by_sk["kb"], "conflict")
            self.assertEqual(by_sk["kb-digest"], "installed")
            self.assertTrue((unmanaged / "keep.txt").is_file())
            insp_copy = inspect_agent_skills("codex", skills_src=skills_src, target_skills_dir=copy_dir)
            self.assertEqual(insp_copy["installed_count"], len(KB_SKILL_NAMES) - 1)
            rem_copy = remove_agent_skills("codex", skills_src=skills_src, target_skills_dir=copy_dir)
            rem_by = {r["skill"]: r["status"] for r in rem_copy["skills"]}
            self.assertEqual(rem_by["kb"], "skipped_unmanaged")
            self.assertEqual(rem_by["kb-digest"], "removed")
            self.assertTrue((unmanaged / "keep.txt").is_file())

            sym_dir = root / "agent_sym_skills"
            rep_sym = install_agent_skills("pi", skills_src=skills_src, target_skills_dir=sym_dir, mode="symlink")
            self.assertTrue(all(r["status"] == "installed" for r in rep_sym["skills"]))
            insp_sym = inspect_agent_skills("pi", skills_src=skills_src, target_skills_dir=sym_dir)
            self.assertEqual(insp_sym["installed_count"], len(KB_SKILL_NAMES))
            rem_sym = remove_agent_skills("pi", skills_src=skills_src, target_skills_dir=sym_dir)
            self.assertTrue(all(r["status"] == "removed" for r in rem_sym["skills"]))

            # capability_targets sync preserves custom entries and updates built-in entries
            custom_inst = root / "custom-AGENTS.md"
            merged_t = sync_capability_targets(kbc_path, ("codex",), extra_instruction_files=(custom_inst,))
            merged_paths = [m["path"] for m in merged_t]
            self.assertIn(str(Path.home() / ".codex/AGENTS.md"), merged_paths)
            self.assertIn(str(custom_inst), merged_paths)
            merged_t2 = sync_capability_targets(kbc_path, ("pi",))
            merged_paths2 = [m["path"] for m in merged_t2]
            self.assertIn(str(Path.home() / ".pi/agent/AGENTS.md"), merged_paths2)
            self.assertNotIn(str(Path.home() / ".codex/AGENTS.md"), merged_paths2)
            self.assertIn(str(custom_inst), merged_paths2)

    def test_setup_wizard_enable_disable_config_set_retry_and_readable_views(self):
        import unittest.mock as mock
        from kb_digest_core.ux import apply_config_set, parse_since_to_epoch, run_setup_wizard

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            code_dir = root / "code"
            code_dir.mkdir()
            home_dir = root / "kb_home"
            custom_skills_dst = root / "fake_skills"
            lines_out: list[str] = []

            # Scripted 6-step setup wizard using numbered choices (openai preset, shadow mode, from_now=True)
            answers = iter([
                str(root),                      # Vault path
                "2",                            # Preset: 2) openai
                "0", "https://example.invalid/v1",  # Custom endpoint URL
                "0", "TEST_DUMMY_ENV_NAME",     # Custom env var NAME (never a secret value!)
                "0", "gpt-test",                # Custom model ID
                "",                             # Thinking level: default (low for gpt-test)
                "0",                            # Install agents: 0) none
                "1,2",                          # Session sources: pi, codex
                str(code_dir),                  # Allowed cwd prefix
                "Test User",                    # Owner name
                "1,2",                          # Optional channels: tasks, weekly
                "y",                            # require_human_new_evidence
                "4",                            # Write mode: 4) shadow (1 is now full!)
                "y",                            # from_now
                "4", "1800", "9000",            # Trigger cadence: 4) custom (idle, max_age)
            ])
            with mock.patch.dict(os.environ, {"TEST_DUMMY_ENV_NAME": "placeholder-never-stored"}):
                setup_res = run_setup_wizard(
                    home_dir=home_dir,
                    input_fn=lambda _p: next(answers),
                    print_fn=lines_out.append,
                    detect_runtimes_fn=lambda _c: {"openai": {"available": True}},
                    detect_agents_fn=lambda: {"codex": {"present": True, "session_files": 2}},
                    legacy_kb_config_path=root / "no-legacy-kb.json",
                    legacy_config_path=root / "no-legacy-cfg.json",
                )
            self.assertEqual(setup_res["mode"], "shadow")
            self.assertEqual(setup_res["agent_runtime"], "openai")
            self.assertEqual(setup_res["agent_thinking"], "medium")
            loaded_s = load_config(home_dir / "config.json")
            self.assertEqual(loaded_s.agent_runtime, "openai")
            self.assertEqual(loaded_s.llm.for_stage("agent_digest").thinking, "medium")
            raw_cfg_txt = (home_dir / "config.json").read_text(encoding="utf-8")
            self.assertNotIn("placeholder-never-stored", raw_cfg_txt)
            self.assertTrue((home_dir / "kb-config.json").is_file())
            self.assertFalse(custom_skills_dst.exists())

            # disable -> run_background_once pauses cleanly with 0 LLM calls -> enable
            buf_dis = io.StringIO()
            with contextlib.redirect_stdout(buf_dis):
                self.assertEqual(cli_main(["--home", str(home_dir), "disable"]), 0)
            self.assertFalse(json.loads(buf_dis.getvalue())["enabled"])
            paused_run = run_background_once(
                state_dir=home_dir,
                cfg=load_config(home_dir / "config.json"),
                kb_roots=roots,
                llm_factory=lambda: (_ for _ in ()).throw(AssertionError("LLM must not be called when disabled")),
            )
            self.assertEqual(paused_run["status"], "paused")
            self.assertEqual(paused_run["reason"], "disabled-in-config")

            buf_en = io.StringIO()
            with contextlib.redirect_stdout(buf_en):
                self.assertEqual(cli_main(["--home", str(home_dir), "enable"]), 0)
            self.assertTrue(json.loads(buf_en.getvalue())["enabled"])

            # config set + config show (--text / --json)
            for k, v in (
                ("mode", "update-only"),
                ("channel.tasks", "off"),
                ("stage.critic.thinking", "high"),
                ("require_human_new_evidence", "off"),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli_main(["--home", str(home_dir), "config", "set", k, v]), 0)
            c_upd = load_config(home_dir / "config.json")
            self.assertEqual(c_upd.write_scope, ("cairn", "personal"))
            self.assertEqual(c_upd.create_scope, ())
            self.assertFalse(c_upd.channels.tasks)
            self.assertEqual(c_upd.llm.for_stage("critic").thinking, "high")
            self.assertFalse(c_upd.require_human_new_evidence)
            with self.assertRaises(Deferred):
                apply_config_set(c_upd, "allowed_cwds", str(Path.home()), state_dir=home_dir)

            buf_cfg_txt = io.StringIO()
            with contextlib.redirect_stdout(buf_cfg_txt):
                self.assertEqual(cli_main(["--home", str(home_dir), "config", "show", "--text"]), 0)
            self.assertIn("mode: update-only", buf_cfg_txt.getvalue())

            # Pause session via record_failure -> retry --all-paused clears it
            with Store(home_dir, write=True) as st:
                for _ in range(4):
                    st.record_failure(session_key="pi:broken-1", boundary="b1", error="boom", now=1000.0)
                self.assertEqual(st.is_backed_off("pi:broken-1", boundary="b1", now=1001.0), "paused-after-failures")
            buf_ret = io.StringIO()
            with contextlib.redirect_stdout(buf_ret):
                self.assertEqual(cli_main(["--home", str(home_dir), "retry", "--all-paused"]), 0)
            self.assertEqual(json.loads(buf_ret.getvalue())["reset"], ["pi:broken-1"])

            # Audit --since + --id + readable --text views for status / doctor / audit
            aud = MonthlyAuditStore(home_dir / "audit")
            now_ts = 1797500000.0
            aud.record_local_writes(
                batch_id="b-old",
                recorded_at=now_ts - 20 * 86400,
                trigger="local_auto_digest",
                session_key="pi:old",
                writes=[{"ref": "cairn:projects/demo/service.md", "channel": "kb", "created": False, "before": "a", "after": "b", "summary": "old change"}],
            )
            aud.record_local_writes(
                batch_id="b-new",
                recorded_at=now_ts - 3600,
                trigger="local_auto_digest",
                session_key="pi:new",
                writes=[{"ref": "cairn:projects/demo/service.md", "channel": "kb", "created": False, "before": "b", "after": "c", "summary": "new change"}],
            )
            self.assertEqual(len(aud.query(since=parse_since_to_epoch("7d", now=now_ts))), 1)
            buf_aud_id = io.StringIO()
            with contextlib.redirect_stdout(buf_aud_id):
                self.assertEqual(cli_main(["--home", str(home_dir), "audit", "--id", "1", "--json"]), 0)
            self.assertGreaterEqual(len(json.loads(buf_aud_id.getvalue())["rows"]), 1)

            buf_aud_txt = io.StringIO()
            with contextlib.redirect_stdout(buf_aud_txt):
                self.assertEqual(cli_main(["--home", str(home_dir), "audit", "--diff", "--text"]), 0)
            self.assertIn("KB Audit Trail", buf_aud_txt.getvalue())

            buf_st_txt = io.StringIO()
            with contextlib.redirect_stdout(buf_st_txt):
                self.assertEqual(cli_main(["--home", str(home_dir), "status", "--text"]), 0)
            self.assertIn("KB Digest Status: ACTIVE", buf_st_txt.getvalue())
            self.assertIn("Stage LLM Routing:", buf_st_txt.getvalue())
            self.assertIn("KB Digest:", buf_st_txt.getvalue())
            self.assertIn("Search (/kb):", buf_st_txt.getvalue())
            self.assertIn("On-Demand:", buf_st_txt.getvalue())

            buf_doc_txt = io.StringIO()
            with contextlib.redirect_stdout(buf_doc_txt):
                self.assertEqual(cli_main(["--home", str(home_dir), "doctor", "--plist", str(root / "none.plist"), "--text"]), 0)
            self.assertIn("KB Digest Doctor: HEALTHY", buf_doc_txt.getvalue())

            # today / yesterday parsing + status/audit activity counts + doctor skill conflict hint
            from dataclasses import replace as _dc_replace
            import time as _time
            import unittest.mock as mock

            cur_now = _time.time()
            today_ts = parse_since_to_epoch("today", now=cur_now)
            yest_ts = parse_since_to_epoch("yesterday", now=cur_now)
            self.assertGreater(today_ts, yest_ts)
            self.assertLessEqual(today_ts, cur_now)
            self.assertAlmostEqual(today_ts - yest_ts, 86400.0, delta=3700.0)

            aud.record_local_writes(
                batch_id="b-today",
                recorded_at=cur_now,
                trigger="local_auto_digest",
                session_key="pi:today",
                writes=[
                    {"ref": "cairn:projects/demo/new-doc.md", "channel": "kb", "created": True, "before": "", "after": "hello", "summary": "created today"},
                    {"ref": "cairn:projects/demo/service.md", "channel": "kb", "created": False, "before": "b", "after": "c", "summary": "updated today"},
                ],
            )
            buf_st_today_txt = io.StringIO()
            with contextlib.redirect_stdout(buf_st_today_txt):
                self.assertEqual(cli_main(["--home", str(home_dir), "status", "--text"]), 0)
            self.assertIn("Today:   1 created, 1 updated", buf_st_today_txt.getvalue())
            self.assertIn("Today's KB writes:", buf_st_today_txt.getvalue())

            buf_st_today_json = io.StringIO()
            with contextlib.redirect_stdout(buf_st_today_json):
                self.assertEqual(cli_main(["--home", str(home_dir), "status", "--json"]), 0)
            st_payload = json.loads(buf_st_today_json.getvalue())
            self.assertEqual(st_payload["activity"]["today"]["created"], 1)
            self.assertEqual(st_payload["activity"]["today"]["updated"], 1)

            buf_aud_today_txt = io.StringIO()
            with contextlib.redirect_stdout(buf_aud_today_txt):
                self.assertEqual(cli_main(["--home", str(home_dir), "audit", "--since", "today", "--text"]), 0)
            self.assertIn("(1 created, 1 updated)", buf_aud_today_txt.getvalue())

            # doctor flags conflict skills with --force guidance
            save_config(home_dir / "config.json", _dc_replace(load_config(home_dir / "config.json"), installed_agents=("claude",)))
            fake_insp = {
                "agent": "claude",
                "target_dir": str(root / "skills"),
                "installed_count": 0,
                "total_skills": 2,
                "skills": [{"skill": f"s{i}", "status": "conflict", "path": str(root / f"s{i}")} for i in range(2)],
            }
            buf_doc_conf = io.StringIO()
            with mock.patch("kb_digest_core.cli.inspect_agent_skills", return_value=fake_insp):
                with contextlib.redirect_stdout(buf_doc_conf):
                    self.assertEqual(cli_main(["--home", str(home_dir), "doctor", "--plist", str(root / "none.plist"), "--json"]), 0)
            doc_conf = json.loads(buf_doc_conf.getvalue())
            inst_chk = next(c for c in doc_conf["checks"] if c["check"] == "installed_agents")
            self.assertEqual(inst_chk["status"], "warn")
            self.assertEqual(inst_chk["detail"]["conflicts"], ["claude(2)"])
            self.assertIn("--force", inst_chk["next_step"])

    def test_setup_wizard_numbered_pi_model_discovery_and_provider_grouping(self):
        from kb_digest_core.ux import _parse_pi_list_models_output, run_setup_wizard

        raw_cli_out = (
            "\x1b[1mprovider   model                     context\x1b[0m\n"
            "--------   -----                     -------\n"
            "acme       deepseek-chat             128k\n"
            "acme       gemini-2.5-flash          1m\n"
            "openai/gpt-4o-mini\n"
            "acme       gemini-2.5-flash          1m\n"  # duplicate ignored
        )
        parsed = _parse_pi_list_models_output(raw_cli_out)
        self.assertEqual(parsed, ["acme/deepseek-chat", "acme/gemini-2.5-flash", "openai/gpt-4o-mini"])

        many_models = (
            ["acme/deepseek-chat", "acme/gemini-2.5-flash"]
            + [f"acme/m-{i}" for i in range(8)]
            + [f"openai/gpt-{i}" for i in range(8)]
            + [f"anthropic/claude-{i}" for i in range(7)]
        )
        self.assertEqual(len(many_models), 25)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_vault(root)
            code_dir = root / "code"
            code_dir.mkdir()
            home_dir = root / "kb_home"
            out_lines: list[str] = []
            answers = iter([
                str(root),      # Vault path
                "1",            # Preset: 1) pi
                "1",            # Provider: 1) acme
                "2",            # Model: 2) acme/gemini-2.5-flash
                "",             # Thinking level: default (medium for gemini-2.5-flash)
                "0",            # Install agents: 0) none
                "1",            # Scan sources: 1) pi
                str(code_dir),  # Allowed workspace prefixes
                "",             # Owner name
                "1,2",          # Optional channels: tasks, weekly
                "n",            # Human evidence gate
                "2",            # Write mode: 2) update-only (1 is now full!)
                "y",            # from_now
                "1",            # Trigger cadence: 1) standard
            ])
            res = run_setup_wizard(
                home_dir=home_dir,
                input_fn=lambda _p: next(answers),
                print_fn=out_lines.append,
                detect_runtimes_fn=lambda _c: {"pi": {"available": True}},
                detect_agents_fn=lambda: {"pi": {"present": True, "session_files": 5}},
                discover_pi_models_fn=lambda: many_models,
                legacy_kb_config_path=root / "none-kb.json",
                legacy_config_path=root / "none-cfg.json",
            )
            self.assertEqual(res["backend"], "pi-rpc")
            self.assertEqual(res["agent_runtime"], "pi")
            self.assertEqual(res["model"], "acme/gemini-2.5-flash")
            self.assertEqual(res["mode"], "update-only")
            saved = load_config(home_dir / "config.json")
            self.assertEqual(saved.llm.default_backend, "pi-rpc")
            self.assertEqual(saved.agent_runtime, "pi")
            self.assertEqual(saved.llm.default_model, "acme/gemini-2.5-flash")
            self.assertEqual(saved.write_scope, ("cairn", "personal"))
            self.assertEqual(saved.create_scope, ())
            joined = "\n".join(out_lines)
            self.assertIn("Digest Engine: LLM & Agent Runtime", joined)
            self.assertIn("installing skills into coding agents is Step 4", joined)
            self.assertIn("2) acme/gemini-2.5-flash", joined)

            # Pressing Enter through every Step 3/4/5 prompt yields an out-of-the-box `full` config!
            import unittest.mock as mock

            home_enter = root / "kb_home_enter"
            enter_answers = iter([str(root)] + [""] * 13)
            with mock.patch("kb_digest_core.ux.install_agent_skills", return_value={"agent": "pi", "skills": []}) as m_inst:
                with mock.patch("kb_digest_core.ux.sync_capability_targets", return_value=[]):
                    res_ent = run_setup_wizard(
                        home_dir=home_enter,
                        input_fn=lambda _p: next(enter_answers),
                        print_fn=lambda _s: None,
                        detect_runtimes_fn=lambda _c: {"pi": {"available": True}},
                        detect_agents_fn=lambda: {"pi": {"present": True, "session_files": 5}},
                        discover_pi_models_fn=lambda: many_models,
                        legacy_kb_config_path=root / "none-kb.json",
                        legacy_config_path=root / "none-cfg.json",
                    )
            m_inst.assert_called_once()
            self.assertEqual(res_ent["mode"], "full")
            self.assertEqual(res_ent["agent_runtime"], "pi")
            self.assertEqual(res_ent["agent_thinking"], "medium")
            self.assertEqual(res_ent["model"], "acme/gemini-2.5-flash")
            self.assertEqual(res_ent["installed_agents"], ["pi"])
            ent_cfg = load_config(home_enter / "config.json")
            self.assertEqual(ent_cfg.write_scope, ("cairn", "personal"))
            self.assertIsNone(ent_cfg.create_scope)

            # DeepSeek model auto-recommends `high` thinking level on Enter!
            home_ds = root / "kb_home_ds"
            ds_answers = iter([str(root)] + [""] * 13)
            with mock.patch("kb_digest_core.ux.install_agent_skills", return_value={"agent": "pi", "skills": []}):
                with mock.patch("kb_digest_core.ux.sync_capability_targets", return_value=[]):
                    res_ds = run_setup_wizard(
                        home_dir=home_ds,
                        input_fn=lambda _p: next(ds_answers),
                        print_fn=lambda _s: None,
                        detect_runtimes_fn=lambda _c: {"pi": {"available": True}},
                        detect_agents_fn=lambda: {"pi": {"present": True, "session_files": 5}},
                        discover_pi_models_fn=lambda: ["acme/deepseek-chat"],
                        legacy_kb_config_path=root / "none-kb.json",
                        legacy_config_path=root / "none-cfg.json",
                    )
            self.assertEqual(res_ds["model"], "acme/deepseek-chat")
            self.assertEqual(res_ds["agent_thinking"], "high")
            self.assertEqual(load_config(home_ds / "config.json").llm.for_stage("agent_digest").thinking, "high")

    def test_arrow_key_tui_select_and_multi_select_with_filter(self):
        from kb_digest_core.ux import _tui_multi_select, _tui_select

        # 1. Arrow-key navigation (`down`, `down`, `up`, `enter`)
        buf1 = io.StringIO()
        keys1 = iter(["down", "down", "up", "enter"])
        val1, custom1 = _tui_select(
            "Write mode",
            [("full", "all"), ("update-only", "no create"), ("personal", "priv"), ("shadow", "dry")],
            "full",
            allow_custom=True,
            read_key_fn=lambda: next(keys1),
            out_stream=buf1,
        )
        self.assertEqual((val1, custom1), ("update-only", False))
        self.assertIn("✓ Write mode: update-only", buf1.getvalue())

        # 2. `/` live substring filter on >10 items
        buf2 = io.StringIO()
        opts20 = [(f"prov/model-{i}", "") for i in range(19)] + [("acme/gemini-2.5-flash", "recommended")]
        keys2 = iter(["char:/", "char:f", "char:l", "char:a", "enter"])
        val2, custom2 = _tui_select(
            "Model",
            opts20,
            "prov/model-0",
            allow_custom=True,
            read_key_fn=lambda: next(keys2),
            out_stream=buf2,
        )
        self.assertEqual((val2, custom2), ("acme/gemini-2.5-flash", False))

        # 3. Navigating to `Custom...` returns ("", True)
        buf3 = io.StringIO()
        keys3 = iter(["down", "down", "enter"])
        val3, custom3 = _tui_select(
            "Endpoint",
            [("https://a", ""), ("https://b", "")],
            "https://a",
            allow_custom=True,
            read_key_fn=lambda: next(keys3),
            out_stream=buf3,
        )
        self.assertEqual((val3, custom3), ("", True))

        # 4. Multi-select Space toggle + `n` clear + `a` select all
        buf4 = io.StringIO()
        keys4 = iter(["space", "down", "down", "space", "enter"])
        picked = _tui_multi_select(
            "Agents",
            [("claude", ""), ("codex", ""), ("pi", ""), ("antigravity", "")],
            ("claude", "codex"),
            read_key_fn=lambda: next(keys4),
            out_stream=buf4,
        )
        self.assertEqual(picked, ("codex", "pi"))

        keys5 = iter(["char:n", "enter"])
        self.assertEqual(
            _tui_multi_select("Agents", [("a", ""), ("b", "")], ("a",), read_key_fn=lambda: next(keys5), out_stream=io.StringIO()),
            (),
        )
        keys6 = iter(["char:a", "enter"])
        self.assertEqual(
            _tui_multi_select("Agents", [("a", ""), ("b", "")], (), read_key_fn=lambda: next(keys6), out_stream=io.StringIO()),
            ("a", "b"),
        )

    def test_install_cli_shim_posix_and_windows_and_unmanaged_guard(self):
        import unittest.mock as mock
        from kb_digest_core.agents import CLI_SHIM_MARKER, install_cli_shim
        from kb_digest_core.ux import run_setup_wizard

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"

            # 1. POSIX shim installs cleanly and actually executes `--help`
            res_posix = install_cli_shim(bin_dir=bin_dir, python_bin=sys.executable, platform_nt=False)
            self.assertEqual(res_posix["status"], "installed")
            shim_path = Path(res_posix["path"])
            self.assertTrue(shim_path.is_file())
            self.assertTrue(os.access(shim_path, os.X_OK))
            proc = subprocess.run([str(shim_path), "--help"], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("kb-digest", proc.stdout)

            # Re-running updates our managed shim cleanly
            res_re = install_cli_shim(bin_dir=bin_dir, python_bin=sys.executable, platform_nt=False)
            self.assertEqual(res_re["status"], "installed")

            # Unmanaged binary without marker is NEVER overwritten
            shim_path.write_text("#!/bin/sh\necho user-custom\n", encoding="utf-8")
            res_skip = install_cli_shim(bin_dir=bin_dir, python_bin=sys.executable, platform_nt=False)
            self.assertEqual(res_skip["status"], "skipped_unmanaged")
            self.assertIn("user-custom", shim_path.read_text(encoding="utf-8"))

            # 2. Windows `.cmd` shim format
            win_bin = root / "win_bin"
            res_win = install_cli_shim(bin_dir=win_bin, python_bin=sys.executable, platform_nt=True)
            self.assertEqual(res_win["status"], "installed")
            win_shim = Path(res_win["path"])
            self.assertEqual(win_shim.name, "kb-digest.cmd")
            win_txt = win_shim.read_text(encoding="utf-8")
            self.assertIn("@echo off", win_txt)
            self.assertIn(f"REM {CLI_SHIM_MARKER}", win_txt)
            self.assertIn("PYTHONPATH=", win_txt)
            self.assertIn("-m kb_digest_core.cli %*", win_txt)

            # 3. Setup wizard prints full shim path + PATH tip when shim is NOT on PATH
            self._make_vault(root)
            code_dir = root / "code"
            code_dir.mkdir()
            home1 = root / "h1"
            out1: list[str] = []
            ans1 = iter([str(root)] + [""] * 12)
            with mock.patch("kb_digest_core.ux.shutil.which", return_value=None):
                with mock.patch("kb_digest_core.ux.install_agent_skills", return_value={"agent": "pi", "skills": []}):
                    with mock.patch("kb_digest_core.ux.sync_capability_targets", return_value=[]):
                        r1 = run_setup_wizard(
                            home_dir=home1,
                            input_fn=lambda _p: next(ans1),
                            print_fn=out1.append,
                            detect_runtimes_fn=lambda _c: {"pi": {"available": True}},
                            detect_agents_fn=lambda: {"pi": {"present": True, "session_files": 1}},
                            discover_pi_models_fn=lambda: ["acme/gemini-2.5-flash"],
                            install_cli_shim_fn=lambda: {
                                "status": "installed",
                                "path": "/custom/bin/kb-digest",
                                "bin_dir": "/custom/bin",
                                "on_path": False,
                            },
                            legacy_kb_config_path=root / "no-kb.json",
                            legacy_config_path=root / "no-cfg.json",
                        )
            self.assertEqual(r1["cli_shim"]["path"], "/custom/bin/kb-digest")
            txt1 = "\n".join(out1)
            self.assertIn("1. /custom/bin/kb-digest doctor", txt1)
            self.assertIn("export PATH=", txt1)

    def test_universal_matchers_without_ticket_regex_bias(self):
        from kb_digest_core.agent_digest import _STD_SLUG_PREFIX_RE, _TICKET_SLUG_RE
        from kb_digest_core.kb_compiler import _SECURITY_HINT_RE
        from kb_digest_core.sources.antigravity import _WIN_ABS_DIR_RE
        from kb_digest_core.trajectory_compiler import compile_trajectory_channel

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_root = root / "personal"
            c_root = root / "cairn"
            (p_root / "tasks").mkdir(parents=True)
            (c_root / "contacts").mkdir(parents=True)

            # 1. Technical tokens like UTF-8 / SHA-256 do NOT collide as ticket IDs; explicit match_keys preserved;
            #    GitLab MR and Azure DevOps PR URLs match existing tasks deterministically.
            diffs = compile_task_channel(
                task_events=[
                    {"op": "create", "title": "Fix UTF-8 and SHA-256 validation", "status": "todo", "progress": "p1", "next": "n1"},
                    {"op": "create", "title": "Upgrade SHA-256 hashing", "status": "todo", "progress": "p2", "next": "n2"},
                    {"op": "create", "match_key": "PROJ-5091", "title": "Ticket A", "status": "todo", "evidence": "https://gitlab.example/org/repo/-/merge_requests/42"},
                    {"op": "create", "match_key": "INC001234", "title": "Incident B", "status": "todo", "evidence": "https://dev.azure.com/org/proj/_git/repo/pullrequest/99"},
                    {"op": "create", "match_key": "gh-822", "title": "GitHub C", "status": "todo"},
                ],
                personal_root=p_root,
                session_date="2026-12-29",
            )
            active_txt = diffs[0].after
            (p_root / "tasks" / "active.md").write_text(active_txt, encoding="utf-8")
            self.assertNotIn("- [ ] UTF-8 ", active_txt)
            self.assertNotIn("- [ ] SHA-256 ", active_txt)
            self.assertIn("- [ ] fix-utf-8-and-sha-256-validation ", active_txt)
            self.assertIn("- [ ] upgrade-sha-256-hashing ", active_txt)
            self.assertIn("- [ ] PROJ-5091 ", active_txt)
            self.assertIn("- [ ] INC001234 ", active_txt)
            self.assertIn("- [ ] gh-822 ", active_txt)

            upd_diffs = compile_task_channel(
                task_events=[
                    {"op": "update", "title": "Follow-up https://gitlab.example/org/repo/-/merge_requests/42", "status": "waiting_review", "progress": "reviewed"},
                    {"op": "update", "title": "Follow-up https://dev.azure.com/org/proj/_git/repo/pullrequest/99", "status": "in_progress", "progress": "rebased"},
                ],
                personal_root=p_root,
                session_date="2026-12-29",
            )
            self.assertEqual(set(upd_diffs[0].events_applied), {"update:PROJ-5091", "update:INC001234"})

            # 2. Chinese full contact names accepted while single-word English nickname & email rejected
            traj_diffs = compile_trajectory_channel(
                trajectory_signals={
                    "contact_signals": [{
                        "area_slug": "billing",
                        "area_title": "Billing",
                        "contacts": ["张三", "李小明", "bob", "a@b.com", "Alice Smith"],
                        "scope": "billing API",
                    }]
                },
                kb_written_refs=[],
                personal_root=p_root,
                cairn_root=c_root,
                session_date="2026-12-29",
                enable_weekly=False,
                enable_learning_profile=False,
                enable_contacts=True,
            )
            self.assertEqual(len(traj_diffs), 1)
            c_txt = traj_diffs[0].after
            self.assertIn("张三", c_txt)
            self.assertIn("李小明", c_txt)
            self.assertIn("Alice Smith", c_txt)
            self.assertNotIn("bob", c_txt)
            self.assertNotIn("a@b.com", c_txt)

        # 3. _STD_SLUG_PREFIX_RE exempts standard prefixes from ticket-splinter HOLD
        self.assertFalse(bool(_TICKET_SLUG_RE.match("sha-256-prefix-hash") and not _STD_SLUG_PREFIX_RE.match("sha-256-prefix-hash")))
        self.assertTrue(bool(_TICKET_SLUG_RE.match("proj-1234-fix") and not _STD_SLUG_PREFIX_RE.match("proj-1234-fix")))

        # 4. _SECURITY_HINT_RE matches Chinese security keywords
        self.assertIsNotNone(_SECURITY_HINT_RE.search("存在越权漏洞"))

        # 5. _WIN_ABS_DIR_RE matches Windows paths
        m_win = _WIN_ABS_DIR_RE.search('Working dir: "C:\\Users\\dev\\code\\app"')
        self.assertIsNotNone(m_win)
        self.assertEqual(m_win.group(1), r"C:\Users\dev\code\app")

    def test_unified_search_and_digest_shared_runner_and_native_phase_switch(self):
        from kb_digest_core.agent_digest import AGENT_DIGEST_TOOL_REGISTRY
        from kb_digest_core.agent_runtime import AgentRuntimeRun
        from kb_digest_core.tool_protocol import (
            LIST_FOLDER_TOOL_SPEC,
            READ_ARTICLE_TOOL_SPEC,
            SEARCH_IN_KB_TOOL_SPEC,
            SEARCH_TOOL_REGISTRY,
        )

        # 1. Shared ToolSpec identity & strict JSON schemas across search and digest
        for name, canonical in (
            ("list_folder", LIST_FOLDER_TOOL_SPEC),
            ("search_in_kb", SEARCH_IN_KB_TOOL_SPEC),
            ("read_article", READ_ARTICLE_TOOL_SPEC),
        ):
            self.assertIs(SEARCH_TOOL_REGISTRY._specs[name], canonical)
            self.assertIs(AGENT_DIGEST_TOOL_REGISTRY._specs[name], canonical)

        lf_schema = LIST_FOLDER_TOOL_SPEC.to_json_schema()
        self.assertIn("oneOf", lf_schema["parameters"]["properties"]["folders"]["items"])
        self.assertIn("oneOf", lf_schema["parameters"]["properties"]["offset"])
        fin_schema = SEARCH_TOOL_REGISTRY._specs["finish"].to_json_schema()
        self.assertEqual(
            set(fin_schema["parameters"]["properties"]["matches"]["items"]["properties"].keys()),
            {"ref", "reason"},
        )

        # 2. Mock native AgentRuntime driving kb_search through fast-exit, Phase 1->2 delta, Phase-2 guard, and step-cap
        class _ScriptedNativeRuntime:
            name = "mock-native"
            native_tools = True

            def __init__(self, script_fn):
                self._script_fn = script_fn
                self.seen_system_prompt = ""
                self.seen_initial_message = ""
                self.seen_schemas = []

            def is_available(self) -> bool:
                return True

            def run_tool_session(
                self,
                *,
                stage: str,
                system_prompt: str,
                initial_message: str,
                tool_schemas: list[dict],
                tool_executor,
                max_turns: int = 12,
                deadline_seconds: float = 600.0,
            ) -> AgentRuntimeRun:
                self.seen_system_prompt = system_prompt
                self.seen_initial_message = initial_message
                self.seen_schemas = tool_schemas
                turns, calls = self._script_fn(tool_executor)
                return AgentRuntimeRun(
                    runtime=self.name,
                    turns=turns,
                    tool_calls=calls,
                    usage={"input": 100, "output": 20, "cacheRead": 60, "cacheWrite": 0},
                    final_text="",
                    aborted=False,
                    stop_reason="finish",
                )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            (roots["cairn"] / "patterns/backend").mkdir(parents=True)
            (roots["cairn"] / "projects/misc").mkdir(parents=True)
            (roots["cairn"] / "patterns/backend/upsert-race.md").write_text(
                '---\ntitle: "Upsert Race"\ndescription: "Use atomic unique constraint"\ntags: [sql, race]\n---\n\n'
                "# Upsert Race\n\nUse an atomic unique constraint or upsert to avoid race conditions.\n",
                encoding="utf-8",
            )
            (roots["cairn"] / "projects/misc/deep-delta.md").write_text(
                '---\ntitle: "Deep Delta"\ndescription: "General note"\ntags: [misc]\n---\n\n'
                "# Deep Delta\n\n" + ("Filler. " * 180) + "\n\n### Special\n\nToken `XYZZY_NATIVE_42` lives here.\n",
                encoding="utf-8",
            )
            for i in range(155):
                (roots["cairn"] / "projects/misc" / f"f-{i:03d}.md").write_text(
                    f'---\ntitle: "F {i}"\ndescription: "Note {i}"\ntags: [filler]\n---\n\n# F {i}\n\nFiller {i}.\n',
                    encoding="utf-8",
                )
            vi = VaultIndex(roots)
            dummy_llm = CallableLLMClient(lambda _s, _sys, _u: {})

            # 2a. Fast-exit in mode=rerank (0 matches, out of KB)
            rt_fast_rr = _ScriptedNativeRuntime(
                lambda ex: (1, 1) if ex("finish", {"has_relevant_match": False, "matches": []})["terminate"] else (1, 1)
            )
            res_rr = kb_search(vi, "Rust tokio async runtime", mode="rerank", llm=dummy_llm, runtime=rt_fast_rr)
            self.assertIn("native tool calling", rt_fast_rr.seen_system_prompt)
            self.assertEqual([s["name"] for s in rt_fast_rr.seen_schemas], ["list_folder", "search_in_kb", "read_article", "finish"])
            self.assertTrue(res_rr["telemetry"]["native_tools"])
            self.assertEqual(res_rr["telemetry"]["runtime"], "mock-native")
            self.assertEqual(res_rr["telemetry"]["stop_reason"], "fast_exit_no_match")
            self.assertEqual(res_rr["llm_calls"], 1)

            # 2b. Fast-exit in mode=answer with grounded citation
            def ans_fast(ex):
                o1 = ex("read_article", {"refs": ["cairn:patterns/backend/upsert-race.md"]})
                self.assertFalse(o1["terminate"])
                o2 = ex("finish", {
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:patterns/backend/upsert-race.md", "reason": "Exact"}],
                    "answer": "使用唯一约束或原子 upsert [cairn:patterns/backend/upsert-race.md]。",
                    "answer_sufficient": True,
                    "citations": ["cairn:patterns/backend/upsert-race.md"],
                })
                self.assertTrue(o2["terminate"])
                return 2, 2

            rt_fast_ans = _ScriptedNativeRuntime(ans_fast)
            res_ans = kb_search(vi, "Upsert Race", mode="answer", llm=dummy_llm, runtime=rt_fast_ans)
            self.assertTrue(res_ans["answer_sufficient"])
            self.assertEqual(res_ans["citations"], ["cairn:patterns/backend/upsert-race.md"])
            self.assertEqual(res_ans["telemetry"]["stop_reason"], "fast_exit_grounded")
            self.assertEqual(res_ans["telemetry"]["native_tools"], True)
            self.assertEqual(res_ans["llm_calls"], 2)

            # 2c. Same-session Phase 1 -> Phase 2 BM25F delta + Phase-2 list_folder rejection
            def p1_to_p2(ex):
                o1 = ex("finish", {"has_relevant_match": False, "matches": []})
                self.assertFalse(o1["terminate"])
                self.assertIn("PHASE 2: ORTHOGONAL LEXICAL BM25F DELTA", o1["text"])
                self.assertIn("cairn:projects/misc/deep-delta.md", o1["text"])
                # Disallowed Phase-2 list_folder MUST fail schema guard and increment schema_repairs
                o_bad = ex("list_folder", {"folders": ["cairn:projects/misc"]})
                self.assertTrue(o_bad["isError"])
                self.assertFalse(o_bad["terminate"])
                self.assertIn("SCHEMA VALIDATION ERROR", o_bad["text"])
                o_rd = ex("read_article", {"refs": ["cairn:projects/misc/deep-delta.md"], "focus": "XYZZY_NATIVE_42"})
                self.assertFalse(o_rd["isError"])
                self.assertIn("XYZZY_NATIVE_42", o_rd["text"])
                o_fin = ex("finish", {
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:projects/misc/deep-delta.md", "reason": "Phase 2 delta"}],
                })
                self.assertTrue(o_fin["terminate"])
                return 4, 4

            rt_delta = _ScriptedNativeRuntime(p1_to_p2)
            res_delta = kb_search(vi, "XYZZY_NATIVE_42", mode="rerank", llm=dummy_llm, runtime=rt_delta)
            self.assertEqual(res_delta["telemetry"]["stop_reason"], "phase2_finish")
            self.assertEqual(res_delta["telemetry"]["schema_repairs"], 1)
            self.assertEqual(res_delta["telemetry"]["bm25_delta_promoted"], ["cairn:projects/misc/deep-delta.md"])
            self.assertEqual(res_delta["hits"][0]["ref"], "cairn:projects/misc/deep-delta.md")

            # 2d. Phase 1 step-cap triggers seamless transition into Phase 2
            def step_cap_p1(ex):
                o1 = ex("list_folder", {"folders": ["cairn:patterns/backend"]})
                self.assertFalse(o1["terminate"])
                self.assertIn("PHASE 2: ORTHOGONAL LEXICAL BM25F DELTA", o1["text"])
                o2 = ex("finish", {
                    "has_relevant_match": True,
                    "matches": [{"ref": "cairn:projects/misc/deep-delta.md", "reason": "After p1 step cap"}],
                })
                self.assertTrue(o2["terminate"])
                return 2, 2

            rt_cap = _ScriptedNativeRuntime(step_cap_p1)
            res_cap = kb_search(
                vi,
                "XYZZY_NATIVE_42",
                mode="rerank",
                llm=dummy_llm,
                runtime=rt_cap,
                budgets=SearchBudgets(phase1_max_steps=1, phase2_max_steps=2),
            )
            self.assertEqual(res_cap["telemetry"]["stop_reason"], "phase2_finish")
            self.assertEqual(res_cap["hits"][0]["ref"], "cairn:projects/misc/deep-delta.md")

            # 3. CLI `--agent-runtime openai` flag accepted and forwarded (`json-loop` retired)
            from unittest.mock import patch
            captured = {}

            def fake_kb_search(*args, **kwargs):
                captured.update(kwargs)
                return {"query": args[1], "mode": "fast", "hits": []}

            state_dir = root / "state"
            buf = io.StringIO()
            with patch("kb_digest_core.cli.kb_search", side_effect=fake_kb_search), contextlib.redirect_stdout(buf):
                rc = cli_main([
                    "--state-dir", str(state_dir),
                    "search", "Upsert Race",
                    "--mode", "fast",
                    "--agent-runtime", "openai",
                    "--vault-dir", str(root),
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(captured.get("runtime"), "openai")

    def test_v1_to_v2_auto_migration_retired_skill_prune_sync_and_tidy(self):
        import subprocess
        from kb_digest_core.agents import (
            KB_SKILL_NAMES,
            MANAGED_MARKER,
            RETIRED_KB_SKILL_NAMES,
            find_bundled_skills_dir,
            install_agent_skills,
            migrate_kb_config_v1_to_v2,
        )
        from kb_digest_core.maintenance import sync_cairn_kb, tidy_kb
        from kb_digest_core.ux import run_setup_wizard

        self.assertEqual(KB_SKILL_NAMES, ("kb", "kb-digest"))
        self.assertEqual(RETIRED_KB_SKILL_NAMES, ("kb-setup", "kb-sync", "kb-tidy"))
        skills_src = find_bundled_skills_dir()
        assert skills_src is not None
        for retired in RETIRED_KB_SKILL_NAMES:
            self.assertFalse((skills_src / retired).exists())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Auto v1 -> v2 migration during run_setup_wizard (common/kb -> cairn, backup, tasks skip_dir)
            vault = root / "vault"
            (vault / "kb").mkdir(parents=True)
            (vault / "personal").mkdir(parents=True)
            (vault / "kb" / "index.md").write_text("# Cairn\n", encoding="utf-8")
            (vault / "kb" / "log.md").write_text("# Log\n", encoding="utf-8")
            (vault / "personal" / "index.md").write_text("# Personal\n", encoding="utf-8")
            (vault / "personal" / "log.md").write_text("# Log\n", encoding="utf-8")
            home_dir = root / "home"
            home_dir.mkdir(parents=True)
            v1_cfg = {
                "version": 1,
                "vault_path": str(vault),
                "namespaces": {
                    "common": {"label": "Common Knowledge", "path": "kb", "description": "Common knowledge"},
                    "personal": {"label": "Personal", "path": "personal", "skip_dirs": ["raw"]},
                },
            }
            kb_cfg = home_dir / "kb-config.json"
            kb_cfg.write_text(json.dumps(v1_cfg), encoding="utf-8")

            answers = iter(["2", "0", "https://example.invalid/v1", "0", "TEST_ENV", "0", "gpt-test", "", "0", "1", str(root / "code"), "User", "1", "n", "1", "y", "1"])
            (root / "code").mkdir()
            res = run_setup_wizard(
                home_dir=home_dir,
                input_fn=lambda _p: next(answers),
                print_fn=lambda _s: None,
                detect_runtimes_fn=lambda _c: {"openai": {"available": True}},
                detect_agents_fn=lambda: {"pi": {"present": True, "session_files": 0}},
                legacy_kb_config_path=root / "none-kb.json",
                legacy_config_path=root / "none-cfg.json",
            )
            self.assertTrue(res["kb_config_migration"]["migrated"])
            self.assertTrue((home_dir / "kb-config.json.v1.bak").is_file())
            self.assertTrue((vault / "cairn").is_dir())
            self.assertFalse((vault / "kb").exists())
            migrated_json = json.loads(kb_cfg.read_text(encoding="utf-8"))
            self.assertEqual(migrated_json["version"], 2)
            self.assertIn("cairn", migrated_json["namespaces"])
            self.assertNotIn("common", migrated_json["namespaces"])
            self.assertIn("tasks", migrated_json["namespaces"]["personal"]["skip_dirs"])
            # Idempotent re-run
            self.assertTrue(migrate_kb_config_v1_to_v2(kb_cfg)["already_current"])

            # 2. install_agent_skills prunes managed retired skills but leaves unmanaged user dir intact
            dst_skills = root / "agent_skills"
            managed_retired = dst_skills / "kb-setup"
            managed_retired.mkdir(parents=True)
            (managed_retired / MANAGED_MARKER).write_text(json.dumps({"managed_by": "kb-digest-core", "skill": "kb-setup"}), encoding="utf-8")
            unmanaged_retired = dst_skills / "kb-sync"
            unmanaged_retired.mkdir(parents=True)
            (unmanaged_retired / "custom.txt").write_text("keep me", encoding="utf-8")
            rep = install_agent_skills("codex", skills_src=skills_src, target_skills_dir=dst_skills, mode="copy")
            pruned_map = {p["skill"]: p["status"] for p in rep["pruned_retired"]}
            self.assertEqual(pruned_map["kb-setup"], "removed")
            self.assertEqual(pruned_map["kb-sync"], "skipped_unmanaged")
            self.assertFalse(managed_retired.exists())
            self.assertTrue((unmanaged_retired / "custom.txt").is_file())

            # 3. sync_cairn_kb: setup_required -> --remote -> clean push -> confident & uncertain conflict merges
            cairn_a = vault / "cairn"
            req = sync_cairn_kb(cairn_root=cairn_a, kb_config_path=kb_cfg)
            self.assertEqual(req["status"], "setup_required")

            bare = root / "remote.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
            def _git(cwd: Path, *args: str) -> None:
                subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)

            # Seed remote via cairn_a using on-demand --remote
            (cairn_a / "topic.md").write_text("---\ntitle: Topic\ndescription: Desc\ntags: [a]\nsources: []\nupdated: 2026-12-01\n---\n\nLine base\n", encoding="utf-8")
            _git(cairn_a, "init", "-b", "main")
            _git(cairn_a, "config", "user.email", "a@example.com")
            _git(cairn_a, "config", "user.name", "Alice")
            _git(cairn_a, "add", ".")
            _git(cairn_a, "commit", "-m", "initial")
            synced1 = sync_cairn_kb(cairn_root=cairn_a, kb_config_path=kb_cfg, remote_url=str(bare))
            self.assertEqual(synced1["status"], "synced")
            self.assertTrue(synced1["pushed"])
            self.assertEqual(json.loads(kb_cfg.read_text(encoding="utf-8"))["namespaces"]["cairn"]["git_remote"], str(bare))

            # Clone peer B, create divergent edits on topic.md
            peer_b = root / "peer_b"
            subprocess.run(["git", "clone", str(bare), str(peer_b)], check=True, capture_output=True)
            _git(peer_b, "config", "user.email", "b@example.com")
            _git(peer_b, "config", "user.name", "Bob")
            (peer_b / "topic.md").write_text("---\ntitle: Topic\ndescription: Desc\ntags: [a, b]\nsources: []\nupdated: 2026-12-02\n---\n\nLine from Bob\n", encoding="utf-8")
            _git(peer_b, "add", ".")
            _git(peer_b, "commit", "-m", "bob edit")
            _git(peer_b, "push", "origin", "main")

            (cairn_a / "topic.md").write_text("---\ntitle: Topic\ndescription: Desc\ntags: [a, c]\nsources: []\nupdated: 2026-12-03\n---\n\nLine from Alice\n", encoding="utf-8")
            _git(cairn_a, "add", ".")
            _git(cairn_a, "commit", "-m", "alice edit")

            # Confident LLM merge resolves rebase & pushes
            confident_llm = CallableLLMClient(lambda _st, _sys, _usr: {
                "confidence": "confident",
                "merged_content": "---\ntitle: Topic\ndescription: Desc\ntags: [a, b, c]\nsources: []\nupdated: 2026-12-03\n---\n\nLine from Bob\nLine from Alice\n",
                "summary": "merged both lines",
            })
            synced2 = sync_cairn_kb(cairn_root=cairn_a, kb_config_path=kb_cfg, llm=confident_llm)
            self.assertEqual(synced2["status"], "synced")
            self.assertEqual(len(synced2["resolved_conflicts"]), 1)
            self.assertIn("Line from Bob", (cairn_a / "topic.md").read_text(encoding="utf-8"))
            self.assertIn("Line from Alice", (cairn_a / "topic.md").read_text(encoding="utf-8"))

            # Uncertain conflict leaves rebase paused cleanly for human resolution
            _git(peer_b, "pull", "--rebase", "origin", "main")
            (peer_b / "topic.md").write_text("Peer version X\n", encoding="utf-8")
            _git(peer_b, "add", ".")
            _git(peer_b, "commit", "-m", "peer x")
            _git(peer_b, "push", "origin", "main")
            (cairn_a / "topic.md").write_text("Local version Y\n", encoding="utf-8")
            _git(cairn_a, "add", ".")
            _git(cairn_a, "commit", "-m", "local y")
            uncertain_llm = CallableLLMClient(lambda _st, _sys, _usr: {
                "confidence": "uncertain",
                "merged_content": "Local version Y\n",
                "summary": "direct contradiction",
            })
            conf_res = sync_cairn_kb(cairn_root=cairn_a, kb_config_path=kb_cfg, llm=uncertain_llm)
            self.assertEqual(conf_res["status"], "conflict")
            self.assertEqual(len(conf_res["unresolved"]), 1)
            _git(cairn_a, "rebase", "--abort")

            # Branch mismatch & detached HEAD guards run before mutating remote/config
            mm_res = sync_cairn_kb(cairn_root=cairn_a, kb_config_path=kb_cfg, branch="other-branch", dry_run=True)
            self.assertEqual(mm_res["status"], "branch_mismatch")
            _git(cairn_a, "checkout", "--detach", "main")
            det_res = sync_cairn_kb(cairn_root=cairn_a, kb_config_path=kb_cfg, branch="main", dry_run=True)
            self.assertEqual(det_res["status"], "detached_head")
            _git(cairn_a, "checkout", "main")

            # 4. tidy_kb: dry-run + deep semantic review + auto-fix index drift
            roots_map = {"cairn": cairn_a, "personal": vault / "personal"}
            tidy_dry = tidy_kb(kb_config_path=kb_cfg, kb_roots=roots_map, scope="cairn", dry_run=True, deep=True,
                               llm=CallableLLMClient(lambda _st, _sys, _usr: {"duplicates": [], "contradictions": [], "miscategorized": []}))
            self.assertEqual(tidy_dry["status"], "ok")
            self.assertEqual(tidy_dry["auto_fixed"], [])
            self.assertIn("duplicates", tidy_dry["semantic_review"])
            tidy_fix = tidy_kb(kb_config_path=kb_cfg, kb_roots=roots_map, scope="cairn", dry_run=False, deep=False)
            self.assertEqual(tidy_fix["status"], "ok")

    def test_stable_python_executable_and_accurate_due_queue_status(self):
        import plistlib
        import time
        import unittest.mock as mock
        from kb_digest_core.agents import install_cli_shim, stable_python_executable
        from kb_digest_core.cli import _scheduler_status
        from kb_digest_core.pipeline import policy_version
        from kb_digest_core.sources import load_snapshot, read_pi_header

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Fake Homebrew prefix layout (python@3.14 as default + python@3.12 secondary + .venv symlink)
            hb = root / "homebrew"
            c314 = hb / "Cellar" / "python@3.14" / "3.14.6" / "Frameworks" / "Python.framework" / "Versions" / "3.14" / "bin" / "python3.14"
            c314.parent.mkdir(parents=True)
            c314.write_text("#!/bin/sh\n", encoding="utf-8")
            opt314 = hb / "opt" / "python@3.14" / "bin" / "python3.14"
            opt314.parent.mkdir(parents=True)
            opt314.symlink_to(c314)
            bin3 = hb / "bin" / "python3"
            bin3.parent.mkdir(parents=True)
            bin3.symlink_to(c314)

            c312 = hb / "Cellar" / "python@3.12" / "3.12.9" / "bin" / "python3.12"
            c312.parent.mkdir(parents=True)
            c312.write_text("#!/bin/sh\n", encoding="utf-8")
            opt312 = hb / "opt" / "python@3.12" / "bin" / "python3.12"
            opt312.parent.mkdir(parents=True)
            opt312.symlink_to(c312)

            venv_py = root / ".venv" / "bin" / "python"
            venv_py.parent.mkdir(parents=True)
            venv_py.symlink_to(c314)

            self.assertEqual(stable_python_executable(str(c314)), str(bin3))
            self.assertEqual(stable_python_executable(str(opt314)), str(bin3))
            self.assertEqual(stable_python_executable(str(c312)), str(opt312))
            self.assertEqual(stable_python_executable(str(opt312)), str(opt312))
            self.assertEqual(stable_python_executable(str(venv_py)), str(venv_py))

            shim_dir = root / "shim_bin"
            res_shim = install_cli_shim(bin_dir=shim_dir, python_bin=str(c314), platform_nt=False)
            self.assertEqual(res_shim["status"], "installed")
            shim_txt = Path(res_shim["path"]).read_text(encoding="utf-8")
            self.assertIn(str(bin3), shim_txt)
            self.assertNotIn("/Cellar/", shim_txt)

            # _scheduler_status flags Cellar python paths in existing macOS plists
            if sys.platform == "darwin":
                plist_p = root / "test.plist"
                plist_p.write_bytes(plistlib.dumps({
                    "Label": "local.kb-auto-digest",
                    "ProgramArguments": [str(c314), "-B", "-m", "kb_digest_core.cli", "run", "--once"],
                }))
                with mock.patch("kb_digest_core.cli.subprocess.run") as m_run:
                    m_run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
                    sc = _scheduler_status(plist_p)
                self.assertEqual(sc["status"], "warn")
                self.assertEqual(sc["cellar_python"], str(c314))
                self.assertIn("Cellar", sc["summary"])

            # 2. Accurate `due` queue classification across 5 idle Pi sessions
            self._make_vault(root)
            code_dir = root / "code" / "repo"
            code_dir.mkdir(parents=True)
            pi_dir = root / "pi"
            pi_dir.mkdir()
            old_ts = time.time() - 7200.0

            def _write_pi(sid: str, turns: int) -> Path:
                fp = pi_dir / f"{sid}.jsonl"
                lines = [json.dumps({"type": "session", "version": 3, "id": sid, "cwd": str(code_dir)})]
                parent = None
                for i in range(1, turns + 1):
                    uid = f"u{i}"
                    aid = f"a{i}"
                    lines.append(json.dumps({
                        "type": "message",
                        "id": uid,
                        "parentId": parent,
                        "timestamp": f"2026-12-18T10:{i:02d}:00Z",
                        "message": {"role": "user", "content": f"question {i} for {sid}"},
                    }))
                    lines.append(json.dumps({
                        "type": "message",
                        "id": aid,
                        "parentId": uid,
                        "timestamp": f"2026-12-18T10:{i:02d}:30Z",
                        "message": {"role": "assistant", "stopReason": "stop", "content": f"answer {i} for {sid}"},
                    }))
                    parent = aid
                fp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.utime(fp, (old_ts, old_ts))
                return fp

            _write_pi("s-new", 1)
            p_fast = _write_pi("s-done-fast", 1)
            p_legacy = _write_pi("s-done-legacy", 1)
            p_partial = _write_pi("s-partial", 2)
            p_paused = _write_pi("s-paused", 1)

            kbc = root / "kb-config.json"
            kbc.write_text(json.dumps({
                "version": 2,
                "vault_path": str(root),
                "namespaces": {"cairn": {"path": "cairn"}, "personal": {"path": "personal"}},
            }), encoding="utf-8")
            state_dir = root / "state"
            cfg = DigestConfig(
                idle_seconds=3600,
                max_age_seconds=18000,
                allowed_cwds=(root / "code",),
                exact_cwds=(),
                write_scope=("cairn", "personal"),
                update_kb_index=False,
                kb_config_path=kbc,
                sources=SourcesConfig(enabled=("pi",), pi_sessions=pi_dir),
                llm=LLMConfig(default_backend="openai-compat", default_model="gpt-test"),
            )
            save_config(state_dir / "config.json", cfg)
            ver = policy_version(cfg)

            with Store(state_dir, write=True) as st:
                for p, mode in ((p_fast, "fast"), (p_legacy, "legacy"), (p_partial, "partial"), (p_paused, "paused")):
                    hdr = read_pi_header(p)
                    assert hdr is not None
                    snap = load_snapshot(hdr)
                    prefixes = snap.prefixes()
                    if mode == "fast":
                        rec = {
                            "key": hdr.key,
                            "updated": old_ts,
                            "last_status": "applied",
                            "coverage": {"version": ver, "turns": len(snap.turns), "prefix": prefixes[len(snap.turns)], "floor": 0, "since": None},
                            "total_turns": len(snap.turns),
                            "source_mtime": hdr.stamp.modified,
                            "source_size": hdr.stamp.size,
                        }
                    elif mode == "legacy":
                        rec = {
                            "key": hdr.key,
                            "updated": old_ts,
                            "last_status": "applied",
                            "coverage": {"version": ver, "turns": len(snap.turns), "prefix": prefixes[len(snap.turns)], "floor": 0, "since": None},
                        }
                    elif mode == "partial":
                        rec = {
                            "key": hdr.key,
                            "updated": old_ts,
                            "last_status": "applied",
                            "coverage": {"version": ver, "turns": 1, "prefix": prefixes[1], "floor": 0, "since": None},
                            "total_turns": len(snap.turns),
                            "source_mtime": hdr.stamp.modified,
                            "source_size": hdr.stamp.size,
                        }
                    else:
                        for _ in range(3):
                            st.record_failure(session_key=hdr.key, boundary=snap.boundary, error="boom", now=old_ts)
                        continue
                    receipt = {"job": f"job-{mode}", "session": hdr.key, "origin": "auto", "status": rec["last_status"], "at": old_ts}
                    st.commit_run(session_key=hdr.key, updated=old_ts, session_record=rec, receipt=receipt, origin="auto")

            buf_j = io.StringIO()
            with contextlib.redirect_stdout(buf_j):
                self.assertEqual(cli_main(["--home", str(state_dir), "status", "--json"]), 0)
            st_json = json.loads(buf_j.getvalue())
            self.assertEqual(st_json["due"], 2)
            self.assertEqual(st_json["due_discovered"], 2)
            self.assertEqual(st_json["up_to_date"], 2)
            self.assertEqual(st_json["backed_off"], 1)
            self.assertEqual(st_json["eligible_candidates"], 5)

            buf_t = io.StringIO()
            with contextlib.redirect_stdout(buf_t):
                self.assertEqual(cli_main(["--home", str(state_dir), "status", "--text"]), 0)
            self.assertIn("Queue: due=2  up_to_date=2  backed_off=1", buf_t.getvalue())

    def test_homebrew_install_root_cli_version_and_release_formula(self):
        import importlib.util
        import shutil
        import unittest.mock as mock
        from kb_digest_core import __version__
        from kb_digest_core.agents import CLI_SHIM_MARKER, install_agent_skills, install_cli_shim, stable_install_root

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. stable_install_root maps Cellar/<formula>/<ver>/... -> opt/<formula>/...
            prefix = root / "hb"
            cellar_libexec = prefix / "Cellar" / "kb-digest" / "0.2.0" / "libexec"
            skills_kb = cellar_libexec / "skills" / "kb"
            skills_kb.mkdir(parents=True)
            (skills_kb / "SKILL.md").write_text("---\nname: kb\n---\n", encoding="utf-8")
            skills_dig = cellar_libexec / "skills" / "kb-digest"
            skills_dig.mkdir(parents=True)
            (skills_dig / "SKILL.md").write_text("---\nname: kb-digest\n---\n", encoding="utf-8")

            opt_root = prefix / "opt" / "kb-digest"
            opt_root.parent.mkdir(parents=True)
            opt_root.symlink_to(prefix / "Cellar" / "kb-digest" / "0.2.0")
            brew_bin = prefix / "bin" / "kb-digest"
            brew_bin.parent.mkdir(parents=True)
            brew_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            self.assertEqual(stable_install_root(cellar_libexec), opt_root / "libexec")
            self.assertEqual(stable_install_root(root / "normal_repo"), root / "normal_repo")

            # 2. Agent skill symlink targets opt/ path (never versioned Cellar/)
            ag_skills = root / "agent_skills"
            rep_ag = install_agent_skills("pi", skills_src=cellar_libexec / "skills", target_skills_dir=ag_skills, mode="symlink")
            self.assertTrue(all(r["status"] == "installed" for r in rep_ag["skills"]))
            link_target = os.readlink(ag_skills / "kb")
            self.assertIn("/opt/kb-digest/libexec/skills/kb", link_target)
            self.assertNotIn("/Cellar/", link_target)

            # 3. install_cli_shim detects Homebrew install root when bin_dir is None & removes stale managed shim
            fake_home = root / "home"
            legacy_bin = fake_home / ".local" / "bin"
            legacy_bin.mkdir(parents=True)
            stale_shim = legacy_bin / "kb-digest"
            stale_shim.write_text(f"#!/bin/sh\n# {CLI_SHIM_MARKER}\necho old\n", encoding="utf-8")
            with mock.patch("pathlib.Path.home", return_value=fake_home):
                res_hb = install_cli_shim(bin_dir=None, repo_root=opt_root / "libexec", platform_nt=False)
            self.assertEqual(res_hb["status"], "managed_by_homebrew")
            self.assertEqual(res_hb["path"], str(brew_bin))
            self.assertTrue(res_hb["removed_legacy_shim"])
            self.assertFalse(stale_shim.exists())

            # Unmanaged binary in ~/.local/bin is NEVER deleted
            stale_shim.write_text("#!/bin/sh\necho user-custom\n", encoding="utf-8")
            with mock.patch("pathlib.Path.home", return_value=fake_home):
                res_hb2 = install_cli_shim(bin_dir=None, repo_root=opt_root / "libexec", platform_nt=False)
            self.assertEqual(res_hb2["status"], "managed_by_homebrew")
            self.assertFalse(res_hb2["removed_legacy_shim"])
            self.assertTrue(stale_shim.exists())

            # 4. `kb-digest --version` exits 0 with package version
            buf_v = io.StringIO()
            with contextlib.redirect_stdout(buf_v):
                with self.assertRaises(SystemExit) as cm:
                    cli_main(["--version"])
            self.assertEqual(cm.exception.code, 0)
            self.assertIn(f"kb-digest {__version__}", buf_v.getvalue())

            # 5. release_homebrew.py render_formula produces valid Ruby formula
            spec = importlib.util.spec_from_file_location("release_homebrew", ROOT_DIR / "scripts" / "release_homebrew.py")
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            rb = mod.render_formula(
                version="0.2.0",
                tag="v0.2.0",
                revision="a" * 40,
            )
            self.assertIn("class KbDigest < Formula", rb)
            self.assertIn('depends_on "python@3.14"', rb)
            self.assertIn('libexec.install "kb_digest_core", "skills"', rb)
            self.assertIn("#{opt_libexec}", rb)
            ruby_bin = shutil.which("ruby")
            if ruby_bin:
                fp_rb = root / "kb-digest.rb"
                fp_rb.write_text(rb, encoding="utf-8")
                chk = subprocess.run([ruby_bin, "-c", str(fp_rb)], capture_output=True, text=True, check=False)
                self.assertEqual(chk.returncode, 0, chk.stderr)

            # GitHub Actions workflow & --tap-only idempotent commit mode
            wf_path = ROOT_DIR / ".github" / "workflows" / "release-homebrew.yml"
            self.assertTrue(wf_path.is_file())
            wf_txt = wf_path.read_text(encoding="utf-8")
            self.assertIn("release_homebrew.py", wf_txt)
            self.assertIn("environment: Homebrew-Tap", wf_txt)
            self.assertIn("--tap-only", wf_txt)
            self.assertIn("HOMEBREW_TAP_TOKEN", wf_txt)

            tap_repo = root / "fake-tap"
            tap_repo.mkdir()
            subprocess.run(["git", "-C", str(tap_repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(tap_repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(tap_repo), "config", "user.name", "Tester"], check=True, capture_output=True)
            fake_rev = "b" * 40
            rel_script = ROOT_DIR / "scripts" / "release_homebrew.py"
            r_tap1 = subprocess.run(
                [sys.executable, "-B", str(rel_script), "v9.9.9", "--tap-dir", str(tap_repo), "--tap-only", "--revision", fake_rev, "--skip-tests", "--no-push"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_tap1.returncode, 0, r_tap1.stderr + r_tap1.stdout)
            j1 = json.loads(r_tap1.stdout)
            self.assertTrue(j1["tap_only"])
            self.assertTrue(j1["formula_changed"])
            self.assertTrue(j1["tap_committed"])
            self.assertFalse(j1["pushed"])
            self.assertFalse(j1["tap_pushed"])
            self.assertIn(fake_rev, (tap_repo / "Formula" / "kb-digest.rb").read_text(encoding="utf-8"))
            r_tap2 = subprocess.run(
                [sys.executable, "-B", str(rel_script), "v9.9.9", "--tap-dir", str(tap_repo), "--tap-only", "--revision", fake_rev, "--skip-tests", "--no-push"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_tap2.returncode, 0, r_tap2.stderr + r_tap2.stdout)
            j2 = json.loads(r_tap2.stdout)
            self.assertFalse(j2["formula_changed"])
            self.assertFalse(j2["tap_committed"])

    def test_search_timeout_fallback_and_phase2_low_budget_guard(self):
        import types
        import unittest.mock as mock
        from kb_digest_core.agent_runtime import AgentRuntimeRun
        from kb_digest_core.search_engine import SearchBudgets, kb_search
        from kb_digest_core.vault_index import VaultIndex

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roots = self._make_vault(root)
            cairn = roots["cairn"]
            alpha = cairn / "projects" / "a" / "alpha.md"
            beta = cairn / "projects" / "b" / "beta.md"
            alpha.parent.mkdir(parents=True, exist_ok=True)
            beta.parent.mkdir(parents=True, exist_ok=True)
            alpha.write_text(
                "---\ntitle: Alpha Service\ndescription: Primary service\ntags: [alpha]\n---\n\n"
                "# Alpha Service\n\nXYZZY_SHARED_TOKEN is handled by Alpha at port 8443.\n",
                encoding="utf-8",
            )
            beta.write_text(
                "---\ntitle: Beta Mirror\ndescription: Secondary mirror\ntags: [beta]\n---\n\n"
                "# Beta Mirror\n\nXYZZY_SHARED_TOKEN also appears in Beta fallback notes.\n",
                encoding="utf-8",
            )
            vi = VaultIndex(roots)
            alpha_ref = "cairn:projects/a/alpha.md"

            class _FakeRuntime:
                name = "fake-rt"
                native_tools = True

                def __init__(self, fn):
                    self._fn = fn

                def is_available(self) -> bool:
                    return True

                def run_tool_session(self, **kwargs):
                    return self._fn(kwargs["tool_executor"])

            dummy_llm = CallableLLMClient(lambda *_a: {})

            # 1. Phase 1 timeout before `finish` -> lexical fallback (NOT silent empty hits)
            rt_p1_abort = _FakeRuntime(
                lambda _exec: AgentRuntimeRun(
                    runtime="fake-rt",
                    turns=1,
                    tool_calls=0,
                    usage={},
                    final_text="",
                    aborted=True,
                    stop_reason="deadline",
                )
            )
            r1 = kb_search(vi, "XYZZY_SHARED_TOKEN", mode="answer", llm=dummy_llm, runtime=rt_p1_abort)
            self.assertTrue(r1["llm_fallback"])
            self.assertFalse(r1["llm_used"])
            self.assertFalse(r1["phase1_finished"])
            self.assertEqual(r1["catalog_stage"], "lexical_only")
            self.assertEqual(r1["telemetry"]["stop_reason"], "deadline")
            self.assertTrue(any(h["ref"] == alpha_ref for h in r1["hits"]))
            self.assertEqual(r1["answer"], "")

            # 2. Low remaining budget after Phase 1 `finish` -> skips Phase 2 and keeps Phase 1 result
            clock = {"t": 100.0}
            fake_time = types.SimpleNamespace(monotonic=lambda: clock["t"])

            def _low_budget_flow(exec_tool):
                exec_tool("read_article", {"refs": [alpha_ref], "focus": "XYZZY_SHARED_TOKEN"})
                # Advance past 80% of 20s deadline (remaining 2.0s <= min(10.0, 20.0 * 0.2) = 4.0s)
                clock["t"] += 18.0
                out = exec_tool("finish", {
                    "has_relevant_match": True,
                    "matches": [{"ref": alpha_ref, "reason": "Alpha handles token"}],
                    "answer": "Alpha handles XYZZY_SHARED_TOKEN at port 8443.",
                    "answer_sufficient": True,
                    "citations": [alpha_ref],
                })
                self.assertTrue(out["terminate"])
                return AgentRuntimeRun(runtime="fake-rt", turns=2, tool_calls=2, usage={}, final_text="", aborted=False, stop_reason="finish")

            with mock.patch("kb_digest_core.search_engine.time", fake_time):
                r2 = kb_search(
                    vi,
                    "XYZZY_SHARED_TOKEN",
                    mode="answer",
                    llm=dummy_llm,
                    runtime=_FakeRuntime(_low_budget_flow),
                    budgets=SearchBudgets(deadline_seconds=20.0),
                )
            self.assertTrue(r2["llm_used"])
            self.assertTrue(r2["phase1_finished"])
            self.assertFalse(r2.get("llm_fallback", False))
            self.assertEqual(r2["telemetry"]["stop_reason"], "phase2_skipped_low_budget")
            self.assertEqual(r2["hits"][0]["ref"], alpha_ref)
            self.assertIn("8443", r2["answer"])
            self.assertEqual(r2["citations"], [alpha_ref])

            # 3. Phase 2 enters on BM25F delta then hits deadline -> preserves Phase 1 result
            def _p2_abort_flow(exec_tool):
                exec_tool("read_article", {"refs": [alpha_ref], "focus": "XYZZY_SHARED_TOKEN"})
                out = exec_tool("finish", {
                    "has_relevant_match": True,
                    "matches": [{"ref": alpha_ref, "reason": "Alpha handles token"}],
                    "answer": "Alpha handles XYZZY_SHARED_TOKEN at port 8443.",
                    "answer_sufficient": True,
                    "citations": [alpha_ref],
                })
                self.assertFalse(out["terminate"])
                self.assertIn("PHASE 2", out["text"])
                return AgentRuntimeRun(runtime="fake-rt", turns=2, tool_calls=2, usage={}, final_text="", aborted=True, stop_reason="deadline")

            r3 = kb_search(
                vi,
                "XYZZY_SHARED_TOKEN",
                mode="answer",
                llm=dummy_llm,
                runtime=_FakeRuntime(_p2_abort_flow),
                budgets=SearchBudgets(deadline_seconds=60.0),
            )
            self.assertTrue(r3["llm_used"])
            self.assertTrue(r3["phase1_finished"])
            self.assertFalse(r3.get("llm_fallback", False))
            self.assertEqual(r3["telemetry"]["stop_reason"], "deadline")
            self.assertEqual(r3["hits"][0]["ref"], alpha_ref)
            self.assertIn("8443", r3["answer"])
            self.assertEqual(r3["citations"], [alpha_ref])

    def test_setup_and_init_without_obsidian_auto_scaffolds_plain_markdown_kb(self):
        import unittest.mock as mock
        from kb_digest_core.agents import ensure_kb_layout
        from kb_digest_core.ux import run_setup_wizard

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home_dir = root / "kb_home"
            code_dir = root / "code"
            code_dir.mkdir()
            kb_dir = root / "plain-kb"  # intentionally does NOT exist yet
            lines_out: list[str] = []
            prompts_seen: list[str] = []

            answers = iter([
                str(kb_dir),                        # KB dir (non-existent)
                "y",                                # Create it now?
                "2",                                # Preset: openai
                "0", "https://example.invalid/v1",  # Custom endpoint URL
                "0", "TEST_DUMMY_ENV_NAME",         # Custom env var NAME
                "0", "gpt-test",                    # Custom model ID
                "",                                 # Thinking level default
                "0",                                # Install agents: none
                "1,2",                              # Session sources
                str(code_dir),                      # Allowed cwd
                "Plain User",                       # Owner name
                "1",                                # Optional channels: tasks
                "n",                                # require_human_new_evidence
                "1",                                # Write mode: full
                "y",                                # from_now
                "1",                                # Trigger cadence: standard
            ])

            def _fake_input(prompt: str) -> str:
                prompts_seen.append(prompt)
                return next(answers)

            with mock.patch.dict(os.environ, {"TEST_DUMMY_ENV_NAME": "dummy-never-saved"}):
                res = run_setup_wizard(
                    home_dir=home_dir,
                    input_fn=_fake_input,
                    print_fn=lines_out.append,
                    detect_runtimes_fn=lambda _c: {"openai": {"available": True}},
                    detect_agents_fn=lambda: {"codex": {"present": True, "session_files": 1}},
                    legacy_kb_config_path=root / "no-legacy-kb.json",
                    legacy_config_path=root / "no-legacy-cfg.json",
                )

            out_txt = "\n".join(lines_out)
            self.assertIn("Obsidian is NOT required", out_txt)
            self.assertFalse(any("Obsidian Vault directory path" in p for p in prompts_seen))
            self.assertTrue(kb_dir.is_dir())
            for rel in ("cairn", "personal", "cairn/index.md", "cairn/log.md", "personal/index.md", "personal/log.md"):
                self.assertTrue((kb_dir / rel).exists(), f"missing {rel}")
            self.assertTrue(res["kb_layout_initialized"]["created_dirs"])
            self.assertEqual(len(res["kb_layout_initialized"]["created_files"]), 4)

            # kb-tools.py doctor passes cleanly against the auto-scaffolded plain Markdown KB
            kb_tools = ROOT_DIR / "skills" / "kb" / "scripts" / "kb-tools.py"
            proc = subprocess.run(
                [sys.executable, "-B", str(kb_tools), "doctor"],
                env={**os.environ, "KB_CONFIG_PATH": str(home_dir / "kb-config.json")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertTrue(json.loads(proc.stdout)["ok"])

            # Idempotency: existing index.md content is NEVER overwritten
            idx_path = kb_dir / "cairn" / "index.md"
            idx_path.write_text("# Custom Cairn Index\n- [[keep-me]]\n", encoding="utf-8")
            again = ensure_kb_layout(kb_dir, home_dir=home_dir)
            self.assertEqual(again["created_dirs"], [])
            self.assertEqual(again["created_files"], [])
            self.assertIn("[[keep-me]]", idx_path.read_text(encoding="utf-8"))

            # Unsafe root guards
            with self.assertRaises(Deferred):
                ensure_kb_layout(Path.home(), home_dir=home_dir)
            with self.assertRaises(Deferred):
                ensure_kb_layout(home_dir / "inside", home_dir=home_dir)

            # Headless `kb-digest init --kb-dir` creates kb-config.json + starter layout
            home2 = root / "kb_home_2"
            headless_kb = root / "headless-kb"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli_main([
                    "--home", str(home2),
                    "init",
                    "--kb-dir", str(headless_kb),
                    "--backend", "openai-compat",
                    "--model", "gpt-test",
                ])
            self.assertEqual(rc, 0)
            self.assertTrue((home2 / "kb-config.json").is_file())
            for rel in ("cairn/index.md", "cairn/log.md", "personal/index.md", "personal/log.md"):
                self.assertTrue((headless_kb / rel).is_file())

    def test_empty_dir_setup_starter_topics_bootstrap_and_unsafe_recovery(self):
        import unittest.mock as mock
        from kb_digest_core.agents import ensure_kb_layout
        from kb_digest_core.kb_store import InMemoryKBStore, LocalMarkdownKBStore
        from kb_digest_core.ux import run_setup_wizard
        from kb_digest_core.vault_index import VaultIndex

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code_dir = root / "code"
            code_dir.mkdir()

            # 1. Selecting an EXISTING EMPTY directory (with drag-and-drop quotes) auto-scaffolds namespaces + starter topics
            home_empty = root / "home_empty"
            empty_kb = root / "my empty kb"
            empty_kb.mkdir()
            answers_empty = iter([
                f"'{empty_kb}'",                    # Existing empty dir with quotes
                "2",                                # Preset: openai
                "0", "https://example.invalid/v1",
                "0", "TEST_DUMMY_ENV_NAME",
                "0", "gpt-test",
                "",
                "0",
                "1",
                str(code_dir),
                "Empty Dir User",
                "1",
                "n",
                "1",
                "y",
                "1",
            ])
            with mock.patch.dict(os.environ, {"TEST_DUMMY_ENV_NAME": "dummy-never-saved"}):
                run_setup_wizard(
                    home_dir=home_empty,
                    input_fn=lambda _p: next(answers_empty),
                    print_fn=lambda _s: None,
                    detect_runtimes_fn=lambda _c: {"openai": {"available": True}},
                    detect_agents_fn=lambda: {"codex": {"present": True, "session_files": 0}},
                    legacy_kb_config_path=root / "no-legacy-kb.json",
                    legacy_config_path=root / "no-legacy-cfg.json",
                )
            for rel in (
                "cairn/projects", "cairn/patterns", "cairn/tooling",
                "personal/private", "personal/security",
                "cairn/index.md", "cairn/log.md", "personal/index.md", "personal/log.md",
            ):
                self.assertTrue((empty_kb / rel).exists(), f"missing {rel}")

            roots_empty = resolve_kb_roots(home_empty / "kb-config.json", ("cairn", "personal"))
            vi_empty = VaultIndex(roots_empty)
            self.assertEqual(vi_empty.validate_target_dir("cairn", "projects/my-app"), "projects/my-app")
            self.assertEqual(vi_empty.validate_target_dir("cairn", "patterns"), "patterns")
            self.assertEqual(vi_empty.validate_target_dir("personal", "private"), "private")
            self.assertEqual(vi_empty.validate_target_dir("personal", "security"), "security")

            # 2. Existing custom KB taxonomy is NEVER polluted with starter dirs
            custom_kb = root / "custom_kb"
            (custom_kb / "cairn" / "services").mkdir(parents=True)
            (custom_kb / "personal" / "journal").mkdir(parents=True)
            ensure_kb_layout(custom_kb, home_dir=home_empty)
            self.assertFalse((custom_kb / "cairn" / "projects").exists())
            self.assertFalse((custom_kb / "personal" / "private").exists())
            self.assertTrue((custom_kb / "cairn" / "index.md").is_file())

            # 3. Bare empty namespaces (zero subdirs) allow bootstrapping in both Local and InMemory stores
            bare_kb = root / "bare_kb"
            (bare_kb / "cairn").mkdir(parents=True)
            (bare_kb / "personal").mkdir(parents=True)
            local_store = LocalMarkdownKBStore({"cairn": bare_kb / "cairn", "personal": bare_kb / "personal"})
            self.assertEqual(local_store.validate_target_dir("cairn", "projects/demo"), "projects/demo")
            self.assertEqual(local_store.validate_target_dir("personal", "private"), "private")
            self.assertIsNone(local_store.validate_target_dir("cairn", "weekly"))
            self.assertIsNone(local_store.validate_target_dir("cairn", "../escape"))
            pol_deny = AccessPolicy(
                can_read_folder=lambda _ns, _f: True,
                can_write_folder=lambda ns, f: ns == "cairn" and f.startswith("projects/"),
            )
            self.assertEqual(local_store.validate_target_dir("cairn", "projects/demo", access_policy=pol_deny), "projects/demo")
            self.assertIsNone(local_store.validate_target_dir("cairn", "patterns", access_policy=pol_deny))

            mem_store = InMemoryKBStore(namespaces=("cairn", "personal"))
            self.assertEqual(mem_store.validate_target_dir("cairn", "projects/demo"), "projects/demo")
            self.assertEqual(mem_store.validate_target_dir("personal", "private"), "private")
            self.assertIsNone(mem_store.validate_target_dir("cairn", "tasks"))

            # 4. Unsafe existing path (home dir or inside state_dir) must NOT poison kb-config.json
            home_unsafe = root / "home_unsafe"
            inside_home = home_unsafe / "nested_kb"
            inside_home.mkdir(parents=True)
            with self.assertRaises(Deferred) as ctx:
                run_setup_wizard(
                    home_dir=home_unsafe,
                    input_fn=lambda _p: str(inside_home),
                    print_fn=lambda _s: None,
                    detect_runtimes_fn=lambda _c: {"openai": {"available": True}},
                    detect_agents_fn=lambda: {},
                    legacy_kb_config_path=root / "no-legacy-kb.json",
                    legacy_config_path=root / "no-legacy-cfg.json",
                )
            self.assertIn("unsafe-kb-dir", str(ctx.exception))
            self.assertFalse((home_unsafe / "kb-config.json").exists())

            # 5. Recovery from a previously poisoned kb-config.json pointing at an unsafe path
            home_recover = root / "home_recover"
            home_recover.mkdir(parents=True)
            (home_recover / "kb-config.json").write_text(
                json.dumps({"version": 2, "vault_path": str(Path.home()), "namespaces": {}}),
                encoding="utf-8",
            )
            recovered_kb = root / "recovered_kb"
            recovered_kb.mkdir()
            warn_out: list[str] = []
            answers_rec = iter([
                str(recovered_kb),
                "2",
                "0", "https://example.invalid/v1",
                "0", "TEST_DUMMY_ENV_NAME",
                "0", "gpt-test",
                "",
                "0",
                "1",
                str(code_dir),
                "Recover User",
                "1",
                "n",
                "1",
                "y",
                "1",
            ])
            with mock.patch.dict(os.environ, {"TEST_DUMMY_ENV_NAME": "dummy-never-saved"}):
                run_setup_wizard(
                    home_dir=home_recover,
                    input_fn=lambda _p: next(answers_rec),
                    print_fn=warn_out.append,
                    detect_runtimes_fn=lambda _c: {"openai": {"available": True}},
                    detect_agents_fn=lambda: {},
                    legacy_kb_config_path=root / "no-legacy-kb.json",
                    legacy_config_path=root / "no-legacy-cfg.json",
                )
            self.assertTrue(any("invalid KB directory" in line for line in warn_out))
            self.assertEqual(
                json.loads((home_recover / "kb-config.json").read_text(encoding="utf-8"))["vault_path"],
                str(recovered_kb.resolve()),
            )
            self.assertTrue((recovered_kb / "cairn" / "projects").is_dir())

            # 6. Existing kb-config.json with valid vault_path + empty namespaces restores defaults & keeps capability_targets
            home_empty_ns = root / "home_empty_ns"
            home_empty_ns.mkdir(parents=True)
            ns_kb = root / "ns_kb"
            ns_kb.mkdir()
            cap_entry = [{"path": str(root / "CUSTOM.md"), "label": "custom"}]
            (home_empty_ns / "kb-config.json").write_text(
                json.dumps({"version": 2, "vault_path": str(ns_kb), "capability_targets": cap_entry, "namespaces": {}}),
                encoding="utf-8",
            )
            ns_out: list[str] = []
            answers_ns = iter([
                "2",
                "0", "https://example.invalid/v1",
                "0", "TEST_DUMMY_ENV_NAME",
                "0", "gpt-test",
                "",
                "0",
                "1",
                str(code_dir),
                "NS User",
                "1",
                "n",
                "1",
                "y",
                "1",
            ])
            with mock.patch.dict(os.environ, {"TEST_DUMMY_ENV_NAME": "dummy-never-saved"}):
                run_setup_wizard(
                    home_dir=home_empty_ns,
                    input_fn=lambda _p: next(answers_ns),
                    print_fn=ns_out.append,
                    detect_runtimes_fn=lambda _c: {"openai": {"available": True}},
                    detect_agents_fn=lambda: {},
                    legacy_kb_config_path=root / "no-legacy-kb.json",
                    legacy_config_path=root / "no-legacy-cfg.json",
                )
            self.assertTrue(any("no valid namespaces" in line for line in ns_out))
            fixed_cfg = json.loads((home_empty_ns / "kb-config.json").read_text(encoding="utf-8"))
            self.assertEqual(set(fixed_cfg["namespaces"].keys()), {"cairn", "personal"})
            self.assertEqual(fixed_cfg["capability_targets"], cap_entry)
            self.assertTrue((ns_kb / "cairn" / "projects").is_dir())

            # 7. Step 2 retries invalid path input instead of aborting on first mistake
            home_retry = root / "home_retry"
            bad_nested = home_retry / "nested"
            bad_nested.mkdir(parents=True)
            good_kb = root / "good_retry_kb"
            good_kb.mkdir()
            retry_out: list[str] = []
            answers_retry = iter([
                str(bad_nested),                    # attempt 1: unsafe inside home_dir
                str(good_kb),                       # attempt 2: valid empty dir
                "2",
                "0", "https://example.invalid/v1",
                "0", "TEST_DUMMY_ENV_NAME",
                "0", "gpt-test",
                "",
                "0",
                "1",
                str(code_dir),
                "Retry User",
                "1",
                "n",
                "1",
                "y",
                "1",
            ])
            with mock.patch.dict(os.environ, {"TEST_DUMMY_ENV_NAME": "dummy-never-saved"}):
                run_setup_wizard(
                    home_dir=home_retry,
                    input_fn=lambda _p: next(answers_retry),
                    print_fn=retry_out.append,
                    detect_runtimes_fn=lambda _c: {"openai": {"available": True}},
                    detect_agents_fn=lambda: {},
                    legacy_kb_config_path=root / "no-legacy-kb.json",
                    legacy_config_path=root / "no-legacy-cfg.json",
                )
            self.assertTrue(any("[warn] Invalid KB directory" in line for line in retry_out))
            self.assertEqual(
                json.loads((home_retry / "kb-config.json").read_text(encoding="utf-8"))["vault_path"],
                str(good_kb.resolve()),
            )
            self.assertTrue((good_kb / "cairn" / "projects").is_dir())


if __name__ == "__main__":
    unittest.main()
