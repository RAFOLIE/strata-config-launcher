"""Publish only measurements matching the executable being packaged."""
from pathlib import Path
from statistics import mean
import json,hashlib
root=Path(__file__).resolve().parents[1]
folder=root/'desktop'
exe=folder/'target/release/StrataLauncher.exe'
digest=hashlib.sha256(exe.read_bytes()).hexdigest()
def load(name):return json.loads((folder/name).read_text())
def avg(rows,key):return mean(v[key] for v in rows)
legacy=[load(f'legacy{i}.json') for i in range(1,4)]
trials=[]
for source in sorted([*folder.glob('verified?.json'),*folder.glob('full?.json')]):
    result=load(source.name)
    if result['sha256']==digest:trials.append((source,result))
assert len(trials)>=3,f'{len(trials)} matching trials'
trials.sort(key=lambda t:-len(t[1]['cycles']))
trials=trials[:3]
cycles=trials[0][1]['cycles']
assert len(cycles)>=30 and all(r['containers']==0 for r in cycles)
for path,trial in trials:
    for stage,cap in [('idle',20),('open',120)]:
        record=trial[stage]
        assert record['seconds']>=(300 if stage=='idle' else 30)
        assert record['mean_mb']<cap and record['peak_mb']<cap,(path,stage,record['peak_mb'])
        assert record['rows'] and all('StrataLauncher.exe' in r['processes'] for r in record['rows'])
    assert all(r['processes']==['StrataLauncher.exe'] for r in trial['idle']['rows']+trial['cycles'])
    assert all(any('webview2' in p.lower() for p in r['processes']) for r in trial['open']['rows'])
    assert trial['idle']['cpu_pct']<.1
old=mean(sum(d['mean_mb'] for d in pair) for pair in legacy)
new=mean(v['open']['mean_mb'] for _,v in trials)
idle=mean(v['idle']['mean_mb'] for _,v in trials)
table=[]
for i,((path,v),pair) in enumerate(zip(trials,legacy),1):
    a=v['open'];b=v['idle']
    gpu=v['gpu']['DedicatedUsage']/1e6
    table.append(f"| {i} | {sum(r['mean_mb'] for r in pair):.2f} | {a['mean_mb']:.2f} | {a['peak_mb']:.2f} | {avg(a['rows'],'commit_mb'):.2f} | {b['mean_mb']:.2f} | {b['peak_mb']:.2f} | {avg(b['rows'],'commit_mb'):.2f} | {b['cpu_pct']:.5f}% | {gpu:.2f} |")
headless=load("headless.json")
assert headless['sha256']==digest and headless['seconds']>=300
assert headless['peak_mb']<20 and headless['cpu_pct']<.1
report=f"""# Strata Launcher 实测

Release 构建 SHA-256 为 `{digest}`，大小 {exe.stat().st_size/1e6:.2f} MB。

三轮平均私有工作集从旧版 {old:.2f} MB 降至 {new:.2f} MB，减少 {(1-new/old)*100:.1f}%。关闭界面并保留托盘及管理服务后平均 {idle:.2f} MB。

| 轮次 | 旧版打开 | 新版打开 | 打开峰值 | 打开私有提交 | 后台 | 后台峰值 | 后台私有提交 | 后台 CPU | 打开专用显存 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
{chr(10).join(table)}

内存及显存单位为十进制 MB。内存目标按进程树私有工作集判断，私有提交量单列。窗口 1100 × 760 逻辑像素，使用临时用户目录和配置副本。旧版为迁移前备份的 Python 服务及专用 Chrome 应用窗口，新版为 Rust 服务及 Wry 窗口。未计入独立推理服务、模型权重或 RAM 底座。Chrome 已经常驻时的单标签增量可能不同。

打开后等待 60 秒，接下来 30 秒每 5 秒采样。窗口关闭并确认子进程退出后等待至少 5 秒，连续采样 300 秒。CPU 取整机总逻辑核心口径的进程 CPU 时间差。峰值为采样点中的最大值。显存为 Windows GPU 进程计数器单次快照。数据仅代表本机。

## 无界面运行

单独测试 `--headless` 300 秒，平均 {headless['mean_mb']:.2f} MB，峰值 {headless['peak_mb']:.2f} MB，整机 CPU 平均 {headless['cpu_pct']:.5f}%。全程没有 WebView2 子进程，也没有创建浏览器数据目录。

## 窗口循环

连续 {len(cycles)} 次开关，每次确认新窗口仅有一个 Wry 子窗口，关闭后 WebView2 进程及 Wry 子窗口均为零，管理接口仍可响应。关闭后工作集最小 {min(x['private_mb'] for x in cycles):.2f} MB，最大 {max(x['private_mb'] for x in cycles):.2f} MB。每 5 次均值依次为 {', '.join(f"{avg(cycles[i:i+5],'private_mb'):.2f}" for i in range(0,len(cycles),5))} MB。有限次数的测试无法证明长期运行绝无泄漏。

## 复测

运行 `python -B tests/lifecycle.py --full --cycles` 和 `python -B tests/headless.py`。旧版基准测试 `tests/baseline.py` 需要迁移前 ZIP、Chrome 和旧环境。测试脚本依赖独立于产品的 Python、psutil 和 PowerShell 7。测试会反复打开临时窗口。测量期间请勿手动关闭它们。
"""
(root/'docs').mkdir(exist_ok=True)
(root/'docs/PERFORMANCE.md').write_text(report,encoding='utf8')
print(report)
