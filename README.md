# VoiceSearch

Records what your microphone hears, keeps only the parts where someone is talking,
transcribes them on your own computer, and lets you search the words and play back the
exact moment they were said.

Everything stays local: audio, transcripts and the Whisper model all live on your machine,
and the search page only listens on `127.0.0.1`. The app goes online only to download the
speech model once and to look for new versions of itself; it never uploads anything.

## Get the app

You need to build the app once, on the kind of computer you want it for. There are two ways:

**A. Let GitHub build it (no Python needed on your computer)**
1. Put this folder in a GitHub repository.
2. GitHub builds it automatically. Open the repository's **Actions** tab, then the latest
   **Build apps** run, and download **VoiceSearch-Windows** or **VoiceSearch-Mac** from
   **Artifacts** at the bottom of the page. A build takes several minutes.

**B. Build it on your own computer**
1. Install Python from [python.org](https://www.python.org/downloads/). On Windows, tick
   **"Add Python to PATH"** in the installer.
2. Double-click **`build_windows.bat`** (Windows) or **`build_mac.command`** (Mac). It takes a
   few minutes and opens the folder with the finished app.

### Opening it the first time

The app isn't signed with a paid Apple or Microsoft developer certificate, so your
computer will warn you once:

- **Windows** shows "Windows protected your PC". Click **More info**, then **Run anyway**.
- **Mac** says it "cannot be opened" or "cannot verify". Open **System Settings → Privacy &
  Security**, scroll down and click **Open Anyway**. If it says the app is "damaged", run
  `xattr -cr /Applications/VoiceSearch.app` in Terminal, then open it again.
- Allow microphone access when asked.

On first use the app downloads the Whisper speech model (about 140 MB). After that it works
offline.

## Using the app

- **Search** at the top. Results update as you type, and all the words must appear (in any
  order). Put a phrase in `"quotes"` to match it exactly. `meeting` also finds `meetings`.
- **Click a result** to play from 2 seconds before the word.
- **When** limits results to Today, Yesterday, the last 7 or 30 days, or a custom range. With
  the search box empty, it lists everything said in that period.
- **Jump to** a date and time to read everything said around then, like a transcript, with
  the line being spoken at that moment highlighted. Use **Show earlier** / **Show later** to
  keep reading, and **Back to search** to return.
- **Show context** on any result opens that same view around the result, so you can hear
  what led up to it.
- **Record: Microphone / Computer audio** at the top chooses what is recorded. *Computer
  audio* is everything your computer plays: the other people on calls (Zoom, Teams, Discord,
  phone apps…), videos, and so on. Both are mixed together, so one search finds what you said
  and what they said. If you switch to headphones or another output mid-call, it follows.
- **The button at the top right** pauses and resumes recording. The bar shows the mic level,
  and the dot glows while speech is being saved.
- **Closing the window doesn't stop recording.** VoiceSearch keeps running in the tray
  (Windows, bottom right) or the menu bar (Mac, top right). Click that icon to open the
  window, pause recording, choose microphone and/or computer audio, turn on **Start when I
  log in**, open the data folder, or **Quit**. The icon turns grey while recording is paused.
- Opening the app again while it's running just brings the window back.

### Updates

The app looks for a new version every 10 minutes and downloads it in the background (about
100 KB). When it's ready, a bar appears at the top: click **Restart now**, which takes a few
seconds, or do nothing and it's used the next time you open the app. Your recordings,
transcripts and settings are kept, and if recording was paused it stays paused.

If a new version doesn't start properly, the app goes back to the previous one by itself.
Now and then an update needs new libraries, which can't be swapped live; the app then says so
and links to the download. To turn automatic updates off, set `auto_update` to `false`.

### Settings

Recordings, the search index and `settings.json` are in a folder called **VoiceSearch** in
your home folder (use "Open data folder" in the tray menu). Edit `settings.json` and restart
the app to change:

| Setting | Default | What it does |
|---|---|---|
| `record_microphone` | `true` | Record your microphone |
| `record_system_audio` | `true` | Record what the computer plays (calls, videos) |
| `model` | `"base"` | `"tiny"` is fastest; `"small"` or `"medium"` are more accurate but slower |
| `language` | `null` | e.g. `"en"`; `null` detects it automatically |
| `device` | `"auto"` | `"auto"` uses an NVIDIA graphics card if it works, otherwise the processor. `"cpu"` always uses the processor |
| `bitrate_kbps` | `16` | Audio quality. 12 is still clear; 24 sounds closer to the original |
| `vad_aggressiveness` | `2` | 0 keeps more borderline sounds, 3 drops more non-speech |
| `auto_update` | `true` | Download new versions of the app in the background |

If something goes wrong, `app.log` in the same folder says what happened.

## Running from source (for developers)

Needs Python 3.10 or newer. On Linux, also `sudo apt install libportaudio2`.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate     macOS/Linux: source .venv/bin/activate
python install.py                     # not plain "pip install -r requirements.txt"; see install.py

python -m voicesearch app             # the desktop app
python -m voicesearch                 # no window: record and open the page in your browser
python -m voicesearch --paused        # same, with recording paused
python -m voicesearch devices         # list microphones
python -m voicesearch --device 2      # record from a specific one
python -m voicesearch import talk.m4a meeting.wav   # add recordings you already have
python -m voicesearch search dentist                # search from the terminal
```

Command-line options (put them before the subcommand) override `settings.json`:

| Option | What it does |
|---|---|
| `--model`, `--language`, `--bitrate` | Same as the settings above |
| `--data-dir` | Where audio and the index go (default `~/VoiceSearch`; can be another drive) |
| `--port` | Port for the browser version (default 8765) |

The packaged app accepts the same subcommands, e.g. `VoiceSearch import talk.m4a`.

## How it works

```
mic ────────────┐
                ├─▶ mixed, 30 ms frames ─▶ speech detector ─▶ only speech kept ─▶ Opus .ogg chunks
computer audio ─┘
                                                                         │
                     search page ◀── SQLite full-text index ◀── Whisper (local, word timestamps)
```

- **Capture:** the microphone through PortAudio, and computer audio through the
  [soundcard](https://github.com/bastibe/SoundCard) library (WASAPI loopback on Windows, the
  output "monitor" on Linux). Each source is buffered a little so small timing differences
  between devices don't cause gaps, then a mixer adds them together every 30 ms.
- **Speech detection** uses Google's WebRTC detector. Recording starts when most of the last
  0.3 s sounded like speech, keeps 0.3 s from just before it, and continues through pauses
  shorter than 0.8 s.
- **Chunks** end after 30 s without speech or once they reach 5 minutes, then go into the
  transcription queue. Because silence is cut out, each chunk records which part of the
  file belongs to which real time. That is how results show when something was actually said.
- **Transcription** runs in the background with
  [faster-whisper](https://github.com/SYSTRAN/faster-whisper) and stores a start and end time
  for every word.
- **Search** uses SQLite's FTS5 full-text index with stemming. Playback uses the stored word
  times to start on the word you searched for.

Files on disk:

```
~/VoiceSearch/
  index.db                     transcripts, word times, chunk list
  audio/2026/12/19/143205.ogg  one file per stretch of conversation
```

## Storage

At 16 kbps an hour of speech takes about 7 MB. Silence is never saved, so a day with a few
hours of talking is usually 15 to 30 MB, roughly 5 to 10 GB a year. The status line in the
app shows the real total. Transcripts are tiny (a few hundred KB per hour, word timings
included).

## Things to know

- **Consent:** this records other people, including everyone on your calls. Recording laws
  differ: many places (including several US states and much of Europe) require *everyone* on
  a call to agree. Tell people you're recording, or turn off *Computer audio* for calls
  where you haven't. You're responsible for using it legally.
- **Computer audio on a Mac:** macOS has no built-in way for apps to record what it plays.
  Install the free [BlackHole](https://existential.audio/blackhole/) driver, then use the Mac's
  *Audio MIDI Setup* app to create a "Multi-Output Device" that includes your speakers and
  BlackHole, and choose it as your output. VoiceSearch finds BlackHole automatically.
  (Windows and Linux need nothing extra.)
- **Speakers vs. headphones:** with speakers, your microphone also hears the call, so it gets
  recorded twice, a few milliseconds apart. That sounds slightly echoey but transcribes fine.
  Headphones give the cleanest recording.
- **Music and videos count too:** sung or spoken audio from videos gets transcribed and stored
  as well. Turn off *Computer audio* when you don't want that.
- **Playback:** audio is stored as Opus to save space and converted to WAV as you play it,
  so it plays in any browser engine.
- **CPU or GPU:** transcription runs on the processor unless you have an NVIDIA graphics card
  *and* NVIDIA's CUDA 12 libraries installed. If the card is there but the libraries aren't
  (the usual case), the app notices and uses the processor. `base` keeps up easily on a
  modern laptop. If you use `medium` or larger without a GPU, clips may queue up during the
  day and catch up when you're quiet.
- Clips that fail to transcribe (for example, no internet for the first model download) are
  retried the next time the app starts.

## Ideas for next steps

- A delete button, plus an automatic "forget after N days" option
- Re-encode audio older than a few months at 8 kbps, or keep only the transcript
- Telling speakers apart ("diarization")
- Searching by meaning as well as exact words (embeddings)
- A settings screen inside the app instead of editing `settings.json`
- An installer (.msi / .dmg) and code signing, so there are no first-launch warnings

## Building

`VoiceSearch.spec` is the PyInstaller recipe (`pyinstaller VoiceSearch.spec --noconfirm`).
It produces `dist/VoiceSearch/` on Windows and Linux, or `dist/VoiceSearch.app` on macOS. The
app is roughly 400 MB (mostly the speech-recognition libraries) and barely shrinks when zipped.
`.github/workflows/build.yml` runs the tests and builds both apps on GitHub.

## Publishing an update

1. Change the code in `voicesearch/`.
2. Raise `voicesearch/version.txt` and describe the change in `UPDATE_NOTES.txt` (shown in
   the app).
3. Push to `main`. GitHub runs the tests and builds on Windows and Mac. If all of it passes,
   the new version goes to the `updates` branch, where installed copies find it. If anything
   fails, nothing is published.

If a change needs a new library, or touches `bootstrap.py` or `launcher.py`, also raise
`SHELL` in `bootstrap.py`; a test reminds you. Copies built earlier then ask to be rebuilt.
The address that is checked comes from `REPO` in `voicesearch/updater.py`. The repository has
to be public, because the app downloads from it without signing in. Whoever can push to it can
change the app on every computer that has it, so keep that GitHub account secure. Updates
only work in the built app, not when running from source.

## Tests

```bash
pip install pytest
python -m pytest tests
```

The tests use synthetic audio and a stand-in transcriber, so they run in under a minute
without a microphone or the Whisper model.
