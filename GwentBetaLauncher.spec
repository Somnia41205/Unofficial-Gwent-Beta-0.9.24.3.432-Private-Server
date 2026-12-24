# -*- mode: python ; coding: utf-8 -*-
# The whole launcher in one file, with the server for the page "Host". Build it with release.py.

import os

datas = [
    ('GwentBetaRestorationMod/GwentBetaRestorationMod.dll', '.'),
    ('settings', 'settings'),
    ('server_host.txt', '.'),
    ('whats_new.txt', '.'),
    ('art/background.jpg', 'art'), ('art/emblem.png', 'art'), ('art/launcher.ico', 'art'),
    # The server, see host.py. The card data comes from the player's own game.
    ('deploy/static/card_definitions', 'static/card_definitions'), ('deploy/static/game', 'static/game'),
    ('deploy/rewards.json', '.'),
]
datas += [('deploy/%s.py' % name, '.') for name in (
    'server', 'broker', 'relay', 'db', 'seasons', 'quests', 'arena', 'extract_data_definitions')]
# Only builds with these keys accept updates (see release.py).
if os.path.isfile('update_keys.txt'):
    datas.append(('update_keys.txt', '.'))

a = Analysis(
    ['launcher.py'],
    pathex=['deploy'],
    datas=datas,
    # The server's files are data to PyInstaller; this way it also finds what they import.
    hiddenimports=['server', 'broker', 'relay', 'db', 'seasons', 'quests', 'arena', 'extract_data_definitions'],
    excludes=['numpy', 'PIL.AvifImagePlugin', 'PIL.WebPImagePlugin', 'PIL.ImageCms', 'PIL._avif', 'PIL._webp', 'PIL._imagingcms',
              'PIL._imagingft', 'unittest', 'pydoc'],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name='GwentBetaLauncher', icon='art/launcher.ico', upx=False,
          console=False, version=None)
