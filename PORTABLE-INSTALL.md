# Codex 顶栏指标 Windows 可移植包

当前版本为 2.1.1

安装包不包含个人配置、历史或 OpenCodex 程序。新安装默认使用横向细框、进度圆环和「自动跟随」。升级保留原设置和窗口兼容模式。

在顶栏右键选择「顶栏管理 → 行为与服务 → 额度与刷新」。选择「自动跟随」并保存后，插件按 OpenCodex 当前选中的登录账号或号池成员显示周额度。保留「登录账号」或「号池当前账号」选项可固定显示范围。插件不会替你切换请求账号。

在「行为与服务」可关闭「实时用量与速度」。本机 OpenCodex 提供兼容实时接口时显示生成中的速度，缺失时沿用已有统计。

输入框内嵌底栏与顶栏独立。在「外观与布局 → 底栏样式」开启「显示底栏」并保存。底栏需要内嵌启动链建立页面连接，已从普通入口启动且缺少连接的窗口仍需正常退出后通过内嵌启动链重开。更新不会强制关闭客户端。


## 安装

1. 将整个目录解压到目标电脑的普通用户目录，例如 D:\Tools\codex-quota-badge。
2. 确认目标电脑已安装 Python 3.10 或更高版本，并且 python、pythonw.exe 可以在 PowerShell 7 中找到。
3. 用 PowerShell 7 进入解压目录，运行 .\install.ps1。

安装脚本只检查或安装 Pillow，不修改 Codex 配置、OpenCodex 配置或账号凭据。

## 运行

- 运行 `.\start.ps1` 启动顶栏
- 运行 `.\manage.ps1` 打开管理页
- 运行 `python .\manage.py stop` 停止顶栏
- 运行 `python .\manage.py status` 查看状态

## Windows 窗口兼容模式

默认使用透明子窗口，不会强制所有电脑使用 popup。仅当原始子窗口在该电脑不可见时，在安装目录用 PowerShell 7 执行：

```powershell
python .\manage.py stop
python .\window_mode.py --set owned-popup
.\start.ps1
```

切回默认方式时，将第二条命令改为 `python .\window_mode.py --set child`。模式选择保存到本机 `window-mode.json`，不修改 `sidebar-config.json`，也不涉及账号和网关重启。`python .\window_mode.py` 可查看保存的选择；`python .\manage.py status` 的 `mode` 可核对实际运行方式。

新版监督器按选择启动 `sidebar_compat.py` 或 `sidebar_plugin.py`。兼容模式仍使用 Codex 作为 owner，跟随宿主位置和显示状态，不使用全局置顶，不增加计时器或轮询。两种模式均支持管理页的水平偏移、动态模块间距和相同的图标样式。

从本地修改过的旧版本升级时，使用下方 `update.ps1`：它在覆盖程序前只读解析旧监督器的静态 `CHILD` 选择；确认指向 `sidebar_compat.py` 且本机尚无模式文件时，才迁移为 popup。已有显式选择优先，普通安装保持默认子窗口。不要直接解压覆盖旧目录，否则无法在覆盖后识别旧入口；对特殊自定义启动脚本，请升级前显式选择模式。

## 安全更新

1. 将新版压缩包解压到一个临时目录，不要覆盖当前安装目录。
2. 使用 PowerShell 7（`pwsh.exe`）进入新版解压目录。
3. 运行 `./update.ps1 -TargetPath "D:\Tools\codex-quota-badge"`，把参数改为原安装目录。

更新脚本会先在临时目录执行 `py_compile`，再停止插件、备份将被替换的程序文件、部署新版并再次执行编译检查，最后重启插件。更新中途失败时会恢复备份。若更新前插件正在运行，也会尝试恢复运行。备份保存在原安装目录的 `.update-backups` 文件夹中。

更新不会覆盖 `window-mode.json`、`sidebar-config.json`、`quota-history.json`、`quota-alert-state.json`、`connection-history.json`，也不会覆盖原安装目录中的状态文件和日志。更新清单不复制账号、Token、Cookie、OpenCodex/Codex 凭据或其他运行数据。

请勿把 `update.ps1` 放在原安装目录中直接对自身执行；新版解压目录和目标安装目录必须是两个不同目录。

## GitHub Release 自动检查

三台电脑需要同步同一套程序时，在每台目标电脑的插件目录创建 `update-config.json`，写入 GitHub 的 owner、repo、enabled 和 checkSeconds。插件按配置读取 GitHub Releases API；发现比当前版本新的 Release 后自动静默下载、校验并调用安全更新脚本。成功更新不弹窗；下载、校验或部署失败时显示错误提示，并由更新脚本回滚到旧版本。更新会保留该电脑自己的配置、额度历史、状态、日志和账号运行状态。

主电脑发布版本时，在插件目录执行 `publish-release.ps1`，传入 GitHub owner、repository、版本号和更新说明。脚本先运行专项测试和 Python 编译检查，再生成 ZIP、SHA-256 和 `release-manifest.json`；本机安装并登录 gh 时会自动创建 GitHub Release，否则只准备发布资产供手动上传。

自动更新不会复制 GitHub Token、OpenAI Token、Cookie、额度历史或设备状态。GitHub 仓库地址只保存在每台电脑自己的 `update-config.json` 中。

## macOS（Intel 与 Apple Silicon）

macOS 使用同一份数据层和动态供应商逻辑。Intel Mac 与 Apple Silicon Mac 只需安装各自架构的 Python 3.10+，然后在插件目录执行 chmod +x install-mac.sh start-mac.sh update-mac.sh、./install-mac.sh 和 ./start-mac.sh。

macOS 版本会从 OpenCodex 的 usage --surface all --json 结果读取实际供应商；侧栏会按当前供应商数量动态生成模块，不会写死 OCX、SKG 或 GPT。macOS 侧栏使用共享的额度/用量逻辑和 GitHub Release 检查；Windows 专用的原生子窗口、注册表自启动和 PowerShell 管理流程只在 Windows 使用。

## 数据和权限边界

Windows 可选实时补丁由 `gateway_delta.py`、`gateway_patch.py` 和 `gateway-patches/*.ocxpatch` 随包交付。`gateway-patch-config.json` 的 `enabled` 显式为 `true` 才允许自动安装；普通升级保留每台电脑的选择及 `gateway-patch-status.json`。补丁按官方文件 SHA-256 精确匹配、校验重建结果并保留原程序，不修改账号、路由、历史或 Windows 插件加载限制。安装过程不自动重启 OpenCodex，正常重启后生效；没有匹配补丁时保留官方程序和上一条完成速度。

受保护的 OpenCodex 安装目录仍需要 Windows 写入权限；维护状态为 `permission-required` 时，应在管理员终端执行插件目录的 `python gateway_patch.py --install`，后台不会反复提权或改动目录权限。

- 额度读取使用 Codex app-server 的 account/rateLimits/read，只读。
- Token 读取使用本机 OpenCodex 的 usage 命令或记录，只读。
- 绿点读取当前 Codex 会话的只读状态；旧版 OpenCodex 活动接口可用时兼容读取，新版接口删除时使用会话状态回退。
- 包中不包含账号、Cookie、Token、额度历史、日志、截图或当前电脑的绝对路径。
- Pro 只有周窗口时显示周额度；Plus/Team 有 5 小时和周窗口时同时显示。
- 子代理会话不计入侧栏运行、未读或相关会话。

目标电脑的 Codex/OpenCodex 版本、DPI、窗口布局和 provider 配置不同，侧栏位置可能需要在管理页调整“底部留白”和“水平偏移”。水平偏移右移为正、左移为负，用于适配不同客户端左侧 Web 侧栏宽度。

## 卸载

停止侧栏后，直接删除本目录即可。若曾在管理页打开“随客户端自动显示”，请先关闭该开关，再删除目录。

额度历史在 v1.5.3 首次加载时迁移至 schema6，仅保留本机与非本机两项；旧记录原件保存为 `quota-history.schema5-backup.json`（更旧架构沿用对应 schema 备份名）。不会覆盖已存在的原始备份。归因包含估算，不代表官方逐设备账单。

额度显示默认主账号，可在「行为与服务 → 额度与刷新」切换到「号池当前账号」，跟随 OpenCodex 号池中已选择的账号。此选项不改变请求路由。新版为每个账号分别保存 `quota-history-account-*.json`；旧 `quota-history.json` 原件保留，不自动认领为任一账号的历史。普通更新保留这些文件。

支持多个号池成员，按所选成员的 ID 隔离周额度及历史。主账号历史按主账号角色保存；更换主账号登录身份时尚不能自动识别，需要另行归档该角色历史。未选择号池账号或对应额度缺失时显示不可用。额度缓存超过 15 分钟时，仅主账号可使用身份及唯一周窗口匹配的近期原生额度响应；没有此证据则显示不可用，不伪造最新采样时间。

归因修复（v1.5.7）：旧分配先保留 .attribution-v1-backup.json，再从账号额度端点和本机请求重算，不继承五五分比例。quota-attribution-state.json 只保存原始匿名额度证据，普通更新保留。

额度优先通过本机网关的认证接口按账号读取，主副账号共享 5 分钟请求间隔；失败时限频退避，并回退磁盘缓存和符合身份校验的主账号原生响应。保留原始观测时间，超过 15 分钟的观测不会冒充实时数据。不需要重启网关。
