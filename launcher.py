"""Entry point for the packaged app (PyInstaller).

Starts the desktop app. Passing a command-line subcommand (import, search, devices, run)
runs that instead, which is handy for testing a build. bootstrap.py first picks the newest
downloaded update, if there is one.
"""

import multiprocessing
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    import bootstrap

    bootstrap.run(sys.argv[1:])
