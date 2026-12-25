package logic

import (
	"testing"

	"github.com/maxuanquang/idm/internal/download"
)

func TestProgressSnapshot(t *testing.T) {
	got := progressSnapshot(download.Progress{
		Completed: 250,
		Total:     1000,
		Active:    4,
		Segments:  8,
		BytesPerS: 100,
	})
	if got.Percent != 25 {
		t.Fatalf("percent = %v, want 25", got.Percent)
	}
	if got.ETASeconds != 7 {
		t.Fatalf("eta = %d, want 7", got.ETASeconds)
	}
	if got.SpeedBps != 100 || got.Active != 4 || got.Segments != 8 {
		t.Fatalf("snapshot = %+v", got)
	}

	named := progressSnapshot(download.Progress{Completed: 1, Total: 2, Name: "Demo Title.mp4", Stage: "正在下载视频"})
	if named.RemoteName != "Demo Title.mp4" || named.Stage != "正在下载视频" {
		t.Fatalf("named snapshot = %+v", named)
	}
}

func TestProgressSnapshotUnknownSize(t *testing.T) {
	got := progressSnapshot(download.Progress{Completed: 10, Total: 0, BytesPerS: 50})
	if got.Percent != 0 || got.ETASeconds != 0 {
		t.Fatalf("snapshot = %+v", got)
	}
}
