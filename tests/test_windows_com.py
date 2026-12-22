"""Simulates Windows COM rules for computer-audio capture (this can't run real Windows here).

The real soundcard library sets up COM when it is first imported, and refuses to load
("Error 0x100000001") if the importing thread already set COM up itself. WASAPI calls on a
thread without COM fail. The recorder must work on the first start and on later restarts.
"""

import sys
import textwrap
import threading
import time
import types

import numpy as np
import pytest

import voicesearch.recorder as recorder

FAKE_SOUNDCARD = '''
import threading
import numpy as np
import fake_com

def _require_com():
    if threading.get_ident() not in fake_com.initialized:
        raise RuntimeError("Error 0x800401f0 (CoInitialize has not been called)")

# Like soundcard.mediafoundation: initialise COM on import, fail if it was already done.
_tid = threading.get_ident()
if _tid in fake_com.initialized:
    raise RuntimeError("Error 0x100000001")
fake_com.initialized.add(_tid)

class _Recorder:
    def __enter__(self): _require_com(); return self
    def __exit__(self, *a): pass
    def record(self, numframes):
        _require_com()
        time.sleep(numframes / 48000)
        t = np.arange(numframes) / 48000
        return np.stack([0.3 * np.sin(2 * np.pi * 440 * t)] * 2, axis=1).astype(np.float32)

class _Device:
    def __init__(self, id, name, isloopback=False):
        self.id, self.name, self.isloopback = id, name, isloopback
    def recorder(self, samplerate, blocksize=None):
        return _Recorder()

import time
def default_speaker():
    _require_com(); return _Device("{spk-1}", "Speakers (Realtek)")
def all_microphones(include_loopback=False):
    _require_com()
    mics = [_Device("{mic-1}", "Microphone (Realtek)")]
    return mics + ([_Device("{spk-1}", "Speakers (Realtek)", True)] if include_loopback else [])
def get_microphone(id, include_loopback=False):
    raise AssertionError("should match by ID instead")
'''


@pytest.fixture
def fake_windows(tmp_path, monkeypatch):
    com = types.ModuleType("fake_com")
    com.initialized = set()
    monkeypatch.setitem(sys.modules, "fake_com", com)

    def co_initialize_ex(_reserved, _flags):
        tid = threading.get_ident()
        if tid in com.initialized:
            return 1  # S_FALSE: already initialised on this thread
        com.initialized.add(tid)
        return 0      # S_OK

    def co_uninitialize():
        com.initialized.discard(threading.get_ident())

    ole32 = types.SimpleNamespace(CoInitializeEx=co_initialize_ex, CoUninitialize=co_uninitialize)
    monkeypatch.setattr(recorder, "ctypes", types.SimpleNamespace(windll=types.SimpleNamespace(ole32=ole32)))
    # Only the recorder should think so: the rest of Python must keep knowing the real system.
    monkeypatch.setattr(recorder, "sys", types.SimpleNamespace(platform="win32"))

    pkg = tmp_path / "fakesc" / "soundcard"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(textwrap.dedent(FAKE_SOUNDCARD))
    monkeypatch.syspath_prepend(str(tmp_path / "fakesc"))
    monkeypatch.delitem(sys.modules, "soundcard", raising=False)
    yield com
    sys.modules.pop("soundcard", None)


def capture(src, seconds=0.5):
    src.start()
    time.sleep(seconds)
    frames = []
    while (f := src.take()) is not None:
        frames.append(f)
    src.stop()
    return frames


def test_first_start_loads_soundcard_and_records(fake_windows):
    src = recorder.SystemAudioSource()
    frames = capture(src)
    assert src.error is None, src.error
    assert src.device_name == "Speakers (Realtek)"
    assert frames and np.abs(np.concatenate(frames)).max() > 5000


def test_restart_on_a_new_thread_still_records(fake_windows):
    """Pausing and resuming starts a new thread after soundcard is already loaded."""
    src = recorder.SystemAudioSource()
    capture(src)
    frames = capture(src)
    assert src.error is None, src.error
    assert frames
