# Internet Download Manager

Internet Download Manager is a Go-based application designed to manage and facilitate the downloading of files from the internet efficiently. This project is designed with a scale-up capability in mind, ensuring that it can handle increased workload and demand as needed.

## Features

- Easy-to-use interface for managing download tasks.
- Support for downloading files from various sources.
- Efficient download management with resume functionality.
- Detailed download progress tracking and status updates.
- Cross-platform compatibility.

## Desktop app (`idm-gui`)

`idm-gui/` is a standalone PyQt desktop client modelled on Internet Download
Manager 6.43. It does not talk to the Go server: it is its own program with its
own engine, and it is what the "download manager" experience means in this repo.

```
idm-gui/
  core/            # Qt-free engine + task management
    manager.py     # TaskManager: persistence, scheduling, run tokens, auto-retry
    downloader.py  # task model, options, rate limiter, checkpoints
    http_engine.py # segmented HTTP/HTTPS, no-length fallback, error classes
    ftp_engine.py  # segmented FTP via REST
    stream_engine.py # HLS/DASH fetch, staging, assembly
    ytdlp_engine.py  # YouTube & video pages via yt-dlp
    settings.py, sniff.py, hls_parser.py, dash_parser.py, stream_models.py
    logbook.py       # rotating log beside the task list
  ui/dialogs.py    # task, stream, options, speed-limit and about dialogs
  idm_gui.py       # main window
  test_core.py     # 224 headless checks (HTTP, HLS, DASH, manager, settings)
  test_ftp.py      # 28 checks against an in-process FTP server
  test_gui.py      # 37 checks of the window on whichever Qt binding
```

Run it with `python idm_gui.py` (or double-click `run.bat`); see
[`idm-gui/README.md`](idm-gui/README.md) for installation, proxy/stream
handling and packaging. Change history for both halves of the project lives in
[`log.md`](log.md).

## Segmented download engine

The transfer core (`internal/download`) is a multi-connection segmented downloader. Its
scheduling model follows the algorithm recovered by reverse-engineering Internet
Download Manager 6.43 with Ghidra (the `ChunksList` / `Session` / optional-connection
controller). The constants below are the actual values from that binary.

### How it works

1. **Probe.** A `HEAD` request, falling back to a one-byte `Range: bytes=0-0` GET,
   learns the object size, whether the server honours `Range` (206), and the
   `ETag` / `Last-Modified` validators needed for a safe resume. A server that
   ignores `Range` transparently degrades to a single ordered connection.
2. **Plan.** Parallelism is `remaining / min_chunk`, clamped by the user ceiling and
   the hard cap. With the default 10 KiB floor this is exactly IDM's arithmetic:
   `n = remaining / 0x2800`, `n = min(n, userMax)`, `n = min(n, 0x20)`.
3. **Execute.** A worker pool claims segments, each connection writing at its own
   file offset through `io.WriterAt`. When the pool wants to widen, `EnsureSpans`
   splits the largest *unowned* span, so the segment map grows at runtime instead of
   being fixed up front.
4. **Watchdog.** A connection that produces no bytes for `idle_timeout` (30 s,
   matching IDM) is cancelled and its span is retried on another slot.
5. **Checkpoint.** The segment table is persisted atomically; a validator mismatch
   on restart discards the checkpoint rather than risking silent corruption.

### Why it beats a naive threaded downloader

| Naive downloader | This engine |
|---|---|
| Fixed `size/N` split at start | Span map widens at runtime via `EnsureSpans` |
| One thread per `Range`, forever | Slots claim/split/steal spans as they free up |
| A stall fails the transfer | Per-connection idle watchdog + retry budget |
| Resume replays from scratch | Validated checkpoint resumes at exact offsets |
| Unbounded connections | `min(remaining/10KiB, userMax, 32)` |
| Silent overwrite of existing files | `no_overwrite` picks `name (1).ext` |
| Half-written file under the real name | Bytes stage in `.part`, renamed only on success |
| No bandwidth control | Shared token bucket caps aggregate rate |
| Fragmented on out-of-order writes | Full size preallocated before transfer starts |
| Can't download Referer/Cookie/authed links | `Request` options: headers, Referer, cookies, Basic Auth |
| Stream downloads need external ffmpeg | Native HLS + DASH with AES-128 decryption |
| YouTube/watch pages just save HTML | yt-dlp video-page engine (+ optional ffmpeg merge) |
| Whole stream pinned in memory | Segments staged on disk: 120 MiB stream ≈ 8 MiB heap |
| FTP ignored / crashes the worker | Segmented FTP via REST, one session per connection |

### Video pages (YouTube etc.)

Watch-page URLs (YouTube, Vimeo, Bilibili, …) are routed to yt-dlp
(`internal/download/ytdlp.go`, `videopage.go`), matching `idm-gui`'s
`ytdlp_engine.py`. Detection is by host, checked before HLS/DASH so a
supported site is never mistaken for a plain HTTP download of HTML.

- Requires `yt-dlp` on PATH (or `python -m yt_dlp`). Keep it updated:
  `pip install -U yt-dlp`.
- `ffmpeg` on PATH is optional but needed for full quality: YouTube often
  serves separate video+audio tracks that must be merged into one `.mp4`.
- `cookies_from_browser` (e.g. `chrome`) hands yt-dlp your browser login
  cookies so YouTube's "Sign in to confirm you're not a bot" wall passes.
- The finished file is published through the same local/S3 sink as other
  engines.

```yaml
download:
  engine:
    enable_video_page_detection: true
    cookies_from_browser: ""   # chrome / firefox / edge / ...
    cookies_file: ""           # Netscape cookies.txt (preferred in Cloud Agents)
    yt_dlp_binary: ""          # empty = PATH lookup
    proxy: ""                  # e.g. http://127.0.0.1:7890
    prefer_height: 0           # shared with HLS/DASH
```

When `deno` is on PATH, the yt-dlp engine also passes
`--js-runtimes deno --remote-components ejs:github` so YouTube's player
challenge can run.

### Verify a video download (share link)

Cloud Agent VMs often sit outside China. Uploading a 150 MB 4K file to
阿里云盘 from there can crawl at ~0.05 MB/s, while an anonymous
[gofile](https://gofile.io) upload finishes in seconds. Use the helper
script when you need a human to download and eyeball quality:

```bash
# Desktop: pull Chrome cookies, prefer 4K, share via gofile
python3 scripts/verify_video_download.py \
  --url 'https://www.youtube.com/watch?v=VIDEO_ID' \
  --cookies-from-browser chrome \
  --height 2160

# Headless / Cloud Agent: Netscape cookies.txt from the browser extension
python3 scripts/verify_video_download.py \
  --url 'https://www.youtube.com/watch?v=VIDEO_ID' \
  --cookies /path/to/cookies.txt \
  --height 2160

# Or verify + share an already-downloaded file
python3 scripts/verify_video_download.py --file ./clip.4k.mp4 --share gofile
```

The script writes `verify-output/verify-report.json` with `sha256`,
ffprobe summary (codec / resolution / fps), and the share URL.
`--share aliyun` is available when `ALIYUNDRIVE_REFRESH_TOKEN` is set,
but prefer gofile from overseas hosts.

```bash
make verify-video URL='https://www.youtube.com/watch?v=VIDEO_ID' HEIGHT=2160
# optional: COOKIES=/path/to/cookies.txt  or  BROWSER=chrome
```

### Adaptive streaming (HLS / DASH)

`.m3u8` and `.mpd` URLs are routed to a separate stream engine
(`internal/download/hls.go`, `dash.go`, `media.go`). Format detection is by
**content**, not extension, because signed URLs routinely hide it.

- **HLS**: master → media playlist walk, `EXT-X-BYTERANGE` slicing,
  `EXT-X-MAP` init segments, and AES-128-CBC decryption (PKCS#7 trim, IV
  derived from the media sequence when absent).
- **DASH**: `SegmentTemplate` (number- and time-based), `SegmentTimeline`,
  `SegmentList`, ISO-8601 durations, `$Number%05d$` padding, and init segments.
- **Rendition selection**: `prefer_height` picks the largest rendition that fits
  (e.g. 720 → the 720p variant), falling back to the best available.
- **Segments are staged on disk**, then concatenated in index order and
  published atomically via `.part` + rename. A long stream therefore costs a
  flat amount of memory: a 120 MiB transfer peaks at ~8 MiB of heap.
- **Resume** reuses already-staged segments, so an interrupted stream does not
  refetch its whole prefix.

```yaml
download:
  engine:
    enable_stream_detection: true
    prefer_height: 0   # 1080 / 720 / ...; 0 = best available
```

### FTP

`ftp://` URLs are routed to a segmented FTP engine
(`internal/download/ftp.go`, `ftp_session.go`). Format routing is by URL
scheme, not the `DownloadType` enum, because that enum is a wire-protocol
contract shared with clients.

- One **control + data connection pair per worker**: a single FTP control
  connection serves exactly one data stream, so parallelism means multiple
  sessions. This matches how IDM's FTP grabber works.
- **Parallelism via `REST`**: FTP has no Range header; each connection
  restarts the transfer at its own absolute offset and writes straight into
  the sink at that offset.
- `TYPE I` is forced — ASCII mode would corrupt binary payloads and silently
  shift byte offsets, which would break segmented writes.
- Retries with backoff, a 30s idle watchdog on the data connection, resume
  from a validated segment table, and the same preallocation / `.part`
  staging / no-overwrite behaviour as HTTP.

```yaml
# no extra config; ftp:// URLs work with the shared engine settings
```

### Tuning

```yaml
download:
  engine:
    max_connections: 16      # user ceiling
    hard_cap: 32             # absolute cap (IDM: 0x20)
    min_chunk_size: 10240    # one connection per 10 KiB (IDM: 0x2800)
    min_work_unit: 262144    # smallest runtime split
    idle_timeout: "30s"      # stall watchdog (IDM: 0x1e seconds)
    max_retries: 5
    buffer_size: 131072
    enable_resume: true
    state_directory: ""      # default: <download_dir>/.checkpoints
    max_bytes_per_second: 0  # aggregate cap; 0 = unlimited
    no_overwrite: true       # never clobber an existing file
    disable_preallocate: false
    # Request customisation for gated downloads:
    referer: ""              # CDN Referer check
    headers: {}              # extra headers (Range/Content-Length rejected)
    cookies: []              # ["session=abc123"]
    username: ""             # HTTP Basic Auth
    password: ""
    # Streaming:
    enable_stream_detection: true
    prefer_height: 0
```

### Tests

```bash
go test ./internal/download/ -race

# live check against a real server:
IDM_LIVE_URL=https://example.com/bigfile.bin go test ./internal/download -run TestLiveDownload -v

# verify the throttle end to end (rate stays near the cap):
IDM_LIVE_URL=https://example.com/bigfile.bin IDM_LIVE_LIMIT=2000000 \
  go test ./internal/download -run TestLiveDownload -v
```

## Installation

To install Internet Download Manager, follow these steps:

1. Clone the repository:

```bash
git clone https://github.com/maxuanquang/idm.git
```

2. Navigate to the project directory:

```bash
cd idm
```

3. Build project:

```bash
make build
```

4. Start all necessary services:

```bash
make docker-compose-prod-up
```

5. After all services have started up, we can start the project:

```bash
make run
```

## Usage

Once installed, you can use Internet Download Manager to efficiently manage your download tasks. The application provides a user-friendly interface for adding, resuming downloads.

To start using Internet Download Manager:

1. Access the HTTP server at `localhost:8081`.
2. Use the interface to add download tasks by providing the URL of the file you want to download.
3. Monitor the progress of your downloads and manage them as needed.
