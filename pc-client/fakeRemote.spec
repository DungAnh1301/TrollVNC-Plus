# Build: python -m PyInstaller --distpath release/windows --workpath release/build_windows pc-client/fakeRemote.spec
# Append -- --diagnostic only for a local troubleshooting build.
import argparse
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

client_dir = Path(SPECPATH)
parser = argparse.ArgumentParser()
parser.add_argument('--diagnostic', action='store_true')
args = parser.parse_args()
av_datas, av_binaries, av_imports = collect_all('av')
resources = ['fakeremote.ico', 'capcut.png']
if args.diagnostic:
    resources.extend(['diagnostic-build.txt', 'DIAGNOSTICS.md'])
datas = av_datas + [(str(client_dir / name), '.') for name in resources]

a = Analysis(
    [str(client_dir / 'fakeremote_viewer.py')], pathex=[str(client_dir)],
    binaries=av_binaries, datas=datas, hiddenimports=av_imports,
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=['PySide6.QtWebEngineWidgets', 'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineQuick',
              'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.Qt3DCore', 'PySide6.QtMultimedia',
              'PySide6.QtBluetooth', 'PySide6.QtSql', 'PySide6.QtCharts', 'PySide6.QtPdf',
              'PyQt6', 'PyQt5'],
    noarchive=False, optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name='fakeRemote',
    debug=False, bootloader_ignore_signals=False, strip=False, upx=True,
    console=False, disable_windowed_traceback=False, argv_emulation=False,
    target_arch=None, codesign_identity=None, entitlements_file=None,
    icon=[str(client_dir / 'fakeremote.ico')],
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=True, upx_exclude=[], name='fakeRemote')
