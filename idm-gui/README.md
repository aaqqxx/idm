# IDM-GUI

PyQt6 desktop download manager styled after Internet Download Manager 6.43.

## Layout

```
idm-gui/
  core/               # download engines and task management (no Qt imports)
    manager.py        # TaskManager: persistence, scheduling, engine routing
    downloader.py     # task model, options, rate limiter, checkpointing
    http_engine.py    # segmented HTTP/HTTPS via Range
    ftp_engine.py     # segmented FTP via REST (plain ftp:// only)
    stream_engine.py  # HLS/DASH segment fetching and ordered assembly
    stream_models.py  # segment/variant types, IV and ISO-duration helpers
    hls_parser.py     # m3u8 playlist parsing
    dash_parser.py    # MPD parsing
  ui/
    dialogs.py        # new-task, options, speed-limit and about dialogs
  idm_gui.py          # main window: menu, toolbar, category tree, task table
  requirements.txt
```

## Install

Requires Python 3.10+.

```bash
pip install -r requirements.txt
```

## Run

```bash
python idm_gui.py
```

## Features

- Task list with state, size, speed, ETA and last-contact columns, grouped by
  the IDM-style category tree (compressed, documents, music, programs, video,
  incomplete, complete).
- New-task, pause, resume, remove, remove-all, and global speed-limit controls.
- Segmented HTTP/HTTPS and FTP downloads with resume across restarts.
- HLS (`.m3u8`) and DASH (`.mpd`) stream downloading with rendition selection.
- Per-task and global progress reporting at 800 ms refresh intervals.

## Notes

- Tasks persist in ``~/.idm-gui/tasks.json``; partial files use a ``.part``
  suffix next to the destination and checkpoints live in ``.checkpoints``.
- ``ftps://`` is rejected explicitly; only plain ``ftp://`` is supported.
- AES-128 HLS segments require the optional ``cryptography`` package.
