# Strata 启动器迁移与回退

本页供维护者使用。当前桌面程序来自 `desktop/`，运行时不加载旧版 Python 扩展。当前目录的 `启动Strata配置启动器.bat` 会复用或启动 **Rust 后台** 并打开 `/index.html`。旧版 Python 启动脚本保存在迁移前的备份中。

## 先确定切换范围

| 目标 | 操作 | 对服务的影响 |
| --- | --- | --- |
| 撤销刚发布的页面 | 用户确认后运行根目录 `回滚前端.cmd`，刷新正式页 | 保留后台、模型连接、参数定义和设计稿 |
| 加载修改后的参数定义 | 在临时副本验证，待下次启动管理后台时生效 | 关窗口或引擎热更新不会重读 JSON |
| 切换启动器版本 | 先隔离验证，再安排授权维护窗口 | 需要退出旧后台，管理连接会中断 |

## 切换管理后台

1. 用独立可写目录准备同版 EXE、`parameters.json`、`frontend/index.html`。新安装将正式页面复制为根目录 `index.html`。已有设计稿先备份。用独立临时 `STRATA_ROOT`、空白配置和空闲回环端口试用，核对界面、参数预览和兼容性。
2. 确认用户已授权停机，检查请求已结束，备份最新 `config/`、程序、参数文件和页面。记录局域网、Tailscale 和端口设置，不将密钥或含凭证的完整地址写入文档。
3. 如有托管引擎，先正常停止，再通过托盘「退出后台服务」退出管理进程。标题栏 × 只关闭前端。确认原监听已释放，避免两个后台写入同一配置目录。遇到端口冲突先核对归属，不强制结束占用进程。
4. 启动所选版本，检查管理页、配置、模型路径、命令预览和远程访问状态。局域网临时凭证不跨后台重启保留，需要时重新开启并复制新链接。核对 Tailscale Serve 目标，避免重复添加转发规则。按用户安排恢复模型服务并验证调用。

## 恢复迁移前的 Python 版本

迁移前备份位于上级目录 `ada-exe-before-wry.zip`，SHA-256 为 `55dffbed4125c620860ece60728eaaee89bd4459834d757d1abb124faf281520`。该备份含本地配置和日志，不得分发。

1. 核对备份校验值，解压到独立目录。保留当前版本和最新配置，避免用旧配置直接覆盖新数据。
2. 旧版 `server.py` 将端口固定为 8787。隔离验证可参考 `tests/baseline.py` 中的 `legacy`，向旧版 `core.serve` 传入空闲回环端口。不要直接在现有后台旁运行旧版 BAT，也不要套用 Rust 的 `--port` 参数。
3. 完成隔离验证并按上节退出原后台后，使用**解压目录内**的 `启动Strata配置启动器.bat` 启动旧版。验证配置兼容性与访问地址。保留切换前备份，方便恢复。

## 验证范围

在独立源码副本中按任务选用测试。先用 `cargo build --release --locked --manifest-path desktop/Cargo.toml` 构建目标版本，或放入已核对过的同版 Release 程序。Python 用于测试驱动与旧版对照。

| 测试命令 | 覆盖范围与限制 |
| --- | --- |
| `python -B tests/engine_native.py --ui` | 临时副本上的页面发布、回退、关闭、重开和前端异常退出。通过模拟引擎验证流式连接连续性，不测真实推理 |
| `python -B tests/tray.py` | 用 Windows 消息触发托盘左键，检查关闭、重新打开和窗口尺寸 |
| `python -B tests/webview.py` | 单次实例开启回环调试，将根目录设计稿放入临时正式位置 |
| `python -B tests/smoke.py --native` | 临时参数、配置读写、桌面及窄屏网页。依赖旧 Python 模块 |
| `python -B tests/engine_native.py --isolated` | 模拟 Control、Desktop、RAM 底座与 DLL 重载，仅操作测试进程 |
| `python -B tests/network_native.py` | 模拟 Tailscale 客户端。加 `--lan` 会真实开启临时局域网监听，需单独授权 |
| `python -B tests/compare.py`、`python -B tests/desktop_sync.py` | 旧版对照与配置同步，依赖旧环境和本机路径。缺少旧版扩展时在副本中用 `build.cmd` 构建 |

注意：`smoke.py --native`、`tray.py` 和 `lifecycle.py` 默认没有复制正式页面。要验证本次发布，在测试副本中确保临时 EXE 旁有 `frontend/index.html`，并比对 `GET /` 的响应字节。否则可能仅测到内嵌页面。性能复测详见 [PERFORMANCE.md](PERFORMANCE.md)。
