# 直播洞察 Beta 6 · Windows x64 安装与 Agent 接入

[下载 Beta 6 并核对 SHA-256](https://github.com/wgs2779294031/douyin-live-insight/releases/tag/v0.1.0-beta.6) · [English quick start](#english-quick-start)

## 安装到新目录

1. 准备 Edge、Visual C++ v14 x64 运行库和 .NET Framework 4.8 或兼容版本。下载文件名以 `windows-x64.zip` 结尾的完整包，核对校验值后完整解压。
2. 如有旧版，先停用旧版登录自启、正常停止应用并断开旧 MCP 连接。保留旧目录、同级管理文件和快捷方式。切回旧版前也要先停用新版自启、正常停止并断开连接。
3. 从解压目录最外层打开「先读我-安装指南.html」，双击「安装直播监控.exe」，选择全新的独立目录，例如 `D:\LiveMonitorBeta6`。不支持原地升级或自动迁移。

## 接到自己的 Agent

在安装电脑上使用支持本机 stdio MCP 的可信客户端。打开指南的「把日常操作交给自己的智能体」，粘贴**安装后能看到 `entry` 和 `state` 的目录**。选择一种权限，再选通用 JSON、Codex TOML、VS Code 或逐项填写。点「复制配置」，合并服务条目，保留其他服务，保存并重新连接。只接受网址的客户端无法直接接入。

| 选择 | 工具 | 发给 Agent 的第一句话 |
| --- | --- | --- |
| 仅查询 `mcp` | 4 个，可查已有资料 | “请调用 `materials_status` 查看资料状态，先别启动应用。” |
| 管理和查询 `mcp-manage` | 12 个，另可诊断、启停应用、管理名册及更新索引 | “请调用 `application_status` 查运行状态，不启动、不改设置。” |

**核对客户端的工具记录。** 对应服务实际返回状态才算接通。应用已停止或还没有资料也可以。切回仅查询时同时停用旧管理连接。两个入口都能读取转写原文，使用云端 Agent 前先确认资料授权、外发范围和费用。

连不上时，在指南点「复制自检命令」，核对路径后在 Windows PowerShell 执行。`ok=true` 且 `code=mcp_ready` 表示本机入口完成了握手、核对工具和只读查询。自检不会启动采集，也无法确认客户端配置。请回到客户端按上表再查一次。

## 开始使用

接入和查已有资料时可以保持应用关闭。实际采集前，由本人在看板「设置 → 采集浏览器与平台登录」准备专用浏览器，完成登录和平台验证。飞书异常提醒可选，配置后请测试送达。仅处理有权访问和留存的内容。

- “启动直播洞察，把这条个人主页分享加入名单，先别监测。” 新主播默认暂停，已登记的保留原设置。启动应用可能恢复其他已启用的主播。
- “查今天谁开播过却没找到录音证据，翻完所有页，别改设置。” 管理入口用 `application_diagnose` 核对近期记录。缺少证据不能断定漏录，积压时长是所有房间的合计。
- “正常停止整套应用，确认停完。” 退出 Agent 不会自动停止应用。

个人主页长链接或完整 `sec_uid` 在本机解析。明确要求登记时，Beta 6 管理入口还可解析仅含一条 `https://v.douyin.com/…/` 的分享文案。程序向该主机请求一次跳转，不携带浏览器登录信息，不打开目标页面。无法确认唯一官方个人主页时改用长链接。[旧版 Beta 5](https://github.com/wgs2779294031/douyin-live-insight/releases/tag/v0.1.0-beta.5) 有 11 个管理与查询工具，使用长链接或完整标识，无诊断和连接自检。

## English quick start

1. Download the [Beta 6 Windows x64 ZIP](https://github.com/wgs2779294031/douyin-live-insight/releases/tag/v0.1.0-beta.6), verify SHA-256 and extract it fully. Prepare Edge, the Visual C++ v14 x64 runtime and .NET Framework 4.8 or compatible. Disable the old version’s auto-start, stop it normally and disconnect its MCP client. Keep its files. Run **安装直播监控.exe** in the extracted package and choose a fresh installation folder. There is no in-place upgrade or automatic migration.
2. Open **先读我-安装指南.html** and find **把日常操作交给自己的智能体**. Paste the installed folder containing `entry` and `state`. Choose **仅查询** for read-only access (4 tools) or **管理和查询** for management and queries (12 tools). Merge the generated entry into a trusted local stdio MCP client on the same PC and reconnect. Disable any old management connection when switching to read-only.
3. Ask “Call `materials_status` for read-only access or `application_status` for management. Leave the app stopped.” Check the actual tool response in the client. An empty index or stopped app is fine. The guide’s optional PowerShell `mcp-check` verifies the local server only.
4. Before collection, sign in and handle verification yourself in the dedicated browser. Both profiles can return raw transcripts. Check what your agent sends off-device. Use only authorized material. Profile URLs and full `sec_uid` values are parsed locally. Adding a single `v.douyin.com` profile share makes one HTTPS request to inspect its redirect. If it fails, provide the full profile URL.

[工具参数和操作示例 / Configuration and tools](https://github.com/wgs2779294031/douyin-live-insight/blob/v0.1.0-beta.6/docs/AGENT_MANAGEMENT.md) · [运行边界和异常提醒 / Operating boundaries](https://github.com/wgs2779294031/douyin-live-insight/blob/v0.1.0-beta.6/docs/OPERATING_BOUNDARIES.md)
