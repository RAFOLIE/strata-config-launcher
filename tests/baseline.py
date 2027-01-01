"""Old launcher + dedicated fresh Chrome window. Only test-owned processes are measured."""
from pathlib import Path
import tempfile,os,sys,json,shutil,time,subprocess,zipfile,socket,statistics,ctypes as c
from lifecycle import samples,until,opener,psutil,root,user,gpu,urllib

def legacy(tmp,port):
    sys.path.insert(0,tmp)
    import server
    server.core.serve(int(port),Path(tmp,'index.html').read_text(encoding='utf8'),server.SCHEMA,server.dispatch)

def run():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base=Path(tmp)
        with zipfile.ZipFile(root.parent/'ada-exe-before-wry.zip') as backup:
            for name in backup.namelist():
                if name in ('server.py','launcher_core.pyd','parameters.json','index.html') or name.startswith('config/'):
                    backup.extract(name,base)
        with socket.socket() as s:
            s.bind(('127.0.0.1',0))
            port=s.getsockname()[1]
        url=f'http://127.0.0.1:{port}/'
        server=subprocess.Popen([sys.executable,'-B',str(Path(__file__).resolve()),tmp,str(port)],cwd=base)
        try:
            def up():
                try:return opener.open(url+'api/health',timeout=2).status==200
                except OSError:return False
            until(up)
            chrome=subprocess.Popen([r'C:\Program Files\Google\Chrome\Application\chrome.exe','--user-data-dir='+str(base/'chrome'),'--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-sync','--disable-background-mode','--window-size=1100,760','--app='+url])
            try:
                proc=psutil.Process(server.pid)
                browser=psutil.Process(chrome.pid)
                time.sleep(60)
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(2) as pool:
                    results=list(pool.map(lambda p:samples(p,30),[proc,browser]))
                print('legacy server and Chrome means',*[v['mean_mb'] for v in results],flush=True)
                results[1]['gpu']=gpu(browser)
            finally:
                @c.WINFUNCTYPE(c.c_bool,c.c_void_p,c.c_void_p)
                def close(h,_):
                    owner=c.c_uint()
                    user.GetWindowThreadProcessId(h,c.byref(owner))
                    if owner.value==chrome.pid and user.IsWindowVisible(h):user.PostMessageW(h,16,0,0)
                    return True
                user.EnumWindows(close,0)
                try:chrome.wait(12)
                except subprocess.TimeoutExpired:chrome.terminate();chrome.wait()
            return results
        finally:
            try:
                with opener.open(urllib.request.Request(url+'api/shutdown',b'{}'),timeout=3):pass
                server.wait(8)
            finally:
                if server.poll() is None:server.terminate();server.wait()
if __name__=='__main__':
    if len(sys.argv)>1:legacy(*sys.argv[1:])
    else:
        for i in range(3):
            (root/'desktop'/f'legacy{i+1}.json').write_text(json.dumps(run(),indent=2))
