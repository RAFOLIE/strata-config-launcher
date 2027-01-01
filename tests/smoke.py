"""Isolated browser and HTTP checks. No engine launch or writes to user profiles."""
import subprocess, json, shutil, socket, sys, tempfile, threading, time
from pathlib import Path
from urllib.request import urlopen, Request
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unittest.mock import patch

# Add a synthetic parameter in memory only. Neither the real schema nor engine is modified.
original_schema = (ROOT/'parameters.json').read_text(encoding='utf8')
test_field = dict(key='test_limit',group='context',label='Test limit',tip='Test only')
test_schema = json.dumps(json.loads(original_schema)+[test_field])
read_text = Path.read_text
def read_fixture(path,*args,**kwargs):
    if path == ROOT/'parameters.json':
        return test_schema
    return read_text(path,*args,**kwargs)

with patch.object(Path,'read_text',read_fixture):
    import server

with socket.socket() as sock:
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
url = f'http://127.0.0.1:{port}'

def api(path, data=None, method='GET'):
    body = json.dumps(data).encode() if data is not None else None
    with urlopen(Request(url + '/api/' + path, body, method=method,
                         headers={'Content-Type':'application/json'}), timeout=15) as response:
        return json.load(response)

with tempfile.TemporaryDirectory() as tmp:
    for attr in ('PROFILES_PATH','PROFILE_FOLDERS_PATH','UI_STATE_PATH','SCAN_DIRS_PATH'):
        original = getattr(server, attr)
        dest = Path(tmp) / original.name
        if original.exists():
            shutil.copyfile(original, dest)
        setattr(server, attr, dest)
    page = (ROOT/'index.html').read_text(encoding='utf8')
    native='--native' in sys.argv
    if native:
        exe=Path(tmp)/'StrataLauncher.exe'
        shutil.copyfile(ROOT/'desktop/target/release/StrataLauncher.exe',exe)
        (Path(tmp)/'parameters.json').write_text(test_schema)
        (Path(tmp)/'config').mkdir()
        for f in Path(tmp).glob('*.json'):
            if f.name!='parameters.json':shutil.copyfile(f,Path(tmp)/'config'/f.name)
        proc=subprocess.Popen([exe,'--headless','--port',str(port)],cwd=tmp)
    worker = threading.Thread(target=server.core.serve,args=(port,page,server.SCHEMA,server.dispatch),daemon=True)
    if not native:worker.start()
    try:
        for _ in range(30):
            try:
                assert api('health')['backend']=='rust'
                break
            except OSError:
                time.sleep(.05)
        fields = api('parameters')
        saved = api('profiles')['profiles']
        for profile in saved:
            assert api('preview',profile,'POST')['args']==server.build_cli_args(profile)
        print(len(saved),'profiles',len(fields),'fields')
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel='msedge')
            p=browser.new_page()
            p.set_default_timeout(7000)
            errors=[]
            p.on('pageerror',lambda e: errors.append(str(e)))
            p.goto(url)
            p.wait_for_selector('#engineSelect option',state='attached')
            for w in [1318,820,390,320]:
                p.set_viewport_size(dict(width=w,height=860))
                for tab in p.locator('nav [aria-pressed]').all():
                    tab.click()
                    assert p.evaluate('document.documentElement.scrollWidth<=innerWidth'),w
            p.click('nav [title="性能调优"]')
            p.select_option('#sel_p_prefill','__custom__')
            p.fill('#p_prefill','4567')
            p.fill('#p_test_limit','32')
            assert p.locator('label[for=p_test_limit] .help-tip').count()==1
            p.click('nav [title="高级参数"]')
            p.click('.command-preview summary')
            p.wait_for_function("document.querySelector('#cmdPreview').textContent.includes('--prefill 4567')")
            assert '--test-limit 32' in p.inner_text('#cmdPreview')
            assert p.evaluate("!document.querySelector('#p_api_key').value || !document.body.innerText.includes(document.querySelector('#p_api_key').value)")
            p.once('dialog',lambda prompt: prompt.accept('temporary-roundtrip'))
            with p.expect_response(lambda r:r.url.endswith('/api/profiles') and r.request.method=='POST') as resp:
                p.click('#btnSaveAs')
            created=resp.value.json()['profile']
            assert created['params']['test_limit']=='32'
            p.reload()
            p.wait_for_function("document.querySelector('#p_test_limit')?.value === '32'")
            p.fill('#findSetting','test-limit')
            p.click('#matches button')
            assert p.evaluate("document.activeElement.id")=='p_test_limit'
            api('profiles/'+created['id'],None,'DELETE')
            assert not errors,errors
            browser.close()
        assert api('preview',{'params':{'test_limit':'32'}},'POST')['args']==['--test-limit','32']
        fid = api('profile-folders', {'name':'test-folder'}, 'POST')['folder']['id']
        folder = 'profile-folders/'+fid
        assert not api(folder, {'open':False}, 'PATCH')['folder']['open']
        assert api(folder, {'name':'test-name'}, 'PATCH')['folder']['name']=='test-name'
        record = api('profiles',dict(folder_id=fid,name='smoke',params={'prefill':'4567'}),'POST')['profile']
        assert record['folder_id']==fid
        ungrouped=api(folder, None, 'DELETE')['profiles']
        assert not next(x for x in ungrouped if x['id']==record['id']).get('folder_id')
        api('ui-state',{'theme':'light'},'PATCH')
        assert api('state')['ui_state']['theme']=='light'
        key = 'profiles/'+record['id']
        assert api(key,dict(record,name='changed'),'PUT')['profile']['name']=='changed'
        api(key,{'name':'renamed'},'PATCH')
        assert any(x['name']=='renamed' for x in api('profiles')['profiles'])
        api(key,{},'DELETE')
        assert len(api('profiles')['profiles'])==len(saved)
        print('REST and browser OK')
    finally:
        if native:
            try:
                if proc.poll() is None:api('shutdown',{},'POST')
                assert proc.wait(6)==0
            finally:
                if proc.poll() is None:proc.kill()
        elif worker.is_alive():
            api('shutdown',{},'POST')
            worker.join(5)
            assert not worker.is_alive()
