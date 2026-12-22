"""End-to-end tests with a stand-in transcriber, so no Whisper model is needed."""

import numpy as np
import pytest
import soundfile as sf

from voicesearch import db, search
from voicesearch.config import SAMPLE_RATE, Config
from voicesearch.importer import import_file
from voicesearch.server import create_app
from voicesearch.transcriber import Segment, TranscribeWorker, Word
from voicesearch.vad import Vad, level_dbfs

START = 1_766_000_000.0  # fixed clock time for the fake recording


class FakeBackend:
    """Says every clip contains 'remember the dentist appointment' starting 0.5 s in."""

    def transcribe(self, audio):
        words = ["remember", "the", "dentist", "appointment"]
        ws = [Word(0.5 + i * 0.4, 0.8 + i * 0.4, w) for i, w in enumerate(words)]
        return [Segment(0.5, ws[-1].end, " ".join(words), ws)]


def tone(seconds, amp=0.3):
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return amp * np.sin(2 * np.pi * 220 * t)


def silence(seconds):
    return np.zeros(int(seconds * SAMPLE_RATE))


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    # A pure tone isn't speech to WebRTC's detector, so use loudness for these tests.
    monkeypatch.setattr(Vad, "is_speech", lambda self, f: level_dbfs(f) > -40)
    c = Config(data_dir=tmp_path / "data")
    c.ensure_dirs()
    db.init(c.db_path)
    return c


@pytest.fixture
def recording(tmp_path):
    # 2 s quiet, 3 s "speech", 40 s quiet (long enough to end the chunk), 2 s "speech", 2 s quiet
    audio = np.concatenate([silence(2), tone(3), silence(40), tone(2), silence(2)])
    path = tmp_path / "meeting.wav"
    sf.write(path, audio, SAMPLE_RATE)
    return path


def test_import_drops_silence_and_splits_chunks(cfg, recording):
    total, kept = import_file(cfg, recording, start_time=START)
    assert total == pytest.approx(49, abs=0.1)
    assert kept < 8  # ~5 s of speech plus a little padding, out of 49 s

    with db.session(cfg.db_path) as conn:
        chunks = conn.execute("SELECT * FROM chunks ORDER BY started_at").fetchall()
    assert len(chunks) == 2
    assert all(c["status"] == "pending" for c in chunks)
    # The first chunk starts just before the speech (2 s in, minus pre-roll).
    assert chunks[0]["started_at"] == pytest.approx(START + 2 - cfg.preroll_s, abs=0.2)
    # The files are real Ogg Opus at 16 kHz and far smaller than WAV.
    info = sf.info(cfg.audio_dir / chunks[0]["path"])
    assert (info.format, info.subtype, info.samplerate) == ("OGG", "OPUS", 16000)
    wav_bytes = chunks[0]["duration"] * SAMPLE_RATE * 2
    assert chunks[0]["size_bytes"] < wav_bytes / 8


def test_transcribe_then_search_finds_the_word_and_time(cfg, recording):
    import_file(cfg, recording, start_time=START)
    assert TranscribeWorker(cfg, FakeBackend()).drain() == 2

    with db.session(cfg.db_path) as conn:
        hits = search.search(conn, "dentist", order="relevance")
        assert len(hits) == 2
        first = min(hits, key=lambda h: h["spoken_at"])
        # Playback starts on the word itself, not the start of the sentence.
        assert first["play_from"] == pytest.approx(1.3)
        # ...and maps back to the real time it was said.
        expected = START + 2 - cfg.preroll_s + 1.3
        assert first["spoken_at"] == pytest.approx(expected, abs=0.2)
        assert "[[dentist]]" in first["snippet"]

        assert search.search(conn, "dentists")          # plural still matches (stemming)
        assert search.search(conn, '"dentist appointment"')
        assert not search.search(conn, '"appointment dentist"')  # phrase order matters
        assert not search.search(conn, "pizza")
        # Odd input must not raise FTS syntax errors.
        for q in ['"unclosed', "AND OR NOT", "(*)", "-", "dentist:"]:
            search.search(conn, q)

        s = search.stats(conn)
        assert s["chunks"] == 2 and s["waiting"] == 0 and s["words"] == 8


def test_web_api(cfg, recording):
    import_file(cfg, recording, start_time=START)
    TranscribeWorker(cfg, FakeBackend()).drain()
    client = create_app(cfg).test_client()

    assert b"VoiceSearch" in client.get("/").data
    results = client.get("/api/search?q=appointment").get_json()["results"]
    assert len(results) == 2
    assert len(client.get("/api/search?q=").get_json()["results"]) == 2  # recent list

    status = client.get("/api/status").get_json()
    assert status["stats"]["words"] == 8 and status["mic_available"] is False

    # The player seeks with HTTP range requests.
    r = client.get(f"/audio/{results[0]['chunk_id']}", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and len(r.data) == 100
    assert r.headers["Content-Type"] == "audio/wav" and r.data[:4] == b"RIFF"
    assert client.get("/audio/9999").status_code == 404
    assert client.post("/api/recording", json={"on": True}).status_code == 400


def test_startup_requeues_half_done_and_failed_chunks(cfg):
    with db.session(cfg.db_path) as conn:
        conn.execute("INSERT INTO chunks (path, started_at, status) VALUES ('a.ogg', 1, 'recording')")
        conn.execute("INSERT INTO chunks (path, started_at, status) VALUES ('b.ogg', 2, 'transcribing')")
        conn.execute("INSERT INTO chunks (path, started_at, status) VALUES ('c.ogg', 3, 'error')")
    db.recover_interrupted(cfg.db_path)
    with db.session(cfg.db_path) as conn:
        statuses = {r[0] for r in conn.execute("SELECT status FROM chunks")}
    assert statuses == {"pending"}

