"""Makes the two files that installed copies of the app download as a live update.

    python make_update.py OUTPUT_FOLDER [--previous latest.json]

Raise voicesearch/version.txt and write UPDATE_NOTES.txt (one or two plain sentences, shown in
the app) first. With --previous, does nothing if that version is already published, and stops
if the code changed without a new version number, because installed copies would never see it.
"""

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path

import bootstrap

HERE = Path(__file__).resolve().parent
KEEP = {".py", ".html", ".txt"}


def build(out: Path) -> dict:
    version = (HERE / "voicesearch" / "version.txt").read_text(encoding="utf-8").strip()
    if bootstrap.parse_version(version) is None:
        sys.exit(f"voicesearch/version.txt must look like 1.2.3, not {version!r}")
    notes_file = HERE / "UPDATE_NOTES.txt"
    notes = " ".join(notes_file.read_text(encoding="utf-8").split()) if notes_file.exists() else ""

    files = {"bundle.json": json.dumps(
        {"version": version, "requires_shell": bootstrap.SHELL}).encode()}
    for f in sorted((HERE / "voicesearch").rglob("*")):
        if f.is_file() and "__pycache__" not in f.parts:
            if f.suffix not in KEEP:
                sys.exit(f"Unexpected file type in the app: {f}")
            # Same bytes whichever system builds it (git may turn \n into \r\n on Windows).
            files[f.relative_to(HERE).as_posix()] = f.read_bytes().replace(b"\r\n", b"\n")

    out.mkdir(parents=True, exist_ok=True)
    path = out / f"voicesearch-{version}.zip"
    with zipfile.ZipFile(path, "w") as z:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))  # fixed date: same code, same zip
            info.create_system = 3
            info.external_attr = 0o644 << 16
            z.writestr(info, data, zipfile.ZIP_STORED)
    content = hashlib.sha256(
        b"".join(n.encode() + b"\0" + d + b"\0" for n, d in sorted(files.items()))).hexdigest()
    latest = {"version": version, "requires_shell": bootstrap.SHELL, "notes": notes,
              "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "content": content}
    (out / "latest.json").write_text(json.dumps(latest, indent=2) + "\n", encoding="utf-8")
    return latest


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("out", type=Path)
    p.add_argument("--previous", type=Path, help="the latest.json that is published now")
    args = p.parse_args()
    previous = None
    if args.previous and args.previous.exists():  # read first: it may be the file we replace
        previous = json.loads(args.previous.read_text(encoding="utf-8"))
        version = (HERE / "voicesearch" / "version.txt").read_text(encoding="utf-8").strip()
        if bootstrap.parse_version(version) < bootstrap.parse_version(previous["version"]):
            sys.exit(f"Version {version} is older than the published {previous['version']}.")
    if previous and previous["version"] == version:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            same = build(Path(tmp))["content"] == previous["content"]
        if not same:
            sys.exit(f"The app changed but {version} is already published: raise version.txt.")
        print(f"{version} is already published; nothing to do.")
        return
    latest = build(args.out)
    print(f"Made update {latest['version']} in {args.out}")


if __name__ == "__main__":
    main()
