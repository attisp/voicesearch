"""Installs everything VoiceSearch needs into the Python running this script.

    python install.py            # to run from source
    python install.py --build    # also installs PyInstaller, to build the app

Why not just `pip install -r requirements.txt`? Two libraries often have no ready-made
download for brand-new Python versions, and pip then tries to compile them, which fails
with "subprocess-exited-with-error" on most computers. Neither is essential here:
- onnxruntime: faster-whisper lists it, but only uses it for a filter this app turns off.
- webrtcvad-wheels: the better speech detector; without it a simpler built-in one is used.
"""

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def pip(*args: str, quiet: bool = False) -> bool:
    cmd = [sys.executable, "-m", "pip", "install", "--prefer-binary", *args]
    print("\n>", " ".join(cmd[2:]), flush=True)
    if quiet:  # optional step: don't show pip's red errors if it's unavailable
        return subprocess.run(cmd, capture_output=True).returncode == 0
    return subprocess.run(cmd).returncode == 0


def main() -> None:
    if sys.version_info < (3, 10):
        sys.exit(f"VoiceSearch needs Python 3.10 or newer (this is {sys.version.split()[0]}).")
    print(f"Installing for Python {sys.version.split()[0]} at {sys.executable}")

    extra = ["pyinstaller"] if "--build" in sys.argv else []
    if not pip("-r", str(HERE / "requirements.txt"), *extra):
        sys.exit("\nInstalling the required libraries failed (see the error above).")

    # faster-whisper last and without its dependencies (the ones it needs, with the same
    # version limits, are in requirements.txt). Doing it last keeps pip from warning that
    # onnxruntime is missing, which is intentional.
    if not pip("--no-deps", "faster-whisper>=1.2,<2"):
        sys.exit("\nInstalling faster-whisper failed (see the error above).")

    # Optional: only take a ready-made download, never try to compile it.
    if not pip("--only-binary=:all:", "webrtcvad-wheels", quiet=True):
        print("\nNote: the WebRTC speech detector isn't available for this Python version yet."
              "\nThat's fine: VoiceSearch will use its built-in speech detector instead.")

    print("\nAll set.")


if __name__ == "__main__":
    main()
