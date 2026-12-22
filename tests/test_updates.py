"""Live updates: downloading them safely, and starting them (or going back if they're broken)."""

import functools
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402
import make_update  # noqa: E402
from voicesearch import updater as updater_module  # noqa: E402
from voicesearch.config import Config  # noqa: E402
from voicesearch.updater import Updater, UpdateError  # noqa: E402


# -- downloading --------------------------------------------------------------------------

class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture
def site(tmp_path):
    """A folder served over HTTP, standing in for GitHub."""
    folder = tmp_path / "site"
    folder.mkdir()
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(folder)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    folder_url = f"http://127.0.0.1:{server.server_port}/latest.json"
    yield folder, folder_url
    server.shutdown()
    server.server_close()


def publish(folder: Path, version: str, files: dict | None = None, shell: int = 1, **changes):
    files = {"bundle.json": json.dumps({"version": version, "requires_shell": shell}),
             "voicesearch/__init__.py": f"VERSION = {version!r}", **(files or {})}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    (folder / f"voicesearch-{version}.zip").write_bytes(buf.getvalue())
    (folder / "latest.json").write_text(json.dumps({
        "version": version, "requires_shell": shell, "notes": f"What {version} does",
        "sha256": hashlib.sha256(buf.getvalue()).hexdigest(), **changes}))


@pytest.fixture
def make(site, tmp_path):
    def _make(builtin="1.0.0", url=site[1]):
        return Updater(bootstrap.Boot(builtin, tmp_path / "updates"), bootstrap, url)
    return _make


def test_downloads_a_new_version_and_the_next_start_uses_it(site, make):
    publish(site[0], "1.0.1")
    u, ready = make(), []
    u.on_ready = ready.append
    s = u.check()
    assert (s["state"], s["new_version"], s["notes"]) == ("ready", "1.0.1", "What 1.0.1 does")
    assert u.boot.version == "1.0.0"         # what's running doesn't change underneath you
    assert make().boot.choose() == "1.0.1"   # a fresh start picks the new one
    u.check()
    assert ready == ["1.0.1"]                # announced once, not at every check


def test_versions_compare_as_numbers(site, make):
    publish(site[0], "1.0.10")
    make("1.0.9").check()
    assert make("1.0.9").boot.choose() == "1.0.10"


@pytest.mark.parametrize("version", ["1.0.0", "0.9.9"])
def test_same_or_older_version_is_ignored(site, make, version):
    publish(site[0], version)
    assert make().check()["state"] == "current"
    assert make().boot.choose() == "1.0.0"


def test_rebuilding_the_app_beats_an_older_download(site, make):
    publish(site[0], "1.0.1")
    make().check()
    assert make("1.0.2").boot.choose() == "1.0.2"


def test_wrong_checksum_is_refused(site, make):
    publish(site[0], "1.0.1", sha256="0" * 64)
    s = make().check()
    assert s["state"] == "current" and "damaged" in s["message"]
    assert make().boot.choose() == "1.0.0"


@pytest.mark.parametrize("name", ["../evil.py", "voicesearch/../../evil.py", "/evil.py",
                                  "other/file.py", "voicesearch\\..\\evil.py", "voicesearch/C:x"])
def test_files_outside_the_app_are_refused(site, make, tmp_path, name):
    publish(site[0], "1.0.1", {name: "bad"})
    assert make().check()["state"] == "current"
    assert make().boot.choose() == "1.0.0"
    assert not list(tmp_path.rglob("evil.py"))


def test_update_needing_new_libraries_is_offered_not_installed(site, make):
    publish(site[0], "2.0.0", shell=bootstrap.SHELL + 1)
    assert make().check()["state"] == "needs_rebuild"
    assert make().boot.choose() == "1.0.0"


@pytest.mark.parametrize("answer", ["not json", "[]", "{}", '{"version": "../../x", '
                                    '"requires_shell": 1, "sha256": ""}'])
def test_nonsense_from_the_server_is_harmless(site, make, answer):
    (site[0] / "latest.json").write_text(answer)
    s = make().check()
    assert s["state"] == "current" and s["message"]


def test_no_internet_keeps_a_ready_update_ready(site, make):
    publish(site[0], "1.0.1")
    u = make()
    u.check()
    (site[0] / "latest.json").unlink()
    s = u.check()
    assert s["state"] == "ready" and "Couldn't reach" in s["message"]


def test_only_https_is_allowed():
    for url in ("http://example.com/latest.json", "file:///etc/passwd", "ftp://example.com/x"):
        with pytest.raises(UpdateError):
            updater_module.fetch(url, 10)


def test_old_versions_are_cleaned_up_but_not_the_one_in_use(site, make):
    for version in ("1.0.1", "1.0.2"):
        publish(site[0], version)
        make().check()
    u = make()
    u.boot.version = "1.0.2"
    publish(site[0], "1.0.3")
    u.check()
    assert u.boot.installed() == ["1.0.3", "1.0.2"]


def test_running_from_source_never_updates(site):
    publish(site[0], "9.9.9")
    u = Updater(None, None, site[1])
    assert not u.enabled and u.check()["state"] == "current"


def test_update_buttons_in_the_page(site, make, tmp_path):
    from voicesearch import db
    from voicesearch.server import create_app
    cfg = Config(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    db.init(cfg.db_path)
    restarted = threading.Event()
    client = create_app(cfg, updater=make(), on_restart=restarted.set).test_client()
    assert client.post("/api/update", json={"action": "restart"}).status_code == 400  # not yet
    publish(site[0], "1.0.1")
    assert client.post("/api/update", json={"action": "check"}).json["state"] == "ready"
    assert client.get("/api/status").json["update"]["new_version"] == "1.0.1"
    # Other websites can't send JSON here without permission, so plain posts must do nothing.
    assert client.post("/api/update", data="action=restart").status_code == 400
    assert not restarted.wait(0.6)
    assert client.post("/api/update", json={"action": "restart"}).status_code == 200
    assert restarted.wait(2)


# -- starting (real processes, with a tiny stand-in for the app) ---------------------------

APP = """
import os, sys
from pathlib import Path
from . import __version__
from . import helper
def main(argv):
    with open(os.environ["TRACE"], "a") as f:
        f.write(f"{__version__} {helper.NAME} {' '.join(argv)}\\n")
"""


def write_app(folder: Path, version: str, app: str = APP) -> None:
    folder.mkdir(parents=True)
    (folder / "version.txt").write_text(version + "\n")
    (folder / "__init__.py").write_text(f"__version__ = {version!r}\n")
    (folder / "helper.py").write_text(f"NAME = 'helper-{version}'\n")
    (folder / "__main__.py").write_text(
        "CLI_COMMANDS = ('search',)\ndef main(argv):\n    raise ValueError('bad file name')\n")
    (folder / "app.py").write_text(app)


@pytest.fixture
def installed(tmp_path):
    """An installed app at version 1.0.0; call .update(...) to add downloads, .start() to run."""
    class Installed:
        updates = tmp_path / "updates"
        trace = tmp_path / "trace.txt"

        def update(self, version, app=APP):
            folder = self.updates / "versions" / version
            write_app(folder / "voicesearch", version, app)
            (folder / "bundle.json").write_text(
                json.dumps({"version": version, "requires_shell": 1}))

        def start(self, *args):
            env = dict(os.environ, VOICESEARCH_UPDATES=str(self.updates), TRACE=str(self.trace))
            env.pop("PYTHONPATH", None)
            return subprocess.run([sys.executable, str(tmp_path / "app" / "launcher.py"), *args],
                                  env=env, capture_output=True, text=True, timeout=30)

        def lines(self, count):
            deadline = time.monotonic() + 20  # a relaunched copy runs on its own
            while time.monotonic() < deadline:
                lines = self.trace.read_text().splitlines() if self.trace.exists() else []
                if len(lines) >= count:
                    return [line.strip() for line in lines]
                time.sleep(0.1)
            raise AssertionError(f"only got {lines}")

        def state(self):
            return json.loads((self.updates / "state.json").read_text())

    write_app(tmp_path / "app" / "voicesearch", "1.0.0")
    for name in ("launcher.py", "bootstrap.py"):
        shutil.copy(ROOT / name, tmp_path / "app" / name)
    return Installed()


def test_start_without_updates(installed):
    installed.start("--hidden")
    assert installed.lines(1) == ["1.0.0 helper-1.0.0 --hidden"]


def test_start_uses_all_of_the_newest_update(installed):
    installed.update("1.0.1")
    installed.update("1.1.0")
    installed.start()
    assert installed.lines(1) == ["1.1.0 helper-1.1.0"]
    assert installed.state() == {"bad": [], "failed_starts": {}}


@pytest.mark.parametrize("broken", ["this is not python", "import no_such_library",
                                    "def main(argv):\n    raise RuntimeError('boom')\n"])
def test_broken_update_goes_back_to_the_previous_one(installed, broken):
    installed.update("1.0.1")
    installed.update("1.0.2", broken)
    installed.start("--hidden")
    assert installed.lines(1) == ["1.0.1 helper-1.0.1 --hidden --after-update"]
    assert installed.state()["bad"] == ["1.0.2"]
    assert "1.0.2" in (installed.updates / "last-failure.txt").read_text()


def test_all_updates_broken_goes_back_to_the_built_in_one(installed):
    for v in ("1.0.1", "1.0.2"):
        installed.update(v, "import no_such_library")
    installed.start()
    assert installed.lines(1) == ["1.0.0 helper-1.0.0 --after-update"]


def test_update_that_kills_the_app_is_given_up_after_two_tries(installed):
    installed.update("1.0.1", "import os\ndef main(argv):\n    os._exit(3)\n")
    assert [installed.start().returncode for _ in range(3)] == [3, 3, 0]
    assert installed.lines(1) == ["1.0.0 helper-1.0.0"]


def test_crash_after_a_good_start_is_not_blamed_on_the_update(installed):
    installed.update("1.0.1", "import bootstrap\ndef main(argv):\n"
                              "    bootstrap.active.healthy()\n    raise RuntimeError('later')\n")
    assert "later" in installed.start().stderr
    assert installed.state()["bad"] == []


def test_command_line_mistake_is_not_blamed_on_the_update(installed):
    installed.update("1.0.1")
    assert "bad file name" in installed.start("search").stderr
    assert installed.state() == {"bad": [], "failed_starts": {}}


def test_damaged_state_file_is_ignored(installed):
    installed.update("1.0.1")
    (installed.updates / "state.json").write_text("{oops")
    installed.start()
    assert installed.lines(1) == ["1.0.1 helper-1.0.1"]


# -- restarting ----------------------------------------------------------------------------

@pytest.mark.parametrize("wanted, visible, args", [
    (True, True, []), (False, True, ["--paused"]), (False, False, ["--hidden", "--paused"])])
def test_restart_keeps_paused_and_hidden(tmp_path, monkeypatch, wanted, visible, args):
    from types import SimpleNamespace

    from voicesearch.app import DesktopApp
    app = DesktopApp(Config(data_dir=tmp_path))
    monkeypatch.setattr(app, "quit", lambda: None)
    app.recorder, app.tray_ok, app._visible = SimpleNamespace(wanted=wanted), True, visible
    app.restart_to_update()
    assert app.restart_args is None  # nothing downloaded yet: a stray click does nothing
    app.updater.state = "ready"
    app.restart_to_update()
    assert app.restart_args == args


def test_recorder_remembers_that_it_was_paused(tmp_path):
    from voicesearch.recorder import Recorder
    r = Recorder(Config(data_dir=tmp_path), sources=[])
    with pytest.raises(RuntimeError):
        r.start()
    assert r.wanted          # failing to start is not the same as being paused
    r.stop()
    assert not r.wanted


# -- publishing ----------------------------------------------------------------------------

def test_made_update_installs(site, make):
    made = make_update.build(site[0])
    u = make("0.0.1")
    assert u.check()["state"] == "ready", u.message
    folder = u.boot.folder(made["version"]) / "voicesearch"
    source = {p.name for p in (ROOT / "voicesearch").iterdir() if p.name != "__pycache__"}
    assert {p.name for p in folder.iterdir()} == source
    assert (folder / "static" / "index.html").exists()


def test_same_code_makes_the_same_update(tmp_path):
    assert make_update.build(tmp_path / "a") == make_update.build(tmp_path / "b")


def test_shell_number_is_raised_when_the_built_app_changes():
    """Live updates bring code only. If the libraries or the startup code change, copies of the
    app built earlier can't run it, so SHELL must go up and people are told to rebuild."""
    text = ""
    for name in ("requirements.txt", "bootstrap.py", "launcher.py"):
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        text += "\n".join(re.sub(r"\s+", " ", line) for line in lines) + "\n"
    fingerprint = hashlib.sha256(text.encode()).hexdigest()[:12]
    assert SHELLS.get(bootstrap.SHELL) == fingerprint, (
        f"requirements.txt, bootstrap.py or launcher.py changed. If new code relies on that "
        f"change, raise SHELL in bootstrap.py. Then set SHELLS[SHELL] to {fingerprint!r}.")


SHELLS = {1: "673c569d85f7"}
