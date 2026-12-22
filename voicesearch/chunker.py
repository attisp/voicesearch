"""Turns a stream of 30 ms frames into Opus chunk files that contain only speech.

Used by both the live recorder and the file importer, so both store audio the same way.
"""

from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable

import numpy as np
import soundfile as sf

from . import db
from .config import FRAME_MS, SAMPLE_RATE, Config

FRAME_S = FRAME_MS / 1000


class Chunker:
    def __init__(self, cfg: Config, on_chunk_closed: Callable[[int], None] | None = None):
        self.cfg = cfg
        self.on_chunk_closed = on_chunk_closed
        self._preroll: deque[np.ndarray] = deque(maxlen=max(1, round(cfg.preroll_s / FRAME_S)))
        self._votes: deque[bool] = deque(maxlen=10)  # last 300 ms of VAD decisions
        self._hang_frames = max(1, round(cfg.hang_s / FRAME_S))
        self._silent_frames = 0
        self.speaking = False

        self._file: sf.SoundFile | None = None
        self._chunk_id: int | None = None
        self._samples_written = 0
        self._last_speech_t = 0.0
        self.total_samples_written = 0  # across all chunks, for stats

    # -- public -----------------------------------------------------------

    def feed(self, frame: np.ndarray, is_speech: bool, t: float) -> None:
        """frame: FRAME_SAMPLES int16 samples; t: unix time the frame started."""
        self._votes.append(is_speech)

        if not self.speaking:
            # Start when most of the last 300 ms sounded like speech.
            if sum(self._votes) >= 6:
                self.speaking = True
                self._silent_frames = 0
                start_t = t - len(self._preroll) * FRAME_S
                self._start_run(start_t)
                for f in self._preroll:
                    self._write(f)
                self._preroll.clear()
                self._write(frame)
                self._last_speech_t = t
            else:
                self._preroll.append(frame)
                if self._file and t - self._last_speech_t > self.cfg.close_after_s:
                    self.close_chunk()
            return

        # Speaking: keep writing, including short pauses, until it has been quiet a while.
        if self._samples_written / SAMPLE_RATE >= self.cfg.chunk_max_s:
            self.close_chunk()
            self._start_run(t)
        self._write(frame)
        if is_speech:
            self._silent_frames = 0
            self._last_speech_t = t
        else:
            self._silent_frames += 1
            if self._silent_frames >= self._hang_frames:
                self.speaking = False
                self._votes.clear()

    def close_chunk(self) -> None:
        """Finish the current file and queue it for transcription."""
        if self._file is None:
            return
        self._file.close()
        path = Path(self._file.name)
        chunk_id = self._chunk_id
        with db.session(self.cfg.db_path) as conn:
            conn.execute(
                "UPDATE chunks SET status='pending', duration=?, size_bytes=? WHERE id=?",
                (self._samples_written / SAMPLE_RATE, path.stat().st_size, chunk_id),
            )
        self._file = None
        self._chunk_id = None
        self._samples_written = 0
        self.speaking = False
        self._votes.clear()
        if self.on_chunk_closed:
            self.on_chunk_closed(chunk_id)

    # -- internals --------------------------------------------------------

    def _start_run(self, wall_time: float) -> None:
        if self._file is None:
            self._open_chunk(wall_time)
        with db.session(self.cfg.db_path) as conn:
            conn.execute(
                "INSERT INTO runs (chunk_id, file_offset, wall_time) VALUES (?, ?, ?)",
                (self._chunk_id, self._samples_written / SAMPLE_RATE, wall_time),
            )

    def _open_chunk(self, wall_time: float) -> None:
        stamp = datetime.fromtimestamp(wall_time)
        rel = Path(stamp.strftime("%Y/%m/%d")) / stamp.strftime("%H%M%S.ogg")
        full = self.cfg.audio_dir / rel
        n = 1
        while full.exists():  # two chunks in the same second (e.g. imports)
            rel = rel.with_name(f"{stamp:%H%M%S}-{n}.ogg")
            full = self.cfg.audio_dir / rel
            n += 1
        full.parent.mkdir(parents=True, exist_ok=True)
        self._file = sf.SoundFile(
            full, "w", SAMPLE_RATE, 1, format="OGG", subtype="OPUS",
            compression_level=self.cfg.opus_compression_level,
        )
        with db.session(self.cfg.db_path) as conn:
            cur = conn.execute(
                "INSERT INTO chunks (path, started_at, status) VALUES (?, ?, 'recording')",
                (rel.as_posix(), wall_time),
            )
            self._chunk_id = cur.lastrowid
        self._samples_written = 0

    def _write(self, frame: np.ndarray) -> None:
        self._file.write(frame)
        self._samples_written += len(frame)
        self.total_samples_written += len(frame)

