"""VoiceSearch: record speech, transcribe it locally, search it, play the moment back."""

from pathlib import Path

__version__ = (Path(__file__).parent / "version.txt").read_text(encoding="utf-8").strip()
