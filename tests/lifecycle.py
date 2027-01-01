"""Isolated native app lifecycle checks. No engine, remote network or profile changes."""
import hashlib,ctypes as c, json, shutil, socket, subprocess, tempfile, time, urllib.request, sys, os, statistics
from pathlib import Path
import psutil
root=Path(__file__).resolve().parents[1]
user=c.WinDLL('user32')
user.FindWindowW.restype=c.c_void_p
user.FindWindowW.argtypes=[c.c_wchar_p,c.c_wchar_p]
user.PostMessageW.argtypes=[c.c_void_p,c.c_uint,c.c_size_t,c.c_ssize_t]
user.IsWindowVisible.argtypes=[c.c_void_p]
user.GetWindowThreadProcessId.argtypes=[c.c_void_p,c.POINTER(c.c_uint)]
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))

def until(check,limit=18):
    end=time.monotonic()+limit
    while time.monotonic()<end:
        if result:=check():return result
        time.sleep(.15)
    raise RuntimeError('timeout: '+str(check))

def tree(proc):
    return [proc]+proc.children(recursive=True)

def metrics(proc):
    uss=commit=cpu=0
    names=[]
    for p in tree(proc):
        try:
            m=p.memory_full_info()
            t=p.cpu_times()
            cpu+=t.user+t.system
            uss+=m.uss
            commit+=m.private
            names.append(p.name())
        except psutil.NoSuchProcess:pass
    return dict(private_mb=round(uss/1e6,3),commit_mb=round(commit/1e6,3),cpu_s=cpu,processes=names)

def samples(proc,seconds):
    start=time.monotonic()
    rows=[metrics(proc)]
    while time.monotonic()-start<seconds:
        time.sleep(min(5,max(.01,seconds-(time.monotonic()-start))))
        rows.append(metrics(proc))
    duration=time.monotonic()-start
    return dict(rows=rows,seconds=duration,cpu_pct=100*(rows[-1]['cpu_s']-rows[0]['cpu_s'])/psutil.cpu_count()/duration,
                mean_mb=statistics.mean(r['private_mb'] for r in rows),peak_mb=max(r['private_mb'] for r in rows))

def gpu(proc):
    ids='|'.join(str(p.pid) for p in tree(proc))
    command="Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory | Where-Object { $_.Name -match '^pid_("+ids+")_' } | Select-Object DedicatedUsage,SharedUsage | ConvertTo-Json -Compress -AsArray"
    try:
        output=subprocess.check_output(['pwsh','-NoProfile','-Command',command],timeout=40,creationflags=subprocess.CREATE_NO_WINDOW)
        rows=json.loads(output or '[]')
        return {key:sum(r[key] for r in rows) for key in ['DedicatedUsage','SharedUsage']}
    except Exception as e:return {'error':str(e)}

def containers(handle):
    classes=[]
    @c.WINFUNCTYPE(c.c_bool,c.c_void_p,c.c_void_p)
    def observe(h,_):
        name=c.create_unicode_buffer(128)
        user.GetClassNameW(c.c_void_p(h),name,128)
        classes.append(name.value)
        return True
    user.EnumChildWindows(c.c_void_p(handle),observe,0)
    return classes.count("WRY_WEBVIEW")

def run(full=False,cycles=1):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base=Path(tmp)
        exe=base/'StrataLauncher.exe'
        shutil.copyfile(root/'desktop/target/release'/exe.name,exe)
        shutil.copyfile(root/'parameters.json',base/'parameters.json')
        shutil.copytree(root/'config',base/'config')
        with socket.socket() as s:
            s.bind(('127.0.0.1',0))
            port=s.getsockname()[1]
        cmd=[exe,'--port',str(port)]
        url=f'http://127.0.0.1:{port}/api/'
        app=subprocess.Popen(cmd,cwd=base)
        proc=psutil.Process(app.pid)
        def get(path):
            with opener.open(url+path,timeout=10) as r:return json.load(r)
        try:
            def find():
                assert app.poll() is None,app.returncode
                return user.FindWindowW(None,f'Strata Launcher · {port}')
            h=until(find)
            owner=c.c_uint()
            user.GetWindowThreadProcessId(h,c.byref(owner))
            assert psutil.Process(owner.value).ppid()==app.pid
            def visible():return user.IsWindowVisible(h) and any('webview2' in x.name().lower() for x in proc.children(recursive=True))
            until(visible)
            assert get('health')['backend']=='rust'
            time.sleep(60 if full else 4)
            results={'open':samples(proc,30 if full else 1),'cycles':[]}
            results['sha256']=hashlib.sha256(exe.read_bytes()).hexdigest()
            if full:results['gpu']=gpu(proc)
            print('open',results['open']['mean_mb'],results['open']['rows'][-1],flush=True)
            for i in range(cycles):
                if i:
                    subprocess.run(cmd,cwd=base,timeout=8,check=True)
                    h=until(lambda:user.FindWindowW(None,f"Strata Launcher · {port}"))
                    until(visible)
                    time.sleep(2)
                assert containers(h)==1,containers(h)
                before=proc.children(recursive=True)
                assert user.PostMessageW(h,16,0,0)
                until(lambda:not user.IsWindowVisible(h))
                until(lambda:not proc.children(recursive=True) and not any(p.is_running() for p in before))
                assert get('health')['backend']=='rust'
                time.sleep(1)
                assert containers(h)==0,containers(h)
                results['cycles'].append(dict(metrics(proc),containers=containers(h)))
                print('closed',i+1,results['cycles'][-1],flush=True)
            time.sleep(5)
            results['idle']=samples(proc,300 if full else 3)
            print('idle',results['idle']['mean_mb'],results['idle']['cpu_pct'],flush=True)
            return results
        finally:
            if app.poll() is None:
                try:
                    with opener.open(urllib.request.Request(url+'shutdown',b'{}'),timeout=4):pass
                    assert app.wait(10)==0
                finally:
                    if app.poll() is None:app.kill();app.wait()
if __name__=='__main__':
    full='--full' in sys.argv
    for n in range(1 if '--single' in sys.argv else (3 if full else 1)):
        result=run(full,30 if '--cycles' in sys.argv and not n else 2)
        name=('verified' if full else 'quick')+str(n+1)+'.json'
        (root/'desktop'/name).write_text(json.dumps(result,indent=2))
