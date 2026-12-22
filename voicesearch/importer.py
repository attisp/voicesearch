"""Import existing recordings (wav, mp3, m4a, ...) through the same pipeline as the mic."""

import os
from pathlib import Path

import numpy as np

from .chunker import Chunker
from .config import FRAME_SAMPLES, SAMPLE_RATE, Config
from .vad import Vad


def load_audio_16k(path: Path) -> np.ndarray:
    """Decode any audio file to 16 kHz mono int16."""
    try:
        from faster_whisper.audio import decode_audio  # uses PyAV, reads nearly any format
        audio = decode_audio(str(path), sampling_rate=SAMPLE_RATE)
    except ImportError:
        import soundfile as sf
        audio, rate = sf.read(path, dtype="float32", always_2d=True)
        audio = audio.mean(axis=1)
        if rate != SAMPLE_RATE:
            n = int(len(audio) * SAMPLE_RATE / rate)
            audio = np.interp(np.linspace(0, len(audio), n, endpoint=False),
                              np.arange(len(audio)), audio)
    return (np.clip(audio, -1, 1) * 32767).astype(np.int16)


def import_file(cfg: Config, path: Path, start_time: float | None = None) -> tuple[float, float]:
    """Returns (seconds in the original, seconds kept after dropping silence)."""
    pcm = load_audio_16k(path)
    duration = len(pcm) / SAMPLE_RATE
    if start_time is None:
        # A file's modified time is usually when the recording ended.
        start_time = os.path.getmtime(path) - duration

    chunker = Chunker(cfg)
    vad = Vad(cfg.vad_aggressiveness)
    for i in range(0, len(pcm) - FRAME_SAMPLES + 1, FRAME_SAMPLES):
        frame = pcm[i:i + FRAME_SAMPLES]
        chunker.feed(frame, vad.is_speech(frame), start_time + i / SAMPLE_RATE)
    chunker.close_chunk()
    return duration, chunker.total_samples_written / SAMPLE_RATE
