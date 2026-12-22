"""Search the transcripts and work out exactly where in the audio to start playing."""

import re
import sqlite3

_TERM = re.compile(r'"[^"]+"|\S+')


def _norm(word: str) -> str:
    return re.sub(r"[^\w']", "", word.lower())


def parse_query(q: str) -> tuple[str | None, list[str]]:
    """User text -> (safe FTS5 query, words to look for when picking the start time).

    Plain words must all appear (in any order); "quoted phrases" must appear exactly.
    """
    fts_parts, first_words = [], []
    for term in _TERM.findall(q):
        inner = term.strip('"').strip()
        words = [_norm(w) for w in inner.split() if _norm(w)]
        if not words:
            continue
        fts_parts.append('"' + " ".join(words).replace('"', '""') + '"')
        first_words.append(words[0])
    return (" ".join(fts_parts) or None), first_words


def _word_matches(word: str, term: str) -> bool:
    w = _norm(word)
    stem = term[:5] if len(term) > 5 else term  # "meetings" ~ "meeting", "dentists" ~ "dentist"
    return w.startswith(stem)


def wall_time(conn: sqlite3.Connection, chunk_id: int, offset: float) -> float | None:
    """Real clock time of a position inside a chunk file."""
    # Whisper may start a sentence a moment before the stretch of speech it belongs to
    # (inside the pre-roll), so allow half a second of slack when picking the stretch.
    row = conn.execute(
        "SELECT file_offset, wall_time FROM runs WHERE chunk_id=? AND file_offset<=? "
        "ORDER BY file_offset DESC LIMIT 1",
        (chunk_id, offset + 0.5),
    ).fetchone()
    if row is None:
        row = conn.execute("SELECT 0 AS file_offset, started_at AS wall_time FROM chunks "
                           "WHERE id=?", (chunk_id,)).fetchone()
    return None if row is None else row["wall_time"] + (offset - row["file_offset"])


def _result(conn, r, play_from: float, snippet: str) -> dict:
    return {
        "segment_id": r["id"],
        "chunk_id": r["chunk_id"],
        "start": r["start"],
        "end": r["end"],
        "play_from": play_from,
        "spoken_at": wall_time(conn, r["chunk_id"], play_from),
        "segment_at": r["spoken_at"],  # when the segment started (timeline position)
        "text": r["text"],
        "snippet": snippet,
    }


def _range(since: float | None, until: float | None) -> tuple[float, float]:
    return (float("-inf") if since is None else since,
            float("inf") if until is None else until)


def search(conn: sqlite3.Connection, q: str, order: str = "recent", limit: int = 100,
           since: float | None = None, until: float | None = None) -> list[dict]:
    """Segments containing the words, optionally only those spoken between since and until."""
    fts, first_words = parse_query(q)
    if fts is None:
        return []
    order_sql = "rank" if order == "relevance" else "s.spoken_at DESC, s.id DESC"
    rows = conn.execute(
        f"""
        SELECT s.id, s.chunk_id, s.start, s.end, s.text, s.spoken_at,
               snippet(segments_fts, 0, '[[', ']]', '…', 16) AS snip
        FROM segments_fts
        JOIN segments s ON s.id = segments_fts.rowid
        WHERE segments_fts MATCH ? AND s.spoken_at BETWEEN ? AND ?
        ORDER BY {order_sql}
        LIMIT ?
        """,
        (fts, *_range(since, until), limit),
    ).fetchall()

    results = []
    for r in rows:
        play_from = r["start"]
        words = conn.execute(
            "SELECT start, word FROM words WHERE segment_id=? ORDER BY start", (r["id"],)
        ).fetchall()
        for w in words:
            if any(_word_matches(w["word"], t) for t in first_words):
                play_from = w["start"]
                break
        results.append(_result(conn, r, play_from, r["snip"]))
    return results


_SEGMENT_COLUMNS = "id, chunk_id, start, end, text, spoken_at"


def recent(conn: sqlite3.Connection, limit: int = 100,
           since: float | None = None, until: float | None = None) -> list[dict]:
    """Newest segments first, optionally only those spoken between since and until."""
    rows = conn.execute(
        f"SELECT {_SEGMENT_COLUMNS} FROM segments WHERE spoken_at BETWEEN ? AND ? "
        "ORDER BY spoken_at DESC, id DESC LIMIT ?",
        (*_range(since, until), limit),
    ).fetchall()
    return [_result(conn, r, r["start"], r["text"]) for r in rows]


def timeline(conn: sqlite3.Connection, *, around: float | None = None,
             before: float | None = None, after: float | None = None,
             limit: int = 40) -> dict:
    """Everything said near a moment, oldest first, like reading a transcript.

    around=T: up to `limit` segments before T, the one in progress at T, and `limit` after.
    before=T / after=T: the next `limit` segments earlier / later than T (for scrolling).
    Returns {"results": [...], "more_before", "more_after": bool or None (not checked),
    "focus_id": the segment in progress at `around`}.
    """
    def earlier(t, n, inclusive=False):
        op = "<=" if inclusive else "<"
        rows = conn.execute(
            f"SELECT {_SEGMENT_COLUMNS} FROM segments WHERE spoken_at {op} ? "
            "ORDER BY spoken_at DESC, id DESC LIMIT ?", (t, n + 1)).fetchall()
        return list(reversed(rows[:n])), len(rows) > n

    def later(t, n):
        rows = conn.execute(
            f"SELECT {_SEGMENT_COLUMNS} FROM segments WHERE spoken_at > ? "
            "ORDER BY spoken_at, id LIMIT ?", (t, n + 1)).fetchall()
        return rows[:n], len(rows) > n

    more_before = more_after = None
    focus_id = None
    if around is not None:
        # Up to `limit` before T plus the segment in progress at T (the one to highlight),
        # then up to `limit` after.
        head, more_before = earlier(around, limit + 1, inclusive=True)
        tail, more_after = later(around, limit)
        rows = head + tail
        if rows:
            focus_id = (head[-1] if head else tail[0])["id"]
    elif before is not None:
        rows, more_before = earlier(before, limit)
    elif after is not None:
        rows, more_after = later(after, limit)
    else:
        rows = []
    return {
        "results": [_result(conn, r, r["start"], r["text"]) for r in rows],
        "more_before": more_before,
        "more_after": more_after,
        "focus_id": focus_id,
    }


def stats(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        """
        SELECT COUNT(*) AS chunks,
               COALESCE(SUM(duration), 0) AS seconds,
               COALESCE(SUM(size_bytes), 0) AS bytes,
               SUM(status IN ('pending', 'transcribing')) AS waiting,
               SUM(status = 'error') AS errors
        FROM chunks
        """
    ).fetchone()
    words = conn.execute("SELECT COUNT(*) FROM words").fetchone()[0]
    return {**dict(row), "waiting": row["waiting"] or 0, "errors": row["errors"] or 0,
            "words": words}
