# Strata配置启动器

轻量级本地 Web 控制台（零第三方依赖，仅使用 Python 标准库），用于统一管理 **Strata** 引擎版本、模型库目录、运行参数与多套配置方案。

## 核心功能

- **双模式启动**
  - **直接启动引擎**：直接拉起指定的 `strata.exe --serve`，适合本地测试与独立运行。
  - **从桌面版启动（支持原地热切换）**：对接官方 Strata Desktop 本地接口（自动探测 `node.exe` 动态端口，回退 `http://127.0.0.1:47831`）。当桌面版已打开且连好远程隧道（如 Cloudflare Quick Tunnel）时，切换模型**不会关闭桌面版、不会中断隧道长链接**，自动执行：
    1. 卸载当前已加载的模型
    2. 动态匹配对应模型的 `strata-*.json`（自动生成 `.launcher.bak` 备份）
    3. 在桌面版内部直接加载新模型
- **多目录模型库扫描**
  - 在「管理模型库目录」中添加/移除多个模型文件夹，自动互斥分类「主模型 GGUF」「PLE / Engram GGUF」「模型包目录 (Pack)」。
- **关联资产锁定（记住开关状态）**
  - 选中主模型后，PLE / Pack / Dense 等关联项默认锁定并过滤为同量化家族；点开标签旁的 `🔒 已锁定` 按钮即可解锁混搭（例如 Q4 主模型搭配 BF16 Engram），状态写入 `localStorage`，重启电脑后自动保留。
- **配置档案与同步**
  - 支持保存/另存/删除多套配置方案（`profiles.json`），或一键同步写入官方 Strata Desktop 配置文件。

## 快速开始

1. 确保已安装 Python 3（已加入 `PATH`）。
2. 双击运行 **`启动Strata配置启动器.bat`**，或执行：
   ```bash
   python server.py
   ```
3. 浏览器会自动打开 `http://127.0.0.1:8787/`。

## 常用环境变量（可选）

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `STRATA_ROOT` | Strata AppData 根目录 | `%USERPROFILE%\AppData\Local\Strata` |
| `STRATA_DESKTOP_EXE` | 官方桌面版可执行文件路径 | 自动探测或回退到 `Strata.lnk` |
| `STRATA_HOST_PORT` | Strata Desktop 本地控制接口回退端口 | `47831` |
| `STRATA_TELEMETRY_DIR` | 可选：`v12_telemetry.py` 所在目录（不设时自动回退到 `nvidia-smi` 实时快照） | 空 |
| `STRATA_EXTRA_ENGINE_DIRS` | 额外引擎扫描目录（分号分隔） | 空 |

## 打包与隐私说明

- `profiles.json`、`scan_dirs.json`、`logs/`、`*.bak` 已加入 `.gitignore`，不会上传个人本机路径或运行日志。
- 可参考 `scan_dirs.example.json` 配置自己的模型库目录。

## 版本

- **v1.0.1** — 自动探测 Strata Desktop 动态本地端口（默认回退 `47831`）、冷启动/重启自动加载模型、`config/` 目录配置持久化（`profiles.json` / `scan_dirs.json` / `ui_state.json`）、`pythonw` 后台无控制台运行与网页「关闭启动器」按钮、消除 `CREATE_NO_WINDOW` 弹窗闪烁，并新增「监控与调参」标签页（实时 GPU 状态、历史推理遥测汇总、区分热生效/需重载的 GM 调参面板与校准预设载入）。
- **v1.0.0** — 首个正式版本（更名为 Strata配置启动器，支持桌面版内部热切换、多目录模型扫描与关联锁定记忆）。
