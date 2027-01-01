"""Exercise the standalone executable with private loopback ports and a fake Control service."""
from pathlib import Path
import os,sys,shutil,tempfile,subprocess,socket,time,json,urllib.request,urllib.error,psutil
root=Path(__file__).resolve().parents[1]
def address():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0))
        return s.getsockname()[1]

with tempfile.TemporaryDirectory() as td:
    base=Path(td)
    service=base/'control'/'serve'
    service.mkdir(parents=True)
    (service/'__init__.py').touch()
    (service/'server.py').write_text('''
import json,sys,os,subprocess
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
port=int(sys.argv[sys.argv.index('--port')+1])
assert json.loads(Path(sys.argv[sys.argv.index('--config')+1]).read_text())['port']==port
assert os.environ['TEST_CONTROL']=='yes'
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        assert self.path=='/admin/reload'
        assert self.headers['Authorization']=='Bearer fixture-only'
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"ok","gen":2}')
    def do_GET(self):
        if self.path=='/stream':
            import time
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'first\\n')
            self.wfile.flush()
            for _ in range(600):
                if (Path(__file__).resolve().parents[2]/'resume').exists():break
                time.sleep(.1)
            self.wfile.write(b'last\\n')
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"loaded":true}')
server=ThreadingHTTPServer(('127.0.0.1',port),Handler)
print('ready',flush=True)
server.serve_forever()
''')
    python=base/'control/python/python.exe'
    python.parent.mkdir()
    shutil.copyfile(sys.executable,python)
    for dll in Path(sys.executable).parent.glob('*.dll'):shutil.copyfile(dll,python.parent/dll.name)
    exe=base/'StrataLauncher.exe'
    shutil.copyfile(root/'desktop/target/release'/exe.name,exe)
    shutil.copyfile(root/'parameters.json',base/'parameters.json')
    subprocess.check_call(['rustc','--edition=2024',str(root/'tests/mock_holder.rs'),'-o',str(python.parent/'strata-substrate.exe')],cwd=base)
    port=address()
    env=dict(os.environ,STRATA_ROOT=str(base/'data'),STRATA_DESKTOP_EXE=str(base/'desktop.exe'),PYTHONHOME=sys.base_prefix)
    if '--isolated' in sys.argv:
        build=subprocess.check_output(['cargo','test','--release','--no-run','--offline','--manifest-path','desktop/Cargo.toml','--message-format=json'],cwd=root)
        bin_path=next(d['executable'] for d in map(json.loads,build.splitlines()) if d.get('executable') and d['target']['name']=='StrataLauncher')
        env['STRATA_TEST_SERVER']=str(port)
        proc=subprocess.Popen([bin_path,'--ignored','--exact','private_server'],cwd=base,env=env)
    else:
        proc=subprocess.Popen([exe,*([] if '--ui' in sys.argv else ['--headless']),'--port',str(port)],cwd=base,env=env)
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def api(endpoint,data=None,code=200):
        req=urllib.request.Request(f'http://127.0.0.1:{port}/api/{endpoint}',None if data is None else json.dumps(data).encode(),headers={'Content-Type':'application/json'})
        try:r=opener.open(req,timeout=10)
        except urllib.error.HTTPError as e:r=e
        v=json.load(r)
        assert r.code==code,(r.code,v.get('error'))
        return v
    try:
        for i in range(40):
            try:api('health');break
            except OSError:time.sleep(.1)
        payload=dict(exe=str(python),params={},api_key='fixture-only',compat_share_port_enabled='--compat' in sys.argv,env_text='TEST_CONTROL=yes')
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1',47831 if '--compat' in sys.argv else 0))
            occupied.listen()
            target=occupied.getsockname()[1]
            payload.update(port=target)
            check=api(f'launch-precheck?port={target}&compat_port=0')
            assert check['has_conflict'] and any(o['pid']==os.getpid() for c in check['port_conflicts'] for o in c['owners'])
            assert api('launch',payload,409)['conflict']
            print('conflict detected; test socket retained')
        pre=api(f'launch-precheck?port={target}&compat_port=0')
        if pre['has_conflict']:print(pre['items']);raise RuntimeError('live engine detected; no force close attempted')
        if '--compat' in sys.argv:
            assert '--ui' in sys.argv and not api(f'launch-precheck?port={target}&compat_port=1')['has_conflict']
        st=api('launch',payload)
        assert st['running'] and 'fixture-only' not in st['command']
        child=psutil.Process(st['pid'])
        assert Path(child.exe()).resolve()==python.resolve()
        for _ in range(30):
            status=api('logs')
            if status['status']['phase']=='ready':break
            time.sleep(.1)
        assert status['status']['api_ready'] and 'ready' in status['log']
        if '--ui' in sys.argv:
            from ui_split import verify
            verify(base,exe,port,target,proc,api,child,'--compat' in sys.argv)
            assert api('stop',{})['stopped']
            sys.exit(0)
        for source in ('manual','ai'):
            assert api('reload-runtime',dict(source=source))['gen']==2
            reload=api('logs')['reload']
            assert reload['source']==source and 0<reload['remaining_ms']<=6000
        data=dict(pack=str(base),exe=str(python))
        holder=psutil.Process(api('substrate',dict(**data,action='start',source='ai'))['pid'])
        status_url='substrate?'+urllib.parse.urlencode(data)
        for _ in range(30):
            if api(status_url)['status']=='ready':break
            time.sleep(.05)
        assert api(status_url)['source']=='ai'
        assert api('stop',{})['stopped']
        assert holder.is_running()
        assert api('substrate',dict(**data,action='stop'))['ok']
        holder.wait(3)
        assert api(status_url)['status']=='absent'
        print('reload origin and independent RAM lifecycle OK')
        assert not api('logs')['status']['running']
        assert not child.is_running()
        print('isolated launch, health, log, stop OK')
        if '--isolated' in sys.argv:
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
            import threading
            events=[]
            class FakeDesktop(BaseHTTPRequestHandler):
                def log_message(self,*args): pass
                def reply(self,body):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps(body).encode())
                def do_GET(self):
                    self.reply(dict(instances=[dict(id='local',model='fixture',port=target)],operation=dict(id='previous')))
                def do_POST(self):
                    events.append(self.path)
                    body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    if self.path.endswith('/operations'):
                        assert body==dict(kind='load',args=dict(model='fixture'))
                    self.reply(dict(id='job',kind='load',state='running',model='fixture'))
            with ThreadingHTTPServer(('127.0.0.1',0),FakeDesktop) as mock:
                (base/'data/install').mkdir(parents=True,exist_ok=True)
                (base/'data/shell-prefs.json').write_text(json.dumps(dict(port=mock.server_port)))
                (base/'data/install/strata-fixture.json').write_text('{"port":8080,"args":[]}')
                threading.Thread(target=mock.serve_forever,daemon=True).start()
                try:
                    assert api('desktop-status')['host_port']==mock.server_port
                    swap=api('launch-desktop',dict(payload,hotswap=True,params=dict(pack=str(base/'fixture'))))
                    assert swap['desktop_kept_alive'] and swap['job']['id']=='job'
                    assert events==['/api/native/operations/previous/cancel','/api/native/instances/local/unload','/api/native/operations']
                    print('mock desktop cancel/unload/sync/load OK')
                finally:mock.shutdown()
    finally:
        for c in psutil.Process(proc.pid).children(recursive=True):
            if Path(c.exe()).is_relative_to(base):c.kill();c.wait(3)
        if proc.poll() is None:
            try:api('shutdown',{});proc.wait(6)
            finally:
                if proc.poll() is None:proc.kill();proc.wait()
