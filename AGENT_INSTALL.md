# 直播洞察分支体验版 · Windows x64 安装与 Agent 接入

1. 使用本分支的体验包，核对 SHA-256 后完整解压。[公开发布的 Beta 5](https://github.com/wgs2779294031/douyin-live-insight/releases/tag/v0.1.0-beta.5) 不含本次新增的诊断、短链和连接自检。需要 Edge、Visual C++ v14 x64 运行库和 .NET Framework 4.8 或兼容版本。
2. 装过旧版时先停用旧版登录自启，正常停止旧版并断开旧 MCP 连接。保留原有目录、同级管理文件和快捷方式。本版要求新目录，不能原地升级，不会自动迁移资料。
3. 从最外层打开「先读我-安装指南.html」，双击「安装直播监控.exe」。选择新的安装目录，例如 `D:\LiveMonitorTrial`。由本人在看板的专用浏览器登录抖音。建议设置飞书并测试送达。
4. 在指南中找到「把日常操作交给自己的智能体」，粘贴安装目录，选择权限和格式（通用 JSON、Codex TOML、VS Code 编辑器或逐项参数），复制配置。将服务条目合并到同一台电脑上受信任的 stdio MCP 客户端。保留其他服务并重新连接。

## 怎么知道接好了

先说“只查直播洞察的运行状态和工具，先不要启动”。`mcp-manage` 有 12 个管理和查询工具，`mcp` 仅有 4 个只读工具。命令为实际安装目录下的 `entry\CustomerLauncher.exe`，依次传入口名、`--target` 和同一安装目录。无需填写网址。

先在客户端实际调用 `application_status`，只读入口用 `materials_status`。在安装指南复制 PowerShell 自检命令，核对路径再执行。返回 `mcp_ready` 只代表本机入口可用。客户端要能调用并收到回执才算接好。自检不会自动开机采集。

可以说“启动直播洞察，把这个个人主页分享链接加入名单，先别监测”。可发主页长链接或包含一个 `https://v.douyin.com/…/` 的分享文案。短链仅向抖音请求一次跳转，不能确认唯一主页就改发长链接。新主播默认暂停，重复登记不改原设置。只有明确要求才启动监测和录音。平台验证、付费设置由本人处理。使用云端 Agent 前确认资料授权和外发范围。

排查时问“用 application_diagnose 查正在监测的主播、最近音频、转写积压和资料时间，先别改任何设置”。它不会自动修复或发出通知。

退出 Agent 后应用可能仍在运行。切换版本前先正常停止，确认收尾，再断开 MCP 客户端。请勿提交凭据、真实资料或完整配置。

[工具参数和操作示例](https://github.com/wgs2779294031/douyin-live-insight/blob/feature/agent-diagnostics-onboarding/docs/AGENT_MANAGEMENT.md) · [运行边界和异常提醒](https://github.com/wgs2779294031/douyin-live-insight/blob/main/docs/OPERATING_BOUNDARIES.md)
