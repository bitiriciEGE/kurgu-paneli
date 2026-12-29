# Kurgu Paneli

**Claude edits your video, and you step in from a live timeline.**

**English** · [Türkçe](README.tr.md)

Give Claude your recording. It cuts silences and repeats, writes the subtitles and renders the video. In the panel that opens in your browser you
see what was cut, restore it, split clips with the blade, delete, move sound effects or change their level, fix subtitles and leave notes.
Claude applies your changes.

Everything runs on your own computer: the panel only listens on `127.0.0.1` and your recording is not uploaded anywhere.
Claude does read the transcript of what you say.

"Kurgu Paneli" is Turkish for "editing panel".

## Install

1. Have [Python 3.10+](https://www.python.org/downloads/) and [ffmpeg](https://ffmpeg.org/download.html) installed.
   Windows: `winget install Gyan.FFmpeg` · Mac: `brew install ffmpeg`
2. In Claude Code, run these one after the other:
   ```
   /plugin marketplace add bitiriciEGE/kurgu-paneli
   /plugin install kurgu-paneli@kurgu-paneli
   ```
3. Start a new session and write: **"Edit this video and open the panel: `<file path>`"**

The first time, Claude asks for your permission to install speech recognition (faster-whisper).

## Use

| In the panel | How |
|---|---|
| Play / stop | Space |
| Split | Blade (B), then click a clip |
| Delete | Select, Delete |
| Restore a cut | "Restore" in the list on the left |
| Move, lower or turn off an effect | Drag · pull the line on it · Delete |
| Fix a subtitle | Double-click |
| Leave a note | M |
| Undo | Ctrl+Z |

When you are done, tell Claude "I changed it" and it renders the video again. Files are kept in the `Kurgu Paneli` folder in your home folder;
your original recording is never changed.

**Language:** The panel is available in English and Turkish. Switch with the **EN / TR** button at the top right.

**Limits:** The recording needs speech. If you only give audio, you get a subtitled video on a plain background. Script commands and
instructions inside the skill are in Turkish; Claude answers in your language.

License: MIT. Tests: `python -m unittest discover tests`
