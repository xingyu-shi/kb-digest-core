<div align="center">

# kb-digest-core

**本地运行、零依赖的知识库整理与检索引擎 —— 将 AI 编程会话持续沉淀为人可读、Agent 可快速检索的纯文本 Markdown 知识库。**

[![Python >= 3.11](https://img.shields.io/badge/python-%3E%3D3.11-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![零依赖](https://img.shields.io/badge/dependencies-zero%20(stdlib)-059669)](#核心特点)
[![支持平台](https://img.shields.io/badge/platforms-macOS%20%7C%20Linux%20%7C%20Windows-475569)](#快速开始)
[![Homebrew Tap](https://img.shields.io/badge/homebrew-xingyu--shi%2Ftap-FBB040?logo=homebrew&logoColor=white)](#快速开始)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

[English](README.md) | **简体中文**

[典型场景](#典型场景) · [核心特点](#核心特点) · [使用示例](#使用示例) · [快速开始](#快速开始) · [常用命令](#常用命令) · [工作原理](#工作原理) · [实测参考](#实测参考) · [文档索引](#文档索引)

</div>

---

## 它做什么

平时在和 AI 结对编程时，设计决策、排查结论和项目约定会自然出现在对话里，但分散在各个工具的历史记录中，后续很难再找回或复用。

`kb-digest-core` 会在后台把这些会话整理成结构清晰、互相链接的 Markdown 文档，并在主题演进时直接更新既有文章，方便你和不同的 Agent 共用同一份知识库。

1. **照常工作**：继续使用 Pi、Codex、Claude Code 或 Antigravity。
2. **后台自动沉淀**：先读已有文档再做增量修改，尽量减少重复新建，并避免敏感内容进入共享目录。
3. **随处快速检索**：在终端或 Agent 中毫秒级查文档，或获取附带引用校验的回答。

## 典型场景

- **在 Codex 排查完 Bug，换到 Claude Code 直接复用经验** — 某个 Agent 里踩过的坑、冷门 SDK 怪癖和根因修复结论，无需反复翻聊天记录或重新排查，其他 Agent 通过 `/kb` 即可立刻查到。
- **换电脑、重装系统也不“失忆”** — 更换设备、重装环境或切换 AI 工具通常会丢掉全部本地对话上下文。这里的一切都是纯 Markdown 文件，配合 Git（`kb-digest sync`）同步，新机器 clone 下来就能为所有 Agent 完整恢复工程记忆。
- **把个人排障安全沉淀为团队共享知识** — 架构决策、排障手册与服务避坑进入共享目录 `cairn/`（可通过 Git 同步给队友与新人入职），本地路径、草稿和个人 TODO 留在 `personal/`，中间由密钥脱敏和独立的 fail-closed 安全评审严格把关。
- **文档随代码一起演进，不再过期打架** — 后续会话里修改了重试策略、端口或接口契约时，“先读后改”会直接原位更新原有文章，而不是越攒越多互相矛盾的 `v2-final.md`。
- **周报与绩效总结省心省力** — 可选的确定性通道会在整理时零额外 LLM 开销地维护 `tasks/` 和 `weekly/YYYY-MM.md`，需要回顾季度/半年成果时运行 `kb-digest growth-summary` 即可按需汇总。
- **几个月后再回老项目，几秒找回上下文** — 只需用中文或英文提问（`--mode answer`），就能搞清某个 workaround 或设计取舍当初为什么这么做，且每条引用都经过实际已读文件校验。

## 核心特点

- **人机双读的 Markdown，无工具锁定** — 纯 `.md` + YAML frontmatter + `[[wikilink]]`。可用 Obsidian、VS Code、Logseq 或 Git PR 直接浏览与编辑，无需云端记忆服务或额外维护向量数据库。
- **持续更新而非原始记录堆积** — 结合“先读后改”和重复新建门禁，将新结论并入已有文章（**非必要新建 -83%**，**冗余写入 -51%**），保持知识库整洁。
- **内建隐私与安全边界** — 调用 LLM 前先做脱敏；通过独立的 fail-closed 安全评审隔离个人笔记（`personal/`）和团队共享库（`cairn/`）；每次写入都记录为可 diff 的按月 SQLite 审计日志。
- **零依赖，适配多个 Agent** — 纯 Python `>= 3.11` 标准库（`0` 第三方包）。既可在 macOS / Linux / Windows 本地独立运行，也可嵌入团队群聊网关（带目录级 RBAC）。

## 使用示例

```bash
# 1. 后台定时静默整理，随时一眼看进度
$ kb-digest status
KB Digest Status: ACTIVE — full
Queue: due=0  up_to_date=12  pending_pub=0  audit_months=2026-12
Activity:
  Today:   1 created, 3 updated (4 runs)
  Last 7d: 4 created, 11 updated

# 2. ~27ms 本地秒查，零 LLM 消耗
$ kb-digest search "retry backoff limit" --mode fast --scope all

# 3. 带原文引用校验的问答（每条引用都确认来自真实读过的文件）
$ kb-digest search "队列重试为什么暂停了？" --mode answer --scope all --agent-runtime pi

# 4. 长文档只切片读你关心的章节
$ kb-digest read "cairn:projects/payments/retries.md" --focus "backoff" --budget 4000
```

## 快速开始

### Homebrew（macOS / Linux，推荐）

```bash
brew tap xingyu-shi/tap https://github.com/xingyu-shi/homebrew-tap.git
brew install xingyu-shi/tap/kb-digest
kb-digest setup
```

后续一键升级：

```bash
brew update && brew upgrade xingyu-shi/tap/kb-digest
```

### 源码运行（macOS / Linux / Windows）

```bash
git clone https://github.com/xingyu-shi/kb-digest-core.git
cd kb-digest-core
python3 -m kb_digest_core.cli setup
```

交互式 **6 步方向键安装向导**会自动初始化任意纯 Markdown 目录（无需安装 Obsidian）、自动迁移旧版 v1 配置（留存 `.v1.bak` 备份）、探测已安装的 Agent 与 LLM Runtime、装好 `kb` / `kb-digest` 技能和 `kb-digest` 命令入口，并可选开启每 5 分钟一次的后台自动整理。

## 支持生态

| 领域 | 支持范围 |
|---|---|
| **Coding Agent** | Pi Agent、OpenAI Codex、Claude Code、Antigravity，及自定义会话 JSON（`manual`） |
| **Runtime 与后端** | `auto`、`pi`（`pi-rpc`）、`openai`（`openai-compat`）、`claude`（`claude-cli`）、`codex`（`codex-cli`），及宿主适配器（如 PydanticAI） |
| **内置技能** | `kb`（检索与索引工具）和 `kb-digest`（按需整理当前会话） |
| **知识库格式** | 纯 Markdown + YAML frontmatter + `[[wikilink]]`（兼容 Obsidian、VS Code、Logseq、Git 或任意编辑器） |
| **输出内容** | 共享团队库（`cairn/`）、个人笔记（`personal/`）、任务看板（`tasks/`）、月度周报（`weekly/`）、学习与画像笔记 |
| **后台调度** | macOS `LaunchAgent`、Windows 计划任务（`schtasks`）、Linux `cron` / `systemd` 模板 |

## 常用命令

```bash
# 检索与切片读取
kb-digest search "<query>" --mode fast --scope all
kb-digest search "<query>" --mode rerank --terms alias1 alias2 --agent-runtime auto
kb-digest search "<query>" --mode answer --scope all --agent-runtime pi
kb-digest read "cairn:path/to/article.md" --focus "<query>" --budget 4000

# 同步、巡检与汇总
kb-digest sync --remote <git-url>       # 首次按需绑定 cairn/ 远端并自动处理冲突合并
kb-digest tidy --dry-run --deep         # 检查断链、索引漂移及可选 LLM 语义巡检
kb-digest tidy                          # 安全自动修复索引漂移
kb-digest growth-summary --months 2026-11 2026-12

# 运维与审计
kb-digest status                        # 精确队列计数、今日/7 天写入与模型路由
kb-digest doctor                        # 13 项健康体检
kb-digest audit --since 7d --diff       # 按月审计日志与 unified diff
kb-digest enable                        # 恢复后台整理（`disable` 暂停并保留游标）
kb-digest retry --all-paused            # 重试因连续失败暂停的会话
kb-digest install --interval 300        # 安装或刷新后台定时任务
```

## 工作原理

![kb-digest-core 统一分层架构图](docs/architecture.zh-CN.svg)

1. **采集与脱敏** — 发现已启用 Agent 中静默或超时的会话，执行确定性密钥脱敏，通过前缀哈希窗口只切取未消化轮次。
2. **先读后改整理** — 有界 Agent 工具循环探索既有文档、提交局部修改或受门禁的新建，经确定性守卫校验（按需零额外 LLM 同步更新任务看板与周报）。
3. **独立安全评审** — 在干净上下文中执行 fail-closed 复核，把关每一条共享 `cairn/` 写入；敏感或不确定条目自动分流至 `personal/`（或在纯团队宿主安全跳过）。
4. **混合检索与审计** — 同时提供毫秒级词法命中与两阶段有界探索（引用必经已读校验），所有写入按月记录到 WAL SQLite 审计库。

本地用浏览器打开 [`docs/architecture.zh-CN.html`](docs/architecture.zh-CN.html) 可交互式查看数据流；完整配置参考与排障指南见 [`docs/HANDBOOK.md`](docs/HANDBOOK.md)。

## 实测参考

测于 `2026-12-29`（前沿 flash 模型，`pi`，`low` thinking）：

| 指标 | 结果 | 说明 |
|---|---|---|
| **本地检索延迟** | **~27 ms** | `--mode fast`，零 LLM 调用 |
| **跨语种检索 Hit@1** | **100.0% (15/15)** | 492 篇 Markdown 知识库，缓存命中 66.6% |
| **引用式回答准确率** | **100.0% (12/12)** | 上下文压缩 95.6%，库外负例误报 **0 / 8** |
| **跨语种召回（P50）** | **100.0% (5.45s)** | 492 篇 Markdown 知识库 |
| **既有文章 `UPDATE` 准确率** | **78.7% (74/94)** | 47 个会话对比五阶段工作流 **+14.9 pp**（实用口径 `90.4%`） |
| **更少噪音、更省更稳** | **-83%** 新建 · **-51%** 写入 | **-73.7%** 未缓存 Token · **4.05×** 加速（平均 `37.3s`，`0/47` 报错） |

## 文档索引

| 文档 | 内容 |
|---|---|
| [README.md](README.md) | 英文版 README（默认首页） |
| [docs/HANDBOOK.md](docs/HANDBOOK.md) | 架构深挖、配置参考、体检项与故障排查手册 |
| [docs/architecture.zh-CN.svg](docs/architecture.zh-CN.svg) · [英文版](docs/architecture.svg) | 4 层统一架构静态图 |
| [docs/architecture.zh-CN.html](docs/architecture.zh-CN.html) · [英文版](docs/architecture.html) | 离线交互版数据流浏览器（本地用浏览器打开） |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 开发约束、测试命令、下游镜像同步与 Homebrew 发版流程 |
| [evals/README.md](evals/README.md) | 评测套件说明（`evals/local/` 已加入 `.gitignore`） |

## 参与贡献

欢迎提 Issue、PR 或文档改进 —— 详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 开源协议

MIT © 2026 xingyu-shi。详见 [LICENSE](LICENSE)。
