package download

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

// runUnknownLength downloads a body whose size the server never reported.
// The transfer uses one connection, writes sequentially, and treats EOF as
// the end of the file. A paused partial can resume with Range when the
// server honours it; a 200 response restarts from the beginning.
func runUnknownLength(ctx context.Context, client *http.Client, cfg SessionConfig, probe Probe, sink Sink, idle time.Duration, retries int, bufSize int) (Result, error) {
	start := time.Now()
	if idle <= 0 {
		idle = 30 * time.Second
	}
	if retries <= 0 {
		retries = 5
	}
	if bufSize <= 0 {
		bufSize = 128 * 1024
	}
	if !cfg.EnableResume {
		if err := sink.Truncate(0); err != nil {
			return Result{}, err
		}
	}

	throttle := NewThrottle(cfg.MaxBytesPerSecond)
	var lastErr error
	for attempt := 0; attempt <= retries; attempt++ {
		if err := ctx.Err(); err != nil {
			return Result{}, err
		}
		written, total, err := fetchUnknownLength(ctx, client, cfg, probe, sink, idle, bufSize, throttle)
		if err == nil {
			if err := sink.Truncate(written); err != nil {
				return Result{}, err
			}
			if cfg.Progress != nil {
				cfg.Progress(Progress{
					Completed: written,
					Total:     totalOr(total, written),
					Active:    0,
					Segments:  1,
					Bytes:     written,
				})
			}
			if err := sink.Commit(ctx); err != nil {
				return Result{}, err
			}
			return Result{
				Size:       written,
				Segments:   1,
				Elapsed:    time.Since(start),
				PeakActive: 1,
				Retries:    attempt,
			}, nil
		}
		if ctx.Err() != nil {
			return Result{}, ctx.Err()
		}
		lastErr = err
	}
	return Result{}, fmt.Errorf("download: %w", lastErr)
}

func fetchUnknownLength(ctx context.Context, client *http.Client, cfg SessionConfig, probe Probe, sink Sink, idle time.Duration, bufSize int, throttle *Throttle) (int64, int64, error) {
	offset := int64(0)
	if cfg.EnableResume {
		offset = sinkOffset(sink)
	}

	reqCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	var lastByte atomic.Int64
	lastByte.Store(time.Now().UnixNano())
	var stalled atomic.Bool
	watchdog := time.AfterFunc(idle, func() {
		if time.Since(time.Unix(0, lastByte.Load())) >= idle {
			stalled.Store(true)
			cancel()
		}
	})
	defer watchdog.Stop()

	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, probe.FinalURL, http.NoBody)
	if err != nil {
		return offset, 0, err
	}
	reqOpts := cfg.Request
	if reqOpts.UserAgent == "" {
		reqOpts.UserAgent = cfg.UserAgent
	}
	reqOpts.apply(req)
	if offset > 0 {
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-", offset))
	}

	resp, err := client.Do(req)
	if err != nil {
		if stalled.Load() {
			return offset, 0, fmt.Errorf("download: stalled for %s", idle)
		}
		return offset, 0, err
	}
	defer resp.Body.Close()

	switch resp.StatusCode {
	case http.StatusOK:
		if offset > 0 {
			if err := sink.Truncate(0); err != nil {
				return 0, 0, err
			}
			offset = 0
		}
	case http.StatusPartialContent:
		if offset == 0 {
			return 0, 0, fmt.Errorf("download: unexpected partial response")
		}
		if start, ok := contentRangeStart(resp.Header.Get("Content-Range")); ok && start != offset {
			return offset, 0, fmt.Errorf("download: range started at %d, want %d", start, offset)
		}
		if probe.ETag != "" {
			if got := resp.Header.Get("ETag"); got != "" && got != probe.ETag {
				if err := sink.Truncate(0); err != nil {
					return 0, 0, err
				}
				return 0, 0, fmt.Errorf("download: remote file changed")
			}
		}
	default:
		return offset, 0, fmt.Errorf("download: GET returned %s", resp.Status)
	}

	total := int64(0)
	if resp.ContentLength > 0 {
		total = offset + resp.ContentLength
	} else if n, ok := parseContentRangeTotal(resp.Header.Get("Content-Range")); ok {
		total = n
	}

	buf := make([]byte, bufSize)
	written := offset
	var tp Throughput
	lastReport := time.Time{}
	report := func(force bool) {
		if cfg.Progress == nil {
			return
		}
		now := time.Now()
		if !force && now.Sub(lastReport) < 250*time.Millisecond {
			return
		}
		tp.Tick(now)
		lastReport = now
		cfg.Progress(Progress{
			Completed: written,
			Total:     total,
			Active:    1,
			Segments:  1,
			BytesPerS: int64(tp.BytesPerSec()),
			Bytes:     written,
		})
	}

	for {
		n, readErr := resp.Body.Read(buf)
		if n > 0 {
			if err := throttle.Take(ctx, n); err != nil {
				return written, total, err
			}
			if _, err := sink.WriterAt().WriteAt(buf[:n], written); err != nil {
				return written, total, err
			}
			written += int64(n)
			tp.Add(int64(n))
			lastByte.Store(time.Now().UnixNano())
			watchdog.Reset(idle)
			report(false)
		}
		if readErr == io.EOF {
			report(true)
			if total > 0 && written != total {
				return written, total, fmt.Errorf("download: got %d bytes, want %d", written, total)
			}
			return written, total, nil
		}
		if readErr != nil {
			if stalled.Load() {
				return written, total, fmt.Errorf("download: stalled for %s", idle)
			}
			if ctx.Err() != nil {
				return written, total, ctx.Err()
			}
			return written, total, readErr
		}
	}
}

func sinkOffset(sink Sink) int64 {
	file, ok := sink.WriterAt().(*os.File)
	if !ok {
		return 0
	}
	st, err := file.Stat()
	if err != nil || st.Size() < 0 {
		return 0
	}
	return st.Size()
}

func contentRangeStart(v string) (int64, bool) {
	v = strings.TrimSpace(v)
	if !strings.HasPrefix(strings.ToLower(v), "bytes ") {
		return 0, false
	}
	spec := strings.TrimSpace(v[len("bytes "):])
	dash := strings.IndexByte(spec, '-')
	if dash <= 0 {
		return 0, false
	}
	n, err := strconv.ParseInt(spec[:dash], 10, 64)
	if err != nil || n < 0 {
		return 0, false
	}
	return n, true
}

func totalOr(total, written int64) int64 {
	if total > 0 {
		return total
	}
	return written
}
