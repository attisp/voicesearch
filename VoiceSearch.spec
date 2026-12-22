# PyInstaller build recipe:  pyinstaller VoiceSearch.spec --noconfirm
# Produces dist/VoiceSearch/ (Windows, Linux) or dist/VoiceSearch.app (macOS).
# Build on the system you want the app for; PyInstaller can't build for another OS.

import sys
from importlib.util import find_spec

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

VERSION = open("voicesearch/version.txt", encoding="utf-8").read().strip()

datas = [("voicesearch/static", "voicesearch/static"),
         ("voicesearch/version.txt", "voicesearch")]
binaries = []
hiddenimports = collect_submodules("pystray")  # picks its backend at runtime

# Live updates (bootstrap.py) bring new code but no libraries, and PyInstaller only packs the
# parts of Python that today's code uses. Pack the rest too, so future code can use them.
hiddenimports += sorted(
    m for m in sys.stdlib_module_names
    if not m.startswith("_")
    and m not in ("antigravity", "this", "idlelib", "tkinter", "turtle", "turtledemo",
                  "lib2to3", "ensurepip", "test")
    and find_spec(m) is not None)
for pkg in ("email", "json", "logging", "sqlite3", "urllib", "http", "html", "xml",
            "concurrent", "importlib", "zoneinfo", "wave", "unittest"):
    hiddenimports += [m for m in collect_submodules(pkg) if ".test" not in m]

# Speech recognition stack: native libraries plus model/VAD data files.
# (onnxruntime is left out: it only powers faster-whisper's optional silence filter, which
# this app doesn't use because silence is removed before audio is saved. Saves ~70 MB.)
for pkg in ("faster_whisper", "ctranslate2", "tokenizers", "av"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h
datas += collect_data_files("webview")  # the window's JavaScript bridge

excludes = ["tkinter", "matplotlib", "IPython", "pytest", "onnxruntime"]
if sys.platform in ("win32", "darwin"):
    # Windows and macOS windows use the system's own web view; Qt would only add ~200 MB.
    excludes += ["PyQt5", "PyQt6", "PySide2", "PySide6", "qtpy"]

if sys.platform == "win32":
    icon = "assets/icon.ico"
else:
    icon = "assets/icon.png"  # converted to .icns automatically on macOS (needs Pillow)

a = Analysis(
    ["launcher.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VoiceSearch",
    console=False,   # no terminal window; output goes to app.log in the data folder
    icon=icon,
    upx=False,
)

coll = COLLECT(exe, a.binaries, a.datas, name="VoiceSearch", upx=False)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="VoiceSearch.app",
        icon=icon,
        bundle_identifier="com.voicesearch.app",
        info_plist={
            "CFBundleName": "VoiceSearch",
            "CFBundleDisplayName": "VoiceSearch",
            "CFBundleShortVersionString": VERSION,
            # macOS refuses microphone access to apps that don't explain why.
            "NSMicrophoneUsageDescription":
                "VoiceSearch records speech so you can search what was said and replay it.",
            "NSHighResolutionCapable": True,
        },
    )
