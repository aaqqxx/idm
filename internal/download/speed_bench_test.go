package download

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// Speed benches stay behind IDM_SPEED_BENCH so default `go test` stays hermetic.
// Optional IDM_SPEED_URL overrides the target (default: OVH 100 MiB proof file).
func TestSpeedBenchOvh100MB(t *testing.T) {
	if os.Getenv("IDM_SPEED_BENCH") == "" {
		t.Skip("set IDM_SPEED_BENCH=1 to run")
	}
	url := os.Getenv("IDM_SPEED_URL")
	if url == "" {
		url = "https://proof.ovh.net/files/100Mb.dat"
	}
	runSpeedBench(t, url)
}

func TestSpeedBenchCloudflare50MB(t *testing.T) {
	if os.Getenv("IDM_SPEED_BENCH") == "" {
		t.Skip("set IDM_SPEED_BENCH=1 to run")
	}
	url := "https://speed.cloudflare.com/__down?bytes=50000000"
	runSpeedBench(t, url)
}

func runSpeedBench(t *testing.T, url string) {
	t.Helper()
	dir := t.TempDir()
	out := filepath.Join(dir, "idm.bin")
	t0 := time.Now()
	var last Progress
	res, err := RunSession(context.Background(), SessionConfig{
		URL:          url,
		SavePath:     out,
		EnableResume: false,
		Engine: EngineConfig{
			MaxConnections: 16,
			HardCap:        32,
		},
		MinChunk:    10 * 1024,
		MinWorkUnit: defaultMinWorkUnit,
		IdleTimeout: 60 * time.Second,
		MaxRetries:  8,
		BufferSize:  defaultBufferSize,
		UserAgent:   "idm-speed-bench",
		DialTimeout: 20 * time.Second,
		Progress: func(p Progress) {
			last = p
		},
	})
	elapsed := time.Since(t0)
	if err != nil {
		t.Fatalf("bench download failed after %s (last progress %+v): %v", elapsed, last, err)
	}
	mib := float64(res.Result.Size) / (1 << 20)
	mbps := mib / elapsed.Seconds()
	mode := "single-stream"
	if res.Segments > 1 {
		mode = "segmented"
	}
	t.Logf("SPEED OK url=%s mode=%s range=%v", url, mode, res.Probe.SupportsRange)
	t.Logf("  size=%.1f MiB  segments=%d  peak=%d  retries=%d",
		mib, res.Segments, res.Result.PeakActive, res.Result.Retries)
	t.Logf("  elapsed=%s  avg=%.2f MiB/s  last_bps=%d",
		elapsed.Round(time.Millisecond), mbps, last.BytesPerS)
}
