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

The GUI runs on either **PyQt5 or PyQt6**; `qt.py` picks whichever imports and
bridges the API differences, so the rest of the code is written once. PyQt5 is
the recommended default on Windows: PyQt6 refuses to load without the WinRT
API-set DLLs (`api-ms-win-core-winrt-*`) that some systems lack, failing with
"DLL load failed while importing QtCore". If that happens, either install the
**Microsoft Visual C++ Redistributable 2015-2022 (x64)**, or simply use PyQt5.

## Run

```bash
python idm_gui.py
```

## Verify without the GUI

The engines are Qt-free, so they can be checked headlessly — real transfers
against a local HTTP server, no network needed:

```bash
python test_core.py    # 59 checks: HTTP, HLS, DASH, resume, task persistence
python test_ftp.py     # 28 checks: FTP, driven by an in-process FTP server
python test_gui.py     # 12 checks: window structure, on whichever Qt binding
```

`test_core.py` covers formatting, filename derivation, HLS and DASH parsing,
real segmented HTTP downloads verified byte-for-byte (including a
high-concurrency case that catches span double-writes), an end-to-end HLS
stream assembly, cancellation, HLS and DASH resume after cancellation,
refusal to resume against a changed playlist, and task persistence.

`test_ftp.py` runs against a purpose-built in-process FTP server
(`test_ftp_server.py`) that can inject faults. It covers single and parallel
session transfers, REST-based seeking, retry after both a rejected command and
a mid-stream disconnect, authentication failure, the explicit FTPS refusal,
cancellation, and resume (including rejecting a file whose MDTM changed).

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
- HTTP/HTTPS and FTP both resume an interrupted transfer: the checkpoint records
  each byte span, and the remote object's validator (``ETag``/``Last-Modified``
  for HTTP, ``MDTM`` for FTP) must still match, otherwise the staged bytes are
  discarded and the file is fetched again from the start.
- HLS and DASH resume one segment at a time: finished segments are stored as
  individual files in a ``.segments`` staging directory, and a manifest records
  a signature of the playlist (manifest text plus segment URLs). A resume with
  a different signature discards the staging instead of stitching to the wrong
  stream. Finished files have their staging removed once published.
- ``ftps://`` is rejected explicitly; only plain ``ftp://`` is supported.
- AES-128 HLS segments require the optional ``cryptography`` package.
