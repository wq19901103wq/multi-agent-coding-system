# MAC 变更后交付验收

本机用户级任务 `com.mac-system.delivery-acceptance` 于 2026-12-05 加载，每 5 分钟检查一次已部署的变更。Codex、DSH、Claude Code 和 Kimi 共用本机登记命令。一次性维护脚本在重启并核对 thread 和运行版本后也写入同一张 SQLite 表 `deployment_acceptance`。每条交接按项目 ID 和部署操作 ID 定位，包含预期版本、进程身份、部署证据和必验场景。验收任务发现有交接的项目后独立接手，只需读取这份记录。运行检查、界面观察和验收结论都存回 SQLite。

验收有了数据库记录即可开始。恢复通知的送达和 Owner 审阅进度显示在报告中，验收结论由本机检查和本次必验界面证据决定。定时任务先检查服务和运行版本，每次从 SQLite 领取一笔 T4 已通过、T5 仍待补证的交付，调用隔离的交付验收 Agent。

Agent 只收到项目 ID、部署操作 ID、领取编号和结构化检查状态，在独立的临时会话中为每个待验场景给出补证动作。领取和回执写回同一条 SQLite 记录的 `result.agent`。`running` 表示已领取，`reported` 表示已收到回执，`failed` 表示执行失败，`stale` 表示回执时服务进程或版本校验未通过。失败最多重试一次，未完成的领取十分钟后过期，已回执的操作在后续轮询中只刷新报告。报告中的版本来自本机结构化证据。

自动接单的环境没有飞书界面访问权限。真实界面的检查由具备权限的交付验收 Agent 或测试执行者操作并录入证据，自动回执只记录补证动作或阻塞。

## 何时调用交付验收 Agent

- 用户可见的改动达到可验证状态时，Lead 可请它从本次改动的正常入口执行定向场景，例如检查上传后文件能否被 Agent 读取、用户选择提交后会话能否继续。
- 上线后仍缺真实使用证据时，Lead 可请它读取现有报告的待验收项，核对本次部署版本，使用已授权的入口补验。MAC 验收沿用本次部署的操作 ID。界面操作受阻时记录 `blocked`，留待补验。

真实界面检查按授权和任务需要交给独立执行者，交接提供项目 ID、操作 ID 和获准使用的入口。Codex Lead 如需临时委派，可用原生 `spawn_agent` 启动 `delivery_acceptance`，以 `fork_turns="none"` 提供最小交接。上线前也可按需查验指定工作树或产物，并回传场景结果、证据引用和具体阻塞。SQLite 自动接单适用于已部署的 MAC 服务。

## 查验和记录

- **T4** 核对 18080 监听 PID、进程创建时间、`/health`、`/admin/projects` 和飞书 WebSocket。采样前后须为同一进程。验收将 `/health.runtime_version` 与部署交接中的预期指纹独立比较。服务在加载时计算 Python 包内源码路径及文件内容的 SHA-256，进程运行期间固定返回该值。指纹范围为 `mac_system` 包内的 `.py` 文件，包括工作树中未提交的源码改动。依赖、运行配置和仓库外脚本各有单独的核对范围。
- **送达和审阅** 分别记录恢复通知的 outbox 状态、实际飞书消息 ID，以及现有 Owner 审阅的状态和结果。
- **T5** 对每项适用场景记录真实界面、操作和结果。必验项默认为结果卡和原会话续接。协作界面变更可加动态进度卡和手机看板。飞书消息回执只用于送达检查。

`.mac/delivery-acceptance/last_run.json` 按项目列出正在跟踪的操作。报告位于 `.mac/delivery-acceptance/projects/<项目 ID>/operations/<操作 ID>/report.json`。历史绑定项目继续使用 `.mac/delivery-acceptance/operations/<操作 ID>/report.json`，供现有需求调研读取。报告从 SQLite 结果和独立的送达、审阅记录生成。

`pending_runtime` 表示已登记、等待首次运行检查。`runtime_unverified` 表示本机检查未通过。`t4.runtime_version_check` 会指出版本相符、缺预期值、服务未返回版本或版本不符。未完成的交付会重新核对当前进程，历史通过的 T4 保留在 `last_passed_t4`。`pending_real_ui` 表示本机检查已通过、仍需界面证据，`ui_failed` 表示实际观察到界面失败。T4 和全部必验 T5 通过后，记录 `passed`。已完成的报告保留原验收记录，旧记录的版本检查标为 `expected_missing`。

先查看本次操作的 T4，再在界面执行并记录证据。状态可用 `passed`、`failed` 或 `blocked`。录入 `passed` 或 `failed` 时，当前进程身份和版本必须同时与本次部署一致。遇到换版、旧记录缺版本或权限阻塞时可记录 `blocked`。

```bash
.venv/bin/python scripts/run_mac_delivery_acceptance.py status --project <项目ID> <操作ID>
.venv/bin/python scripts/run_mac_delivery_acceptance.py observe \
  --project <项目ID> <操作ID> result_card passed --evidence '<界面、操作、结果和对应卡片>'
```

已有的 `.mac/maintenance_launch/` 和 `.mac/long_conversation_maintenance/` 文件记录沿用原有发现方式。新版一次性维护脚本可通过 `--acceptance-ui` 指定必验场景，默认检查结果卡和原会话续接。其他部署方式可由 Project Lead 在启用后通过以下命令登记。命令在 MAC 宿主的仓库中执行，部署证据存放在该仓库内。登记使用部署时保存的预期源码指纹和当次启动的 PID 与创建时间。登记入库后立即返回，定时任务完成首次运行核对。

```bash
.venv/bin/python scripts/run_mac_delivery_acceptance.py register \
  --project <项目ID> <操作ID> --deployment-evidence <仓库内实际启用记录> \
  --server-pid <监听进程> --server-started-at <Unix秒> --runtime-version <sha256:指纹> \
  --ui result_card collaboration_progress mobile_dashboard
```

启用任务时，用 `scripts/prepare_mac_followup_jobs.py <项目 ID>` 在两个私有状态目录生成调研和验收的 plist。将文件放入当前用户的 `~/Library/LaunchAgents/`，以 `launchctl bootstrap "gui/$(id -u)" <plist 路径>` 加载。使用 `launchctl print "gui/$(id -u)/com.mac-system.delivery-acceptance"` 查看验收任务。两项任务跟随本机登录会话。准备时所填的项目 ID 用于调研和旧验收文件，同时作为验收命令省略 `--project` 时的默认值。

## 首份验收

北京时间 2026-12-04 21:25，飞书协作变更完成服务重启，PID 从 `303` 切换到 `96661`。12-05 首次验收确认 T4 通过、7 路飞书 WebSocket 连通，恢复通知已有飞书送达回执。原会话续接、真实结果卡、协作进度卡和手机看板仍待 T5。桌面飞书界面访问未获授权，当前也没有可操作的手机界面。该次恢复的 Owner 审阅记录已被后续记录取代，完成情况待确认。

12-07 18:02，定时任务按版本核对规则将该次未结案报告标为 `runtime_unverified`、`expected_missing`，保留了原 T4 通过记录。该次部署没有同期采集预期版本，后续验收需使用同时记录了预期版本和进程身份的新部署操作。

本机证据见 `.mac/maintenance_launch/feishu-collaboration-20261204/keepalive_retry.json` 和 `.mac/delivery-acceptance/operations/feishu-collaboration-20261204/report.json`。

## 首笔自动接单

北京时间 2026-12-08 10:43:38，定时任务自动领取 `mac-safe-batch-20261207-owner-recovery`。10:43:52，独立模型回执写入 SQLite，状态为 `reported`，尝试次数为 1。T4 通过且版本匹配。真实结果卡和原会话续接两项 T5 均因界面访问权限而处于 `blocked`，整体状态为 `pending_real_ui`。见 [本次验收报告](../.mac/delivery-acceptance/operations/mac-safe-batch-20261207-owner-recovery/report.json)。
