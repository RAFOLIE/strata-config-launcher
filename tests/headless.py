"""Measure a clean headless instance without changing any installed service."""
import subprocess,json,shutil,socket,tempfile,time,hashlib
from pathlib import Path
from lifecycle import root,psutil,samples,opener,urllib,until

with tempfile.TemporaryDirectory() as tmp:
    base=Path(tmp)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    exe=base/'StrataLauncher.exe'
    shutil.copyfile(root/'desktop/target/release'/exe.name,exe)
    shutil.copyfile(root/'parameters.json',base/'parameters.json')
    url=f'http://127.0.0.1:{port}/api/'
    app=subprocess.Popen([exe,'--headless','--port',str(port)],cwd=base)
    try:
        def up():
            try:return json.load(opener.open(url+'health',timeout=2))['backend']=='rust'
            except OSError:return False
        until(up)
        proc=psutil.Process(app.pid)
        assert not (base/'WebView2').exists()
        assert not proc.children()
        print('headless ready',flush=True)
        time.sleep(5)
        m=samples(proc,300)
        m['sha256']=hashlib.sha256(exe.read_bytes()).hexdigest()
        assert not (base/'WebView2').exists()
        assert all(x['processes']==[exe.name] for x in m['rows'])
        print(m['mean_mb'],m['cpu_pct'])
        (root/'desktop/headless.json').write_text(json.dumps(m,indent=2))
    finally:
        if app.poll() is None:
            try:
                opener.open(urllib.request.Request(url+'shutdown',b'{}'),timeout=3)
                app.wait(5)
            finally:
                if app.poll() is None:app.kill();app.wait()
