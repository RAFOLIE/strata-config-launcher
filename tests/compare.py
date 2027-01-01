"""Compare the new implementation with the previous engine without launching it."""
import os,sys,json,shutil,subprocess,tempfile
from pathlib import Path
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
import server
with tempfile.TemporaryDirectory() as folder:
    base=Path(folder)
    for attr in ('PROFILES_PATH','PROFILE_FOLDERS_PATH','SCAN_DIRS_PATH','UI_STATE_PATH'):
        src=getattr(server,attr)
        if src.is_file(): shutil.copyfile(src,base/src.name)
        setattr(server,attr,base/src.name)
    profiles,layout=server.load_profile_layout()
    server.LOG_DIR=base/'logs'
    server.LOG_DIR.mkdir()
    server.STANDALONE_CFG_PATH=server.LOG_DIR/'standalone-runtime.json'
    def runtime(p):
        try:return server.build_standalone_config(p,47831,'fixture')[0]
        except (FileNotFoundError, ValueError):return None
    expected=dict(runtime=[runtime(p) for p in profiles],profiles=profiles,profile_layout=layout,args=[server.build_cli_args(p) for p in profiles],
                  engines=server.scan_engines(),assets=server.scan_assets(),libs=server.discover_default_lib_dirs())
    subprocess.run(['cargo','test','--release','--manifest-path','desktop/Cargo.toml','--offline'],
        env=dict(os.environ,STRATA_FIXTURE=folder,STRATA_ROOT=str(server.STRATA_ROOT)),check=True,cwd=root)
    actual=json.loads((base/'actual.json').read_text())
    def diffs(a,b,path):
        if a==b:return
        if isinstance(a,dict) and isinstance(b,dict):
            for k in a.keys()|b.keys():
                yield from diffs(a.get(k),b.get(k),path+'/'+(k if len(k)<24 else 'path'))
        elif isinstance(a,list) and isinstance(b,list) and len(a)==len(b):
            for i,(x,y) in enumerate(zip(a,b)):yield from diffs(x,y,path+'/'+str(i))
        else:yield path
    changes=list(diffs(expected,actual,''))
    print(sum(bool(x) for x in expected['runtime']),'valid runtime configs')
    print(len(profiles),'profiles',len(expected['engines']),'engines',len(changes),'differences',changes[:15])
    assert not changes
