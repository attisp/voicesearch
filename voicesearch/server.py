"""Local web interface. Listens on 127.0.0.1 only, so nothing is reachable from other machines."""

import io
import threading
from pathlib import Path

import soundfile as sf
from flask import Flask, abort, jsonify, request, send_file

from . import config, db, search
from .config import Config

STATIC = Path(__file__).parent / "static"


def create_app(cfg: Config, recorder=None, worker=None, on_show=None,
               updater=None, on_restart=None) -> Flask:
    app = Flask(__name__, static_folder=None)

    @app.get("/")
    def index():
        return send_file(STATIC / "index.html")

    def time_arg(name: str) -> float | None:
        value = request.args.get(name, "").strip()
        if not value:
            return None
        try:
            return float(value)  # unix seconds
        except ValueError:
            abort(400, f"{name} must be a unix time in seconds")

    @app.get("/api/search")
    def api_search():
        """Word search (q) or the newest speech, optionally between since and until."""
        q = request.args.get("q", "").strip()
        order = request.args.get("order", "recent")
        since, until = time_arg("since"), time_arg("until")
        limit = 100
        with db.session(cfg.db_path) as conn:
            if q:
                results = search.search(conn, q, order, limit, since, until)
            else:
                results = search.recent(conn, limit, since, until)
        return jsonify(results=results, limit=limit)

    @app.get("/api/timeline")
    def api_timeline():
        """Everything said around a time (around=), or more before/after a point."""
        kwargs = {k: time_arg(k) for k in ("around", "before", "after")}
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
        if len(kwargs) != 1:
            abort(400, "Give exactly one of around, before or after")
        with db.session(cfg.db_path) as conn:
            return jsonify(search.timeline(conn, **kwargs))

    @app.get("/api/status")
    def api_status():
        with db.session(cfg.db_path) as conn:
            s = search.stats(conn)
        return jsonify(
            stats=s,
            mic_available=recorder is not None,
            recording=bool(recorder and recorder.recording),
            speaking=bool(recorder and recorder.speaking),
            level=recorder.level if recorder else -90,
            recorder_error=recorder.error if recorder else None,
            sources={"mic": recorder.enabled("mic"), "system": recorder.enabled("system"),
                     "detail": recorder.status()} if recorder else None,
            transcribing=worker.current if worker else None,
            worker_state=worker.state if worker else "idle",
            transcribe_error=worker.last_error if worker else None,
            model=cfg.model,
            data_dir=str(cfg.data_dir),
            update=updater.status() if updater else None,
        )

    @app.post("/api/recording")
    def api_recording():
        if recorder is None:
            abort(400, "Started without a microphone")
        want = bool((request.get_json(silent=True) or {}).get("on"))
        try:
            recorder.start() if want else recorder.stop()
        except RuntimeError as e:
            return jsonify(error=str(e)), 500
        return jsonify(recording=recorder.recording)

    @app.post("/api/sources")
    def api_sources():
        """Turn the microphone and/or computer audio on or off; remembered in settings.json."""
        if recorder is None:
            abort(400, "Started without a microphone")
        body = request.get_json(silent=True) or {}
        errors = []
        for kind, setting in (("mic", "record_microphone"), ("system", "record_system_audio")):
            if kind in body:
                on = bool(body[kind])
                try:
                    recorder.set_source(kind, on)
                except RuntimeError as e:
                    errors.append(str(e))
                setattr(cfg, setting, on)
        config.save(cfg)
        if errors:
            return jsonify(error="; ".join(errors)), 500
        return jsonify(ok=True)

    @app.get("/audio/<int:chunk_id>")
    def audio(chunk_id: int):
        with db.session(cfg.db_path) as conn:
            row = conn.execute("SELECT path FROM chunks WHERE id=?", (chunk_id,)).fetchone()
        if row is None:
            abort(404)
        path = (cfg.audio_dir / row["path"]).resolve()
        if cfg.audio_dir.resolve() not in path.parents or not path.exists():
            abort(404)
        # Stored as Opus to save space, played as WAV: every browser engine plays WAV
        # (the Mac app's built-in browser may not play Opus). At most ~10 MB per chunk.
        audio, rate = sf.read(path, dtype="int16")
        buf = io.BytesIO()
        sf.write(buf, audio, rate, format="WAV", subtype="PCM_16")
        buf.seek(0)
        # conditional=True answers HTTP range requests, which the player needs to seek.
        return send_file(buf, mimetype="audio/wav", conditional=True,
                         download_name=f"clip-{chunk_id}.wav", etag=False, max_age=0)

    @app.post("/api/update")
    def api_update():
        """{"action": "check"} looks for a new version now; "restart" switches to it."""
        if updater is None or not updater.enabled:
            abort(400, "Updates are not available")
        action = (request.get_json(silent=True) or {}).get("action")
        if action == "check":
            return jsonify(updater.check())
        if action == "restart" and on_restart and updater.state == "ready":
            threading.Timer(0.3, on_restart).start()  # let this answer go out first
            return jsonify(ok=True)
        abort(400, "Nothing to do")

    @app.post("/api/show")
    def api_show():
        """A second launch of the app asks the running one to show its window."""
        if on_show is None:
            abort(404)
        on_show()
        return jsonify(ok=True)

    return app
