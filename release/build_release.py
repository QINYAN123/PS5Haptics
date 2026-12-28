"""在 PyInstaller 构建主程序与依赖安装器后生成发布目录和压缩包，不包含游戏 Mod。

  发布/PS5声音触感-v<ver>/
    PS5声音触感/            主程序，不含记录与个人配置
    依赖.exe                驱动安装器（需要管理员权限）
    依赖安装包/              usbip-win2、HidHide、ViGEmBus 官方安装包与许可证
    一键恢复手柄可见性.cmd/.ps1
    源码/                    GPL-3.0 源码
    使用说明.md
"""
import dis
import pathlib
import shutil
import sys
import zipfile

SRC = pathlib.Path(__file__).resolve().parent.parent          # PS5声音触感源码
TOP = SRC.parent
sys.path.insert(0, str(SRC))
import about                                                   # noqa: E402
VER = sys.argv[1] if __name__ == '__main__' and len(sys.argv) > 1 else about.VERSION
OUT = TOP / '发布' / f'PS5声音触感-v{VER}'
INSTALLERS = TOP / '发布' / '依赖安装包-原始'                 # downloaded official installers live here


def copytree(a, b, ignore=None):
    shutil.copytree(a, b, ignore=ignore, dirs_exist_ok=True)


def _read_bundle(exe):
    # 使用构建环境自带的归档读取器。只解码代码对象，不执行待发布程序。
    from PyInstaller.archive.readers import CArchiveReader
    archive = CArchiveReader(str(exe))
    pyz = archive.open_embedded_archive('PYZ.pyz')
    required = ('ds_endpoint_guard', 'ww_combat_haptics')
    missing = [name for name in required if name not in pyz.toc]
    for name in required:
        if name not in missing:
            pyz.extract(name)
    previous = None
    for op in dis.get_instructions(pyz.extract('about')):
        if op.opname == 'STORE_NAME' and op.argval == 'VERSION':
            if previous and previous.opname == 'LOAD_CONST' and isinstance(previous.argval, str):
                return previous.argval, missing
            break
        previous = op
    raise ValueError('无法确认 about.VERSION 常量')


def validate_dist(folder, version):
    exe = folder / 'PS5Haptics.exe'
    if not exe.is_file():
        raise RuntimeError('发布校验失败，缺少 dist/PS5Haptics/PS5Haptics.exe')
    try:
        embedded, missing = _read_bundle(exe)
    except Exception as exc:
        raise RuntimeError(f'无法读取 PS5Haptics.exe 的内嵌归档，请使用原 PyInstaller 构建环境检查：{exc}') from exc
    errors = []
    if embedded != version:
        errors.append(f'EXE 内嵌版本 {embedded} 与发布版本 {version} 不一致')
    if missing:
        errors.append('缺少模块 ' + ', '.join(missing))
    model = folder / '_internal' / 'models' / 'ww-mech-hud.npz'
    if (not model.is_file() or not zipfile.is_zipfile(model)
            or model.read_bytes() != (SRC / 'models' / model.name).read_bytes()):
        errors.append('models/ww-mech-hud.npz 缺失、损坏或与源码不一致')
    if errors:
        raise RuntimeError('发布校验失败：' + '，'.join(errors))


def main():
    dist = SRC / 'dist' / 'PS5Haptics'
    validate_dist(dist, VER)
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    app = OUT / 'PS5声音触感'
    copytree(dist, app,
             ignore=shutil.ignore_patterns('mods', 'traces', 'covers', 'config.json', 'event_fx*.json', 'selftest.log', 'last-error.txt', 'game_caps.json',
                                           'isolation-restore.json'))
    copytree(SRC / 'licenses', app / 'licenses')
    copytree(SRC / 'bin', app / 'bin')                                   # libVIIPER + VIIPERHost.exe + ViGEmClient
    shutil.copy2(SRC / 'LICENSE', app / 'LICENSE.txt')
    for p in ('Restore-Visibility.ps1',):
        if (SRC / p).exists():
            shutil.copy2(SRC / p, app / p)
    shutil.copy2(SRC / 'dist_deps' / '依赖.exe', OUT / '依赖.exe')
    shutil.copy2(SRC / 'dist_deps' / '依赖.exe', app / '依赖.exe')     # also inside: the update package alone can install drivers
    dep = OUT / '依赖安装包'; dep.mkdir()
    found = sorted(INSTALLERS.glob('*.exe')) if INSTALLERS.exists() else []
    for f in found:
        shutil.copy2(f, dep / f.name)
    for f in INSTALLERS.glob('*LICENSE*') if INSTALLERS.exists() else []:
        shutil.copy2(f, dep / f.name)
    # restore tool: DualSense only (the Betop patterns of the private build are not shipped)
    ps1 = (TOP / '一键恢复手柄可见性.ps1').read_text('utf-8-sig')
    ps1 = ps1.replace("'VID_20BC&PID_517[34]|VID_054C&PID_(0CE6|0DF2)'", "'VID_054C&PID_(0CE6|0DF2)'")
    ps1 = '\n'.join('# 异常退出后恢复被 HidHide 隐藏的 DualSense。'
                    if line.startswith('# Restores KP70C visibility') else line for line in ps1.split('\n'))
    (OUT / '一键恢复手柄可见性.ps1').write_text(ps1, 'utf-8-sig')
    shutil.copy2(TOP / '一键恢复手柄可见性.cmd', OUT / '一键恢复手柄可见性.cmd')
    shutil.copy2(SRC / 'release' / '使用说明.md', OUT / '使用说明.md')
    # GPL-3.0 source
    s = OUT / '源码'; s.mkdir()
    for f in SRC.iterdir():
        if f.is_file() and f.suffix in ('.py', '.spec', '.ps1') and not f.name.startswith(('diag_',)):
            shutil.copy2(f, s / f.name)
    (s / 'README.md').write_text(
        '# PS5 手柄 · 声音触感 - 源码（MIT；viiper_host/ 为 GPL-3.0）\n\n'
        f'作者：{about.AUTHOR} · 哔哩哔哩 {about.BILIBILI_URL} · GitHub {about.GITHUB_URL}\n\n'
        '使用说明见上一级的「使用说明.md」。\n\n## 构建\n\n'
        '```\npython -m venv .venv\n.venv\\Scripts\\pip install -r requirements.txt\n'
        '.venv\\Scripts\\python -m PyInstaller --noconfirm PS5Haptics.spec\n'
        '.venv\\Scripts\\python -m PyInstaller --noconfirm --onefile --uac-admin --console --name 依赖 deps_installer.py\n'
        '.venv\\Scripts\\python -m PyInstaller --noconfirm --onefile --console --name VIIPERHost viiper_host\\viiper_host.py\n'
        '.venv\\Scripts\\python release\\build_release.py\n```\n\n'
        '虚拟 PS5 手柄由独立程序 VIIPERHost（`viiper_host/`，GPL-3.0）负责，主程序只通过本机套接字和它通信，不加载 libVIIPER。\n'
        '`bin/libVIIPER.dll` 由 VIIPER v0.7.0 加 ApexSenseBridge 补丁构建，对应源码与补丁见 `licenses/VIIPER-SOURCE.txt`、'
        '`licenses/VIIPER-v0.7.0-asb.patch`。\n', 'utf8')
    for d in ('bin', 'licenses', 'models', 'release', 'viiper_host'):
        if (SRC / d).exists():
            copytree(SRC / d, s / d)
    shutil.copy2(SRC / 'LICENSE', s / 'LICENSE')                                   # MIT (viiper_host/ GPL-3.0)
    (s / 'requirements.txt').write_text('numpy\nscipy\npillow\npyaudiowpatch\nhidapi\ncomtypes\ndxcam\nonnxruntime\nonnxocr-ppocrv5\npyinstaller\n', 'utf8')
    z = OUT.parent / (OUT.name + '.zip')
    if z.exists():
        z.unlink()
    with zipfile.ZipFile(z, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in OUT.rglob('*'):
            if f.is_file():
                zf.write(f, f.relative_to(OUT.parent))
    # small update package (program folder only) for the in-app online update
    u = OUT.parent / f'PS5声音触感-{about.UPDATE_ASSET_HINT}-v{VER}.zip'
    if u.exists():
        u.unlink()
    with zipfile.ZipFile(u, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in app.rglob('*'):
            if f.is_file():
                zf.write(f, f.relative_to(OUT))
    print('update package:', u, f'{u.stat().st_size / 1e6:.1f} MB')
    gh = OUT.parent / 'GitHub上传'                                     # ASCII names for the release assets
    gh.mkdir(exist_ok=True)
    shutil.copy2(u, gh / about.UPDATE_ASSET.format(VER))
    shutil.copy2(OUT.parent / (OUT.name + '.zip'), gh / about.FULL_ASSET.format(VER)) if (OUT.parent / (OUT.name + '.zip')).exists() else None
    print('release folder:', OUT)
    print('zip:', z, f'{z.stat().st_size / 1e6:.1f} MB')
    print('installers bundled:', [f.name for f in found] or 'NONE - download them into ' + str(INSTALLERS))


if __name__ == '__main__':
    main()
