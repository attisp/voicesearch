"""Microphone + computer-audio capture, mixing and switching, with fake sources (no hardware)."""

import threading
import time

import numpy as np
import pytest
import soundfile as sf

from voicesearch import db
from voicesearch.config import FRAME_SAMPLES, SAMPLE_RATE, Config
from voicesearch.recorder import MAX_BACKLOG, PRIME_FRAMES, Recorder, Reframer, Source
from voicesearch.server import create_app
from voicesearch.vad import Vad, level_dbfs


def tone(seconds, rate=SAMPLE_RATE, freq=220, amp=0.3):
    t = np.arange(int(seconds * rate)) / rate
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(Vad, "is_speech", lambda self, f: level_dbfs(f) > -40)
    c = Config(data_dir=tmp_path / "data")
    c.ensure_dirs()
    db.init(c.db_path)
    return c


class FakeSource(Source):
    """Plays a prepared signal in real time, like a device would, from its own thread."""

    def __init__(self, kind, signal, rate=48000, block=1440, fail=None):
        super().__init__()
        self.kind, self.label = kind, kind
        self.signal, self.rate, self.block, self.fail = signal, rate, block, fail
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self.fail:
            self.error = self.fail
            raise RuntimeError(self.fail)
        self._stop.clear()
        self.active = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        r = Reframer(self.rate)
        t0 = time.monotonic()
        for i, start in enumerate(range(0, len(self.signal), self.block)):
            if self._stop.is_set():
                return
            self._put(r.push(self.signal[start:start + self.block]))
            # stay in real time
            time.sleep(max(0, t0 + (i + 1) * self.block / self.rate - time.monotonic()))

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join()
        self.active = False


# -- resampling -------------------------------------------------------------------------

@pytest.mark.parametrize("rate,block", [(16000, 480), (48000, 1440), (48000, 1000),
                                        (44100, 1323), (44100, 777), (32000, 512)])
def test_reframer_keeps_duration_and_pitch(rate, block):
    sig = tone(2.0, rate=rate, freq=440)
    r = Reframer(rate)
    frames = []
    for i in range(0, len(sig), block):
        frames += r.push(sig[i:i + block])
    out = np.concatenate(frames).astype(np.float32) / 32767
    assert all(len(f) == FRAME_SAMPLES and f.dtype == np.int16 for f in frames)
    assert abs(len(out) - 2.0 * SAMPLE_RATE) <= FRAME_SAMPLES  # within one frame
    spectrum = np.abs(np.fft.rfft(out))
    peak_hz = np.argmax(spectrum) * SAMPLE_RATE / len(out)
    assert peak_hz == pytest.approx(440, abs=3)                # still the same note
    assert np.max(np.abs(out)) == pytest.approx(0.3, abs=0.03)  # and the same loudness


# -- jitter buffer ----------------------------------------------------------------------

def test_bursty_source_gets_a_deeper_buffer_instead_of_gaps():
    """Audio that arrives 1 s at a time must come out continuous after the first burst."""
    s = Source()
    f = np.ones(FRAME_SAMPLES, np.int16)
    out = []
    for tick in range(400):                  # 12 s of 30 ms mixer ticks
        if tick % 33 == 0:
            s._put([f] * 33)                 # a 1 s burst every second
        out.append(s.take() is not None)
    assert all(out[200:]), "still gapping after the buffer adapted"
    assert s.dropped == 0


def test_source_buffers_before_playing_and_drops_backlog():
    s = Source()
    f = np.zeros(FRAME_SAMPLES, np.int16)
    s._put([f] * (PRIME_FRAMES - 1))
    assert s.take() is None            # still priming
    s._put([f])
    assert s.take() is not None        # primed
    s._put([f] * (MAX_BACKLOG + 10))
    s.take()
    assert s.dropped >= 10             # caught up instead of falling behind for good


# -- recorder ---------------------------------------------------------------------------

def run_recorder(cfg, sources, seconds):
    rec = Recorder(cfg, sources=sources)
    rec.start()
    time.sleep(seconds)
    rec.stop()
    return rec


def chunks(cfg):
    with db.session(cfg.db_path) as conn:
        return conn.execute("SELECT * FROM chunks ORDER BY started_at").fetchall()


def test_mixes_microphone_and_computer_audio(cfg):
    # The mic hears you at 220 Hz for the first half; the call plays 660 Hz in the second half.
    quiet = np.zeros(int(0.8 * 48000), np.float32)
    mic = np.concatenate([tone(0.8, 48000, 220), quiet, quiet])
    call = np.concatenate([quiet, tone(0.8, 48000, 660), quiet])
    rec = run_recorder(cfg, [FakeSource("mic", mic), FakeSource("system", call, rate=48000)], 2.6)
    assert rec.error is None
    [c] = chunks(cfg)
    audio, rate = sf.read(cfg.audio_dir / c["path"])
    spectrum = np.abs(np.fft.rfft(audio))
    freqs = np.fft.rfftfreq(len(audio), 1 / rate)
    strong = freqs[spectrum > spectrum.max() * 0.3]
    assert any(abs(f - 220) < 10 for f in strong), "your side is missing"
    assert any(abs(f - 660) < 10 for f in strong), "the other side of the call is missing"


def test_records_computer_audio_alone(cfg):
    call = np.concatenate([tone(1.0, 48000, 660), np.zeros(24000, np.float32)])
    rec = run_recorder(cfg, [FakeSource("system", call)], 1.8)
    assert len(chunks(cfg)) == 1 and rec.error is None


def test_one_source_failing_does_not_stop_the_other(cfg):
    call = tone(1.0, 48000, 660)
    rec = run_recorder(cfg, [FakeSource("mic", None, fail="Microphone: unplugged"),
                             FakeSource("system", call)], 1.5)
    assert len(chunks(cfg)) == 1
    assert "unplugged" in rec.error  # shown to the user


def test_all_sources_failing_is_an_error(cfg):
    rec = Recorder(cfg, sources=[FakeSource("mic", None, fail="Microphone: unplugged")])
    with pytest.raises(RuntimeError, match="unplugged"):
        rec.start()
    assert not rec.recording


def test_sources_follow_settings(cfg):
    cfg.record_microphone, cfg.record_system_audio = True, False
    assert [s.kind for s in Recorder(cfg).sources] == ["mic"]
    cfg.record_microphone, cfg.record_system_audio = False, True
    assert [s.kind for s in Recorder(cfg).sources] == ["system"]


def test_switching_sources_live(cfg, monkeypatch):
    long_call = tone(5.0, 48000, 660)
    rec = Recorder(cfg, sources=[FakeSource("system", long_call)])
    monkeypatch.setattr(rec, "_make", lambda kind: FakeSource(kind, tone(5.0, 48000, 220)))
    rec.start()
    rec.set_source("mic", True)
    assert rec.enabled("mic") and rec.sources[-1].active
    rec.set_source("system", False)
    assert not rec.enabled("system")
    rec.stop()


def test_sources_api_switches_and_remembers(cfg, monkeypatch):
    rec = Recorder(cfg, sources=[])
    monkeypatch.setattr(rec, "_make", lambda kind: FakeSource(kind, tone(1, 48000)))
    client = create_app(cfg, recorder=rec).test_client()
    assert client.post("/api/sources", json={"system": True, "mic": False}).status_code == 200
    status = client.get("/api/status").get_json()["sources"]
    assert status["system"] and not status["mic"]
    from voicesearch import config
    saved = config.load(cfg.data_dir)
    assert saved.record_system_audio is True and saved.record_microphone is False


def test_mic_library_missing_is_reported(cfg, monkeypatch):
    import builtins
    from voicesearch.recorder import MicSource
    real_import = builtins.__import__

    def no_portaudio(name, *args, **kwargs):
        if name == "sounddevice":
            raise OSError("PortAudio library not found")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_portaudio)
    call = tone(1.0, 48000, 660)
    rec = run_recorder(cfg, [MicSource(), FakeSource("system", call)], 1.2)
    assert "PortAudio" in rec.error  # visible in the window, not silently off
