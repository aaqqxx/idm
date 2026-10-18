package download

import (
	"bytes"
	"context"
	"crypto/rand"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestParseFTPURL(t *testing.T) {
	cases := []struct {
		in                       string
		host, user, pass, path   string
		port                     int
	}{
		{"ftp://example.com/pub/a.bin", "example.com", "anonymous", "anonymous@", "/pub/a.bin", 21},
		{"ftp://u:p@files.test:2121/dir/f.zip", "files.test", "u", "p", "/dir/f.zip", 2121},
		{"ftp://files.test/x", "files.test", "anonymous", "anonymous@", "/x", 21},
	}
	for _, c := range cases {
		host, user, pass, path, port, err := ParseFTPURL(c.in)
		if err != nil {
			t.Fatalf("%s: %v", c.in, err)
		}
		if host != c.host || user != c.user || pass != c.pass || path != c.path || port != c.port {
			t.Fatalf("%s => host=%s user=%s pass=%s path=%s port=%d",
				c.in, host, user, pass, path, port)
		}
	}

	if _, _, _, _, _, err := ParseFTPURL("http://example.com/x"); err == nil {
		t.Fatal("http scheme must be rejected by ParseFTPURL")
	}
	if _, _, _, _, _, err := ParseFTPURL("ftp:///no-host"); err == nil {
		t.Fatal("missing host must be rejected")
	}
}

func TestParsePASV(t *testing.T) {
	got, err := parsePASV("Entering Passive Mode (127,0,0,1,195,80)")
	if err != nil {
		t.Fatal(err)
	}
	if got != "127.0.0.1:50000" { // 195*256+80
		t.Fatalf("got %q", got)
	}
	if _, err := parsePASV("no parens here"); err == nil {
		t.Fatal("expected a parse error")
	}
	if _, err := parsePASV("(1,2,3)"); err == nil {
		t.Fatal("expected an error for too few octets")
	}
}

// End-to-end single-connection download must reproduce the payload byte-exact.
func TestFTPDownloadSingleConnection(t *testing.T) {
	payload := make([]byte, 300*1024)
	if _, err := rand.Read(payload); err != nil {
		t.Fatal(err)
	}
	srv := newFTPTestServer(t, payload, "user", "secret")

	dir := t.TempDir()
	savePath := filepath.Join(dir, "out.bin")

	res, err := RunFTP(context.Background(), FTPOptions{
		URL:            srv.URL(),
		MaxConnections: 1,
		HardCap:        4,
		MinChunk:       64 * 1024,
		StateDir:       filepath.Join(dir, "ckpt"),
		CheckpointPathKey: "task-1",
		SavePath:       savePath,
	})
	if err != nil {
		t.Fatalf("RunFTP: %v", err)
	}
	if res.Size != int64(len(payload)) {
		t.Fatalf("size = %d, want %d", res.Size, len(payload))
	}

	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, payload) {
		t.Fatalf("payload mismatch: got %d bytes, want %d", len(got), len(payload))
	}
	// A fresh single-segment transfer starts at offset 0, where REST would be
	// a no-op, so REST is only required once work is split or resumed.
}

func TestFTPSingleConnectionUsesNoRESTAtOffsetZero(t *testing.T) {
	payload := []byte("zero offset transfer")
	srv := newFTPTestServer(t, payload, "user", "secret")

	dir := t.TempDir()
	if _, err := RunFTP(context.Background(), FTPOptions{
		URL:              srv.URL(),
		MaxConnections:   1,
		HardCap:          1,
		SavePath:         filepath.Join(dir, "z.bin"),
		CheckpointPathKey: "task-zero",
		StateDir:         filepath.Join(dir, "ckpt"),
	}); err != nil {
		t.Fatalf("RunFTP: %v", err)
	}
	// Offset 0 needs no REST; a segmented transfer must use it.
	if srv.RestCalls() != 0 {
		t.Fatalf("REST issued %d time(s) for an offset-0 transfer", srv.RestCalls())
	}
}

// Multiple connections must reassemble the file correctly from disjoint REST
// offsets, which is the whole point of FTP segmentation.
func TestFTPDownloadParallelSegments(t *testing.T) {
	payload := make([]byte, 2*1024*1024)
	if _, err := rand.Read(payload); err != nil {
		t.Fatal(err)
	}
	srv := newFTPTestServer(t, payload, "user", "secret")

	dir := t.TempDir()
	savePath := filepath.Join(dir, "par.bin")

	res, err := RunFTP(context.Background(), FTPOptions{
		URL:              srv.URL(),
		MaxConnections:   8,
		HardCap:          8,
		MinChunk:         64 * 1024,
		MinWorkUnit:      64 * 1024,
		StateDir:         filepath.Join(dir, "ckpt"),
		CheckpointPathKey: "task-par",
		SavePath:         savePath,
		IdleTimeout:      20 * time.Second,
	})
	if err != nil {
		t.Fatalf("RunFTP: %v", err)
	}

	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != len(payload) {
		t.Fatalf("size = %d, want %d", len(got), len(payload))
	}
	if !bytes.Equal(got, payload) {
		t.Fatal("parallel segments produced a corrupt file")
	}
	if res.PeakActive < 2 {
		t.Fatalf("expected parallel connections, peak = %d", res.PeakActive)
	}
	if srv.DataConns() < 2 {
		t.Fatalf("expected multiple data connections, got %d", srv.DataConns())
	}
}

// Transient 451s must be retried, not surfaced as a failure.
func TestFTPRetriesTransientFailure(t *testing.T) {
	payload := []byte("retry-me-please")
	srv := newFTPTestServer(t, payload, "user", "secret")
	srv.failRetr.Store(3) // fail the first three RETR commands

	dir := t.TempDir()
	savePath := filepath.Join(dir, "retry.bin")

	res, err := RunFTP(context.Background(), FTPOptions{
		URL:              srv.URL(),
		MaxConnections:   1,
		HardCap:          4,
		MinChunk:         8,
		MaxRetries:       8,
		StateDir:         filepath.Join(dir, "ckpt"),
		CheckpointPathKey: "task-retry",
		SavePath:         savePath,
	})
	if err != nil {
		t.Fatalf("RunFTP should have retried past transient failures: %v", err)
	}
	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, payload) {
		t.Fatalf("payload mismatch after retries: %q", got)
	}
	if res.Retries == 0 {
		t.Fatal("expected the retry counter to be non-zero")
	}
}

// A connection that stalls must abort via the idle watchdog instead of hanging.
func TestFTPIdleTimeout(t *testing.T) {
	payload := make([]byte, 256*1024)
	srv := newFTPTestServer(t, payload, "user", "secret")
	srv.stall.Store(true)

	dir := t.TempDir()
	_, err := RunFTP(context.Background(), FTPOptions{
		URL:              srv.URL(),
		MaxConnections:   2,
		HardCap:          4,
		MinChunk:         32 * 1024,
		MaxRetries:       1,
		IdleTimeout:      400 * time.Millisecond,
		StateDir:         filepath.Join(dir, "ckpt"),
		CheckpointPathKey: "task-stall",
		SavePath:         filepath.Join(dir, "stall.bin"),
	})
	if err == nil {
		t.Fatal("expected a stall to fail the transfer")
	}
	// A failed transfer must not publish a partial file under the real name.
	if _, serr := os.Stat(filepath.Join(dir, "stall.bin")); serr == nil {
		t.Fatal("partial file must not be published")
	}
}

// Bad credentials must fail cleanly.
func TestFTPAuthFailure(t *testing.T) {
	srv := newFTPTestServer(t, []byte("secret data"), "user", "secret")

	dir := t.TempDir()
	_, err := RunFTP(context.Background(), FTPOptions{
		URL:              fmt.Sprintf("ftp://user:wrong@%s%s", srv.Addr(), srv.path),
		MaxConnections:   1,
		HardCap:          2,
		SavePath:         filepath.Join(dir, "denied.bin"),
		CheckpointPathKey: "task-auth",
		StateDir:         filepath.Join(dir, "ckpt"),
	})
	if err == nil {
		t.Fatal("expected an auth failure")
	}
}

// Progress must be reported and must reach 100%.
func TestFTPReportsProgress(t *testing.T) {
	payload := make([]byte, 512*1024)
	srv := newFTPTestServer(t, payload, "user", "secret")

	dir := t.TempDir()
	var lastPct float64
	var samples int
	_, err := RunFTP(context.Background(), FTPOptions{
		URL:              srv.URL(),
		MaxConnections:   4,
		HardCap:          4,
		MinChunk:         32 * 1024,
		SavePath:         filepath.Join(dir, "prog.bin"),
		CheckpointPathKey: "task-prog",
		StateDir:         filepath.Join(dir, "ckpt"),
		Progress: func(p Progress) {
			samples++
			if p.Total > 0 {
				lastPct = float64(p.Completed) / float64(p.Total) * 100
			}
		},
	})
	if err != nil {
		t.Fatalf("RunFTP: %v", err)
	}
	if samples == 0 {
		t.Fatal("expected progress callbacks")
	}
	if lastPct < 100 {
		t.Fatalf("final progress = %.1f%%, want 100%%", lastPct)
	}
}

// A no-overwrite run must not clobber an existing file.
func TestFTPNoOverwrite(t *testing.T) {
	payload := []byte("fresh payload")
	srv := newFTPTestServer(t, payload, "user", "secret")

	dir := t.TempDir()
	savePath := filepath.Join(dir, "dup.bin")
	if err := os.WriteFile(savePath, []byte("ORIGINAL"), 0o644); err != nil {
		t.Fatal(err)
	}

	res, err := RunFTP(context.Background(), FTPOptions{
		URL:              srv.URL(),
		MaxConnections:   1,
		HardCap:          2,
		SavePath:         savePath,
		NoOverwrite:      true,
		CheckpointPathKey: "task-dup",
		StateDir:         filepath.Join(dir, "ckpt"),
	})
	if err != nil {
		t.Fatalf("RunFTP: %v", err)
	}
	if res.Path == savePath {
		t.Fatal("NoOverwrite should have chosen a new path")
	}
	orig, _ := os.ReadFile(savePath)
	if string(orig) != "ORIGINAL" {
		t.Fatalf("original file modified: %q", orig)
	}
	got, err := os.ReadFile(res.Path)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, payload) {
		t.Fatalf("downloaded payload mismatch: %q", got)
	}
}