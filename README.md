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
| [默认分支 main](https://github.com/wq19901103wq/multi-agent-coding-system/tree/main) | 在上述能力之外，增加 Claude Code、DeepSeek Harness（DSH）主助手，以及按上线操作记录验收结果的能力。 |
| [开发分支 codex/rebuild-core](https://github.com/wq19901103wq/multi-agent-coding-system/tree/codex/rebuild-core) · [本次快照 76c128a](https://github.com/wq19901103wq/multi-agent-coding-system/tree/76c128a355a70a9b42610b000eaecc1e165c7d63) | 支持 `/multi` 按需派工、隔离工作副本和补丁校验。另提供 [Harness RSI 项目试用](#harness-rsi)和 [JEV 偏好提示](https://github.com/wq19901103wq/multi-agent-coding-system/blob/76c128a355a70a9b42610b000eaecc1e165c7d63/docs/owner-choice-jev.md)，两项默认关闭。 |

**Owner 的权限随版本而异。** 在 `main` 中，启用的 Owner 可以在有依据和授权时[代答部分问题与审批](#project-owner-做什么)。在上述开发快照中，Owner 只给建议，JEV 预测也不会代你提交选择。

**「本会话允许」取决于助手和具体请求。** `main` 中的 Codex 和 Kimi 已支持部分请求。开发快照还支持 Claude Code 在 SDK 明确提供适用规则时展示该选项。详见[各助手的权限差异](https://github.com/wq19901103wq/multi-agent-coding-system/blob/76c128a355a70a9b42610b000eaecc1e165c7d63/README.md#harness-中立)。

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

一次点选要能改变接下来发生的事。助手先查清哪些程序依赖这份文件，再把**改哪个入口、影响谁、后续要维护什么**放到同一张卡上。你也可以给出选项之外的要求。

- **问题卡**收集取舍。选好或填好答案后点击提交，答案回到等待中的原生请求。
- **审批卡**确认具体操作。核对命令、文件和权限范围后再决定是否放行。
- **Owner 建议卡**说明下一步能得到什么。需要新授权时，等你明确选择，未点选不代表同意。

## Project Owner 的设计

**“这次选第一项”只解决当下的问题。“以后交给客户的报表，要用客户的软件打开验收”可以指导下一次交付。**

下次交付换成 XLSX 月报，给 CSV 加 BOM 的修复已经用不上了。Owner 仍然可以追问，谁在目标版本的 Excel 里核对过中文、首列和金额？如果这次只做内部数据核对，客户验收这条原则就不适用。

1. **保留决定的上下文。** 同一句“可以”，可能同意修复，也可能同意发布。记录当时的问题、可见选项、实际选择和回复对象，才能分清你同意了哪一步。
2. **给经验保留出处。** 你明确表达的长期原则记为 `explicit`。从不同事项中归纳的 `inferred` 原则至少要有两处独立的真人来源。一次选择留在历史里，后续纠正可以替换旧原则。
3. **让经验影响下一次审阅。** 完整报告送达后，已启用的 Owner 在隔离会话里结合最新指令、本轮公开结果、近期历史和适用原则审阅。它可以指出“脚本已通过，但客户软件还没验收”这个缺口。

在 `main` 中，Owner 也能依据当前指令和有效项目规则代答符合条件的问题，或在授权内推进未完工作。**相似的历史选择不能授予新的发布权限。** 用 `/owner off` 关闭本项目的代答和结果审阅，`/owner on` 恢复。

[Owner 决策依据](src/mac_system/core/project_owner.py) · [项目历史与原则](src/mac_system/models.py) · [Owner 评测](docs/project-owner-evaluation.md)

<details>
<summary>展开完整导航</summary>

- [公开版本与能力边界](#公开版本与能力边界)
- [设计思路与选择优先](#为什么做-mac)
- [Project Owner 的设计](#project-owner-的设计)
- [能做什么](#能做什么)
- [架构与核心概念](#架构与核心概念)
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
- [文档导航](#文档导航)
- [使用许可](#使用许可)

</details>

## 能做什么

| 场景 | MAC 的行为 |
| --- | --- |
| 从零开发项目 | 在系统管理目录创建项目，由完整 coding agent 直接读写、运行和调试 |
| 维护已有项目 | 打开白名单内的本机目录，后续消息在该目录持续迭代 |
| 运行中补充要求 | Codex 使用原生 `turn/steer`。DSH 暂无原生 steer，补充消息在当前轮结束后处理 |
| 多轮协作 | 一轮结束后保留项目和对话，下一条消息继续同一 thread |
| 提问与审批 | 将原生问题、命令、文件和额外权限审批呈现为可操作卡片 |
| 按需调用其他助手 | 提供实际可用的外部 CLI 能力，由执行 Agent 按任务需要选择，不按关键词路由 |
| 查看进度和费用 | 记录执行事件、provider 活动和用量；卡片按时间顺序展示实际状态 |
| 重启后继续 | 持久保存项目、会话关联和卡片状态，恢复时先检查已完成工作，避免重复执行 |

默认 Codex Root 从第一轮起拥有正常 coding tools、skills 和原生多 Agent 能力。
子 Agent 的创建、消息、等待和打断由 Codex 原生工具处理，MAC 只承接公开事件与交互。

托管脚本面向 macOS，支持本地调试用的用户级 LaunchAgent 和生产用的系统级 LaunchDaemon。
部署方式见[服务托管与维护](#服务托管与维护)。

## 架构与核心概念

```mermaid
flowchart TD
    User["飞书用户"] -->|"消息、命令、卡片操作"| Access["飞书接入与项目选择"]
    Access -->|"任务、补充、交互答复"| Lead["Project Lead · 持久会话"]
    Lead <-->|"统一 runtime 接口"| Provider["Codex / Kimi / Claude Code / DSH"]
    Provider <--> Repo["本机工作目录"]
    Lead -->|"公开进度、问题、审批、结果"| Outbox["SQLite outbox 与卡片投影"]
    Outbox -->|"按时间线投递"| User
    Outbox -->|"原卡或完整报告已送达"| Owner["Project Owner · 启用时独立审阅"]
    History[("公开历史与项目原则")] --> Owner
    Owner -->|"有依据的代答或已授权续推"| Lead
    Owner -->|"审阅意见或下一步选择"| Outbox
```

| 概念 | 含义 | 什么操作会改变它 |
| --- | --- | --- |
| Project | 长期工作单元，关联固定目录、执行状态和管理历史 | `/create`、`/open` 创建或打开；`/use` 切换 |
| 工作目录 | Agent 实际读写的文件位置 | 随 Project 切换；`/info` 查看真实路径 |
| Thread | 当前项目的持久 provider 对话 | 正常多轮复用；`/new` 新建对话 |
| Turn | 一次执行轮次 | 空闲时发送消息启动新一轮；运行中能否直接追加取决于后端的原生能力 |

当前项目选择以“机器人账号 + 飞书聊天 + 用户”为边界。不同项目或聊天不会自动共享对话。
即使打开同一个目录，不同聊天也各自保留项目与 thread；**目录文件仍是共享资源**，需要用
Git/worktree 等边界避免并发修改。`/close` 只关闭当前选择，不删除项目文件。

### 执行、交付与恢复

**服务重启时，怎么区分“还没做完”和“做完了但没发出去”？** MAC 把执行进度、公开报告和飞书投递分别记入 [SQLite](src/mac_system/models.py)。服务恢复时，先查清哪一步缺少回执。

| 发生了什么 | 恢复依据与动作 |
| --- | --- |
| Codex 执行时服务中断 | [会话记录](src/mac_system/core/root_sessions.py) `RootAgentSession` 保存原生 thread、活动 turn 和请求。具备恢复信息时，在原 thread 开启新的恢复轮次，先核对已经完成的工作。 |
| 测试结束，飞书没有收到报告 | `ProjectHistoryRound` 保存本轮公开结果。[通知队列](src/mac_system/core/notification_service.py) `NotificationOutbox` 通过去重键、投递状态和消息 ID 追踪通知。恢复投递时复用已有报告，无需重新跑测试。 |
| 问题卡发出后又有新进度 | `CardProjection` 记录卡片的消息 ID 和展示状态。只有时间线上最新的活动卡可以原地刷新，后续事件出现后，新的进度另发卡片。 |
| 完整报告已送达，Owner 尚未审阅 | [项目执行服务](src/mac_system/core/root_agent.py)核对已有审阅记录，为已启用的 Owner 接续待处理的审阅。 |

**会话能续接，普通终端进程仍可能中断。** 外部操作还要向目标系统核实。比如 Git 推送后连接断开，应先比对远端分支与本地提交号，确认是否还有必要推送。

### Harness 中立

Harness 是负责模型对话、工具调用、上下文管理和执行循环的客户端。MAC 通过 [`ProjectLeadRuntime`](src/mac_system/agents/root_runtime.py) 统一会话创建、恢复、追加输入和中断的接口，把执行留给各客户端。飞书里的普通消息交给主助手理解，显式命令才由宿主处理。

例如，你在运行中补充“保留对账接口”。能不能立刻改变本轮执行，取决于主助手支持的协议。

| 主助手 | 这条补充怎样送达 |
| --- | --- |
| [Codex](src/mac_system/agents/root_runtime.py) | 用 app-server 的 `turn/steer` 送入当前轮次。 |
| [Kimi](src/mac_system/agents/kimi_runtime.py) | 在活动会话上发送 Wire 的 `steer` 请求。 |
| [Claude Code](src/mac_system/agents/claude_runtime.py) | 核对当前轮次后，通过 SDK 追加输入。 |
| [DeepSeek Harness](src/mac_system/agents/dsh_runtime.py) | 当前使用的 ACP 接口不支持运行中追加，MAC 保留消息，等本轮结束后再处理。 |

[运行时注册表](src/mac_system/agents/root_runtime.py)根据项目保存的 `provider` 创建相应的客户端，重启后沿用原选择。切换主助手时，MAC 保留项目目录和公开历史。目标助手会开启自己的原生会话，原助手的私有上下文不会随之迁移。

### Harness RSI

**仅在[开发快照](https://github.com/wq19901103wq/multi-agent-coding-system/blob/76c128a355a70a9b42610b000eaecc1e165c7d63/README.md#harness-rsi)中提供项目试用，默认关闭。** 在该版本用 `/multi rsi` 查看状态，用 `/multi rsi on` 开启，用 `/multi rsi off` 关闭。`main` 和 `v0.1.0` 尚未提供这些命令。

Owner 关注你的验收标准。Harness RSI 关注另一类经验——上次执行为什么受阻，下次能否提前发现？

以验证时找不到 `ruff` 为例。一次有用的改进需要经过三步。

1. **识别原因。** 区分“找不到命令”和“检查发现代码问题”。只有前者提示环境里可能缺少工具。
2. **改变下一次检查。** 同一项目再次派工时，在实际执行环境里提前查找 `ruff`。确认恢复后撤掉这项提醒，安装依赖仍遵循项目授权。
3. **检验效果。** 对照固定检查，跟踪提前发现的次数、同类失败是否复发，以及原本受阻的验证最终有没有完成。提醒变多本身无法证明返工减少。

### Agent 分工与交付验收

- Codex Lead 可用原生多 Agent 工具按需委派分析、实现和审查。配置启用 Git 或交付验收角色后，Lead 可将获准的操作、目标和证据范围交给独立子会话。外部 CLI 则由 Lead 作为工具显式调用。 [Agent 调用关系图](docs/agent-collaboration.md)
- Git 交付以授权范围、提交号、目标分支和远端回执为依据。上线验收可通过项目 ID 和上线操作 ID 关联目标版本、检查场景和结果。进程与 API 验证（T4）、卡片投递回执、真实飞书界面验收（T5）分别记录。 [测试分层](docs/testing-taxonomy.md)
- 当前仓库配置已停用后台需求发现、对话需求提炼和提案自动委派。Owner 对当前轮的审阅、会话恢复和通知补发由各自的入口处理。 [需求发现与自治层](docs/architecture.md#需求发现与自治层已停用)

### 项目历史与复盘

Project Lead 在结果汇报中记录交付、验收情况和简短复盘，包括有效做法、发现的错误与防复发措施。
Owner 使用已送达的公开汇报和用户选择判断下一步。具体指令和一次性选择留在项目历史，
长期项目原则保留真人来源与适用范围，Project Lead 按需读取。

详细职责与协议基准见 [架构文档](docs/architecture.md)、[飞书交互规范](docs/interaction-spec.md)
和 [原生会话契约](specs/native_root_contract.md)。

## 安装与首次启动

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

以下两种方式任选一种。要使用本文介绍的四种主助手，请克隆 **默认分支**。

```bash
git clone --branch main --single-branch https://github.com/wq19901103wq/multi-agent-coding-system.git
cd multi-agent-coding-system
```

要固定到 **已发布的 MIT 源码版**，请改用下面的命令。该版主助手支持 Codex 和 Kimi。

```bash
git clone --branch v0.1.0 --depth 1 https://github.com/wq19901103wq/multi-agent-coding-system.git
cd multi-agent-coding-system
```

按 tag 克隆用于固定版本运行，通常处于 detached HEAD；需要开发时再自行选择工作分支。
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

替换为服务账号可访问的真实绝对路径；已有服务读取新配置需要授权维护窗口，不能为此打断任务。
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

命令、文件和额外权限审批也通过卡片处理。先核对目录、动作和影响，再批准；
已处理卡显示结果，历史进度不会因后续执行而被反复改写。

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
| `/owner [on或off]` | `/ow` | 查看、开启或关闭当前项目 Owner |
| `/new` | `/n` | 保留项目文件，开始新对话；不清空项目管理历史 |
| `/pause` | `/p` | 将项目标为暂停，保留会话；要中断当前执行请用 `/stop` |
| `/resume` | `/r` | 恢复暂停项目；再次发送任务也会恢复 |
| `/stop` | `/x` | 取消当前执行，保留项目、目录和对话 |
| `/reset` | — | 强制清理当前项目卡住的执行与子进程，取消旧队列和 Owner 续推 |
| `/menu` | `/m` | 打开操作菜单 |
| `/help` | `/h` | 查看当前版本的全部快捷命令 |

`/reset` 保留文件、provider 和原生会话历史，**不自动重跑任务**；成功后发新消息继续。
只有确认退出与清理完成才报告成功，清理超时会保持项目隔离，可再执行 `/reset`。
它依赖 MAC/飞书通道仍可响应，不能修复整机、宿主事件循环冻结或 provider 网络故障。

`/model` 在项目空闲时生效。Codex 从原生目录选择模型。Claude Code 和 DSH 可在 DeepSeek
官方与火山方舟之间选择计费渠道，并选择 Flash 或 Pro 规格。Kimi 使用其原生配置。
更换选项后，下一条消息在同一项目目录开启新对话，Owner 继续使用独立的审阅配置。

Claude Code 或 DSH 遇到计费额度错误时，MAC 可切到已配置且可用的备用渠道的 Flash 规格，
并发送通知。没有可用备用渠道时保留当前选择并报告错误。

## Project Owner 与执行后端

### Project Owner 做什么

Owner 在独立的临时会话里代表用户判断项目方向。以下行为适用于 `main`。

- 普通真人消息直接进入 Root，不经过 Owner 前置分类。
- 原生问题和审批卡始终先展示；Owner 根据真人原话、历史选择和已有授权判断能否可靠代答，
  不能代答时原卡继续等用户。
- 结果展示后独立审阅公开汇报，判断是否补足当前工作、提出明确建议或让用户选择下一步。
- 只读取带来源的项目原则、公开管理历史和汇报，不读源码、不编码、不调度工具任务。
- 具体命令和一次性选择留在历史；泛化原则与旧 AI 判断不能冒充新授权。

用户问题、选项、实际选择和上下文会持久记录。需要新偏好、授权、费用、外部事实，或涉及
公开发布、外发、删除、覆盖等边界时，不应仅凭 AI 建议自动执行。
用 `/owner off` 关闭当前项目的代答与结果审阅，用 `/owner on` 恢复；
关闭 Owner 不关闭 Root 的正常问题和审批能力。

### 项目执行助手与外部 CLI

| 项目执行助手 | 原生接口 | 切换命令 |
| --- | --- | --- |
| Codex（默认） | app-server，支持 thread 续接、`turn/steer` 和原生多 Agent | `/agent codex` |
| Kimi | Kimi CLI Wire，支持持久 session、steer 和原生审批 | `/agent kimi` |
| Claude Code | 官方 SDK 保留原生会话，原生问题与审批映射到飞书卡片 | `/agent claude` |
| DeepSeek Harness | 官方 ACP profile，支持持久会话、取消和一次性审批 | `/agent dsh` |

`/agent` 查看当前项目执行助手，切换须等当前轮空闲。切换后会由目标后端开启原生会话。
`/agents` 查看可单独调用的外部 CLI 及其可用性。外部调用有独立的命令、认证和会话，
项目执行助手仍负责原项目的进度和最终汇报。 [后端、渠道与模型的配置关系](docs/architecture.md#agent--渠道--模型-关系)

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
定位启动问题时先确认当前域、实际监听进程与项目目录。

文档修改可以直接交付。源码部署安排在获准的维护窗口，在服务使用的虚拟环境执行
`python -m pip install -e .`，并使用对应托管模式的维护入口。GUI 的一次性入口使用
`bash scripts/restart_server_once.sh <操作ID>`，操作 ID 以英文字母或数字开头，只含字母、
数字、下划线或短横线，最多 96 字符。同一次维护复用该 ID，预检和尝试保存在
`.mac/restart_operations/`。验收时分别核对监听端口、管理页、飞书连接以及所需的真实界面场景。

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
│   ├── root_agent.py          Project Lead 执行、后端注册和公开事件
│   ├── root_sessions.py       原生会话标识与动态工具幂等
│   ├── root_progress.py       进度模型与展示
│   ├── project_service.py     项目、目录、交互与管理历史
│   ├── project_owner.py       独立 Owner 审阅与用户授权依据
│   ├── notification_service.py  卡片投递与补发
│   └── deployment_acceptance.py  按上线操作记录验收交接
├── agents/
│   ├── orchestrator.py        API 与飞书处理器使用的执行接口
│   ├── root_runtime.py        统一 runtime 接口与 Codex app-server 适配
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
| 系统分层、后端注册、会话生命周期、卡片与恢复 | [架构详解](docs/architecture.md) |
| Lead 如何委派，Git 和交付验收接收什么，Owner 何时介入 | [Agent 调用关系图](docs/agent-collaboration.md) |
| MAC 宿主与 provider 原生能力的职责边界 | [设计原则](docs/mac-design-principles.md) · [原生会话契约](specs/native_root_contract.md) |
| Owner 代答、续推、用户选择与授权的评测 | [Project Owner 评测](docs/project-owner-evaluation.md) |

### 开发、恢复与交付

| 要了解什么 | 详细文档 |
| --- | --- |
| 修改范围、开发安装和验证约定 | [贡献指南](CONTRIBUTING.md) |
| T1–T9 测试边界与真实黑盒验收 | [测试分层](docs/testing-taxonomy.md) · [开发与黑盒验证章程](docs/mac-development-and-blackbox-validation-charter.md) |
| 长会话维护、异常续接与同模型重试 | [长对话维护](docs/long-conversation-maintenance.md) · [Codex 同模型续跑](docs/codex-continuation-retry.md) |
| 发布检查、源码包清单与候选版本证据 | [发布准备](docs/release-readiness.md) |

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
