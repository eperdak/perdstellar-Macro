# Build on Windows with python -m PyInstaller --clean --noconfirm perdstellar.spec
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files
from PyInstaller.utils.win32 import versioninfo as vi

import runpy

root = Path(SPECPATH)
src = root / 'src'
assets = root / 'assets'
resources = ('icon.ico', 'maxstellar.png', 'perd.png', 'sols_sniper.png')
release = runpy.run_path(str(src / 'Release.py'))
version = release['VERSION']
name = Path(release['NAME']).stem
version_text = '.'.join(map(str, version))
metadata = {
    'CompanyName': 'eperdak',
    'FileDescription': "perdstellar's Macro",
    'FileVersion': version_text,
    'InternalName': name,
    'OriginalFilename': release['NAME'],
    'ProductName': "perdstellar's Macro",
    'ProductVersion': version_text,
    'Comments': "Biome detection and automatic reconnection for Sol's RNG",
}
info = vi.VSVersionInfo(
    ffi=vi.FixedFileInfo(filevers=version, prodvers=version),
    kids=[
        vi.StringFileInfo([vi.StringTable('040904B0', [
            vi.StringStruct(key, value) for key, value in metadata.items()
        ])]),
        vi.VarFileInfo([vi.VarStruct('Translation', [0x0409, 1200])]),
    ],
)

a = Analysis(
    [str(src / 'BiomeMacro.py')],
    pathex=[str(src)],
    datas=[(str(assets / name), 'assets') for name in resources] + collect_data_files('customtkinter'),
    hiddenimports=['ConnectionDiagnostics'],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name=name,
    console=False,
    icon=str(assets / 'icon.ico'),
    version=info,
    upx=False,
)
