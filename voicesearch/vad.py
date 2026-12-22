"""Voice activity detection: is this 30 ms frame speech or not?"""

import numpy as np

from .config import SAMPLE_RATE


def level_dbfs(frame: np.ndarray) -> float:
    """Loudness of an int16 frame, from about -90 (silence) to 0 (max)."""
    rms = np.sqrt(np.mean(frame.astype(np.float32) ** 2)) / 32768
    return float(20 * np.log10(max(rms, 1e-9)))


class Vad:
    """Uses Google's WebRTC VAD when installed, else a simple loudness detector."""

    def __init__(self, aggressiveness: int = 2):
        try:
            import webrtcvad
            self._webrtc = webrtcvad.Vad(aggressiveness)
        except ImportError:
            self._webrtc = None
        self._noise_floor = -60.0

    @property
    def kind(self) -> str:
        return "webrtc" if self._webrtc else "energy"

    def is_speech(self, frame: np.ndarray) -> bool:
        if self._webrtc is not None:
            return self._webrtc.is_speech(frame.tobytes(), SAMPLE_RATE)
        # Fallback: louder than the slowly tracked background noise by 10 dB.
        db = level_dbfs(frame)
        if db < self._noise_floor:
            self._noise_floor = db
        else:
            self._noise_floor += 0.01 * (db - self._noise_floor)
        return db > max(self._noise_floor + 10, -50)
