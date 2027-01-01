"""Tailscale CLI fixture, no calls to the system Tailscale client."""
import sys,tempfile,subprocess,urllib.request,urllib.error,os,json,shutil
from pathlib import Path
from lifecycle import until,opener,root,socket
with tempfile.TemporaryDirectory() as td:
    base=Path(td)
    exe=base/'StrataLauncher.exe'
    shutil.copyfile(root/'desktop/target/release'/exe.name,exe)
    shutil.copyfile(root/'parameters.json',base/'parameters.json')
    subprocess.run(['rustc','--edition=2024',root/'tests/mock_tailscale.rs','-o',base/'tailscale.exe'],cwd=base,check=True)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    origin=f'http://127.0.0.1:{port}'
    env=dict(os.environ,PATH=td,STRATA_ROOT=str(base/'fixture'))
    client=subprocess.Popen([exe,'--headless','--port',str(port)],env=env,cwd=td)
    def req(path,enabled=None,code=200):
        obj=None if enabled is None else json.dumps({'enabled':enabled}).encode()
        r=urllib.request.Request(origin+'/api/'+path,obj,headers={'Origin':origin,'Content-Type':'application/json'},method='GET' if obj is None else 'PUT')
        try:response=opener.open(r,timeout=5)
        except urllib.error.HTTPError as e:response=e
        assert response.status==code,(response.status,code)
        return json.load(response)
    def ready():
        try:return req('health')
        except OSError:return False
    try:
        until(ready)
        path='launcher/tailscale'
        state=req('logs')['network']
        assert state['tailscale_dns']=='fixture.invalid'
        assert not req(path)['enabled']
        assert req(path,True)['urls']==[f'http://100.88.77.66:{port}/',f'http://fixture.invalid:{port}/']
        assert req(path)['enabled']
        assert not req(path,False)['enabled']
        rule=base/'mock-rule.json'
        for obj in [{'TCP':{str(port):{'TCPForward':'other'}}},{'AllowFunnel':{f'fixture.invalid:{port}':True}}]:
            rule.write_text(json.dumps(obj))
            assert 'error' in req(path,True,503)
            assert json.loads(rule.read_text())==obj
        if '--lan' in sys.argv:
            assert not req('launcher/lan')['enabled']
            try:
                lan=req('launcher/lan',True)
                assert lan['enabled'] and len(lan['key'])>=32
                url=lan['url']+'api/health'
                try:
                    opener.open(url,timeout=3)
                    raise AssertionError('unauthorized request was accepted')
                except urllib.error.HTTPError as e:assert e.code==401
                auth=urllib.request.Request(url,headers={'X-Launcher-Key':lan['key']})
                with opener.open(auth,timeout=3) as r:assert json.load(r)['backend']=='rust'
            finally:
                assert not req('launcher/lan',False)['enabled']
            print('LAN temporary-port enable, key enforcement, health and disable OK')
        print('isolated Tailscale enable, disable, URL, conflict and Funnel tests OK')
    finally:
        if client.poll() is None:
            try:
                with opener.open(urllib.request.Request(origin+'/api/shutdown',b'{}'),timeout=4):pass
                client.wait(8)
            finally:
                if client.poll() is None:client.kill();client.wait()
