package download

import (
	"context"
	"crypto/tls"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"
)

func TestRangeTransportDisablesHTTP2(t *testing.T) {
	tr := newRangeTransport(8, 5*time.Second)
	if tr.ForceAttemptHTTP2 {
		t.Fatal("ForceAttemptHTTP2 must be false for multi-conn Range downloads")
	}
	if tr.TLSNextProto == nil {
		t.Fatal("TLSNextProto must be non-nil to disable automatic HTTP/2")
	}
	if _, ok := tr.TLSNextProto["h2"]; ok {
		t.Fatal("h2 must not be registered on the Range transport")
	}
	// Sanity: type stays *http.Transport so callers can still tune dialers.
	_ = tls.ConnectionState{}
}

func TestSingleStreamTransportAllowsHTTP2(t *testing.T) {
	tr := newDownloadTransport(1, 5*time.Second, true)
	if !tr.ForceAttemptHTTP2 {
		t.Fatal("single-stream path must allow HTTP/2")
	}
	if tr.TLSNextProto != nil {
		t.Fatal("TLSNextProto must be nil so net/http can negotiate h2")
	}
}

func TestPreferSingleStream(t *testing.T) {
	eng := DefaultEngineConfig()
	if !preferSingleStream(40, eng, false) {
		t.Fatal("no-Range must prefer single stream")
	}
	if !preferSingleStream(500, eng, true) {
		t.Fatal("open hosts default to single stream even with high RTT")
	}
	limited := eng
	limited.HostLimited = true
	if preferSingleStream(40, limited, true) {
		t.Fatal("HostLimited must keep segmented mode")
	}
	media := eng
	media.IsMedia = true
	if preferSingleStream(40, media, true) {
		t.Fatal("media must keep segmented mode")
	}
}

func TestParseRetryAfter(t *testing.T) {
	h := http.Header{}
	if d := parseRetryAfter(h); d != 0 {
		t.Fatalf("empty header: got %v", d)
	}
	h.Set("Retry-After", "3")
	if d := parseRetryAfter(h); d != 3*time.Second {
		t.Fatalf("seconds: got %v", d)
	}
	h.Set("Retry-After", "999")
	if d := parseRetryAfter(h); d != 30*time.Second {
		t.Fatalf("cap: got %v", d)
	}
	h.Set("Retry-After", "Wed, 21 Oct 2015 07:28:00 GMT")
	if d := parseRetryAfter(h); d != 0 {
		t.Fatalf("http-date ignored: got %v", d)
	}
}

func TestRetryBackoffRespects429(t *testing.T) {
	err := &httpStatusError{
		Code:       http.StatusTooManyRequests,
		Status:     "429 Too Many Requests",
		RetryAfter: 2 * time.Second,
	}
	if d := retryBackoff(err); d != 2*time.Second {
		t.Fatalf("got %v", d)
	}
	if d := retryBackoff(io.EOF); d != 0 {
		t.Fatalf("non-status error should not delay: %v", d)
	}
}

// A mid-file Range that the server answers with 200 must fail instead of
// writing bytes-from-zero into a later span.
func TestRejectRangeIgnoredHTTP200(t *testing.T) {
	payload := make([]byte, 64*1024)
	for i := range payload {
		payload[i] = byte(i)
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Length", "65536")
		w.Header().Set("Accept-Ranges", "bytes")
		if r.Method == http.MethodHead {
			w.WriteHeader(http.StatusOK)
			return
		}
		// Pretend Range support during probe, then ignore Range on GET.
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(payload)
	}))
	defer srv.Close()

	dir := t.TempDir()
	dst := filepath.Join(dir, "out.bin")
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	_, err := RunSession(ctx, SessionConfig{
		URL:            srv.URL + "/file.bin",
		SavePath:       dst,
		MaxConnections: 4,
		MinChunk:       4 * 1024,
		MinWorkUnit:    4 * 1024,
		BufferSize:     8 * 1024,
		MaxRetries:     2,
		IdleTimeout:    5 * time.Second,
		// Force segmented HTTP/1.1 so the mid-file Range→200 case is hit
		// instead of the single-stream fast path.
		Engine: EngineConfig{MaxConnections: 4, HardCap: 8, HostLimited: true, HostCap: 4},
	})
	if err == nil {
		t.Fatal("expected failure when server ignores Range")
	}
}

// 429 with Retry-After must recover once the server starts serving 206.
func TestRecoverAfter429(t *testing.T) {
	payload := make([]byte, 32*1024)
	for i := range payload {
		payload[i] = byte(i * 3)
	}
	var hits atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Accept-Ranges", "bytes")
		w.Header().Set("Content-Length", "32768")
		if r.Method == http.MethodHead {
			w.WriteHeader(http.StatusOK)
			return
		}
		n := hits.Add(1)
		if n <= 2 {
			w.Header().Set("Retry-After", "1")
			http.Error(w, "slow down", http.StatusTooManyRequests)
			return
		}
		// Single-stream fast path omits Range; segmented mode sends it.
		if rng := r.Header.Get("Range"); rng != "" {
			w.Header().Set("Content-Range", "bytes 0-32767/32768")
			w.Header().Set("Content-Length", "32768")
			w.WriteHeader(http.StatusPartialContent)
		} else {
			w.WriteHeader(http.StatusOK)
		}
		_, _ = w.Write(payload)
	}))
	defer srv.Close()

	dir := t.TempDir()
	dst := filepath.Join(dir, "ok.bin")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()

	res, err := RunSession(ctx, SessionConfig{
		URL:            srv.URL + "/file.bin",
		SavePath:       dst,
		MaxConnections: 1,
		MinChunk:       4 * 1024,
		MinWorkUnit:    4 * 1024,
		BufferSize:     8 * 1024,
		MaxRetries:     5,
		IdleTimeout:    5 * time.Second,
		Engine: EngineConfig{
			MaxConnections: 1,
			HardCap:        1,
		},
	})
	if err != nil {
		t.Fatalf("download after 429: %v", err)
	}
	got, err := os.ReadFile(res.Path)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != len(payload) {
		t.Fatalf("size %d want %d", len(got), len(payload))
	}
	for i := range payload {
		if got[i] != payload[i] {
			t.Fatalf("byte %d mismatch", i)
		}
	}
	if hits.Load() < 3 {
		t.Fatalf("expected retries, hits=%d", hits.Load())
	}
}

func TestNonRangeClampsToOneConnection(t *testing.T) {
	payload := []byte("hello-non-range-body-0123456789")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// No Accept-Ranges; GET returns 200 for any Range header.
		w.Header().Set("Content-Length", "31")
		if r.Method == http.MethodHead {
			w.WriteHeader(http.StatusOK)
			return
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(payload)
	}))
	defer srv.Close()

	dir := t.TempDir()
	dst := filepath.Join(dir, "single.bin")
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	res, err := RunSession(ctx, SessionConfig{
		URL:            srv.URL + "/file.bin",
		SavePath:       dst,
		MaxConnections: 16,
		MinChunk:       4,
		MinWorkUnit:    4,
		BufferSize:     64,
		MaxRetries:     3,
		Engine: EngineConfig{
			MaxConnections: 16,
			HardCap:        32,
		},
	})
	if err != nil {
		t.Fatalf("non-range download: %v", err)
	}
	if res.Segments != 1 {
		t.Fatalf("segments=%d want 1", res.Segments)
	}
	got, err := os.ReadFile(res.Path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(payload) {
		t.Fatalf("payload mismatch: %q", got)
	}
	if res.Probe.SupportsRange {
		t.Fatal("probe should report no Range")
	}
}
