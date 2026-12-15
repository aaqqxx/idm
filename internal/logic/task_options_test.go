package logic

import (
	"encoding/json"
	"testing"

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
