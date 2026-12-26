# MAC 云渠道 × 模型性价比清单

2026-12-17 · Claude Code 免费优先版 · 型号、折扣和可用性会变化。

## 推荐顺序

按**云渠道 × 实际模型**比较同类任务。先看能否一次做对、能否按时完成，再看每次验收通过消耗的费用或套餐额度，计入失败和返工。Agent 只用于核对能否执行。美元、订阅积分、AFP 系数和会员权益分别列示，没有统一兑换依据。下表是选用建议，尚无同题质量排名。

| 用途 | 云渠道 | 模型 | 成本与选择依据 |
| --- | --- | --- | --- |
| 免费优先，整理公开资料、脱敏日志归类、生成测试草稿 | OpenRouter | `z-ai/glm-5.3:free` | 工具调用实测 $0，已通过空目录 Claude SDK 测试 |
| 免费优先，截图信息提取 | OpenRouter | `nvidia/nemotron-3.5-super-vl:free` | 文本工具调用实测 $0，目录支持图片，图片质量待验证 |
| 常规编码、目标明确的修改 | OpenAI 订阅 | `gpt-6-luna` | 示例 0.1725 积分，适合容易验收的任务 |
| 常规编码、批处理 | 火山方舟 | `deepseek-v4-1-flash-1214-261214` | 个人版限时 0.75 AFP 系数，取决于套餐余量 |
| 常规编码、按量计费 | DeepSeek 官方 | `deepseek-v4-flash` | 示例低峰 $0.00777，高峰 $0.01554，需独立凭据 |
| 主助手可选 | Kimi 会员 | CLI 默认模型、`k3.2-flash`（1M 上下文） | Flash 仅手选，暂停接收 MAC 子任务 |
| 需要电脑操作的视觉任务 | OpenAI 订阅 | `gpt-6.1-terra` | 示例 1.6125 积分，需要实际操作权限 |
| 跨模块调试、复杂实现和审阅 | OpenAI 订阅 | `gpt-6.2-sol` | 示例 3.225 积分 |
| 高难度竞态、架构取舍 | OpenAI 订阅 | `gpt-6.3-astra` | 示例 12.9 积分，按需使用 |

免费优先适用于已允许发往该渠道、容易验收且能容忍限流的任务。能用本地规则完成的审批和计数无需模型。用户明确指定的助手、渠道和型号优先。由派工助手判断任务难度，不额外调用模型分级。限流或网络错误不代表需要更强模型。

## 线上执行入口

当前主助手选项看 `/model`，可派工的 Agent 看 `list_agents`。Claude Code 主助手仍需手动选择 OpenRouter。派工开启 `prefer_openrouter_free` 并设置 `OPENROUTER_KEY_FILE` 后，默认用 GLM 5.3 Free。免费入口不参加自动接管。原有主助手、Owner 和明确指定的型号保持不变。下表列出各 Agent 的派工配置，实际可用性受渠道凭据和额度影响。

| 助手 | 日常默认 | 其他已配选项 | 使用边界 |
| --- | --- | --- | --- |
| Codex | `gpt-6-luna` | `gpt-6.2-sol`、`gpt-6.3-astra` | 选择只影响该次派工 |
| Claude Code | `z-ai/glm-5.3:free` | `nvidia/nemotron-3.5-super-vl:free`、`openrouter/free`、`deepseek-v4-1-flash-1214-261214` | 前两项经 OpenRouter。火山方舟的 1214 需要显式选择。按实际渠道和型号独立记录限制 |
| DSH | `deepseek-v4-1-flash-1214-261214` | 无 | 与 Claude Code 共用火山渠道时，渠道额度耗尽会同时受影响 |
| Pi | `deepseek-v4-flash` | 无 | 独立外部 CLI，沿用 Pi 支持的本地型号，未接入主动派工 |

主助手、Owner 和派工模型分开配置。Codex 主助手未指定模型时默认 `gpt-6.2-sol`，已指定的项目保留原选择。Codex Owner 使用 `gpt-6.2-sol`。已授权的本地按次审批不需要模型。Kimi 主助手用 `/model k3.2-flash` 选择 K3.2 Flash，用 `/model default` 恢复客户端默认配置。Claude Code 和 DSH 主助手可选 `volcengine-flash`、`volcengine-pro`、`deepseek-flash`、`deepseek-pro`，需要对应渠道独立可用的凭据。主助手的 Flash 选项与火山派工固定的 1214 型号分开。

### 如何判断可用性

| 拒绝原因 | 影响范围 | 恢复依据 |
|---|---|---|
| Codex 原生订阅返回 `usageLimitExceeded` 或明确的通用用量上限 | 当前登录的共享额度，覆盖主助手、Owner 和派工 | 拒绝之后，同一额度组内任一模型真实调用成功 |
| 明确指定型号的配额上限，例如火山 `SetLimitExceeded` | 该渠道的该模型 | 该模型恢复成功 |
| Kimi Code 会员用量耗尽、并发风控 | 当前 Kimi 账户，分别标注用量和风控 | 账户再次调用成功，风控可能需要向服务商申诉 |
| DeepSeek 等返回余额不足，或火山套餐周期用量耗尽 | 当前助手的对应计费渠道 | 该渠道上的成功请求 |
| 单独的 429、超时、服务繁忙、请求格式错误、上下文过长、普通认证或权限错误 | 当前请求 | 保留原始错误，不据此封锁额度 |

手动重选只允许所选路线重试。成功回执按发生时间生效，旧回执不能覆盖较新的拒绝。恢复可用不会让已接管的项目自动切回，也不会重跑已结束的审阅。

当前 MAC 原生 Codex 登录使用一个 `codex` 额度组。其他计费渠道单独判断。官方协议允许按 `limitId` 返回多个额度组，接入独立额度组时需要单独标识。

参考 [Codex 额度协议](https://developers.openai.com/codex/app-server/)、[Kimi Code 错误参考](https://www.kimi.com/code/docs/kimi-code/error-reference.html)、[DeepSeek 错误码](https://api-docs.deepseek.com/zh-cn/quick_start/error_codes/)、[火山方舟错误码](https://docs.volcengine.com/docs/ark/error-codes)、[火山 Coding Plan](https://docs.volcengine.com/docs/ark/coding-plan-personal-faq)、[OpenRouter 额度说明](https://openrouter.ai/docs/api_reference/limits)。

## 价格和能力

### OpenAI 订阅积分

标准速度每百万 token 所需积分。示例按 10 万输入（含 9 万缓存命中）和 1 万输出计算，即 1 万未缓存输入、9 万缓存输入、1 万输出。相同的 token 数便于比较单价，实际任务的推理长度、返工和缓存量会不同。

| 原生模型 | 未缓存输入 | 缓存输入 | 输出 | 示例积分 | 推荐用途 |
| --- | ---: | ---: | ---: | ---: | --- |
| `gpt-6-luna` | 2.5 | 0.25 | 12.5 | 0.1725 | 目标具体、容易验收的任务 |
| `gpt-6.1-terra` | 25 | 1.25 | 125 | 1.6125 | 视觉和电脑操作，当前仅在主助手目录 |
| `gpt-6.2-sol` | 50 | 2.5 | 250 | 3.225 | 综合编码和判断 |
| `gpt-6.3-astra` | 200 | 10 | 1,000 | 12.9 | 最高难度推理和编码 |

主助手原生目录还列出 `gpt-5.6-luna`、`gpt-6-sol`、`gpt-6.1-sol`、`gpt-6-astra`、`gpt-6.2-astra`。保留给需要复现旧模型行为的项目。GPT-6.1 Sol 和 GPT-6.2 Sol 积分单价相同，GPT-6.2 Astra 和 GPT-6.3 Astra 也相同。

### DeepSeek、火山方舟与 Kimi

- **DeepSeek 官方 API** 按每百万 token 美元计费。依次为未缓存输入、缓存输入、输出。Flash 低峰为 0.15、0.003、0.60，高峰为 0.30、0.006、1.20。Pro 低峰为 0.66、0.022、1.98，高峰为 1.32、0.044、3.96。北京时间工作日 09:00–12:00、14:00–18:00 为高峰，周末和中国法定节假日按低峰计费。官方接口仍接受 `deepseek-v4-flash`，实际由 Flash 1214 提供服务。
- **火山方舟** 个人版公开 AFP 表中，V4 Flash 的抵扣系数是 0.5，V4.1 Flash 1214 限时 0.75，V4.1 Flash Economy 限时 1，V4 Pro 为 5.5。按相同用量，1214 在本次折扣期比 Economy 少消耗 25%。保留 1214；折扣结束或套餐不同需重新核价。独立目录 ID 和 Coding 接口接受的别名可能不同。
- **Kimi Code** 按会员权益使用。标准版与 Pro 缺少可直接核算的固定单价比。K3.1 Pro Highspeed 额度消耗约为普通 Pro 的两倍，常规任务不优先。K3 与 K3-256K 已标注 2026-12-18 退役，不列入新派工选项。

### OpenRouter

2026-12-17 12:08（北京时间）查询账户 `/api/v1/key`，免费请求当日已用 4 次，上限 1,000 次，剩余 996 次。一次任务可能需要多次请求，单个模型也可能提前限流。该数字不代表账户余额。

在 `/agent claude` 下用 `/model` 手动选择。请求会发给 OpenRouter 和所选服务商。免费模型可能限流，不自动转付费。下表是本次工具调用返回费用为 0 的三个入口。

| MAC 选项 | OpenRouter 原生 ID | 选择依据 |
| --- | --- | --- |
| `openrouter-glm-5.3` | `z-ai/glm-5.3:free` | 文本、代码和工具调用，还通过了空目录 Claude SDK 测试 |
| `openrouter-nemotron` | `nvidia/nemotron-3.5-super-vl:free` | 目录支持图片、视频和文本，已测文本工具调用 |
| `openrouter-free` | `openrouter/free` | 自动路由，本次命中上述 Nemotron。统计能力时按实际模型归类，要求固定型号时不用 |

2026-12-20 新增按量付费的 DeepSeek 快捷选项（官方欠费且火山周额度受限期间，由用户明确要求作为备选）：
`openrouter-deepseek-v4.1-flash`（`deepseek/deepseek-v4.1-flash`，输入 $0.05/M、输出 $0.48/M），
不提供 Pro 选项。已实测 Messages 文本和工具调用；仅主助手手动选择，不进入默认派工或自动接管。

账户目录共 14 个入口，含 11 个具体 ID、两个别名和一个自动路由。以下 11 个入口只在目录中，不出现在 MAC 快捷选项里。

| 系列 | 其他免费入口 |
| --- | --- |
| Google | `google/gemma-4-26b-a4b-it:free`、`google/gemma-4-31b-it:free`（后者实测返回 429） |
| NVIDIA | `nvidia/nemotron-3.5-lightning:free`、`nvidia/nemotron-3-ultra-550b-a55b:free`、`nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` |
| Recursive | `recursive/flint-v1.1:free`、`~recursive/flint-latest:free` |
| Z.ai | `~z-ai/glm-latest:free` |
| Liquid | `liquid/lfm-3-1.7b:free` |
| ScaleDown | `scaledown/toolcall:free`、`scaledown/toolcall-fast:free` |

## 资料来源

[OpenAI 模型定位](https://developers.openai.com/api/docs/models) · [Codex 标准积分](https://learn.chatgpt.com/docs/pricing#token-rates) · [DeepSeek 价格](https://api-docs.deepseek.com/quick_start/pricing/) · [火山方舟 AFP 抵扣规则](https://docs.volcengine.com/docs/ark/agent-plan-personal-afp-credits-billing-rules?lang=zh) · [Kimi 型号](https://www.kimi.com/code/docs/) · [Kimi 会员额度](https://www.kimi.com/code/docs/kimi-code/membership.html) · [OpenRouter 限流规则](https://openrouter.ai/docs/api_reference/limits) · [MAC 派工配置](../agent_config.json)
