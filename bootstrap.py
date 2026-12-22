"""Picks which version of VoiceSearch's own code to run, before any of it is loaded.

The built app contains a copy of the `voicesearch` package plus about 400 MB of libraries.
Live updates replace only the package (about 100 KB): each downloaded version sits in its own
folder under updates_dir()/versions, and the newest usable one is loaded in place of the
built-in copy. If an update fails to start, it is marked bad and the version before it is
used again.

This file is baked into the built app and can NOT be updated live. Keep it small, and raise
SHELL whenever the built app gains something that updates may rely on (a new library, a change
here), so that older installations don't load code they can't run.
"""

import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import traceback
from pathlib import Path

SHELL = 1            # what this built app provides; see bundle.json "requires_shell"
MAX_FAILED_STARTS = 2  # in a row, before a version that never got going is given up on
PACKAGE = "voicesearch"
AFTER_UPDATE = "--after-update"  # tells the new copy to wait for the old one to finish

log = logging.getLogger("voicesearch.bootstrap")
active: "Boot | None" = None  # set by run(); None when the app wasn't started by the launcher


def updates_dir() -> Path:
    if os.environ.get("VOICESEARCH_UPDATES"):
        return Path(os.environ["VOICESEARCH_UPDATES"])
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "VoiceSearch" / "updates"


def parse_version(text) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})", text) if isinstance(text, str) else None
    return tuple(int(x) for x in m.groups()) if m else None


class _Finder:
    """Loads `voicesearch` from an update folder instead of the copy inside the app."""

    def __init__(self, folder: Path):
        self.root = folder / PACKAGE

    def find_spec(self, name, path=None, target=None):
        if name != PACKAGE:
            return None  # submodules are found through the package's own folder
        return importlib.util.spec_from_file_location(
            name, self.root / "__init__.py", submodule_search_locations=[str(self.root)])


class Boot:
    def __init__(self, builtin: str, root: Path | None = None):
        self.root = root or updates_dir()
        self.builtin = builtin
        self.version = builtin  # the one in use
        self._healthy = False

    # -- remembered between starts: {"bad": [versions], "failed_starts": {version: n}} ----

    def _state(self) -> dict:
        try:
            state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
            bad, failed = state["bad"], state["failed_starts"]
            if isinstance(bad, list) and isinstance(failed, dict):
                return {"bad": bad, "failed_starts": failed}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return {"bad": [], "failed_starts": {}}

    def _save(self, state: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / "state.json.tmp"
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, self.root / "state.json")

    # -- choosing ---------------------------------------------------------------------------

    def folder(self, version: str) -> Path:
        return self.root / "versions" / version

    def is_bad(self, version: str) -> bool:
        return version in self._state()["bad"]

    def installed(self) -> list[str]:
        """Downloaded versions this app can run, newest first. Older than built-in: ignored."""
        found = []
        try:
            folders = list((self.root / "versions").iterdir())
        except OSError:
            return []
        for f in folders:
            version = parse_version(f.name)
            if version is None or version <= parse_version(self.builtin):
                continue
            try:
                info = json.loads((f / "bundle.json").read_text(encoding="utf-8"))
                usable = info["version"] == f.name and int(info["requires_shell"]) <= SHELL
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if usable and (f / PACKAGE / "__init__.py").is_file():
                found.append((version, f.name))
        return [name for _v, name in sorted(found, reverse=True)]

    def choose(self) -> str:
        state = self._state()
        for version in self.installed():
            if version in state["bad"]:
                continue
            if state["failed_starts"].get(version, 0) >= MAX_FAILED_STARTS:
                self.mark_bad(version)
                continue
            return version
        return self.builtin

    def activate(self) -> None:
        """Decide on a version and make `import voicesearch` load it."""
        try:
            self.version = self.choose()
            if self.version == self.builtin:
                return
            state = self._state()  # counted as failed until healthy() says otherwise
            state["failed_starts"][self.version] = state["failed_starts"].get(self.version, 0) + 1
            self._save(state)
        except OSError:  # can't keep track (disk full, no permission): use what's certain
            self.version = self.builtin
            return
        sys.meta_path.insert(0, _Finder(self.folder(self.version)))

    # -- how it went ------------------------------------------------------------------------

    def healthy(self) -> None:
        """The version in use started properly."""
        self._healthy = True
        if self.version == self.builtin:
            return
        try:
            state = self._state()
            if state["failed_starts"].pop(self.version, None) is not None:
                self._save(state)
        except OSError:
            pass

    def mark_bad(self, version: str) -> None:
        state = self._state()
        if version not in state["bad"]:
            state["bad"].append(version)
        state["failed_starts"].pop(version, None)
        self._save(state)


def relaunch(args: list[str]) -> None:
    """Start a new copy of the app; the caller must then exit."""
    cmd = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, sys.argv[0]]
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")  # it's a new app, not a helper
    kwargs = {"start_new_session": True} if os.name != "nt" else {}
    subprocess.Popen(cmd + args, env=env, close_fds=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)


def _builtin_version() -> str:
    # Read directly: importing the package here would load the built-in copy for good.
    path = Path(__file__).resolve().parent / PACKAGE / "version.txt"
    return path.read_text(encoding="utf-8").strip()


def _record_failure(boot: Boot) -> None:
    """Logging may not be set up yet, and a windowed app has no console: keep it in a file."""
    try:
        (boot.root / "last-failure.txt").write_text(
            f"VoiceSearch {boot.version}\n{traceback.format_exc()}", encoding="utf-8")
    except OSError:
        pass


def run(argv: list[str]) -> None:
    """Load the newest good version and start the app or a command-line subcommand."""
    global active
    active = boot = Boot(_builtin_version())
    boot.activate()
    try:
        from voicesearch.__main__ import CLI_COMMANDS
        from voicesearch.__main__ import main as cli_main

        if any(arg in CLI_COMMANDS for arg in argv):
            boot.healthy()  # it loads; an error from here on is about the command itself
            cli_main(argv)
        else:
            from voicesearch.app import main as app_main
            app_main(argv)
        boot.healthy()
    except SystemExit:  # e.g. --help
        boot.healthy()
        raise
    except Exception:
        if boot.version == boot.builtin or boot._healthy:
            raise  # not an update that failed to start: nothing to go back to
        log.exception("VoiceSearch %s failed to start; going back", boot.version)
        _record_failure(boot)
        boot.mark_bad(boot.version)
        relaunch([a for a in argv if a != AFTER_UPDATE] + [AFTER_UPDATE])
