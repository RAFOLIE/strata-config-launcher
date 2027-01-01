"""Inspect only the temporary Wry test instance, never the user's browser profile."""
import os, socket, shutil, subprocess, tempfile, time
from pathlib import Path
from playwright.sync_api import sync_playwright
from lifecycle import root,until,opener,urllib

def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        return sock.getsockname()[1]
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    base=Path(tmp)
    exe=base/'StrataLauncher.exe'
    shutil.copyfile(root/'desktop/target/release'/exe.name,exe)
    shutil.copyfile(root/'parameters.json',base/'parameters.json')
    shutil.copytree(root/'config',base/'config')
    (base/'frontend').mkdir()
    shutil.copyfile(root/'index.html',base/'frontend/index.html')
    web,debug=port(),port()
    url=f'http://127.0.0.1:{web}/'
    endpoint=f'http://127.0.0.1:{debug}'
    cmd=[exe,'--port',str(web)]
    app=subprocess.Popen(cmd,cwd=base,env=dict(os.environ,WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=f'--remote-debugging-port={debug} --remote-debugging-address=127.0.0.1'))
    try:
        def ready():
            try:return opener.open(endpoint+'/json/version',timeout=1).status==200
            except OSError:return False
        until(ready)
        with sync_playwright() as pw:
            client=pw.chromium.connect_over_cdp(endpoint)
            page=client.contexts[0].pages[0]
            page.set_default_timeout(12000)
            page.wait_for_url(url)
            page.wait_for_selector('#engineSelect option',state='attached')
            page.wait_for_selector('#dashboard')
            expanded = page.evaluate('innerWidth>1100')
            assert page.locator('#profilesToggle').get_attribute('aria-expanded')==str(expanded).lower()
            if expanded: page.click('#profilesToggle')
            page.click('nav [title="基础设置"]')
            token = page.locator('#p_api_key')
            assert token.get_attribute('type')=='text'
            assert token.get_attribute('autocomplete')=='off'
            assert token.evaluate("el=>getComputedStyle(el).webkitTextSecurity")=='disc'
            assert page.locator('input[type=password]').count()==0
            assert page.evaluate("!document.querySelector('#p_api_key').value || !document.body.innerText.includes(document.querySelector('#p_api_key').value)")
            pressed=page.locator('#themeToggle').get_attribute('aria-pressed')
            page.click('#themeToggle')
            assert page.locator('#themeToggle').get_attribute('aria-pressed')!=pressed
            page.click('#themeToggle')
            page.click('#profilesToggle')
            assert page.locator('#profilesPanel').is_visible()
            page.click('#profilesToggle')
            page.click('nav [title="高级参数"]')
            assert not page.locator('.command-preview').evaluate('el=>el.open')
            page.click('.command-preview summary')
            page.wait_for_function("document.querySelector('#cmdPreview').textContent.includes('--')")
            page.click('nav [title="性能调优"]')
            preset = page.locator('#sel_p_prefill')
            assert preset.is_visible()
            preset.select_option('8192')
            assert page.locator('#p_prefill').is_hidden()
            preset.select_option('__custom__')
            assert page.locator('#p_prefill').is_visible()
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            print('Wry WebView2 rendering and controls OK')
    finally:
        if app.poll() is None:
            try:
                with opener.open(urllib.request.Request(url+'api/shutdown',b'{}'),timeout=4):pass
                app.wait(10)
            finally:
                if app.poll() is None:app.kill();app.wait()
