# MAC 架构

用户可观察的命令、卡片和状态语义以 [interaction-spec.md](interaction-spec.md) 为实施与验收基线；
本文只说明支撑这些行为的技术边界。

[查看 Agent 调用关系图](agent-collaboration.md)。

## 结论

每个项目绑定一个持久会话。MAC 通过 `ProjectLeadRuntime` 统一处理消息、续接、中断、
交互、进度和用量。会话入口与接单方都可以按任务需要继续派工。统一派工模式复用一组
MCP 工具和授权检查，原生模式保留客户端自己的协作方式。

跨助手的改进先放到公共接口和事件处理层。客户端构造、模型配置、原生协议及特有参数
收在 `agents/`。每种助手在 [ADAPTERS](../src/mac_system/agents/adapters.py) 登记一次。
MAC 据此生成会话入口、任务执行器和命令列表。工具定义是否随会话持久化、
用量是否为累计值、是否有可记录的原生子任务事件由适配器声明。接入一个助手不会扩大
原有的故障接管范围，也不会让它收到其他助手的卡片答复。详见[接入清单](coding-agent-integration.md)。

## Harness 中立如何落地

从一条“修复导出乱码”的消息看，项目、客户端会话和模型请求各有自己的生命周期。项目保留目录、授权、公开历史和交付记录。客户端拥有原生会话和执行循环。模型请求按所用渠道、账号和型号计费，能否再用这个实例依据实际调用结果判断。

```mermaid
flowchart TD
    U["飞书消息或卡片操作"] --> H["MAC 项目宿主"]
    H -->|"项目选择和会话 ID"| S["项目会话适配器"]
    S <--> R["当前 harness 的原生执行循环"]
    R <-->|"原生模式，按能力使用"| N["原生子会话"]
    R <-->|"按需派工模式，MCP"| D["MAC 派工和结果收取"]
    D <-->|"同一注册表中的任务接口"| W["接单助手的独立会话"]
    R -->|"公开事件"| P["MAC 任务记录和飞书投递"]
    D --> P
    P -->|"问题、审批和结果卡"| U
    P -->|"完整汇报已送达，启用审阅"| O["Project Owner 独立判断"]
    O -->|"保存决定和选项"| P
    P -->|"决定送达且满足续推条件"| H
```

| 发生的变化 | 复用什么 | 重新确认什么 |
| --- | --- | --- |
| 同一助手在服务重启后继续工作 | 持久项目、已交付的结果、符合条件的原生会话和任务副本 | 身份、权限、是否取消、是否还有时间、工作区基线 |
| 用户切换助手 | 目录、项目设置和公开历史 | 目标助手的原生会话、能力与凭据。旧会话的审批答复只能返回原请求 |
| 云端明确拒绝某个模型实例 | 同一客户端的其他可用配置 | 具体受限范围和是否已获接管授权 |
| 飞书未确认送达 | 已保存的内容及投递标识 | 该投递是否仍有效、是否已有回执、能否安全补发 |

[项目初衷与选型](../README.md#为什么做-mac) · [设计原则](mac-design-principles.md) · [Orca 和 Multica 的源码对照](orca-multica-dispatch-comparison-20261217.md)

## 系统全景

完整分层视图（自治层已停用，见下节）：

```mermaid
flowchart TB
    subgraph USER["用户层"]
        U["飞书真人用户<br/>消息 / 卡片选择"]
        OWN["隔离 Project Owner<br/>独立临时 Thread，只读治理"]
    end
    subgraph ACCESS["接入层"]
        FH["Feishu 处理器 handlers.py<br/>事件 + 卡片回调 + 多 Bot 账号"]
        FB["Feishu Bridge<br/>API 调用 / outbox 投递"]
        FC["卡片构造 card.py<br/>schema 2.0"]
    end
    subgraph COMPOSE["组合层"]
        API["app 组合 api/main.py<br/>路由 + 后台 drain 任务"]
        OR["orchestrator.py<br/>兼容 facade，不承担编排决策"]
    end
    subgraph CORE["执行内核"]
        RA["RootAgentEngine<br/>持久 Project Lead Thread 宿主"]
        RT["ProjectLeadRuntime 注册表<br/>codex / kimi_code / claude_code / dsh"]
        EXT["任务适配器与 MAC 派工<br/>list_agents / delegate_tasks"]
        CHILD["原生模式<br/>按当前助手能力协作"]
    end
    subgraph AUTO["自治层（2026-12-11 停用）"]
        DD["demand_discovery<br/>v1 信号 → 提案卡"]
        DM["demand_mining<br/>LLM 对话提炼"]
        W["agent_work_items<br/>提案台账"]
        AD["auto_delegation<br/>自动接续裁决"]
    end
    subgraph PERSIST["持久化"]
        DB[("mac_system.db<br/>项目 / 回合 / outbox / 决定 / 问题 / 台账")]
    end
    subgraph HOST["宿主运维"]
        PR["proxy_recovery<br/>mihomo 节点自愈"]
        PS["provider_status<br/>执行后端 quota 注册表"]
        RS["result_sanitize<br/>结果卡过程噪音净化"]
        WD["service_watchdog<br/>进程监护 + launchd"]
    end
    U --> FH
    U --> OWN
    FH --> API
    API --> RA
    RA --> RT
    RA --> EXT
    RA --> CHILD
    RA --> OWN
    RA --> DB
    OWN --> DB
    FH --> FC
    FB --> FH
    DB --> FB
    PR -.-> PS
    PS -.-> EXT
    RS -.-> FH
    AUTO -. 停用 .-> RA
    DD --> W
    DM --> W
    W --> AD
```

## 需求发现与自治层（已停用）

2026-12-11 用户停用整个需求发现层：提案出现频率过高、重复需求未过滤、部分已在做的工作仍被提案、
卡片交互体验差。恢复前需要重新设计去重、进行中状态感知和交互方式。

- `core/demand_discovery.py`：v1 信号 → 分类 → 去重 → 提案卡（`proposed` 台账行）。
  首个真实信号是失败的 Root 轮次。停用开关：`agent_config.json` 的
  `demand_discovery.enabled`（2026-12-11 新增，默认启用保兼容）。
- `core/demand_mining.py`：P3.2 LLM 需求提炼，后台 drain 每 60s 扫描，为符合冷却条件的项目
  调度一轮 Root 提炼 turn，6h 冷却，停用开关 `demand_mining.enabled`。
- `core/agent_work_items.py`：提案台账（ledger），Root 工具可见并可结算。
- `core/auto_delegation.py`：对 `proposed` 条目按白名单项目、每日次数限制和成本预算自动接续，
  停用开关 `auto_delegation.enabled`。
- Root 失败兜底路径中的自动提案已加配置门（`root_agent._publish_failure`），
  `demand_discovery.enabled=false` 时失败轮不会自动产生提案卡。
- Root 手动 `propose_demand` 工具保留：Root agent 显式决定时仍可写入台账，这是人工触发的
  手动路径，不在自动层内。

## 源码基线

实现固定对照 OpenAI Codex `rust-v0.144.1`，提交
`44918ea10c0f99151c6710411b4322c2f5c96bea`：

- `core/src/session/turn.rs`：同一 turn 内的模型—工具循环；
- `core/src/tools/handlers/multi_agents_v2/`：原生多 Agent 工具；
- `core/src/agent/control.rs`：Agent thread、消息、打断与状态；
- `core/src/agent/role.rs`：可选角色配置，不是固定流程；
- `app-server` 的 `thread/start`、`thread/resume`、`turn/start`、`turn/steer`、
  `turn/interrupt` 和事件协议；
- `item/tool/requestUserInput`：Root Agent 的原生用户提问协议。

MAC 不重新实现以上控制语义。升级 Codex 版本时先更新源码映射和协议测试，再升级运行时。

## 组件边界

源码按以下阅读顺序理解；目录分层只表达宿主职责，不规定 Agent 的工作阶段：

| 入口 / 模块 | 负责 | 不负责 |
|---|---|---|
| `api/main.py`、`feishu/handlers.py` | 应用组合、真人消息和显式命令入口 | 推测自然语言意图、替 Agent 规划任务 |
| `core/root_agent.py` | 持久 thread 的宿主生命周期、原生交互和结果交付 | Provider 的模型 / 工具执行循环 |
| [`core/delegation_tools.py`](../src/mac_system/core/delegation_tools.py) | 每个调用方独立的派工工具、权限核对、结果收取、补丁审阅与应用 | 重建原生会话或替用户改选助手 |
| [`core/delegation.py`](../src/mac_system/core/delegation.py) | 批次计数、文件写入范围、任务记录、补丁回执、重启时的领取和结果还原 | 设置本地并发席位或自动重跑终态任务 |
| `agents/root_runtime.py`、`agents/kimi_runtime.py` | 统一生命周期接口及各 Provider 原生协议适配 | 项目治理决策、飞书 UI 布局 |
| `agents/runtime.py` | 显式调用的外部 CLI 桥接 | Project Lead 的执行调度和静默接管 |
| `core/root_progress.py` | 进程内进度模型、用量摘要和卡片展示 | 数据库访问、发送卡片、调度或停止执行 |
| `core/project_service.py`、`core/root_sessions.py` | 项目 / 公开历史 / outbox 和 thread 身份持久化 | 新建另一套 Agent 工作流 |
| `core/project_owner.py` | 独立 Owner 的公开上下文与用户权威边界 | 读源码、实现、技术评审或测试 |
| `core/notification_service.py`、`feishu/card.py` | outbox 投递与纯卡片构造 | 运行 Provider 或决定项目方向 |
| `utils/identifiers.py`、`utils/usage.py`、`utils/redaction.py` | 无宿主状态的 ID、用量和脱敏工具 | 数据库连接、会话或执行策略 |
| `agents/orchestrator.py` | 兼容 facade，向旧调用方暴露统一 Agent 接口 | 编排决策、阶段路由或工作流状态机 |
| `feishu/accounts.py` | 多 Bot 账号注册表与 Bridge 构造（`FEISHU_BOT_ACCOUNTS_JSON`） | 消息路由或聊天归属判断 |
| `core/demand_discovery.py`、`core/demand_mining.py`、`core/auto_delegation.py`（已停用） | 失败信号 / LLM 提炼 / 自动接续的提案与委派 | 执行循环、项目治理 |
| `core/agent_work_items.py` | 提案台账（ledger）与结算 | 代替 Root 决策 |
| `agents/proxy_recovery.py` | mihomo/clash 代理节点健康检查与切换 | 模型选择或执行调度 |
| `core/provider_status.py` | 按助手、渠道和模型保存可用性，依据同实例成功或手动选择解除限制 | 执行本身或项目状态 |
| `core/result_sanitize.py` | 结果卡投递前的 GateGuard 声明等过程噪音净化 | 修改 Agent 输出或重新决策 |
| `core/lock_manager.py`、`core/workflow_links.py`、`core/project_workflow.py` | 项目级 asyncio 锁、协作链接与协作记录只读投影 | 另建工作流或替代 Root |

进度展示可以独立于 runtime 和数据库测试。Root 仍负责时间线轮换、交互暂停和
outbox 投递；展示模块只接收已观察到的内存状态，不解释协议或触发副作用。
旧的 Root 私有展示入口和 `project_service.generate_id` 暂保留导入兼容，不复制实现。

| 组件 | 责任 |
|---|---|
| Project Lead runtime | 统一创建、续接、运行、中断和关闭会话。当前助手支持时才使用原生追加和压缩 |
| Codex Project Lead adapter | 当前默认实现；透明传输 app-server thread/turn/event/server-request，不解释业务阶段 |
| Isolated Project Owner | 每次使用独立临时 Thread；先核对本轮真人指令、ProjectPolicy、用户策略和未完成承诺，再把执行汇报与项目历史作为证据，只提供审阅建议；不读源码，不承担技术 Review/Test，不规划实现、不编码、不调度具体工具 |
| ProjectService | 保存项目、ProjectHistoryRound、Root thread identity、用户规则、Owner 决定、问题、通知、成本和展示投影 |
| Feishu adapter | 按能力把消息追加到当前轮或保留到下一轮，把原生问题和事件渲染为卡片 |
| External agent adapter | 由同一份助手注册表构建独立任务执行器，按能力、权限、配置和可用性筛选接单者 |
| Runtime/hosting | 单一受管服务进程、服务地址、日志、计费与恢复 |

Owner 在完整结果成功展示后独立审阅一次。模型只有建议权。用户明确选择执行或直接下达指令才启动下一步。
服务重启时作废旧版尚未启动的 Owner 续推。原任务的恢复和投递重试沿用原机制。

项目的 `approval_config.mode` 为 `auto` 且私聊、身份与授权范围匹配时，MAC 在原卡送达后本地审批，无需调用 Owner 模型。
`commands` 仅覆盖 Codex 精确命令清单。`native_once` 允许原生单次操作，Codex 额外权限限本轮。Claude Code、Kimi、DSH 的回调只接受当前会话、当前轮次提供的单次选项。审批决定和飞书回执一并保存。
Codex、Kimi 和 DSH 先登记待写入的决定，确认本机输入管道写入后才保存成功回执。写入结果不确定时保留记录，不报成功、不重发。Claude Code 通过 SDK 回调直接返回本次选择。
条件未满足时保留原有审批流程。用户提问、下一步选择、完整汇报后的 Owner 审阅均不受影响。

每次 Owner 判断实际看到的公开上下文，以及用户随后提交的明确选择，都会写入项目事件日志。选择记录保留问题、可见选项、最终答案、选择人和来源，便于后续分析用户的选择方向；它仍是带上下文的历史证据，不会自动变成硬规则。

Root 通过 Codex 原生 `request_user_input` 表达执行中发现的实质疑问；MAC 投影原问题卡并等待用户回答。只有不同理解会实质改变结果含义、可信度、范围或验收口径时才询问用户，普通实现
选择由 Root 自行处理。MAC 不据关键词触发咨询，也不把它扩展成 Coordinator、额外动态协议或状态机。

不存在以下组件：

- Coordinator Agent；
- 需求/架构/Spec/Coder/Tester/Reviewer 固定流水线；
- REWORK 状态和失败类型路由器；
- MAC 自己实现的 spawn/wait/followup 协议；
- 根据关键词或“任务复杂度”选择流程的逻辑。

## Project Lead provider 边界

- `ProjectLeadRuntime` 是 MAC 执行循环依赖的唯一接口，统一 thread 创建/续接、turn、steer、
  interrupt、上下文压缩、动态工具绑定和 transport 关闭。
- `CodexAppServerThread` 继承该接口并保留 Codex 官方 app-server 协议；Codex 特有配置只存在于
  adapter 的构造边界，不进入通用执行循环。
- `ProjectLeadRuntimeRegistry` 根据 `RootAgentSession.provider` 创建实现。新项目使用
  `PROJECT_LEAD_PROVIDER` 的默认值，当前为 `codex`；已有项目继续使用自己持久化的 provider，
  服务重启不能静默换后端或丢失 thread。
- 同一个助手通过 `session` 声明持久会话，通过 `task` 声明隔离执行。两项能力分别生效。
  任务停用不影响项目会话。不能为它复制 Root 工作流、增加
  关键词路由或在 adapter 内静默 fallback。provider 的原生事件与审批必须由 adapter 映射到 MAC 的
  公共事件和交互边界。
- 用户明确固定项目执行助手时，可在项目 context 设置 `execution_provider`。该项目的
  新 Lead 会话、独立 Owner 和旧外部 CLI 目录/调用均以这一 provider 为首选。用户已授权的
  故障接管适用于明确选过助手的项目。独立 Owner 在本次只读
  审阅的通道故障时仍可按故障接管顺序换道并公开通知，但不会把固定项写回项目，也不改变
  Root/CLI 的 provider。已有会话必须先确认旧 runtime 及写入子进程停止，显式归档接管记录并
  清除旧 provider 的 native thread ID，不能把旧 ID 交给另一 provider 续接。

### 用户授权的故障接管

- `PROJECT_LEAD_FAILOVER_PROVIDER=kimi_code` 显式启用 Codex → Kimi 接管，默认留空。
  同线程首次续跑仍失败时，宿主按本轮授权、可执行文件和实例状态检查接管目标。只有找到
  可用目标才提前结束退避。重启续接同时检查已有授权的 Flash 备用渠道。无可用目标时，
  原线程继续使用剩余重试预算，普通卡片答复始终留在原线程。
  开启后 Kimi 明确遇到并发或额度拒绝时，宿主也可交给可用的 Codex。Claude Code 和 DSH
  使用 DeepSeek 时优先找可用备用渠道，没有时可交给 Codex。每轮最多切换一次。
  宿主按实例标记不可用，记录交接并通知。接管后沿用当前助手和渠道。其他项目的成功或手动选择
  只影响实例的可用状态，不触发回切。用户仍可主动更换助手或模型。工具已执行的请求不得直接重放。
  同一开关也覆盖独立 Owner 审阅：runtime 构造、模型调用超时、连接失败或原生重试耗尽时，
  确认旧进程停止后，按「项目 `execution_provider`（或 `PROJECT_OWNER_PROVIDER`）→
  `PROJECT_LEAD_FAILOVER_PROVIDER` → 其余已注册 Owner provider」的顺序换道，每个 provider
  最多尝试一次，并通过 outbox 为每次接管公开通知。固定 `execution_provider` 的项目同样适用，
  但只影响本次 Owner 审阅，不改 Root/CLI 的 provider；固定 provider 未注册时直接使用下一个
  已注册 provider。所有 Owner provider 都禁用内置编码工具、子 Agent 和全局 MCP，仅开放
  同一组只读管理工具；输出仍须通过同一 JSON Schema 和人类来源/授权校验。格式或业务校验
  失败不触发换道。原生重试耗尽、进程/协议故障、明确的上游不可用错误或模型连续静默才触发；
  取消、一般任务失败、等待审批和仍在执行的工具不触发。静默阈值由
  `PROJECT_LEAD_SILENCE_TIMEOUT_SECONDS` 配置，默认 300 秒。
- 宿主先关闭旧 provider 及其进程树，无法确认停止则中止接管，避免两个助手同时写入。
  随后持久化 `RootAgentSession.provider_handoff`，记录来源、原因、新 UUID 和本项目最近
  5 轮公开指令/已送达报告；不复制隐藏推理、工具原始输出或其他项目内容。Kimi 先核实
  工作区与完成状态，不重复已完成的外部或不可逆操作。
- `KimiWireThread` 使用 Kimi CLI 原生 Wire 1.3、持久 session、工具、steer/cancel、审批和
  提问能力；不启用 `--yolo`。接管通知和最终答案走 outbox，答案发送失败只补发已保存结果。
  服务重启复用同一 Kimi UUID。连接故障与额度受限后的接管都遵循同一规则。
- 此能力覆盖 Project Lead provider 故障，不替代 MAC 宿主的进程监护，也不保证全局网络故障
  时备用模型可用。备用失败原样展示；Project Owner 仍使用其独立后端。

### 自动恢复与独立修复助手

- 宿主沿用现有恢复扫描。启用自动接管后，原生轮次已确认结束、没有答案、重试确实耗尽且没有
  可用接管目标时，保留未交付的原轮次并展示等待原因。原实例有更新的成功记录，或获准的备用
  助手可用时，由原账号领取。领取前核对绑定、会话、指令、审阅状态和停止信号。
  [续接条件与边界](codex-continuation-retry.md#重试耗尽后如何续接)。
- [独立修复助手](mac-repair-agent.md)由外部按需运行。它只读故障统计，输出待审阅的代码和回归
  测试补丁。主服务不启动、不导入、不等待这个助手。助手停用、调用超时或崩溃均不影响原有
  进程监护、任务恢复、卡片投递及 Owner 审阅。

## Agent / 渠道 / 模型 关系

"Agent / provider" 在代码中有四个互不共享配置的命名空间，重名但不同空间：

| 命名空间 | 成员 | 注册/配置位置 | 生命周期 |
| --- | --- | --- | --- |
| 项目执行助手 | codex（默认）/ kimi_code / claude_code / dsh | `ProjectLeadRuntimeRegistry`，持久化在 `RootAgentSession.provider` | 每项目一条持久 native thread，`/agent` 切换 |
| Owner 代理 | codex / kimi_code | project_owner 独立 registry | 每轮独立临时 thread |
| 外部 CLI 任务 provider | claude_code / kimi_code / codex / pi / zcode | `agent_config.json` runtimes | 每次调用独立进程，模型固定写在配置里 |
| Codex 原生子 Agent 角色 | analyst / reviewer / delivery_acceptance / git | `codex_agent_roles` | 不是 provider，是 codex 原生 multi-agent 角色 |

Claude Code 执行轮以当前会话的真人请求原生结果为依据。普通轮次收到原生结果后，
如果输入已回显，且没有待处理请求、工具或后续活动，可以在短暂等候空闲通知后结束本轮。
有追加输入、主动中断或后台活动时，继续等待原生空闲通知。只有回复正文时，仍需等候
原生结果。超时日志会记录结果是否到达、最后的会话状态和待确认输入数。

云渠道决定模型请求发送到哪个端点、使用哪份凭据和计费规则。当前 Claude Code 和 DSH 的项目会话提供渠道选择。

- `deepseek` 官方（`api.deepseek.com/anthropic`）与 `volcengine` 火山方舟（ark coding 端点）。
- `openrouter` 用于 Claude Code。项目主助手须手动选择；独立任务仅在配置有效且开启免费优先时默认使用免费模型（`FREE_MODELS`），
  付费 DeepSeek（`PAID_MODELS`）只能由主助手显式选择。固定使用 OpenRouter Messages 端点和登记的模型清单。
  限流、额度及图片能力错误均不触发自动替换或付费替换。巡检按账号区分免费目录，密钥文件通过 `OPENROUTER_KEY_FILE` 指定。
- 官方渠道优先用绑定官方端点的 `DEEPSEEK_API_KEY`，也可使用独立的 `ANTHROPIC_*` 官方配置。显式密钥属于火山或其他端点时，禁止转发给官方渠道。没有显式密钥时 DSH 可使用原生凭据存储。
- 无显式 `/model` 选择时，默认渠道由 `.env` 的 base URL 域名推断，推断只发生在
  `ds_models.effective_channel()` 这一个入口。
- 渠道欠费（402/QUOTA 类）时自动切换与告警见 [README](../README.md) `/model` 段。

模型选择按助手分两类，持久化在 `project.context`：

- Codex：真·模型选择（gpt-6.x 目录），key 为 `lead_model`，内置默认 `gpt-6.2-sol`。
- Claude/DSH：DeepSeek 模型为 `deepseek-v4-{flash,pro}`，Claude 的 OpenRouter 选项由 `openrouter.MODELS` 映射至原生 ID。
  选择的实际是"渠道+规格"组合，持久化为两个 key：`lead_channel_{provider}` 与
  `lead_size_{provider}`；两 key 缺失表示"助手默认接口和模型"（由 `.env` 决定）。
  旧组合 key `lead_model_{provider}` 已废弃：`ds_models.read_ds_selection()` 读取端兼容，
  任何写入（`/model`、欠费自动切换）都会顺手完成迁移；存量数据由
  `scripts/migrate_ds_selection_keys.py --apply` 一次性迁完。
- 飞书选项卡上的 `"{channel}-{size}"` 只是边界线格式（选项 id），不进存储；
  解析与构造只允许走 `ds_models.parse_ds_choice()` / `compose_ds_choice()` 这一对 API，
  `selection_to_choice()` 负责存储态到线格式的转换。`DS_MODELS` 只映射 DeepSeek 渠道和规格。
- Kimi 不支持 `/model`。独立任务可从执行者实际可用的型号中选择，默认值与项目主助手分开。

## 生命周期

Project 只表达长期项目关系：`active / paused / cancelled`。一次 Root turn 结束表示“本轮
完成并可继续对话”，不把项目变成无法迭代的终态。

执行姿态只有：

- `running`：Root turn 或原生 Child Agent 正在工作；
- `owner_reviewing` 表示独立审阅已送达的项目汇报。
- `waiting_user`：Codex 原生 `request_user_input` 正在等待答案；
- `waiting_external`：明确等待系统外部事件；
- `idle`：当前没有运行中的 turn，随时可继续。

飞书卡片直接投影 app-server 事件和以上持久状态，不维护第二份展示状态。

活跃 Turn 的 provider transport 与拥有该 Turn 的 `RootAgentEngine` 一起登记在进程内 Root handle
中。飞书/API 创建的短生命周期 facade 只负责把 steer 转交给该 handle。新的真人消息到达后，
拥有进度状态的引擎先冻结旧进度卡并轮换展示 segment；native `turn/steer` 成功后在时间线
最新位置新发进度卡并追加“已收到本轮补充”。Provider 仍可使用同一 Turn，但旧卡不得继续更新。
若 native turn 已越过边界并拒绝 steer，facade 改为调度下一 Turn，旧卡同样保持冻结。

## 会话与上下文

- 一个项目对应一个持久 Root thread id；每条项目消息进入或 steer 到该 thread。
- 服务进程内复用同一个 app-server client 和已连接的 Root thread；turn 结束只释放本轮状态，
  不重复启动进程或回放历史。服务重启时才使用持久 thread id 恢复。
- Codex 自己负责 rollout、历史截断、compaction 和 Child Agent `fork_turns`。在
  `/multi proactive` 下，创建和恢复 thread 时均由 Codex 根据所选模型和原生配置确定
  自动压缩门槛与计数范围。模型窗口和预留空间仍生效。较大的窗口可能降低压缩频率，
  也可能增加单次输入量和等待时间。`/multi native` 切回原生派工和此前的 8 万 Token 门槛。
- 服务准备发重启预告时停止排队旧进度快照，允许在途发送收尾。各执行线程并行确认暂停，
  2 秒内未确认时只跳过对应项目的预告，仍按原流程处理续接。已持久保存续接的中断
  由恢复进度接替，手动停止、真实完成和失败仍独立报告。无回执的旧卡不自动重发。
- 用户原文直接进入原生 turn。宿主不在 turn 前另行启动或等待手动压缩，也不读取、重写或
  自行摘要对话历史。压缩 item 完成不等于用户 turn 完成。成功、失败和中断都以原生
  `turn/completed` 为准。
- 一轮累计 Token 会在每次工具往返时重复计算并大量命中缓存，只用于用量展示；上下文大小
  展示使用 app-server 的 `tokenUsage.last.inputTokens`，不得拿累计输入误判会话长度或触发
  宿主维护。原生压缩用量计入本轮累计差值一次。
- MAC 不把工具日志、Child Agent 全文结果或历史测试输出重新拼进下一轮 Prompt。
- 默认始终恢复同一 thread。只有用户显式发送 `/new`（兼容 `/newthread`）时，MAC 才调用原生
  `thread/start` 并替换项目绑定的 thread id；项目和目录保留，旧历史不 fork、不注入新会话。
- 项目目录是 Root Agent 的 cwd 和写入范围；workspace-write 下仍可按 Codex 原生权限读取
  相关参考目录。
- Root 使用 `approvalPolicy=on-request`。`.git` 等 Codex 默认保护的元数据通过原生命令、文件或
  权限审批获得临时授权，MAC 不复制沙箱策略，也不使用临时 Git 目录绕过它。
- 项目中的 `AGENTS.md`、skills、工具和 Codex 用户配置按 Codex 原生加载机制生效。

## 用户交互

- Root Agent 是唯一智能对话身份，但不是一个特殊的 Coordinator 类型。
- 系统能读取、推导或验证的信息由 Agent 自己取得。
- `request_user_input` 和原生审批先展示原卡。审批命中当前项目、用户和机器人绑定的授权时自动处理。
  其他问题和审批由用户在原卡回答。
- 每份完整 Root 结果汇报成功展示后，已启用的 Owner 审阅一次。收尾意见附在结果卡下方，有可执行建议或需要用户决定时才另发选择卡。回执只确认送达。
- 汇报送达后先持久化 Owner 审阅任务，再释放项目执行锁；Owner 的独立模型调用不得阻塞用户下一轮
  消息。汇报末页仍在时间线末尾时原地更新审阅状态。若其间插入其他卡，沿用同一投递记录，
  在最新位置重发带审阅意见或失败原因的汇报末页，补发时也不生成单独的审阅卡。服务重启时只恢复
  未完成的审阅任务，不重放已经完成的 Root Turn 或结果卡。若审阅完成前已有更新轮次，旧审阅
  标记为被后续消息接管，不得再修改 Owner 状态、发决定或推动执行。
- Owner 开关按 Project 持久化。关闭时不创建新的汇报审阅任务，也不参与原生问题或审批；已有问题
  仍按原协议直接等待用户。已经在执行的 Owner 结果若在关闭后返回，只能作废，不能晚到发卡或改状态。
- Owner 普通建议只展示能启动具体工作的 `execute`。有实际取舍时，优先提供 2–3 个可独立选择的方案，写清各自的交付范围、成本或风险。推荐项排第一，由用户决定。只有一个有用方案就只给一个。收尾或暂停时只返回 `record_only`，结论附在汇报里，不创建待选记录或单独的选择卡。确实需要用户明确决定时，`require_user` 保留拒绝选项。
- 宿主先用完整原始选项判断未完原任务能否续做，再过滤普通建议的按钮。飞书、微信和选择记录使用同一份实际展示的选项，过滤不会给任何操作增加授权。
  提交前可在原卡暂存选项，提交后关闭原卡，在时间线最新位置追加选择结果。
  只有用户明确提交 `execute` 选项才将该选择作为新用户指令交给 Root。建议和执行前确认的选中项说明随请求和公开回复上下文保留。多方案时，推荐项不会覆盖用户选择。置信度、历史偏好和沉默都不能授权新工作。
- 宿主续办未完原任务时只按真人原指令执行。后续审阅将同一项目、会话和原指令对应的上轮审阅依据单列为证据，对照选中项说明和公开汇报核实欠交内容。用户要求直接查看的内容要有展示或可访问的交付凭据。
- 同一真人指令再次自动续做前，宿主核对上次实际领取的欠交清单。剩余项必须是上次清单的非空真子集，新增交付的引文须出现在本轮公开汇报中且上轮没有。缺少清单或证据时停止自动续做，在原报告上说明原因。重启补投和领取任务时执行相同检查。用户追加的新指令单独判断。
- Project Owner 不是 Root 动态工具、Coordinator 或第二条工作流。每次判断使用独立临时 Thread，
  不读取 Root 隐藏对话、reasoning、工具日志或其他项目内容；进程 cwd 位于项目目录之外。它可以
  读取已成功送达用户的结果/决策卡、同一用户明确选择的带时间历史和白名单只读管理工具；Owner
  不读取项目源码，也不代替 Reviewer、Tester 或 Verifier 做技术判断。它只能
  通过 Codex 原生 turn-scoped `outputSchema` 一次返回结构化决定；不得用终态提交工具触发一轮
  只用于确认工具结果的额外模型调用。
- Project Owner 的身份属于用户层。用户原始输入和链接可跨项目进入只读证据档案，但默认上下文只放
  精炼后的用户策略；原文由 `search_user_history` 按需检索，用户原文中确实出现过的网页链接可由
  `read_user_link` 白名单只读工具查看内容，不能任意浏览。每条策略保存内容、全局/项目范围、
  硬规则/默认倾向、置信度、重复证据数、用户原话证据、时间、来源 Project 和生效状态。Project 范围和来源 Project 是
  两个独立字段，因此全局策略跨项目使用时也不会丢失证据出处。项目的一次性选择只进决定账本，
  不上升为长期偏好；同一判断至少由两个真实选择引用支持后，才可形成 `repeated_choice` 记忆。
- `ProjectPolicy` 不复制具体命令或一次性选择，只保存用户明确长期表达的 `explicit` 原则，或至少两处
  独立真人来源支持的 `inferred` 原则。每条记录保留全部来源原文、时间和相邻上下文；`inferred` 只能
  支持建议和低风险可撤销推进，不能代替用户授权。用户纠正旧原则时只能精确引用被替换记录；旧格式
  记录保留审计但不进入活跃原则上下文。
- 本机历史偏好可通过 `python scripts/import_owner_preferences.py --apply` 离线初始化。脚本扫描
  Codex、Claude Code、Kimi Code、Pi、ZCode 的真人 user 记录以及 `AGENTS.md`、`AGENT.md`、
  `CLAUDE.md`，结构化排除 SDK 任务合同、工具回传和系统包装，再由隔离 Owner 分批提炼并与已有
  策略做语义去重/冲突审计。每条新增记忆仍保留逐字证据和来源；默认不写库，只有 `--apply` 生效。
  `--archive-only --apply` 只归档去重后的真人原始输入和链接，不运行偏好推断，适合先建立完整可检索
  历史再渐进学习。
- 历史归档单位是有来源的真人事件，而不是去重后的孤立句子。每条事件保留 provider、Session、Turn、
  Project、用户原话，以及该 Turn 前后的用户可见问题/结果；前后内容只用于解释“继续”“1”“不是这个”
  等指代，永远不能成为用户偏好证据。相同文字发生在不同 Turn 时必须分别保留，只有 provider 明确重放
  同一消息/Turn 才能去重。飞书自然语言消息和卡片选择使用同一档案，其中选择必须连同原问题保存。
- MAC 自己启动的 Codex Thread 不能按协议里的 `user_message` 直接导入，因为其中同时包含飞书真人
  输入和 Owner 续推等系统传输消息。此类 Thread 由 `session_meta.originator=mac-system` 排除；真人
  飞书输入只从 `ProjectHistoryRound.user_instructions` 的显式来源读取，避免把 Agent 自己的话学成用户偏好。
- Owner 不维护独立目标状态，也不驱动后台定时复审。Owner 的判断依据是带来源、时间
  和原文上下文的人类规则，加上项目历史和未完成公开决定；无法可靠解决冲突时询问用户。
- 项目决定、承诺和结果引用按 Project 隔离。ProjectHistoryRound 从用户指令开始，在同一 Turn 接受
  steer 补充，并在汇报成功展示后记录最终结果；`/new` 只替换 provider Thread，不删除项目历史。
  Owner 先对照最新真人指令和本轮完整公开汇报，再参考项目原则、用户偏好和最近五轮摘要。更早历史按需通过只读工具读取。
- 汇报审阅同时接收请求来源。只有 `human` 来源的本轮用户原话是新增范围和授权证据；
  `project_owner` 和 `system_recovery` 产生的执行文字不得被再次解释为用户授权。旧决定和历史证据不能让
  状态查询、解释或只读请求意外恢复历史工作；继续执行必须与本轮请求和已展示汇报一致。
- 同轮已经生效的选择作为参考。用户选中 `execute` 才能通过建议卡启动工作。`record_only`、静默和历史授权均不推进下一轮。
- `ProjectOwnerReview` 保存建议、依据、影响、用户偏好和项目原则更新。旧版续推字段只用于历史记录。
  `ProjectOwnerState` 仅保留为旧数据库迁移输入，新运行路径不再写入，避免同一状态存在两份权威副本。
- Owner 执行后端通过 provider registry 构造；当前默认注册 Codex 实现，但治理协议、数据模型和卡片不
  依赖 Codex 类型。新增后端应实现同一隔离、只读、结构化输出契约，而不是改 Owner 业务流程。
- Owner 默认预载当前真人指令、全部 ProjectPolicy、未完成承诺、全部生效用户策略，
  以及本轮完整汇报、最近 5 轮的结果摘要、三条近期决定和最近 5 条跨项目真人选择；用户策略默认只携带结论、
  适用范围、置信度和来源引用。完整技术汇报、偏好原始证据、
  更早选择、原始用户历史与链接按需通过只读管理
  工具读取。Owner 对 Root 只表达用户价值、优先级、结果和边界，不输出文件、命令、协议字段或排查
  清单；技术不确定性只要求 Root 补足可用性证据。Codex
  隔离 Thread 的固定系统上下文仍会计入输入
  Token，不能为了伪造缓存命中而共享 Owner 与执行 Thread；费用卡应如实显示这部分后端成本。
- 阻塞式原生问题在原 turn 中等待飞书答案，答复后继续同一个 turn。
- Codex 通过已完成的异步消息发布题面与选项时，MAC 按项目、原 thread 和消息项去重，用
  outbox 投递确认卡。用户选择或输入答复后，向同一 thread 的活跃 turn steer，或为该 thread
  排队新 turn。此卡允许模型继续运行，由真人答复。服务重启后只保留仍绑定原 Codex thread 的
  待答卡，已换会话的卡会拒绝答复。
- 用户在运行中发送新消息时使用 `turn/steer`；展示层同时冻结旧进度卡，并在消息之后创建新的
  当前进度卡。Root idle 或 native steer 拒绝时开始下一 turn；是否延续 Turn 不影响卡片轮换。
- `waiting_user` 仍是活跃 Turn。未引用问题卡的新消息可以 steer 给 Root，但不等于
  `request_user_input` 响应：持久 `QuestionInteraction` 保持 pending，用户消息本身保留补充事实，
  原问题卡不被回写。回复单问题卡或提交卡片才走原生 request response。
- 飞书收到消息后立即在用户原消息上添加回应并创建当前进度卡；只要没有新的用户可见事件插入，
  最新卡可以持续投影准备、模型、工具、Child Agent、外部 Provider、等待和终态。出现真人消息、
  Owner 决定、问题或审批后必须轮换新卡，不能再更新时间线上更早的卡，也不能用伪造百分比表示进度。
- 长时间没有新事件时，进度卡显示已等待时间和最后真实活动时间。服务重启无法重新附着已经
  失去 app-server 进程的 active turn：MAC 先把旧问题和旧 turn 如实标成中断，再在同一个持久
  Root Thread 新开恢复 turn，带入原用户请求并要求先检查现状、避免重复不可逆动作。已经完成、
  仅在结果投递或 Owner 后处理阶段被关机的 turn 不得重跑。
- 面向用户的输出全部使用卡片。进度可以充分，但不得展示内部 task path、thread id、
  协议字段和原始工具日志。
- 飞书回复关系是显式路由信号：`parent_id` 通过 CardProjection 的 provider message ID 定位
  Project 和卡片类型。运行中进度卡回复 steer 到原 Turn，已完成卡片回复进入该 Project 当前
  Thread 的新 Turn；只携带卡片公开摘要，不恢复旧 Thread 或重放完整卡片内容。
- Project 是唯一导航边界，固定拥有工作目录和当前 Root Thread。`/open`（兼容 `/bind`）
  立即打开已有目录对应的 Project 并设为当前项目；同一用户在同一聊天已有同目录 Project 时
  恢复它，否则创建一个新的 Project。不同聊天不会因目录相同而共享 Project 或 Thread。
  不存在独立的“下一次新建项目目录”状态。
- `/new` 只替换当前 Project 的 Root Thread，项目和工作目录保持不变；普通消息只能进入当前
  明确选中的 Project，不回退到用户最近更新的其他项目。
- 进度卡保存 Project Lead 公开 commentary 形成的大步骤历史，以及当前大步骤中的真实工具、验证、
  协作和外部 provider 小步骤历史。主卡默认展示协作人数、各 Agent 状态和近期公开进展。
  子 Agent 的进展归属各自线程。子线程有原生轮次事件时，以它的 `turn/completed` 确认终态，
  只有新一轮 `turn/started` 才重新显示运行中。并行关系来自重叠的真实执行事件。
- 同一事件投影按渐进披露生成一个视图：蓝、绿、红三种卡片颜色表达运行、完成和失败；卡片
  上方用默认展开的“执行步骤”呈现大步骤，运行中附带当前小步骤；溢出历史进入可点击的“···”
  折叠区域，完成后收起小步骤。当前执行者和耗时位于步骤下方，执行链、模型、选择原因及分项
  用量放在默认折叠的详情中。成功结果卡汇总本轮参与者及其返回状态，最多列出四位参与者。
  最终采用哪些结果由 Project Lead 在交付正文中说明。

## MAC MCP 派工与外部 provider 选择

项目持久会话是用户入口。通过 MAC MCP 接单的任何执行者都可以查询 `list_agents`，选择合适的同事，用 `delegate_tasks` 并行交办和逐级收回结果。固定项目入口不影响明确选择其他执行器接单，项目会话仍留在原入口。MAC 统一校验权限、任务期限和批次预算，跟踪父任务，为写任务预约文件并生成隔离补丁。见[接入与冲突处理](coding-agent-integration.md)。

以下是保留的手动 CLI 兼容接口。

- `run_external_agent` 的 `provider` 由 Root Agent 在调用时显式选择，runtime 严格执行该
  provider，不静默 fallback。
- 两个以上互不依赖的外部 CLI 任务可由 Root 一次调用 `run_external_agents` 并发执行；该工具
  只是批量版 provider 桥，不判断意图、不固定角色，也不替 Root 决定任务或 provider。单个任务
  仍使用 `run_external_agent`。
- `list_external_agents` 向 Root 实时提供启用状态、非敏感配置说明，以及最近执行的进程完成率、平均耗时、平均
  工具调用数和已报告成本；这些指标只说明执行后端是否正常返回，不等于产物语义验收通过，
  且不暴露其他项目的任务内容。
- 用户显式指定 provider 时优先遵从；否则 Root 根据任务和上述证据动态决定，不使用关键词
  路由，也不按固定角色绑定 provider。
- `/agents` 只读取运行时注册表、非敏感配置和近期进程指标，显示实际可用、未启用或不可用；
  它不参与自然语言路由，也不触发 provider。
- 每次调用必须提供简短的用户可见选择理由，跟随用户当前语言且不含内部路由或协议黑话。
  飞书进度卡显示 provider、选择理由和外部 CLI 的真实活动状态。
- Codex 原生 Child Agent 角色与外部 provider 是两个维度：角色描述任务责任，provider 描述
  外部执行后端。普通委派优先使用 Codex 原生 Child Agent，只有独立 CLI 执行确有价值时才
  使用外部 provider。
- 各 provider 的模型缓存彼此隔离。MAC 不实现跨模型缓存层，也不把 Root 全量历史复制给外部
  CLI；Root 直接处理简单任务，原生相关子任务续接同一 Child Thread，外部 CLI 每次仅接收
  当前调用的最小充分上下文。进度卡按执行者分别投影 provider 原生 usage，未报告项不进入
  可核验合计。

## 动态工具与可配置角色

- 外部 CLI 作为 app-server `thread/start` 的 dynamic tool 注入；Codex 的 `thread/resume`
  不接受新的 dynamic tool 定义，因此不能假设旧 thread 会自动获得新 schema。
- Dynamic tool 的名称和 schema 保持稳定；provider 列表和运行指标通过只读工具实时获取，不写入
  schema。旧 Thread 始终优先续接其原合同，配置变化不得静默替换 Thread 或丢失项目对话；确需
  升级工具合同时只能由用户显式执行 `/new`。
- `analyst`、`reviewer` 等可选角色通过 Codex 原生 `[agents.<role>]` 配置提供，仅描述委派时
  的责任和边界，不组成固定流水线；内置 worker 继续承担普通实现任务。
- `agent_config.json` 的 `codex_agent_roles.git` 启用按需 Git Agent。角色文件的相对路径基于
  `AGENT_CONFIG_PATH` 所指配置文件的目录，绑定外部仓库时也使用同一位置。
  配置启用的角色时，使用 Codex 原生设置在 `spawn_agent` 中展示 `agent_type` 和角色说明。
- 有已授权的 Git 交付时，Project Lead 用原生 `spawn_agent` 选择 `agent_type="git"` 和
  `fork_turns="none"`。交接只包含工作树、获准文件或精确提交、各项操作的授权和目标、已有的验证结论。
  提交、推送和合并各自按授权执行。推送前扫描拟发布的文件树和历史，托管仓库的合并遵循目标分支保护。
  子线程保留 diff 和命令日志，只向 Lead 回传提交 SHA、远端分支或 PR、合并结果和具体阻塞。
- 运维可将 `codex_agent_roles.git.enabled` 设为 `false` 关闭试点。角色配置随服务正常维护重载，
  原有 Project Lead 会话可以通过原生 `thread/resume` 加载角色。
- Codex、DSH、Claude Code 和 Kimi 共用 MAC 上线验收入口。一次性维护和手动部署都将已启用的版本和
  必验场景写入 SQLite。定时任务按项目 ID 和操作 ID 发现交接、核对实际运行版本，并从 SQLite 领取 T4
  通过且仍需 T5 证据的操作。独立交付验收 Agent 从结构化状态判断待补场景，将回执写回同一记录。
  有权限的独立执行者可在同一记录提交真实界面观察。Lead 对话留在原会话。恢复通知和 Owner 审阅各自流转。
  见 [变更后交付验收](mac-delivery-acceptance.md)。
- `codex_agent_roles.delivery_acceptance` 提供一种按需执行方式。Codex Lead 可用原生
  `spawn_agent` 选择 `agent_type="delivery_acceptance"` 和 `fork_turns="none"`，提供工作树
  或 MAC 部署操作、获准入口和场景。子线程回传各场景结果和证据引用。运维可将
  `codex_agent_roles.delivery_acceptance.enabled` 设为 `false`，随正常维护关闭该角色。

## 服务托管与恢复

- 本机服务由一个 launchd job 持有；启动脚本只安装、拉起并核对真实监听 PID，禁止同时
  存在 reload 进程、旧后台进程和新服务进程。
- 正常关闭会将正在执行的 native turn 标记为“被服务重启中止”。每次启动同时对账 Project、
  RootAgentSession、审批和问题交互，释放无人持有的 `running`、`owner_reviewing`、
  `waiting_user`、`resolving`
  状态；原进度卡可结束同一未完成执行事件，已失效问题卡应关闭，恢复结果在最新位置展示，
  避免把重启这一较晚事实写回旧问题卡。
- 恢复不是伪造原 turn 仍然存活，也不静默重放工具。只要持久记录中存在原用户请求和 Root
  Thread id，启动后会自动调度一轮安全续接；缺少可靠请求时保持空闲并明确中断，不猜测任务。

## MAC 扩展边界

MAC 只增加 Codex 产品本身没有的能力：

1. 飞书移动端交互与卡片状态同步；
2. 项目目录绑定和项目切换；
3. 外部 coding-agent 后端；
4. 本地服务托管、成本和 profiling；
5. 可靠通知、幂等和重启恢复。

这些扩展不得改变 Codex 的 turn loop、多 Agent 工具语义、上下文所有权和 Root Agent 权限。

## 不变量

1. 用户消息不会先被编译成固定阶段或 DAG。
2. Root Agent 第一轮就拥有正常 Codex coding 权限。
3. Codex 原生多 Agent 工具由 Codex 执行，MAC 只消费事件。
4. 同一 app-server request 只产生一次持久副作用；同一未结束事件只维护一张可更新卡片，
   后续提交和决定必须追加新事件卡。
5. AI 决策只响应原生 `request_user_input` 或已经完整送达的 Root 结果汇报。问题答案必须先以
   同一原子提交协议持久化，再关闭原问题卡并追加结果卡；原生审批的 Owner 说明可在提交前合并在
   该卡，普通问题与汇报
   决定可按需追加决策卡。卡片发送失败由 outbox 重试，绝不能
   在答案落库前显示“已应用”。Owner 不能改变 Root tool profile 或替代 Root 控制循环。
6. `request_user_input` 的答案只返回仍存活的原生请求；重启丢失内存请求时必须将旧交互标记为
   已中断，不得伪装成原 Turn 已经收到答案。
7. 一轮结束后项目保持可继续迭代。
8. 外部 Agent 后端必须适配相同的任务、消息、打断、状态和成本语义，不能反向引入阶段流。
9. 不为单个用户措辞、项目名或错误文本增加关键词分支。
10. 同一服务进程内相邻 turn 复用 app-server；动态工具调用契约改变时才迁移 Root thread。
11. 每个 Root turn 记录官方协议边界的相对耗时和累计 token 计数差值；没有 Provider 报价时
    费用保持未知，不用 `$0` 代替。

## 验证

修改执行内核后必须依次通过：

1. Root runtime 协议测试；
2. API、持久化和飞书投影测试；
3. 真实 Codex app-server 项目回合；
4. 真实飞书私聊界面测试；
5. 通过 MAC 对已有项目执行修改、调试和继续迭代；
6. 个人 Agent 项目的身份、风格、记忆、few-shot、skills、工具、发送文件和可访问性黑盒。
