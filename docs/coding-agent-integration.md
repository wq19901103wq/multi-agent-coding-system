# 接入新的 Coding Agent

**每种助手只在 [ADAPTERS](../src/mac_system/agents/adapters.py) 登记一次。** 同一条记录可以提供项目会话、隔离任务或两者。MAC 根据能力生成入口，再按配置、权限和模型状态筛选派工候选。接入时无需维护两份助手名单，也无需复制 Root 执行循环。

只换云渠道或型号时沿用原助手。例如 Claude Code 经 OpenRouter 调用 GLM，助手、云渠道、模型分别是三项。核对新渠道的凭据、模型参数、价格和限额即可。

## 现有助手能做什么

下表按 2026-12-17 开发工作区的注册表、客户端实现和仓库 [agent_config.json](../agent_config.json) 整理。项目会话可以发起派工，能否被其他助手选中接单则单独判断。表中的“可接”表示实现了该权限且配置未停用。实际调用还取决于本机安装、凭据、项目授权和对应模型是否可用。

| 助手与注册 ID | 项目会话与运行中追加 | 开启 `/multi proactive` 后发起派工 | 接收 MAC 派工 |
| --- | --- | --- | --- |
| [Codex](../src/mac_system/agents/codex_runtime.py) · `codex` | `/agent codex`，app-server，原生 `turn/steer` | 可以，当前轮可收到完工提醒 | 可接只读和指定文件写入，支持 `read_files`、`shell` |
| [Claude Code](../src/mac_system/agents/claude_runtime.py) · `claude_code` | `/agent claude`，Claude Agent SDK，可向当前轮追加 | 可以，当前轮可收到完工提醒 | 可接只读和指定文件写入，支持 `read_files`，`shell` 取决于主机 |
| [Kimi](../src/mac_system/agents/kimi_runtime.py) · `kimi_code` | `/agent kimi`，Wire，支持 `steer` | 可以，当前轮可收到完工提醒 | **当前停用**。已实现只读、指定文件写入、`read_files` 和有条件的 `shell`，保留原实现 |
| [DeepSeek Harness](../src/mac_system/agents/dsh_runtime.py) · `dsh` | `/agent dsh`，ACP 暂不支持 `steer`，补充消息排到下一轮 | 可以，下次调用派工工具时收到提醒 | 检出 CLI 和凭据后可接只读和指定文件写入，支持 `read_files`，`shell` 取决于主机 |
| [Pi](../src/mac_system/agents/pi_worker.py) · `pi` | 无项目会话入口 | 无 | 仅提供任务 CLI，未声明 `delegation_access`。即使启用了运行时也不进入 MAC 派工候选 |

**从哪里核对**

- `/agent` 列出支持项目会话的助手。命令接受注册 ID 或别名，例如 `/agent claude_code` 和 `/agent claude` 指向同一条记录。四种会话均有创建、恢复、运行、打断和关闭接口，均支持 `/model`。
- Kimi 主助手默认沿用客户端配置。用 `/model k3.2-flash` 或 `/model kimi-code/k3.2-flash` 手选 [K3.2 Flash](https://www.kimi.com/code/docs/kimi-code/models.html)，用 `/model default` 恢复默认。验收时检查选项卡的当前标记和切换回执，确认执行中的任务继续运行，下一轮在原项目目录开启新对话。Owner 和子任务设置不变。
- Kimi CLI 1.17.0 先从本地目录解析 `--model`。如果目录还没有 Flash，MAC 用同一官方会员账号的 `kimi-code/kimi-for-coding` 条目绑定登录，在 Wire 子进程通过 `KIMI_MODEL_NAME` 指定 `k3.2-flash`，不改全局配置。缺少官方登录配置时提示重新登录，模型权限以实际请求为准。
- `/agents` 展示配置和外部运行时状态。要确认本轮能派给谁，查看派工方的 `list_agents` 返回的 ID、`access`、`tools` 和 `profile`。例如配置里还有停用的桌面端 ZCode，当前没有对应的 MAC 适配器。
- Claude Code、Kimi 和 DSH 的 `shell` 要求 macOS 可用的 [隔离验证工具](../src/mac_system/agents/verification_shell.py)，派工时还须声明 `requires: ["shell"]`。子任务继续派工时沿用上级权限，完工提醒随下一次 MCP 回执返回。提醒只报告状态，完整结果用 `action=result` 领取。

## 最小接入示例

在 `agents/adapters.py` 的 `ADAPTERS` 增加一项。示例假设客户端已经提供会话构造函数和符合标准构造参数的行式 CLI。只实现了一项能力就省略另一项。

```python
ADAPTERS["example_cli"] = CodingAgent(
    name="Example", alias="example",
    session=build_example,
    task=cli_task(ExampleRuntime, "example_bin"),
    mcp=True,
)
```

| 声明 | MAC 使用方式 | 客户端需要提供 |
| --- | --- | --- |
| 注册 ID、`name`、可选 `alias` | 统一显示名称。支持会话时自动接受 `/agent example_cli` 和 `/agent example` | 使用唯一、稳定的小写 ID，与客户端的 `provider_id` 或 `provider_name` 对齐。可用 `short_name`、`task_label` 指定简称和接单显示名 |
| `session` | [build_lead_registry](../src/mac_system/agents/adapters.py) 创建项目会话，`session_commands()` 生成切换命令 | `(settings, agent_config, context) -> ProjectLeadRuntime`。创建时读取最新配置 |
| `task` | [build_agent_runtime](../src/mac_system/agents/runtime.py) 构造任务运行时。还须声明 `delegation_access` 才能接 MAC 派工 | `(settings, runtime_config) -> AgentRuntime 或 None`。标准 CLI 可用 `cli_task` 检查可执行文件并传入型号 |
| `mcp` | 允许项目会话在 `proactive` 模式发起 MAC 派工 | 默认关闭。启用前验证会话能绑定派工工具，并在恢复后重新绑定 |
| `capabilities` | 声明持久工具、累计用量和原生子任务事件 | 默认全关。当前只有 Codex 声明这三项。其他助手仍可使用 MAC 派工 |

同一个客户端可以复用底层实现。若客户端在两种场景使用不同协议，分别连接其原生接口。例如 Codex 项目会话用 app-server，隔离任务用 CLI。任务必须在授权的工作区内执行，不能直接借用项目会话或继承它的权限。

在 [Settings](../src/mac_system/config.py) 声明可执行文件路径，按需接入本机凭据。在 [agent_config.json](../agent_config.json) 的 `runtimes` 下设置任务选项。省略 `enabled` 时默认尝试构造任务运行时，构造函数返回 `None` 时跳过。设为 `false` 可停用接单，保留项目会话和发起派工的能力。已有 `agents.<name>.runtime` 固定映射时，检查它仍指向可构造的运行时。

```json
{
  "example_cli": {
    "enabled": true,
    "mode": "headless_cli",
    "model": "example-model",
    "description": "读取项目文件并返回分析结果"
  }
}
```

## 隔离执行能力

1. 实现 [AgentRuntime](../src/mac_system/agents/runtime.py) 的 `execute` 和 `cancel(task_id)`。行式 CLI 可继承 `_JsonLineCliRuntime`，实现 `build_command` 和 `parse_events`，用 `_configure_mcp` 注入本次工具端点。只允许通过 MAC 工具访问文件的客户端可参考 [DSH](../src/mac_system/agents/dsh_worker.py) 和 `_McpOnlyCliRuntime`。
2. 在运行时声明实际支持的权限和工具。例如只读文件用 `delegation_access = frozenset({"read_only"})`、`delegation_tools = ("read_files",)`。权限默认空，单独运行 CLI 并不授予接单权限。只处理随任务附带的文本时，工具设为空元组。能约束目录且验证越界写入会被拒绝后，才加 `workspace_write`。工具名、`read_via_mcp` 和 `verification_via_mcp` 不扩大授权。
3. 在 MAC 托管派工模式下，把每次收到的 `mcp_endpoint` 接给客户端。使用回环地址、Streamable HTTP、临时鉴权和本次超时。复用 [MAC 工具传输](../src/mac_system/agents/local_mcp.py) 和 [DelegationTools 的工具定义](../src/mac_system/core/delegation_tools.py)，验证能查同事、收取结果和在授权内继续拆分。关闭客户端原生派工入口，避免绕过权限。不要改用户全局配置，也不要把凭据写入命令行、项目、日志或卡片。
4. 用 `progress_callback` 回传公开进度。将正文或结构化结果、文件、工具调用、用量和失败映射到 `AgentRuntimeResult` 的 `raw_result`、`output_json`、`output_files`、`tool_calls`、`cost_info`、`success` 和 `failure`。日志脱敏。取消、超时和父任务关闭时终止进程树、在途调用并清理临时配置。调用完成后由派工者验收交付物。

## 子任务如何跨重启续接

后台派工 `delegate_tasks(action="start")` 的原生会话续接与主助手的 `resume_thread` 分开实现。**适配器负责认准原会话，MAC 负责判断任务能否继续，并保留原隔离副本。**

| 时机 | 适配器要做的事 |
| --- | --- |
| 声明支持 | 设置 `supports_worker_resume = True`，让 `execute` 接收关键字参数 `worker_session=None`。没有该参数时仍兼容普通调用。 |
| 首次执行 | `worker_session.resume_id` 为空。拿到原生会话身份后尽早调用同步方法 `worker_session.started(native_id)`，由宿主持久化。不要等任务完成才保存。 |
| 服务恢复 | 按 `resume_id` 精确打开原会话，重新注入本次 MCP 端点和临时凭据。校验客户端实际打开的身份，再调用 `started` 确认。禁止用“最近一次会话”代替，找不到已记录的会话或身份不符时明确失败。 |
| 保存会话 ID 前异常退出 | 原任务重新领取成功后，MAC 为客户端提供新的私有目录，保留已有的任务编号和隔离工作副本。不得从无主目录猜测会话或删除旧内容。保存 ID 后，后续重启沿用与该 ID 配套的目录。 |
| 客户端有特殊要求 | 行式 CLI 用 `_configure_worker_session` 组装启动参数，必要时返回稳定工作目录。用 `_observe_worker_session` 从事件读取身份。需要任务私有目录时使用 `worker_session.private_directory()`。 |

[WorkerSession](../src/mac_system/agents/runtime.py) 当前只接受规范 UUID。其他格式需要能在重启后准确找回原会话的映射。客户端无法精确恢复时保留默认的 `supports_worker_resume = False`，不要假报续接成功。

下表列出客户端已经实现的续接方式。`supports_worker_resume` 只描述如何找回原生任务会话。它不会开启 Kimi 接单，也不会为 Pi 授予 MAC 派工权限。

| 现有适配器 | 找回会话的方式 |
| --- | --- |
| [Codex](../src/mac_system/agents/codex_worker.py) | 从 `thread.started` 取 ID，使用 `exec resume <UUID>` |
| [Claude Code](../src/mac_system/agents/claude_worker.py) | 从 stream-json 的 `system/init` 取 ID，使用 `--resume` |
| [Kimi](../src/mac_system/agents/kimi_worker.py) | 固定 `--work-dir` 和 `--session`，检查原上下文 |
| [DSH](../src/mac_system/agents/dsh_worker.py) | 沿用原工作目录和 `session-<UUID>` 的持久会话及检查点 |
| [Pi](../src/mac_system/agents/pi_worker.py) | 用 `--session-dir` 和 `--session` 指定原会话文件 |

[宿主](../src/mac_system/core/root_agent.py) 核对当前项目会话是否允许派工。[任务记录与恢复](../src/mac_system/core/delegation.py) 按原轮次、线程、工作目录和父任务找回直接派出的任务，沿用原批次计数。每次服务重启都可续接被中断、尚有时间且未取消的任务，恢复次数只作记录。同一次中断只允许一个执行者领取。再次中断时保留原会话目录、隔离副本和最初的基线，累计计算执行用时。已结束的任务只恢复可收取的结果。缺少恢复依据、已取消或已超时的任务不自动重跑。显式 `retry_of` 会创建新任务。

新派工、重试和续跑通过 [DelegationTools](../src/mac_system/core/delegation_tools.py) 共用执行者、文件范围、模型可用性和所需工具检查。续跑还要核对原渠道与原生会话能力。[隔离工作区](../src/mac_system/agents/delegation_workspace.py) 保存并核对原副本和基线，恢复后仍要审阅补丁并验证。只保存了派工记录、没有原生 ID 的任务可能按原指令重新执行，不能保证接上进程内临时状态。

## 持久会话能力

接口定义见 [ProjectLeadRuntime](../src/mac_system/agents/root_runtime.py)。

- 从 `ProjectLeadRuntimeContext` 取得工作目录、工具、事件与请求回调、模型和协作模式。提供 `provider_id`、`display_name`、`thread_id`、`active_turn_id`、`active_model`。
- 实现 `create_thread`、`resume_thread(thread_id)`、`run_turn(text, *, output_schema=None)`、`steer(turn_id, text)`、`interrupt(turn_id)`、`update_bindings`、`close`。恢复后重新绑定工具和回调。按客户端能力实现后台终端清理和可达性探测。
- 支持运行中追加时，校验当前轮次后提交。协议不支持或明确未提交时，像 DSH 一样抛出 `ProjectLeadRuntimeError`，由宿主将消息排到下一轮。不要返回虚假的成功回执。
- 支持当前轮完工提醒时实现 `notify_completion(thread_id, turn_id, text)`。只向匹配的活动轮次发送内部状态。没有该接口时，沿用派工工具回执中的 `completion_notices`。
- 用 `AgentEvent` 和 `TurnResult` 返回公开事件与终态。通过[审批适配层](../src/mac_system/agents/approval_adapter.py)转换原生审批和提问，交给宿主判断授权并展示原卡，再把答复送回原请求。
- 各主助手在原生协议支持时提供「本会话允许」，由用户手动选择。Kimi 的 Wire 审批返回 `approve_for_session`。Claude Code 仅在 SDK 为当前工具明确提供一条可完整展示的会话允许规则（`addRules`、`allow`、`session`）时展示规则范围，原样返回该规则。不会将写入用户或项目配置的建议转成会话授权。当前 DSH 的 ACP 只提供 `allow_once` 和 `reject_once`，不推断 `allow_always` 为会话权限。自动审批始终按次处理。
- Codex 的 MCP 工具审批复用同一次性授权和回执流程。仅当前主助手会话、当前轮次的低风险电脑操作 `mcp_tool_call` 空表单可按原项目授权自动返回 `{"action":"accept","content":{},"_meta":null}`。其他工具审批由用户处理。表单和链接请求仅可手动拒绝或取消，MAC 不采集数据或打开链接。
- 已验证的本机电脑操作插件请求访问单个应用，且 `_meta.persist` 为 `"session"` 或包含该值的列表时，卡片增加「本会话允许」。只有用户明确选择才返回 `{"action":"accept","content":{},"_meta":{"persist":"session"}}`。写入时若原始调用或桥接进程已失效，取消该审批。会话授权由原生插件管理，MAC 不写项目授权，也不提供永久允许。验收见 `tests/test_native_approval.py` 和 `tests/test_root_runtime.py`。
- 启动器用 `MAC_CUA_CONFIG` 指定注册文件，用 `MAC_CUA_SHA256` 依次记录插件清单、注册文件、已验签程序的 SHA-256，以冒号分隔。原版本和自定义路径仍须精确匹配。缺少配置或摘要格式错误时保留人工审批。
- 仅当原路径是 `~/.codex/plugins/cache/openai-bundled/unified-computer-use/<版本>/.mcp.json` 时，MAC 才跟随 `/Applications/ChatGPT.app` 内置的更高版本。旧目录可以已被清理。版本取自应用内置清单，并与应用版本及缓存清单核对。每次用 macOS 校验应用、桥接程序和辅助服务的签名、OpenAI 团队标识及各自的程序标识。签名校验失败、路径重定向或校验期间文件变化时转人工。
- 桌面端会将内置模板生成可运行的注册文件。MAC 核对启动命令、参数、启用状态、传入的环境变量名及模板其余字段。环境中的版本、用户目录、可信代码路径和辅助服务路径逐项核对。其余环境值包含审批策略和工具定义，按键排序后以紧凑 JSON 计算 SHA-256，与 `codex_computer.py` 中的已审阅摘要比对。若这些设置变化，须审阅差异后更新摘要。不得从待验证的缓存自动更新信任依据。
- 两条路径都只接受当前 Codex 进程首次启动且就绪的本地连接。核对唯一直接子进程的参数、程序路径、环境和启动时间。进程退出、匹配不唯一或连接重载时转人工。识别升级不会写回启动器配置或修改项目授权。仍须命中原项目 `native_once` 或 `computer_use_once`，且只对符合条件的低风险请求选择「允许本次」。
- 需要持久工具、累计用量或原生子任务事件时，在同一条登记中传入 `capabilities=LeadCapabilities(...)`，对应字段为 `persistent_tools`、`cumulative_usage`、`native_children`。

## 独立的 Project Owner 权限

普通助手接入无需修改 Owner。当前独立审阅入口有 Codex、Kimi 和 Claude Code。接单开关不影响 Owner 资格。只有明确要让新客户端审阅汇报时才开放此入口。

使用 [ProjectOwnerRuntimeContext](../src/mac_system/core/project_owner.py) 提供的独立目录、工具和回调，每次新建临时会话。只读取项目公开上下文，按决策 schema 返回结果。不得复用主线程、读取源码、写文件或派工。在 [owner_adapters.py](../src/mac_system/agents/owner_adapters.py) 接入 `owner_builders`、`OWNER_PROVIDER_NAMES`、结构化输出校验和基础设施失败识别。用 `PROJECT_OWNER_PROVIDER` 选择。汇报送达后才开始审阅，审阅失败不能视为放行。

## 适配器之外还要检查什么

[飞书命令](../src/mac_system/feishu/handlers.py)和[状态列表](../src/mac_system/core/provider_status.py)从同一份登记读取会话能力和显示名。接入时无需再添加命令分支。按需补充有差异的渠道和模型规则。

| 检查项 | 当前入口 |
| --- | --- |
| 模型与云渠道 | [lead_adapters.py](../src/mac_system/agents/lead_adapters.py) 中的 `lead_models`、`selected_model`、`lead_backend_model` 和 `worker_profile`、`worker_channel`。任务型号不改变项目的模型选择。 |
| 计费、限额与失败 | [billing_cloud](../src/mac_system/agents/billing.py) 核对实际渠道。把明确的配额或并发拒绝映射到[公共失败识别](../src/mac_system/agents/ds_models.py)，按助手、云渠道和模型记录。单独的 429、普通报错或空答不能判为额度耗尽。 |
| 接管资格 | 注册不会自动扩大 `HANDOFF_SOURCE`、`HANDOFF_TARGET` 或 `QUOTA_FALLBACKS`。适配器如实返回失败，宿主按现有授权处理接管和通知。 |

沿用宿主的候选过滤、任务计数、权限、隔离、补丁合入、[统计](../src/mac_system/core/root_sessions.py)和[卡片投递](../src/mac_system/core/notification_service.py)。不要在每个客户端重复实现重试、换助手、审批、发卡或 Owner 审阅，也无需为新客户端改写主执行循环。

## 接管和投递如何配合

只在 `ADAPTERS` 登记一次。保留助手原有的持久会话、隔离执行、工具、审批、取消和续接能力。支持图片、支持会话与允许自动接管分别判断。新增渠道或型号不改变助手身份，也不自动获得接管资格。

- 客户端报告本次使用的确切型号、原生线程与轮次、工具活动和失败原因。MAC 按助手、渠道和模型核对可用性。读图切换在停旧执行前和交接后复查。已知受限就不调用，原生卡片答复绑定原线程，执行过工具不能自动重放整条请求。
- 适配器保留原会话的恢复预算。支持追加续跑的适配器可在失败后调用本轮的 `handoff_available` 检查是否已有可用目标。未绑定回调或返回假时继续原有恢复策略。返回真时可以提前将原始故障交还宿主。接管选择、通知和启动都由宿主负责，适配器不自行切换。
- 已获授权的接管沿用原项目和审阅顺序。接管通知进入 outbox 后可独立补送。结果各页全部送达才审阅。Owner 只提建议，用户明确选择执行或发出新指令才能启动下一步。审阅、补送和重启均不能触发旧建议。
- 首次发送失败后由 outbox 负责重试。保持同一事件键和飞书消息 UUID，原生提问或审批等待原卡回执，不重复发送。不同账号分别取待发项和派发审阅，单个账号等待确认时其他账号仍可工作。

接入时覆盖受限读图目标、决定卡补送时重启、重复回执、停止后迟到的回执和两个账号一快一慢。相关用例见[读图切换](../tests/test_vision_failover.py)和[送达顺序](../tests/test_owner_delivery_order.py)。

## 接入验收与回退

只验收本次开放的能力。下表给出可参考的测试，接入时要用新助手自己的 ID 和事件样本覆盖相同行为。

| 范围 | 至少核对 | 测试参考 |
| --- | --- | --- |
| 一次登记 | 仅有 `session` 时可切换项目助手，仅有 `task` 时不出现项目命令。两者都有时，停用任务运行时仍能打开项目会话。核对 ID、别名和状态卡一致。 | [注册与入口](../tests/test_coding_agent_adapters.py) |
| 隔离执行 | 按实际权限进入 `list_agents`，权限为空时不出现。验证已开放的读写范围、下级派工、冲突、取消、超时和用量。明确不可用的实例在卡片送达前退出候选。 | [派工](../tests/test_root_agent.py)、[隔离](../tests/test_delegation_workspace.py)、[模型与额度](../tests/test_worker_models.py) |
| 原生续接 | 任务完成前连续中断两次，每次恢复时核对同一 ID、新 MCP 凭据和未交回的草稿。换错 ID、丢失会话、基线变更时不能静默新开或覆盖。已交回结果按原任务名领取，用户停止后不再续接。 | [连续重启](../tests/test_worker_models.py)、[通用运行时](../tests/test_runtime.py)、[Claude Code](../tests/test_claude_worker_resume.py)、[DSH](../tests/test_dsh_worker.py) |
| 项目会话 | 验证多轮、追加消息或排到下一轮、提问、审批、取消、重启恢复和项目隔离。支持 MAC 派工时再验证完工提醒与协作模式切回。 | [主会话](../tests/test_root_runtime.py)、[接管](../tests/test_lead_failover.py) |
| Owner | 验证会话隔离、决策格式、错误回传和失败不放行。 | [Owner](../tests/test_project_owner.py)、[故障处理](../tests/test_owner_failover.py) |

回退时停用新增入口，确认新任务不再派给它，已交回的结果仍可领取。主助手切回原有选择，协作模式可用 `/multi native` 切回。分别记录模拟测试、真实客户端调用和飞书界面结果。生产发布沿用[上线 SOP](release-readiness.md#功能上线-sop)。

## 上下文和用量

优先沿用客户端自己的上下文管理。适配器只上报已有的公开事件。Codex 和 Kimi 的压缩事件、Claude Code 的 `compact_boundary` 共用 `contextCompaction`。只收到完成信号时不推算开始时间，不保存压缩摘要。DSH 暂无已核实的等价事件，缺少信号时保留未知。按轮次上报的用量直接使用，只有声明累计用量的适配器才读取历史基线。切换助手时用新的模型和执行者记录后续进度。

## 工具约定

用同一会话验证 `native → proactive → native`，核对实际可调用的工具、旧入口拒绝回执和会话历史。Codex 线上 0.177.3 使用 `features.multi_agent_v2.disable_native_tools` 关闭原生协作工具，保留 V2 的模式提示。旧版 0.144.1 不支持该字段，使用旧版时选 `native`。只关 V2 可能重新暴露 V1 工具。

Codex 关闭原生派工后，查询同事前也要求读取完整的 `multi-agent` 技能。MAC 在统一派工模式下把[技能全文](../src/mac_system/agents/skills/multi-agent/SKILL.md)随模式提示交给 Codex 项目会话和接单进程，Claude Code 和 Kimi 项目会话复用同一份内容。新接入客户端若有同类要求，检查恢复会话和隔离接单时是否都收到全文。无需在用户目录或业务仓库安装技能。

- 简单检索、计数和小修改由当前执行者处理。用户指定分工、确需独立判断或并行能节省总时间时，按可独立验收的成果分工。共用准备和验收的步骤合并，交付时附验证证据并说明未验证条件。自己完成接到的分析或复核，避免换个说法把整题再派一次。
- `list_agents({})` 返回当前可选执行器、权限、本地工具 `tools`、能力说明、按助手、云渠道和模型统计的任务交付与进程执行情况、超时上限、剩余任务数和可写范围。用户指名时，调用者选对应 ID，无法执行时说明原因，不自行换人。派工前补齐材料，确认隔离副本能取得所需输入和依赖版本。用 `requires` 列出实施和验证需要的工具。例如只交补丁可按需声明 `["read_files"]` 并申请写权限，还要读文件并运行测试时声明 `["read_files", "shell"]`。写权限不保证有 Shell。已声明的工具不匹配时，整批在启动前退回。
- 首次派发纯文本任务可省略 `requires`。用 `retry_of` 重试时，省略该字段会沿用上次声明，服务重启后也一样。若已附齐材料，重试只需处理文本，可显式传 `requires: []`。工具声明不改变访问权限。
- 同一调用方在同一轮内，执行器、权限、写入文件集合和任务正文相同（忽略首尾空白）时，同批或在途的重复单会在启动前被拒绝。后台任务按提示取回原结果，同步任务等原调用返回。不同执行器可接同一份盲评输入。同一执行器做独立对照时，在正文说明各自的复核角度或样本编号。任务结束后输入可能变化，不凭正文自动复用旧答案。
- `delegate_tasks` 接收一项或多项独立任务，同批并行。优先传 `action=start` 和 `tasks`，收到任务名后立即继续手头工作。省略 `action` 兼容旧调用，等待整批后按输入顺序返回。每项均提供 `assignee`、项目内唯一的 `task_name`、用户可读的 `reason`、自包含的 `message`、`access` 和 `timeout_seconds`。写任务另需 `write_paths`。结果逐项看 `success`、`message`、`message_truncated`、`error` 和未应用的 `patch`，只续做未完成的部分。
- 派工方在同一轮用 `delegate_tasks` 传单个 `task_name` 和 `action=status` 查进度、`action=result` 取结果、`action=cancel` 取消该项。取结果默认立即返回，可用 `wait_seconds` 最多等 30 秒，超时仍在运行，可以稍后再取。取消会经过 `cancelling`，待 `cancelled` 后再分配文件。结束本轮或结束当前子任务前收取所需结果，未完成的下级任务随调用方关闭而取消。任务名只能在本次调用方绑定内查询。
- 一次顶层调用及其后代合计默认最多 8 项。用 `/multi limit 16` 调整数值、`/multi limit off` 放开、`/multi limit default` 恢复默认。`list_agents` 的 `remaining_tasks_in_batch` 为当前剩余任务数，`null` 表示不限。已接收的任务完成后仍计数；收取结果不占用任务数。子任务不得原样转交祖先任务，截止时间不得推迟，只读不能转派写，写只能再分配自己声明的文件子集。任务关系由父任务 ID 记录。任务结束，私有端点关闭。每次新的顶层调用重新计数。
- 注册表只列出可选能力。每一级派工方都必须为每项任务明确填写 `access`，没有默认值。缺少权限、越权或指定助手不支持时，整批在启动前退回派工方，不换人、不降级。
- Claude Code、Kimi 和 DSH 的接单实现通过私有 MCP `write_file` 修改指定文件，可传 `old_text` 做唯一匹配替换。
- Kimi 和 DSH 接单时复用 `_McpOnlyCliRuntime`，原生文件、终端和子任务工具关闭。声明 `read_files` 后，MAC 用私有 Git 副本提供 `read_file`，按项目相对路径读取 UTF-8 文本，每页最多 16384 个字符。用返回的 `next_offset` 继续，直到它为空。不需要文件或命令的只读任务可以直接交接文本。
- 在 macOS 提供 `sandbox-exec` 且派工方在 `requires` 中声明 `shell` 时，MAC 为支持 shell 的写任务提供私有 MCP `verify_shell`。依赖该工具的适配器可通过 `verification_via_mcp` 为只读任务也创建隔离副本。非交互客户端仅在本次端点携带 `verify_shell` 标记时为该工具配置调用权限。Claude Code、Kimi 和 DSH 在主机支持隔离验证时才列出 `shell`。
- `verify_shell` 离线读取当前副本，包括刚写入的文件。命令只能写每次调用独立的 `$TMPDIR`，生成与检查临时输出要在同一次调用内完成。可用 `python3` 标准库，依赖、被忽略的文件和外部数据需事先核实。检查退出码、输出和截断标志。保留原生沙箱限制，不能把受阻的检查记为通过。

## 如何避免冲突

[Claude Code](https://code.claude.com/docs/en/agent-teams#avoid-file-conflicts) 用锁防止重复领取同一任务，并建议不同成员负责不同文件。[Codex](https://developers.openai.com/codex/app/worktrees/) 用 Git worktree 隔离并行工作。MAC 结合文件预约和临时副本，不修改用户分支和索引。

- 开工前按交付物分清责任。共享接口先确定，修改同一文件的工作合给一个人或串行，审阅可并行只读。数据库迁移、发布或操控同一界面等共享资源指定一个执行者，其他人只读核对。
- 经 MAC MCP 派写时声明 Git 工作区内的精确相对文件名。同一服务进程按真实工作区路径统一检查，含大小写、Unicode 等价名及祖先路径。批内或与在途任务冲突时整批拒绝，先调整分工再派。允许直接沿自己的任务链转授文件。完成、失败或取消后释放。
- 每个写任务在独立临时副本工作。Codex 写入沙箱排除共享的 `/tmp` 和 `$TMPDIR`，避免同级任务互相覆盖。副本包含当前 Git 工作文件及未忽略的新文件，跳过链接和受保护文件，不带 Git 元数据。只返回声明范围的文本补丁。越界改动、二进制和疑似密钥仍会阻止交付。声明文件总量和完整补丁各限 16 MiB，补丁大小包括删除行和 Git 差异头。
- 64 KiB 以内的差异直接返回 `patch`。更大的补丁整份检查后存入任务记录，工具回放缓存只保留引用。后台领取和同步批次均返回首段 `patch_chunk`，每段最多 16,384 个字符。同一派工方用 `action=result`、单个 `task_name` 和上次的 `next_patch_offset` 作为 `patch_offset` 顺序读取，直到 `next_patch_offset` 为 `null`。重复读取同一段不会重跑任务。只看摘要、跳段或重启后未重新取完整差异时无法应用。逐段审阅后按同一 `patch_id` 一次性应用整份补丁。
- 写任务再派工时，下一级从派工方的当前副本读取。下一级写任务另建副本，返回相对于上一级的补丁，由上一级核对和整合。
- 后台任务各自完成检查后释放预约，收取补丁时重新预约并核对最新文件。同步调用在整批返回前持有预约。MAC 对照每份补丁的 `patch_base`（声明文件的 SHA-256 和权限，原先不存在记为 `null`），在同一临时目录按顺序试合并。首次交付时若文件已变、路径不安全或试合并失败，MAC 撤下该项补丁，返回 `integration.status=conflict`、`success=false`、`error` 和可定位的 `conflicts`。卡片标出“成果未采纳”、任务名、原因和已知路径。保留其他结果，只协调受阻项。
- 接入写任务时检查非交互调用能否在授权副本内完成 `write_file` 和所需验证。Codex 仅在写入副本有该工具时预准其调用。正常退出但没有有效交付时，保留 `execution_success=true`，返回 `success=false` 及 `delivery` 原因（`write_blocked`、`no_changes`、`empty_only`）。不从自然语言推断成功或失败。
- 试合并通过返回 `needs_validation`。后台任务可用 `summary_only=true` 省略补丁和基线。调用方在当前轮领取并审阅完整差异后，传 `action=apply`、`task_name` 和 `patch_id`。MAC 重新预约文件、检查授权和基线，用 Git 将差异应用到派工方的工作目录，不暂存或提交。嵌套时只写上级隔离副本。重启后重新领取，不复用上轮授权。
- 保留手工合入方式。手工应用后或应用回执丢失时，继续修改前按原任务名再取一次 `action=result`。MAC 对照实际改动文件内容、权限及删除状态。全部匹配则返回 `application=applied`，不再返回补丁。该核对也适用于重启后的领取，仅确认文件匹配，不能证明操作者或测试结果。
- 已领取后遇到文件变化或无法安全核对时，MAC 保留阻止重复应用的 `conflict` 返回，并用 `application=unconfirmed` 标明待核对，曾确认应用后又变化则为 `applied_changed`。先核对现状，勿直接重放。合入后运行覆盖受影响接口的联合测试，无法运行时说明未验证的部分。MAC 不自动套用补丁或执行项目命令。
- 例如，数据端把 ID 从字符串改为整数，展示端同时删掉字符串转换。两边单测和 Git 试合并都能通过，联合测试才会发现类型错误。见 `tests/test_delegation_workspace.py` 的跨文件用例。
- 预约只覆盖本进程通过 MAC MCP 声明的文件写入。其他服务进程、用户直接编辑、原生子助手、旧 CLI 接口和外部资源不受这把锁保护。临时副本用于防止误覆盖，仍需客户端自己的权限隔离。
