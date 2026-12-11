# MAC Agent 怎么协作

> 本文的两张图描述 `codex/rebuild-core` 开发版本。 [开发分支原文](https://github.com/wq19901103wq/multi-agent-coding-system/blob/fbe35b6b72f72dcd2d3c6eae675ee009980aa482/docs/agent-collaboration.md)

飞书消息直接进入项目的持久 Project Lead 对话。默认由 Codex 执行，Lead 按任务决定自己处理、委派一部分，或并行委派。下图描述调用关系，具体角色是否可用以服务已加载的配置为准。Git 和交付验收是按需试点角色。

## 执行 Agent 怎么接活

```mermaid
flowchart TD
    User["用户 / 飞书"] -->|"任务或运行中的补充消息"| Lead["Project Lead · 项目持久会话"]
    Lead -->|"经 MAC 发送进度和结果"| User
    Lead <-->|"按需委派 / 回传结果"| General["分析 · 审查 · 实现 · 通用排障"]
    Lead <-->|"授权范围和目标 / 提交与远端回执"| Git["Git Agent"]
    Lead <-->|"验收范围和入口 / 场景结论与证据"| Acceptance["交付验收 Agent"]
    Lead <-->|"显式选择后端 / 回传结果"| External["MAC 外部 CLI 桥接"]
```

- **分析、审查、实现、排障**。Lead 通过 Codex 原生 `spawn_agent` 委派独立任务。需要分析取舍可用 `analyst`，需要第二意见可用 `reviewer`，具体实现可用 `worker`，排障可交给通用 Agent。后续需要补充材料时可向同一子会话发消息。
- **Git**。Lead 只交接工作树、获准文件或精确提交、获准操作、目标分支和既有验证结论。Git Agent 可执行已获授权的提交、推送和合并，回传提交号、远端分支或 PR、合并结果和阻塞。
- **交付验收**。变更已能验证，或上线后仍欠真实使用证据时，Lead 可交接明确的验收场景、目标版本、入口、可用权限和上线操作 ID。验收 Agent 回传通过、失败、待验证的场景和证据。
- **上下文**。Git 和交付验收都用 `fork_turns="none"`，只接收明确交接的材料。Git diff、操作日志和详细验收过程留在各自的子会话，Lead 汇总交付结论。外部 CLI 在需要独立执行后端时由 Lead 显式选择。

例如，Lead 修好飞书卡片后，可以请审查 Agent 检查改动，再交给 Git Agent 推送获准的文件。部署后，Lead 可以沿用该次上线操作 ID，委派交付验收 Agent 走一遍实际用户路径。各次委派由 Lead 根据任务决定。

## Owner 什么时候介入

```mermaid
flowchart TD
    Lead["同一 Project Lead 会话"] -->|"提出原生问题或审批"| Question["MAC 先发原卡，用户可直接答"]
    Lead -->|"提交完整结果"| Report["MAC 确认结果卡已送达"]
    Question -->|"Owner 已启用"| Owner["MAC 启动独立 Project Owner 会话"]
    Report -->|"Owner 已启用，每轮审阅一次"| Owner
    Owner -->|"有充分依据在授权内代答"| Reply["MAC 回传原生请求"]
    Reply -->|"原 turn 继续"| Lead
    Owner -->|"已授权的事项需要推进"| Decision["MAC 公开续推决定"]
    Decision -->|"送回同一会话"| Lead
    Owner -->|"需要用户取舍"| Choice["MAC 发选择卡"]
    Choice -->|"用户选择执行"| Lead
    Owner -->|"本轮可以收尾"| Review["保存审阅意见"]
```

Owner 根据最新真人指令、带来源的项目原则和已公开的结果做判断。它通过公开决定影响 Lead 的工作方向，具体调用哪个子 Agent 由 Lead 决定。已授权的续推和待用户选择的新方向可以同时出现，用户选择「仅记录」时只保存选择。依据不足的原生问题或审批继续等用户填写原卡。

## 后台任务怎么接上

| 触发来源 | 做什么 | 和 Lead 怎么衔接 |
| --- | --- | --- |
| 每日需求调研 | 增量读取绑定项目的真人反馈、已送达结果和验收变化，产出需求报告。历史需求提炼沿用这些来源，目前仍是独立试点事项。 | Lead 按需取用报告，用户确认的新方向进入原项目会话。 |
| 每日文档巡检 | 读取绑定项目的公开历史，更新本机文档记录。 | 变更负责人随交付更新相关公开文档。 |
| 交付验收追踪 | 定时按上线操作 ID 核对维护、投递和真实使用证据。 | Lead 可取用待验收记录，按需委派验收 Agent，证据写回同一个操作。 |
| 上线维护与看门狗 | 一次性维护入口处理已授权的服务重载，`launchd` 看门狗持续检查服务健康并在故障时尝试恢复。 | 维护记录供 Lead 和验收 Agent 按需核对。 |

后台任务通过各自的调度运行，交接靠报告和运行记录。真实飞书界面验收需要实际操作证据，只有投递回执时仍保持待验收。

[技术实现](https://github.com/wq19901103wq/multi-agent-coding-system/blob/fbe35b6b72f72dcd2d3c6eae675ee009980aa482/docs/architecture.md) · [飞书交互与审批](https://github.com/wq19901103wq/multi-agent-coding-system/blob/fbe35b6b72f72dcd2d3c6eae675ee009980aa482/docs/interaction-spec.md) · [测试术语](https://github.com/wq19901103wq/multi-agent-coding-system/blob/fbe35b6b72f72dcd2d3c6eae675ee009980aa482/docs/testing-taxonomy.md)
