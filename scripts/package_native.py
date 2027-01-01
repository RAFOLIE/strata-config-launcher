"""Package an already tested binary. Keep local data out of both ZIPs."""
from pathlib import Path
from zipfile import ZipFile,ZIP_DEFLATED
import hashlib,shutil,json
root=Path(__file__).resolve().parents[1]
dist=root/'dist'
dist.mkdir(exist_ok=True)
exe=root/'desktop/target/release/StrataLauncher.exe'
digest=hashlib.sha256(exe.read_bytes()).hexdigest()
report='docs/PERFORMANCE.md'
if digest not in (root/report).read_text(encoding='utf8'):
    raise SystemExit('Run the measurement audit for this EXE before packaging')
common=['启动Strata配置启动器.bat','发布前端.cmd','回滚前端.cmd','frontend/index.html','README.md','SKILL.md','AGENTS.md','parameters.json','docs/MIGRATION.md',report]
src=common+['VERSION','backups/original.html','index.html','src/lan.rs','desktop/Cargo.toml','desktop/Cargo.lock','desktop/build.rs','desktop/launcher.rc','desktop/StrataLauncher.ico','scripts/package_native.py']
src.extend(p.relative_to(root).as_posix() for p in (root/'desktop/src').glob('*') if p.suffix in ('.json','.rs','.js'))
src.extend(p.relative_to(root).as_posix() for p in (root/'tests').glob('*') if p.suffix in ('.py','.rs') and p.name!='probe.py')
src+=['Cargo.toml','Cargo.lock','src/parameters.rs','src/lib.rs','server.py','build.cmd']
for name,files in [('StrataLauncher-Windows-x64',common),('StrataLauncher-source',src)]:
    path=dist/(name+'.zip')
    with ZipFile(path,'w',ZIP_DEFLATED) as z:
        if files==common:z.write(root/"frontend/index.html","index.html")
        if files==common:z.write(exe,exe.name)
        for file in files:z.write(root/file,file)
    with ZipFile(path) as z:
        assert z.testzip() is None
        assert not any(k.startswith(('logs/','config/','WebView2/')) for k in z.namelist())
        if files==common:assert hashlib.sha256(z.read(exe.name)).hexdigest()==digest
    print(path,hashlib.sha256(path.read_bytes()).hexdigest())
records=[folder for folder in sorted((root/'desktop').glob('*.json')) if folder.stem in ('headless','legacy1','legacy2','legacy3','verified1','verified2','verified3','full2','full3')]
matched=[]
for path in records:
    d=json.loads(path.read_text())
    if isinstance(d,dict) and d.get('sha256')==digest:
        matched.append(path)
if matched:
    with ZipFile(dist/'StrataLauncher-measurements.zip','w',ZIP_DEFLATED) as z:
        for path in matched:
            z.write(path,path.name)
        z.write(root/report,'PERFORMANCE.md')
output=root/exe.name
if not output.exists():shutil.copyfile(exe,output)
assert hashlib.sha256(output.read_bytes()).hexdigest()==digest
