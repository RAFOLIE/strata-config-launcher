# Strata 启动器

Windows x64 桌面和网页共用一个 Rust 管理后台。桌面窗口使用 Wry 和 Microsoft Edge WebView2 Runtime。运行启动器无需单独安装 Python，独立推理由 Strata Control 自带的 Python 执行 `serve.server`。

## 日常使用

| 目的 | 操作 |
| --- | --- |
| 打开桌面窗口 | 双击 `StrataLauncher.exe`，已有窗口时会激活它 |
| 释放前端内存，继续提供模型服务 | 保存需要保留的修改，点标题栏 **×**。前端和它的 WebView2 进程退出，托盘、管理后台和运行中的引擎保留。最小化仍保留前端进程 |
| 重新打开 | 单击任务栏通知区域的 Strata 图标。右键菜单可打开网页、复制访问地址或管理引擎。托盘启动引擎使用上次保存并选中的配置 |
| 只启动托盘和后台 | `StrataLauncher.exe --background` |
| 无窗口、无托盘启动 | `StrataLauncher.exe --headless`，然后访问 [本机管理页面](http://127.0.0.1:8787/) |
| 彻底退出 | 确认可以结束推理后，先停止托管引擎，再使用托盘「退出后台服务」或页面电源按钮。托管引擎运行时后台拒绝退出 |

桌面默认使用软件渲染。如需硬件加速，在下次启动后台时加 `--gpu`。配置栏宽度、文件夹展开状态、当前页面和部分折叠项由当前浏览器或 WebView2 的本地存储记忆。不同设备、地址或浏览器的记录可能不同。关闭窗口前请保存参数修改。

### 在另一台设备访问

在启动器所在电脑打开「基础 → API 与远程访问」，按需开启局域网或 Tailscale，复制对应的**启动器地址**。局域网链接带有临时管理凭证，只分享给可信设备。Tailscale 需要已连接并可用的 Serve 功能。有访问权限的设备可以管理引擎。

默认管理端口为 `8787`，启动时可用 `--port 18787` 指定其他端口。调用模型请使用页面列出的模型 API 地址和密钥。远程管理开关和模型 API 的监听配置分别控制，关闭桌面窗口不会关闭两者。命令预览在界面中隐藏密钥，复制出的完整命令可能包含密钥，请勿直接分享。

## 给其他 AI 添加参数

先读 [AGENTS.md](AGENTS.md) 和 [SKILL.md](SKILL.md)。两份文件可直接阅读，无需安装插件。**其他 AI 只能修改根目录 [parameters.json](parameters.json) 中指定的记录，禁止改动界面风格和其他项目文件。** 控件、搜索、提示、配置读写和命令生成均复用现有逻辑。

可直接复制以下任务说明，补齐方括号内容。

> 读取根目录 AGENTS.md 和 SKILL.md。为 [引擎及版本] 接入 [完整 CLI 标志]，放在 [分组]，要求 [取值、默认行为和生效条件]。先确认引擎支持并检查重复定义。只改 parameters.json 的相关记录。在隔离副本验证旧配置、搜索、保存回填和参数列表。现有配置无法表达时说明缺口并停止该项修改。不要改界面、接触真实服务或发布。

## 组件与生效时机

```text
StrataLauncher.exe
├─ Rust 管理后台 ── REST API、配置、远程访问、托盘
│  ├─ parameters.json          启动后台时读取
│  └─ 独立推理服务              按需启动，提供模型 API
├─ Wry 窗口进程 ── /           与正式网页共用 frontend/index.html
└─ 网页设计入口 ── /index.html  读取根目录 index.html
```

| 变更 | 如何生效 |
| --- | --- |
| 根目录 `index.html` | 刷新设计页查看，用户确认后发布到正式页 |
| `frontend/index.html` | 后台按请求读取，刷新正式网页或重新打开桌面窗口即可 |
| `parameters.json` | 下次启动管理后台时加载。重开窗口、发布页面和引擎热更新都不会重读定义 |
| `desktop/src/` | 重新构建，在用户授权的维护窗口切换程序 |

用户数据位于 `config/`，日志在 `logs/`，桌面浏览器数据在 `WebView2/`。使用可写目录，避免两个后台同时写同一份配置。迁移前备份配置，不分发用户数据。显卡监控使用 NVIDIA 驱动工具。语料刷新依赖外部 Rust N-gram 工具，可用时会运行语料提取器读取本机工具会话和代码，仅在可信环境中使用。

## 前端设计与发布（维护者）

1. 双击 `启动Strata配置启动器.bat`，它检查本机 8787 端口，按需启动 Rust 后台，然后打开 [设计页](http://127.0.0.1:8787/index.html)。后台已在默认端口运行时，也可双击根目录 `index.html`。使用自定义端口时直接访问对应管理地址的 `/index.html`。旧链接 `/preview/` 指向同一份设计文件。
2. 修改根目录 `index.html` 并刷新设计页。**设计页连接真实后台。** 保存配置、同步到 Strata Desktop、启动、停止和热更新会影响真实环境。需要测试写操作时使用隔离副本。正式首页和桌面窗口仍读取 `frontend/index.html`。
3. 用户确认发布后，在根目录双击 `发布前端.cmd` 或运行 `.\StrataLauncher.exe --publish-ui`。程序校验页面、备份旧版并原子替换正式页，后台无需重启。刷新正式页面或重开窗口核对结果。
4. 需要撤销且用户确认后，使用 `回滚前端.cmd` 或 `.\StrataLauncher.exe --rollback-ui`。`backups/previous.html` 保存上一次正式页面，带时间戳的副本用于追溯。发布与回滚均不改设计稿。请避免并发发布或在操作中途改稿。

发布和回滚仅通过本机命令执行。如果正式文件缺失或未通过结构检查，后台会提供内嵌旧页面。验收时应核对首页内容与正式文件一致。管理 API 的 `POST /api/substrate` 和 `POST /api/reload-runtime` 使用 `source` 标记操作来源（`manual` 或 `ai`），该字段仅用于显示，不授予操作权限。

## 构建与验证（维护者）

使用 Rust stable、MSVC x64 和 Windows SDK，在项目根目录运行 `cargo build --release --locked --manifest-path desktop/Cargo.toml`。输出为 `desktop/target/release/StrataLauncher.exe`。新安装应包含 EXE、`parameters.json`、`frontend/index.html` 和用正式页面初始化的根目录 `index.html`，避免分发未发布的设计稿。

- `python -B tests/engine_native.py --ui` 使用临时副本、空闲端口和模拟引擎，检查发布、回滚、窗口退出及流式连接。仅在授权停机且 47831 和 47832 都空闲时才加 `--compat`。
- 桌面与旧版对照测试另需 Python、psutil、Playwright、Edge 及相应旧环境。参见 [迁移与回退](docs/MIGRATION.md) 和 [性能记录](docs/PERFORMANCE.md)。
- `server.py`、`launcher_core.pyd` 和根目录 Rust 扩展构建文件用于旧版对照。当前桌面程序的构建入口是 `desktop/Cargo.toml`。
