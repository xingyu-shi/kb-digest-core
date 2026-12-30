<div align="center">

# kb-digest-core

**将你的 AI 编程会话自动整理为人可读、AI 易检索的 Markdown 知识库 —— 本地运行、零第三方依赖。**

[![Python >= 3.11](https://img.shields.io/badge/python-%3E%3D3.11-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![零依赖](https://img.shields.io/badge/dependencies-zero%20(stdlib)-059669)](#为什么选择-kb-digest-core)
[![支持平台](https://img.shields.io/badge/platforms-macOS%20%7C%20Linux%20%7C%20Windows-475569)](#快速开始)
[![Homebrew Tap](https://img.shields.io/badge/homebrew-xingyu--shi%2Ftap-FBB040?logo=homebrew&logoColor=white)](#快速开始)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

[English](README.md) | **简体中文**

[快速开始](#快速开始) · [工作原理](#工作原理) · [日常命令](#日常命令) · [实测效果](#实测效果) · [文档索引](#文档索引) · [参与贡献](#参与贡献)

</div>

---

## 为什么选择 `kb-digest-core`？

每周大量的架构决策、排查经验与工程约定都散落在数百条 AI 编程对话里。手工搬运难以持续，直接把原始记录塞进笔记又会把知识库变成噪音。

`kb-digest-core` 在后台自动扫描你的编程会话，先读取既有文档再做增量更新，把敏感信息隔离到私有目录，编译出结构清晰、互相链接的纯文本 Markdown 知识库（不绑定特定笔记软件，兼容 Obsidian、VS Code、Logseq、Git 或任意 Markdown 工具）—— 既方便人类顺畅阅读与编辑，也便于 AI Agent 精准检索和基于原文的引用问答。

- **零依赖，真正跨平台**：纯 Python `>= 3.11` 标准库实现，无需 `pip`、`uv`、向量数据库或 Docker，支持 macOS、Linux 与 Windows。
- **多 Coding Agent 原生适配**：自动发现 Pi、OpenAI Codex、Claude Code 与 Antigravity 会话，按你的选择安装 `kb` 和 `kb-digest` 技能。
- **优先更新而非碎片新建**：强制“先读后改”和重复新建门禁，让知识持续沉淀在原有文章中，避免产生大量重复草稿。
- **内建隐私与安全防线**：LLM 调用前自动脱敏；通过独立的 fail-closed 安全评审将团队可共享知识（`cairn/`）与私有笔记（`personal/`）严格隔离；并发写入受乐观版本校验保护。
- **高速混合检索与有据回答**：毫秒级本地词法检索（`--mode fast`）叠加可选的多轮 Agent 探索（`--mode rerank` / `--mode answer`），确保每条引用都来自实际读取过的原文。
- **单核双宿主，个人与团队通用**：既可在开发机独立运行，也能作为可验证镜像无缝嵌入团队群聊网关（支持目录级 RBAC 与按月审计）。

## 支持生态

| 领域 | 支持范围 |
|---|---|
| **Coding Agent** | Pi Agent、OpenAI Codex、Claude Code、Antigravity，及自定义会话 JSON（`manual`） |
| **Agent Runtime 与 LLM 后端** | `auto`、`pi`（`pi-rpc`）、`openai`（`openai-compat`）、`claude`（`claude-cli`）、`codex`（`codex-cli`），及宿主适配器（如 PydanticAI） |
| **内置技能** | `kb`（检索与索引工具）和 `kb-digest`（按需整理当前会话） |
| **知识库格式** | 纯 Markdown + YAML frontmatter + `[[wikilink]]`（不绑定特定工具，兼容 Obsidian、VS Code、Logseq、Git 等） |
| **知识输出** | 共享团队库（`cairn/`）、个人私有库（`personal/`）、任务看板（`tasks/`）、月度周报（`weekly/`）、学习与画像笔记 |
| **后台调度** | macOS `LaunchAgent`、Windows 计划任务（`schtasks`）、Linux `cron` / `systemd` 模板 |

## 快速开始

### Homebrew（macOS / Linux，推荐）

```bash
brew tap xingyu-shi/tap https://github.com/xingyu-shi/homebrew-tap.git
brew install xingyu-shi/tap/kb-digest
kb-digest setup
```

后续升级：

```bash
brew update && brew upgrade xingyu-shi/tap/kb-digest
```

### 源码运行（macOS / Linux / Windows）

```bash
git clone https://github.com/xingyu-shi/kb-digest-core.git
cd kb-digest-core
python3 -m kb_digest_core.cli setup
```

交互式 **6 步方向键安装向导**会自动迁移旧版 v1 `kb-config.json`（保留 `.v1.bak` 备份）、探测已安装的 Agent 与 LLM Runtime、安装 `kb` / `kb-digest` 技能和 `kb-digest` 启动脚本，并可选注册每 5 分钟运行的后台定时任务。

## 日常命令

### 检索与聚焦读取

```bash
# 本地瞬时检索（~27ms，零 LLM 调用）
kb-digest search "<query>" --mode fast --scope all

# 多轮 Agent 语义重排（可附带别名词）
kb-digest search "<query>" --mode rerank --terms alias1 alias2 --agent-runtime auto

# 基于已读原文的引用式回答
kb-digest search "<query>" --mode answer --scope all --agent-runtime pi

# 只读取大文档中的相关章节
kb-digest read "cairn:path/to/article.md" --focus "<query>" --budget 4000
```

### 同步、巡检与成长汇总

```bash
kb-digest sync --remote <git-url>       # 首次按需绑定 cairn/ 远端并同步（含 LLM 冲突合并）
kb-digest sync --dry-run                # 预览远端变更，不改动仓库
kb-digest tidy --dry-run --deep         # 检查断链、索引漂移及可选 LLM 语义巡检
kb-digest tidy                          # 安全自动修复索引漂移
kb-digest growth-summary --months 2026-11 2026-12
```

### 运维与审计

```bash
kb-digest status                        # 查看队列数量、今日/近 7 天写入与模型路由
kb-digest doctor                        # 13 项健康体检（配置、Agent、数据库与调度器）
kb-digest audit --since 7d --diff       # 按月查看审计记录与 unified diff
kb-digest enable                        # 恢复后台运行（`disable` 暂停并保留游标）
kb-digest retry --all-paused            # 重置因连续失败被暂停的会话
kb-digest install --interval 300        # 安装或刷新后台定时任务
```

## 工作原理

![kb-digest-core 统一分层架构图](docs/architecture.zh-CN.svg)

1. **采集与脱敏**：扫描已启用 Agent 中静默或超时的会话，执行确定性密钥脱敏，并通过前缀哈希窗口仅切取未消化轮次。
2. **先读后改整理**：受约束的 Agent 工具循环检索既有文章、提出局部增量修改或受门禁控制的新建，经确定性编辑守卫校验（按需零额外 LLM 生成任务看板与周报）。
3. **独立安全评审**：在干净上下文中执行 fail-closed 复核，阻止敏感或不确定内容进入共享 `cairn/`，按宿主策略分流至 `personal/` 或安全跳过。
4. **混合检索与审计**：同时提供极速词法命中与两阶段有界探索（校验引用必来自已读原文），所有写入按月记录到 WAL SQLite 审计库。

交互版数据流浏览器请在本地用浏览器打开 [`docs/architecture.zh-CN.html`](docs/architecture.zh-CN.html)。完整配置项、安全守卫与排障指南见 [`docs/HANDBOOK.md`](docs/HANDBOOK.md)。

## 实测效果

测试于 `2026-12-29`（前沿 flash 模型，`pi`，`low` thinking）。

### 写侧整理（47 个编程会话，对比旧五阶段工作流）

| 指标 | 旧工作流 | `kb-digest-core` | 变化 |
|---|---:|---:|---:|
| 出现报错或修复的会话 | — | **0 / 47** | — |
| 严格既有文章 `UPDATE` 准确率 | 63.8% (60/94) | **78.7% (74/94)** | **+14.9 pp** |
| 总写入次数 | 116 | **57** | **-51%** |
| 非必要新建文件 | 12 | **2** | **-83%** |
| 未缓存 Token 消耗 | 基线 | — | **-73.7%** |
| 单会话平均耗时 | 151.0s | **37.3s** | **4.05× 加速** |

### 读侧检索（492 篇 Markdown 知识库）

| 评测项 | 结果 |
|---|---|
| 跨语种概念检索（Hit@1） | **100.0%**（15/15，缓存命中 66.6%） |
| 知识库外负例误报 | **0 / 8** |
| 引用式回答（引用准确率） | **100.0%**（12/12，上下文压缩 95.6%） |
| 跨语种召回（P50 耗时） | **100.0%**（5.45s） |

## 文档索引

| 文档 | 内容 |
|---|---|
| [README.md](README.md) | 英文版 README（默认首页） |
| [docs/HANDBOOK.md](docs/HANDBOOK.md) | 架构原理、配置参考、支持矩阵、体检项与故障排查手册 |
| [docs/architecture.zh-CN.svg](docs/architecture.zh-CN.svg) · [英文版](docs/architecture.svg) | 4 层统一架构静态全景图 |
| [docs/architecture.zh-CN.html](docs/architecture.zh-CN.html) · [英文版](docs/architecture.html) | 离线交互版架构浏览器（本地用浏览器打开） |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 开发约束、测试命令、下游镜像同步与 Homebrew 发版流程 |
| [evals/README.md](evals/README.md) | 评测套件说明（`evals/local/` 已加入 `.gitignore`） |

## 参与贡献

欢迎提交 Issue、PR 或文档改进。开发规范、零依赖约束、下游镜像同步与发版流程请参见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 开源协议

MIT © 2026 xingyu-shi。详见 [LICENSE](LICENSE)。
