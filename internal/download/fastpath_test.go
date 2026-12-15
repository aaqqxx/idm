package download

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// Full-file single-span downloads must omit the Range header so CDNs can
// serve a plain 200 over HTTP/2 like curl.
func TestFullFileOmitsRangeHeader(t *testing.T) {
	payload := make([]byte, 32*1024)
	for i := range payload {
		payload[i] = byte(i)
	}
	var sawRange bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Range") != "" {
			sawRange = true
		}
		w.Header().Set("Content-Length", "32768")
		if r.Method == http.MethodHead {
			w.Header().Set("Accept-Ranges", "bytes")
			w.WriteHeader(http.StatusOK)
			return
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(payload)
	}))
	defer srv.Close()

	dir := t.TempDir()
	dst := filepath.Join(dir, "full.bin")
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	res, err := RunSession(ctx, SessionConfig{
		URL:            srv.URL + "/file.bin",
		SavePath:       dst,
		MaxConnections: 1,
		MinChunk:       4 * 1024,
		MinWorkUnit:    4 * 1024,
		BufferSize:     8 * 1024,
		Engine:         EngineConfig{MaxConnections: 1, HardCap: 1},
	})
	if err != nil {
		t.Fatalf("download: %v", err)
	}
	if sawRange {
		t.Fatal("full-file single span must not send Range")
	}
	got, err := os.ReadFile(res.Path)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != len(payload) {
		t.Fatalf("size %d want %d", len(got), len(payload))
	}
}
