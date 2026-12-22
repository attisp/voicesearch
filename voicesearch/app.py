"""The desktop app: its own window, a tray / menu-bar icon, and recording in the background.

Closing the window keeps VoiceSearch recording in the tray. Quit from the tray icon's menu.
"""

import argparse
import importlib
import logging
import os
import pkgutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

from . import __version__, autostart, config, db, updater
from .server import create_app
from .transcriber import TranscribeWorker

PORT = 8765
log = logging.getLogger("voicesearch")


def _setup_logging(cfg: config.Config) -> None:
    """Windowed apps have no console, so send output (and crashes) to a log file."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.data_dir / "app.log"
    if path.exists() and path.stat().st_size > 5_000_000:
        path.replace(path.with_suffix(".log.old"))
    if getattr(sys, "frozen", False) or sys.stdout is None or sys.stderr is None:
        f = open(path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - lives for the app
        sys.stdout = sys.stderr = f
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # no line per request


def _ask_running_instance_to_show() -> bool:
    """If VoiceSearch is already running, bring its window forward and return True."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/show", data=b"", method="POST")
        with opener.open(req, timeout=2) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001 - nothing running (or something else on the port)
        return False


def _wait_for_old_copy(timeout: float = 15) -> None:
    """After an update, give the previous copy time to finish and let go of the port."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", PORT), timeout=1).close()
        except OSError:
            return
        time.sleep(0.2)


class DesktopApp:
    def __init__(self, cfg: config.Config, start_hidden: bool = False, start_paused: bool = False):
        self.cfg = cfg
        self.start_hidden = start_hidden
        self.start_paused = start_paused
        self.updater = updater.from_launcher(cfg.auto_update)
        self.updater.on_ready = self._update_ready
        self.restart_args: list[str] | None = None  # set when quitting to start an update
        self._visible = not start_hidden
        self.window = None
        self.tray = None
        self.tray_ok = False
        self.recorder = None
        self._quitting = False
        self._quit_event = threading.Event()

    # -- startup --------------------------------------------------------------

    def start_backend(self) -> None:
        from werkzeug.serving import make_server

        from .recorder import Recorder

        self.cfg.ensure_dirs()
        db.init(self.cfg.db_path)
        db.recover_interrupted(self.cfg.db_path)

        self.worker = TranscribeWorker(self.cfg)
        self.worker.start()

        self.recorder = Recorder(self.cfg, on_chunk_closed=self.worker.poke)
        try:
            if not self.start_paused:
                self.recorder.start()
        except Exception as e:  # noqa: BLE001 - show it in the window; search still works
            self.recorder.error = str(e)
            log.warning("Microphone unavailable: %s", e)

        app = create_app(self.cfg, self.recorder, self.worker, on_show=self.show,
                         updater=self.updater, on_restart=self.restart_to_update)
        try:
            self.server = make_server("127.0.0.1", PORT, app, threaded=True)
        except OSError:  # port taken by another program: let the system pick one
            self.server = make_server("127.0.0.1", 0, app, threaded=True)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        log.info("VoiceSearch %s serving on %s, data in %s", __version__, self.url,
                 self.cfg.data_dir)

    def check_update_works(self) -> None:
        """Before trusting a downloaded version: does all of it load, and does it answer?

        If not, this raises, and bootstrap.py goes back to the version before it.
        """
        boot = self.updater.boot
        if boot is None:
            return
        if boot.version != boot.builtin:
            package = importlib.import_module(__package__)
            for m in pkgutil.iter_modules(package.__path__):
                importlib.import_module(f"{__package__}.{m.name}")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for path in ("/", "/api/status", "/api/search"):
                with opener.open(self.url + path, timeout=20) as r:
                    r.read()  # an error page raises HTTPError
        boot.healthy()

    def start_tray(self) -> None:
        try:
            import pystray
            from pystray import Menu
            from pystray import MenuItem as Item

            from .icon import draw
        except Exception as e:  # noqa: BLE001 - app still works without a tray icon
            log.warning("No tray icon: %s", e)
            return

        self._images = {s: draw(64, s) for s in ("recording", "paused")}
        menu = Menu(
            Item("Open VoiceSearch", self.show, default=True),
            Item(lambda _i: "Pause recording" if self._recording() else "Resume recording",
                 self.toggle_recording),
            Item("Record microphone", lambda: self.toggle_source("mic"),
                 checked=lambda _i: self._source_on("mic")),
            Item("Record computer audio (calls, videos)", lambda: self.toggle_source("system"),
                 checked=lambda _i: self._source_on("system")),
            Menu.SEPARATOR,
            Item("Start when I log in", self.toggle_autostart,
                 checked=lambda _i: autostart.is_enabled()),
            Item("Open data folder", self.open_data_folder),
            Item(lambda _i: f"Restart to update to {self.updater.new_version}",
                 self.restart_to_update, visible=lambda _i: self.updater.state == "ready"),
            Menu.SEPARATOR,
            Item("Quit VoiceSearch", self.quit),
        )
        self._tray_state = self._state()
        self.tray = pystray.Icon("VoiceSearch", self._images[self._tray_state],
                                 self._title(), menu)
        try:
            if sys.platform == "darwin":
                self.tray.run_detached()  # shares the main thread's loop with the window
            else:
                threading.Thread(target=self.tray.run, daemon=True).start()
            self.tray_ok = True
        except Exception as e:  # noqa: BLE001
            log.warning("No tray icon: %s", e)
            self.tray = None
            return
        threading.Thread(target=self._watch_state, daemon=True).start()

    def run(self) -> None:
        self.start_backend()
        try:
            self.check_update_works()
        except Exception:
            self.quit()
            raise
        self.start_tray()
        self.updater.start()
        try:
            if sys.platform.startswith("linux") and not (
                    os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                raise RuntimeError("no display")  # Qt would abort the process instead
            import webview
            self.window = webview.create_window(
                "VoiceSearch", self.url, width=960, height=760, min_size=(560, 480),
                hidden=self.start_hidden and self.tray_ok,
            )
            self.window.events.closing += self._on_closing
            webview.start()  # blocks until the window is destroyed
        except Exception as e:  # noqa: BLE001 - no window toolkit: use the normal browser
            log.warning("No app window (%s); opening the browser instead", e)
            self.window = None
            if not self.start_hidden:
                webbrowser.open(self.url)
            if sys.platform == "darwin" and self.tray_ok:
                self.tray.run()  # needs the main thread on macOS
            else:
                self._quit_event.wait()
        self.quit()

    # -- actions --------------------------------------------------------------

    def show(self, *_args) -> None:
        self._visible = True
        if self.window is None:
            webbrowser.open(self.url)
            return
        try:
            self.window.show()
            self.window.restore()  # un-minimize
        except Exception:  # noqa: BLE001
            log.exception("Could not show the window")

    def toggle_recording(self, *_args) -> None:
        try:
            if self._recording():
                self.recorder.stop()
            else:
                self.recorder.start()
        except Exception as e:  # noqa: BLE001
            self.recorder.error = str(e)
            self._notify(f"Could not start recording: {e}")
        self._refresh_tray()

    def toggle_source(self, kind: str) -> None:
        on = not self._source_on(kind)
        try:
            self.recorder.set_source(kind, on)
        except Exception as e:  # noqa: BLE001
            self._notify(str(e))
        setattr(self.cfg, "record_microphone" if kind == "mic" else "record_system_audio", on)
        config.save(self.cfg)
        self._refresh_tray()

    def _source_on(self, kind: str) -> bool:
        return bool(self.recorder and self.recorder.enabled(kind))

    def toggle_autostart(self, *_args) -> None:
        try:
            autostart.set_enabled(not autostart.is_enabled())
        except Exception as e:  # noqa: BLE001
            self._notify(f"Could not change the login setting: {e}")
        self._refresh_tray()

    def open_data_folder(self, *_args) -> None:
        folder = str(self.cfg.data_dir)
        if sys.platform == "win32":
            os.startfile(folder)  # noqa: S606
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", folder])

    def restart_to_update(self, *_args) -> None:
        """Quit, then start again as the new version, in the same state as now."""
        if self._quitting or self.updater.state != "ready":
            return
        args = []
        if not self._visible and self.tray_ok:
            args.append("--hidden")
        if not self.recorder.wanted:
            args.append("--paused")  # never start recording again behind the user's back
        self.restart_args = args
        log.info("Restarting to update to %s", self.updater.new_version)
        self.quit()

    def _update_ready(self, version: str) -> None:
        self._notify(f"VoiceSearch {version} is ready. Restart it from the app or this icon's "
                     "menu, or it will be used the next time you open VoiceSearch.")
        self._refresh_tray()

    def quit(self, *_args) -> None:
        if self._quitting:
            return
        self._quitting = True
        log.info("Quitting")
        self.updater.stop()
        try:
            if self.recorder:
                self.recorder.stop()  # finishes the current chunk so nothing is lost
        except Exception:  # noqa: BLE001
            log.exception("Stopping the recorder failed")
        self.worker.stop()
        threading.Thread(target=self._stop_server, daemon=True).start()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:  # noqa: BLE001
                pass
        window, self.window = self.window, None
        if window is not None:
            try:
                window.destroy()
            except Exception:  # noqa: BLE001
                pass
        self._quit_event.set()

    # -- helpers --------------------------------------------------------------

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _on_closing(self):
        """Closing the window hides it; recording carries on in the tray."""
        if self._quitting or not self.tray_ok:
            return True
        self.window.hide()
        self._visible = False
        if not getattr(self, "_told_about_tray", False):
            self._told_about_tray = True
            self._notify("Still recording in the background. Use the tray icon to open or quit.")
        return False  # cancel the close

    def _recording(self) -> bool:
        return bool(self.recorder and self.recorder.recording)

    def _state(self) -> str:
        return "recording" if self._recording() else "paused"

    def _title(self) -> str:
        return "VoiceSearch: recording" if self._recording() else "VoiceSearch: paused"

    def _refresh_tray(self) -> None:
        if not self.tray:
            return
        try:
            self._tray_state = self._state()
            self.tray.icon = self._images[self._tray_state]
            self.tray.title = self._title()
            self.tray.update_menu()
        except Exception:  # noqa: BLE001
            log.exception("Tray update failed")

    def _watch_state(self) -> None:
        """Keep the tray icon in step when recording is toggled from the window."""
        while not self._quit_event.wait(1.0):
            if self._state() != self._tray_state:
                self._refresh_tray()

    def _notify(self, message: str) -> None:
        log.info(message)
        if self.tray:
            try:
                self.tray.notify(message, "VoiceSearch")
            except Exception:  # noqa: BLE001 - not every system supports notifications
                pass


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="VoiceSearch")
    p.add_argument("--hidden", action="store_true", help="start in the tray without a window")
    p.add_argument("--paused", action="store_true", help="start with recording paused")
    p.add_argument("--data-dir", help="where audio and the index are kept")
    p.add_argument("--after-update", action="store_true", help=argparse.SUPPRESS)
    args, _unknown = p.parse_known_args(argv)  # macOS may add its own arguments

    cfg = config.load(args.data_dir)
    _setup_logging(cfg)
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    if args.after_update:
        _wait_for_old_copy()
    if _ask_running_instance_to_show():
        return
    app = DesktopApp(cfg, args.hidden, args.paused)
    try:
        app.run()
    except Exception:
        log.exception("VoiceSearch crashed")
        raise
    if app.restart_args is not None:
        keep = ["--data-dir", str(cfg.data_dir.resolve())] if args.data_dir else []
        sys.modules["bootstrap"].relaunch([*keep, *app.restart_args, "--after-update"])


if __name__ == "__main__":
    main()
