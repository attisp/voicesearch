"""Command line entry point.

    python -m voicesearch                  record, transcribe and open the search page
    python -m voicesearch app              the desktop app (window + tray icon)
    python -m voicesearch import FILE...   add existing recordings
    python -m voicesearch search WORDS     search from the terminal
    python -m voicesearch devices          list microphones
"""

import argparse
import sys
import threading
import webbrowser
from datetime import datetime
from pathlib import Path

from . import config, db, search
from .config import Config


def build_config(args) -> Config:
    cfg = config.load(args.data_dir)
    if args.model:
        cfg.model = args.model
    if args.language:
        cfg.language = args.language
    if args.bitrate:
        cfg.bitrate_kbps = args.bitrate
    cfg.ensure_dirs()
    db.init(cfg.db_path)
    return cfg


def cmd_run(cfg: Config, args) -> None:
    from .server import create_app
    from .transcriber import TranscribeWorker

    db.recover_interrupted(cfg.db_path)
    worker = TranscribeWorker(cfg)
    worker.start()

    recorder = None
    if not args.no_mic:
        try:
            from .recorder import Recorder
            recorder = Recorder(cfg, device=args.device, on_chunk_closed=worker.poke)
            if not args.paused:
                recorder.start()
        except Exception as e:  # noqa: BLE001 - still let people search old recordings
            print(f"Microphone unavailable ({e}). Search still works.", file=sys.stderr)
            recorder = None

    url = f"http://127.0.0.1:{args.port}"
    print(f"VoiceSearch is running at {url}  (data in {cfg.data_dir})")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, (url,)).start()
    try:
        create_app(cfg, recorder, worker).run(host="127.0.0.1", port=args.port, threaded=True)
    finally:
        if recorder:
            recorder.stop()  # finishes the current chunk so nothing is lost
        worker.stop()


def cmd_import(cfg: Config, args) -> None:
    from .importer import import_file
    from .transcriber import TranscribeWorker

    db.recover_interrupted(cfg.db_path)
    for f in args.files:
        path = Path(f).expanduser()
        total, kept = import_file(cfg, path)
        print(f"Imported {path.name}: {total:.0f} s of audio, kept {kept:.0f} s of speech")
    if not args.no_transcribe:
        print(f"Transcribing with Whisper '{cfg.model}' (first run downloads the model)…")
        n = TranscribeWorker(cfg).drain()
        print(f"Done: {n} clip(s) transcribed.")


def cmd_search(cfg: Config, args) -> None:
    with db.session(cfg.db_path) as conn:
        results = search.search(conn, " ".join(args.words), order=args.order)
        for r in results:
            when = datetime.fromtimestamp(r["spoken_at"]).strftime("%Y-%m-%d %H:%M")
            snippet = r["snippet"].replace("[[", "\033[1m").replace("]]", "\033[0m")
            print(f"{when}  clip {r['chunk_id']} @ {r['play_from']:.1f}s  {snippet}")
        if not results:
            print("No matches.")


def cmd_devices(_cfg, _args) -> None:
    from .recorder import list_input_devices
    for d in list_input_devices():
        print(f"{d['index']:>3}  {d['name']}  ({d['default_rate']:.0f} Hz)")


CLI_COMMANDS = ("run", "import", "search", "devices")


def main(argv=None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["app"]:
        from .app import main as app_main
        return app_main(argv[1:])

    p = argparse.ArgumentParser(prog="voicesearch", description="Record, transcribe and search speech.")
    p.add_argument("--data-dir", help="where audio and the index are kept (default ~/VoiceSearch)")
    p.add_argument("--model", help="Whisper model: tiny, base, small, medium, large-v3 (default base)")
    p.add_argument("--language", help="language code such as en; default detects it")
    p.add_argument("--bitrate", type=float, help="Opus bitrate in kbps (default 16)")
    sub = p.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="record and serve the search page (default)")
    # Accept these both before and after "run"; the subcommand copy must not reset them.
    for sp, keep in ((p, True), (run, False)):
        d = (lambda v: v) if keep else (lambda v: argparse.SUPPRESS)
        sp.add_argument("--port", type=int, default=d(8765))
        sp.add_argument("--device", default=d(None), help="microphone index or name (see 'devices')")
        sp.add_argument("--paused", action="store_true", default=d(False), help="start with recording paused")
        sp.add_argument("--no-mic", action="store_true", default=d(False), help="search only, never record")
        sp.add_argument("--no-browser", action="store_true", default=d(False), help="don't open a browser tab")

    imp = sub.add_parser("import", help="add existing audio files")
    imp.add_argument("files", nargs="+")
    imp.add_argument("--no-transcribe", action="store_true")

    se = sub.add_parser("search", help="search from the terminal")
    se.add_argument("words", nargs="+")
    se.add_argument("--order", choices=["recent", "relevance"], default="recent")

    sub.add_parser("devices", help="list microphones")

    args = p.parse_args(argv)
    if getattr(args, "device", None) and str(args.device).isdigit():
        args.device = int(args.device)
    cfg = build_config(args)
    {"run": cmd_run, None: cmd_run, "import": cmd_import,
     "search": cmd_search, "devices": cmd_devices}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
