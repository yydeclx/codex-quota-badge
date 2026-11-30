# 页面 DOM 内嵌底栏与安装入口

底栏及详情卡由 `launch.py`、`devtools_pipe.py` 与页面脚本挂载到 Codex 页面的 DOM 内，与输入框一起排版。此启动链保留 `start-inline.ps1` / `inline-supervisor.ps1`，不使用 native-child 覆盖式底栏

DOM 挂载需要在客户端启动时建立私有 `remote-debugging-pipe`。已通过普通入口打开且没有该管道的进程无法直接补挂：guard 使用原启动脚本等待用户正常退出后，再尝试托管启动。不能承诺从任意入口打开都立即成功；正在运行的 ChatGPT 与 Python bridge 不应为此被停止或断开

`install-codex-entry.ps1` 需使用 PowerShell 7，有三种模式：

- 默认安装：明确注册当前用户 `CodexComposerInline` 登录项，指向本安装的 `inline-supervisor.ps1`，并启动 guard 与现有侧栏后台。保留 `CodexSidebarCompanion` 原有自启动选择，缺失时也不会强制开启侧栏自启动。若只需更新并保持 DOM 自启动关闭，应使用 `-Reconcile`
- `-Reconcile`：供更新使用，只核验并保留已有 DOM guard 和侧栏登录项；缺失的登录项保持缺失，不新建或删除快捷方式，不启停 guard、侧栏、ChatGPT 或 Python bridge。现有 Startup 快捷方式也保持原样
- `-Remove`：只删除精确归属本安装的 `CodexComposerInline` 登录项与既有入口快捷方式，并停止精确归属本安装的 guard 单进程；不改变侧栏自启动，不停止 ChatGPT 或 Python bridge，不要求启动脚本仍存在。此模式不可与 `-Reconcile` 同时使用

注册前核验已有命令和注册表类型，其他安装、自定义参数、空值或其他类型均报错并原样保留，不覆盖。DOM guard 命令需匹配本机 PowerShell 7 可执行文件和完整本安装脚本路径；已识别的旧参数形式可直接复用，不改写

删除范围仅包含开始菜单 `Codex.lnk`、启动目录 `Codex 内嵌底栏守护.lnk` / `Codex 输入框底栏.lnk`，且目标及完整脚本参数均属于本安装。停止 guard 保留原有精确匹配：核验 `ExecutablePath`、完整 `-File` 参数、创建时间并排除当前 PID，取得句柄后二次核验；不会停止进程树。任何模式都不创建新快捷图标，不写 stop marker、侧栏配置或账号配置

Windows 登录时，已启用的 DOM guard 调用 `start-inline.ps1 -AtSignIn`，遵守现有「显示底栏」设置和 stop marker。登录启动可能打开托管客户端；已打开的普通客户端需等待正常退出。侧栏自启动仍独立由管理页「随客户端自动显示」控制

`install.ps1` 调用默认安装模式；`update.ps1` 调用 `-Reconcile`，随后沿用原有 `start.ps1` 侧栏重启流程。更新不会移除 DOM guard，也不会把已关闭的登录项重新开启。已有 guard 与 bridge 保持运行，新脚本在下次正常启动时载入。本目录 README 当前未列入更新／发布清单

`test_native_entry.py` 使用 PowerShell AST、隔离函数、内存注册表和进程 mock 验证安装模式、更新调用、精确归属校验与自启动选择；不运行真实安装，不访问真实注册表，不启停真实进程。页面 DOM 恢复与重启显示效果由主流程另行验收

v2.0.1 使用 `codex-host.mjs` 适配器，代码仍按文本读取后挂载。启动器状态带有进程 ID 与两秒心跳；重复请求复用经进程路径、宿主 PID 与新鲜心跳核验的等待实例。丢失的页面连接会重新建立，暂时超时保持原连接。状态中心「诊断」可区分等待正常退出、保护文件阻断和连接失效；没有额外高频轮询或日志。
