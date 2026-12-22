"""Date filters, the timeline, and upgrading databases made before these existed."""

import sqlite3
from datetime import datetime

import pytest

from voicesearch import db, search
from voicesearch.config import Config
from voicesearch.server import create_app

DAY = 86400
T0 = datetime(2026, 12, 15, 9, 0).timestamp()  # Monday 9:00, local time


def add_clip(conn, started_at, lines, path=None):
    """A chunk with one stretch of speech; lines = [(offset_s, text), ...]."""
    cur = conn.execute(
        "INSERT INTO chunks (path, started_at, duration, status) VALUES (?, ?, 60, 'done')",
        (path or f"clip-{started_at}.ogg", started_at))
    chunk_id = cur.lastrowid
    conn.execute("INSERT INTO runs (chunk_id, file_offset, wall_time) VALUES (?, 0, ?)",
                 (chunk_id, started_at))
    for offset, text in lines:
        seg = conn.execute("INSERT INTO segments (chunk_id, start, end, text) VALUES (?, ?, ?, ?)",
                           (chunk_id, offset, offset + 2, text)).lastrowid
        conn.executemany("INSERT INTO words (segment_id, start, end, word) VALUES (?, ?, ?, ?)",
                         [(seg, offset + i * 0.3, offset + i * 0.3 + 0.3, w)
                          for i, w in enumerate(text.split())])
    return chunk_id


@pytest.fixture
def cfg(tmp_path):
    c = Config(data_dir=tmp_path / "data")
    c.ensure_dirs()
    db.init(c.db_path)
    with db.session(c.db_path) as conn:
        # Three days of talk, each mentioning the budget.
        add_clip(conn, T0, [(0, "morning standup about the budget"), (10, "coffee order")])
        add_clip(conn, T0 + DAY, [(0, "budget review with finance"), (5, "lunch plans")])
        add_clip(conn, T0 + 2 * DAY, [(0, "final budget approved"), (8, "weekend plans")])
    db.init(c.db_path)  # fills in spoken_at for the rows added above
    return c


# -- upgrading old databases -----------------------------------------------------------

OLD_SEGMENTS_TABLE = """
CREATE TABLE segments (
    id INTEGER PRIMARY KEY,
    chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
    start REAL NOT NULL, end REAL NOT NULL, text TEXT NOT NULL
);
"""


def test_database_from_before_this_version_is_upgraded_in_place(tmp_path):
    path = tmp_path / "index.db"
    # Build the previous version's layout: identical except segments has no spoken_at.
    old_schema = db.SCHEMA.replace(
        db.SCHEMA[db.SCHEMA.index("CREATE TABLE IF NOT EXISTS segments"):
                  db.SCHEMA.index("CREATE INDEX IF NOT EXISTS segments_chunk")],
        OLD_SEGMENTS_TABLE)
    conn = sqlite3.connect(path)
    conn.executescript(old_schema)
    conn.execute("INSERT INTO chunks (id, path, started_at, duration, status) "
                 "VALUES (1, 'a.ogg', ?, 30, 'done')", (T0,))
    # Two stretches of speech with 20 s of silence cut out between them.
    conn.execute("INSERT INTO runs VALUES (1, 0, ?)", (T0,))
    conn.execute("INSERT INTO runs VALUES (1, 10, ?)", (T0 + 30,))
    conn.execute("INSERT INTO segments (chunk_id, start, end, text) VALUES (1, 2, 5, 'first part')")
    conn.execute("INSERT INTO segments (chunk_id, start, end, text) VALUES (1, 12, 15, 'second part')")
    conn.commit()
    assert "spoken_at" not in {r[1] for r in conn.execute("PRAGMA table_info(segments)")}
    conn.close()

    db.init(path)  # what the new version does on startup

    with db.session(path) as conn:
        rows = conn.execute("SELECT text, spoken_at FROM segments ORDER BY id").fetchall()
        assert [r["text"] for r in rows] == ["first part", "second part"]  # nothing lost
        assert rows[0]["spoken_at"] == pytest.approx(T0 + 2)
        assert rows[1]["spoken_at"] == pytest.approx(T0 + 32)  # the cut-out silence counted
        assert search.search(conn, "second", since=T0 + 31, until=T0 + 33)
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(segments)")}
        assert "segments_spoken_at" in indexes
    db.init(path)  # running again changes nothing
    with db.session(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == 2


# -- date filters -----------------------------------------------------------------------

def test_word_search_within_dates(cfg):
    with db.session(cfg.db_path) as conn:
        assert len(search.search(conn, "budget")) == 3
        tuesday = search.search(conn, "budget", since=T0 + DAY - 3600, until=T0 + 2 * DAY - 3600)
        assert [r["text"] for r in tuesday] == ["budget review with finance"]
        assert len(search.search(conn, "budget", since=T0 + DAY)) == 2       # from Tuesday on
        assert len(search.search(conn, "budget", until=T0 + DAY - 1)) == 1   # up to Monday
        assert search.search(conn, "budget", since=T0 + 10 * DAY) == []


def test_browsing_a_period_without_words(cfg):
    with db.session(cfg.db_path) as conn:
        monday = search.recent(conn, since=T0 - 3600, until=T0 + DAY - 3600)
        assert [r["text"] for r in monday] == ["coffee order", "morning standup about the budget"]


# -- timeline ---------------------------------------------------------------------------

def test_jump_to_a_time_highlights_what_was_being_said(cfg):
    with db.session(cfg.db_path) as conn:
        tl = search.timeline(conn, around=T0 + DAY + 6, limit=2)  # during "lunch plans"
    texts = [r["text"] for r in tl["results"]]
    assert texts == ["coffee order", "budget review with finance", "lunch plans",
                     "final budget approved", "weekend plans"]  # oldest first
    focus = next(r for r in tl["results"] if r["segment_id"] == tl["focus_id"])
    assert focus["text"] == "lunch plans"
    assert tl["more_before"] is True and tl["more_after"] is False


def test_jump_before_anything_was_recorded(cfg):
    with db.session(cfg.db_path) as conn:
        tl = search.timeline(conn, around=T0 - 30 * DAY, limit=2)
    focus = next(r for r in tl["results"] if r["segment_id"] == tl["focus_id"])
    assert focus["text"] == "morning standup about the budget"  # the closest thing after


def test_scrolling_earlier_and_later_covers_everything_once(cfg):
    """Jump somewhere, then press Show earlier / Show later until the end, like the page does."""
    with db.session(cfg.db_path) as conn:
        tl = search.timeline(conn, around=T0 + DAY, limit=1)
        rows, more_before, more_after = tl["results"], tl["more_before"], tl["more_after"]
        while more_before:
            page = search.timeline(conn, before=rows[0]["segment_at"], limit=1)
            rows, more_before = page["results"] + rows, page["more_before"]
        while more_after:
            page = search.timeline(conn, after=rows[-1]["segment_at"], limit=1)
            rows, more_after = rows + page["results"], page["more_after"]
        everything = list(reversed(search.recent(conn)))
    assert [r["segment_id"] for r in rows] == [r["segment_id"] for r in everything]
    assert len(rows) == 6


# -- API --------------------------------------------------------------------------------

def test_api(cfg):
    client = create_app(cfg).test_client()
    r = client.get(f"/api/search?q=budget&since={T0 + DAY}").get_json()
    assert len(r["results"]) == 2 and r["limit"] == 100
    r = client.get(f"/api/search?since={T0 + 2 * DAY - 60}").get_json()
    assert [x["text"] for x in r["results"]] == ["weekend plans", "final budget approved"]
    tl = client.get(f"/api/timeline?around={T0 + 11}").get_json()
    assert tl["focus_id"] and len(tl["results"]) == 6
    assert client.get("/api/timeline").status_code == 400
    assert client.get(f"/api/timeline?around=1&after=2").status_code == 400
    assert client.get("/api/search?since=yesterday").status_code == 400


def test_new_transcripts_get_a_time(cfg, tmp_path, monkeypatch):
    """Clips transcribed by this version store spoken_at directly."""
    import numpy as np
    import soundfile as sf

    from voicesearch.importer import import_file
    from voicesearch.transcriber import Segment, TranscribeWorker, Word
    from voicesearch.vad import Vad, level_dbfs

    monkeypatch.setattr(Vad, "is_speech", lambda self, f: level_dbfs(f) > -40)

    class Backend:
        def transcribe(self, audio):
            return [Segment(0.5, 1.5, "hello there", [Word(0.5, 1.0, "hello")])]

    t = np.arange(16000 * 2) / 16000
    sf.write(tmp_path / "a.wav", np.concatenate([np.zeros(16000), 0.3 * np.sin(2 * np.pi * 220 * t)]), 16000)
    start = T0 + 5 * DAY
    import_file(cfg, tmp_path / "a.wav", start_time=start)
    TranscribeWorker(cfg, Backend()).drain()
    with db.session(cfg.db_path) as conn:
        at = conn.execute("SELECT spoken_at FROM segments WHERE text='hello there'").fetchone()[0]
    assert at == pytest.approx(start + 1 - cfg.preroll_s + 0.5, abs=0.2)
