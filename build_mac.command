#!/bin/bash
# Builds VoiceSearch.app on this Mac. Double-click to run. Takes a few minutes.
cd "$(dirname "$0")" || exit 1
if ! command -v python3 >/dev/null; then
  echo "Python is not installed. Get it from python.org, then double-click this file again."
  read -r -p "Press Enter to close."
  exit 1
fi
set -e
trap 'echo; echo "Something went wrong. Scroll up to see the error."; read -r -p "Press Enter to close."' ERR
echo "Setting up (this downloads about 500 MB the first time)..."
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip >/dev/null
python install.py --build
echo "Building the app..."
pyinstaller VoiceSearch.spec --noconfirm
echo
echo "Done! Drag VoiceSearch from the window that opens into your Applications folder."
open dist
read -r -p "Press Enter to close."
