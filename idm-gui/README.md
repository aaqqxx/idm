# IDM-GUI

PyQt desktop download manager styled after Internet Download Manager 6.43.

Runs on PyQt5 or PyQt6; the `qt.py` shim picks whichever is installed.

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
    settings.py       # user settings persistence
    sniff.py          # web-page stream-URL sniffing (m3u8/mpd in HTML)
    ytdlp_engine.py   # YouTube & video pages via yt-dlp (+ ffmpeg merge)
  ui/
    dialogs.py        # task, stream, options, speed-limit and about dialogs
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

Double-click `run.bat`: it finds a working Python, installs
missing dependencies once, and starts the app. Or run manually:

```bash
python idm_gui.py
```

## Verify without the GUI

The engines are Qt-free, so they can be checked headlessly — real transfers
against a local HTTP server, no network needed:

```bash
python test_core.py    # 224 checks: HTTP, HLS, DASH, resume, tasks, settings
python test_ftp.py     # 28 checks: FTP, driven by an in-process FTP server
python test_gui.py     # 37 checks: window structure, on whichever Qt binding
```

`test_core.py` covers formatting, filename derivation, HLS and DASH parsing,
real segmented HTTP downloads verified byte-for-byte (including a
high-concurrency case that catches span double-writes), an end-to-end HLS
stream assembly, cancellation, HLS and DASH resume after cancellation,
refusal to resume against a changed playlist, and task persistence.

It also pins the reliability work down with dedicated fixtures: a server that
advertises `Range` on `HEAD` but answers every `GET` with a full `200` body (the
file must still come out byte-perfect, not corrupt), a chunked endpoint with no
`Content-Length` at all, a server that returns `403` (must fail fast instead of
burning five retries), a cookie/`Referer`-guarded stream, a manager that is
paused and resumed before the first engine has finished (must never run two
engines on one file), a truncated `tasks.json` (quarantined, never turned into
an empty list), and a flaky link that must reconnect by itself.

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
- Web-page stream sniffing: paste a page URL, pick a detected address.
- Video pages (YouTube, Vimeo, Bilibili, etc.) via yt-dlp, with ffmpeg
  merging separate video+audio tracks into one playable file.
- Settings memory: engine tuning, concurrency, default folder, last filter
  and window layout are saved and restored on every launch.
- Task import/export (`??` menu): move unfinished tasks to another machine.
- Per-task and global progress reporting at 800 ms refresh intervals.
- Stop/resume is always safe: pausing and immediately resuming never runs two
  engines on the same file, and "stop" cannot be lost to a thread that is still
  winding down.
- Servers that lie about `Range`, answers without `Content-Length`, `403`/`404`
  failures and a full disk are reported honestly instead of corrupting the file
  or retrying forever.
- Automatic retry: a dropped connection, a stalled segment or a `503` reconnects
  on its own (3 attempts by default, 5s -> 60s backoff) and resumes from the
  checkpoint. Failures a retry cannot fix -- `403`/`404`, a full disk, an
  unsupported scheme -- fail immediately with the reason. Progress shows as
  `自动重试 2/3` in the description column; the switch and the attempt count live
  in `选项 -> 连接` and are remembered across launches.
- A damaged task list is backed up as `tasks.json.corrupt-<timestamp>` instead
  of silently starting empty.
- File names are taken from the server's `Content-Disposition` when the URL says
  nothing useful (`download.php?id=7` -> `report.pdf`), cleaned of characters
  Windows refuses (`<>:"/\|?*`, control codes, reserved names such as `CON`,
  trailing dots, over-long names), and an existing file is never replaced:
  the second copy lands as `report (1).pdf`.
- A half-written staging file counts as occupied too, otherwise two
  concurrent tasks on the same URL would share one ``.part``.
- Priority per task (highest / high / normal / low, from the right-click or
  `下载 -> 优先级` menu): when more tasks than free slots are waiting, the
  highest priority goes first instead of whoever was added first.
- A dead link is diagnosed instead of blamed on the network: when a host
  redirects to another site or drops the path, the error says so and shows the
  hop chain; a redirect loop is named too.
- Alternate addresses (`备用地址…` in the right-click menu, or the field in the
  new-task dialog): transient trouble is retried on the same host first, then
  the next mirror takes over. The other host's half file and checkpoint are
  discarded first, so two sources are never spliced into one file.
- Clipboard watcher (off by default, `查看 -> 监听剪贴板`): a copied file link,
  playlist or video page offers a one-click download. It ignores ordinary web
  pages and never pops up while the window is in the background.
- A rolling log next to the task list (`idm-gui.log`, 2 MB cap, two backups)
  records every add, start, completion, failure reason and automatic retry;
  `帮助 -> 打开日志文件` opens it.

## Using a proxy (Clash and friends)

Open `?? -> ?? -> ??` and enter the address, e.g.
`http://127.0.0.1:7890` for Clash's default HTTP proxy, or a
`socks5://127.0.0.1:1080` URL. Leave it empty for a direct connection.
Every engine honors it: segmented HTTP/FTP, HLS/DASH, and yt-dlp video
pages (including DNS -- a tunneled proxy resolves blocked domains that your
local DNS would poison). SOCK5 needs the optional `pysocks` package:
`pip install pysocks`.

The same settings block carries `Cookie`, `Referer`, extra headers and Basic
auth to the stream engine too, so a cookie-walled CDN does not end up as
"playlist found, every segment 403" -- that was the behaviour before the stream
requests were routed through the shared opener.

## Give it to someone else

Easiest: run `python build_dist.py` here. It packs everything into
`dist/IDM-GUI/` -- Python, Qt, engines, dialogs. Zip that folder and hand it
over; the recipient extracts it anywhere and double-clicks `IDM-GUI.exe`.
No Python install needed on their side.

Lighter: zip this `idm-gui/` folder. They need Python 3.10+ plus
`pip install -r requirements.txt`, then double-click `run.bat` (it finds
Python and fills in missing packages automatically).

## Downloading streams

Two ways in:

1. **Direct address**: `?? -> ??????`, paste an `.m3u8` / `.m3u` /
   `.mpd` URL. The stream engine plans its segments and downloads them in
   parallel, preferring the rendition set in `?? -> ???`.
2. **From a web page**: `?? -> ???????`, paste the page URL and click
   `?????`. The app fetches the page source and lists every HLS/DASH
   address it finds (video/source tags, player configs). Double-click one to
   download it.

Honest limit: only URLs visible in the page source can be found. Pages whose
player builds the stream address in JavaScript at play time (most login-walled
or heavily scripted sites) will come back empty. For those you need the direct
address -- open the browser's developer tools, network tab, play the video,
and copy the `.m3u8` request.

### Video pages (YouTube etc.)

Paste a video page URL straight into `?? -> ??????` -- no sniffing
needed. The app detects supported sites (YouTube, Vimeo, Bilibili, Youku,
iQiyi, X/Twitter, Facebook, Instagram, TikTok, Twitch, SoundCloud and more)
and routes them to yt-dlp, which resolves the real media.

YouTube often answers an anonymous request with *"Sign in to confirm you're
not a bot"*. The fix is to hand yt-dlp your browser's login cookies: open
`?? -> ??` and pick your browser under *?????? Cookie* (Firefox /
Chrome / Edge / ...). Log in to YouTube in that browser first so the cookie is
present. Leave it on *???* to disable.

Requirements, both optional but needed for video pages:

- `pip install yt-dlp` (and `pip install -U yt-dlp` to keep it current -- sites
  change often and yt-dlp ships fixes weekly).
- `ffmpeg` on PATH for full quality. YouTube serves high-resolution video and
  audio as separate tracks; without ffmpeg the app can only grab a lower-res
  pre-muxed file. Get ffmpeg from https://ffmpeg.org/download.html.

The saved file is named from the real video title and merged to `.mp4`.

## Notes

- Everything the app writes lives under ``~/.idm-gui``: ``tasks.json``, the
  rolling ``idm-gui.log``, and ``settings.json``. Deleting the folder resets
  the app to a clean state (it will not touch your downloaded files).
- A non-normal task priority is only visible in the name column's tooltip;
  the table keeps its seven columns on purpose.

- Tasks persist in ``~/.idm-gui/tasks.json``; partial files use a ``.part``
  suffix next to the destination and checkpoints live in ``.checkpoints``.
  If the file cannot be parsed at all (power loss, Task Manager), it is renamed
  to ``tasks.json.corrupt-<timestamp>`` and a warning says where it went,
  instead of the next save quietly replacing it with an empty list. A single
  unreadable *entry* is skipped while the rest of the list still loads.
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
