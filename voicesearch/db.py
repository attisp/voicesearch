"""SQLite storage: audio chunks, transcript segments (full-text indexed) and words."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode = WAL;

-- One row per audio file on disk.
CREATE TABLE IF NOT EXISTS chunks (
    id          INTEGER PRIMARY KEY,
    path        TEXT NOT NULL UNIQUE,      -- relative to the audio folder
    started_at  REAL NOT NULL,             -- unix time of the first sample
    duration    REAL NOT NULL DEFAULT 0,   -- seconds of audio in the file
    size_bytes  INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'recording',  -- recording|pending|transcribing|done|error
    error       TEXT
);
CREATE INDEX IF NOT EXISTS chunks_status ON chunks(status);

-- Silence is cut out, so a chunk is several stretches of speech glued together.
-- Each run maps a position in the file back to the real clock time.
CREATE TABLE IF NOT EXISTS runs (
    chunk_id    INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
    file_offset REAL NOT NULL,             -- seconds into the file
    wall_time   REAL NOT NULL              -- unix time at that point
);
CREATE INDEX IF NOT EXISTS runs_chunk ON runs(chunk_id, file_offset);

CREATE TABLE IF NOT EXISTS segments (
    id        INTEGER PRIMARY KEY,
    chunk_id  INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
    start     REAL NOT NULL,
    end       REAL NOT NULL,
    text      TEXT NOT NULL,
    spoken_at REAL             -- unix time the segment started; for date filters and timeline
);
CREATE INDEX IF NOT EXISTS segments_chunk ON segments(chunk_id);

CREATE TABLE IF NOT EXISTS words (
    segment_id INTEGER NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
    start      REAL NOT NULL,
    end        REAL NOT NULL,
    word       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS words_segment ON words(segment_id);

-- Full-text index over segment text. Porter stemming lets "meeting" find "meetings".
CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts USING fts5(
    text, content='segments', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS segments_ai AFTER INSERT ON segments BEGIN
    INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS segments_ad AFTER DELETE ON segments BEGIN
    INSERT INTO segments_fts(segments_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
"""


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def session(db_path: Path):
    """Open a connection, commit on success, always close."""
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# Real clock time of a segment's start, from the runs table (same rule as search.wall_time).
SPOKEN_AT_SQL = """
COALESCE(
    (SELECT r.wall_time + (segments.start - r.file_offset) FROM runs r
     WHERE r.chunk_id = segments.chunk_id AND r.file_offset <= segments.start + 0.5
     ORDER BY r.file_offset DESC LIMIT 1),
    (SELECT c.started_at + segments.start FROM chunks c WHERE c.id = segments.chunk_id)
)
"""


def init(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with session(db_path) as conn:
        conn.executescript(SCHEMA)
        _upgrade(conn)


def _upgrade(conn: sqlite3.Connection) -> None:
    """Bring databases from older versions up to date. Never deletes anything."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(segments)")}
    if "spoken_at" not in columns:  # added with date filters and the timeline
        conn.execute("ALTER TABLE segments ADD COLUMN spoken_at REAL")
    # Fill in times for segments saved before the column existed (quick; runs once).
    conn.execute(f"UPDATE segments SET spoken_at = {SPOKEN_AT_SQL} WHERE spoken_at IS NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS segments_spoken_at ON segments(spoken_at)")


def recover_interrupted(db_path: Path) -> None:
    """On startup, queue anything half-finished (crash, forced quit) or failed for transcription.

    Failed clips get another try each launch, e.g. after the model download failed offline.
    """
    with session(db_path) as conn:
        conn.execute(
            "UPDATE chunks SET status = 'pending' "
            "WHERE status IN ('recording', 'transcribing', 'error')"
        )
