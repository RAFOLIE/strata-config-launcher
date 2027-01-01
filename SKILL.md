# 为 Strata 启动器添加引擎参数

适用于受托接入引擎参数的 AI。按 [AGENTS.md](AGENTS.md) 执行。**仅可修改根目录 [parameters.json](parameters.json) 中指定的记录，禁止修改界面风格和其他项目文件。** 所有测试在项目外完成，不接触真实服务和用户配置。

## 1. 先确认引擎支持

从目标版本的帮助、源码或用户提供的规格核对完整 CLI 标志、取值、默认行为和依赖条件。按 `key` 和实际标志查重。未写 `flag` 时，`demo_limit` 会生成 `--demo-limit`。同时检查是否存在别名、专用处理或重复的额外启动参数。

| 需求 | 最小改动 |
| --- | --- |
| 修改已有选项或提示 | 原位修改，保留原 key 和旧值语义 |
| 新增输入、下拉、开关或单条件参数 | 复用已有分组，添加一条记录 |
| 只试用一次某个标志 | 在临时副本的「高级 → 额外启动参数」验证，无需提交改动 |
| 引擎不支持，或需要新布局、文件选择器、版本判断、多条件联动、专用运行时字段 | 停止该项修改，按第 4 节报告缺口 |

## 2. 用一条记录描述普通参数

假设引擎支持 `--demo-limit 32`。以下虚构字段仅供示范，禁止提交。

```json
{"key":"demo_limit","group":"inference","order":90,"label":"数量上限","tip":"留空沿用引擎默认值"}
```

使用唯一的小写 snake_case 键、中文标签和组内未占用的非负整数 `order`。普通字段在「性能」页生成。Rust 支持以下三个 `group` 值。

| group | 新参数所在区域 |
| --- | --- |
| `context` | 上下文与显存 |
| `inference` | 推理加速 |
| `experts` | 专家路由与缓存 |

已有字段可能由正式页面的 `tuningGroups` 指定位置。例如 `expert_cache` 写在 `context`，实际显示在「专家路由与缓存」。未指定位置的新字段排在预设字段之后，按 `order` 排列。不要把页面内部的 `batch`、`sgf`、`io` 当作 JSON 分组，也不要为调整预设位置修改前端。通用命令参数按 JSON 数组顺序生成，保留无关记录的顺序和格式。

| 行为 | 按需添加的属性 | 参考 |
| --- | --- | --- |
| 固定选项 | `"options":[["","引擎默认"],["16","16"],["32","32"]]` | `kv` |
| 预设和自定义值 | `"options":[["","引擎默认"],["32","32"],["__custom__","自定义…"]],"custom":"输入数量"` | `prefill` |
| 仅开启时传无值标志 | `"switch":true`，不配 options | `vision` 的命令语义 |
| 显式传入 on 或 off | `"options":[["","引擎默认"],["on","开启"],["off","关闭"]]` | 普通下拉 |
| 仅在指定模式下传参 | `"when":["kv_mode","sgf"]` | `sgf_orbital` |
| 标志与 key 对应的名称不同 | `"flag":"--other-name"` | `mtp_path` |

- 选项由实际值和显示文字两个字符串组成。保留空值选项。缺失或空白的普通值不传参，字符串 `"0"` 有效。开关只接受布尔值，关闭时省略标志。
- `when` 引用已有 key，布尔条件使用 JSON 的 `true` 或 `false`。条件不满足时保留值并跳过传参。该属性不自动隐藏或禁用控件。
- 省略 group 仅用于已有手写控件 `p_<key>`。空 flag 禁止通用逻辑输出该标志。不要套用 N-gram、MTP 等专用转换。Rust 拒绝未知属性，勿添加 `default`、`min`、`max` 或 `type`。
- 复用控件、搜索、提示、配置读写与命令生成逻辑。不得嵌入 HTML、CSS 或脚本，不得额外编写控件、监听器、REST 路由或命令拼接代码。

## 3. 在临时副本验收

只验证命令时需要同版 `StrataLauncher.exe` 与改后的 `parameters.json`。**验证界面还必须复制 `frontend/index.html` 并保留目录结构。** 缺少正式页面时，启动器可能加载内嵌旧页面。用空白临时配置或自造样例，不复制用户的 `config/`、日志、凭证或 WebView2 数据。

以下 PowerShell 7 示例从项目根目录运行。将示例键、值、条件及预期参数替换为本次任务内容。示例只启动临时后台，不启动推理。使用空闲回环端口，确认监听进程属于测试副本后再发请求。不要在测试时双击根目录 HTML 或 BAT，两者均指向默认的 8787 端口。

```powershell
$dir = (New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid()))).FullName
Copy-Item -LiteralPath '.\StrataLauncher.exe', '.\parameters.json' -Destination $dir
New-Item -ItemType Directory -Path "$dir\frontend" | Out-Null
Copy-Item -LiteralPath '.\frontend\index.html' -Destination "$dir\frontend"
$socket = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$socket.Start()
$port = $socket.LocalEndpoint.Port
$socket.Stop()
$url = "http://127.0.0.1:$port"
$previous = $env:STRATA_ROOT
$test = $null
try {
    $env:STRATA_ROOT = "$dir\data"
    $test = Start-Process "$dir\StrataLauncher.exe" -ArgumentList '--headless','--port',$port -WorkingDirectory $dir -WindowStyle Hidden -PassThru
    for ($i = 0; $i -lt 30; $i++) {
        if ($test.HasExited) { throw '测试后台启动失败' }
        $listener = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $port -State Listen -OwningProcess $test.Id -ErrorAction SilentlyContinue
        if ($listener) { break }
        Start-Sleep -Milliseconds 150
    }
    if (!$listener) { throw '未确认测试端口' }
    $page = Invoke-WebRequest "$url/" -NoProxy
    if ($page.Content -cne [IO.File]::ReadAllText("$dir\frontend\index.html")) { throw '测试首页与正式文件不一致' }
    $schema = Invoke-RestMethod "$url/api/parameters" -NoProxy
    if ('demo_limit' -notin $schema.key) { throw '未加载目标参数' }
    foreach ($value in @($null, '', '0', '32')) {
        $params = @{}
        if ($null -ne $value) { $params.demo_limit = $value }
        $body = @{ params = $params } | ConvertTo-Json
        $reply = Invoke-RestMethod "$url/api/preview" -NoProxy -Method Post -ContentType 'application/json' -Body $body
        $expected = @()
        if ($value -ne $null -and $value.Length) { $expected = @('--demo-limit', $value) }
        if ((ConvertTo-Json -InputObject $reply.args -Compress) -cne (ConvertTo-Json -InputObject $expected -Compress)) { throw '参数列表不符' }
    }
    # 需要验证界面时，在此处暂停并访问 $url/，完成后再继续。
} finally {
    $env:STRATA_ROOT = $previous
    if ($test -and !$test.HasExited) { Stop-Process -InputObject $test }
}
```

- `POST /api/preview` 接收 `exe`、`params`、`extra_args`，返回 `args`。普通字段验证旧配置缺键、空值、零值及正常值。开关和条件分别验证两个分支。检查同一标志只出现一次。
- 界面测试先确认临时站点的 `/` 与复制的正式页内容一致，再检查搜索、提示、保存、重新加载和「高级 → 启动命令预览」。不要点击启动、同步、热更新或远程访问开关。完成后仅清理本次创建的临时副本。
- 后台启动时一次性读取参数定义。修改 JSON 后重新创建测试副本。刷新页面、重开窗口、引擎热更新和发布前端均不会重载参数定义。真实后台的生效时机交给用户安排。

## 4. 超出范围与交付

只读核对 `frontend/index.html` 的控件和分组、`desktop/src/parameters.rs` 的校验及命令生成、`desktop/src/runtime.rs` 的运行时转换。根目录 `index.html` 是设计稿，可能与正式页不同。无法用配置表达时，说明需要的行为、现有限制和受影响参数，禁止改动其他文件。

核对本次差异仅包含指定记录。交付写明修改的键、所在页面、验证输入与输出、未验证项及生效时机。预览通过只说明参数生成符合预期。不要输出密钥、带凭证的链接、完整命令、用户配置或环境变量。
