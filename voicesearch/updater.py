"""Live updates: finds new versions online, downloads them, and gets them ready to start.

Only this package is replaced (see bootstrap.py in the project folder, which loads it). The
address below serves two kinds of file, both made by make_update.py:

    latest.json                 which version is newest, and the checksum of its zip
    voicesearch-<version>.zip   bundle.json plus the voicesearch/ folder

Nothing about the user is sent; it only downloads those two files.
"""

import hashlib
import io
import json
import logging
import os
import shutil
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from . import __version__

REPO = "attisp/voicesearch"  # GitHub repository that publishes updates; empty turns them off
UPDATE_URL = f"https://raw.githubusercontent.com/{REPO}/updates/latest.json" if REPO else ""
DOWNLOAD_PAGE = f"https://github.com/{REPO}" if REPO else ""

FIRST_CHECK_S = 10
CHECK_EVERY_S = 10 * 60
MAX_MANIFEST = 100_000
MAX_BUNDLE = 20_000_000      # the real thing is well under 1 MB
MAX_UNPACKED = 100_000_000

log = logging.getLogger("voicesearch")


class UpdateError(Exception):
    """Something the user can be told in one sentence."""


def _allowed(url: str) -> bool:
    """HTTPS only, so nobody on the network can swap the code. This computer is fine (tests)."""
    u = urllib.parse.urlsplit(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname == "127.0.0.1")


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed(newurl):
            raise UpdateError("The update server sent an unsafe address.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    try:  # Python on a Mac often comes without its own list of trusted certificates
        import certifi
        context.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    return context


def fetch(url: str, limit: int) -> bytes:
    if not _allowed(url):
        raise UpdateError("The update address must start with https://")
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_ssl_context()), _SafeRedirects())
    request = urllib.request.Request(
        url, headers={"User-Agent": "VoiceSearch-updater", "Cache-Control": "no-cache"})
    try:
        with opener.open(request, timeout=20) as r:
            data = r.read(limit + 1)
    except OSError as e:  # includes URLError, HTTPError and timeouts
        raise UpdateError(f"Couldn't reach the update server ({e}).") from e
    if len(data) > limit:
        raise UpdateError("The update is unexpectedly large.")
    return data


def _unpack(data: bytes, folder: Path) -> None:
    """Extract, accepting nothing outside bundle.json and voicesearch/."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                raise UpdateError("The update is unexpectedly large.")
            for item in z.infolist():
                parts = item.filename.split("/")
                ok = item.filename == "bundle.json" or (parts[0] == "voicesearch" and len(parts) > 1)
                if not ok or ".." in parts or "\\" in item.filename or ":" in item.filename:
                    raise UpdateError("The update contains an unexpected file.")
            z.extractall(folder)
    except zipfile.BadZipFile as e:
        raise UpdateError("The update is damaged.") from e


class Updater:
    def __init__(self, boot=None, boot_module=None, url: str | None = None, auto: bool = True):
        """boot: the launcher's bootstrap.Boot, or None when running from source (no updates)."""
        self.boot = boot
        self._bm = boot_module
        self.url = url if url is not None else os.environ.get("VOICESEARCH_UPDATE_URL", UPDATE_URL)
        self.auto = auto
        self.state = "current"        # current | downloading | ready | needs_rebuild
        self.new_version: str | None = None
        self.notes = ""
        self.message: str | None = None  # why the last check went wrong, or a version was skipped
        self.on_ready = None          # called with the version once it can be started
        self._lock = threading.Lock()
        self._stop = threading.Event()

    @property
    def enabled(self) -> bool:
        return bool(self.boot and self._bm and self.url)

    def status(self) -> dict:
        return {
            "version": __version__,
            "enabled": self.enabled,
            "state": self.state,
            "new_version": self.new_version,
            "notes": self.notes,
            "message": self.message,
            "download_page": DOWNLOAD_PAGE,
        }

    # -- in the background ---------------------------------------------------------------

    def start(self) -> None:
        if self.enabled and self.auto:
            threading.Thread(target=self._loop, name="updater", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        wait = FIRST_CHECK_S
        while not self._stop.wait(wait):
            self.check()
            wait = CHECK_EVERY_S

    # -- one check -----------------------------------------------------------------------

    def check(self) -> dict:
        """Look for a new version and download it. Never raises; see status()["message"]."""
        if not self.enabled:
            return self.status()
        with self._lock:
            try:
                self.message = None
                self._check()
            except UpdateError as e:
                self._failed(str(e))
            except Exception as e:  # noqa: BLE001 - updating must never disturb the app
                log.exception("Update check failed")
                self._failed(f"Update failed: {e}")
        return self.status()

    def _failed(self, message: str) -> None:
        log.warning("Update: %s", message)
        self.message = message
        if self.state == "downloading":
            self.state = "current"

    def _check(self) -> None:
        latest = self._latest()
        version = latest["version"]
        parse = self._bm.parse_version
        if parse(version) <= parse(self.boot.version):
            self.state, self.new_version = "current", None
            return
        if self.boot.is_bad(version):
            self.state, self.new_version = "current", None
            self.message = (f"Version {version} didn't start properly on this computer, so "
                            f"you're still on {self.boot.version}. A fixed one will replace it.")
            return
        self.notes = latest["notes"]
        if latest["requires_shell"] > self._bm.SHELL:
            self.state, self.new_version = "needs_rebuild", version
            return
        if version not in self.boot.installed():
            self.state, self.new_version = "downloading", version
            self._install(latest)
        was_ready = self.state == "ready" and self.new_version == version
        self.state, self.new_version = "ready", version
        self._tidy(keep={version, self.boot.version})
        if not was_ready:
            log.info("Update %s is ready", version)
            if self.on_ready:
                self.on_ready(version)

    def _latest(self) -> dict:
        try:
            m = json.loads(fetch(self.url, MAX_MANIFEST))
            latest = {"version": m["version"], "requires_shell": int(m["requires_shell"]),
                      "sha256": str(m["sha256"]).lower(), "notes": str(m.get("notes", ""))[:2000]}
        except (ValueError, KeyError, TypeError) as e:
            raise UpdateError("The update server's answer made no sense.") from e
        if self._bm.parse_version(latest["version"]) is None:
            raise UpdateError("The update server's answer made no sense.")
        return latest

    def _install(self, latest: dict) -> None:
        version = latest["version"]
        data = fetch(urllib.parse.urljoin(self.url, f"voicesearch-{version}.zip"), MAX_BUNDLE)
        if hashlib.sha256(data).hexdigest() != latest["sha256"]:
            raise UpdateError("The download was damaged. It will be tried again.")
        target = self.boot.folder(version)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Unpack to one side and move into place whole, so a half-written version never exists.
        tmp = Path(tempfile.mkdtemp(prefix="unpacking-", dir=self.boot.root))
        try:
            _unpack(data, tmp / "v")
            if target.exists():  # there but unusable, or installed() would have listed it
                shutil.rmtree(target)
            _move(tmp / "v", target)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if version not in self.boot.installed():
            shutil.rmtree(target, ignore_errors=True)
            raise UpdateError("The update is incomplete.")

    def _tidy(self, keep: set[str]) -> None:
        """Remove versions that are no longer needed, keeping the one in use and the newest."""
        for f in (self.boot.root / "versions").iterdir():
            if f.name not in keep:
                shutil.rmtree(f, ignore_errors=True)


def _move(source: Path, target: Path) -> None:
    for attempt in range(10):
        try:
            os.replace(source, target)
            return
        except PermissionError:  # Windows: a virus scanner may be looking at the new files
            if attempt == 9:
                raise
            time.sleep(0.5)


def from_launcher(auto: bool = True) -> Updater:
    """An updater for the running app; turned off unless it was started by launcher.py."""
    module = sys.modules.get("bootstrap")
    return Updater(getattr(module, "active", None), module, auto=auto)
