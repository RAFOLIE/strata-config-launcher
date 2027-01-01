"""Run against a private launcher and test-only engine, never a user's profiles."""
import json, shutil, subprocess, time, ctypes as c
from pathlib import Path
import psutil
from lifecycle import root, user, until, opener
from playwright.sync_api import sync_playwright

def verify(base,exe,port,target,proc,api,child,compat):
    shutil.copytree(root/'frontend',base/'frontend')
    shutil.copyfile(root/'index.html',base/'index.html')
    url=f'http://127.0.0.1:{port}/'
    def read(path=''):
        return opener.open(url+path,timeout=4).read()
    original=read()
    assert original==(base/'frontend/index.html').read_bytes()
    draft=base/'index.html'
    draft.write_bytes(draft.read_bytes().replace(b'</body>',b'<!--draft--></body>'))
    assert b'draft-->' not in read()
    streams=[]
    try:
        for address in ([target,47832] if compat else [target]):
            stream=opener.open(f'http://127.0.0.1:{address}/stream',timeout=30)
            streams.append(stream)
            assert stream.readline()==b'first\n'
        assert api('shutdown',{},409)['error']
        with sync_playwright() as pw:
            browser=pw.chromium.launch(channel='msedge')
            page=browser.new_page()
            errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.set_default_timeout(5000)
            assert read('index.html')==read('preview/')==draft.read_bytes()
            with page.expect_response(url+'api/state') as result:
                page.goto(url+'preview/')
            assert result.value.json()['status']['pid']==child.pid
            page.wait_for_selector('#engineSelect option',state='attached')
            assert not errors,errors
            assert '预览' not in page.title() and 'Strata' in page.locator('.brand').inner_text()
            for width in [1280,390,320]:
                page.set_viewport_size({'width':width,'height':860})
                for tab in page.locator('nav [aria-pressed]').all():
                    tab.click()
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            assert page.evaluate("self.origin")==url[:-1]
            assert not errors,errors
            print('workspace connected to managed engine, all tabs OK',flush=True)
            live=browser.new_page()
            live.goto(url)
            live.wait_for_selector('#engineSelect option',state='attached')
            assert live.evaluate('self.origin')==url[:-1]
            assert read()==original
            for action,expected in [('publish',draft.read_bytes()),('rollback',original)]:
                subprocess.run([exe,'--'+action+'-ui','--quiet'],check=True,timeout=5)
                live.reload()
                assert read()==expected
                assert api('logs')['status']['pid']==child.pid
            assert list((base/'backups').glob('20*.html'))
            browser.close()
        title=f'Strata Launcher · {port}'
        for crash in [False,True]:
            hwnd=until(lambda:user.FindWindowW(None,title))
            pid=c.c_uint()
            user.GetWindowThreadProcessId(hwnd,c.byref(pid))
            client=psutil.Process(pid.value)
            assert client.ppid()==proc.pid and Path(client.exe())==exe
            until(lambda:user.IsWindowVisible(hwnd))
            if crash:client.kill()
            else:assert user.PostMessageW(hwnd,16,0,0)
            client.wait(10)
            assert api('logs')['status']['pid']==child.pid
            if not crash:subprocess.run([exe,'--port',str(port)],timeout=6,check=True)
        (base/'resume').touch()
        for stream in streams:assert stream.read()==b'last\n'
        print('publish, rollback, close, reopen, client kill, uninterrupted streams OK',len(streams),flush=True)
    finally:
        (base/'resume').touch()
        for stream in streams:stream.close()
