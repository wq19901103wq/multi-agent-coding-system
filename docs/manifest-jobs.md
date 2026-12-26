# 发布文件批量校验试点

在 macOS 上，MAC 可把一项新提交的离线校验交给同一用户的 launchd。API 重启期间，原进程继续按清单读取文件，恢复后 MAC 从同一个 SQLite 数据库接回进度，自动把终态写入项目事件。普通命令、已有进程、Agent 会话与飞书交互保持原行为。

## 适用范围

- 默认关闭。只在试点实例设置 `MAC_MANIFEST_PILOT_PROJECT` 为一个准确的项目 ID。需要本机文件型 SQLite 3.35+、同一用户可访问的 launchd user 域和控制 API 令牌。保持服务的 Python 解释器和版本目录可用直至任务结束。
- 项目目录中的 `PUBLIC_MANIFEST.json` 使用 `scripts/prepare_source_release.py` 生成的清单格式。清单最多 4 MiB，包含 1 至 20000 个文件。每项填写项目相对路径和小写 SHA-256。校验期间保持目录不变。校验只比较清单列出的文件，不验证清单来源。
- 仅读取普通文件。拒绝隐藏路径、绝对路径、上级目录、符号链接、硬链接和重复条目。每秒最多读取约 64 MiB。项目事件只保存状态和计数，不记录原始文件、路径或摘要。
- 只保证 MAC 服务重启期间的进程独立性。物理机重启、用户域退出、文件或进程丢失均可能造成中断。连续 120 秒未收到心跳时，MAC 记为 `lost`，不自动重跑。项目取消或重新绑定后，执行进程在下一次检查时停止。

## 控制接口

复用 `X-Control-API-Token` 或 Bearer 鉴权。以 `/projects/{project_id}/manifest-jobs` 为基地址。

| 操作 | 请求 | 结果 |
| --- | --- | --- |
| 提交 | `POST`，正文 `{"request_id":"release-001"}` | 同项目同一请求返回原任务。每次新校验使用新请求 ID，同时只允许一项运行。 |
| 查询 | `GET /{id}` | 查看进程 PID、启动和心跳时间、已检查数、总数、不匹配数与终态。 |
| 停止 | `DELETE /{id}` | `cancelling` 表示已要求停止，等到 `cancelled` 才确认停止。 |

没有任意命令、路径或环境变量参数。启动请求若在登记后中断，先以同一请求 ID 取回记录。若无法确认启动，等待 `failed` 或 `lost`，排查后再决定是否发起新任务。结果由 MAC 在后台自动收取，按任务 ID 在 `event_logs.meta.manifest_job` 留下一条终态记录。收尾时只卸载该任务的一次性 launchd 标签。试点不向外发消息。

卸载失败时，MAC 保留已收取的结果，60 秒后只重试清理。关闭前先停止或等当前校验完成，确认 `manifest_jobs` 中该项目的任务均为 `collected=1 AND cleanup_after IS NULL`，再清空试点配置并重启试点实例。保留历史表。需要复现时使用隔离数据库和本地回环端口运行 `MAC_TEST_MANIFEST_LAUNCHD=1 PYTHONPATH=src python -m pytest -qs tests/test_manifest_launchd.py`。该用例只重启自己创建的服务，需允许在本机用户域启动临时任务。
