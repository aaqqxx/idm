package logic

import (
	"encoding/json"
	"testing"

	"github.com/maxuanquang/idm/internal/configs"
	"github.com/maxuanquang/idm/internal/download"
)

func TestTaskOptionsRoundTrip(t *testing.T) {
	opt := taskOptions{MaxConnections: 4, MaxBytesPerSecond: 800000}
	if got := taskOptionsFromMetadata(opt.metadataJSON()); got != opt {
		t.Fatalf("round trip = %+v", got)
	}
	if (taskOptions{}).metadataJSON() != "{}" {
		t.Fatal("empty options should stay an empty object")
	}
}

func TestMergeMetadataKeepsLimits(t *testing.T) {
	existing := taskOptions{MaxConnections: 2, MaxBytesPerSecond: 1000}.metadataJSON()
	merged := mergeMetadata(existing, map[string]any{"error": "boom", "completed": 10})
	var obj map[string]any
	if err := json.Unmarshal([]byte(merged), &obj); err != nil {
		t.Fatal(err)
	}
	if obj["error"] != "boom" || obj[metaKeyMaxConnections] != float64(2) || obj["completed"] != float64(10) {
		t.Fatalf("merged = %s", merged)
	}
}

func TestIsFTPURL(t *testing.T) {
	if !isFTPURL("ftp://files.example/a.bin") || !isFTPURL("FTPS://Files.Example/a.bin") {
		t.Fatal("ftp and ftps should route to the ftp engine")
	}
	if isFTPURL("https://example.com/a.m3u8") || isFTPURL("not a url") {
		t.Fatal("http and junk are not ftp")
	}
}

func TestApplyTaskOptionsKeepsDefaults(t *testing.T) {
	base := configs.DefaultEngine().Normalize()
	eng := taskOptions{
		PreferHeight:       720,
		Proxy:              "http://127.0.0.1:7890",
		CookiesFromBrowser: "Chrome",
	}.apply(base)
	if eng.PreferHeight != 720 || eng.Proxy != "http://127.0.0.1:7890" || eng.CookiesFromBrowser != "chrome" {
		t.Fatalf("applied = %+v", eng)
	}
	if eng.MaxConnections != base.MaxConnections {
		t.Fatalf("default connections changed: %d", eng.MaxConnections)
	}
}

func TestSnapshotMetadataStampsOptions(t *testing.T) {
	raw, err := snapshotMetadata(progressSnapshot(download.Progress{Completed: 10, Total: 100, BytesPerS: 5}), taskOptions{MaxConnections: 8})
	if err != nil {
		t.Fatal(err)
	}
	opt := taskOptionsFromMetadata(raw)
	if opt.MaxConnections != 8 {
		t.Fatalf("options = %+v raw=%s", opt, raw)
	}
}
