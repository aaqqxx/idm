package logic

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"github.com/maxuanquang/idm/internal/dataaccess/file"
	"github.com/maxuanquang/idm/internal/download"
	"github.com/maxuanquang/idm/internal/generated/grpc/idm"
	"go.uber.org/zap"
)

const maxMirrors = 8

// cleanMirrors drops blanks, the primary URL, and duplicates. Order stays the
// order the user gave, because that is the order failover should try.
func cleanMirrors(primary string, mirrors []string) []string {
	seen := map[string]struct{}{strings.TrimSpace(primary): {}}
	out := make([]string, 0, len(mirrors))
	for _, raw := range mirrors {
		item := strings.TrimSpace(raw)
		if item == "" {
			continue
		}
		if _, ok := seen[item]; ok {
			continue
		}
		seen[item] = struct{}{}
		out = append(out, item)
		if len(out) == maxMirrors {
			break
		}
	}
	return out
}

func takeNextMirror(current string, mirrors []string) (string, []string, bool) {
	rest := cleanMirrors(current, mirrors)
	if len(rest) == 0 {
		return "", nil, false
	}
	return rest[0], rest[1:], true
}

func mirrorNote(remaining int) string {
	if remaining <= 0 {
		return "已换用备用地址"
	}
	return fmt.Sprintf("已换用备用地址（还剩 %d 个）", remaining)
}

// shouldSwitchMirror reports whether a failed transfer may move to the next
// address. A cancel is the user stopping the task. A disk error would fail
// again on the next host, and mixing that with a source change hides the real
// cause.
func shouldSwitchMirror(cause error) bool {
	if cause == nil || errors.Is(cause, context.Canceled) {
		return false
	}
	msg := strings.ToLower(cause.Error())
	for _, marker := range []string{
		"no space left",
		"disk full",
		"not enough space",
		"permission denied",
		"read-only file system",
		"operation not permitted",
	} {
		if strings.Contains(msg, marker) {
			return false
		}
	}
	return true
}

// discardTransferState removes bytes and checkpoints from the address that
// just failed. A later mirror must not resume those bytes: two hosts can
// serve different files under names that look the same.
func (d *downloadTaskLogic) discardTransferState(fileName, rawURL string) {
	dir := strings.TrimSpace(d.downloadConfig.DownloadDirectory)
	if dir == "" {
		dir = "downloads"
	}
	paths := []string{
		filepath.Join(dir, fileName),
		filepath.Join(dir, fileName+".part"),
		filepath.Join(dir, fileName+".segdir"),
		fileName + ".segdir",
		file.SpoolPath(fileName),
		file.SpoolPath(fileName) + ".part",
	}
	for _, path := range paths {
		_ = os.RemoveAll(path)
	}

	stateDir := download.StateDir(d.downloadConfig.Engine.StateDirectory, dir)
	_ = download.DropCheckpoint(download.CheckpointPath(stateDir, rawURL))
	_ = download.DropCheckpoint(download.CheckpointPath(stateDir, "ftp:"+fileName+":"+rawURL))
}

// tryNextMirror retargets a failed task at its next backup address.
// It returns true when the task was queued again.
func (d *downloadTaskLogic) tryNextMirror(taskID uint64, fileName string, cause error) bool {
	if !shouldSwitchMirror(cause) {
		return false
	}
	current, err := d.downloadTaskDataAccessor.GetDownloadTask(context.Background(), taskID)
	if err != nil {
		return false
	}
	opt := taskOptionsFromMetadata(current.Metadata)
	next, rest, ok := takeNextMirror(current.DownloadURL, opt.Mirrors)
	if !ok {
		return false
	}

	d.discardTransferState(fileName, current.DownloadURL)
	opt.Mirrors = rest
	opt.MirrorNote = mirrorNote(len(rest))
	if err = d.downloadTaskDataAccessor.RetargetDownloadTask(
		context.Background(),
		taskID,
		next,
		uint16(idm.DownloadStatus_Pending),
		opt.metadataJSON(),
	); err != nil {
		d.logger.With(zap.Uint64("download_task_id", taskID), zap.Error(err)).Error("failed to switch download mirror")
		return false
	}
	if err = d.downloadTaskCreatedProducer.Produce(context.Background(), taskID); err != nil {
		d.logger.With(zap.Uint64("download_task_id", taskID), zap.Error(err)).Error("failed to queue mirror download")
	}
	d.logger.With(
		zap.Uint64("download_task_id", taskID),
		zap.String("from", current.DownloadURL),
		zap.String("to", next),
		zap.Int("remaining", len(rest)),
	).Info("switched download to the next mirror")
	return true
}
