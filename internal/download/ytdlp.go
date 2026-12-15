package download

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

// YtDlpOptions configures a video-page download delegated to yt-dlp.
type YtDlpOptions struct {
	// URL is the video page address (YouTube, Vimeo, Bilibili, ...).
	URL string

	// SavePath is the final destination path the caller will read from.
	// The engine stages through a spool directory, then copies into SavePath
	// (or into SinkFactory when set).
	SavePath string

	// PreferHeight selects a rendition by height (1080, 720, ...). Zero picks
	// the best available, matching the HLS/DASH prefer_height knob.
	PreferHeight int

	// Connections is passed as yt-dlp's concurrent-fragment-downloads.
	Connections int

	// MaxRetries bounds yt-dlp retries / fragment retries.
	MaxRetries int

	// IdleTimeoutSeconds is yt-dlp's socket-timeout.
	IdleTimeoutSeconds int

	// EnableResume maps to yt-dlp continuedl.
	EnableResume bool

	// Proxy is an HTTP/SOCKS proxy URL, e.g. "http://127.0.0.1:7890".
	Proxy string

	// CookiesFromBrowser hands yt-dlp a browser profile name so it can read
	// login cookies (needed to pass YouTube's bot wall). Empty disables it.
	CookiesFromBrowser string

	// CookiesFile is a Netscape-format cookies.txt path. Prefer this in
	// headless / Cloud Agent environments where no interactive browser
	// profile is available. Ignored when empty. If both CookiesFile and
	// CookiesFromBrowser are set, CookiesFile wins.
	CookiesFile string

	// Binary overrides the yt-dlp executable. Empty means LookPath("yt-dlp")
	// with a python -m yt_dlp fallback.
	Binary string

	// Progress receives periodic updates. Completed/Total are bytes when known.
	Progress func(Progress)

	// SinkFactory, when set, publishes the finished file through the caller's
	// storage (local or S3). SavePath is still used as the object/file key
	// only when SinkFactory is nil.
	SinkFactory func(ctx context.Context, name string) (Sink, error)
}

// YtDlpResult summarises a completed video-page download.
type YtDlpResult struct {
	Path      string
	Title     string
	Bytes     int64
	Elapsed   time.Duration
	HasFFmpeg bool
}

var (
	errYtDlpMissing = errors.New("download: yt-dlp is not installed; run: pip install yt-dlp")

	// progressLine matches yt-dlp --newline progress, e.g.
	// "[download]  45.2% of  10.00MiB at  1.23MiB/s ETA 00:04"
	progressLine = regexp.MustCompile(
		`(?i)\[download\]\s+([\d.]+)%(?:\s+of\s+~?\s*([\d.]+)\s*([KMG]?i?B))?` +
			`(?:\s+at\s+([\d.]+)\s*([KMG]?i?B)/s)?`,
	)
)

// YtDlpAvailable reports whether a yt-dlp binary (or python -m yt_dlp) can be
// located. Useful for tests and startup diagnostics.
func YtDlpAvailable() bool {
	_, _, err := resolveYtDlp("")
	return err == nil
}

// FFmpegAvailable reports whether ffmpeg is on PATH (needed to merge separate
// video+audio tracks into one playable file).
func FFmpegAvailable() bool {
	_, err := exec.LookPath("ffmpeg")
	return err == nil
}

// DenoAvailable reports whether the Deno JS runtime is on PATH. YouTube's
// current player challenge needs a JS runtime; yt-dlp uses Deno when present.
func DenoAvailable() bool {
	_, err := exec.LookPath("deno")
	return err == nil
}

// FormatSelector builds the yt-dlp -f string. Prefer separate best-video +
// best-audio tracks (merged by ffmpeg) up to the configured height, then a
// single muxed stream. Height filters apply only to video — tagging audio
// with [height<=N] makes the first merge candidate fail and can strand the
// selector on a low progressive mux (e.g. 360p) even when 720p tracks exist.
// English (or en-*) audio is preferred when present; otherwise any bestaudio.
func FormatSelector(preferHeight int) string {
	const audio = "ba[language^=en]/ba"
	if preferHeight > 0 {
		h := fmt.Sprintf("[height<=%d]", preferHeight)
		return fmt.Sprintf("bv*%s+%s/b%s/bv*+%s/b/best", h, audio, h, audio)
	}
	return fmt.Sprintf("bv*+%s/b/best", audio)
}

// SingleStreamSelector is used when ffmpeg is missing: only a single muxed
// stream can be produced, never a separate video+audio pair.
func SingleStreamSelector(preferHeight int) string {
	if preferHeight > 0 {
		h := fmt.Sprintf("[height<=%d]", preferHeight)
		return fmt.Sprintf("b%s/best%s/best", h, h)
	}
	return "b/best"
}

// buildYtDlpArgs assembles the yt-dlp CLI arguments for a video-page download.
// It is split out so cookies / JS-runtime wiring can be unit-tested without
// shelling out.
func buildYtDlpArgs(opts YtDlpOptions, outtmpl string, hasFFmpeg, hasDeno bool) []string {
	format := FormatSelector(opts.PreferHeight)
	if !hasFFmpeg {
		format = SingleStreamSelector(opts.PreferHeight)
	}

	args := []string{
		"--no-playlist",
		"--newline",
		"--progress",
		"--no-warnings",
		"--quiet",
		"-f", format,
		"-o", outtmpl,
		"--retries", strconv.Itoa(opts.MaxRetries),
		"--fragment-retries", strconv.Itoa(opts.MaxRetries),
		"--extractor-retries", "1",
		"--concurrent-fragments", strconv.Itoa(opts.Connections),
		"--socket-timeout", strconv.Itoa(opts.IdleTimeoutSeconds),
	}
	if opts.EnableResume {
		args = append(args, "--continue")
	} else {
		args = append(args, "--no-continue")
	}
	if proxy := strings.TrimSpace(opts.Proxy); proxy != "" {
		args = append(args, "--proxy", proxy)
	}
	if cookies := strings.TrimSpace(opts.CookiesFile); cookies != "" {
		args = append(args, "--cookies", cookies)
	} else if browser := strings.TrimSpace(strings.ToLower(opts.CookiesFromBrowser)); browser != "" {
		args = append(args, "--cookies-from-browser", browser)
	}
	// YouTube's player JS challenge needs a runtime. Prefer Deno when present;
	// pull the remote ejs component the same way the verified Cloud Agent flow does.
	if hasDeno {
		args = append(args, "--js-runtimes", "deno", "--remote-components", "ejs:github")
	}
	if hasFFmpeg {
		args = append(args, "--merge-output-format", "mp4")
	}
	args = append(args, opts.URL)
	return args
}

// RunYtDlp downloads a video page by shelling out to yt-dlp, then publishes
// the result to SavePath (or SinkFactory).
func RunYtDlp(ctx context.Context, opts YtDlpOptions) (YtDlpResult, error) {
	if opts.URL == "" {
		return YtDlpResult{}, errors.New("download: empty URL")
	}
	if opts.SavePath == "" && opts.SinkFactory == nil {
		return YtDlpResult{}, errors.New("download: empty SavePath")
	}
	if opts.Connections <= 0 {
		opts.Connections = 8
	}
	if opts.MaxRetries <= 0 {
		opts.MaxRetries = 5
	}
	if opts.IdleTimeoutSeconds <= 0 {
		opts.IdleTimeoutSeconds = 30
	}

	bin, prefix, err := resolveYtDlp(opts.Binary)
	if err != nil {
		return YtDlpResult{}, err
	}

	spool, err := os.MkdirTemp("", "idm-ytdlp-*")
	if err != nil {
		return YtDlpResult{}, fmt.Errorf("download: create yt-dlp spool: %w", err)
	}
	defer os.RemoveAll(spool)

	hasFFmpeg := FFmpegAvailable()
	outtmpl := filepath.Join(spool, "media.%(ext)s")
	args := append([]string{}, prefix...)
	args = append(args, buildYtDlpArgs(opts, outtmpl, hasFFmpeg, DenoAvailable())...)

	start := time.Now()
	cmd := exec.CommandContext(ctx, bin, args...)
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return YtDlpResult{}, fmt.Errorf("download: yt-dlp stderr pipe: %w", err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return YtDlpResult{}, fmt.Errorf("download: yt-dlp stdout pipe: %w", err)
	}

	if err := cmd.Start(); err != nil {
		return YtDlpResult{}, fmt.Errorf("download: start yt-dlp: %w", err)
	}

	var (
		mu        sync.Mutex
		completed int64
		total     int64
		speed     int64
		errLines  []string
	)
	emit := func() {
		if opts.Progress == nil {
			return
		}
		mu.Lock()
		p := Progress{Completed: completed, Total: total, Active: 1, BytesPerS: speed, Bytes: completed}
		mu.Unlock()
		opts.Progress(p)
	}

	var wg sync.WaitGroup
	consume := func(r io.Reader) {
		defer wg.Done()
		sc := bufio.NewScanner(r)
		sc.Buffer(make([]byte, 0, 64*1024), 1024*1024)
		for sc.Scan() {
			line := strings.TrimSpace(sc.Text())
			if line == "" {
				continue
			}
			pct, tot, spd, ok := parseYtDlpProgress(line)
			if ok {
				mu.Lock()
				if tot > 0 {
					total = tot
					completed = int64(float64(tot) * pct / 100.0)
				}
				if spd > 0 {
					speed = spd
				}
				mu.Unlock()
				emit()
				continue
			}
			// Keep a short tail of non-progress lines so a failed run can
			// surface yt-dlp's own message instead of a bare exit error.
			mu.Lock()
			errLines = append(errLines, line)
			if len(errLines) > 12 {
				errLines = errLines[len(errLines)-12:]
			}
			mu.Unlock()
		}
	}
	wg.Add(2)
	go consume(stderr)
	go consume(stdout)
	wg.Wait()

	waitErr := cmd.Wait()
	if ctx.Err() != nil {
		return YtDlpResult{}, ctx.Err()
	}
	if waitErr != nil {
		mu.Lock()
		detail := strings.Join(errLines, " | ")
		mu.Unlock()
		if detail == "" {
			detail = firstLine(waitErr.Error())
		}
		return YtDlpResult{}, fmt.Errorf("download: yt-dlp failed: %s", firstLine(detail))
	}

	produced, err := findSpoolMedia(spool)
	if err != nil {
		return YtDlpResult{}, err
	}
	st, err := os.Stat(produced)
	if err != nil {
		return YtDlpResult{}, fmt.Errorf("download: stat yt-dlp output: %w", err)
	}

	destName := opts.SavePath
	if destName == "" {
		destName = filepath.Base(produced)
	}

	if opts.SinkFactory != nil {
		if err := publishViaSink(ctx, opts.SinkFactory, destName, produced, st.Size()); err != nil {
			return YtDlpResult{}, err
		}
	} else {
		if err := copyFile(produced, destName); err != nil {
			return YtDlpResult{}, err
		}
	}

	mu.Lock()
	completed = st.Size()
	if total < completed {
		total = completed
	}
	speed = 0
	mu.Unlock()
	emit()

	return YtDlpResult{
		Path:      destName,
		Bytes:     st.Size(),
		Elapsed:   time.Since(start),
		HasFFmpeg: hasFFmpeg,
	}, nil
}

func resolveYtDlp(override string) (bin string, prefix []string, err error) {
	if override = strings.TrimSpace(override); override != "" {
		if _, lookErr := exec.LookPath(override); lookErr != nil {
			return "", nil, fmt.Errorf("%w (%s)", errYtDlpMissing, override)
		}
		return override, nil, nil
	}
	if p, lookErr := exec.LookPath("yt-dlp"); lookErr == nil {
		return p, nil, nil
	}
	if p, lookErr := exec.LookPath("yt-dlp.exe"); lookErr == nil {
		return p, nil, nil
	}
	for _, py := range []string{"python", "python3", "py"} {
		if p, lookErr := exec.LookPath(py); lookErr == nil {
			return p, []string{"-m", "yt_dlp"}, nil
		}
	}
	return "", nil, errYtDlpMissing
}

func parseYtDlpProgress(line string) (pct float64, total, speed int64, ok bool) {
	m := progressLine.FindStringSubmatch(line)
	if m == nil {
		return 0, 0, 0, false
	}
	pct, err := strconv.ParseFloat(m[1], 64)
	if err != nil {
		return 0, 0, 0, false
	}
	if m[2] != "" {
		total = parseSizeToken(m[2], m[3])
	}
	if m[4] != "" {
		speed = parseSizeToken(m[4], m[5])
	}
	return pct, total, speed, true
}

func parseSizeToken(num, unit string) int64 {
	v, err := strconv.ParseFloat(num, 64)
	if err != nil {
		return 0
	}
	mult := float64(1)
	switch strings.ToUpper(unit) {
	case "KB", "KIB":
		mult = 1024
	case "MB", "MIB":
		mult = 1024 * 1024
	case "GB", "GIB":
		mult = 1024 * 1024 * 1024
	}
	return int64(v * mult)
}

func findSpoolMedia(spool string) (string, error) {
	entries, err := os.ReadDir(spool)
	if err != nil {
		return "", fmt.Errorf("download: read yt-dlp spool: %w", err)
	}
	var candidates []string
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		name := e.Name()
		// Skip yt-dlp leftovers / partials.
		if strings.HasSuffix(name, ".part") || strings.HasSuffix(name, ".ytdl") {
			continue
		}
		if strings.HasPrefix(name, "media.") {
			candidates = append(candidates, filepath.Join(spool, name))
		}
	}
	if len(candidates) == 0 {
		return "", errors.New("download: yt-dlp produced no output file")
	}
	// Prefer mp4 when several intermediates survived.
	for _, c := range candidates {
		if strings.EqualFold(filepath.Ext(c), ".mp4") {
			return c, nil
		}
	}
	return candidates[0], nil
}

func publishViaSink(
	ctx context.Context,
	factory func(context.Context, string) (Sink, error),
	name, src string,
	size int64,
) error {
	sink, err := factory(ctx, name)
	if err != nil {
		return err
	}
	defer sink.Abort(ctx)

	if err := sink.Truncate(size); err != nil {
		return err
	}
	f, err := os.Open(src)
	if err != nil {
		return fmt.Errorf("download: open yt-dlp output: %w", err)
	}
	defer f.Close()

	buf := make([]byte, 256*1024)
	var off int64
	for {
		n, readErr := f.Read(buf)
		if n > 0 {
			wn, writeErr := sink.WriterAt().WriteAt(buf[:n], off)
			if writeErr != nil {
				return fmt.Errorf("download: write yt-dlp output: %w", writeErr)
			}
			off += int64(wn)
		}
		if readErr == io.EOF {
			break
		}
		if readErr != nil {
			return fmt.Errorf("download: read yt-dlp output: %w", readErr)
		}
	}
	if err := sink.Commit(ctx); err != nil {
		return err
	}
	return nil
}

func copyFile(src, dst string) error {
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return fmt.Errorf("download: create dest dir: %w", err)
	}
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()

	out, err := os.OpenFile(dst, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	defer out.Close()

	if _, err := io.Copy(out, in); err != nil {
		return err
	}
	return out.Close()
}

func firstLine(s string) string {
	if i := strings.IndexByte(s, '\n'); i >= 0 {
		return strings.TrimSpace(s[:i])
	}
	return s
}
