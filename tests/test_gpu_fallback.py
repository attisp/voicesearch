"""A PC with an NVIDIA card but no CUDA libraries: the GPU looks available, then fails with
'Library cublas64_12.dll is not found' on first use. Transcription must fall back to the CPU."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from voicesearch import config
from voicesearch.transcriber import WhisperBackend

CUBLAS_ERROR = "Library cublas64_12.dll is not found or cannot be loaded"


class FakeWhisperModel:
    created = []

    def __init__(self, name, device, compute_type):
        if device == "cuda" and FakeWhisperModel.fail_on_load:
            raise RuntimeError("CUDA failed with error no CUDA-capable device is detected")
        self.device = device
        self.calls = 0
        FakeWhisperModel.created.append((device, compute_type))

    def transcribe(self, audio, **kwargs):
        self.calls += 1
        if self.device == "cuda" and self.calls > FakeWhisperModel.gpu_ok_calls:
            raise RuntimeError(CUBLAS_ERROR)
        word = SimpleNamespace(start=0.1, end=0.4, word=" hello")
        seg = SimpleNamespace(start=0.0, end=0.5, text=" hello", words=[word])
        return iter([seg]), None


@pytest.fixture
def fake_gpu(monkeypatch):
    import ctranslate2
    import faster_whisper
    FakeWhisperModel.created = []
    FakeWhisperModel.gpu_ok_calls = 0
    FakeWhisperModel.fail_on_load = False
    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeWhisperModel)
    monkeypatch.setattr(ctranslate2, "get_cuda_device_count", lambda: 1)
    return FakeWhisperModel


def test_missing_cublas_falls_back_to_cpu(fake_gpu):
    b = WhisperBackend(device="auto")
    out = b.transcribe(np.zeros(16000, dtype=np.float32))
    assert out[0].text == "hello" and out[0].words[0].word == "hello"
    assert b.device == "cpu"
    assert [d for d, _ in fake_gpu.created] == ["cuda", "cpu"]
    assert fake_gpu.created[1] == ("cpu", "int8")


def test_gpu_failing_later_still_falls_back(fake_gpu):
    fake_gpu.gpu_ok_calls = 1  # the startup test passes, the real clip fails
    b = WhisperBackend(device="auto")
    out = b.transcribe(np.zeros(16000, dtype=np.float32))
    assert out[0].text == "hello" and b.device == "cpu"


def test_gpu_failing_to_load_falls_back(fake_gpu):
    fake_gpu.fail_on_load = True
    b = WhisperBackend(device="auto")
    assert b.transcribe(np.zeros(16000, dtype=np.float32))[0].text == "hello"
    assert b.device == "cpu"


def test_working_gpu_is_used(fake_gpu):
    fake_gpu.gpu_ok_calls = 99
    b = WhisperBackend(device="auto")
    b.transcribe(np.zeros(16000, dtype=np.float32))
    assert b.device == "cuda" and len(fake_gpu.created) == 1


def test_forced_cpu_never_touches_gpu(fake_gpu):
    b = WhisperBackend(device="cpu")
    b.transcribe(np.zeros(16000, dtype=np.float32))
    assert [d for d, _ in fake_gpu.created] == ["cpu"]


def test_forced_cuda_reports_the_error(fake_gpu):
    with pytest.raises(RuntimeError, match="cublas"):
        WhisperBackend(device="cuda").transcribe(np.zeros(16000, dtype=np.float32))


def test_old_settings_file_gains_new_options(tmp_path):
    (tmp_path / "settings.json").write_text('{"model": "small"}')
    cfg = config.load(tmp_path)
    assert cfg.model == "small" and cfg.device == "auto"
    saved = json.loads((tmp_path / "settings.json").read_text())
    assert saved["model"] == "small" and saved["device"] == "auto"
