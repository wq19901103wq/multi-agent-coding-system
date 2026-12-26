# MAC · Multi-Agent Coding System

**用零散的几分钟，推进需要几小时的开发任务。**

MAC 让你在手机上用飞书指挥自己电脑上的 Coding Agent。出门前交代目标，午休时决定一次兼容性取舍，下班前看改动和验收证据。主机负责读写仓库、运行工具和维护会话，手机负责接收进展和做决定。

**决定背后的理由也值得留下。** Project Lead 负责在真实仓库里执行。Project Owner 从你给出的理由、纠正和选择中提炼项目经验，下一次交付时帮你发现容易漏掉的验收条件。

[看一次交互](#为什么做-mac) · [Owner 如何理解你](#project-owner-的设计) · [技术架构](#架构与核心概念) · [Harness 中立](#harness-中立) · [Harness RSI](#harness-rsi)

[安装](#安装与首次启动) · [飞书接入](#飞书接入) · [命令速查](#飞书命令速查) · [排障](#常见问题与排障) · [文档导航](#文档导航)

## 公开版本与能力边界

**下面的安装、配置和命令说明以 `main` 为准。** 使用发布包时，请对照标签内的文档。只需为要用的助手准备客户端、配置和认证。

| 从哪里获取 | 这份代码提供什么 |
| --- | --- |
| [正式发布包 v0.1.0](https://github.com/wq19901103wq/multi-agent-coding-system/releases/tag/v0.1.0) · [对应说明](https://github.com/wq19901103wq/multi-agent-coding-system/blob/v0.1.0/README.md) | 飞书项目会话、目录绑定、问题与审批卡片、Owner 审阅。可选 Codex、Kimi 作为主助手。 |
| [默认分支 main](https://github.com/wq19901103wq/multi-agent-coding-system/tree/main) | 主助手可选 Codex、Kimi、Claude Code、DeepSeek Harness（DSH）。提供 `/multi` 按需派工、隔离工作副本和补丁校验，支持按项目启用 [Harness RSI](#harness-rsi) 和 [JEV 偏好提示](docs/owner-choice-jev.md)，两项默认关闭。 |
| [开发分支 codex/rebuild-core](https://github.com/wq19901103wq/multi-agent-coding-system/tree/codex/rebuild-core) | [开发快照 76c128a](https://github.com/wq19901103wq/multi-agent-coding-system/tree/76c128a355a70a9b42610b000eaecc1e165c7d63) 的代码已合入 `main`。使用下文介绍的功能，直接克隆 `main` 即可。 |

**从旧版升级时请注意 Owner 权限的变化。** `v0.1.0` 的 Owner 在已有授权内可以代答。`main` 的 Owner 只给建议，JEV 预测也不会代你提交选择。审批由助手的原生选项和项目授权决定，详见[各助手的权限差异](#harness-中立)。

<details>
<summary>展开完整导航</summary>

- [公开版本与能力边界](#公开版本与能力边界)
- [设计思路与选择优先](#为什么做-mac)
- [Project Owner 的设计](#project-owner-的设计)
- [架构与核心概念](#架构与核心概念)
- [Harness 中立](#harness-中立)
- [Harness RSI](#harness-rsi)
- [能做什么](#能做什么)
- [安装与首次启动](#安装与首次启动)
- [配置参考](#配置参考)
- [飞书接入](#飞书接入)
- [使用示例](#使用示例)
- [飞书命令速查](#飞书命令速查)
- [Project Owner 与执行后端](#project-owner-与执行后端)
- [运行维护与安全](#运行维护与安全)
- [常见问题与排障](#常见问题与排障)
- [仓库目录与代码结构](#代码结构)
- [开发与验证](#开发与验证)
- [与 Orca、Multica 的比较](#mac-与-orca-和-multica)
- [文档导航](#文档导航)
- [使用许可](#使用许可)

</details>

## 为什么做 MAC

助手可以连续工作几个小时，你能看项目的时间却常常散落在通勤、会议和午休之间。每次打开手机，你最想知道的可能只有三件事。**现在做到哪了？为什么需要我？我点下去会改变什么？**

以订单导出为例。客户说 Excel 打开全是乱码，而自动化测试一直是绿的。下面是一次示意交互。

**08:40　出门前，把问题交给真实仓库**

先发送 `/open /Users/me/src/shop` 打开已授权目录，再发一条消息。

```text
复现客户反馈的 CSV 中文乱码，补回归用例并修复。
已有对账程序依赖导出接口，保持兼容。
```

**12:15　午休时，决定改动影响谁**

> **下载和对账共用一段导出代码。要改哪个入口？**
>
> 客户用 Excel 打开下载文件。对账程序按列名读第一列，统一添加 UTF-8 BOM 可能改变它读到的列名。
>
> - **只改下载入口**　给下载的 CSV 加 BOM，对账接口保留原字节格式。
> - **增加 XLSX 下载**　保留现有 CSV 下载和接口，多维护一种导出格式。
>
> **你的补充**　选第一项，再给对账接口加一个字节级回归用例。

**18:20　下班前，看到证据和仍未验证的部分**

> **主助手（Project Lead）**　下载文件通过编码检查，对账接口的回归用例通过。尚未在客户使用的 Excel 版本中打开样例。
>
> **Project Owner**　上次你指出，脚本能读出中文，客户打开仍可能乱码。建议用目标版本的 Excel 打开样例，核对中文、首列和金额。
>
> **补做 Excel 验收** · **先到这里**

### 选择优先

手机上的一次点选需要有清楚的后果。能从代码、工具或项目记录里查到的事实，先由助手查。遇到需要人判断的分歧，卡片把选择和影响放在一起。

| 你看到的卡片 | 这次决定什么 | 提交之后 |
| --- | --- | --- |
| 问题卡 | 哪种兼容性取舍更合适 | 答案回到正在等待的原生请求 |
| 审批卡 | 允许哪项操作，持续多久 | 按助手实际提供的权限范围回复，留下回执 |
| Owner 建议卡 | 交付之后是否值得继续 | 选择执行才发起新工作，收尾只留记录 |

问题卡点选后还要提交。另发一条普通消息可以补充要求，原问题仍然保留。已读、沉默和预测分数都不能替你作决定。

## Project Owner 的设计

**“这次选第一项”是一次决定。“客户验收用 Excel，脚本通过还不够”是一条能迁移到下个任务的经验。**

下次交付换成 XLSX 月报，原来的 BOM 修复已经用不上了。Owner 仍然可以发现缺口——谁用客户实际使用的软件打开过这份文件？如果这次只是内部数据核对，沿用同一条标准又会多做无用功。理解你的经验，也需要理解它的适用范围。

### 它怎样理解你

1. **保留当时的选择空间。** 记录问题、你看到的选项、最终选择、来源和相关上下文。同样一句“可以”，要结合你回复的那张卡才知道具体同意了什么。
2. **区分一次选择和长期原则。** 明确说出的长期规则记为 `explicit`。从行为归纳的 `inferred` 原则至少要有两处独立的真人来源。临时例外留在项目历史，后续纠正优先。
3. **在下一次交付时使用。** 完整结果送达后，已启用的 Owner 在隔离的临时会话里结合最新指令、本轮公开报告、最近五轮和相关原则审阅。它能指出依据和缺口，无需读取源码、工具原始输出或助手间的私有对话。

### 经验怎样影响下一次建议

“还没在 Excel 里打开”这句话，放在三种委托里有三种处理方式。

| 你交办的范围 | MAC 接下来怎么做 |
| --- | --- |
| 修好并用 Excel 验收 | 若已有进展、仍欠明确交付且无需新授权，可在原会话续做并公开说明 |
| 只修导出，给我测试结果 | Owner 可以建议补验，等你选择后再开始 |
| 先到这里 | 保留报告和决定，停止推进 |

**Owner 只有建议权。** 由 MAC 核对原指令和交付记录，判断是否可以续做。Owner 不能代答审批、派工或决定发布。用 `/owner off` 暂停当前项目审阅，`/owner on` 恢复。

**预测偏好和获得授权分开处理。** 可选的 [JEV 实验](docs/owner-choice-jev.md)分别研究一张卡是否得到回应，以及你在可执行方案中倾向哪一个。没点选可能只是当时没空。偏好提示只在有多个可执行方案、最高分唯一且严格高于阈值时显示。`/jev` 默认阈值为 1，提示关闭。模型不会自动提交选择。

[Owner 审阅逻辑](src/mac_system/core/project_owner.py) · [项目记录与原则](src/mac_system/models.py) · [偏好提示](src/mac_system/core/owner_jev.py)

## 架构与核心概念

**服务重启时，如何区分“还没做完”和“做完了但没发出去”？** MAC 让原生助手管理执行，把用户意图、运行状态和交付回执分别持久化。这样，恢复时可以针对缺失的那一步采取行动。

```mermaid
flowchart TB
    Phone["飞书私聊 · 指令、补充、选择"] --> Inbox["回调接收与去重"]
    Inbox --> Host["MAC · 项目和会话绑定"]
    Host <--> State[("SQLite · 会话、决定、交付记录")]
    Host <-->|"原生请求与事件"| Lead["Project Lead · 持久会话"]
    Lead <--> Repo["本机 Git 工作目录"]
    Lead <-->|"MCP 派工与补丁"| Workers["隔离的助手副本"]
    Host --> Outbox["持久投递队列"]
    Outbox -->|"进度、问题、结果"| Phone
    Outbox -->|"完整结果送达后"| Owner["Project Owner · 临时审阅"]
    State -->|"有来源的经验"| Owner
    Owner -->|"建议与理由"| Outbox
```

### 一次选择怎样跨过断线和重启

在 [SQLite 数据模型](src/mac_system/models.py)中，`RootAgentSession` 记录助手正在处理哪一轮，`ProjectHistoryRound` 保留这一轮的指令与结果，`NotificationOutbox` 追踪每次投递，`CardProjection` 记录卡片在聊天中的展示状态。执行完成、消息送达、用户确认各有独立证据。

| 发生故障的位置 | MAC 能核对什么 | 恢复动作 |
| --- | --- | --- |
| 同一次点击被飞书重复投递 | [回调收据](src/mac_system/feishu/callback_inbox.py)和原问题的提交状态 | 识别重复事件，已处理的决定不重复执行 |
| 已选执行，主助手还没接到任务 | [决定与项目历史](src/mac_system/core/root_agent.py)中保存的来源、选中范围和会话 | 核对最新真人指令，恢复尚未交接的部分 |
| 执行中服务重启 | [原生会话记录](src/mac_system/core/root_sessions.py)中的线程、轮次和中断状态 | 核对已有成果与进程，在原会话续接未完任务 |
| 测试已完成，结果卡只送达了一部分 | [投递队列](src/mac_system/core/notification_service.py)中的去重键、分页记录和消息回执 | 补投缺失报告，完整送达后才触发 Owner 审阅 |

**会话（Thread）可以延续，执行轮次（Turn）可以更换。** 重启后可能在同一线程开启新轮次，普通终端进程仍可能中断。[独立托管试点](docs/manifest-jobs.md)目前只覆盖显式提交的发布文件批量校验。

**外部操作还要向目标系统核实。** 比如 Git 推送后连接断开，恢复时先对比远端分支和本地提交号，再决定是否仍需推送。

### 多助手怎样并行改同一个仓库

主助手可以独立完成任务，也能按需派工。例如一位助手修改下载入口，另一位补对账兼容性用例。写任务先声明互不重叠的文件路径，各自在隔离副本中工作。返回的补丁包含可核对的基线。主助手收取结果、审阅差异，再按任务名和补丁标识应用。

如果你在这段时间里改了同一个文件，MAC 会检查文件内容摘要和模式，遇到基线冲突就停下。合并后的验证仍由主助手负责。**任务返回、补丁落地、验证通过、独立审阅放行是四件不同的事。**

[派工接口](src/mac_system/core/delegation_tools.py) · [补丁隔离与应用](src/mac_system/agents/delegation_workspace.py) · [并发改动测试](tests/test_delegation_workspace.py)

## Harness 中立

Harness 是管理模型对话、工具调用、上下文和执行循环的客户端。MAC 在[适配器注册表](src/mac_system/agents/adapters.py)里登记它能做什么，通过[主助手接口](src/mac_system/agents/root_runtime.py)处理会话生命周期。以 Claude Code 经 OpenRouter 调用模型为例，Claude Code 负责会话和工具，OpenRouter 决定请求发往哪个渠道，模型负责推理。三者可以分别配置。

同一句“保留原接口”，在不同助手上有不同的送达方式。权限卡也必须忠实反映客户端能兑现的范围。

| 主助手 | 运行中补充要求 | 用户手动选择「本会话允许」 |
| --- | --- | --- |
| [Codex](src/mac_system/agents/codex_runtime.py) | 原生 `turn/steer` | 按原生选项展示。电脑操作还要验证本机插件、当前调用、目标应用和会话授权选项 |
| [Claude Code](src/mac_system/agents/claude_runtime.py) | 通过 SDK 追加输入 | SDK 为当前工具明确提供一条可完整展示的会话允许规则时展示 |
| [Kimi Code](src/mac_system/agents/kimi_runtime.py) | Wire 原生追加 | 将明确选择映射为 `approve_for_session` |
| [DeepSeek Harness](src/mac_system/agents/dsh_runtime.py) | ACP 暂无追加能力，保存到下一轮 | 当前客户端只提供按次允许或拒绝 |

例如，插件可能将 Chrome 应用访问标为高风险，即使只是查看窗口状态，MAC 也会等你选择。对已授权的低风险操作，MAC 只按次自动批准。官方插件升级时，[来源校验](src/mac_system/agents/codex_computer.py)会核对应用签名、内置清单、注册参数和实际运行的桥接进程。无法确认来源就保留人工审批。

[接入新助手](docs/coding-agent-integration.md) · [原生审批测试](tests/test_native_approval.py) · [Chrome 接入](docs/chrome-browser.md)

## Harness RSI

**Owner 从你的纠正中学习验收标准。Harness RSI 从执行失败中学习下次开工前该查什么。** 这两类反馈分开保存，避免把工具故障误当成用户偏好。

假设隔离副本里的 `verify_shell` 执行 `ruff` 时找不到命令。MAC 将 [Harness RSI](https://github.com/zgcagi/Harness-RSI#definition) 的思路用于一个可以回测的具体问题。

1. **观察**　只从明确的缺失错误中提取内置清单里的命令或模块。一次普通的测试失败不会触发学习。
2. **调整**　按项目 ID 和工作目录分组，读取近 7 天内最近 20 项符合条件的离线诊断，把尚未恢复的依赖加入检查项。
3. **重测**　下次派工时在实际验证环境查找。已确认恢复的检查项退出清单，证据不足时保留未知状态。
4. **评估**　对照固定检查与扩展检查，分别看提前发现了多少次、提醒后是否再次失败、原验证是否真正完成。预警变多本身无法证明返工减少。

试用默认关闭。用 `/multi rsi on` 在当前项目开启，`/multi rsi` 查看，`/multi rsi off` 关闭。运行中修改留到下一轮生效。它只调整开工提醒，不安装依赖、拦截命令、改派助手或训练基础模型。

[环境诊断](src/mac_system/agents/environment_doctor.py) · [历史范围与反馈](src/mac_system/core/delegation.py) · [离线对照报告](scripts/report_harness_rsi.py) · [回归用例](tests/test_environment_doctor.py)

## 能做什么

| 要做的事 | 在飞书里怎么操作 |
| --- | --- |
| 开始一个项目 | `/create` 新建，或用 `/open` 打开允许访问的已有仓库 |
| 换助手或模型 | 用 `/agent` 查看项目助手，用 `/model` 查看当前助手的可选配置 |
| 安排独立工作 | `/multi` 查看派工模式、每批任务上限和当前设置来源 |
| 处理问题与审批 | 查看原问题和权限范围，在卡片上提交选择并收到回执 |
| 跟踪结果 | 在进度和结果卡查看执行助手、已知模型、用量和验证结论 |
| 暂停或停止 | `/pause` 暂停项目，`/stop` 中断当前执行，已完成的文件改动保留 |

### 项目与会话

| 概念 | 含义 | 什么操作会改变它 |
| --- | --- | --- |
| Project | 长期工作单元，关联固定目录、执行状态和管理历史 | `/create`、`/open` 创建或打开；`/use` 切换 |
| 工作目录 | Agent 实际读写的文件位置 | 随 Project 切换。`/info` 查看真实路径 |
| Thread | 当前项目的持久 provider 对话 | 正常多轮复用。`/new` 新建对话 |
| Turn | 一次执行轮次 | 空闲时发送消息启动新一轮；运行中能否直接追加取决于后端的原生能力 |

当前项目选择以“机器人账号 + 飞书聊天 + 用户”为边界。不同项目或聊天不会自动共享对话。
即使打开同一个目录，不同聊天也各自保留项目与 thread。**目录文件仍是共享资源**，需要用
Git/worktree 等边界避免并发修改。`/close` 只关闭当前选择，不删除项目文件。

### 执行、交付与恢复

飞书通过 WebSocket 接收消息和卡片操作。只有时间线上最新的活动卡可以原地更新。你发出新消息、提交选择或完成审批后，后续进度和结果出现在新位置，方便按时间回看当时的决定。

服务恢复时，主助手会话和后台派工分别核对。派工已有结果就直接收取，已取消或超时的任务保持结束。缺少原生会话 ID 时可能按原指令重新执行。涉及提交、发布等有外部影响的操作，先核对既有回执。

### Agent 分工与交付验收

- MAC 功能上线前，至少一名未参与实现的 coding agent 必须明确通过本次候选。缺陷退回修正后复审，实质异议暂停发布并交用户裁决。 [功能上线 SOP](docs/release-readiness.md#功能上线-sop)
- Git 交付以授权范围、提交号、目标分支和远端回执为依据。上线验收可通过项目 ID 和上线操作 ID 关联目标版本、检查场景和结果。进程与 API 验证（T4）、卡片投递回执、真实飞书界面验收（T5）分别记录。 [测试分层](docs/testing-taxonomy.md)
- 当前仓库配置已停用后台需求发现、对话需求提炼和提案自动委派。Owner 对当前轮的审阅、会话恢复和通知补发由各自的入口处理。 [需求发现与自治层](docs/architecture.md#需求发现与自治层已停用)

### 项目历史与复盘

Project Lead 在结果汇报中记录交付、验收情况和简短复盘，包括有效做法、发现的错误与防复发措施。
Owner 结合你当时面对的选项、实际选择和后续纠正，理解哪些经验可以复用。具体指令和一次性选择留在项目历史。长期项目原则保留真人来源与适用范围，Project Lead 按需读取。

详细职责与协议基准见 [设计原则](docs/mac-design-principles.md)、[架构文档](docs/architecture.md)、[飞书交互规范](docs/interaction-spec.md)
和 [原生会话契约](specs/native_root_contract.md)。

## 安装与首次启动

配置变量见[配置参考](#配置参考)。生产环境的托管方式见[运行维护与安全](#运行维护与安全)。已有服务出现异常时，先看[常见问题与排障](#常见问题与排障)。

### 1. 准备环境

- macOS。以下本地启动步骤使用普通用户的 GUI `launchd` 会话。生产安装见[服务托管与维护](#服务托管与维护)。
- Python **3.10 或以上**、Git。
- 已安装并完成认证的 coding-agent CLI；默认需要可用的 Codex。
- 可管理的飞书应用，以及可访问飞书和所选 provider 的网络。

MAC 不附带外部 CLI、认证数据、模型额度或第三方源码。CLI 应在**运行服务的同一系统用户**
下完成认证；终端能执行，并不意味着 GUI `launchd` 下也能找到它。
在 macOS 上，MAC 会优先选择 ChatGPT 内置的兼容 Codex binary；其他安装可通过 `CODEX_BIN`
显式指定。不要随意换成与已有 thread 存储不兼容的旧版本。

### 2. 获取源码

要使用本文介绍的功能，请克隆默认分支 `main`。

```bash
git clone --branch main --single-branch https://github.com/wq19901103wq/multi-agent-coding-system.git
cd multi-agent-coding-system
```

需要固定版本时，可将上面的分支改为 `v0.1.0`。该版本的命令和助手以对应标签下的文档为准。
也可以从 [v0.1.0 发布页](https://github.com/wq19901103wq/multi-agent-coding-system/releases/tag/v0.1.0)
下载 `mac-system-source.tar.gz`、`release-provenance.json` 和 `SHA256SUMS`，先校验再解压：

```bash
shasum -a 256 -c SHA256SUMS
tar -xzf mac-system-source.tar.gz
cd mac-system-source
```

将三个附件放在同一目录执行校验。源码包不包含 `.git`、本机凭据、数据库、用户项目或个人
provider 会话；`release-provenance.json` 说明制包来源。包内 manifest 的候选状态是制包时的
历史快照，公开发布情况以发布页和随附 provenance 为准。

### 3. 安装依赖

在仓库根目录执行：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
test -e .env || cp .env.example .env
```

`[dev]` 包含测试等开发依赖；仅运行服务可用 `python -m pip install -e .`。
最后一条命令只在 `.env` 不存在时复制，避免覆盖已有凭据。
托管脚本优先使用根目录 `.venv`，不存在时才兼容旧的 `.worktrees/feat-core/.venv`。

### 4. 填写最小配置

编辑 `.env`，至少填写下面两项飞书凭据和两个独立的强随机 token：

```dotenv
FEISHU_APP_ID="你的飞书应用 App ID"
FEISHU_APP_SECRET="你的飞书应用 App Secret"
FEISHU_TRANSPORT=websocket
ADMIN_TOKEN="单独生成的管理页随机 token"
CONTROL_API_TOKEN="单独生成的控制接口随机 token"
MCS_HOST=127.0.0.1
MCS_PORT=18080
PROJECT_LEAD_PROVIDER=codex
PROJECT_OWNER_PROVIDER=codex
FEISHU_TEST_MODE=false
```

这里的中文字符串是占位说明，必须替换。可以在本机生成两个随机值，再分别填入 token 字段：

```bash
python -c 'import secrets; print(secrets.token_urlsafe(32)); print(secrets.token_urlsafe(32))'
```

`.env` 同时被 Python 配置读取和 shell 加载，带空格或特殊字符的值须正确引用。
不要提交 `.env`，不要把实际 token 贴进聊天、截图或日志。
`.env.example` 开头的 `ANTHROPIC_*` 用于可选 Claude Code 后端，部分凭据也可供
DSH 的兼容 DeepSeek 渠道读取。按实际使用的后端填写。

### 5. 接入飞书并启动

先按[飞书接入](#飞书接入)启用机器人、配置长连接事件并发布应用，再执行：

```bash
./scripts/start_server.sh --check
./scripts/start_server.sh
```

`--check` 只检查本机启动文件、shell 配置语法和依赖，不启停服务；
**它不验证飞书凭据、模型认证或额度**。正式启动会安装/使用用户级服务
`com.mac-system.dev`，日志默认写入 `server_launchctl.log`。
同一系统用户的托管入口使用同一个服务 label，不要从多个 checkout 同时启动不同实例。

### 6. 确认服务可用

以下命令只读检查，不会触发重启：

```bash
lsof -Pi :18080 -sTCP:LISTEN
curl --fail http://127.0.0.1:18080/health
tail -n 80 server_launchctl.log
```

使用自定义端口时替换 `18080`。健康接口返回 `status` 和各机器人账号的 `feishu_ws` 状态；
`connected` 表示近期观察到连接，`reconnecting` 表示重连中，`unknown` 表示状态缺失或过期。
HTTP 200 只证明健康接口可响应，不能代替飞书发消息、点卡片或真实 provider 验收。

浏览器打开管理页时使用：

```text
http://127.0.0.1:18080/admin/projects?token=<ADMIN_TOKEN>
```

将占位符替换为本机配置值，不分享完整 URL。最后在机器人私聊发送 `/help` 和 `/info`，
核对可用命令、当前项目和真实目录。

## 配置参考

完整模板见 [.env.example](.env.example)。下面只列出部署和使用中最常见的字段。

### 必填与安全配置

| 变量 | 默认/示例 | 用途与注意事项 |
| --- | --- | --- |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | 空 | 单机器人凭据；多机器人见下节 |
| `ADMIN_TOKEN` | 空，部署前应填写 | `/admin` 管理页及操作的 query token；为空时管理页无认证 |
| `CONTROL_API_TOKEN` | 空，部署前应填写 | REST `/projects`、`/test` 的 bearer token；建议独立于管理 token |
| `MAC_ALLOWED_BIND_ROOTS` | 空 | 可绑定的本机目录根，逗号分隔绝对路径；空值禁止绑定 |
| `FEISHU_TEST_MODE` | `false` | 测试注入入口开关；生产不要持久启用 |

REST 控制接口使用 `Authorization: Bearer <CONTROL_API_TOKEN>`。
未设置 control token 时实现会回退到 admin token；两者都为空则拒绝控制请求。
不要依赖这个回退来省略独立配置，更不能据此认为未设 token 的管理页也安全。

### 服务与数据

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MCS_HOST` | `127.0.0.1` | 托管脚本的监听地址；不要未经安全配置改为公网监听 |
| `MCS_PORT` | `18080` | 服务端口 |
| `DATABASE_URL` | `sqlite:///./mac_system.db` | 项目、消息、交互和会话关联的持久存储 |
| `PROJECTS_DIR` | `./projects` | 系统创建项目的父目录 |
| `AGENT_CONFIG_PATH` | `./agent_config.json` | coding-agent 能力与配置文件位置 |
| `HTTP_PROXY` / `HTTPS_PROXY` | 空 | 可选出站代理；被 coding-agent 子进程继承 |
| `MAC_PUBLIC_BASE_URL` | 空 | 飞书文件链接使用的可信 HTTPS origin，不是管理页公开开关 |
| `MAC_FILE_LINK_SECRET` | 空 | 文件链接签名密钥；空时复用 control token，可单独配置以便轮换 |

### 执行与审阅

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PROJECT_LEAD_PROVIDER` | `codex` | 默认项目执行后端 |
| `CODEX_BIN` | 自动选择 | 可显式指定兼容的 Codex 可执行文件 |
| `MAC_ENVIRONMENT_LEARNING` | `true` | 控制已开启 Harness RSI 试用的项目能否读取历史并更新检查项。设为 `false` 时只保留固定诊断。项目试用默认关闭 |
| `PROJECT_OWNER_PROVIDER` | `codex` | 隔离 Owner 的执行适配器；其他实现须满足相同契约 |
| `PROJECT_OWNER_WAKEUP_SECONDS` | `15` | Owner 唤醒检查间隔，不是完成时间保证 |
| `PROJECT_LEAD_SILENCE_TIMEOUT_SECONDS` | `300` | 模型流无活动监测；原生工具和审批等待可更久 |
| `PROJECT_LEAD_FAILOVER_PROVIDER` | 空 | 默认关闭故障接管；明确启用 Kimi 接管前须配置认证并接受其边界 |

不要通过降低超时把正常审批等待当作故障，也不要把可选接管理解为无限自动重试。

## 飞书接入

MAC 默认通过 `lark-oapi` 的 **WebSocket 长连接**接收消息和卡片事件，
不需要为了接收飞书事件公开本机 HTTP 端口或设置公网回调地址。

1. 在飞书应用后台启用机器人能力，获取 App ID 与 App Secret。
2. 配置长连接事件接收，订阅 `im.message.receive_v1` 和 `card.action.trigger`。
3. 按应用后台要求开启消息读取、机器人发消息等权限；常用发送权限为 `im:message:send_as_bot`。
4. 发布应用版本，并确认测试用户在应用可用范围内。
5. 填写 `.env` 后启动 MAC，检查 `/health` 中连接状态，再私聊发送 `/help`。

事件订阅、权限和应用可用范围缺一不可。能收到消息但不能点卡片时，优先检查卡片事件；
能建立连接但不能发卡片时，优先检查发送权限。详细路径见
[飞书接入说明](docs/feishu_onboarding.md)。

### 可选：多个机器人

```dotenv
FEISHU_BOT_ACCOUNTS_JSON='{"default":{"app_id":"cli_xxx","app_secret":"替换为凭据"},"research":{"app_id":"cli_yyy","app_secret":"替换为凭据"}}'
FEISHU_DEFAULT_BOT_ACCOUNT_ID=default
```

使用真正的应用凭据替换示例。未配置 JSON 时，旧的 `FEISHU_APP_ID`/`FEISHU_APP_SECRET`
作为默认账号兼容。每个项目固定归属一个机器人账号，聊天选择、去重和通知按账号隔离；
每个机器人有独立的 WebSocket worker 进程，但它们共用同一个 MAC 服务。

## 使用示例

下面的文本在**飞书聊天中发送**，不是终端命令。正常工作直接说需求，不必选择研发阶段。

### 新项目与多轮迭代

```text
/create 做一个本地待办网页，支持新增、完成和删除；先实现最小可用版本
```

也可以直接发送需求；当前没有项目时会自动新建。创建卡会显示实际工作目录。
之后继续发送：

```text
加一个按状态筛选的入口，保留现有数据格式
检查刚才的修改，给出实际运行结果和还没验证的部分
```

项目空闲时会在同一 thread 开始下一轮；运行中追加内容则进入当前轮。
若想控制权限，可以明确说“先只读排查，不改文件、不重启服务”。

### 打开已有目录

部署前在 `.env` 只允许必要的目录，例如：

```dotenv
MAC_ALLOWED_BIND_ROOTS="/Users/yourname/workspace,/Users/yourname/another-repo"
```

替换为服务账号可访问的真实绝对路径。已有服务按[服务托管与维护](#服务托管与维护)重启后读取新配置。
随后在飞书发送：

```text
/open /Users/yourname/workspace/my-project
/info
先只读检查启动失败的原因，列出证据，不要改配置或重启
```

- 必须落在允许的根目录内；空白名单会拒绝绑定。
- 已有 Git 仓库必须使用仓库根目录，不能把仓库子目录当成独立项目。
- **绑定不是纯只读操作**：目标不存在时会创建目录；非 Git 目录或没有 HEAD 的仓库会初始化
  Git 并创建初始提交。因此，维护现有项目时先确认路径正确且仓库状态符合预期。
- 在同一聊天重新打开同一目录会恢复该目录原有项目与对话；不同聊天不会自动复用。
- `/open` 不复制文件到 `projects/`，Agent 直接操作绑定目录。

### 运行中补充与交互卡

```text
补充一下：不要升级依赖，只修这个报错
```

默认 Codex 会把补充送入同一 turn，不另开一轮重复执行。
出现问题卡时，逐项选择或填写后点击**提交**；只点选项不等于答案已发送。
回复单个问题卡也可作为自由文本回答；多个待答问题请在原卡逐项填写。
未引用问题卡的新消息属于补充，不会自动替你回答或关闭旧问题。

命令、文件和额外权限审批也通过卡片处理。先核对目录、动作和影响，再决定是否批准。只需要执行眼前这一步时选「允许本次」。当卡片提供「本会话允许」时，请先阅读规则范围。例如电脑操作授权可能覆盖同一应用后续的按键和粘贴。详见[各助手权限差异](#harness-中立)。

### 查看、切换与恢复

```text
/proj
/use 项目名、仓库名、ID前缀或Git仓库绝对路径
/info
```

切换项目会一起切换工作目录和 thread。想换一段干净对话但保留文件时使用 `/new`；
想停止当前一轮使用 `/stop`；执行卡住且普通停止无法完成时再考虑 `/reset`。
不要把这些项目控制命令当作宿主服务重启命令。

## 飞书命令速查

| 命令 | 常用别名 | 作用 |
| --- | --- | --- |
| `/create [需求]` | `/c` | 新建并执行；不带需求时提示输入 |
| `/open [绝对目录]` | `/o`、`/bind`、`/b` | 打开已有目录；不带路径时显示目录卡 |
| `/proj` | `/ls` | 查看当前聊天项目及允许范围内可打开的 Git 仓库 |
| `/use [名称、ID前缀或绝对路径]` | `/s` | 切换当前聊天项目，或打开已有 Git 仓库；不带参数时显示分页选择卡 |
| `/info` | `/i` | 查看当前项目、真实目录和状态 |
| `/close` | `/unbind`、`/u` | 关闭当前项目选择，不删除文件；可用 `/use` 返回 |
| `/agents` | `/a` | 查看外部 coding-agent 的配置、可用性和能力 |
| `/agent [codex或kimi或claude或dsh]` | — | 查看或切换项目执行助手；不是调用外部审阅任务 |
| `/model [选项]` | — | 查看或设置当前项目的模型选项，`/model default` 恢复默认 |
| `/multi` | — | 查看派工模式。`/multi native` 回退，`/multi proactive` 恢复按需派工，`/multi default` 恢复默认模式 |
| `/multi rsi` | — | 查看[开工检查试用](#harness-rsi)状态。用 `/multi rsi on` 或 `/multi rsi off` 按项目启停，运行中保存到下一轮 |
| `/multi limit 16` | — | 设置本项目每批任务上限，数字可换成任意正整数。默认 8 项，含全部下级派工。不同批次可以同时运行。`/multi limit off` 放开，`/multi limit default` 恢复默认 |
| `/multi emergency` | — | 卡住时单独发送，停用当前项目的 MAC 派工并取消当前执行和排队任务。保留文件和会话，清理未确认时用 `/reset` 重试 |
| `/owner [on或off]` | `/ow` | 查看、开启或关闭当前项目 Owner |
| `/approval` | — | 查看当前项目审批策略。在原私聊中单独发送 `/approval low` 开启低风险电脑操作自动审批，`/approval off` 关闭。仅限 Codex 内置电脑操作，不放行终端命令、文件修改或额外权限。 |
| `/jev` | `/owner jev` | 查看当前私聊项目的 [JEV 偏好提示](docs/owner-choice-jev.md)。用 `/jev 0.9` 调整阈值，`/jev default` 恢复默认 1。只有分数严格高于阈值才提示，始终由你选。 |
| `/new` | `/n` | 保留项目文件，开始新对话；不清空项目管理历史 |
| `/pause` | `/p` | 将项目标为暂停，保留会话；要中断当前执行请用 `/stop` |
| `/resume` | `/r` | 恢复暂停项目；再次发送任务也会恢复 |
| `/stop` | `/x` | 取消当前执行，保留项目、目录和对话 |
| `/reset` | — | 强制清理当前项目卡住的执行与子进程，取消旧队列和未送达的旧任务 |
| `/menu` | `/m` | 打开操作菜单 |
| `/help` | `/h` | 查看当前版本的全部快捷命令 |

`/reset` 保留文件、provider 和原生会话历史，**不自动重跑任务**；成功后发新消息继续。
只有确认退出与清理完成才报告成功，清理超时会保持项目隔离，可再执行 `/reset`。
它依赖 MAC/飞书通道仍可响应，不能修复整机、宿主事件循环冻结或 provider 网络故障。

命令只需发送一次。能立即生效的操作立即执行。项目执行中也可发送 `/multi`、`/agent`、`/model` 和 `/new`。
MAC 当场保存设置，当前轮继续执行，下一轮自动应用。同一项以最后一次有效设置为准。

`/model` 支持在切换助手后直接选择该助手的模型。Codex 从原生目录选择模型。
Codex Owner 独立使用 `gpt-6.2-sol`。同一 Codex 登录下的 Astra、Sol、Luna 共用订阅额度。
例如 Sol 用完共享额度后，手动选 Astra 可以发起重试。Astra 调用成功，Sol 和 Luna 也能继续使用。
具体模型单独触发的限制仍保留。可用 `/agent` 查看[各类限制的影响范围](docs/agent-models-20261217.md#如何判断可用性)。
Claude Code 和 DSH 可在 DeepSeek
官方与火山方舟之间选择计费渠道，并选择 Flash 或 Pro 规格。
使用 `/agent kimi` 后，可在 `/model` 点选 **Kimi K3.2 Flash**，或发送 `/model k3.2-flash`。
该选项仅对当前项目生效，使用 Kimi Code 会员额度。用 `/model default` 恢复 Kimi CLI 默认模型。
更换选项后，下一条消息在同一项目目录开启新对话，Owner 继续使用独立的审阅配置。

配置 `OPENROUTER_KEY_FILE` 指向本机私有密钥文件后，在 `/agent claude` 下用 `/model`
选择 OpenRouter。免费入口可选 `openrouter-glm-5.3`、`openrouter-nemotron`、`openrouter-free`
（最后一项由 OpenRouter 在免费模型中自动选择）；按量付费入口可选
`openrouter-deepseek-v4.1-flash`。使用时项目请求会发送到
OpenRouter 及其模型提供方。免费入口可能限流；所有 OpenRouter 入口只能手动选用，失败不自动转付费。
`/model default` 恢复助手的默认配置。
目录巡检只读账户的免费模型列表，不会自动增加选项或改变项目、Owner 和子助手的配置。

### 额度受限时的接管

Claude Code 或 DSH 用 DeepSeek 时遇到额度错误，MAC 优先检查其他已配置渠道的 Flash。
启用故障接管后，Kimi 明确拒绝并发、额度耗尽，或上述渠道均不可用时，MAC 可交给可用的 Codex。
若 Codex 不可用，Kimi 仍可按已有配置找 Claude Code 或 DSH。没有可用助手就报告失败。
每轮最多切换一次并通知。接管后继续使用当前助手和渠道，原实例恢复可用也不会自动切回。
要主动更换助手或模型，可用 `/agent` 或 `/model`。已经调用工具时，不在新渠道直接重放请求。

### 助手可用状态

主助手、子助手、Owner 和偏好导入直接发起请求。MAC 不再按账号或项目分配并发名额，
旧的 `/limit` 和 `/multi 数字` 设置不再生效。服务商明确拒绝并发或返回额度不足时，
`/agent` 会显示受影响的助手、渠道或模型。成功运行或用户主动选择助手可以解除标记。
同一个项目仍只允许一个主会话写入，切换助手时保留项目目录。

断连扫描默认每分钟检查所有未提交的请求和未绑定原生轮次的启动记录。所属账号进程核对是否仍有工作，
确认无人执行才续接。上一次恢复时间不影响新请求。历史失败、缺少汇报或投递失败都不会触发重新执行。
Owner 的后端接管和格式纠正共用一次审阅时间，最长 600 秒。运行失败后不再重跑同一后端。
仅当后端正常完成但输出格式或依据有误时，允许纠正一次。审阅状态卡的投递重试不会新建审阅。

## Project Owner 与执行后端

### Project Owner 做什么

用 `/owner` 查看当前项目的审阅设置。新消息直接交给 Project Lead，Owner 只在完整结果送达后审阅。具体例子见[Project Owner 的设计](#project-owner-的设计)。

- **执行中的问题和审批**沿用助手原生接口。MAC 先展示原卡，再在本地核对已有的一次性授权。匹配时只允许本次操作，Codex 的额外权限最多授予本轮。其他情况等用户在原卡处理。
- **结果后的选择**保留当时的问题、选项、实际选择和上下文。一次选择只对当时的事项生效。只有带真人来源和适用范围的长期原则才能供后续审阅参考。

### 项目执行助手与外部 CLI

| 项目执行助手 | 原生接口 | 切换命令 |
| --- | --- | --- |
| Codex（默认） | app-server，支持 thread 续接、`turn/steer` 和原生多 Agent | `/agent codex` |
| Kimi | Kimi CLI Wire，支持持久 session、steer 和原生审批 | `/agent kimi` |
| Claude Code | 官方 SDK 保留原生会话，原生问题与审批映射到飞书卡片 | `/agent claude` |
| DeepSeek Harness | 官方 ACP profile，支持持久会话、取消和一次性审批 | `/agent dsh` |

`/agent` 查看当前项目执行助手。切换可随时提交，运行中的项目会在下一轮生效。切换后由目标后端开启原生会话。
`/agents` 查看可单独调用的外部 CLI 及其可用性。外部调用有独立的命令、认证和会话，
项目执行助手仍负责原项目的进度和最终汇报。 [后端、渠道与模型的配置关系](docs/architecture.md#agent--渠道--模型-关系)

MAC 派工默认使用独立会话。派工助手在 `list_agents` 里查看每个接单助手的
`profile.models`，其中 `profile.model` 是日常派工的默认型号。
用户指定助手或模型时尊重其选择。其他任务优先选能胜任的低成本模型。
复杂任务可在 `delegate_tasks` 的单项任务中填写 `model`，不额外调用模型判断难度。
新任务省略时采用默认模型，同助手重试省略时保留上次选择。默认模型受限时不自动升级。

| 派工助手 | 日常默认 | 其他选择 |
| --- | --- | --- |
| Codex | `gpt-6-luna` | 复杂编码用 `gpt-6.2-sol`，极难推理用 `gpt-6.3-astra` |
| Claude Code | 启用免费优先且配置有效时用 OpenRouter GLM 5.3 Free | 读图可选 Nemotron Free，依当前渠道和任务能力选择 |
| DSH | 方舟 Coding 接口使用 Flash 1214 | 以当前接口声明的可选型号为准 |

Kimi 暂停接收 MAC 子任务。恢复额度后仍保持停用，主助手和 Owner 的选择不受影响。
在 `agent_config.json` 使用 `model` 设置默认值，`alternate_models` 列出其他可选型号，兼容单项 `alternate_model`。
主助手和 Owner 使用独立配置。主助手使用 OpenRouter 需要手动选择。Claude Code 派工按 `prefer_openrouter_free` 和可用凭据选择，免费请求失败不会自动转付费。Pi 提供独立 CLI，当前未开放 MAC 接单权限。

Claude Code 和 DSH 的 Flash 派工按各自的接口地址匹配 `worker_models_by_endpoint`。
火山方舟 Coding 接口只提供一个派工候选 `deepseek-v4-1-flash-1214-261214`。
未匹配的接口和自定义型号保留原值。项目主助手的 `/model` 选择独立生效。
选择仅影响本次派工，不改变项目主助手、计费渠道和权限。模型不可用时报告错误。

在仓库根目录执行 `.venv/bin/python -I scripts/check_worker_models.py` 可检查模型更新。
结果保存在 `.mac/worker-models/latest.json`。按 `channels` 查看各云厂商渠道的
目录和最近一次增删记录，按 `workers` 查看助手使用的渠道、候选和派工资格。
Claude Code 和 DSH 共用相同的方舟接口和账号时只查一次。账号不同则分开记录。
方舟和 DeepSeek 的 API 密钥变更后重新建立基线。报告只保存本机生成的比对标识，
不记录原始凭据。首次从旧版迁移也会重新建立这些渠道的基线。
Kimi 使用原生登录，短期凭据过期时通过官方接口续期。无法续期时保留上次的目录。

Pi 使用本机 Pi SDK 的 DeepSeek 认证查询官方目录，独立保留 CLI 离线目录
`workers.pi.local`。两边都查到时，`cloud_only` 和 `local_only` 分别列出
只出现在云端和只出现在本机的原始型号。名称不同可能是别名差异。
首次查询不会把本机旧目录当成云端历史。单侧失败时标为 `unverified`，
保留该侧上次成功记录并暂停两边对比。目录可见性不能证明当前套餐有调用额度。
巡检不发起推理、不修改模型，也不将 Pi 加入日常派工名单。

Codex 到 Kimi 的故障接管默认关闭。用户明确启用后，一个 Codex 执行周期可接管一次。
MAC 先确认旧执行与子进程停止，再记录目标会话和本项目的近期公开进度，通过 outbox 通知用户。

DeepSeek Harness 使用官方 ACP profile（`dsh --profile acp`），支持持久会话、
原生取消和一次性审批；MAC 工具与用户提问通过私有 MCP 连接提供。ACP 暂无 steer，
因此运行中追加的普通消息会由 MAC 保留，在当前轮结束后继续执行。
CLI 安装：`npm install --prefix .mac/dsh-runtime @deepseek-ai/dsh@0.2.0-rc.2 node@22`，
或通过 `DSH_BIN` 指定已安装的 CLI。认证和模型沿用 DSH 的原生 `acp` profile；
`DSH_HOME` 可指定其配置与会话目录（默认 `~/.dsh`），原生登录/API 配置须先完成。
MAC 也会向 DSH 传递显式配置的 `DEEPSEEK_API_KEY` 和 `DEEPSEEK_BASE_URL`。
切换命令为 `/agent dsh`；已有项目不会被自动切换。

## 运行维护与安全

### 本地数据

| 路径 | 内容 | 能否随源码公开 |
| --- | --- | --- |
| `.env`、`.mac-secrets.json` | 凭据和本机秘密配置 | 不能 |
| `mac_system.db` 及 WAL/SHM | 项目、真人消息、选择、汇报和会话关联 | 不能 |
| `projects/`、绑定目录 | 用户创建或维护的项目 | 必须单独确认，不属于 MAC 源码 |
| `.mac/` | 运行状态、连接状态和维护尝试记录 | 不能当作公开源码 |
| `server_*.log`、个人 CLI 会话 | 运行证据与可能的个人信息 | 分享前须审查和脱敏 |

只给可信用户使用，尽量用受限系统账号与最小目录白名单。
默认保持 `127.0.0.1` 监听；远程访问须另行配置 TLS、反向代理和访问控制。
文件分享链接有签名，但并不意味着任意项目文件适合外发。
飞书与所选 provider 会收到完成任务所需的数据，目录绑定和审批不能消除这种传输。

### 服务托管与维护

| 模式 | launchd 服务 | 维护入口 |
| --- | --- | --- |
| 本地 GUI 会话 | `gui/<UID>/com.mac-system.dev` | `scripts/start_server.sh` 启动，`scripts/restart_server_once.sh` 执行一次性重启 |
| 生产系统域 | `system/com.mac-system.dev` 和 `system/com.mac-system.watchdog` | `sudo ./scripts/deploy_daemon_stack.sh` 安装或迁移，`scripts/start_server_daemon.sh` 是系统域启动入口 |

生产服务以仓库属主身份运行，系统域看门狗在 GUI 用户退出后仍可监测和恢复服务。

`scripts/run_server.sh` 默认使用虚拟环境中安装的源码。可在本机专用的 `.mac/server.env`
中设置 `MAC_RELEASE_DIR`，让服务固定使用该发布目录下的 `src/` 和 `agent_config.json`。
该文件在 `.env` 之后加载，按 Bash 语法填写，仅允许可信用户写入。指定的发布目录不完整时启动会失败。
部署新版时须同步更新该路径，移除该设置后恢复使用虚拟环境中的版本。
定位启动问题时先确认当前域、实际监听进程与项目目录。

日常维护、故障恢复和升级后的重启无需单独授权或等待项目空闲。文档修改无需重启。
部署 MAC 源码按[功能上线 SOP](docs/release-readiness.md#功能上线-sop)审阅，在服务虚拟环境执行 `python -m pip install -e .` 后重启。

- 系统域按[重启与续接步骤](AGENTS.md#mac-服务重启与任务续接)核对 PID 和 `KeepAlive`，向服务进程发送一次 `TERM`，由 launchd 拉起。
- GUI 会话用 `bash scripts/restart_server_once.sh <操作ID>`。同一次维护复用该 ID，以英文字母或数字开头，只含字母、数字、下划线或短横线，最多 96 字符。预检和尝试保存在 `.mac/restart_operations/`。

验证/生产**禁止不受限的 `uvicorn --reload`**，Agent 写项目文件会引发反复重启和数据库冲突。
确需开发热更新时只监听 `src/`。历史日期限定 watchdog 已停用，不要把它们当作常规启动入口。
详情与隐私边界见 [SECURITY.md](SECURITY.md)。

## 常见问题与排障

先检查状态再采取动作，尤其不要用反复重启掩盖问题。

| 现象 | 优先检查 | 注意事项 |
| --- | --- | --- |
| `--check` 失败 | `.env`、`.venv/bin/uvicorn`、`logging.yaml`、模板文件和端口配置 | 预检失败不应触发启停 |
| 启动后没有监听 | `server_launchctl.log`、实际端口、`launchd` 状态 | 先确认占用端口的进程身份，不强杀未知进程 |
| HTTP 正常但机器人不回复 | `feishu_ws`、应用发布/可用范围、消息事件与权限 | `/health` 的 `status=ok` 不代表飞书全链路正常 |
| 收到消息但卡片操作无效 | `card.action.trigger`、待答卡是否已提交/处理、最新日志 | 旧卡可能已结束；不要重复批准已执行动作 |
| CLI 在终端可用，服务里不可用 | 服务账号的认证、可执行路径、启动环境和出站代理 | `launchd` 不继承交互 shell 的完整 PATH；Codex 可用 `CODEX_BIN` 指定 |
| `/open` 被拒绝 | 白名单、绝对路径、Git 根目录与系统权限 | 不要为排障开放整个磁盘 |
| 项目似乎卡住 | `/info`、最新进度的最后活动、待答问题/审批、provider 错误 | 等待输入不等于挂死；必要时 `/stop`，再考虑 `/reset` |
| 重启后反复恢复同一轮 | 执行终态、卡片发送状态、最新日志与维护记录 | 已完成动作不能因结果发送失败而重新执行 |
| 管理页/控制 API 认证失败 | query token 与 bearer token 是否用对、配置是否被正确加载 | 不用清空 token 或公开监听绕过认证 |

可用的只读检查入口：

```bash
./scripts/start_server.sh --check
lsof -Pi :18080 -sTCP:LISTEN
curl --fail http://127.0.0.1:18080/health
tail -n 80 server_launchctl.log
```

生产服务可用 `launchctl print system/com.mac-system.dev` 查询，本地 GUI 服务用
`launchctl print "gui/$(id -u)/com.mac-system.dev"`。

进一步诊断时依次核对：消息是否收到 → 当前项目/目录 → thread 与执行状态 → provider 事件
→ outbox 与飞书卡片。日志、数据库和卡片应能对应同一轮，不能只看脚本显示 `completed`。
提交问题时提供版本/分支、脱敏后的现象、时间、最小复现步骤和已做检查；不要附真实 token、
数据库或个人对话全文，也不要直接在公开 issue 粘贴敏感现场。

## 代码结构

### 仓库目录

```text
.
├── src/mac_system/           Python 应用源码
├── tests/                    按组件划分的回归测试和 fixtures
├── docs/                     详细架构、交互、接入、运维与验收文档
├── specs/                    原生会话与宿主边界契约
├── scripts/                  启动、维护、验收、发布工具与 launchd 模板
├── agent_roles/              按需加载的 Git 和交付验收角色定义
├── projects/                 默认新建项目目录
├── .github/workflows/        仓库 CI
├── agent_config.json         后端、可选角色与后台能力配置
├── .env.example              本机环境变量模板
└── pyproject.toml            Python 包、依赖与开发工具配置
```

### 应用目录

```text
src/mac_system/
├── api/                       FastAPI 入口、管理页、控制接口
│   └── main.py                组件初始化、服务生命周期、outbox 后台投递
├── feishu/
│   ├── ws_client.py           WebSocket 接收消息和卡片事件
│   ├── handlers.py            消息、slash command 与交互处理
│   └── bridge.py / card.py     飞书 API 与卡片构建
├── core/
│   ├── root_agent.py          Project Lead 会话生命周期和公开事件
│   ├── delegation.py          派工记录、重启续接和结果复用
│   ├── delegation_tools.py    派工工具、权限核对和结果收取
│   ├── root_sessions.py       原生会话标识与动态工具幂等
│   ├── root_progress.py       进度模型与展示
│   ├── project_service.py     项目、目录、交互与管理历史
│   ├── project_owner.py       独立 Owner 审阅与用户授权依据
│   ├── notification_service.py  卡片投递与补发
│   └── deployment_acceptance.py  按上线操作记录验收交接
├── agents/
│   ├── orchestrator.py        API 与飞书处理器使用的执行接口
│   ├── adapters.py            按助手登记项目会话和独立任务能力
│   ├── root_runtime.py        统一项目会话接口
│   ├── codex_runtime.py       Codex app-server 适配
│   ├── kimi_runtime.py        Kimi Wire 适配
│   ├── claude_runtime.py      Claude Code SDK 适配
│   ├── dsh_runtime.py         DeepSeek Harness ACP 适配
│   └── runtime.py             外部 coding-agent CLI 桥接
├── utils/                     ID、格式化、用量与脱敏
├── config.py                  配置读取与默认值
├── database.py                数据库初始化与会话
└── models.py                  持久数据模型
```

## 开发与验证

在独立开发环境安装 `[dev]` 后，按变更范围选择验证文件。下面以会话持久化模块为例。

```bash
source .venv/bin/activate
python -m compileall -q src/mac_system/core/root_sessions.py
python -m pytest tests/test_root_sessions.py -q
git diff --check
```

`git diff --check` 仅适用于 Git checkout；从源码附件解压且没有 `.git` 时跳过这一项。
这些检查不要求为了验证而重启现有服务。涉及真实服务、飞书或模型时，应使用明确的验证环境
和凭据，不把 `FEISHU_TEST_MODE=1` 持久写进 `.env`。

测试报告使用 [T1–T9 术语](docs/testing-taxonomy.md)，不要笼统声称“全链路通过”：

| 层级 | 验证内容 |
| --- | --- |
| T1 | 编译、导入和静态架构边界 |
| T2 | 单元测试 |
| T3 | 数据库、协议、outbox 与卡片组件集成 |
| T4 | 本机真实 API、进程与重启恢复 |
| T5 | 已登录飞书 UI 中真实发送消息、点击和查看卡片 |
| T6 | 真实外部模型/provider |
| T7 | 完整新项目交付 |
| T8 | 已有目录迭代、修改和 debug |
| T9 | 生成项目的真实网页/API/文件能力与稳定性 |

FakeRuntime、注入接口、脚本终态或健康接口不能替代 T5–T9。
涉及 Codex thread、turn、steer、审批、提问或 multi-agent 时，先对照基准
`rust-v0.144.1` / `44918ea10c0f99151c6710411b4322c2f5c96bea` 的官方源码，
不自行设计相似协议。贡献规则见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## MAC 与 Orca 和 Multica

回到开头的 CSV 导出问题。三个项目都能接入多种助手，各自对复现、修复和复核的组织方式有所不同。

| 项目 | 从哪里开始 | 怎么推进这次修复 | 适合的工作方式 |
| --- | --- | --- | --- |
| **MAC** | 飞书中的项目对话 | 在原目录复现并修改，主助手按需派出独立检查，测试结果回到同一聊天 | 离开电脑后，继续跟进自己机器上的项目 |
| **[Orca](https://github.com/stablyai/orca/tree/8b183e523934370d2f745e2c0aeb88df1c81cfda)** | 仓库、工作区和终端 | 可以在独立 Git worktree 并行试两种修复，由 Coordinator 协调多个工作会话 | 并排查看和操作多个开发环境，比较不同实现 |
| **[Multica](https://github.com/multica-ai/multica/tree/b9df6ebbd45bb3f3a469806817809c198ebb51d2)** | 团队看板上的 issue | 把问题指派给助手，由执行机器上的 daemon 领取，进展、产物与审阅回到 issue | 人和助手共用任务队列，跟踪负责人和审阅状态 |

MAC 借鉴 Orca 区分“收到请求”和“执行已开始”的做法，也参考 Multica 对任务归属和结果回执的处理。落到上面的例子，飞书暂时发不出测试报告时，MAC 可以补发已保存的报告，避免重新跑一遍测试。MAC 保留单机 SQLite 和原生会话，不依赖另外两套服务。

对比依据为链接中的上游源码快照，未做性能排名。详见[执行与投递对照](docs/orca-multica-20261217.md)和[派工与故障恢复对照](docs/orca-multica-dispatch-comparison-20261217.md)。

## 文档导航

### 接入与使用

| 要了解什么 | 详细文档 |
| --- | --- |
| 机器人权限、WebSocket 事件与多账号配置 | [飞书接入](docs/feishu_onboarding.md) |
| 命令、项目切换、消息续接、问题和审批卡片 | [交互规范](docs/interaction-spec.md) |
| 目录权限、凭据、运行数据和发布前检查 | [安全与隐私](SECURITY.md) |

### 架构与协议

| 要了解什么 | 详细文档 |
| --- | --- |
| 移动端交互与职责划分 | [设计原则](docs/mac-design-principles.md) · [Owner 设计](#project-owner-的设计) |
| Harness RSI 与开工诊断 | [试用与反馈口径](docs/agent-collaboration.md) · [离线报告脚本](scripts/report_harness_rsi.py) |
| MAC、Orca 和 Multica 的工作方式 | [项目定位与选型](#mac-与-orca-和-multica) · [源码对照](docs/orca-multica-dispatch-comparison-20261217.md) |
| 系统分层、后端注册、会话生命周期、卡片与恢复 | [架构详解](docs/architecture.md) |
| Lead 如何委派，Git 和交付验收接收什么，Owner 何时介入 | [Agent 调用关系图](docs/agent-collaboration.md) |
| 新接一个 Coding Agent 要实现哪些接口，如何注册、续接和验收 | [Coding Agent 接入手册](docs/coding-agent-integration.md) |
| MAC 宿主与 provider 原生能力的职责边界 | [设计原则](docs/mac-design-principles.md) · [原生会话契约](specs/native_root_contract.md) |
| Owner 建议、原任务续做与授权边界的评测 | [Project Owner 评测](docs/project-owner-evaluation.md) |

### 开发、恢复与交付

| 要了解什么 | 详细文档 |
| --- | --- |
| 修改范围、开发安装和验证约定 | [贡献指南](CONTRIBUTING.md) |
| T1–T9 测试边界与真实黑盒验收 | [测试分层](docs/testing-taxonomy.md) · [开发与黑盒验证章程](docs/mac-development-and-blackbox-validation-charter.md) |
| 长会话维护、异常续接与同模型重试 | [长对话维护](docs/long-conversation-maintenance.md) · [Codex 同模型续跑](docs/codex-continuation-retry.md) |
| 独立代码审阅、上线放行与候选版本证据 | [功能上线 SOP](docs/release-readiness.md#功能上线-sop) · [源码发布准备](docs/release-readiness.md#源码候选包) |

### 专题复盘

| 专题 | 记录 |
| --- | --- |
| 架构整理与独立审查 | [架构整理与 Kimi 复核](docs/architecture-review-20261012.md) |
| 项目打开、重置与模型卡片 | [Git 仓库选择](docs/git-repository-selection-review.md) · [项目重置](docs/project-reset-review.md) · [模型选择](docs/model-picker-review.md) |
| 维护重启循环 | [重启循环复盘](docs/restart-loop-20261010.md) |
| 冻结源码候选 | [候选评审](docs/source-candidate-review-20261011.md) · [Kimi 独立复核](docs/source-candidate-kimi-review-20261011.md) |
| Owner 用户偏好学习 | [数字人项目经验](docs/digital-human-distillation-owner-lessons.md) |

发布与开发验收应注明对应版本，旧候选报告不能代替新版本的实际验证。
推送前扫描拟发布 tree 与 Git 历史；本地备份分支可能含旧秘密，禁止
`git push --all`、`git push --mirror`，也不要把用户项目与运行数据一起上传。

## 使用许可

MAC 项目源码与随附文档采用 [MIT License](LICENSE)，版权署名为 MAC contributors。
商用、修改与再分发须遵守许可中的版权与许可声明保留要求。
第三方依赖及外部 provider 保持各自的使用许可；本项目的 MIT 许可不替代其条款、
账户规则或模型服务费用。
