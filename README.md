# 直播洞察 · Douyin Live Insight

**给主播、运营和小团队的抖音直播复盘工具。** 把主播主页发给自己的 AI Agent，让它在 Windows 上监测开播、录音转写，再把观众的问题和主播的回答按时间对起来。

**[下载 Beta 6 · Windows x64 完整包（约 802 MB）](https://github.com/wgs2779294031/douyin-live-insight/releases/download/v0.1.0-beta.6/douyin-live-insight-v0.1.0-beta.6-windows-x64.zip)** · [版本说明与校验值](https://github.com/wgs2779294031/douyin-live-insight/releases/tag/v0.1.0-beta.6) · [安装与接入](#三步接入-agent) · [12 个工具与使用示例](docs/AGENT_MANAGEMENT.md) · [平台验证与飞书提醒](docs/OPERATING_BOUNDARIES.md) · [反馈体验](https://github.com/wgs2779294031/douyin-live-insight/issues/new?template=trial_feedback.yml)

> **Beta 6 公开测试**　可以直接发手机上的主播主页分享，复制配置后做连接自检，还可以让 Agent 排查录音和转写问题。使用 [Beta 5](https://github.com/wgs2779294031/douyin-live-insight/releases/tag/v0.1.0-beta.5) 时，管理入口有 11 个工具，请用主页长链接登记。Beta 4 及更早版本只有查询入口。

**不必一直盯着看板。** 你在熟悉的客户端里说出要做的事，Agent 通过本机 MCP 调用直播洞察。录音和基础转写在本机完成，复盘问题交给你的 Agent。也可以用看板手动操作。

**English** · Use your AI agent to monitor Douyin live streams, transcribe audio locally, and review chat alongside time-stamped transcripts. Windows x64 · Local stdio MCP · [English quick start](AGENT_INSTALL.md#english-quick-start)

## 接好以后，你可以这样说

| 你的话 | Agent 可以做什么 |
| --- | --- |
| “启动直播洞察，把这个主页加进名单，叫周三课堂，先别监测。” | 按个人主页去重，新主播默认暂停，已有主播保留原设置。 |
| “监测周三课堂，开播就录音转写，告诉我有没有收到音频。” | 开启监测和录音，区分等待开播、进程运行和已收到音频。 |
| “今天谁开播过却没看到录音？转写有积压吗？只检查，别改设置。” | `application_diagnose` 分页核对今天的开播、录音分片、转写证据和当前状态，并提示全局积压和资料更新时间。未找到证据不能直接判定漏录。 |
| “只停这位的录音，继续看弹幕。” | 保留监测并复核录音状态，已结束的分片仍可转写。 |
| “更新资料，列出今天观众反复问的三个问题、对应回答和时间点。” | 更新本地索引，按主播和北京时间查弹幕、转写。让 Agent 标出没有证据的部分。 |
| “正常停止整套应用，确认停完。” | 核对本次运行编号，发起正常停止并检查收尾状态。 |

**怎么发主播给 Agent？** 在抖音个人主页复制分享文案，连同“请登记这位主播”一起发给 Agent。管理入口接受仅含一条 `https://v.douyin.com/…/` 的官方短链。登记时向该主机请求一次跳转，只有直接指向唯一官方个人主页才会登记。短链主机能看到连接来源和短码。遇到验证、多次跳转、作品或直播间链接时，请改发 `https://www.douyin.com/user/…` 形式的主页长链接。看板手工登记也可用长链接。

**同一主播重复添加会怎样？** 保留原标签和设置。换一个账号后，即使旧主播已不在名册，旧资料或授权仍可能占用原标签。遇到冲突先核实身份，避免把两个人的资料混在一起。

## 三步接入 Agent

### 1. 安装到新目录

使用 Windows 10 22H2 或 Windows 11 x64，准备 Edge、Visual C++ v14 x64 运行库和 .NET Framework 4.8 或兼容版本。下载和解压安装建议预留约 8 GB，录音及资料另计。核对发布页的 SHA-256，完整解压后打开「先读我-安装指南.html」，再双击「安装直播监控.exe」。

<details>
<summary>核对 Windows 安装包的 SHA-256</summary>

在下载目录中打开 Windows PowerShell，执行下面的命令。文件名如有变化，请换成实际文件名。

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath '.\douyin-live-insight-v0.1.0-beta.6-windows-x64.zip'
```

Beta 6 完整包的 SHA-256 应为 `512daacfc94b301ff27214491ecbd6a61ee5b1c7c5e061da1b2f6182b22a6361`，不区分大小写。如果不一致，请暂停安装并从[发布页](https://github.com/wgs2779294031/douyin-live-insight/releases/tag/v0.1.0-beta.6)重新下载。

</details>

**装过旧版时**，先停用旧版登录自启、正常停止应用并断开旧 MCP 连接。安装窗口可能记住旧路径，请选择全新的独立目录，例如 `D:\LiveMonitorBeta6`。本版不支持覆盖升级或自动迁移。保留原目录、同级管理文件和快捷方式。切回前先停用新版自启、正常停止新版并断开连接。

**只想先试接入，可以暂不登录抖音。** 开始实际采集前，请本人在看板「设置」中准备专用浏览器，完成平台登录和必要的验证。

### 2. 选择权限，复制配置

在指南的「把日常操作交给自己的智能体」中粘贴**安装目录**（含 `entry` 和 `state`），选择权限和客户端格式，点「复制配置」。将服务条目合并到同一台 Windows 电脑上支持 **stdio MCP** 的客户端，保留其他服务并重新连接。

指南支持 [Codex TOML](docs/AGENT_MANAGEMENT.md#codex)、[VS Code 的 mcp.json](docs/AGENT_MANAGEMENT.md#vs-code-编辑器)、通用 JSON 以及[逐项填写](docs/AGENT_MANAGEMENT.md#如果客户端要逐项填写)。客户端如果只能填网址，请勿把看板地址当作 MCP 地址。

| 权限 | 入口 | 能做什么 |
| --- | --- | --- |
| 管理和查询 | `mcp-manage` · 12 个工具 | 包括全部查询，以及应用启停、主播名册、监测和录音模式、故障诊断、资料更新 |
| 仅查询 | `mcp` · 4 个工具 | 查看应用健康、资料状态、分组和内容。资料由看板或管理入口更新 |

<details>
<summary>手动填写命令、参数或 JSON</summary>

假设安装在 `D:\LiveMonitorBeta6`，传输方式选 `stdio`。命令填 `D:\LiveMonitorBeta6\entry\CustomerLauncher.exe`。三个参数分开填写，依次是 `mcp-manage`、`--target` 和 `D:\LiveMonitorBeta6`。仅查询时，第一个参数改成 `mcp`。不需要填写服务器网址。

以下是支持 `mcpServers` 的客户端示例。请把两处安装路径一起换成实际位置。

```json
{
  "mcpServers": {
    "live_monitor_manage": {
      "command": "D:\\LiveMonitorBeta6\\entry\\CustomerLauncher.exe",
      "args": ["mcp-manage", "--target", "D:\\LiveMonitorBeta6"]
    }
  }
}
```

</details>

### 3. 用一句话确认接通

选了管理入口，对 Agent 说 **“只调用直播洞察的 `application_status`，告诉我状态，先不要启动。”** 选了只读入口就说 **“只调用 `materials_status` 查看资料状态。”** 查看客户端的实际工具调用记录，返回 `stopped` 或暂时没有资料也说明已接通。

**如果看不到工具**，展开指南中的「连不上？」并点「复制自检命令」。核对目录后在 Windows PowerShell 中执行。下面是管理入口的示例。

```powershell
& 'D:\LiveMonitorBeta6\entry\CustomerLauncher.exe' mcp-check --target 'D:\LiveMonitorBeta6' --profile mcp-manage
```

看到 `mcp_ready` 说明本机握手、列工具和状态查询都成功。客户端仍需保存配置、重连并实际查一次。只有 4 个工具时，核对是否使用了仅查询入口。[自检和排查方法](docs/AGENT_MANAGEMENT.md#连接自检)

仅连接不会启动采集。登记、改模式和更新资料需要应用在线。应用已停止时，仍能查已经整理好的资料。**关闭 Agent 不会发出停机指令**，需要结束时请明确要求正常停止。

[查看全部 12 个工具、调用顺序和回执说明](docs/AGENT_MANAGEMENT.md)

## 哪些事仍需你处理

- **登录和平台验证。** 维护者的使用经验是约一到两周可能需要人工处理一次，频率因账号、网络和平台状态而异。单次异常不能判定账号失效，也不能保证补齐中断期间的资料。建议连接飞书并发一次测试通知。程序或电脑整体离线时提醒也可能中断。
- **资料和费用。** 只处理自己或已获得授权的直播，确认有权访问和保存相关内容。监测会采集弹幕等资料。转写结果和汇总核验通过后，对应原音频会按原规则自动清理。启动应用可能恢复已启用的任务并发送已配置的提醒。平台验证、删除资料和开通付费分析不交给管理工具。
- **客户端权限。** 只接入可信 Agent。管理入口默认部分遮盖敏感信息，只读入口默认提供转写原文。两种入口均可读取原文，云端 Agent 可能把结果发给其模型服务。基础采集和本机转写无需开通本项目的付费分析，外部 Agent 和可选模型可能另行计费。

## 多个直播间同时录音，转写跟得上吗？

本机按负载并行转写已结束的片段，所有主播共用计算资源。比如连续录 4 个房间，每秒会产生约 4 秒新音频。如果每秒只能转写 3 秒，积压仍会增加。先在「设置 → 录音转写」使用默认的「自动」，根据待处理时长调整并发上限或减少同时录音的房间。[转写速度、积压与运行边界](docs/OPERATING_BOUNDARIES.md#转写速度与积压)

## 参与公测

最想听到的是你把哪句话交给了 Agent，它实际做到了哪一步。安装不成功、只看到 4 个工具、录音停止后状态不清楚，或复盘找不到对应时间点，都欢迎提交[试用反馈](https://github.com/wgs2779294031/douyin-live-insight/issues/new?template=trial_feedback.yml)。遇到可复现的故障也可以用[问题反馈表](https://github.com/wgs2779294031/douyin-live-insight/issues/new/choose)。

请提供软件和 Windows 版本、客户端名称、复现步骤以及脱敏后的结果。**不要上传账号、主页标识、Cookie、二维码、登录态、密钥、Webhook、完整配置、真实录音或转写正文。** 安全问题请按[安全说明](SECURITY.md)私下报告。反馈由使用者主动提交。

## 源码、构建与许可

仓库包含应用、前端、安装器与测试源码。参见[构建说明](docs/BUILDING.md)、[贡献指南](CONTRIBUTING.md)及[第三方来源说明](THIRD_PARTY_NOTICES.md)。项目使用 [AGPL-3.0-only](LICENSE)，第三方组件保留各自许可。发布页列出对应源码、校验值和实际验收范围。

本项目为非官方工具，与抖音或字节跳动无隶属关系。请遵守平台规则。暂不提供 macOS 或 Linux 安装包。
