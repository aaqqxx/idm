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

	// Referer and Cookie are sent as request headers for sites that gate the
	// page on them. Empty means yt-dlp uses its own defaults.
	Referer string
	Cookie  string

	// MaxBytesPerSecond caps yt-dlp with --limit-rate. Zero means unlimited.
	MaxBytesPerSecond int64

	// InitialTitle is shown immediately when the caller already knows the
	// page title, for example from oEmbed.
	InitialTitle string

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
	destinationLine = regexp.MustCompile(`(?i)^\[download\] Destination:\s+(.+)$`)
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

// FormatSelector builds the yt-dlp -f string. Prefer a merged mp4 up to the
// configured height, falling back to the best single muxed stream.
func FormatSelector(preferHeight int) string {
	height := ""
	if preferHeight > 0 {
		height = fmt.Sprintf("[height<=%d]", preferHeight)
	}
	// Height applies to video only. Audio streams have no height, so
	// ba[height<=N] matches nothing and yt-dlp falls back to a muxed 360p file.
	return fmt.Sprintf(
		"bv*%s+ba/b%s/bv*+ba/b/best%s/best",
		height, height, height,
	)
}

// SingleStreamSelector is used when ffmpeg is missing: only a single muxed
// stream can be produced, never a separate video+audio pair.
func SingleStreamSelector(preferHeight int) string {
	height := ""
	if preferHeight > 0 {
		height = fmt.Sprintf("[height<=%d]", preferHeight)
	}
	return fmt.Sprintf("b%s/best%s/best", height, height)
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
	format := FormatSelector(opts.PreferHeight)
	if !hasFFmpeg {
		format = SingleStreamSelector(opts.PreferHeight)
	}

	outtmpl := filepath.Join(spool, "media.%(ext)s")
	titleFile := filepath.Join(spool, "title.txt")
	args := append([]string{}, prefix...)
	args = append(args,
		"--no-playlist",
		"--newline",
		"--progress",
		"--no-warnings",
		"--no-simulate",
		"--print-to-file", "%(title)s", titleFile,
		"-f", format,
		"-o", outtmpl,
		"--retries", strconv.Itoa(opts.MaxRetries),
		"--fragment-retries", strconv.Itoa(opts.MaxRetries),
		"--extractor-retries", strconv.Itoa(opts.MaxRetries),
		"--concurrent-fragments", strconv.Itoa(opts.Connections),
		"--socket-timeout", strconv.Itoa(opts.IdleTimeoutSeconds),
	)
	args = append(args, jsRuntimeArgs()...)
	if opts.MaxBytesPerSecond > 0 {
		args = append(args, "--limit-rate", strconv.FormatInt(opts.MaxBytesPerSecond, 10))
	}
	if opts.EnableResume {
		args = append(args, "--continue")
	} else {
		args = append(args, "--no-continue")
	}
	if proxy := strings.TrimSpace(opts.Proxy); proxy != "" {
		args = append(args, "--proxy", proxy)
	}
	if browser := strings.TrimSpace(strings.ToLower(opts.CookiesFromBrowser)); browser != "" {
		args = append(args, "--cookies-from-browser", browser)
	}
	if referer := strings.TrimSpace(opts.Referer); referer != "" {
		args = append(args, "--add-header", "Referer:"+referer)
	}
	if cookie := strings.TrimSpace(opts.Cookie); cookie != "" {
		if LooksLikeNetscapeCookies(cookie) {
			cookiePath := filepath.Join(spool, "cookies.txt")
			if err := os.WriteFile(cookiePath, []byte(cookie), 0o600); err != nil {
				return YtDlpResult{}, fmt.Errorf("download: write cookie file: %w", err)
			}
			args = append(args, "--cookies", cookiePath)
		} else {
			args = append(args, "--add-header", "Cookie:"+cookie)
		}
	}
	if hasFFmpeg {
		args = append(args, "--merge-output-format", "mp4")
	}
	args = append(args, opts.URL)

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
		mu            sync.Mutex
		completed     int64
		total         int64
		speed         int64
		finishedBytes int64
		streamIndex   int
		stage         = "正在解析视频"
		title         = strings.TrimSpace(opts.InitialTitle)
		errLines      []string
	)
	emit := func() {
		if opts.Progress == nil {
			return
		}
		mu.Lock()
		name := ""
		if title != "" {
			name = SafeMediaFileName(title, "mp4")
		}
		p := Progress{
			Completed: completed,
			Total:     total,
			Active:    1,
			BytesPerS: speed,
			Bytes:     completed,
			Name:      name,
			Stage:     stage,
		}
		mu.Unlock()
		opts.Progress(p)
	}
	emit()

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
			if dest := destinationLine.FindStringSubmatch(line); dest != nil {
				mu.Lock()
				if streamIndex > 0 && total > 0 {
					finishedBytes += total
				}
				streamIndex++
				completed = finishedBytes
				total = 0
				stage = streamStage(streamIndex)
				if title == "" {
					title = readTitleFile(titleFile)
				}
				mu.Unlock()
				emit()
				continue
			}
			if strings.Contains(line, "[Merger]") || strings.Contains(line, "Merging formats") {
				mu.Lock()
				stage = "正在合并音视频"
				speed = 0
				mu.Unlock()
				emit()
				continue
			}
			pct, tot, spd, ok := parseYtDlpProgress(line)
			if ok {
				mu.Lock()
				if tot > 0 {
					total = tot
					completed = finishedBytes + int64(float64(tot)*pct/100.0)
				}
				if spd > 0 {
					speed = spd
				}
				if stage == "正在解析视频" {
					stage = streamStage(max(streamIndex, 1))
				}
				if title == "" {
					title = readTitleFile(titleFile)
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
		return YtDlpResult{}, fmt.Errorf("download: yt-dlp failed: %s", friendlyYtDlpError(detail))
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

	if title == "" {
		title = readTitleFile(titleFile)
	}
	return YtDlpResult{
		Path:      destName,
		Title:     title,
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
	if home, homeErr := os.UserHomeDir(); homeErr == nil {
		for _, name := range []string{"yt-dlp", "yt-dlp.exe"} {
			candidate := filepath.Join(home, ".local", "bin", name)
			if st, statErr := os.Stat(candidate); statErr == nil && !st.IsDir() {
				return candidate, nil, nil
			}
		}
	}
	for _, py := range []string{"python3", "python", "py"} {
		p, lookErr := exec.LookPath(py)
		if lookErr != nil {
			continue
		}
		check := exec.Command(p, "-c", "import yt_dlp")
		if check.Run() == nil {
			return p, []string{"-m", "yt_dlp"}, nil
		}
	}
	return "", nil, errYtDlpMissing
}

func jsRuntimeArgs() []string {
	if _, err := exec.LookPath("deno"); err == nil {
		return nil
	}
	if p, err := exec.LookPath("node"); err == nil {
		return []string{"--js-runtimes", "node:" + p}
	}
	return nil
}

func streamStage(index int) string {
	if index <= 1 {
		return "正在下载视频"
	}
	return "正在下载音频"
}

func readTitleFile(path string) string {
	blob, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(blob))
}

func friendlyYtDlpError(detail string) string {
	lower := strings.ToLower(detail)
	switch {
	case strings.Contains(lower, "not a bot") || strings.Contains(detail, "Sign in to confirm"):
		return "YouTube 要求登录验证，当前网络被判定为机器人。可导入 cookies.txt，或选择浏览器 Cookie 后重试。"
	case strings.Contains(lower, "private video"):
		return "这是私享视频，需要有权限的账号 Cookie。"
	case strings.Contains(lower, "video unavailable"):
		return "视频不可用，可能已删除或受地区限制。"
	default:
		return firstLine(detail)
	}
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
