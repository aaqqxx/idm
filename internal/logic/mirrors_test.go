package logic

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/maxuanquang/idm/internal/configs"
	"github.com/maxuanquang/idm/internal/download"
)

func TestCleanMirrorsKeepsOrderAndDropsDuplicates(t *testing.T) {
	got := cleanMirrors("https://a.example/file", []string{
		" https://b.example/file ",
		"https://a.example/file",
		"",
		"https://b.example/file",
		"https://c.example/file",
	})
	if len(got) != 2 || got[0] != "https://b.example/file" || got[1] != "https://c.example/file" {
		t.Fatalf("mirrors = %#v", got)
	}
}

func TestTakeNextMirror(t *testing.T) {
	next, rest, ok := takeNextMirror("https://a.example/file", []string{"https://b.example/file", "https://c.example/file"})
	if !ok || next != "https://b.example/file" || len(rest) != 1 || rest[0] != "https://c.example/file" {
		t.Fatalf("next=%s rest=%#v ok=%v", next, rest, ok)
	}
	if _, _, ok = takeNextMirror("https://a.example/file", nil); ok {
		t.Fatal("empty mirrors should not switch")
	}
}

func TestShouldSwitchMirror(t *testing.T) {
	if !shouldSwitchMirror(errors.New("404 Not Found")) {
		t.Fatal("a missing file should try the next mirror")
	}
	if shouldSwitchMirror(errors.New("write /tmp/x: no space left on device")) {
		t.Fatal("a full disk should stay failed")
	}
	if shouldSwitchMirror(nil) {
		t.Fatal("nil should not switch")
	}
}

func TestDiscardTransferStateRemovesPartialBytes(t *testing.T) {
	dir := t.TempDir()
	name := "42"
	part := filepath.Join(dir, name+".part")
	if err := os.WriteFile(part, []byte("old-host"), 0o644); err != nil {
		t.Fatal(err)
	}
	stateDir := filepath.Join(dir, ".checkpoints")
	if err := os.MkdirAll(stateDir, 0o755); err != nil {
		t.Fatal(err)
	}
	ckpt := download.CheckpointPath(stateDir, "https://a.example/file")
	if err := os.WriteFile(ckpt, []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}

	d := &downloadTaskLogic{downloadConfig: configs.Download{
		DownloadDirectory: dir,
		Engine:            configs.Engine{StateDirectory: stateDir},
	}}
	d.discardTransferState(name, "https://a.example/file")
	if _, err := os.Stat(part); !os.IsNotExist(err) {
		t.Fatalf("partial file still present: %v", err)
	}
	if _, err := os.Stat(ckpt); !os.IsNotExist(err) {
		t.Fatalf("checkpoint still present: %v", err)
	}
}

func TestMirrorOptionsSurviveProgressSnapshot(t *testing.T) {
	want := taskOptions{
		Mirrors:    []string{"https://b.example/file"},
		MirrorNote: "已换用备用地址（还剩 1 个）",
	}
	raw, err := snapshotMetadata(map[string]any{"completed": 10}, want)
	if err != nil {
		t.Fatal(err)
	}
	got := taskOptionsFromMetadata(raw)
	if len(got.Mirrors) != 1 || got.Mirrors[0] != want.Mirrors[0] || got.MirrorNote != want.MirrorNote {
		t.Fatalf("options = %+v raw=%s", got, raw)
	}
}
