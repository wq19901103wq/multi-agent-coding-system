# MAC 的执行、接手和卡片投递

2026 年 12 月 17 日对照 [Orca 8b183e5](https://github.com/stablyai/orca/tree/8b183e523934370d2f745e2c0aeb88df1c81cfda) 和 [Multica b9df6eb](https://github.com/multica-ai/multica/tree/b9df6ebbd45bb3f3a469806817809c198ebb51d2) 的源码。本次只读源码，未运行这两个产品。

建议保留 MAC 现在的飞书入口、SQLite 和原生会话。只采用能减少故障的做法，按现有接口独立实现。直接换底层需要重新迁移会话、审批和投递记录，两套服务同时接管同一项目还可能重复执行。

## 哪些做法值得采用

| 故障 | 上游处理方式 | MAC 的处理 |
|---|---|---|
| 接到消息却还没执行 | Orca 区分[已接收、排队、实际提交](https://github.com/stablyai/orca/blob/8b183e523934370d2f745e2c0aeb88df1c81cfda/src/main/runtime/orchestration/turn-delivery/send-agent-turn.ts#L154-L203) | 只有已绑定原生轮次才显示本轮助手。无主的启动记录保留原请求，允许立即切换。 |
| 接手后原助手又写入 | Orca 按[派工与轮次绑定失败结果](https://github.com/stablyai/orca/blob/8b183e523934370d2f745e2c0aeb88df1c81cfda/src/main/runtime/orchestration/workers/turn-stops/worker-turn-failure-settlement.ts#L113-L230)，Multica 的[恢复逻辑](https://github.com/multica-ai/multica/blob/b9df6ebbd45bb3f3a469806817809c198ebb51d2/server/internal/daemon/claim_recovery.go#L3-L24)核对进程持有的任务 | 由原飞书账号进程核对本地执行和数据库记录。旧进程退出后一次提交新助手与会话。失败终态不被定时扫描反复提交。 |
| 飞书收了卡，发送方没收到回执 | [Orca](https://github.com/stablyai/orca/blob/8b183e523934370d2f745e2c0aeb88df1c81cfda/src/main/lark/lark-reply-drainer.ts#L226-L250) 与 [Multica](https://github.com/multica-ai/multica/blob/b9df6ebbd45bb3f3a469806817809c198ebb51d2/server/internal/integrations/lark/http_client_media.go#L282-L290) 都向飞书传递固定的消息 UUID。Multica 还有独立的[终态回执存储](https://github.com/multica-ai/multica/blob/b9df6ebbd45bb3f3a469806817809c198ebb51d2/server/internal/daemon/terminal_report_queue.go#L713-L747) | 复用已有 outbox，同一投递重试时沿用 UUID。超出去重窗口或此前没有标识的未知结果不重发。过期进度不能覆盖结果。 |
| Kimi 恢复旧会话时读到上一轮的消息 | [Orca](https://github.com/stablyai/orca/blob/8b183e523934370d2f745e2c0aeb88df1c81cfda/src/main/kimi/kimi-acp-launch-spec.ts#L23-L32) 与 [Multica](https://github.com/multica-ai/multica/blob/b9df6ebbd45bb3f3a469806817809c198ebb51d2/server/pkg/agent/kimi.go#L121-L138) 都走 ACP。Multica 在发出当前请求前丢弃重放的输出。 | 本机 Kimi 1.17.0 的实际故障在读取历史时发生，换传输协议未必解决。先兼容旧数据。若后续试验 ACP，仅替换 Kimi 适配器，先验证追加消息、审批、停止与旧会话恢复。 |

## 哪些设计会增加成本

- Orca 更适合参考本机交互。它的[飞书状态卡](https://github.com/stablyai/orca/blob/8b183e523934370d2f745e2c0aeb88df1c81cfda/src/main/lark/lark-status-card-patch.ts#L1-L61)还要协调撤回、补发和更新的所有权。MAC 已有持久投递记录，引入第二套在线状态会增加同步问题。
- Multica 更适合以后需要团队任务分派和多机执行时整体评估。[自托管](https://github.com/multica-ai/multica/blob/b9df6ebbd45bb3f3a469806817809c198ebb51d2/SELF_HOSTING.md#L7-L16)需要 PostgreSQL 和本地 daemon，内部还有[执行名额的释放和再领取](https://github.com/multica-ai/multica/blob/b9df6ebbd45bb3f3a469806817809c198ebb51d2/server/internal/daemon/task_slot.go#L5-L47)。其 [Kimi 权限策略](https://github.com/multica-ai/multica/blob/b9df6ebbd45bb3f3a469806817809c198ebb51d2/server/pkg/agent/kimi.go#L65-L70)也需要重新对接 MAC 的原生审批卡。
- MAC 允许 Codex 在本地累计退避最多 2030 秒。首次短重试后有可用且已授权的接管目标时，提前结束等待。否则保留原会话剩余的恢复机会。明确并发拒绝直接结束本次尝试。保留同项目的主写入锁，防止两位助手同时修改一个项目。派工调用的参数条数和递归任务总数只做输入校验，超出立即拒绝，不占用资源等待。
- 仍可简化的地方是把 Root 和 Owner 对错误详情的提取归到同一个适配器，以及减少会话表和项目表中重复写入的运行状态。替换前需核实管理页、审批和重启流程的读取方。

## 许可

[Orca 使用 MIT 许可](https://github.com/stablyai/orca/blob/8b183e523934370d2f745e2c0aeb88df1c81cfda/LICENSE)，复用实质代码时应保留许可和版权声明。[Multica 在 Apache 2.0 之上增加了条件](https://github.com/multica-ai/multica/blob/b9df6ebbd45bb3f3a469806817809c198ebb51d2/LICENSE#L10-L89)，向第三方提供托管或商业嵌入涉及另行授权，纯后端使用也有署名要求，企业版目录另有许可。本次没有复制两个仓库的源码或引入其运行依赖。

## 已采用的两处做法

- **按尝试交回失败**。借鉴 Orca 在同一次写入中处理当前派工结果和失败通知的做法。MAC 核对执行记录和调用 ID，在同一事务中保存子任务结果和对应模型实例的额度状态。列出助手、启动、重试及中断恢复都以实际渠道和型号为准。已有成果仍可领取和采用。裸 429、空输出和任务本身出错都不足以判定额度耗尽。明确的拒绝由同实例成功或用户手动选择解除，不从报错推算恢复时间。
- **按轮次识别投递**。沿用 Orca 的稳定投递标识思路。渠道、Kimi 和视觉接管告警按项目、轮次和切换目标去重。Codex 接管保留已有交接 ID。通知先进入原有 outbox，飞书连接中断时由它恢复投递，执行方无需为重发卡片重做任务。

仍需等待的情况包括正在退出的旧写入进程、已送达汇报对应的 Owner 审阅、确实缺少授权的原生审批。代审遇到明确的额度拒绝时，在已开启接管的项目中交给可用的备用助手，审批范围不变。没有可用渠道时报告失败。对用户未授权的操作，不因等待时间长而自动放行。
