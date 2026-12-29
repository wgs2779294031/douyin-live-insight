# 直播洞察 · Douyin Live Insight

**让你的 AI Agent 帮你盯抖音直播，开播时录音转写，下播后带着弹幕和时间点做复盘。**

适合要回看自有或获授权直播的主播、运营和小团队。你把个人主页发给 Agent，直播洞察在 Windows 上负责监测、录音、本地转写和资料查询。你自己的 Agent 负责理解要求、调用工具、整理答案。也可以直接使用本地看板。

**[下载 Beta 5 · Windows x64 完整包](https://github.com/wgs2779294031/douyin-live-insight/releases/download/v0.1.0-beta.5/douyin-live-insight-v0.1.0-beta.5-windows-x64.zip)** · [版本说明与校验值](https://github.com/wgs2779294031/douyin-live-insight/releases/tag/v0.1.0-beta.5) · [接入 Agent 与工具参数](docs/AGENT_MANAGEMENT.md) · [平台验证与飞书提醒](docs/OPERATING_BOUNDARIES.md) · [反馈使用体验](https://github.com/wgs2779294031/douyin-live-insight/issues/new?template=trial_feedback.yml)

> **本分支正在试用新功能。** 分支体验包有 12 个管理与查询工具、连接自检和个人主页短链支持。上方链接仍是公开的 Beta 5，含 11 个工具，登记需要主页长链接或完整标识。[Beta 4](https://github.com/wgs2779294031/douyin-live-insight/releases/tag/v0.1.0-beta.4) 及更早版本只有查询入口。旧配置不会自动获得管理权限。

**English** · A local MCP server for Douyin live streams on Windows. Let your agent manage streamers, start and stop monitoring, transcribe audio locally, and review chat alongside transcripts. [Setup and tools](docs/AGENT_MANAGEMENT.md)

## 接好以后，你可以这样说

| 你的话 | Agent 可以做什么 |
| --- | --- |
| “启动直播洞察，把这个主页加进名单，叫周三课堂，先别监测。” | 按个人主页去重，新主播默认暂停，已有主播保留原设置。 |
| “监测周三课堂，开播就录音转写，告诉我有没有收到音频。” | 开启监测和录音，区分等待开播、进程运行和已收到音频。 |
| “今天谁开播过却没看到录音？转写有积压吗？只检查，别改设置。” | 体验版的 `application_diagnose` 分页核对今天的开播、录音分片、转写证据和当前状态，并提示全局积压和资料更新时间。未找到证据不能直接判定漏录。 |
| “只停这位的录音，继续看弹幕。” | 保留监测并复核录音状态，已结束的分片仍可转写。 |
| “更新资料，列出今天观众反复问的三个问题、对应回答和时间点。” | 更新本地索引，按主播和北京时间查弹幕、转写。让 Agent 标出没有证据的部分。 |
| “正常停止整套应用，确认停完。” | 核对本次运行编号，发起正常停止并检查收尾状态。 |

**怎么发主播给 Agent？** 在抖音打开个人主页，复制分享链接。体验版可以接受包含单个 `https://v.douyin.com/…/` 的分享文案。明确要求登记时会向该域名请求一次跳转，只有指向唯一官方个人主页才会登记。遇到验证、多次跳转或视频链接，请改用 `https://www.douyin.com/user/…` 个人主页长链接。看板手动登记、Beta 5 都用长链接。

## 三步接入 Agent

### 1. 安装并登录一次

使用 Windows x64，准备 Edge、Visual C++ v14 x64 运行库、.NET Framework 4.8 或兼容版本。下载文件名以 `windows-x64.zip` 结尾的完整包，解压后先看「先读我-安装指南.html」，再双击「安装直播监控.exe」。在本地看板的「设置」中准备专用浏览器，由本人扫码登录抖音。

**装过旧版时**，先停用旧版登录自启、正常停止应用并断开旧 MCP 连接。在安装窗口选择全新的独立目录，例如 `D:\LiveMonitorBeta5`。本版不支持覆盖升级或自动迁移。请保留旧目录、同级管理文件和快捷方式。切回前先停用新版自启、停止新版并断开连接。

### 2. 选权限，复制配置

体验版指南可直接生成 **Codex TOML、VS Code 编辑器配置、通用 JSON 或逐项参数**。使用 Beta 5 时，Codex 请看 [TOML 示例](docs/AGENT_MANAGEMENT.md#codex)。也可以[逐项填写命令和参数](docs/AGENT_MANAGEMENT.md#如果客户端要逐项填写)。

在指南中找到「把日常操作交给自己的智能体」，粘贴**安装目录**（里面有 `entry` 和 `state`），选择权限和客户端格式，点「复制配置」。把服务条目合并到同一台 Windows 电脑上支持 **stdio MCP** 的客户端，保留其他服务并重新连接。

| 权限 | 入口 | 能做什么 |
| --- | --- | --- |
| 管理和查询 | `mcp-manage` · 体验版 12 个，Beta 5 有 11 个 | 包括全部查询，以及应用启停、主播名册、监测和录音模式、资料更新 |
| 仅查询 | `mcp` · 4 个工具 | 查看应用健康、资料状态、分组和内容。资料由看板或管理入口更新 |

<details>
<summary>手动填写命令、参数或 JSON</summary>

假设安装在 `D:\LiveMonitorBeta5`，传输方式选 `stdio`。命令填 `D:\LiveMonitorBeta5\entry\CustomerLauncher.exe`。三个参数分开填写，依次是 `mcp-manage`、`--target` 和 `D:\LiveMonitorBeta5`。仅查询时，第一个参数改成 `mcp`。不需要填写服务器网址。

以下是支持 `mcpServers` 的客户端示例。请把两处安装路径一起换成实际位置。

```json
{
  "mcpServers": {
    "live_monitor_manage": {
      "command": "D:\\LiveMonitorBeta5\\entry\\CustomerLauncher.exe",
      "args": ["mcp-manage", "--target", "D:\\LiveMonitorBeta5"]
    }
  }
}
```

</details>

### 3. 先查状态，再下指令

对 Agent 说 **“只调用直播洞察的 application_status，告诉我状态，先不要启动。”** 查看客户端调用记录，返回 `stopped` 也代表已接通。只读入口改用 `materials_status`。只有 4 个工具时说明当前服务是只读入口。

**连不上时**，在体验版指南里复制本机自检命令，核对路径后在 PowerShell 执行。看到 `mcp_ready` 表示本机服务握手、工具清单和状态查询都通过了。客户端还需保存配置并重连。[自检和故障排查](docs/AGENT_MANAGEMENT.md#连接自检)

仅连接不会启动采集。登记、改模式和更新资料需要应用在线。应用已停止时，仍能查已经整理好的资料。**关闭 Agent 不会发出停机指令**，需要结束时请明确要求正常停止。

[查看全部 12 个工具、调用顺序和回执说明](docs/AGENT_MANAGEMENT.md)

## 哪些事仍需你处理

- **登录和平台验证。** 维护者的使用经验是约一到两周可能需要人工处理一次，频率因账号、网络和平台状态而异。单次异常不能判定账号失效，也不能保证补齐中断期间的资料。建议连接飞书并发一次测试通知。程序或电脑整体离线时提醒也可能中断。
- **资料和费用。** 请只采集有权访问和保存的内容。监测会采集弹幕等资料。转写结果和汇总核验通过后，对应原音频会按原规则自动清理。启动应用可能恢复已启用的任务并发送已配置的提醒。平台验证、删除资料和开通付费分析不交给管理工具。
- **客户端权限。** 只接入可信 Agent。管理入口默认部分遮盖敏感信息，只读入口默认提供转写原文。两种入口均可读取原文，云端 Agent 可能把结果发给其模型服务。基础采集和本机转写无需开通本项目的付费分析，外部 Agent 和可选模型可能另行计费。

## 多个直播间同时录音，转写跟得上吗？

本机按负载并行转写已结束的片段，所有主播共用计算资源。比如连续录 4 个房间，每秒会产生约 4 秒新音频。如果每秒只能转写 3 秒，积压仍会增加。先在「设置 → 录音转写」使用默认的「自动」，根据待处理时长调整并发上限或减少同时录音的房间。[转写速度、积压与运行边界](docs/OPERATING_BOUNDARIES.md#转写速度与积压)

## 参与公测

最想听到的是你把哪句话交给了 Agent，它实际做到了哪一步。安装不成功、只看到 4 个工具、录音停止后状态不清楚，或复盘找不到对应时间点，都欢迎提交[试用反馈](https://github.com/wgs2779294031/douyin-live-insight/issues/new?template=trial_feedback.yml)。遇到可复现的故障也可以用[问题反馈表](https://github.com/wgs2779294031/douyin-live-insight/issues/new/choose)。

请提供软件和 Windows 版本、客户端名称、复现步骤以及脱敏后的结果。**不要上传账号、主页标识、Cookie、二维码、登录态、密钥、Webhook、完整配置、真实录音或转写正文。** 安全问题请按[安全说明](SECURITY.md)私下报告。反馈由使用者主动提交。

## 源码、构建与许可

仓库包含应用、前端、安装器与测试源码。参见[构建说明](docs/BUILDING.md)、[贡献指南](CONTRIBUTING.md)及[第三方来源说明](THIRD_PARTY_NOTICES.md)。项目使用 [AGPL-3.0-only](LICENSE)，第三方组件保留各自许可。发布页列出对应源码、校验值和实际验收范围。

本项目为非官方工具，与抖音或字节跳动无隶属关系。请遵守平台规则。暂不提供 macOS 或 Linux 安装包。
