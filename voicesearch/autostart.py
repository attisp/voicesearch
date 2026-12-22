"""'Start when I log in' for Windows, macOS and Linux. Only touches the current user's settings."""

import plistlib
import shlex
import sys
from pathlib import Path

APP_ID = "com.voicesearch.app"
NAME = "VoiceSearch"


def _command() -> list[str]:
    """How to launch the app hidden in the tray."""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable)
        if sys.platform == "darwin" and exe.parent.name == "MacOS":
            app_bundle = exe.parents[2]  # .../VoiceSearch.app/Contents/MacOS/VoiceSearch
            return ["/usr/bin/open", "-a", str(app_bundle), "--args", "--hidden"]
        return [str(exe), "--hidden"]
    return [sys.executable, "-m", "voicesearch", "app", "--hidden"]


# -- Windows: HKCU\...\Run registry value ---------------------------------------

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _win_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.QueryValueEx(key, NAME)
            return True
    except OSError:
        return False


def _win_set(on: bool) -> None:
    import subprocess
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, subprocess.list2cmdline(_command()))
        else:
            try:
                winreg.DeleteValue(key, NAME)
            except FileNotFoundError:
                pass


# -- macOS: LaunchAgent --------------------------------------------------------------

def _mac_plist() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{APP_ID}.plist"


def _mac_set(on: bool) -> None:
    path = _mac_plist()
    if on:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            plistlib.dump({"Label": APP_ID, "ProgramArguments": _command(), "RunAtLoad": True}, f)
    else:
        path.unlink(missing_ok=True)


# -- Linux: XDG autostart -----------------------------------------------------------

def _linux_desktop() -> Path:
    return Path.home() / ".config" / "autostart" / "voicesearch.desktop"


def _linux_set(on: bool) -> None:
    path = _linux_desktop()
    if on:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "[Desktop Entry]\nType=Application\nName=VoiceSearch\n"
            f"Exec={shlex.join(_command())}\nX-GNOME-Autostart-enabled=true\n",
            encoding="utf-8",
        )
    else:
        path.unlink(missing_ok=True)


# -- public -------------------------------------------------------------------------

def is_enabled() -> bool:
    if sys.platform == "win32":
        return _win_enabled()
    if sys.platform == "darwin":
        return _mac_plist().exists()
    return _linux_desktop().exists()


def set_enabled(on: bool) -> None:
    if sys.platform == "win32":
        _win_set(on)
    elif sys.platform == "darwin":
        _mac_set(on)
    else:
        _linux_set(on)
