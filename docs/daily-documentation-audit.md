# 每日文档维护

用户级 `launchd` 任务 `com.mac-system.documentation-audit` 每天本机时间 09:15 运行。它根据 `.mac/documentation-audit/project.json` 中绑定的 `project_id`，只读访问本机 SQLite 里的对应项目。多个会话绑定同一个代码目录时，仍只使用指定项目的历史。

## 更新内容与依据

- 真人消息和确认卡选择用于更新持续有效的要求、当前决定和纠偏。短答带上所回复的事项，一次性选择保留在原事项范围内。后续真人纠正覆盖先前口径。
- 已送达的公开汇报用于补充交付复盘和待验收状态。记录已经做对或做错的事、实际验证过什么，以及仍缺什么证据。Owner 的自动续推记录无法替代真人选择，服务重载、卡片发送与真实界面验收各自记录。
- Codex 用项目记录摘录更新 `.mac/documentation-audit/project-notes.md`。文档只写入本机，来源编号可回到 SQLite 核对。`R215.1` 表示第 215 轮第 1 条消息，`R215-report` 表示同轮的汇报，`C` 开头的编号指确认卡选择事件。原生问题选项和项目规则引用各自的记录 ID。
- 首次运行从已有项目历史整理文档，以后沿用有效条目，对照真人消息和新增或变化的汇报更新。有效来源未变化时跳过模型调用。

公开 README、架构文档和运维说明仍由变更负责人随交付更新。独立检查公开仓库代码与文档时，可显式运行 `python3 scripts/run_daily_documentation_audit.py --repository-audit`，该模式使用源码证据并可提公开 PR。

## 运行与核对

默认任务只维护绑定项目的文档。显式运行 `python3 scripts/run_daily_documentation_audit.py --requirements-pool` 会整理该项目的需求池。出现新的待跟进事项时，脚本会将通知写入该项目的飞书发送队列。

用 `launchctl print gui/$(id -u)/com.mac-system.documentation-audit` 查看调度状态，用 `launchctl kickstart gui/$(id -u)/com.mac-system.documentation-audit` 手动触发一次。任务独立于 MAC 服务。

`.mac/documentation-audit/last_run.json` 记录最近一次状态。`document_updated` 表示文档已写入，`no_document_change` 表示重新整理后内容一致，`unchanged` 表示来源未变化，`failed` 表示本轮失败。来源校验未通过的条目会跳过，`rejected_entries` 按原因记录数量，下一次任务继续整理。

首次部署需要已登录的 `codex` CLI。先将 `{"project_id":"<目标 MAC 项目 ID>"}` 保存到本机的 `.mac/documentation-audit/project.json`，再运行 `python3 scripts/run_daily_documentation_audit.py --install-plist` 生成配置，用 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.mac-system.documentation-audit.plist` 加载。
