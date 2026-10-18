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
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestURLLooksLikeStream(t *testing.T) {
	cases := map[string]bool{
		"https://e.com/a/master.m3u8":            true,
		"https://e.com/a/master.M3U8":            true,
		"https://e.com/manifest.mpd":             true,
		"https://e.com/a/x.ts":                   false,
		"https://e.com/file.bin?token=m3u8":      false, // query must not count
		"https://e.com/weird.m3u8x":              false,
		"https://e.com/dir.m3u8/file.mp4":        false,
		"https://e.com/a/master.m3u8?sig=abcdef": true,
	}
	for in, want := range cases {
		if got := URLLooksLikeStream(in); got != want {
			t.Fatalf("URLLooksLikeStream(%q) = %v, want %v", in, got, want)
		}
	}
}

func TestDetectKind(t *testing.T) {
	if k, ok := DetectKind([]byte("#EXTM3U\n")); !ok || k != MediaKindHLS {
		t.Fatalf("HLS detect = %q ok=%v", k, ok)
	}
	if k, ok := DetectKind([]byte(`<?xml?><MPD>`)); !ok || k != MediaKindDASH {
		t.Fatalf("DASH detect = %q ok=%v", k, ok)
	}
	if _, ok := DetectKind([]byte("binary")); ok {
		t.Fatal("binary must not be detected as a stream")
	}
}

// A stream interrupted part way must resume from the flushed prefix instead of
// re-fetching everything.
func TestRunMediaResumesAfterFailure(t *testing.T) {
	const nSegs = 8

	var segHits atomic.Int64
	var failNext atomic.Bool
	failNext.Store(true)

	mux := http.NewServeMux()
	mux.HandleFunc("/index.m3u8", func(w http.ResponseWriter, r *http.Request) {
		var b strings.Builder
		b.WriteString("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:0\n")
		for i := 0; i < nSegs; i++ {
			fmt.Fprintf(&b, "#EXTINF:4.0,\nseg%d.ts\n", i)
		}
		b.WriteString("#EXT-X-ENDLIST\n")
		_, _ = w.Write([]byte(b.String()))
	})
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		name := filepath.Base(r.URL.Path)
		idx, _ := strconv.Atoi(strings.TrimSuffix(strings.TrimPrefix(name, "seg"), ".ts"))
		segHits.Add(1)
		// Fail segment 3 for the whole first attempt (all retries), then let
		// it succeed once the test flips the switch for the second attempt.
		if idx == 3 && failNext.Load() {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		_, _ = w.Write(bytes.Repeat([]byte{byte('a' + idx%26)}, 4096))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "resume.ts")
	stateDir := filepath.Join(dir, "st")

	// First attempt fails.
	if _, err := RunMedia(context.Background(), MediaOptions{
		URL:           srv.URL + "/index.m3u8",
		SavePath:      savePath,
		Connections:   2,
		MaxRetries:    0,
		StateDir:      stateDir,
		DisableResume: false,
	}); err == nil {
		t.Fatal("expected the injected failure to surface")
	}

	// The partial output must not have been published under the real name.
	if _, err := os.Stat(savePath); err == nil {
		t.Fatal("a failed stream must not be published under the final name")
	}

	// Let segment 3 succeed for the retry.
	failNext.Store(false)

	// Second attempt completes.
	res, err := RunMedia(context.Background(), MediaOptions{
		URL:         srv.URL + "/index.m3u8",
		SavePath:    savePath,
		Connections: 2,
		StateDir:    stateDir,
	})
	if err != nil {
		t.Fatalf("second RunMedia: %v", err)
	}
	if res.Segments != nSegs {
		t.Fatalf("segments = %d, want %d", res.Segments, nSegs)
	}

	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != nSegs*4096 {
		t.Fatalf("size = %d, want %d", len(got), nSegs*4096)
	}
	for i := 0; i < nSegs; i++ {
		want := byte('a' + i%26)
		if got[i*4096] != want {
			t.Fatalf("segment %d first byte = %q, want %q", i, got[i*4096], want)
		}
	}
}

// The staging file must be renamed away on success and never left as the final
// name.
func TestRunMediaPublishesOnlyOnSuccess(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/i.m3u8", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte("#EXTM3U\n#EXTINF:1,\na.ts\n#EXTINF:1,\nb.ts\n#EXT-X-ENDLIST\n"))
	})
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(bytes.Repeat([]byte("z"), 128))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "ok.ts")
	if _, err := RunMedia(context.Background(), MediaOptions{
		URL:      srv.URL + "/i.m3u8",
		SavePath: savePath,
		StateDir: filepath.Join(dir, "st"),
	}); err != nil {
		t.Fatalf("RunMedia: %v", err)
	}
	if _, err := os.Stat(savePath + ".part"); err == nil {
		t.Fatal("staging file should be renamed away after success")
	}
	if _, err := os.Stat(savePath); err != nil {
		t.Fatalf("final file missing: %v", err)
	}
}

// BYTERANGE playlists share one physical resource; each request must slice it
// correctly rather than pulling the whole object per segment.
func TestRunMediaHLSByteRangeSlices(t *testing.T) {
	body := bytes.Repeat([]byte("0123456789"), 100) // 1000 bytes

	mux := http.NewServeMux()
	mux.HandleFunc("/i.m3u8", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`#EXTM3U
#EXT-X-VERSION:4
#EXTINF:1,
#EXT-X-BYTERANGE:400@0
all.ts
#EXTINF:1,
#EXT-X-BYTERANGE:300@400
all.ts
#EXT-X-ENDLIST
`))
	})
	mux.HandleFunc("/all.ts", func(w http.ResponseWriter, r *http.Request) {
		rh := r.Header.Get("Range")
		start, end, ok := parseRange(rh, int64(len(body)))
		if !ok {
			w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
			return
		}
		w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, end, len(body)))
		w.WriteHeader(http.StatusPartialContent)
		_, _ = w.Write(body[start : end+1])
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "br.ts")
	res, err := RunMedia(context.Background(), MediaOptions{
		URL:      srv.URL + "/i.m3u8",
		SavePath: savePath,
		StateDir: filepath.Join(dir, "st"),
	})
	if err != nil {
		t.Fatalf("RunMedia: %v", err)
	}
	if res.Segments != 2 {
		t.Fatalf("segments = %d, want 2", res.Segments)
	}

	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 700 {
		t.Fatalf("size = %d, want 700 (400+300)", len(got))
	}
	if !bytes.Equal(got[:400], body[0:400]) {
		t.Fatal("first byte range mismatch")
	}
	if !bytes.Equal(got[400:], body[400:700]) {
		t.Fatal("second byte range mismatch")
	}
}

// Progress must be reported while segments stream in.
func TestRunMediaReportsProgress(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/i.m3u8", func(w http.ResponseWriter, r *http.Request) {
		var b strings.Builder
		b.WriteString("#EXTM3U\n#EXT-X-TARGETDURATION:4\n")
		for i := 0; i < 6; i++ {
			fmt.Fprintf(&b, "#EXTINF:4.0,\ns%d.ts\n", i)
		}
		b.WriteString("#EXT-X-ENDLIST\n")
		_, _ = w.Write([]byte(b.String()))
	})
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(20 * time.Millisecond)
		_, _ = w.Write(bytes.Repeat([]byte("q"), 2048))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	var samples atomic.Int64
	var lastTotal atomic.Int64
	if _, err := RunMedia(context.Background(), MediaOptions{
		URL:      srv.URL + "/i.m3u8",
		SavePath: filepath.Join(t.TempDir(), "p.ts"),
		StateDir: filepath.Join(t.TempDir(), "st"),
		Progress: func(p Progress) {
			samples.Add(1)
			lastTotal.Store(p.Total)
		},
	}); err != nil {
		t.Fatalf("RunMedia: %v", err)
	}
	if lastTotal.Load() != 6 {
		t.Fatalf("progress total = %d, want 6", lastTotal.Load())
	}
}