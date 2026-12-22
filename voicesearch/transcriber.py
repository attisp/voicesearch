"""Background transcription: picks up finished chunks and indexes every word with its time."""

import logging
import threading
from dataclasses import dataclass, field

import numpy as np
import soundfile as sf

from . import db
from .config import SAMPLE_RATE, Config
from .search import wall_time

log = logging.getLogger("voicesearch")


@dataclass
class Word:
    start: float
    end: float
    word: str


@dataclass
class Segment:
    start: float
    end: float
    text: str
    words: list[Word] = field(default_factory=list)


class WhisperBackend:
    """Runs Whisper locally with faster-whisper. Nothing leaves your computer.

    device: "auto" uses an NVIDIA GPU when it actually works, else the CPU; "cpu" or "cuda"
    force one. A GPU often exists without NVIDIA's CUDA libraries (cuBLAS, cuDNN) installed,
    which only shows up as an error on first use, so "auto" tests the GPU before trusting it
    and falls back to the CPU on any GPU error.
    """

    def __init__(self, model: str = "base", language: str | None = None, device: str = "auto"):
        self.model_name = model
        self.language = language
        self.device_pref = device
        self.device: str | None = None  # what is actually in use, once loaded
        self._model = None

    def _load(self):
        if self._model is None:
            self._model = self._create(self._first_choice())
        return self._model

    def _first_choice(self) -> str:
        if self.device_pref in ("cpu", "cuda"):
            return self.device_pref
        try:
            import ctranslate2
            return "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        except Exception:  # noqa: BLE001
            return "cpu"

    def _create(self, device: str):
        from faster_whisper import WhisperModel

        # int8 runs well on an ordinary CPU. Downloads the model on first use.
        compute_type = "int8" if device == "cpu" else "auto"
        if device == "cuda" and self.device_pref == "auto":
            try:
                model = WhisperModel(self.model_name, device=device, compute_type=compute_type)
                # Transcribing touches cuBLAS/cuDNN; loading the model may not.
                segments, _ = model.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32),
                                               language="en")
                list(segments)
            except Exception as e:  # noqa: BLE001
                log.warning("GPU not usable (%s); transcribing on the CPU instead", e)
                model = None
                return self._create("cpu")
        else:
            model = WhisperModel(self.model_name, device=device, compute_type=compute_type)
        self.device = device
        log.info("Whisper '%s' loaded on %s", self.model_name, device.upper())
        return model

    def transcribe(self, audio: np.ndarray) -> list[Segment]:
        try:
            return self._transcribe(audio)
        except Exception as e:  # noqa: BLE001
            if self.device != "cuda" or self.device_pref != "auto":
                raise
            # The GPU passed the startup test but failed now: switch to the CPU for good.
            log.warning("GPU failed while transcribing (%s); switching to the CPU", e)
            self._model = None
            self._model = self._create("cpu")
            return self._transcribe(audio)

    def _transcribe(self, audio: np.ndarray) -> list[Segment]:
        segments, _info = self._load().transcribe(
            audio,
            language=self.language,
            word_timestamps=True,
            vad_filter=False,                  # silence is already cut out before saving
            condition_on_previous_text=False,  # avoids repeating-loop mistakes
        )
        out = []
        for s in segments:
            words = [Word(w.start, w.end, w.word.strip()) for w in (s.words or [])]
            out.append(Segment(s.start, s.end, s.text.strip(), words))
        return out


class TranscribeWorker(threading.Thread):
    def __init__(self, cfg: Config, backend=None):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.backend = backend or WhisperBackend(cfg.model, cfg.language, cfg.device)
        self.current: int | None = None  # chunk being transcribed, for the UI
        self.state = "idle"              # idle | loading model | transcribing
        self.last_error: str | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()

    def poke(self, _chunk_id=None) -> None:
        """Call when a new chunk is ready so it is picked up right away."""
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        while not self._stop.is_set():
            if not self.process_one():
                self._wake.wait(timeout=5)
                self._wake.clear()

    def process_one(self) -> bool:
        """Transcribe the oldest waiting chunk. Returns False if there was nothing to do."""
        with db.session(self.cfg.db_path) as conn:
            row = conn.execute(
                "SELECT id, path FROM chunks WHERE status='pending' ORDER BY started_at LIMIT 1"
            ).fetchone()
            if row is None:
                return False
            conn.execute("UPDATE chunks SET status='transcribing' WHERE id=?", (row["id"],))

        chunk_id = row["id"]
        self.current = chunk_id
        try:
            audio, rate = sf.read(self.cfg.audio_dir / row["path"], dtype="float32")
            if rate != SAMPLE_RATE:
                raise ValueError(f"unexpected sample rate {rate}")
            if len(audio) and getattr(self.backend, "_model", True) is None:
                self.state = "loading model"  # first run downloads it (~140 MB for base)
                self.backend._load()
            self.state = "transcribing"
            segments = self.backend.transcribe(audio) if len(audio) else []
        except Exception as e:  # noqa: BLE001 - mark the chunk and move on
            self.last_error = f"{row['path']}: {e}"
            with db.session(self.cfg.db_path) as conn:
                conn.execute("UPDATE chunks SET status='error', error=? WHERE id=?",
                             (str(e), chunk_id))
            return True
        finally:
            self.current = None
            self.state = "idle"

        with db.session(self.cfg.db_path) as conn:
            conn.execute("DELETE FROM segments WHERE chunk_id=?", (chunk_id,))
            for s in segments:
                if not s.text:
                    continue
                cur = conn.execute(
                    "INSERT INTO segments (chunk_id, start, end, text, spoken_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (chunk_id, s.start, s.end, s.text, wall_time(conn, chunk_id, s.start)),
                )
                conn.executemany(
                    "INSERT INTO words (segment_id, start, end, word) VALUES (?, ?, ?, ?)",
                    [(cur.lastrowid, w.start, w.end, w.word) for w in s.words],
                )
            conn.execute("UPDATE chunks SET status='done', error=NULL WHERE id=?", (chunk_id,))
        return True

    def drain(self) -> int:
        """Transcribe everything waiting, in the calling thread. Returns how many chunks."""
        n = 0
        while self.process_one():
            n += 1
        return n

