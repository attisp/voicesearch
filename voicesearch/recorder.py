"""Live capture: microphone + computer audio (calls, videos) -> mix -> VAD -> Chunker.

Each source captures on its own thread and hands over 30 ms frames at 16 kHz. A mixer thread
ticks every 30 ms, adds up whatever each source has, and feeds the result to the speech
detector and the chunker. Mixing both into one stream means one search finds what you said
and what the other people on a call said.
"""

import ctypes
import logging
import sys
import threading
import time
from collections import deque

import numpy as np

from .chunker import Chunker
from .config import FRAME_MS, FRAME_SAMPLES, SAMPLE_RATE, Config
from .vad import Vad, level_dbfs

log = logging.getLogger("voicesearch")

FRAME_S = FRAME_MS / 1000
PRIME_FRAMES = 3    # each source buffers 90 ms before it is mixed, to smooth out jitter...
MAX_PRIME = 70      # ...more (up to ~2 s) if it keeps running dry, e.g. audio arriving in bursts
MAX_BACKLOG = 120   # beyond 3.6 s of buffered audio, drop the oldest so sources stay in step


def _on_windows() -> bool:
    return sys.platform == "win32"


def list_input_devices() -> list[dict]:
    import sounddevice as sd
    out = []
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            out.append({"index": i, "name": d["name"], "default_rate": d["default_samplerate"]})
    return out


class Reframer:
    """Turns mono float audio at any rate, in blocks of any size, into 16 kHz int16 frames."""

    def __init__(self, in_rate: int):
        self.in_rate = int(in_rate)
        self._step = self.in_rate / SAMPLE_RATE
        self._pending = np.zeros(0, np.float32)  # input not yet resampled
        self._pos = 0.0                          # next output position within _pending
        self._out = np.zeros(0, np.float32)      # resampled audio not yet framed

    def push(self, block: np.ndarray) -> list[np.ndarray]:
        p = np.concatenate([self._pending, np.asarray(block, np.float32).ravel()])
        if self.in_rate == SAMPLE_RATE:
            resampled, self._pending = p, p[:0]
        elif self.in_rate % SAMPLE_RATE == 0:
            # e.g. 48 kHz: average each group of 3 samples (also filters out high pitches).
            r = self.in_rate // SAMPLE_RATE
            n = len(p) // r * r
            resampled, self._pending = p[:n].reshape(-1, r).mean(axis=1), p[n:]
        else:
            # e.g. 44.1 kHz: linear interpolation, carrying the position across blocks.
            n_out = int(np.floor((len(p) - 1 - self._pos) / self._step)) + 1 if len(p) > 1 else 0
            if n_out > 0:
                x = self._pos + self._step * np.arange(n_out)
                resampled = np.interp(x, np.arange(len(p)), p).astype(np.float32)
                next_pos = x[-1] + self._step
                drop = min(int(np.floor(next_pos)), len(p))
                self._pending, self._pos = p[drop:], next_pos - drop
            else:
                resampled, self._pending = p[:0], p

        self._out = np.concatenate([self._out, resampled])
        frames = []
        while len(self._out) >= FRAME_SAMPLES:
            f, self._out = self._out[:FRAME_SAMPLES], self._out[FRAME_SAMPLES:]
            frames.append((np.clip(f, -1, 1) * 32767).astype(np.int16))
        return frames


class Source:
    """Something that produces 30 ms frames. Subclasses capture; the mixer calls take()."""

    kind = "source"
    label = "Source"

    def __init__(self):
        self.active = False
        self.error: str | None = None
        self.dropped = 0
        self._buf: deque[np.ndarray] = deque()
        self._lock = threading.Lock()
        self._priming = True
        self._prime_target = PRIME_FRAMES

    def start(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError

    def _put(self, frames: list[np.ndarray]) -> None:
        if frames:
            with self._lock:
                self._buf.extend(frames)

    def take(self) -> np.ndarray | None:
        with self._lock:
            if self._priming:
                if len(self._buf) < self._prime_target:
                    return None
                self._priming = False
            if not self._buf:
                # Ran dry: buffer up again, and keep a deeper buffer from now on, so a device
                # that delivers audio in bursts plays smoothly instead of in pieces.
                self._priming = True
                self._prime_target = min(self._prime_target * 2, MAX_PRIME)
                return None
            while len(self._buf) > MAX_BACKLOG:
                self._buf.popleft()
                self.dropped += 1
            return self._buf.popleft()

    def _clear(self) -> None:
        with self._lock:
            self._buf.clear()
            self._priming = True
            self._prime_target = PRIME_FRAMES

    def status(self) -> dict:
        return {"kind": self.kind, "label": self.label, "active": self.active, "error": self.error}


class MicSource(Source):
    kind = "mic"
    label = "Microphone"

    def __init__(self, device: int | str | None = None):
        super().__init__()
        self.device = device
        self._stream = None

    def start(self) -> None:
        try:
            import sounddevice as sd
        except OSError as e:  # PortAudio missing (Linux: install libportaudio2)
            self.error = f"Microphone: audio library not available: {e}"
            raise RuntimeError(self.error) from e
        if self._stream is not None:
            return
        last_error = None
        # Ask for 16 kHz directly; if the device refuses, record at its own rate and convert.
        for rate in (SAMPLE_RATE, None):
            try:
                if rate is None:
                    rate = int(sd.query_devices(self.device, "input")["default_samplerate"])
                reframer = Reframer(rate)

                def callback(indata, frames, time_info, status, reframer=reframer):
                    self._put(reframer.push(indata[:, 0]))

                stream = sd.InputStream(samplerate=rate, channels=1, dtype="float32",
                                        device=self.device, blocksize=rate * FRAME_MS // 1000,
                                        callback=callback)
                stream.start()
                self._stream = stream
                self.active, self.error = True, None
                return
            except Exception as e:  # noqa: BLE001 - report any audio backend error
                last_error = e
        self.error = f"Microphone: {last_error}"
        raise RuntimeError(self.error)

    def stop(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None
        self.active = False
        self._clear()


class SystemAudioSource(Source):
    """Records what the computer plays: the other side of calls, videos, and so on.

    Windows and Linux record the default output device directly ("loopback"). macOS has no
    built-in way, so there it records the free BlackHole virtual device if it's installed.
    If the default output changes (say, headphones plugged in), it follows the new one.
    """

    kind = "system"
    label = "Computer audio"
    RATE = 48000

    def __init__(self):
        super().__init__()
        self.device_name: str | None = None
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._ready = threading.Event()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_evt.clear()
        self._ready.clear()
        self.error = None
        self._thread = threading.Thread(target=self._run, name="system-audio", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=8)
        if not self.active:
            error = self.error or "Computer audio: no response from the audio system"
            self.stop()
            self.error = error
            raise RuntimeError(error)

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        self.active = False
        self._clear()

    # -- capture thread ---------------------------------------------------------

    def _run(self) -> None:
        try:
            # Import BEFORE touching COM: on Windows, soundcard sets COM up for the thread that
            # first imports it, and refuses to load if that thread had already done so itself.
            import soundcard as sc
        except Exception as e:  # noqa: BLE001
            self.error = f"Computer audio: library not available ({e})"
            self._ready.set()
            return

        com_initialized = False
        if _on_windows():
            # Windows audio (WASAPI) needs COM on every thread that uses it. The import only
            # covers the first thread; a restart (pause, then resume) runs on a new one.
            # 0 = set up now, 1 = was already set up; both must be balanced when done.
            com_initialized = ctypes.windll.ole32.CoInitializeEx(None, 0) in (0, 1)
        try:
            self._capture_loop(sc)
        finally:
            self.active = False
            if com_initialized:
                ctypes.windll.ole32.CoUninitialize()

    def _capture_loop(self, sc) -> None:
        while not self._stop_evt.is_set():
            try:
                device, device_key = self._open(sc)
                with device.recorder(samplerate=self.RATE, blocksize=self._blocksize()) as rec:
                    reframer = Reframer(self.RATE)
                    self.active, self.error = True, None
                    self._ready.set()
                    log.info("Recording computer audio from %s", self.device_name)
                    next_check = time.monotonic() + 3
                    while not self._stop_evt.is_set():
                        data = rec.record(numframes=self.RATE * FRAME_MS // 1000)
                        mono = data.mean(axis=1) if data.ndim == 2 else data
                        self._put(reframer.push(mono))
                        if time.monotonic() > next_check:
                            next_check = time.monotonic() + 3
                            if self._device_key(sc) != device_key:
                                log.info("Output device changed; switching")
                                break
            except Exception as e:  # noqa: BLE001 - keep trying; the device may come back
                self.active = False
                self.error = f"Computer audio: {e}"
                log.warning("%s", self.error)
                self._ready.set()
                self._stop_evt.wait(3)

    def _blocksize(self) -> int | None:
        if _on_windows():
            # Buffer capacity: audio still arrives every ~10 ms, but up to 200 ms can wait
            # while the computer is busy (e.g. transcribing) without being lost.
            return self.RATE // 5
        if sys.platform.startswith("linux"):
            # Delivery size: without it PulseAudio/PipeWire hand over ~2 s at a time.
            return self.RATE * FRAME_MS // 1000
        return None

    def _device_key(self, sc) -> str:
        if sys.platform == "darwin":
            return "blackhole"
        return str(sc.default_speaker().id)

    def _open(self, sc):
        if sys.platform == "darwin":
            for mic in sc.all_microphones():
                if "blackhole" in mic.name.lower():
                    self.device_name = mic.name
                    return mic, "blackhole"
            raise RuntimeError("on a Mac this needs the free BlackHole driver (see the README)")
        speaker = sc.default_speaker()
        self.device_name = speaker.name
        # Match the loopback by ID, not name: names can repeat (two identical headsets) or
        # resemble a real microphone's. Windows reuses the speaker's ID; Linux adds ".monitor".
        wanted = {str(speaker.id), f"{speaker.id}.monitor"}
        for mic in sc.all_microphones(include_loopback=True):
            if mic.isloopback and str(mic.id) in wanted:
                return mic, str(speaker.id)
        mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)  # last resort
        return mic, str(speaker.id)


class Recorder:
    """Owns the sources, the mixer thread, the speech detector and the chunker."""

    def __init__(self, cfg: Config, device: int | str | None = None, on_chunk_closed=None,
                 sources: list[Source] | None = None):
        self.cfg = cfg
        self.device = device
        self.chunker = Chunker(cfg, on_chunk_closed)
        self.vad = Vad(cfg.vad_aggressiveness)
        self.level = -90.0
        self.wanted = False  # should it be recording? (False once paused, even after an error)
        self._error: str | None = None
        if sources is None:
            sources = []
            if cfg.record_microphone:
                sources.append(self._make("mic"))
            if cfg.record_system_audio:
                sources.append(self._make("system"))
        self.sources = sources
        self._mixer: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._lock = threading.RLock()

    # -- public -------------------------------------------------------------------

    @property
    def recording(self) -> bool:
        return self._mixer is not None

    @property
    def speaking(self) -> bool:
        return self.recording and self.chunker.speaking

    @property
    def error(self) -> str | None:
        errors = [self._error] if self._error else []
        errors += [s.error for s in self.sources if s.error]
        return "; ".join(errors) or None

    @error.setter
    def error(self, value: str | None) -> None:
        self._error = value

    def start(self) -> None:
        self.wanted = True
        with self._lock:
            if self.recording:
                return
            self._error = None
            started, errors = [], []
            for s in self.sources:
                try:
                    s.start()
                    started.append(s)
                except Exception as e:  # noqa: BLE001 - others may still work
                    errors.append(str(e))
            if not started:
                raise RuntimeError("; ".join(errors) or
                                   "Both the microphone and computer audio are turned off")
            self._stop_evt.clear()
            self._mixer = threading.Thread(target=self._mix, name="mixer", daemon=True)
            self._mixer.start()

    def stop(self) -> None:
        self.wanted = False
        with self._lock:
            if not self.recording:
                return
            self._stop_evt.set()
            self._mixer.join(timeout=5)
            self._mixer = None
            for s in self.sources:
                try:
                    s.stop()
                except Exception:  # noqa: BLE001
                    log.exception("Stopping %s failed", s.label)
            self.chunker.close_chunk()  # save what was recorded so far
            self.level = -90.0

    def enabled(self, kind: str) -> bool:
        return any(s.kind == kind for s in self.sources)

    def set_source(self, kind: str, on: bool) -> None:
        """Turn the microphone ("mic") or computer audio ("system") on or off, live."""
        with self._lock:
            existing = next((s for s in self.sources if s.kind == kind), None)
            if on and existing is None:
                source = self._make(kind)
                self.sources = [*self.sources, source]  # keep it listed even if start fails
                if self.recording:
                    source.start()
            elif not on and existing is not None:
                self.sources = [s for s in self.sources if s is not existing]
                existing.stop()

    def status(self) -> list[dict]:
        return [s.status() for s in self.sources]

    # -- internals ----------------------------------------------------------------

    def _make(self, kind: str) -> Source:
        return MicSource(self.device) if kind == "mic" else SystemAudioSource()

    def _mix(self) -> None:
        wall_offset = time.time() - time.monotonic()
        next_t = time.monotonic() + PRIME_FRAMES * FRAME_S
        silence = np.zeros(FRAME_SAMPLES, np.int16)
        while not self._stop_evt.is_set():
            delay = next_t - time.monotonic()
            if delay > 0:
                self._stop_evt.wait(delay)
                continue
            if -delay > 2.0:  # fell far behind (e.g. the computer slept): don't replay
                next_t = time.monotonic()
            total = None
            for s in self.sources:  # a snapshot: set_source replaces the list
                f = s.take()
                if f is not None:
                    total = f.astype(np.int32) if total is None else total + f
            frame = silence if total is None else np.clip(total, -32768, 32767).astype(np.int16)
            self.level = level_dbfs(frame)
            try:
                self.chunker.feed(frame, self.vad.is_speech(frame), next_t + wall_offset)
            except Exception as e:  # noqa: BLE001 - keep recording; show it in the window
                self._error = f"Saving audio failed: {e}"
            next_t += FRAME_S
