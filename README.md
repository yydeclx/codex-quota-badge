# Codex Quota Badge

[![Latest Release](https://img.shields.io/github/v/release/yydeclx/codex-quota-badge?display_name=tag&sort=semver)](https://github.com/yydeclx/codex-quota-badge/releases/latest) [![Release Downloads](https://img.shields.io/github/downloads/yydeclx/codex-quota-badge/total)](https://github.com/yydeclx/codex-quota-badge/releases)

> 在 ChatGPT 或 Codex 旁查看周剩余额度、重置时间和本机 Token 用量

Windows 沿用横向顶栏和可选的输入框内嵌底栏。Mac 使用系统菜单栏和跟随前台窗口的浮条，位置单独保存。两端都不需要改写客户端应用文件

[下载双端预发布版](https://github.com/yydeclx/codex-quota-badge/releases/tag/v2.2.0) · [稳定版](https://github.com/yydeclx/codex-quota-badge/releases/latest) · [查看更新记录](https://github.com/yydeclx/codex-quota-badge/releases) · [提交问题](https://github.com/yydeclx/codex-quota-badge/issues)

## v2.2.0 双端预发布版

此版本供手动下载和 Mac 真机适配，暂不推送到 Windows 自动更新渠道。已有自定义程序文件的电脑请先保留自己的修改

| 电脑 | 安装包 | 安装与调整 |
| --- | --- | --- |
| Mac · Apple Silicon / Intel | [Mac 专用包，含源码和离线测试](https://github.com/yydeclx/codex-quota-badge/releases/download/v2.2.0/codex-quota-badge-2.2.0-macos.zip) | [Mac 安装、自检和 AI 接手指南](MACOS.md) |
| Windows | [通用安装包](https://github.com/yydeclx/codex-quota-badge/releases/download/v2.2.0/codex-quota-badge-2.2.0.zip) | [安装与安全更新](PORTABLE-INSTALL.md) |

### Mac 快速开始

准备原生 CPython 3.10–3.15，在解压目录依次运行

```sh
sh install-mac.sh
sh start-mac.sh --check
sh start-mac.sh --smoke-test
sh start-mac.sh
```

点击菜单栏的周额度调整浮条位置、精简显示或切换来源。未配置 OpenCodex 时可读取已登录的 Codex CLI 周额度。ChatGPT.app 是浮条跟随的窗口，登录状态和额度可读性取决于本机数据源。今日 Token 需要 OpenCodex

两端现在会区分无用量、未上报和部分上报，供应商名称相似或数量过多时保留已有模块顺序和设置。检测到 OpenCodex 账号身份变化时会丢弃旧的额度缓存。Mac 刷新不会再移除周额度项。Mac 原生界面需在目标电脑完成[真机验收](MACOS.md#4-真机验收)

## v2.1.1 更新

- 周额度按所选账号的请求记录、本机会话和余额变化重新估算，处理延迟扣减和短暂回跳，减少本机用量被误归到「非本机」的情况
- 重启后可复用同一账号、同一周期内已核实的用量。悬停卡片继续显示「本机」和「非本机」两项整数百分比
- Windows 顶栏的 Token 数字统一字号和基线，位数变化时标签和状态点保持原位

## v2.1.0 更新

![横向顶栏示例，状态点位于框内](docs/images/toolbar-v2.1.0.png)

- Windows 原侧栏改为横向顶栏。窗口变窄时可用箭头或滚轮翻页，悬停查看详情，右键打开「顶栏管理」
- 绿点表示运行中，蓝点表示完成未读。进度圆环内的黄点表示出现额度重置信号。图中为示例数据
- 「自动跟随」显示 OpenCodex 当前选择的登录账号或号池成员的周额度。切换时会核对账号，丢弃旧请求结果，保持请求路由不变
- 新装默认跟随。升级会保留原有账号选项和样式，如需启用请到「顶栏管理 → 行为与服务 → 额度与刷新」选择「自动跟随」并保存

## v2.0.1 更新

- 统一发布近期侧栏、账号池与真正 DOM 内嵌底栏修复，移除覆盖式底栏回退
- 底栏适配器改为 `codex-host.mjs`；页面连接失效后重新连接，重复启动复用正在等待的启动器
- 摘要速度只显示真实实时数值或上一轮数值，移除 `Previous`／「上一轮」前缀；详情仍区分数据来源
- 状态中心增加内嵌连接、资源读取受阻和实时补丁状态；标题版本来自实际程序，避免旧快照显示旧版本号
- 额度归因按账号与本机请求区间重新计算，保持本机／非本机两项；不把估算当作设备账单
- 随包提供约 13 KB 的可选网关增量补丁；保留各电脑的启用选择、配置与历史，不包含 OpenCodex 完整程序

已普通启动且缺少私有管道的客户端仍需正常退出后托管重开，无法保证任意入口立即挂载。未知 OpenCodex 构建不会盲目应用二进制补丁；没有真实流中指标时继续显示上一轮。`.mjs` 后缀不能保证不受组织加密策略影响。

## v2.0.0 更新

- 新增可选的 Codex 输入框内嵌底栏，显示生成速度、上下文占用、缓存命中率和会话状态
- 新增可展开用量卡片，支持逐轮统计、首字耗时、Token 明细、深色模式和窄窗口布局
- 底栏跟随主输入框排版，支持悬停展开、点击固定、点击外部收起和 Esc 收起
- 侧栏管理提供「显示底栏」开关、底栏样式和字重；DOM 挂载需由原内嵌启动链建立私有管道
- 没有 OpenCodex 或实时接口时，侧栏和底栏继续显示已有本地会话统计；生成中的实时速度按可用性回退
- 安装包不包含 OpenCodex 程序，不修改 OpenCodex 安装文件

## v1.5.9 更新

- 今日 Token 数量短暂读取失败时，保留当天最近 15 分钟内的成功读数。读取恢复后自动更新。

## v1.5.8 更新

- 优先保留额度变化前后的观测。至少有三个独立参照区间提供一致证据时，限制小请求可解释的异常大降幅。

## v1.5.7 更新

- Windows 连续右键只打开一个菜单，首次显示后再绘制阴影
- 保留后台悬停和已完成请求的速度记录

- 修复主副账号隔离后归因停留在五五分的问题，按账号额度端点和本机请求估算
- 使用带身份校验的主账号响应额度、账号缓存历史和有界本机用量日志，不把第三方渠道调用计入 ChatGPT 额度
- 历史缺口按同账号经验关系回推；保留低置信提示，仅本机/非本机两项整数，旧归因备份后重算
- 额度读取优先使用本机网关的按账号接口，主副账号共享刷新限频

## v1.5.5 更新

- 默认显示主账号额度，管理页「行为与服务 → 额度与刷新」可切换主账号或副账号
- 选择仅影响显示，不改变 OpenCodex 请求路由；额度卡片标明账号角色
- 账号历史分开保存，切换中的旧结果不会覆盖新账号；旧未区分账号的历史原件继续保留

## v1.5.4 更新

- 修复 OpenCodex CLI 将 aggregation 放在 quota 同级时周额度变成横杠的问题，兼容旧格式
- 当前账号与账号池分别使用成对的额度、重置和时间戳，避免混合口径；当前账号无 5 小时窗口时保持缺省
- 重置监测断网后复用现有心跳进行有上限退避重试，成功恢复正常 15 分钟周期，失败保留缓存

## v1.5.3 更新

周额度归因统一为本机、非本机两项。缺少证据时，按本机用量/活动、采样间隔和历史比例估算归因，日期断档按可能时间段分摊。两色柱状图、悬停及状态中心使用同一账本，日/周期/来源总量和显示舍入均闭合；旧历史备份后迁移。[算法说明](docs/QUOTA-ATTRIBUTION.md)

## v1.5.2 更新

补齐 v1.5.1 发布时遗漏的、已在本机完成的修改：底部相关会话改为单行，标题加大加粗，右侧模型胶囊保留来源前缀并使用轻微阴影；列表宽 280 DIP、行高 30 DIP，长标题优先省略。另补齐额度读取失败后的有限重试、退避恢复与诊断状态。保留 v1.5.1 的 owned popup 布局、悬停和升级迁移修复。

## v1.5.1 更新

正式支持 Windows owned popup 兼容模式，修复水平偏移不生效、Token 右边框裁切和悬停信息卡无法打开。普通电脑仍默认使用透明子窗口；兼容电脑的模式选择保存在独立的 `window-mode.json`，安全更新会迁移旧监督器里的兼容入口并保留配置与历史。

仅在原始透明子窗口不可见的电脑上选择兼容模式，详见 [安装与更新说明](PORTABLE-INSTALL.md#windows-窗口兼容模式)。本版不更改 Token 和周额度样式，不包含新的网关二进制；已有可选补丁文件保留。

## v1.5.0 更新

修复额度日期与来源归因、每日总量堆叠、管理页与状态中心、负间距和滚动显示；减少后台无效工作，补齐发布依赖。当前界面保持已部署设计，不包含设计示例。

侧栏包不包含 OpenCodex 安装程序或网关替换文件。新装默认自动探测本机实时指标接口，原有安装保留设置与历史。[安装与更新说明](PORTABLE-INSTALL.md)

## Windows 功能

| 模块 | 内容 |
| --- | --- |
| Provider 用量 | ChatGPT、OpenCodex、ABC 和其他已配置 provider 的本机 Token 用量 |
| 会话用量（Windows） | 单个 Codex 会话的生成速度、上下文占用、缓存命中率和逐轮明细 |
| 周额度 | 剩余百分比、重置时间，以及 Pro / Plus 兼容数据 |
| 运行状态 | 主会话和原生子代理按实际模型路由显示绿色运行指示 |
| 重置监测 | 明确信号优先；没有信号时显示 24 小时和 48 小时预测 |
| 本机归因 | 结合额度采样和本机活动估算本机与其他设备的消耗 |
| 管理与更新 | 模块排序、布局微调、样式预览和 GitHub Release 自动更新 |

在「顶栏管理 → 外观与布局 → 底栏样式」开启「显示底栏」并保存。底栏通过原内嵌启动链挂载在客户端页面 DOM 内、输入框工具栏的模型选择器左侧，与页面一起排版。摘要跟随 Codex 中当前选中的本机会话，悬停或点击可展开明细和查看逐轮统计。也可以在「模块与顺序」中管理旧的会话用量模块。

上下文占用来自最近一次上下文计数，缓存命中率按缓存读取量除以输入量计算。用量读自本机 Codex 会话记录。匹配到 OpenCodex 请求日志时会显示首字和最终生成速度。实时速度仅展示上游提供的真实指标；读不到时保留上一轮速度，不使用估算值。没有来源的指标显示为「—」。

侧栏自启动与 DOM guard 登录项独立保留。使用 PowerShell 7 运行 `./composer-inline-validation/install-codex-entry.ps1` 会注册 DOM guard 并启动后台，不强制开启原本关闭的侧栏自启动；更新使用 `-Reconcile`，仅核验并保留既有选择，DOM 或侧栏登录项缺失时都不会重建。`-Remove` 只清理精确归属本安装的 DOM 登录项、既有入口快捷方式和 guard 单进程，不停止 ChatGPT 或 Python bridge

DOM guard 在登录时使用原 `inline-supervisor.ps1` / `start-inline.ps1` 托管启动客户端。已通过普通入口打开且没有 `remote-debugging-pipe` 的客户端无法直接补挂 DOM，仍须等待用户正常退出后再尝试托管启动；不能保证任意入口立即显示底栏。更新保留正在运行的 guard 和 bridge，新脚本在下次正常启动时载入，具体入口行为见 [DOM 内嵌启动说明](composer-inline-validation/README.md)

## 预览

### 管理窗口

![旧版管理窗口](docs/images/manager-modern-0.png)

管理窗口支持模块开关、排序、模块间距、顶部留白、水平偏移、Token 样式和周额度样式预览。下方及本节截图展示旧版界面。

### 周额度与重置监测

![周额度样式](docs/images/quota-style-01-current.png)

![运行状态](docs/images/live-sidebar-green-diagnostic.png)

![额度重置监测](docs/images/reset-forecast-centered-check.png)

重置监测显示公开数据的新鲜度；账号额度变化会进一步用于确认是否真的完成重置。截图中的数值是示例数据，不代表账号账单。

## Windows 快速安装

1. 打开 [v2.2.0 预发布页](https://github.com/yydeclx/codex-quota-badge/releases/tag/v2.2.0)
2. 下载 `codex-quota-badge-2.2.0.zip`，首次安装请解压到固定目录。已有安装请按[更新步骤](PORTABLE-INSTALL.md#安全更新)操作
3. 在 Windows 上使用 PowerShell 7 运行 `./install.ps1`，已安装可用 `./start.ps1` 启动
4. 打开客户端，顶栏会附着到主窗口顶部
5. 右键顶栏进入「顶栏管理」，调整模块和位置

Windows 脚本使用 PowerShell 7。首次安装、跨电脑配置和更新保留规则请参考 [PORTABLE-INSTALL.md](PORTABLE-INSTALL.md)。

## 配置示例

`sidebar-config.json` 控制模块顺序和布局。

~~~json
{
  "refreshSeconds": 60,
  "items": [
    {"id": "provider_abc", "type": "opencodex_today", "provider": "ABC", "label": "ABC", "enabled": true, "gapAfter": 3},
    {"id": "weekly_quota", "type": "weekly_quota", "label": "周额度", "enabled": true, "gapAfter": 0}
  ],
  "quotaAccount": "auto",
  "style": "01",
  "quotaStyle": "02",
  "topOffset": 3,
  "horizontalOffset": 0,
  "activityEnabled": true
}
~~~

| 字段 | 作用 |
| --- | --- |
| `items` | 顶栏从左到右的模块顺序、显示名称和启用状态 |
| `refreshSeconds` | 本机用量刷新间隔，范围 30–3600 秒 |
| `quotaAccount` | `auto` 跟随 OpenCodex，`main` 固定显示登录账号，`secondary` 仅显示当前选中的号池成员 |
| `style` / `quotaStyle` | Token 与周额度显示样式 |
| `topOffset` | 顶部留白 0–6 DIP，默认 3 DIP |
| `horizontalOffset` | 水平偏移 −40 到 40 DIP，顶栏会避开菜单和窗口按钮 |
| `activityEnabled` | 开关会话状态点和活动状态读取 |

## 数据口径与隐私

- Token 用量来自本机 OpenCodex usage 数据，不代表账号在其他电脑上的完整账单
- 周额度来自本机可用的 Codex / OpenCodex 额度接口
- 多台设备同时使用同一账号时，本机归因只能是采样估算，无法从官方周额度接口精确拆分
- 重置监测使用公开的只读预测和信号数据，并缓存最后一次成功结果
- 插件不保存模型正文、密钥或管理员令牌
- 状态中心只读取脱敏快照，诊断复制使用字段白名单
- 安装、更新和切换实时指标显示不会修改或重启 OpenCodex，也不会发送模型请求。只有本机网关提供兼容的实时接口时，才会显示生成中的速度

## Windows 自动更新

从 v1.3.8 开始，安装包包含 GitHub Release 更新器。它会定期检查最新 Release，下载完整 ZIP，校验 SHA256，再替换程序文件。更新时保留每台电脑自己的配置、额度历史、连接历史和账号状态；更新失败会保留旧版本。

本项目同时使用：

- Git 提交：保存源码历史和差异
- Git tag：标记源码版本，例如 ~v1.5.0~
- GitHub Release：提供可安装 ZIP 和校验值

## 开发与验证

~~~powershell
python -m unittest test_update_client test_reset_signals test_quota_windows test_sidebar_activity test_modules test_provider_indicators test_sidebar_data test_power_mode test_stability
python -m py_compile *.py
~~~

测试覆盖额度解析、OpenCodex 兼容、子代理运行指示、DPI 布局、缓存、后台省电、管理页和更新器。

## 故障排查

### Windows 真实实时指标补丁

`gateway-patches/*.ocxpatch` 是经过验证的 OpenCodex Windows 增量补丁，不再分发完整网关。仅当官方程序 SHA-256 与补丁基线完全一致时才重建候选，重建后再次验证 SHA-256，并保留原程序备份。当前匹配 2.100.10 的指定构建；相同版本号但不同二进制也不会盲目覆盖。

在插件目录的 `gateway-patch-config.json` 设置 `{"enabled":true}` 后，现有侧栏心跳会低频检查版本变化，不额外增加服务或定时器。新版侧栏更新包可携带对应的已验证增量补丁；未知 OpenCodex 版本等待匹配补丁，不能保证尚未发布的版本自动兼容。此配置与补丁状态在侧栏更新时保留。后台不重启网关，安装后的程序在下一次正常启动时生效。

指标只采用上游真实累计 Token 计数及同一请求的输出时间，不根据字符或分片数量估算。上游仅在结束时报告用量的请求，回复过程中继续显示上一条已完成请求速度；启用开关不代表每个上游都提供流中计数。接口只接受本机认证读取，不记录提示词、回复正文或账号密钥。

安装在 `Program Files` 等受保护目录时，Windows 可能要求管理员授权。自动维护遇到拒绝写入会记录 `permission-required` 并退避，不弹循环授权框、不修改 ACL，也不会绕过系统权限。此时可在管理员终端、插件目录执行 `python gateway_patch.py --install`。因此自动安装同时要求有匹配补丁和目标目录写入权限。

### 顶栏没有显示

确认主窗口已打开，运行 `./start.ps1` 或在 `./manage.ps1` 的「行为与服务」中点击「启动 / 恢复顶栏」。窗口过窄时请先拉宽窗口，为顶栏留出空间。

### 额度显示为破折号

先确认 OpenCodex 选中的账号有有效周额度，并检查「顶栏管理 → 行为与服务 → 额度与刷新」。若希望同时支持登录账号和号池成员，请选「自动跟随」。刚切换账号或读数无效时会显示「—」，避免误用其他账号的余额。

### 其他电脑没有自动更新

确认插件版本至少为 v1.3.8，~update-config.json~ 中 ~enabled~ 为 ~true~，并且电脑可以访问 GitHub API 和 Release 下载地址。默认检查周期为 6 小时。

### 高 DPI 下位置不齐

在「顶栏管理 → 外观与布局」中调整「水平偏移」和「顶部留白」。正数向右移动，负数向左移动。

## 相关文档

- [便携版安装与跨电脑更新](PORTABLE-INSTALL.md)
- [功能验收记录](FEATURES-QA.md)
- [活动状态实现说明](ACTIVITY-IMPLEMENTATION.md)
- [顶栏管理技能说明](skills/sidebar-management/SKILL.md)
- [所有 Releases](https://github.com/yydeclx/codex-quota-badge/releases)

## 免责声明

这是一个社区维护的本地伴随工具，不是 OpenAI、Codex 或 OpenCodex 官方组件。客户端更新可能改变窗口结构、额度接口或本地数据格式；遇到接口变化时，相关模块可能暂时显示缓存、过期或不可用状态。

## License

当前仓库尚未提供独立 LICENSE 文件。若要长期对外维护，建议补充明确的开源许可证。


