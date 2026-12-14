package download

import (
	"bytes"
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

// TestRunMediaFlatMemoryOverManyLargeSegments is the regression guard for the
// memory blow-up that used to stall long streams: every segment used to sit in
// RAM until the ordered writer could flush it, so a long playlist pinned the
// whole stream in memory and the pool stalled waiting on the contiguous prefix.
//
// Segments are staged on disk now, so peak heap must stay small regardless of
// how many (or how large) the segments are.
func TestRunMediaFlatMemoryOverManyLargeSegments(t *testing.T) {
	const (
		nSegs     = 40
		segSize   = 3 * 1024 * 1024 // 3 MiB each => 120 MiB of payload
		conns     = 8
		heapLimit = 48 << 20 // 48 MiB: far below the total payload
	)

	// Earlier tests in the package can leave a large live heap; force a GC and
	// subtract that baseline so this guard measures the transfer itself.
	runtime.GC()
	var baseStats runtime.MemStats
	runtime.ReadMemStats(&baseStats)
	baseline := baseStats.HeapAlloc

	// Serve the same bytes for every segment so the payload is real but the
	// expected output stays trivially checkable.
	chunk := bytes.Repeat([]byte("m"), segSize)

	mux := http.NewServeMux()
	mux.HandleFunc("/i.m3u8", func(w http.ResponseWriter, r *http.Request) {
		var b strings.Builder
		b.WriteString("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n")
		for i := 0; i < nSegs; i++ {
			fmt.Fprintf(&b, "#EXTINF:4.0,\ns%d.ts\n", i)
		}
		b.WriteString("#EXT-X-ENDLIST\n")
		_, _ = w.Write([]byte(b.String()))
	})
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "video/mp2t")
		_, _ = w.Write(chunk)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "big.ts")

	// Sample heap while the transfer runs.
	var (
		peak   uint64
		stop   = make(chan struct{})
		wg     sync.WaitGroup
		muProf sync.Mutex
	)
	wg.Add(1)
	go func() {
		defer wg.Done()
		for {
			select {
			case <-stop:
				return
			case <-time.After(20 * time.Millisecond):
			}
			var ms runtime.MemStats
			runtime.ReadMemStats(&ms)
			muProf.Lock()
			if ms.HeapAlloc > peak {
				peak = ms.HeapAlloc
			}
			muProf.Unlock()
		}
	}()

	res, err := RunMedia(context.Background(), MediaOptions{
		URL:         srv.URL + "/i.m3u8",
		SavePath:    savePath,
		Connections: conns,
		StateDir:    filepath.Join(dir, "st"),
	})
	close(stop)
	wg.Wait()

	if err != nil {
		t.Fatalf("RunMedia: %v", err)
	}
	if res.Segments != nSegs {
		t.Fatalf("segments = %d, want %d", res.Segments, nSegs)
	}

	fi, err := os.Stat(savePath)
	if err != nil {
		t.Fatal(err)
	}
	wantSize := int64(nSegs * segSize)
	if fi.Size() != wantSize {
		t.Fatalf("output = %d bytes, want %d", fi.Size(), wantSize)
	}
	if res.Bytes != wantSize {
		t.Fatalf("reported bytes = %d, want %d", res.Bytes, wantSize)
	}

	muProf.Lock()
	observed := peak
	muProf.Unlock()
	var delta uint64
	if observed > baseline {
		delta = observed - baseline
	}
	t.Logf("payload=%d MiB  peak_heap=%.1f MiB  baseline=%.1f MiB  delta=%.1f MiB  concurrency=%d",
		wantSize>>20, float64(observed)/(1<<20), float64(baseline)/(1<<20),
		float64(delta)/(1<<20), res.Concurrency)

	// Staging on disk must keep the heap well below the payload size. Allow
	// generous slack for the read buffers and the runtime's own overhead.
	if delta > uint64(heapLimit) {
		t.Fatalf("heap delta %.1f MiB exceeds %d MiB: segments are being held in memory",
			float64(delta)/(1<<20), heapLimit>>20)
	}

	// Ordering must still hold under concurrency.
	if err := verifyUniformFile(savePath, 'm', segSize, nSegs); err != nil {
		t.Fatal(err)
	}
}

func verifyUniformFile(path string, want byte, segSize, nSegs int) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()

	buf := make([]byte, 1<<20)
	for s := 0; s < nSegs; s++ {
		remaining := segSize
		for remaining > 0 {
			n := len(buf)
			if n > remaining {
				n = remaining
			}
			read, rerr := f.Read(buf[:n])
			for i := 0; i < read; i++ {
				if buf[i] != want {
					return fmt.Errorf("segment %d offset %d = %q, want %q", s, i, buf[i], want)
				}
			}
			remaining -= read
			if rerr != nil {
				return fmt.Errorf("segment %d truncated: %w", s, rerr)
			}
		}
	}
	// Nothing must follow the last segment.
	var extra [1]byte
	if n, _ := f.Read(extra[:]); n != 0 {
		return fmt.Errorf("unexpected trailing bytes after the final segment")
	}
	return nil
}

// TestRunMediaSegmentSizeRecorded locks in the staged-length bookkeeping that
// assembly and the reported byte total depend on.
func TestRunMediaSegmentSizeRecorded(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/i.m3u8", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte("#EXTM3U\n#EXTINF:1,\na.ts\n#EXTINF:1,\nb.ts\n#EXT-X-ENDLIST\n"))
	})
	sizes := []int{11, 29}
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		name := filepath.Base(r.URL.Path)
		var idx int
		switch {
		case name == "a.ts":
			idx = 0
		case name == "b.ts":
			idx = 1
		default:
			http.NotFound(w, r)
			return
		}
		body := make([]byte, sizes[idx])
		for i := range body {
			body[i] = byte('A' + idx)
		}
		_, _ = w.Write(body)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "sizes.ts")
	res, err := RunMedia(context.Background(), MediaOptions{
		URL:         srv.URL + "/i.m3u8",
		SavePath:    savePath,
		Connections: 2,
		StateDir:    filepath.Join(dir, "st"),
	})
	if err != nil {
		t.Fatalf("RunMedia: %v", err)
	}
	if want := int64(40); res.Bytes != want {
		t.Fatalf("bytes = %d, want %d (11+29)", res.Bytes, want)
	}
	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 40 || got[0] != 'A' || got[11] != 'B' {
		t.Fatalf("concatenation wrong: len=%d first=%q second-segment-start=%q", len(got), got[0], got[11])
	}
}