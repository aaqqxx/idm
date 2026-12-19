package logic

import (
	"context"
	"errors"
	"testing"

	"github.com/maxuanquang/idm/internal/configs"
)

func TestQueueClaimsUpToTheActiveLimit(t *testing.T) {
	d := &downloadTaskLogic{
		downloadConfig: configs.Download{Engine: configs.Engine{MaxActiveDownloads: 2}},
	}

	if d.claim(1) != claimStarted || d.claim(2) != claimStarted {
		t.Fatal("first two tasks should take the open slots")
	}
	if d.claim(3) != claimFull {
		t.Fatal("third task should stay queued")
	}
	if d.claim(1) != claimBusy {
		t.Fatal("a task that already holds a slot should not take another")
	}
	if got := d.activeCount(); got != 2 {
		t.Fatalf("active = %d, want 2", got)
	}

	err := d.ExecuteDownloadTask(context.Background(), ExecuteDownloadTaskInput{DownloadTaskID: 3})
	if !errors.Is(err, ErrQueueFull) {
		t.Fatalf("full queue returned %v", err)
	}
	if err = d.ExecuteDownloadTask(context.Background(), ExecuteDownloadTaskInput{DownloadTaskID: 1}); err != nil {
		t.Fatalf("already running returned %v", err)
	}

	d.release(2)
	if d.claim(3) != claimStarted {
		t.Fatal("a freed slot should start the next task")
	}
	d.release(99)
	if got := d.activeCount(); got != 2 {
		t.Fatalf("active after extra release = %d, want 2", got)
	}
}

func TestMaxActiveDownloadsDefaultsToThree(t *testing.T) {
	d := &downloadTaskLogic{downloadConfig: configs.Download{}}
	if got := d.maxActiveDownloads(); got != 3 {
		t.Fatalf("max active = %d, want 3", got)
	}
	for id := uint64(1); id <= 3; id++ {
		if d.claim(id) != claimStarted {
			t.Fatalf("task %d should start under the default limit", id)
		}
	}
	if d.claim(4) != claimFull {
		t.Fatal("default limit should keep the fourth task queued")
	}
}
