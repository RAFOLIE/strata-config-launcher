"""Read original model settings, compare writes in separate disposable installation copies."""
import tempfile,json,os,shutil,sys,subprocess,urllib.request,urllib.error,time,socket
from pathlib import Path
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
import server
with tempfile.TemporaryDirectory() as td:
    base=Path(td)
    with socket.socket() as s:
        s.bind(('127.0.0.1',0))
        port=s.getsockname()[1]
    exe=base/'StrataLauncher.exe'
    shutil.copyfile(root/'desktop/target/release'/exe.name,exe)
    shutil.copyfile(root/'parameters.json',base/'parameters.json')
    shutil.copytree(root/'config',base/'config')
    old=server.STRATA_ROOT
    server.STRATA_ROOT=base/'install-fixture'
    server.STRATA_INSTALL_DIR=server.STRATA_ROOT/'install'
    server.STRATA_INSTALL_DIR.mkdir(parents=True)
    server.STRATA_INSTALL_CFG=server.STRATA_INSTALL_DIR/server.STRATA_INSTALL_CFG.name
    server.ACTIVE_CONTROL_JSON=server.STRATA_ROOT/'components/control/active.json'
    shutil.copyfile(old/'shell-prefs.json',server.STRATA_ROOT/'shell-prefs.json') if (old/'shell-prefs.json').is_file() else None
    server.PROFILES_PATH=base/'config/profiles.json'
    server.PROFILE_FOLDERS_PATH=base/'config/profile_folders.json'
    profiles,_=server.load_profile_layout()
    app=subprocess.Popen([exe,'--headless','--port',str(port)],cwd=base,env=dict(os.environ,STRATA_ROOT=str(server.STRATA_ROOT)))
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def request(path,b=None):
        with opener.open(urllib.request.Request(f'http://127.0.0.1:{port}/api/'+path,None if b is None else json.dumps(b).encode(),headers={'Content-Type':'application/json'})) as r:return json.load(r)
    try:
        for i in range(50):
            try:request('health');break
            except OSError:time.sleep(.1)
        for profile in profiles:
            settings=server.STRATA_INSTALL_CFG
            original=json.dumps({'args':['--foo'],'port':47831,'env':{'TEST':'1'},'vision':{},'args_written':['--old']})
            settings.write_text(original)
            expected=server.apply_to_strata_config(profile)
            before=json.loads(settings.read_text())
            settings.write_text(original)
            result=request('apply-strata-config',profile)
            assert result["model_id"]==expected["model_id"] and all(Path(result[k])==Path(expected[k]) for k in ("updated","backup"))
            assert Path(result['backup']).read_text()==original
            after=json.loads(settings.read_text())
            assert before==after,[k for k in before.keys()|after.keys() if before.get(k)!=after.get(k)]
        print('Desktop sync and backup matched',len(profiles),'profiles')
        data=request('telemetry')
        print('GPU query:', 'name' in data['gpu'])
        assert request('launcher/lan')['enabled']==False
        for kind in ['lan','tailscale']:
            req=urllib.request.Request(f'http://127.0.0.1:{port}/api/launcher/'+kind,b'{"enabled":true}',method='PUT',headers={'Content-Type':'application/json','Origin':'http://invalid.example'})
            try:opener.open(req);raise AssertionError(kind)
            except urllib.error.HTTPError as e:assert e.code==403
        print('Remote change rejection OK')
    finally:
        if app.poll() is None:
            try:request('shutdown',{});app.wait(5)
            finally:
                if app.poll() is None:app.kill();app.wait()
