---
name: sidebar-management
description: 管理 Codex Windows 顶栏或 macOS 菜单栏及浮条，查看今日 Token 和周额度，调整位置和展示项。
---

# 本地额度插件管理

先确认操作系统和实际安装目录

## macOS

参考安装目录的 `MACOS.md`。使用 `sh start-mac.sh --check` 查看环境和数据源是否存在，在插件退出后运行 `sh start-mac.sh --smoke-test` 检查原生窗口。需要真实核验时用 `sh start-mac.sh --probe`。通过 `sh start-mac.sh` 启动，菜单栏可调位置或退出。位置保存在 `mac-settings.json`，不会同步给 Windows

Mac 浮条跟随前台窗口，实际周额度来自选定的 OpenCodex 账号或 Codex CLI 登录。没有数据时报告缺失，不能从 ChatGPT 窗口或其他账号猜测。不要修改客户端包、切换登录或复制凭据

## Windows

在包含 `manage.py` 的安装目录执行以下管理操作

- 查看配置：在运行目录执行 `python -X utf8 manage.py list`
- 查看状态：`python -X utf8 manage.py status`，并读取 `sidebar-status.json`
- 开关：`python manage.py enable <id>` / `python manage.py disable <id>`
- 排序：`python manage.py move <id> <从1开始的位置>`
- 启动：PowerShell 执行 `./start.ps1`
- 退出：`python manage.py stop`
- 新安装默认包含 `chatgpt_today` 和 `weekly_quota`，其他来源按本机配置显示
- `quotaAccount` 可选 `auto`、`main`、`secondary`，分别跟随 OpenCodex、固定登录账号、只读当前号池成员。仅更改显示，保留用户的请求路由
- 用 `topOffset` 调整顶部留白，用 `horizontalOffset` 调整水平偏移。每项的 `gapAfter` 表示右侧间距
- `sidebar-config.json` 支持热重载，至少保留一项；无效配置不替代当前有效配置
- 新增已有 provider 的今日 Token：添加唯一 id、type=opencodex_today、label、provider、enabled；刷新沿用同一次查询
- 新增数据源类型：扩展 sidebar_data.py 与 sidebar_plugin.py 的类型分发并补充测试

Token 数据源为本机 `ocx usage --range today --surface all --json`，使用 providers 的 totalTokens。
openai 对应 ChatGPT 通道；按 provider 汇总不是账号级跨设备统计。缓存已包含在输入中，不再次相加。
未上报请求、截断和过期必须保留提示，不能把无法查询伪装成零。不得输出凭据或读取 OpenCodex 的密钥文件。
不要重启用户的 Codex，不修改厂商安装文件，不擅自设置开机自启。
若插件尚未安装，源码包的存在不等于 Codex 插件管理页中已经启用；如实区分。

