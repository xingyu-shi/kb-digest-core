---
title: kb-digest-core 工作原理、支持矩阵与运维手册
description: 统一跨平台、零依赖自主知识库整理与检索核心（kb-digest-core）的架构原理、支持矩阵、交互安装/日常运维/下游同步/卸载回滚与健康检查手册。
tags:
  - kb-digest-core
  - handbook
  - architecture
  - operations
updated: 2026-12-30
---

# `kb-digest-core` 使用与运维手册

`kb-digest-core` 是一个**纯 Python 标准库（`Python >= 3.11`，零第三方依赖）**的跨平台（macOS / Linux / Windows）自主知识库整理与检索核心。仓库包含 `kb_digest_core/` 下 **31 个 `.py` 模块**（含 `sources/` 下 6 个源解析模块；已退役 `tool_loop.py`，新增 `critic.py`、`work_items.py` 与 `maintenance.py`）与 `skills/` 下 **2 个内置 KB 技能**（`kb`、`kb-digest`；原 `kb-setup` / `kb-sync` / `kb-tidy` 已合并进 `kb-digest` CLI），以**同一套核心代码**支撑两类宿主：

1. **本地多 Agent 个人与团队知识库**：独立状态目录 `~/.kb-digest/`，扫描 Pi、Codex、Claude Code、Antigravity 会话，自动/手动编译共享团队 KB（`cairn/`）、个人 KB（`personal/`）、Kanban 看板、月度周报与按需成长报告，并提供统一 `/kb` 检索。
2. **团队群聊网关生命周期整理**：通过 SHA-256 校验的镜像机制（仅同步 31 个 `.py` 文件，排除 `skills/`）内嵌到团队机器人（如 Teams Gateway），支持四态知识流转、目录级 RBAC、防机器人回声循环、统一 `CriticPolicy`、`PydanticAIAgentRuntime` 插件适配与月轮转 WAL SQLite 审计。

---

## 1. 工作原理

### 1.1 单核双宿主架构

核心逻辑全部收口在 `kb_digest_core/` 内，宿主层仅负责适配消息源、LLM 驱动与调度入口。静态全景见 [architecture.zh-CN.svg](architecture.zh-CN.svg)（[English](architecture.svg)），离线交互版（点击触发卡片高亮数据流）见 [architecture.zh-CN.html](architecture.zh-CN.html)（[English](architecture.html)）。

![kb-digest-core 统一架构与全触发点实现全景图](architecture.zh-CN.svg)

```mermaid
flowchart LR
    subgraph Local["宿主 A: 本地多 Agent CLI / 跨平台调度"]
        S1["Pi / Codex / Claude / Antigravity"]
        S2["手动会话 JSON (manual)"]
    end

    subgraph Gateway["宿主 B: 团队群聊网关 (Vendored Mirror)"]
        G1["群聊窗口 + /kb-digest + extra_tools"]
        G2["目录级 RBAC (AccessPolicy)"]
    end

    subgraph Core["kb-digest-core (31 .py, Python >=3.11 stdlib)"]
        R["Pre-LLM 宽容脱敏 + 38KB 前缀哈希窗口"]
        A["Channel A: 2-Phase Agentic Digest (唯一 KB 引擎)"]
        BC["Channels B/C: 确定性编译器 (0 额外 LLM)"]
        SR["统一检索: fast BM25F / ReAct + Phase 2 增量融合"]
        GD["7 重编辑守卫 + KBStore TOCTOU + 月轮转审计"]
    end

    subgraph Outputs["持久化输出"]
        O1["cairn/ + 团队四态 KB"]
        O2["personal/ + tasks/ + weekly/"]
        O3["~/.kb-digest/ + ~/.local/bin/kb-digest"]
    end

    S1 --> R
    S2 --> R
    R --> A --> GD
    A -.stage_task_events / trajectory.-> BC --> GD
    G1 --> A
    G2 --> A
    G2 --> GD
    SR --> GD
    GD --> O1
    GD --> O2
    GD --> O3
```

### 1.2 触发机制、`enabled` 总开关与会话状态机

本地后台扫描（`kb-digest run --once`）由跨平台调度器驱动（macOS `LaunchAgent`、Windows `schtasks`、Linux `cron`/systemd 模板，默认间隔 300 秒）。`config.json` 提供 `enabled` 总开关：`kb-digest disable` 将 `enabled` 设为 `false`，后台立即返回 `paused`（`reason="disabled-in-config"`）且保留全部游标；`kb-digest enable` 随时恢复。

活跃会话采用**双触发条件**避免“长会话永远不整理”与“对话被打断”：

- **静默触发（`idle_seconds`，默认 `3600` 秒 / 1 小时）**：距最后一条消息超过静默阈值后入队。
- **最大滞留上限（`max_age_seconds`，默认 `18000` 秒 / 5 小时，`0` 关闭）**：即使会话持续活跃，距首次发现未消化变更超过该时长仍会强制入队。

状态机维护在 `state.sqlite3` 中（`fcntl.flock` / `msvcrt.locking` 跨平台文件锁 + `writer.lock` 排他写锁）：整理成功或确认 `up-to-date` 后推进游标并清空 `pending_since`；**手动命令 `manual` 绝不推进后台自动游标**。单会话连续失败进入指数退避，超过上限标记为 `paused`，可通过 `kb-digest retry` 清除退避标记。

### 1.3 受约束 2-Phase Agentic KB Digest（唯一 KB 编译引擎）

旧版五阶段固定工作流已彻底移除，`agent`（`compile_kb_agentic`）是唯一的 KB 编译引擎；历史配置中缺失或为 `"workflow"` 的 `kb_engine` 在加载时自动收敛为 `"agent"`。

一条会话快照经 **Pre-LLM 确定性脱敏（`strict=False`）** 与 **SHA-256 前缀哈希增量窗口（`MAX_WINDOW_BYTES=38KB`，兼容 rebase）** 后进入两阶段 KB 编译：

1. **Phase A — 统一原生工具会话（`run_agent_tool_session` / `arun_agent_tool_session`）**：已退役 `json-loop` 与 `tool_loop.py`；读侧检索（`kb_search` / `akb_search`）与写侧 Digest 共用 `agent_runtime.py` 中同一套原生 `AgentRuntime`（`pi`/`openai`/`claude`/`codex` 或宿主适配的 `PydanticAIAgentRuntime`）+ `ToolRegistry` 规范（共享 `LIST_FOLDER_TOOL_SPEC`、`SEARCH_IN_KB_TOOL_SPEC`、`READ_ARTICLE_TOOL_SPEC`）。写侧动态挂载 **7 个 KB 工具**（`list_folder`、`search_in_kb`、`read_article`、`stage_kb_edit`、`stage_kb_create`、`unstage_kb_change`、`finish`）、按需非 KB 结构化工具（`stage_task_events`、`stage_trajectory_signals`）以及可选 `extra_tools`（例如团队网关的 `fetch_older` / `read_attachment`）。内置硬门禁确保即错即修：
   - **Read-Before-Edit**：`stage_kb_edit` 强制要求目标文档已先调用 `read_article`；立即执行 `apply_unified_replaces`、安全检查与 RBAC 校验，失败直接返回可修复错误信息。
   - **Anti-Over-Creation HOLD & `cairn:` Top-2 未读门禁**：`stage_kb_create` 首次命中非空目录或高重叠既有文档时触发 `HOLD`；若存在高重叠候选尚未 `read_article`，硬拒绝 `confirm_new=True` 并列出最多 2 篇必须先读的既有文档。
   - **可选 `require_human_new_evidence`**：阻断仅由机器人消息构成的新增写入证据，防止群聊或定时任务回声循环。
   - **Rule 2 隐私分流边界**：`personal:private/*` 交接文档仅保存私有部署状态、本地凭证/路径与个人 TODO；可复用的架构、检索/压缩调优、API/UI/Teams 契约及团队工具设计归入 `cairn:`。
2. **Phase B — 统一 Fail-Closed Critic（`critic.py` · `CriticPolicy`）**：本地与团队网关共用同一套确定性安检 + 可配置策略模板（`LOCAL_CAIRN_CRITIC_POLICY` 对不安全 `cairn:` 条目执行 `divert_to_personal`，`TEAM_SHARED_CRITIC_POLICY` 对共享库执行 `reject_unsafe` + 来源校验 + 内联脱敏）；同步 `run_stage4_cairn_critic` 与异步 `acritic_validate_team_updates` 统一走 `complete_json` / `acomplete_json`，异常、超时或漏审一律 fail-closed。

**单遍统一非 KB 通道 & 共享 `WorkItem` 状态机（范式 A，0 额外 LLM 调用）**：`work_items.py` 统一工作项状态词汇与双向映射（委派 ≠ 完成、完成须有显式证据）；开启 `tasks` 或 `weekly` / `learning_profile` / `contacts_owners` 时，同一轮 `agent_digest` 会话按需挂载 `stage_task_events` / `stage_trajectory_signals` 工具，落盘继续保留各自投影（本地 `task_compiler.py` 写 `personal/tasks/active.md` 与 `done/YYYY-MM`、`trajectory_compiler.py` 写 `personal/weekly/YYYY-MM.md`；团队写 `open/tasks/<slug>.md`）。阶段性成长总结运行 `kb-digest growth-summary` 按需聚合。

### 1.4 统一检索：极速词法与无锚点有界 ReAct

`kb-digest search` 支持三种模式，写侧与读侧共用同一 `run_agent_tool_session` + `AgentRuntime`（可通过 `--agent-runtime` 切换）与共享 `ToolSpec`（`list_folder` 50/页分页 + 小目录自动展开 + 文章大小提示、`search_in_kb`、`read_article`）：

- **`--mode fast`（~27ms，0 LLM）**：本地 `VaultIndex` 执行 3-Field BM25F（`meta 2.4×`、`headings 1.1×`、`Section Max-P 1.0×`）+ 1-hop `[[wikilink]]` + 置信度校准，直接返回 `hits[]` 与 `related[]`。
- **`--mode rerank` / `--mode answer`**：
  - **Phase 1（无锚点有界 ReAct）**：不注入 BM25F 种子以避免锚定偏差；模型仅依据 Caller Query 与目录树调用 `list_folder`、`search_in_kb`、`read_article`、`finish`。
  - **Phase 2（同会话 BM25F 增量融合）**：当存在正交增量或尚未读取/回答充分时，Phase 1 的 `finish` 以 `terminate=False` 将 `bm25_delta = Top-16 \ (already_read ∪ p1_matches)`（过滤 `confidence=none` 噪音，附匹配章节提示）返回到**同一会话**（KV Cache 命中率 62–68%），并动态将注册表切换为 `SEARCH_PHASE2_TOOL_REGISTRY`（仅允许 `read_article` 与 `finish`）；无增量时直接 `fast_exit`（0 额外 turn）。
  - **后置 Grounding 守卫**：`rerank` 返回 `hits[] + reason`；`answer` 强制校验 `citations ⊆ already_read`，丢弃未读/幻觉引用并软降级至有效 P1 结果或 `fast`。

### 1.5 双模式脱敏、7 重守卫、并发与审计

- **双模式脱敏（`common.py`）**：Pre-LLM `strict=False` 宽容拦截 JWT、PEM 私钥、Bearer Token、API Key、数据库连接串及高熵密文，放行代码变量名；团队共享库写入 `strict=True` 二次阻断低熵明文密码/密钥赋值（豁免占位符与环境变量表达式）。
- **7 重确定性守卫 & `KBStore` 原子并发（`guards.py` / `kb_store.py`）**：强制 `write_scope`/`create_scope` 白名单、唯一锚点替换、Markdown 表头保真、防大面积删减、体积上限（团队文章正文 ≤88KB / 含 frontmatter ≤100KB）、TOCTOU `sha256` / `rev:N` 防覆盖外部修改、拒绝 symlink 并自动调用 `kb-tools.py update-index`。
- **目录级 RBAC & 两阶段发布**：`AccessPolicy` 在跨目录移动时双检**原目录**与**归一化目标目录**；团队网关通过 `.pending.json` 预写日志与 `.completed-batches` 多批次幂等集合保证崩溃可恢复。
- **月轮转 WAL SQLite 审计（`audit.py`）**：所有写入按 UTC 月份落入 `audit/.kb-audit-YYYY-MM.sqlite3`（WAL 模式），记录时间、触发源、文章 ID、修订号与 unified diff。

> [!info] 实测基线快照 · 2026-12-29
> - **写侧（47 会话：`holdout21` + 未触碰 `blind26`，前沿 Flash 模型，`pi`，`low`）**：Agent 对比已移除的旧五阶段工作流，`47/47` 零报错零修复；严格 `UPDATE` `60/94 (63.8%)` → **`74/94 (78.7%, +14.9 pp)`**（实用口径 `85/94 = 90.4%`）；写入数 `116` → `57 (-51%)`；非必要新建 `12` → `2 (-83%)`；uncached tokens `-73.7%`；LLM 调用 `-55.1%`；平均耗时 `151.0s` → **`37.3s (4.05×)`**。
> - **读侧（492 篇真实 KB，v3b）**：`S1` 跨语种 Hit@1 `100.0% (15/15, cache 66.6%)`；`S2` 负例 FP `0/8`；`S3` Answer Grounding `100.0% (12/12, 压缩 95.6%)`；`S4b` `100.0% (P50 5.45s)`。

> [!evidence]- Evidence · ev-architecture-and-guards
> 支持：2-Phase Agentic Digest 为单遍统一引擎、7 个 KB 工具 + 按需非 KB 结构化工具、Top-2 未读门禁、Rule 2 分流、确定性 B/C 编译器（0 额外 LLM）、`enabled` 暂停开关、双模式脱敏、7 重守卫、`KBStore`、`SearchBudgets` 与月轮转 WAL 审计。
> 来源：`kb-digest-core:kb_digest_core/agent_digest.py`；`kb_digest_core/pipeline.py`；`kb_digest_core/config.py`；`kb_digest_core/search_engine.py`；`kb_digest_core/kb_store.py`；`kb_digest_core/guards.py`；`kb_digest_core/common.py`；`kb_digest_core/team_lifecycle.py`；`kb_digest_core/audit.py`（核验日期 2026-12-29）。

---

## 2. 支持矩阵与配置参考

### 2.1 支持的 Agent 与 2 个内置 KB 技能

仓库在 `skills/` 下随附完整技能包（已解耦 `~/.claude/` 路径），其中 `skills/kb/scripts/kb-tools.py` 按 `KB_CONFIG_PATH` → `KB_DIGEST_HOME/kb-config.json` → `~/.kb-digest/kb-config.json` 动态解析配置。

| Agent / 宿主 | 会话源标识 | 默认会话路径 | 技能安装支持 (`kb-digest agents`) |
|---|---|---|---|
| **Pi Agent** | `pi` | `~/.pi/agent/sessions` | `builtin`（`auto` 优先 symlink / Windows junction，否则受管 `copy`） |
| **OpenAI Codex** | `codex` | `~/.codex/sessions` | `builtin` |
| **Claude Code** | `claude` | `~/.claude/projects` | `builtin` |
| **Antigravity** | `antigravity` | `~/.gemini/antigravity/brain` | `builtin`（可选 `antigravity_default_cwd` 兜底） |
| **自定义 Agent** | `manual --input` | 任意归一化会话 JSON | 传入 `--skills-dir` 与 `--instruction-file` 安装 |
| **团队群聊网关** | Vendored Mirror | 宿主 `plugins/_shared/kb_digest_core/` | 不安装 `skills/`，仅镜像 31 个 `.py` 模块 |

| 内置技能 | 触发与职责 |
|---|---|
| **`kb`** | `/kb` 统一检索（`fast`/`rerank`/`answer`）与 `kb-tools.py` 索引/查询脚本 |
| **`kb-digest`** | `/kb-digest` 手动编译当前会话到 `cairn/` 与 `personal/` |

> [!note] 原 `kb-setup` / `kb-sync` / `kb-tidy` 技能已合并进 CLI
> - **`kb-setup`** → `kb-digest setup`（自动检测并执行 v1→v2 `kb-config.json` 迁移，保留 `.v1.bak` 备份；原 `kb-tools.py migrate` 已移除）。
> - **`kb-sync`** → `kb-digest sync [--remote <url>] [--dry-run] [--no-push]`（`cairn/` git remote 仅在首次 sync 时按需配置，含 LLM 三方冲突合并）。
> - **`kb-tidy`** → `kb-digest tidy [--dry-run] [--deep]`（`lint` + `update-index` 安全自动修复 + 可选 `--deep` LLM 语义巡检）。
> - 运行 `kb-digest agents install` 或 `setup` 会自动清理旧版受管退役技能副本（不触碰非受管目录）。

### 2.2 可插拔 `AgentRuntime`、LLM 后端与 5 个活跃阶段

- **Agent Runtime（`agent_runtime`）**：`auto`（默认自动解析）、`pi`、`openai`、`claude`、`codex`（已退役 `json-loop`，旧配置读取时自动迁移为 `auto`）。每个 Runtime 统一实现多轮工具会话（`run_tool_session` / `arun_tool_session`）与单轮 JSON 补全（`complete_json` / `acomplete_json`）。其中 `OpenAINativeAgentRuntime` 为纯 stdlib 实现，支持 `async`、429/5xx `Retry-After` 退避重试与多模态 `image_url` 工具返回。
- **LLM 后端（`default_backend`）**：`pi-rpc`、`openai-compat`、`claude-cli`、`codex-cli`（与上述 4 个原生 Runtime 一一对应）；团队网关亦可注入实现 `AgentRuntime` 的 `PydanticAIAgentRuntime`。
- **跨平台工具桥（`llm.py` / `agent_runtime.py`）**：POSIX 使用 `AF_UNIX` domain socket；Windows 无 AF_UNIX 场景自动回退到 `tcp://127.0.0.1:<port>` 回环套接字并附 192-bit HMAC 鉴权令牌。
- **Thinking 等级**：`off` / `minimal` / `low` / `medium` / `high` / `xhigh`。`setup` 第 3 步按模型自动推荐（DeepSeek 系列推荐 `high`，其余模型默认 `medium`）。
- **5 个活跃阶段（`STAGES`）**：
  - **KB Digest**：`agent_digest`（默认 `medium`，DeepSeek 等轻量模型建议设 `high`）、`critic`（默认 `medium`，含 `STAGE4_SANITIZE_PROMPT`）；
  - **检索 (`/kb`)**：`search_route`（默认 `off`）、`search_answer`（默认 `low`）；
  - **按需**：`growth`（默认 `medium`，仅 `kb-digest growth-summary` 触发）。
  历史配置中已废弃的阶段键（`extract`/`edit`/`reconcile`/`recall`/`route`/`verify`）在 `load_config()` 时自动丢弃，`kb_engine: "workflow"` 自动收敛为 `"agent"`。

### 2.3 独立配置目录 `~/.kb-digest/` 与关键默认值

默认主目录由 `$KB_DIGEST_HOME` 或 `~/.kb-digest` 决定；知识库映射文件默认由 `$KB_CONFIG_PATH` 或 `<home>/kb-config.json` 决定。目录结构：`kb-config.json`、`config.json`、`state.sqlite3`、`audit/.kb-audit-YYYY-MM.sqlite3`、`shadow/`、`writer.lock`、`launchd.*.log`。

| 字段 (`config.json`) | 默认值 | 说明 |
|---|---|---|
| `enabled` | `true` | 后台调度总开关；设为 `false` 立即暂停并保留游标 |
| `kb_engine` | `"agent"` | 唯一支持的 KB 编译引擎（旧值 `"workflow"` 自动收敛） |
| `agent_runtime` | `"auto"` | `auto \| pi \| openai \| claude \| codex` |
| `write_scope` | `[]` | 底层 `DigestConfig` / `init` 默认空数组（shadow）；交互向导 `setup` 默认选 `full`（`["cairn", "personal"]`） |
| `create_scope` | `null` | 允许新建文章的命名空间；`null` 继承 `write_scope`，`[]` 为仅更新 |
| `kb_scope` | `["cairn", "personal"]` | 允许读取和检索的命名空间集合 |
| `require_human_new_evidence` | `false` | 开启后阻断仅含机器人消息的新增写入证据 |
| `installed_agents` | `[]` | 已通过 `setup` / `agents install` 安装技能的 Agent 列表 |
| `idle_seconds` / `max_age_seconds` | `3600` / `18000` | 静默触发 / 持续活跃强制触发阈值（秒） |
| `max_jobs` / `tick_deadline_seconds` | `2` / `250` | 单次 tick 最大会话数与软截止时间（秒） |
| `allowed_cwds` / `exact_cwds` | `["~/code", "~/.codex/worktrees"]` / `["~"]` | 采集目录前缀白名单 / 精确白名单 |
| `activated_at` | `0.0` | Unix 时间戳起点；早于该时间修改的历史会话不参与后台扫描 |
| `update_kb_index` | `true` | 写入成功后自动调用内置 `skills/kb/scripts/kb-tools.py` 重建索引 |

> [!warning] `allowed_cwds` 禁止配置为文件系统根目录或家目录 `~`
> 前缀白名单若设为 `/`、`C:\` 或 `~`，校验会直接拒绝运行以防止误扫私密或系统会话。仅在家目录根下启动的会话请放入 `exact_cwds: ["~"]`；且 `~/.kb-digest/` 不得与工作目录、会话目录或知识库目录存在包含关系。

### 2.4 异常熔断预算表（`SearchBudgets` 与 `agent_digest`）

预算默认值按“避免异常无限循环”设定，正常查询通常远低于上限：

| 引擎 | 参数 | 默认值 | 说明 |
|---|---|---|---|
| **读侧 `SearchBudgets`** | `phase1_max_steps` / `phase2_max_steps` | `12` / `6` | Phase 1 / Phase 2 最大循环步数 |
| **读侧 `SearchBudgets`** | `per_turn_timeout` / `deadline_seconds` | `60s` / `300s` | 单轮 / 总墙钟超时 |
| **读侧 `SearchBudgets`** | `list_page_size` / `max_list_chars_per_turn` / `max_total_list_docs` | `50` / `24_000` / `600` | `list_folder` 单页条数、单轮字符与总文档上限 |
| **读侧 `SearchBudgets`** | `max_folders_per_call` / `max_total_folders` / `max_list_docs_per_turn` | `8` / `30` / `120` | 目录展开上限 |
| **读侧 `SearchBudgets`** | `max_actions_per_turn` / `max_search_in_kb_calls` / `max_noop_streak` | `6` / `8` / `3` | 单轮批处理动作数、`search_in_kb` 上限、空转熔断 |
| **读侧 `SearchBudgets`** | `max_read_articles` / `read_budget_per_article` / `max_total_read_chars` | `10` / `16_000` / `120_000` | 读文篇数、单篇字符与总字符上限 |
| **读侧 `SearchBudgets`** | `bm25_delta_limit` | `16` | Phase 2 BM25F 正交增量集合上限 |
| **写侧 `agent_digest`** | `max_steps` / `per_turn_timeout` / `deadline_seconds` | `20` / `180s` / `600s` | 写侧工具循环步数与超时 |
| **写侧 `agent_digest`** | `max_actions_per_turn` / `max_noop_streak` | `6` / `4` | 单轮批动作数与连续空转熔断 |
| **写侧 `agent_digest`** | `MAX_SEARCH_CALLS` / `MAX_READS` / `MAX_READ_CHARS` / `DEFAULT_READ_CAP` | `16` / `24` / `300_000` / `40_000` | 写侧检索与读文上限 |

> [!evidence]- Evidence · ev-matrix-config-budgets
> 支持：31 个 `.py` 文件清单、2 个内置技能、`STAGES`（5 项）、`VALID_AGENT_RUNTIMES`、`VALID_BACKENDS`、`DigestConfig` 默认值、`SearchBudgets` 与 `agent_digest` 常量。
> 来源：`kb-digest-core:kb_digest_core/config.py`；`kb_digest_core/maintenance.py`；`kb_digest_core/search_engine.py:L50-L72`；`kb_digest_core/agent_digest.py:L57-L60, L565-L571`；`kb_digest_core/agents.py`；`skills/*/SKILL.md`（核验日期 2026-12-30）。

---

## 3. 安装、日常操作、下游同步与卸载回滚

### 3.1 交互式 6 步安装（推荐）

**前置条件**：已安装 `Python >= 3.11`（零 `pip` / `uv` 第三方包依赖）；如使用 `pi` 后端，本机 `pi` CLI 已登录；如使用 `openai-compat`，环境已导出对应 API Key 变量。

```bash
cd ~/code/personal/kb-digest-core
python3 -B -W error -m unittest discover -s tests -v
python3 -m kb_digest_core.cli setup
```

`setup` 提供纯标准库跨平台箭头键 TUI（`↑/↓` 移动、`Space` 勾选、`a`/`n` 全选或清空、`/` 实时过滤、`Enter` 确认；非 TTY 环境自动回退数字菜单），包含 6 个步骤：

1. **`[1/6] Environment Precheck`**：校验 Python 版本与主目录 `~/.kb-digest/`。
2. **`[2/6] Knowledge Base Directory & kb-config.json`**：探测或创建 `kb-config.json`（不依赖 Obsidian，任意纯 Markdown 目录即可；目录缺失时会提示一键创建并初始化 `cairn/`、`personal/` 及各自 `index.md` / `log.md`）；若检测到旧版 v1 配置，自动执行 v1→v2 迁移（保留 `.v1.bak` 备份，`common` → `cairn`）。
3. **`[3/6] Digest Engine: LLM & Agent Runtime`**：实时探测 `pi --list-models` 与可用 Runtime（`auto`/`pi`/`openai`/`claude`/`codex`），选择后端、模型与模型感知的 `agent_digest` Thinking 等级（DeepSeek 推荐 `high`，其余默认 `medium`）。
4. **`[4/6] Coding Agents & Channels`**：多选安装 2 个内置 KB 技能（`kb`、`kb-digest`）的目标 Agent（并自动清理旧版受管退役技能）、自动探测工作目录与 `git config --get user.name`、开关 4 个可选通道。
5. **`[5/6] Write Safety Mode & Triggers`**：默认开箱即用模式为 **`full`**（可切为 `shadow` / `personal` / `update-only`），配置双触发与 `require_human_new_evidence`。
6. **`[6/6] Saving Configuration & Installing Selected Agent Skills`**：写入 `~/.kb-digest/config.json`、安装受管技能与 `.kb-digest-managed.json`、安装零依赖 CLI 启动垫片（POSIX：`~/.local/bin/kb-digest`；Windows：`~/.local/bin/kb-digest.cmd`，含 `# managed-by: kb-digest-core` 标记），并可选一键注册 5 分钟后台调度任务。

> 如安装后终端提示 `command not found: kb-digest`，请按 `setup` 结束提示将 `~/.local/bin` 加入 `PATH`，或直接使用提示中打印的完整解释器命令前缀。

**无头 / CI 初始化**（`init` 默认 `write_scope=[]`，正式写入请显式传 `--write-scope`）：

```bash
python3 -m kb_digest_core.cli init \
  --backend openai-compat --model gpt-4o-mini \
  --write-scope cairn personal --from-now
```

### 3.2 跨平台后台调度与日常命令速查

```bash
# 预览与安装后台调度（macOS LaunchAgent / Windows schtasks / Linux cron 模板）
kb-digest install --interval 300 --dry-run
kb-digest install --interval 300

# 开关与安全配置
kb-digest disable                                  # 暂停后台调度，保留游标
kb-digest enable                                   # 恢复后台调度
kb-digest config show                              # 脱敏查看当前配置（TTY 文本 / 管道 JSON）
kb-digest config set mode update-only              # 安全修改单项配置并重跑路径校验

# 技能管理与故障恢复
kb-digest agents list
kb-digest agents install claude codex --mode auto
kb-digest agents remove codex
kb-digest retry --all-paused                       # 清除退避/熔断标记，下个 tick 重试
kb-digest sync --remote <git-url>                  # 首次按需绑定 cairn/ 远端并同步 (含 LLM 冲突合并)
kb-digest sync --dry-run                           # 预览 incoming/ahead 状态，不修改仓库
kb-digest tidy --dry-run --deep                    # 巡检索引/断链 + 可选 LLM 语义检查 (不改写)
kb-digest tidy                                     # 自动修复 description_index_drift / missing_index_entries

# 统一检索、聚焦读取、手动整理与成长报告
kb-digest search "查询词" --mode fast --scope all
kb-digest search "查询词" --mode rerank --terms alias1 alias2 --agent-runtime auto --max-steps 12 --deadline 300
kb-digest search "具体问题" --mode answer --agent-runtime pi --max-read 10 --read-budget 16000
kb-digest read "cairn:path/to/article.md" --focus "查询词" --budget 4000
kb-digest manual --input /path/to/session.json --scope "只整理本次故障根因" --dry-run
kb-digest growth-summary --months 2026-11 2026-12
```

### 3.3 下游团队网关同步（Vendored Mirror）

`scripts/sync_vendor.py` 递归收集 `kb_digest_core/` 下全部 **31 个 `.py` 文件**（排除 `skills/`）写入目标镜像目录，并生成含 SHA-256 哈希的 `_VENDOR_MANIFEST.json`。

> [!warning] 禁止直接修改下游镜像目录 `plugins/_shared/kb_digest_core/`
> 所有核心修复必须先合入 `kb-digest-core` 并提交，再同步至下游。直接编辑镜像文件会导致 `--check` 与下游测试报错；且 `sync_vendor.py` 默认拒绝从未提交的脏工作区同步（本地临时调试需显式传 `--allow-dirty`）。

```bash
python3 -B -W error -m unittest discover -s tests -v
python3 scripts/sync_vendor.py /path/to/downstream/plugins/_shared/kb_digest_core
python3 scripts/sync_vendor.py /path/to/downstream/plugins/_shared/kb_digest_core --check
# 无上游源码的离线 CI 环境使用：
python3 scripts/sync_vendor.py /path/to/downstream/plugins/_shared/kb_digest_core --check --manifest-only
```

### 3.4 Homebrew Tap 安装、升级与发版（macOS / Linux）

```bash
# 安装
brew tap xingyu-shi/tap https://github.com/xingyu-shi/homebrew-tap.git
brew install xingyu-shi/tap/kb-digest
kb-digest --version

# 升级
brew update && brew upgrade xingyu-shi/tap/kb-digest

# 发版（打 annotated tag、推送主仓、更新 Formula 并推送 Tap）
python3 scripts/release_homebrew.py <version>
```

> [!note] GitHub Actions 自动更新 Formula
> 仓库提供 [.github/workflows/release-homebrew.yml](../.github/workflows/release-homebrew.yml)：推送 `v*` tag（或手动触发 `workflow_dispatch`）会自动跑单元测试、校验 Formula 语法并调用 `scripts/release_homebrew.py --tap-only` 更新 `xingyu-shi/homebrew-tap`。需在 `kb-digest-core` 的 `Homebrew-Tap` GitHub Actions Environment Secrets 中配置对 `xingyu-shi/homebrew-tap` 具备 `Contents: Read and write` 权限的 Fine-grained PAT（命名为 `HOMEBREW_TAP_TOKEN`）；未配置时会打印 warning 并跳过推送。

> 从本地开发仓库迁移至 Homebrew 后，运行一次 `kb-digest install` 与 `kb-digest agents install <agent> --force`，即可将 LaunchAgent 与技能软链切换到稳定的 `/opt/homebrew/opt/kb-digest/libexec`（升级不受 Cellar 版本号变化影响）。

### 3.5 卸载与回滚

```bash
kb-digest uninstall
```

卸载会停用并移除调度任务（macOS `launchctl bootout` + 删除 plist；Windows 删除计划任务），**默认保留 `~/.kb-digest/` 与全部知识库文件**。

> [!warning] `--purge-state` 会永久删除 `~/.kb-digest/` 整个目录
> 仅当确认不再需要历史会话游标、`config.json` 与月度审计库时才附加 `--purge-state`；知识库文章永远不会被卸载命令删除。

**macOS LaunchAgent 回滚**：`install` 覆盖旧 plist 前会自动备份至 `~/.kb-digest/local.kb-auto-digest.plist.bak`，如需回滚可拷贝回 `~/Library/LaunchAgents/local.kb-auto-digest.plist` 后重新 `launchctl bootout` + `bootstrap`。

> [!evidence]- Evidence · ev-setup-cli-sync-uninstall
> 支持：6 步 `setup` 向导、CLI shim 路径与标记、`enable`/`disable`/`config`/`agents`/`retry`/`audit --since --id --diff`、跨平台 `install`/`uninstall`、`sync_vendor.py` 仅镜像 `.py` 文件。
> 来源：`kb-digest-core:kb_digest_core/ux.py`；`kb_digest_core/cli.py`；`kb_digest_core/agents.py:L520-L565`；`scripts/sync_vendor.py:L57-L152`（核验日期 2026-12-29）。

---

## 4. 健康验证与异常排查

### 4.1 `kb-digest doctor`（13 项体检）

所有观测命令（`doctor`、`status`、`audit`、`config show`、`agents list`）在 TTY 终端默认输出可读文本，管道或附加 `--json` 时输出 JSON。健康判定标准：**退出码 `0` 且 `healthy: true`**。

| # | 检查项 (`check`) | 触发条件 | 正常标准 (`ok`) | 异常处置提示 |
|---|---|---|---|---|
| 1 | `python_version` | 常驻 | `Python >= 3.11` | 换用 Python 3.11+ 解释器 |
| 2 | `config` | 常驻 | `~/.kb-digest/config.json` 合法 | 运行 `kb-digest setup` 重新生成 |
| 3 | `enabled_mode` | 常驻 | `enabled: true` 且非 `shadow` | `kb-digest enable` 或调整 `mode` |
| 4 | `kb_roots` | 常驻 | `kb-config.json` 与命名空间隔离校验通过 | 检查 `vault_path` 与目录存在性 |
| 5 | `kb_tools` | 常驻 | 定位到 `skills/kb/scripts/kb-tools.py` | 设置 `KB_TOOLS_PATH` 或从仓库运行 |
| 6 | `llm_backend` | 常驻 | 二进制可执行或 API Key 环境变量已导出 | 登录 `pi`/`claude` 或导出 API Key |
| 7 | `agent_runtimes` | 常驻 | 显式配置的 Runtime 在本机可用 | 安装对应 CLI 或 `config set runtime auto` |
| 8 | `source_dirs` | 常驻 | 启用的 Agent 会话目录均存在 | 先启动对应 Agent 或更新 `sources.enabled` |
| 9 | `installed_agents` | 条件（已配置时） | 已勾选 Agent 的 2 个核心技能完整 | `kb-digest agents install <agent>` 修复 |
| 10 | `state_db` | 常驻 | 无 `paused` / `errored` 会话且无积压 `pending_publications` | `kb-digest retry --all-paused` |
| 11 | `audit_trail` | 常驻 | 可读月度审计目录与近期记录 | 检查目录权限 |
| 12 | `launchd_stderr` | 条件（日志存在时） | `bytes: 0` | 检查 `tail` 错误堆栈 |
| 13 | `scheduler` | 常驻 | 跨平台定时任务已注册/加载 | `kb-digest install` 重新安装 |

### 4.2 日常可观测命令

```bash
kb-digest doctor
kb-digest status
kb-digest audit --since 7d --limit 20
kb-digest audit --id 42 --diff
kb-digest audit --audit-dir /path/to/team_kb --month 2026-12 --diff
sqlite3 ~/.kb-digest/state.sqlite3 \
  "SELECT key, json_extract(record, '$.last_status') AS status, datetime(updated, 'unixepoch', 'localtime') AS updated_at FROM sessions ORDER BY updated DESC LIMIT 15;"
```

### 4.3 常见异常与排查矩阵

| 现象 / 错误码 | 根因 | 处理方法 |
|---|---|---|
| `command not found: kb-digest` | `~/.local/bin` 尚未加入 `PATH` | 按 `setup` 结束提示导出 `PATH` 或使用完整 Python 命令前缀 |
| `status=paused, reason=disabled-in-config` | `config.json` 中 `enabled: false` | 运行 `kb-digest enable` 恢复调度（游标完好） |
| `skipped / writer-busy` | 上一次 tick 仍在持有排他锁 | 正常保护（exit 0）；持续超过 10 分钟再检查僵死进程 |
| `paused_sessions` 非空 | 单会话连续失败触发熔断 | 用 `kb-digest status` / `audit` 定位原因，修复后执行 `kb-digest retry --all-paused` |
| `unread_canonical_required` / `HOLD` | Agent 试图新建与既有高重叠文档重复的新文件 | 正常硬门禁；Agent 会自动先 `read_article` 再决定更新或确认新建 |
| `toctou-conflict` | 执行期间目标文件被外部修改 | 正常保护；下个 tick 基于最新文件内容重试 |
| `bot_echo_only_source` | 仅含机器人回复而无人类新证据 | 正常防回声保护（开启 `require_human_new_evidence` 时） |
| `folder_permission_denied` | 跨目录移动或读写违反 `AccessPolicy` | 检查宿主 `rbac-policy.json` 目录权限 |
| `article_too_large` | 单篇文章超正文 88KB / 总 100KB 上限 | 写入前已安全拦截；拆分超长文档 |
| `drift_from_source` / `modified_vendored_file` | 下游镜像被直接修改或落后上游 | 合入 `kb-digest-core` 后重跑 `sync_vendor.py` |

> [!evidence]- Evidence · ev-doctor-and-troubleshooting
> 支持：`doctor` 13 项检查（11 常驻 + 2 条件项）名称与判定、`status`/`audit` 过滤参数、错误码与排查路径。
> 来源：`kb-digest-core:kb_digest_core/cli.py:L535-L700`；`kb_digest_core/agent_digest.py:L1011-L1023`；`kb_digest_core/ux.py:L290-L420`；`scripts/sync_vendor.py:L102-L127`（核验日期 2026-12-29）。
