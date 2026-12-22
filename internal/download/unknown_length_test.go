package download

import (
	"bytes"
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

func TestRunSessionDownloadsWhenLengthIsUnknown(t *testing.T) {
	payload := bytes.Repeat([]byte("chunk-"), 8000)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/octet-stream")
		flusher, _ := w.(http.Flusher)
		for off := 0; off < len(payload); off += 4096 {
			end := off + 4096
			if end > len(payload) {
				end = len(payload)
			}
			if _, err := w.Write(payload[off:end]); err != nil {
				return
			}
			if flusher != nil {
				flusher.Flush()
			}
		}
	}))
	defer srv.Close()

	savePath := filepath.Join(t.TempDir(), "unknown.bin")
	res, err := RunSession(context.Background(), SessionConfig{
		URL:        srv.URL + "/nolength.bin",
		SavePath:   savePath,
		BufferSize: 16 * 1024,
	})
	if err != nil {
		t.Fatalf("RunSession: %v", err)
	}
	if res.Probe.Size > 0 {
		t.Fatalf("probe reported size %d, test server should omit length", res.Probe.Size)
	}
	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, payload) {
		t.Fatalf("payload mismatch: got %d want %d", len(got), len(payload))
	}
	if res.Result.Size != int64(len(payload)) {
		t.Fatalf("result size %d, want %d", res.Result.Size, len(payload))
	}
}

func TestUnknownLengthResumeContinuesPartialFile(t *testing.T) {
	payload := bytes.Repeat([]byte("resume-me"), 6000)
	var sawRange bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/octet-stream")
		w.Header().Set("ETag", `"unknown-v1"`)
		start := 0
		if spec := r.Header.Get("Range"); strings.HasPrefix(spec, "bytes=") {
			sawRange = true
			parsed, err := strconv.Atoi(strings.TrimSuffix(strings.TrimPrefix(spec, "bytes="), "-"))
			if err == nil && parsed > 0 && parsed < len(payload) {
				start = parsed
				w.Header().Set("Content-Range", "bytes "+strconv.Itoa(start)+"-"+strconv.Itoa(len(payload)-1)+"/*")
				w.WriteHeader(http.StatusPartialContent)
			}
		}
		flusher, _ := w.(http.Flusher)
		body := payload[start:]
		for off := 0; off < len(body); off += 2048 {
			end := off + 2048
			if end > len(body) {
				end = len(body)
			}
			if _, err := w.Write(body[off:end]); err != nil {
				return
			}
			if flusher != nil {
				flusher.Flush()
			}
		}
	}))
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "resume.bin")
	part := savePath + ".part"
	if err := os.WriteFile(part, payload[:12000], 0o644); err != nil {
		t.Fatal(err)
	}

	res, err := RunSession(context.Background(), SessionConfig{
		URL:          srv.URL + "/resume.bin",
		SavePath:     savePath,
		EnableResume: true,
		BufferSize:   8 * 1024,
	})
	if err != nil {
		t.Fatalf("RunSession: %v", err)
	}
	if !sawRange {
		t.Fatal("resume should ask for the remaining bytes")
	}
	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, payload) {
		t.Fatalf("resumed payload mismatch: got %d want %d", len(got), len(payload))
	}
	if res.Result.Size != int64(len(payload)) {
		t.Fatalf("result size %d, want %d", res.Result.Size, len(payload))
	}
}
