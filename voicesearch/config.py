"""Settings for VoiceSearch: defaults here, overridden by settings.json and command-line options."""

import json
import os
from dataclasses import dataclass, fields
from pathlib import Path

SAMPLE_RATE = 16000          # Whisper works at 16 kHz mono; storing more is wasted space.
FRAME_MS = 30                # webrtcvad accepts 10/20/30 ms frames.
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000


@dataclass
class Config:
    data_dir: Path = Path(os.environ.get("VOICESEARCH_DATA", Path.home() / "VoiceSearch"))

    # Transcription
    model: str = "base"          # tiny, base, small, medium, large-v3 (bigger = better + slower)
    language: str | None = None  # e.g. "en"; None lets Whisper detect it
    device: str = "auto"         # auto (GPU if it works, else CPU), cpu, or cuda

    # Look for new versions of the app every few minutes and download them
    auto_update: bool = True

    # What to record
    record_microphone: bool = True
    record_system_audio: bool = True  # what the computer plays: calls, videos, ...

    # Storage
    bitrate_kbps: float = 16     # Opus target; 12-24 sounds fine for speech

    # Voice activity detection
    vad_aggressiveness: int = 2  # 0 (keeps most audio) .. 3 (drops most non-speech)
    preroll_s: float = 0.3       # audio kept from just before speech starts
    hang_s: float = 0.8          # keep recording this long after speech stops
    close_after_s: float = 30    # finish a chunk file after this much silence
    chunk_max_s: float = 300     # never let one chunk file grow past 5 minutes

    @property
    def audio_dir(self) -> Path:
        return self.data_dir / "audio"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "index.db"

    @property
    def opus_compression_level(self) -> float:
        # libsndfile exposes Opus bitrate as a 0..1 "compression level";
        # measured at 16 kHz mono: 1.0 ~ 6 kbps, 0.0 ~ 258 kbps, roughly linear.
        level = 1 - (self.bitrate_kbps - 6) / 252
        return min(1.0, max(0.0, level))

    def ensure_dirs(self) -> None:
        self.audio_dir.mkdir(parents=True, exist_ok=True)


# Settings people may change by editing settings.json in the data folder.
EDITABLE = ("record_microphone", "record_system_audio", "model", "language", "device",
            "bitrate_kbps", "vad_aggressiveness", "auto_update")


def load(data_dir: Path | None = None) -> Config:
    """Defaults, overridden by settings.json. Writes the file on first run so it's easy to find."""
    cfg = Config()
    if data_dir:
        cfg.data_dir = Path(data_dir).expanduser()
    path = cfg.data_dir / "settings.json"
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        known = {f.name for f in fields(Config)}
        for key, value in saved.items():
            if key in EDITABLE and key in known:
                setattr(cfg, key, value)
        missing = [k for k in EDITABLE if k not in saved]
        if missing and isinstance(saved, dict):  # list settings added in newer versions
            saved.update({k: getattr(cfg, k) for k in missing})
            try:
                path.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
            except OSError:
                pass
    else:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({k: getattr(cfg, k) for k in EDITABLE}, indent=2) + "\n",
                        encoding="utf-8")
    return cfg


def save(cfg: Config) -> None:
    """Write the editable settings back to settings.json, keeping anything else in it."""
    path = cfg.data_dir / "settings.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(saved, dict):
            saved = {}
    except (OSError, ValueError):
        saved = {}
    saved.update({k: getattr(cfg, k) for k in EDITABLE})
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
