# 连接已登录的 Chrome

MAC 的 Codex 项目可以通过 Google 官方 [Chrome DevTools MCP](https://github.com/ChromeDevTools/chrome-devtools-mcp) 操作现有 Chrome，沿用其中的登录。无需 ChatGPT 浏览器扩展，也不依赖 ChatGPT 桌面客户端的授权服务。

## 启用

1. 安装 Node.js 20.19+ 或 22.12+、Chrome 144+。
2. 在日常使用的 Chrome 中打开 `chrome://inspect/#remote-debugging`，开启远程调试。
3. 在 MAC 的 `.env` 填写要启用的项目工作目录（JSON 数组，精确绝对路径）：

   ```sh
   CODEX_CHROME_WORKSPACES='["/absolute/path/to/project"]'
   # 服务环境无法找到 npx 时指定绝对路径；node 也须在服务 PATH 中。
   # CODEX_CHROME_NPX_BIN=/absolute/path/to/npx
   ```

4. 重启 MAC。项目首次调用浏览器工具时，在 Chrome 显示的连接请求中批准。

只向列出的项目 Root 提供 `mac_chrome` MCP 工具；默认关闭，子目录和其他项目不会自动获得配置，隔离的 Owner 不使用该配置。同一工作目录代表同一个授权范围。Chrome 的批准允许访问该 profile 的所有标签页，MCP 并不提供按网站隔离；启用前应理解这个范围。

服务使用 Codex 原生 MCP 配置和 `--autoConnect`，不启动另一个 Chrome、不复制登录资料，不开放额外调试端口。浏览器工具第一次运行需要下载固定版本 `chrome-devtools-mcp@1.13.0`；使用统计和 CrUX 外部查询默认关闭。

## 连接失败

- 飞书/MAC 项目使用 `mac_chrome`，不是桌面聊天的 `@Chrome` 入口；安装桌面扩展不代表 MAC 的 DevTools 连接已启用。
- 飞书出现 `Allow Computer Use to use "Google Chrome"?` 时，请求来自电脑操作插件。通过验证的本机插件明确提供会话授权时，可手动选「本会话允许」。当前原生会话内，插件可以继续操作该应用，包括读取、按键和粘贴。只想批准眼前这一步时选「允许本次」。是否再次询问由原生插件决定。此选择不改变其他项目的审批设置，也不代替 Chrome 自身的连接确认。
- Codex 的 MCP 工具审批通过原生 `mcpServer/elicitation/request` 投影到飞书，先展示原问题和脱敏参数。项目的 `native_once` 或 `computer_use_once` 仅对符合条件的低风险电脑操作自动选择「允许本次」。高风险操作等用户选择。命令清单不覆盖 MCP。表单和链接请求仅可手动拒绝或取消，MAC 不采集数据或打开链接。
- 若立即出现 `user rejected MCP tool call`，应先核对事件中的 MCP 审批是否已成功投影，不能直接归因于真人拒绝或要求重装扩展。
- 提示开启远程调试：检查上述 Chrome 内置页面；无需重复安装扩展。
- 文件存在但报 `EPERM` / `permission denied`：检查 macOS「隐私与安全性 → 文件与文件夹」中实际 MCP 宿主对 Google Chrome 应用数据的访问权限。桌面聊天和 LaunchDaemon 后台宿主的权限不共享；不要把此错误当成调试开关未开启，也不要修改 TCC 数据库或复制浏览器资料绕过权限。
- 请求待批准：到 Chrome 窗口处理它自己的连接提示；MAC 不替你批准。
- 找不到 npx/node 或下载失败：检查服务账号的 PATH 和网络；普通命令行可运行不代表服务环境可运行。
- 工具未出现：确认项目目录与配置完全匹配并重启 MAC；已有持久项目会话仍沿用原 thread。

清空数组并重启 MAC可停止为项目提供此连接；Chrome 的远程调试开关可独立关闭。
