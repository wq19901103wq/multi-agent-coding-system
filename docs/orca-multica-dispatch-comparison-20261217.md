# Orca、Multica 与 MAC 的派工和故障恢复对比

2026 年 12 月 17 日，建议保留 MAC 现有宿主。第一步修正派工目录的样本归属，第二步让额度状态的保存不再等待进度卡网络请求。两项都能沿用 SQLite 和现有派工入口。

对照 [Orca 70585ea](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/README.md#L64-L94)、[Multica f22e2a0](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/README.md#L57-L80) 和本地 MAC `b67bc3f`。查阅两个上游的固定提交源码，并与[上次调研](orca-multica-20261217.md)使用的快照做文件对比。本次还只读查看了 MAC 派工目录、任务记录和发布记录。没有运行上游产品，没有同题性能或价格排名。

## MAC 当前最容易误导派工的两组数据

按北京时间 2026 年 12 月 17 日 14:46 已结束的任务统计，每个助手取最近 20 项。线上 `list_agents` 按助手给出一份历史指标，当前默认模型和其他可选模型共用这份数据。[统计实现](../src/mac_system/core/root_sessions.py#L700-L752)按 `provider` 分组，[派工入口](../src/mac_system/core/root_agent.py#L4053-L4070)将它放在模型列表旁边。

| 目录里的助手 | 当时返回的汇总 | 样本实际对应的型号 | 对选择的影响 |
| --- | --- | --- | --- |
| Claude Code | 完成 5/20，平均报告成本 1.6678 美元 | 20 项全是火山 DeepSeek Flash 1214。当前默认 OpenRouter GLM 5.3 Free 在子任务历史里没有样本 | 免费 GLM 的完成率应显示暂无数据。旧样本的美元估算不能算作 GLM 的价格或实际扣款 |
| Codex | 完成 19/20 | Luna 15 项，执行成功 14 项。Astra 5 项，执行成功 5 项 | Luna 有 1 项只交空文件，仍计作执行成功。全组任务状态为完成的有 18 项，其中 3 项仍待验证。无法从这里得出验收通过数 |

这两组都是运行历史，任务难度不同。样本不足时保留未知，不能据此认定哪一个模型更聪明。此前的沟通成本分析也有同样边界。能完整配对的 14 轮纯只读派工中，执行与沟通的输出 Token 约为 1.09 比 1。独立审阅有额外价值，不能把这些回报全当浪费，也不能据此设硬性派工门槛。

## 对照同一条任务的生命周期

| 环节 | Orca | Multica | MAC 取舍 |
| --- | --- | --- | --- |
| 谁负责推进 | [协调助手把任务交给工作会话](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/src/main/runtime/orchestration/coordinator/dispatch/coordinator-task-dispatch.ts#L18-L74)，可在独立工作树执行 | [团队围绕 issue 分派](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/README.md#L57-L79)，由机器上的 daemon 领取 | 保留项目主助手的原生会话。Owner 在完整汇报送达后审阅，避免第二个协调者同时推进 |
| 如何选择模型 | [按模型拆分用量](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/src/main/usage/rollups/usage-event-aggregation.ts#L117-L155)，无法辨认时保留未知 | [按任务、provider、模型写用量](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/server/pkg/db/queries/task_usage.sql#L1-L20)，缓存、美元和积分分列，同一条修正记录覆盖旧值 | MAC 额外区分云渠道。按实际调用记录统计，在默认型号变化后仍能解释旧任务 |
| 什么叫不可用 | [核对实际扣费账号](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/src/main/providers/accounts/automatic-switch-source-recording.ts#L52-L88)，写入前[复核触发事件是否仍有效](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/src/main/providers/accounts/automatic-switch-source-recording.ts#L118-L160) | [区分并发、额度、每分钟限速和上下文溢出](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/server/pkg/taskfailure/classify.go#L174-L210)。[用量快照](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/server/pkg/db/queries/runtime_rate_limit.sql#L1-L17)只接受更新的观测。没有看到领取逻辑直接用这张表剔除候选 | 保留 MAC 已有的[列出候选和执行前两次检查](../src/mac_system/core/root_agent.py#L3957-L3983)。明确的额度和并发拒绝才剔除对应实例，普通错误与单独的 429 分开记录 |
| 怎样发现卡住 | [针对特定失败轮次判断是否还在等额度恢复](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/src/main/runtime/orchestration/workers/turn-stops/chat-worker-usage-limit-stall-read.ts#L15-L54) | [记录环境就绪、进程启动、首次输出、首次工具、结束](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/server/internal/daemon/task_phase_timing.go#L12-L35)，仅作诊断 | MAC 主会话已有计时。子任务只需补首次输出、首次工具和最后有效进展，复用已有事件，避免再建定时轮询 |
| 怎样少打扰 | [普通状态可合并，提问、阻塞和成果立即通知](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/src/main/runtime/orchestration/mailbox/structured-mail/structured-mail-coalesce.ts#L5-L35) | [终态报告单独保存与补送](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/server/internal/daemon/terminal_report_queue.go#L716-L766)，投递和执行分离 | MAC 已有[批量收结果](../src/mac_system/core/root_agent.py#L4347-L4365)和[按需读补丁](../src/mac_system/core/root_agent.py#L1021-L1048)。普通进度只保留最新一条，关键结果不凑批、不等定时器 |
| 何时可以接手 | [按派工和当前轮次核对失败归属](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/src/main/runtime/orchestration/workers/turn-stops/worker-turn-failure-settlement.ts#L86-L130) | [用任务、运行实例、派发时间识别同一次领取](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/server/internal/service/task.go#L4524-L4544)。[部分后端单独跟踪旧进程退出](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/server/internal/daemon/process_cleanup_watch.go#L21-L43) | 保留现有调用 ID、旧进程退出确认、授权内一次交接和原会话续接。已结束的任务只补送结果 |

## 推荐改动和验收方式

### 1. 让派工目录里的数字能直接用于选模型

在现有 `AgentSession.result` 中同时保存实际云渠道和模型。展示按「执行助手 × 云渠道 × 实际模型」取样，比较价格时按「云渠道 × 模型」看，同一模型跨渠道保留不同记录。旧数据无法确定渠道时单列，不按今天的默认值回填。重试成本归入原任务，缺失的费用保持未知。目录默认只给当前选项的简短指标，详细情况按需查看。

验收时切换 Claude Code 默认渠道，旧火山样本不得算到 OpenRouter。一个返回正常但只留下空文件的写任务应显示执行完成、交付失败。没有验收记录时不能写成验收通过。不需要新增模型调用。

### 2. 先记清哪一次调用失败，再处理卡片

此前 43 项失败中 31 项涉及云端限制。旧版遗漏错误原因和派工过滤的问题已有修复。下述两处是源码里仍可见的风险，未证实它们造成了那 31 项失败。

- 子任务保存结果前会[等待进度刷新](../src/mac_system/core/root_agent.py#L5135-L5159)，刷新路径可能[等待飞书请求](../src/mac_system/core/notification_service.py#L190-L210)。建议只等本地写入完成，将任务结果和额度状态一起提交。飞书由原有 outbox 按顺序发送。不能简单删掉等待，否则旧进度可能覆盖结果，SQLite 写入也可能冲突。
- [可用性记录](../src/mac_system/core/provider_status.py#L32-L54)按写入时间覆盖。若先观察到成功、稍后观察到额度拒绝，但前一条晚写入，旧成功有机会覆盖新拒绝。借鉴 Multica 的先后顺序核对，使用实际观测顺序。只有新成功或用户明确选择才能重新启用。遇到凭据轮换时，只在归属明确时关联账户，沿用[本地账号比对](../scripts/check_worker_models.py#L46-L47)的原则，不记录原始凭据，不跨账号或跨渠道误封。

验收用例应包含飞书请求延迟、同一实例的旧成功晚到、用户明确切换后旧失败晚到，以及两个助手使用不同账号的情况。已启动的并行任务仍可能一起失败，不能承诺一次拒绝后在途失败数为零。

### 3. 用现有记录解释等待，缩短派工和回报

子任务记录少量时间点和具体失败类别。用户能看出是进程没有输出、正在跑工具、在等审阅，还是结果已经完成但飞书没有回执。向主助手交回结论、证据位置和阻塞原因，避免重复整段日志。读写任务仍按原要求看完整补丁和验证结果。对比改动前后每个成功交付的总用量、重试次数和耗时，单独看只读与写入任务。

## 相比上次调研值得留意的变化

- Orca 新快照加强了[远端额度失败去重](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/src/main/runtime/orchestration/workers/turn-stops/chat-request-error-read.ts#L159-L187)，在[飞书终态卡](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/src/main/lark/lark-status-card-patch.ts#L265-L311)带上工作步骤与耗时。MAC 可借鉴终态摘要，但仍遵守时间线中只有最新活动卡允许更新的规则。
- Multica 新增的 Pi/omp 进程清理检查有明确适用范围。可借鉴其退出证据和执行归属，MAC 不需要引入其最长 30 分钟的等待、[本地席位释放与再领取](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/server/internal/daemon/task_slot.go#L5-L41)或整套[自动重试规则](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/server/internal/service/task.go#L6166-L6204)。

## 是否替换底层

现阶段继续用 MAC 的飞书入口、SQLite、原生主会话和 Owner 审阅。需要多机执行、团队指派和共享看板时，再评估 Multica 的服务端和 daemon。其[自托管方案](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/SELF_HOSTING.md#L5-L16)引入 PostgreSQL、Go 服务和本地 daemon。要采用完整 Orca，则需重新衔接协调会话、工作树和消息投递，现有会话和审阅语义都要验证。

[Orca 的 MIT 许可](https://github.com/stablyai/orca/blob/70585eaff6e8d557c206e4a362befe1a23e09770/LICENSE)允许按条款复用代码，复制实质部分须保留版权与许可声明。[Multica 的附加许可条件](https://github.com/multica-ai/multica/blob/f22e2a09f1f340e227fbeda1d7bca742ffa877ec/LICENSE#L11-L89)覆盖对外托管、商业嵌入与纯后端署名，企业版目录另有许可。建议在 MAC 现有接口独立实现上述做法。本次没有复制上游代码或引入运行依赖。
