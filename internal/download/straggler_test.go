package download

import (
	"bytes"
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"sync/atomic"
	"testing"
	"time"
)

// One shaped connection must not pin the download after the other connections
// go idle. The first request for the last quarter is slow; a split lets a
// fresh connection fetch the tail without that throttle.
func TestIdleWorkerSplitsSlowLiveSpan(t *testing.T) {
	const size = 4 << 20
	payload := make([]byte, size)
	for i := range payload {
		payload[i] = byte(i % 251)
	}

	var slowReqs atomic.Int64
	var tailReqs atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Accept-Ranges", "bytes")
		w.Header().Set("Content-Type", "application/octet-stream")
		w.Header().Set("ETag", `"straggler"`)
		if r.Method == http.MethodHead {
			w.Header().Set("Content-Length", strconv.Itoa(size))
			w.WriteHeader(http.StatusOK)
			return
		}
		rangeHdr := r.Header.Get("Range")
		if rangeHdr == "" {
			w.Header().Set("Content-Length", strconv.Itoa(size))
			_, _ = w.Write(payload)
			return
		}
		start, end, ok := parseRange(rangeHdr, int64(size))
		if !ok {
			w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
			return
		}
		chunk := payload[start : end+1]
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, end, size))
		w.Header().Set("Content-Length", strconv.Itoa(len(chunk)))
		w.WriteHeader(http.StatusPartialContent)

		// Only the original request for the last quarter is slow, like one
		// shaped TCP flow. A later request for the same bytes is a new flow.
		slow := start == 3<<20 && slowReqs.Add(1) == 1
		if start > 3<<20 {
			tailReqs.Add(1)
		}
		const step = 32 << 10
		for off := 0; off < len(chunk); off += step {
			n := step
			if off+n > len(chunk) {
				n = len(chunk) - off
			}
			if _, err := w.Write(chunk[off : off+n]); err != nil {
				return
			}
			if f, ok := w.(http.Flusher); ok {
				f.Flush()
			}
			if slow {
				time.Sleep(40 * time.Millisecond) // ~800 KiB/s, about 1.3s for 1 MiB
			}
		}
	}))
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "out.bin")
	started := time.Now()
	res, err := RunSession(context.Background(), SessionConfig{
		URL:         srv.URL + "/file.bin",
		SavePath:    savePath,
		Engine:      EngineConfig{MaxConnections: 4, HardCap: 32},
		MinChunk:    64 * 1024,
		MinWorkUnit: 256 * 1024,
		IdleTimeout: 5 * time.Second,
		MaxRetries:  3,
		BufferSize:  32 * 1024,
	})
	elapsed := time.Since(started)
	if err != nil {
		t.Fatalf("RunSession: %v", err)
	}
	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, payload) {
		t.Fatal("payload mismatch")
	}
	if tailReqs.Load() == 0 && res.Segments <= 4 {
		t.Fatalf("slow span was never split: segments=%d tail_requests=%d elapsed=%s", res.Segments, tailReqs.Load(), elapsed)
	}
	// The unsplit slow quarter needs about 1.3s. A split hands the tail to a
	// fresh connection, so the download should finish well before that.
	if elapsed > 900*time.Millisecond {
		t.Fatalf("straggler still dominated: elapsed=%s segments=%d tail_requests=%d", elapsed, res.Segments, tailReqs.Load())
	}
	t.Logf("elapsed=%s segments=%d tail_requests=%d", elapsed, res.Segments, tailReqs.Load())
}
