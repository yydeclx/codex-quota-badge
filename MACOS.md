# 在 Mac 上使用额度显示

**适用于 Apple Silicon 和 Intel Mac**。这个本地伴随程序在系统菜单栏显示周剩余额度。ChatGPT 或 Codex 处于前台时，浮条会跟随主窗口移动，切到其他应用或最小化后收起。它不会修改 ChatGPT.app、Codex.app、账号、请求路由或登录项

## 给接手的 AI

建议需要继续改代码的电脑使用 Git 源码。需要直接运行的电脑可以从 [v2.2.0 发布页](https://github.com/yydeclx/codex-quota-badge/releases/tag/v2.2.0) 下载 `codex-quota-badge-2.2.0-macos.zip` 和同页的 `SHA256SUMS-2.2.0.txt`，用 `shasum -a 256 codex-quota-badge-2.2.0-macos.zip` 核对 Mac 包对应行，解压到自己的固定目录。两条路径选一种即可

```sh
git clone --branch v2.2.0 https://github.com/yydeclx/codex-quota-badge.git
cd codex-quota-badge
git switch -c mac-local
```

已有同名目录时先检查版本和 `git status`，不要覆盖已有修改。下面的命令均在包含 `install-mac.sh` 的目录执行

### 1. 检查并安装

需要图形桌面和常规版 CPython 3.10–3.15，推荐 3.12 或 3.13。Apple Silicon 应使用原生 arm64 终端和 Python。缺少 Python 可用 [python.org 的 macOS 安装包](https://www.python.org/downloads/macos/) 或已有 Homebrew 环境。可指定 `QUOTA_PYTHON=/opt/homebrew/bin/python3 sh install-mac.sh`

```sh
uname -m
sh install-mac.sh
sh start-mac.sh --check
sh start-mac.sh --self-test
sh start-mac.sh --smoke-test
```

- 安装会在当前目录的 `.mac-env` 中创建隔离环境，首次需要联网获取已锁定版本和 SHA-256 的 PyObjC 二进制包。无需 sudo、Pillow、Tk 或 Xcode 编译。不需要关闭 Gatekeeper
- `--check` 在 Apple Silicon 应报告 `"machine": "arm64"`。它只检查环境和可执行文件，不能证明已登录或读到了额度
- `--self-test` 运行离线合成测试，随 Mac 专用包和 Git 源码提供。旧 Windows 通用包可能不含测试
- `--smoke-test` 在图形桌面创建原生菜单和示例浮条，检查定时刷新、显示与隐藏后退出，不查询账号。需要在 Mac 本机执行。通过后仍需核对真实窗口

### 2. 核对额度来源并启动

```sh
sh start-mac.sh --probe
sh start-mac.sh
```

`--probe` 会实际读取所选额度和本机 Token 来源，只输出是否可用和错误类型，不输出账号、密钥、余额或明细。周额度不可用时返回非零，仍可启动菜单检查来源。启动成功后命令返回，退出用菜单栏的「退出额度显示」。同一目录只允许一个实例，复测前先退出这个插件，不用退出 ChatGPT

| 能看到的数据 | 来自哪里 |
| --- | --- |
| 周剩余和重置时间 | 自动模式下优先使用已配置的 OpenCodex。无相关配置、缓存和运行记录时使用 Codex CLI 的 ChatGPT 登录 |
| 5 小时剩余 | 必须是同一来源明确给出的 300 分钟窗口，缺少时不显示 |
| 今日 Token | 本机 OpenCodex 的用量报告，按供应商显示，不代表某账号跨设备总量 |

- 打开菜单的「额度来源」可手选 OpenCodex 登录账号、当前号池成员或 Codex CLI 登录账号。只切显示。当前来源不可读时保留缺失状态，避免误显示另一个账号
- 只装了 ChatGPT.app 时不一定有可读的 Codex 登录。若 `codexAvailable` 为 false，请检查本机是否有已安装的 Codex CLI 或附带 CLI 的应用。需要正常的 ChatGPT 登录和可用的 [Codex 额度接口](https://developers.openai.com/codex/app-server/)。插件显示 Codex 用量限制，不能推断聊天消息次数。不要复制其他电脑的登录凭据
- 未装 OpenCodex 时可以只看 Codex 周额度。Token 缺失不当成零。菜单中的星号标识部分上报或刷新失败时保留的读数，失败缓存最多保留 15 分钟，Token 不跨日，额度不跨重置点
- 如需单独调位置，运行 `sh start-mac.sh --demo`，菜单标有「示例」，不查询账号、不保存设置。退出示例后正常启动再设定最终位置
- 启动异常可用 `sh start-mac.sh --foreground` 查看错误。不要把含凭据的配置、CLI 原始响应或私人窗口截图上传到 GitHub

### 3. 按实际窗口摆放

点击菜单栏「周 …」→「浮条位置」，可选顶部居中、四角或仅菜单栏，再用方向菜单微调。默认靠右上，浮条允许鼠标穿透，不抢输入焦点。「精简浮条」只保留第一项，全部供应商在菜单里查看

位置和来源只写入本机 `mac-settings.json`。退出插件后可直接编辑，`dx` 向右为正，`dy` 向下为正，单位为逻辑点。恢复初始布局用菜单「恢复默认位置」

```json
{
  "position": "top-right",
  "dx": 0,
  "dy": 0,
  "account": "auto",
  "compact": false
}
```

可选位置为 `top-left`、`top-center`、`top-right`、`bottom-left`、`bottom-right`、`menu`，账号为 `auto`、`main`、`secondary`、`codex`。共用的 `sidebar-config.json` 控制模块顺序、开关和用量刷新间隔，Mac 刷新不会回写它。Windows 顶栏、DOM 底栏、登录项和网关补丁不在 Mac 启动链中

| 要调整的内容 | 入口 |
| --- | --- |
| 目标 App 识别、前台窗口、菜单、字体和浮条样式 | `mac_app.py` 中的 `is_host`、`host_bounds`、`Companion` |
| 显示器坐标、偏移、刷新与账号校验 | `mac_model.py` 中的 `front_window`、`panel_frame`、`Monitor` |
| Codex CLI 只读额度 | `mac_codex.py` |
| OpenCodex 额度与 Token | `quota_badge.py`、`sidebar_data.py`，两端共用，改动后也需回归 Windows |
| 安装、单实例和更新 | `mac_setup.py`、`mac_sidebar.py` 和三个 `*-mac.sh` 脚本 |

### 4. 真机验收

1. 确认 `arm64`、离线测试和原生显示自检结果。核对 `--probe` 的实际来源，比较菜单与同一账号、同一时间窗口的读数
2. 打开 ChatGPT 主窗口检查浮条有没有挡住交通灯、模型选择或分享按钮，点击浮条下面的控件并继续输入。切到其他应用、最小化、拖动、缩窄、全屏、切换桌面和外接屏分别检查
3. 若只有菜单栏，先检查是否选了「仅菜单栏」，再检查前台应用标识和窗口尺寸。可用 `osascript -e 'id of app "ChatGPT"'` 确认 bundle ID。系统无法提供窗口边界时保留菜单栏，无需关闭系统保护或改写客户端
4. 切换额度来源后不应残留旧账号读数。退出再启动确认位置保留，重复启动不可出现两条。把实测机型、应用版本、已验证结果和待调整项分别反馈

## 更新和卸载

- Git 工作目录先保存本地改动，用 Git 合并目标版本。更新后重新执行安装和自检。更新脚本会拒绝覆盖 Git 工作目录
- ZIP 安装先退出旧插件，再在新解压目录运行 `sh update-mac.sh "/原安装目录"`。安装器只替换 Mac 程序清单里的文件，备份位于原目录的 `.update-backups`，检查失败自动恢复。完成后从原目录运行 `sh start-mac.sh`。旧 Tk 版请先手动退出，它没有单实例锁
- 卸载时从菜单退出，保留你需要的本地代码和设置后移除插件专用目录即可。此安装方式不注册自启动，不会在客户端应用包内写文件
