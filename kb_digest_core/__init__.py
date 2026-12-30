"""Unified, stdlib-only autonomous KB digest core (`kb_digest_core`).

Maintains ONE single core for both:
- Local multi-agent personal/team KB digest (`pi`, `codex`, `claude`, `antigravity` -> plain Markdown `cairn/` + `personal/`).
- Team Gateway lifecycle digest (team chat gateway -> `confirmed` / `open/tasks` / `open/discussions` / `archive`).
"""
from __future__ import annotations

from .agent_digest import AgentDigestResult, build_agent_digest_system_prompt, compile_kb_agentic
from .agent_runtime import (
    AgentRuntime,
    AgentRuntimeRun,
    ClaudeCodeAgentRuntime,
    CodexCLIAgentRuntime,
    OpenAINativeAgentRuntime,
    PiNativeAgentRuntime,
    UnifiedToolSessionResult,
    arun_agent_tool_session,
    detect_available_runtimes,
    resolve_agent_runtime,
    run_agent_tool_session,
)
from .agents import (
    RETIRED_KB_SKILL_NAMES,
    ensure_kb_layout,
    migrate_kb_config_v1_to_v2,
    stable_install_root,
    stable_python_executable,
)
from .audit import MonthlyAuditStore
from .config import (
    AccessPolicy,
    DigestConfig,
    LLMConfig,
    VALID_AGENT_RUNTIMES,
    VALID_BACKENDS,
    VALID_KB_ENGINES,
    default_home_dir,
    default_kb_config_path,
)
from .critic import (
    CriticPolicy,
    LOCAL_CAIRN_CRITIC_POLICY,
    TEAM_SHARED_CRITIC_POLICY,
    aevaluate_critic_verdicts,
    evaluate_critic_verdicts,
)
from .kb_store import (
    InMemoryKBStore,
    KBConflictError,
    KBDocument,
    KBStore,
    KBWriteRequest,
    KBWriteResult,
    LocalMarkdownKBStore,
)
from .llm import CallableLLMClient, ConfiguredLLMClient, LLMClient
from .maintenance import sync_cairn_kb, tidy_kb
from .pipeline import inspect_due_queue
from .search_engine import SearchBudgets, akb_search, kb_search
from .tool_protocol import (
    FieldSpec,
    LIST_FOLDER_TOOL_SPEC,
    ParsedTurn,
    READ_ARTICLE_TOOL_SPEC,
    SEARCH_IN_KB_TOOL_SPEC,
    ToolCall,
    ToolExecutionResult,
    ToolLoopBudgets,
    ToolRegistry,
    ToolSpec,
)
from .work_items import (
    PERSONAL_TASK_STATES,
    TEAM_FOLLOWUP_STATES,
    WORK_ITEM_STATUSES,
    has_completion_evidence,
    is_delegated_active,
    map_followup_to_task_state,
    map_task_state_to_followup,
    normalize_work_item_key,
)

__version__ = "0.2.2"
__all__ = [
    "AccessPolicy",
    "AgentDigestResult",
    "AgentRuntime",
    "AgentRuntimeRun",
    "CallableLLMClient",
    "ClaudeCodeAgentRuntime",
    "CodexCLIAgentRuntime",
    "ConfiguredLLMClient",
    "CriticPolicy",
    "DigestConfig",
    "FieldSpec",
    "InMemoryKBStore",
    "KBConflictError",
    "KBDocument",
    "KBStore",
    "KBWriteRequest",
    "KBWriteResult",
    "LIST_FOLDER_TOOL_SPEC",
    "LLMClient",
    "LLMConfig",
    "LOCAL_CAIRN_CRITIC_POLICY",
    "LocalMarkdownKBStore",
    "MonthlyAuditStore",
    "OpenAINativeAgentRuntime",
    "PERSONAL_TASK_STATES",
    "ParsedTurn",
    "PiNativeAgentRuntime",
    "READ_ARTICLE_TOOL_SPEC",
    "RETIRED_KB_SKILL_NAMES",
    "SEARCH_IN_KB_TOOL_SPEC",
    "SearchBudgets",
    "TEAM_FOLLOWUP_STATES",
    "TEAM_SHARED_CRITIC_POLICY",
    "ToolCall",
    "ToolExecutionResult",
    "ToolLoopBudgets",
    "ToolRegistry",
    "ToolSpec",
    "UnifiedToolSessionResult",
    "VALID_AGENT_RUNTIMES",
    "VALID_BACKENDS",
    "VALID_KB_ENGINES",
    "WORK_ITEM_STATUSES",
    "__version__",
    "aevaluate_critic_verdicts",
    "akb_search",
    "arun_agent_tool_session",
    "build_agent_digest_system_prompt",
    "compile_kb_agentic",
    "default_home_dir",
    "default_kb_config_path",
    "detect_available_runtimes",
    "ensure_kb_layout",
    "evaluate_critic_verdicts",
    "has_completion_evidence",
    "inspect_due_queue",
    "is_delegated_active",
    "kb_search",
    "map_followup_to_task_state",
    "map_task_state_to_followup",
    "migrate_kb_config_v1_to_v2",
    "normalize_work_item_key",
    "resolve_agent_runtime",
    "run_agent_tool_session",
    "stable_install_root",
    "stable_python_executable",
    "sync_cairn_kb",
    "tidy_kb",
]
