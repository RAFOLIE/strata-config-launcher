"""Verify native close, tray reactivation and persisted window bounds on a private process."""
import json,tempfile,socket,subprocess,shutil,time,ctypes as c
from pathlib import Path
from lifecycle import root,user,until,opener,urllib,containers
from ctypes.wintypes import RECT
user.GetClientRect.argtypes=[c.c_void_p,c.POINTER(RECT)]
user.SetWindowPos.argtypes=[c.c_void_p,c.c_void_p,c.c_int,c.c_int,c.c_int,c.c_int,c.c_uint]
def tray_for(pid):
    result=[]
    @c.WINFUNCTYPE(c.c_bool,c.c_void_p,c.c_void_p)
    def find(hwnd,_):
        owner=c.c_uint()
        user.GetWindowThreadProcessId(hwnd,c.byref(owner))
        if owner.value==pid:
            name=c.create_unicode_buffer(128)
            user.GetClassNameW(c.c_void_p(hwnd),name,128)
            if name.value=='tray_icon_app':result.append(hwnd)
        return True
    user.EnumWindows(find,0)
    return result[0] if result else None

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    base=Path(tmp)
    exe=base/'StrataLauncher.exe'
    shutil.copyfile(root/'desktop/target/release'/exe.name,exe)
    shutil.copyfile(root/'parameters.json',base/'parameters.json')
    with socket.socket() as s:
        s.bind(('127.0.0.1',0))
        port=s.getsockname()[1]
    url=f'http://127.0.0.1:{port}/api/'
    saved=None
    for i in range(2):
        app=subprocess.Popen([exe,'--port',str(port)],cwd=base)
        try:
            h=until(lambda:user.FindWindowW(None,f'Strata Launcher · {port}'))
            owner=c.c_uint()
            user.GetWindowThreadProcessId(h,c.byref(owner))
            assert owner.value and owner.value!=app.pid
            until(lambda: user.IsWindowVisible(h) and containers(h)==1)
            if not i:
                assert user.SetWindowPos(h,0,80,90,945,619,0x14)
                time.sleep(.5)
            rect=RECT()
            assert user.GetClientRect(h,c.byref(rect))
            if saved:
                assert (rect.right,rect.bottom)==saved
            else:saved=(rect.right,rect.bottom)
            assert user.PostMessageW(h,16,0,0)
            until(lambda: not user.IsWindowVisible(h) and not containers(h))
            assert json.load(opener.open(url+'health'))['backend']=='rust'
            tray=until(lambda:tray_for(app.pid))
            for click in (0x201,0x202):
                assert user.PostMessageW(tray,6002,0,click)
            h=until(lambda:user.FindWindowW(None,f"Strata Launcher · {port}"))
            until(lambda:user.IsWindowVisible(h) and containers(h)==1)
            print('tray reactivation OK',i,saved)
        finally:
            if app.poll() is None:
                try:
                    with opener.open(urllib.request.Request(url+'shutdown',b'{}'),timeout=4):pass
                    app.wait(10)
                finally:
                    if app.poll() is None:app.kill();app.wait()
        time.sleep(1)
