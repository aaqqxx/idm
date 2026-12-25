package logic

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gammazero/workerpool"
	"github.com/maxuanquang/idm/internal/configs"
	"github.com/maxuanquang/idm/internal/dataaccess/database"
	"github.com/maxuanquang/idm/internal/dataaccess/file"
	"github.com/maxuanquang/idm/internal/dataaccess/mq/producer"
	"github.com/maxuanquang/idm/internal/download"
	"github.com/maxuanquang/idm/internal/generated/grpc/idm"
	"github.com/maxuanquang/idm/internal/utils"
	"go.uber.org/zap"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"gorm.io/gorm"
)

const (
	DownloadTaskMetadataKeyFileName = "file-name"
)

var (
	ErrPermissionDenied         = status.Error(codes.PermissionDenied, "permission denied")
	ErrDownloadTaskNotCompleted = status.Error(codes.FailedPrecondition, "download task not completed")
	// ErrQueueFull means the task is still pending because every transfer slot
	// is already taken. Callers should leave it queued instead of treating
	// this as a failed download.
	ErrQueueFull = errors.New("download queue is full")
)

// QueueStatus is how many transfers are running and how many are waiting.
type QueueStatus struct {
	Active    int
	MaxActive int
	Waiting   int
}

type claimResult int

const (
	claimStarted claimResult = iota
	claimBusy
	claimFull
)

type CreateDownloadTaskInput struct {
	Token              string
	Type               idm.DownloadType
	URL                string
	MaxConnections     int
	MaxBytesPerSecond  int64
	PreferHeight       int
	Proxy              string
	CookiesFromBrowser string
	Referer            string
	Cookie             string
	Username           string
	Password           string
	Mirrors            []string
}

type CreateDownloadTaskOutput struct {
	DownloadTask idm.DownloadTask
}

type GetDownloadTaskListInput struct {
	Token  string
	Offset uint64
	Limit  uint64
}

type GetDownloadTaskListOutput struct {
	DownloadTaskList       []*idm.DownloadTask
	TotalDownloadTaskCount uint64
}

type UpdateDownloadTaskInput struct {
	Token          string
	DownloadTaskID uint64
	DownloadStatus uint16
	Metadata       string
}

type UpdateDownloadTaskOutput struct {
	DownloadTask idm.DownloadTask
}

type DeleteDownloadTaskInput struct {
	Token          string
	DownloadTaskID uint64
}

type ExecuteDownloadTaskInput struct {
	DownloadTaskID uint64
}

type GetDownloadTaskFileInput struct {
	Token          string
	DownloadTaskID uint64
}

type GetDownloadTaskFileOutput struct {
	Reader      io.ReadCloser
	FileName    string
	ContentType string
}

type DownloadTaskLogic interface {
	CreateDownloadTask(ctx context.Context, in CreateDownloadTaskInput) (CreateDownloadTaskOutput, error)
	GetDownloadTaskList(ctx context.Context, in GetDownloadTaskListInput) (GetDownloadTaskListOutput, error)
	UpdateDownloadTask(ctx context.Context, in UpdateDownloadTaskInput) (UpdateDownloadTaskOutput, error)
	UpdateFailedDownloadTaskStatusToPending(ctx context.Context) error
	DeleteDownloadTask(ctx context.Context, in DeleteDownloadTaskInput) error

	ExecuteDownloadTask(ctx context.Context, in ExecuteDownloadTaskInput) error
	ExecuteAllPendingDownloadTask(ctx context.Context) error
	PauseDownloadTask(ctx context.Context, in PauseDownloadTaskInput) error
	RecoverInterruptedDownloads(ctx context.Context) error
	QueueStatus(ctx context.Context, token string) (QueueStatus, error)

	GetDownloadTaskFile(ctx context.Context, in GetDownloadTaskFileInput) (GetDownloadTaskFileOutput, error)
}

type PauseDownloadTaskInput struct {
	Token          string
	DownloadTaskID uint64
}

// runHandle is the in-flight transfer for one task. Pause flips the flag
// before cancelling so the worker records Paused instead of Failed.
type runHandle struct {
	ctx    context.Context
	cancel context.CancelFunc
	paused atomic.Bool
}

func NewDownloadTaskLogic(
	tokenLogic TokenLogic,
	accountDataAccessor database.AccountDataAccessor,
	downloadTaskDataAccessor database.DownloadTaskDataAccessor,
	downloadTaskCreatedProducer producer.DownloadTaskCreatedProducer,
	fileClient file.Client,
	database database.Database,
	logger *zap.Logger,
	cronConfig configs.Cron,
	downloadConfig configs.Download,
) (DownloadTaskLogic, error) {
	return &downloadTaskLogic{
		tokenLogic:                  tokenLogic,
		accountDataAccessor:         accountDataAccessor,
		downloadTaskDataAccessor:    downloadTaskDataAccessor,
		downloadTaskCreatedProducer: downloadTaskCreatedProducer,
		fileClient:                  fileClient,
		database:                    database,
		logger:                      logger,
		cronConfig:                  cronConfig,
		downloadConfig:              downloadConfig,
	}, nil
}

type downloadTaskLogic struct {
	tokenLogic                  TokenLogic
	accountDataAccessor         database.AccountDataAccessor
	downloadTaskDataAccessor    database.DownloadTaskDataAccessor
	downloadTaskCreatedProducer producer.DownloadTaskCreatedProducer
	fileClient                  file.Client
	database                    database.Database
	logger                      *zap.Logger
	cronConfig                  configs.Cron
	downloadConfig              configs.Download
	queueMu                     sync.Mutex
	active                      int
	runs                        sync.Map
}

// CreateDownloadTask implements DownloadTaskLogic.
func (d *downloadTaskLogic) CreateDownloadTask(ctx context.Context, in CreateDownloadTaskInput) (CreateDownloadTaskOutput, error) {
	logged := in
	logged.Cookie = ""
	logged.Password = ""
	logger := utils.LoggerWithContext(ctx, d.logger).With(zap.Any("create_download_task_input", logged))

	accountID, _, err := d.tokenLogic.GetAccountIDAndExpireTime(ctx, in.Token)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get account id and expire time from token")
		return CreateDownloadTaskOutput{}, status.Error(codes.Unauthenticated, "authentication token is invalid")
	}

	if in.MaxConnections < 0 {
		in.MaxConnections = 0
	}
	if hard := d.downloadConfig.Engine.Normalize().HardCap; hard > 0 && in.MaxConnections > hard {
		in.MaxConnections = hard
	}
	if in.MaxBytesPerSecond < 0 {
		in.MaxBytesPerSecond = 0
	}
	if in.PreferHeight < 144 || in.PreferHeight > 4320 {
		in.PreferHeight = 0
	}

	account, err := d.accountDataAccessor.GetAccountByID(ctx, accountID)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get account from database")
		return CreateDownloadTaskOutput{}, status.Error(codes.NotFound, "account not found")
	}

	var createdDownloadTask database.DownloadTask
	txErr := d.database.Transaction(func(tx *gorm.DB) error {
		var err error

		opt := taskOptions{
			MaxConnections:     in.MaxConnections,
			MaxBytesPerSecond:  in.MaxBytesPerSecond,
			PreferHeight:       in.PreferHeight,
			Proxy:              strings.TrimSpace(in.Proxy),
			CookiesFromBrowser: strings.ToLower(strings.TrimSpace(in.CookiesFromBrowser)),
			Referer:            strings.TrimSpace(in.Referer),
			Cookie:             strings.TrimSpace(in.Cookie),
			Username:           strings.TrimSpace(in.Username),
			Password:           in.Password,
			Mirrors:            cleanMirrors(in.URL, in.Mirrors),
		}
		createdDownloadTask, err = d.downloadTaskDataAccessor.WithDatabaseTransaction(tx).CreateDownloadTask(ctx, database.DownloadTask{
			OfAccountID:    accountID,
			DownloadType:   uint16(in.Type),
			DownloadURL:    in.URL,
			DownloadStatus: uint16(idm.DownloadStatus_Pending),
			Metadata:       opt.metadataJSON(),
		})
		if err != nil {
			logger.With(zap.Error(err)).Error("failed to create download task")
			return err
		}

		err = d.downloadTaskCreatedProducer.Produce(ctx, createdDownloadTask.DownloadTaskID)
		if err != nil {
			logger.With(zap.Error(err)).Error("failed to produce message download task created")
			return err
		}

		return nil
	})
	if txErr != nil {
		return CreateDownloadTaskOutput{}, status.Error(codes.Internal, "failed to create download task")
	}

	return CreateDownloadTaskOutput{
		DownloadTask: idm.DownloadTask{
			Id: createdDownloadTask.DownloadTaskID,
			OfAccount: &idm.Account{
				Id:          account.AccountID,
				AccountName: account.AccountName,
			},
			DownloadType:   idm.DownloadType(createdDownloadTask.DownloadType),
			Url:            createdDownloadTask.DownloadURL,
			DownloadStatus: idm.DownloadStatus(createdDownloadTask.DownloadStatus),
			Metadata:       publicMetadata(createdDownloadTask.Metadata),
		},
	}, nil
}

// GetDownloadTaskList implements DownloadTaskLogic.
func (d *downloadTaskLogic) GetDownloadTaskList(ctx context.Context, in GetDownloadTaskListInput) (GetDownloadTaskListOutput, error) {
	logger := utils.LoggerWithContext(ctx, d.logger).With(zap.Any("get_download_task_list_input", in))

	accountID, _, err := d.tokenLogic.GetAccountIDAndExpireTime(ctx, in.Token)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get account id and expire time from token")
		return GetDownloadTaskListOutput{}, status.Error(codes.Unauthenticated, "authentication token is invalid")
	}

	account, err := d.accountDataAccessor.GetAccountByID(ctx, accountID)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get account from database")
		return GetDownloadTaskListOutput{}, status.Error(codes.NotFound, "account not found")
	}

	// Get the list of download tasks for the account from the data accessor.
	downloadTasks, err := d.downloadTaskDataAccessor.GetDownloadTaskListOfAccount(ctx, accountID, in.Offset, in.Limit)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get download task list from data accessor")
		return GetDownloadTaskListOutput{}, status.Error(codes.Internal, "failed to get download task list")
	}

	// Get the total count of download tasks for the account from the data accessor.
	totalDownloadTaskCount, err := d.downloadTaskDataAccessor.GetDownloadTaskCountOfAccount(ctx, accountID)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get total download task count from data accessor")
		return GetDownloadTaskListOutput{}, status.Error(codes.Internal, "failed to get total download task count")
	}

	// Construct the output with the retrieved download tasks and total count.
	var outTaskList []*idm.DownloadTask
	for _, task := range downloadTasks {
		outTaskList = append(outTaskList, &idm.DownloadTask{
			Id: task.DownloadTaskID,
			OfAccount: &idm.Account{
				Id:          account.AccountID,
				AccountName: account.AccountName,
			},
			DownloadType:   idm.DownloadType(task.DownloadType),
			Url:            task.DownloadURL,
			DownloadStatus: idm.DownloadStatus(task.DownloadStatus),
			Metadata:       publicMetadata(task.Metadata),
		})
	}
	output := GetDownloadTaskListOutput{
		DownloadTaskList:       outTaskList,
		TotalDownloadTaskCount: totalDownloadTaskCount,
	}

	return output, nil
}

// UpdateDownloadTask implements DownloadTaskLogic.
func (d *downloadTaskLogic) UpdateDownloadTask(ctx context.Context, in UpdateDownloadTaskInput) (UpdateDownloadTaskOutput, error) {
	logger := utils.LoggerWithContext(ctx, d.logger).With(zap.Any("update_download_task_input", in))

	accountID, _, err := d.tokenLogic.GetAccountIDAndExpireTime(ctx, in.Token)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get account id and expire time from token")
		return UpdateDownloadTaskOutput{}, status.Error(codes.Unauthenticated, "authentication token is invalid")
	}

	account, err := d.accountDataAccessor.GetAccountByID(ctx, accountID)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get account from database")
		return UpdateDownloadTaskOutput{}, status.Error(codes.NotFound, "account not found")
	}

	downloadTask, err := d.downloadTaskDataAccessor.GetDownloadTask(ctx, in.DownloadTaskID)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get download task from database")
		return UpdateDownloadTaskOutput{}, status.Error(codes.NotFound, "download task not found")
	}

	if accountID != downloadTask.OfAccountID {
		return UpdateDownloadTaskOutput{}, status.Error(codes.PermissionDenied, "user do not have permission to update download task")
	}

	// Implement the logic to update the download task based on the input parameters
	var updatedTask database.DownloadTask
	txErr := d.database.Transaction(func(tx *gorm.DB) error {
		err = d.downloadTaskDataAccessor.WithDatabaseTransaction(tx).UpdateDownloadTask(ctx, in.DownloadTaskID, in.DownloadStatus, in.Metadata)
		if err != nil {
			logger.With(zap.Error(err)).Error("failed to update download task")
			return err
		}

		updatedTask, err = d.downloadTaskDataAccessor.WithDatabaseTransaction(tx).GetDownloadTaskForUpdate(ctx, in.DownloadTaskID)
		if err != nil {
			return err
		}

		// A retry should start immediately, the same way a newly created task does,
		// instead of waiting for the pending-task cron.
		resumable := downloadTask.DownloadStatus == uint16(idm.DownloadStatus_Failed) ||
			downloadTask.DownloadStatus == DownloadStatusPaused
		if in.DownloadStatus == uint16(idm.DownloadStatus_Pending) && resumable {
			if err = d.downloadTaskCreatedProducer.Produce(ctx, in.DownloadTaskID); err != nil {
				return err
			}
		}

		return nil
	})
	if txErr != nil {
		logger.With(zap.Error(txErr)).Error("transaction failed")
		return UpdateDownloadTaskOutput{}, status.Error(codes.Internal, txErr.Error())
	}

	// Return the updated download task in the output.
	return UpdateDownloadTaskOutput{
		DownloadTask: idm.DownloadTask{
			Id: updatedTask.DownloadTaskID,
			OfAccount: &idm.Account{
				Id:          account.AccountID,
				AccountName: account.AccountName,
			},
			DownloadType:   idm.DownloadType(updatedTask.DownloadType),
			Url:            updatedTask.DownloadURL,
			DownloadStatus: idm.DownloadStatus(updatedTask.DownloadStatus),
			Metadata:       publicMetadata(updatedTask.Metadata),
		},
	}, nil
}

// UpdateFailedDownloadTaskStatusToPending implements DownloadTaskLogic.
func (d *downloadTaskLogic) UpdateFailedDownloadTaskStatusToPending(ctx context.Context) error {
	return d.downloadTaskDataAccessor.UpdateFailedDownloadTaskStatusToPending(ctx)
}

// DeleteDownloadTask implements DownloadTaskLogic.
func (d *downloadTaskLogic) DeleteDownloadTask(ctx context.Context, in DeleteDownloadTaskInput) error {
	logger := utils.LoggerWithContext(ctx, d.logger).With(zap.Any("delete_download_task_input", in))

	accountID, _, err := d.tokenLogic.GetAccountIDAndExpireTime(ctx, in.Token)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get account id and expire time from token")
		return status.Error(codes.Unauthenticated, "authentication token is invalid")
	}

	downloadTask, err := d.downloadTaskDataAccessor.GetDownloadTask(ctx, in.DownloadTaskID)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to get download task from database")
		return status.Error(codes.NotFound, "download task not found")
	}

	if accountID != downloadTask.OfAccountID {
		return status.Error(codes.PermissionDenied, "user do not have permission to delete download task")
	}

	if handle, ok := d.runs.Load(in.DownloadTaskID); ok {
		handle.(*runHandle).cancel()
	}

	err = d.downloadTaskDataAccessor.DeleteDownloadTask(ctx, in.DownloadTaskID)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to delete download task")
		return status.Error(codes.Internal, "failed to delete download task")
	}

	return nil
}

// PauseDownloadTask stops an in-flight transfer and keeps its partial file
// so a later resume can continue. A task that is only queued is marked paused
// before a worker claims it.
func (d *downloadTaskLogic) PauseDownloadTask(ctx context.Context, in PauseDownloadTaskInput) error {
	logger := utils.LoggerWithContext(ctx, d.logger).With(zap.Uint64("download_task_id", in.DownloadTaskID))

	accountID, _, err := d.tokenLogic.GetAccountIDAndExpireTime(ctx, in.Token)
	if err != nil {
		return status.Error(codes.Unauthenticated, "authentication token is invalid")
	}
	downloadTask, err := d.downloadTaskDataAccessor.GetDownloadTask(ctx, in.DownloadTaskID)
	if err != nil {
		return status.Error(codes.NotFound, "download task not found")
	}
	if accountID != downloadTask.OfAccountID {
		return status.Error(codes.PermissionDenied, "user do not have permission to pause download task")
	}
	if downloadTask.DownloadStatus == uint16(idm.DownloadStatus_Success) {
		return status.Error(codes.FailedPrecondition, "completed download cannot be paused")
	}
	if downloadTask.DownloadStatus == DownloadStatusPaused {
		return nil
	}

	if handle, ok := d.runs.Load(in.DownloadTaskID); ok {
		run := handle.(*runHandle)
		run.paused.Store(true)
		run.cancel()
		return nil
	}

	if err = d.downloadTaskDataAccessor.UpdateDownloadTask(ctx, in.DownloadTaskID, DownloadStatusPaused, ""); err != nil {
		logger.With(zap.Error(err)).Error("failed to pause download task")
		return status.Error(codes.Internal, "failed to pause download task")
	}
	return nil
}

// RecoverInterruptedDownloads requeues transfers that were still marked
// downloading when this process started. Their partial files and checkpoints
// stay on disk, so the next run continues instead of starting over.
func (d *downloadTaskLogic) RecoverInterruptedDownloads(ctx context.Context) error {
	ids, err := d.downloadTaskDataAccessor.GetDownloadTaskIDsByStatus(ctx, uint16(idm.DownloadStatus_Downloading))
	if err != nil {
		return err
	}
	for _, id := range ids {
		if _, running := d.runs.Load(id); running {
			continue
		}
		if err = d.downloadTaskDataAccessor.UpdateDownloadTask(ctx, id, uint16(idm.DownloadStatus_Pending), ""); err != nil {
			d.logger.With(zap.Uint64("download_task_id", id), zap.Error(err)).Error("failed to requeue interrupted download")
			continue
		}
		if err = d.downloadTaskCreatedProducer.Produce(ctx, id); err != nil {
			d.logger.With(zap.Uint64("download_task_id", id), zap.Error(err)).Error("failed to publish recovered download")
		}
	}
	if len(ids) > 0 {
		d.logger.With(zap.Int("count", len(ids))).Info("requeued interrupted downloads")
	}
	return nil
}

func (d *downloadTaskLogic) maxActiveDownloads() int {
	n := d.downloadConfig.Engine.Normalize().MaxActiveDownloads
	if n <= 0 {
		return 3
	}
	return n
}

func (d *downloadTaskLogic) activeCount() int {
	d.queueMu.Lock()
	defer d.queueMu.Unlock()
	return d.active
}

// claim reserves a transfer slot. The download itself runs after the task
// leaves Pending, so a full queue can return without blocking the caller.
func (d *downloadTaskLogic) claim(id uint64) claimResult {
	d.queueMu.Lock()
	defer d.queueMu.Unlock()
	if _, ok := d.runs.Load(id); ok {
		return claimBusy
	}
	if d.active >= d.maxActiveDownloads() {
		return claimFull
	}
	runCtx, cancel := context.WithCancel(context.Background())
	d.runs.Store(id, &runHandle{ctx: runCtx, cancel: cancel})
	d.active++
	return claimStarted
}

func (d *downloadTaskLogic) release(id uint64) {
	d.queueMu.Lock()
	handle, ok := d.runs.LoadAndDelete(id)
	if ok && d.active > 0 {
		d.active--
	}
	d.queueMu.Unlock()
	if !ok {
		return
	}
	if run, isRun := handle.(*runHandle); isRun && run.cancel != nil {
		run.cancel()
	}
}

// promote starts the oldest pending tasks that fit in the free slots.
func (d *downloadTaskLogic) promote(ctx context.Context) {
	if d.activeCount() >= d.maxActiveDownloads() {
		return
	}
	ids, err := d.downloadTaskDataAccessor.GetPendingDownloadTaskIDList(ctx)
	if err != nil {
		d.logger.With(zap.Error(err)).Error("failed to list queued downloads")
		return
	}
	for _, id := range ids {
		err = d.ExecuteDownloadTask(ctx, ExecuteDownloadTaskInput{DownloadTaskID: id})
		if errors.Is(err, ErrQueueFull) {
			return
		}
		if err != nil {
			d.logger.With(zap.Uint64("download_task_id", id), zap.Error(err)).Debug("queued download was not started")
		}
	}
}

// QueueStatus implements DownloadTaskLogic.
func (d *downloadTaskLogic) QueueStatus(ctx context.Context, token string) (QueueStatus, error) {
	if _, _, err := d.tokenLogic.GetAccountIDAndExpireTime(ctx, token); err != nil {
		return QueueStatus{}, status.Error(codes.Unauthenticated, "authentication token is invalid")
	}
	waiting, err := d.downloadTaskDataAccessor.GetPendingDownloadTaskIDList(ctx)
	if err != nil {
		return QueueStatus{}, status.Error(codes.Internal, "failed to read queue")
	}
	return QueueStatus{
		Active:    d.activeCount(),
		MaxActive: d.maxActiveDownloads(),
		Waiting:   len(waiting),
	}, nil
}

// ExecuteDownloadTask implements DownloadTaskLogic.
func (d *downloadTaskLogic) ExecuteDownloadTask(ctx context.Context, in ExecuteDownloadTaskInput) error {
	switch d.claim(in.DownloadTaskID) {
	case claimBusy:
		return nil
	case claimFull:
		return ErrQueueFull
	}

	logger := utils.LoggerWithContext(ctx, d.logger).With(zap.Any("execute_download_task_input", in))

	downloadTask, err := d.updateDownloadTaskStatusFromPendingToDownloading(ctx, in.DownloadTaskID)
	if err != nil {
		d.release(in.DownloadTaskID)
		logger.With(zap.Error(err)).Error("can not update task status from pending to downloading")
		return err
	}

	go d.runClaimedDownload(downloadTask)
	return nil
}

func (d *downloadTaskLogic) runClaimedDownload(downloadTask database.DownloadTask) {
	defer func() {
		d.release(downloadTask.DownloadTaskID)
		d.promote(context.Background())
	}()

	raw, ok := d.runs.Load(downloadTask.DownloadTaskID)
	if !ok {
		return
	}
	handle := raw.(*runHandle)
	runCtx := handle.ctx
	logger := d.logger.With(zap.Uint64("download_task_id", downloadTask.DownloadTaskID))
	dbCtx := context.Background()

	if handle.paused.Load() || runCtx.Err() != nil {
		if updateErr := d.downloadTaskDataAccessor.UpdateDownloadTask(dbCtx, downloadTask.DownloadTaskID, DownloadStatusPaused, ""); updateErr != nil {
			logger.With(zap.Error(updateErr)).Error("failed to mark download task paused")
		}
		return
	}

	opt := taskOptionsFromMetadata(downloadTask.Metadata)
	cfg := d.downloadConfig
	cfg.Engine = opt.apply(cfg.Engine.Normalize())

	fileName := fmt.Sprintf("%d", downloadTask.DownloadTaskID)
	var (
		progressMu      sync.Mutex
		progressStopped bool
		lastProgress    time.Time
	)
	onProgress := func(p download.Progress) {
		progressMu.Lock()
		defer progressMu.Unlock()
		if progressStopped || handle.paused.Load() {
			return
		}
		// The first sample has no rate yet. Skip it so the queue does not
		// sit on a 0 B/s reading, unless the transfer stays quiet.
		// A title or stage update is useful immediately, even before bytes move.
		if p.BytesPerS == 0 && lastProgress.IsZero() && p.Name == "" && p.Stage == "" {
			lastProgress = time.Now()
			return
		}
		if time.Since(lastProgress) < 400*time.Millisecond {
			return
		}
		lastProgress = time.Now()
		blob, marshalErr := snapshotMetadata(progressSnapshot(p), opt)
		if marshalErr != nil {
			return
		}
		if p.Name != "" || p.Stage != "" {
			extra := map[string]any{}
			if p.Name != "" {
				extra["remote-name"] = p.Name
			}
			if p.Stage != "" {
				extra["stage"] = p.Stage
			}
			blob = mergeMetadata(blob, extra)
		}
		if updateErr := d.downloadTaskDataAccessor.UpdateDownloadTask(dbCtx, downloadTask.DownloadTaskID, uint16(idm.DownloadStatus_Downloading), blob); updateErr != nil {
			logger.With(zap.Error(updateErr)).Warn("failed to persist download progress")
		}
	}
	stopProgress := func() {
		progressMu.Lock()
		progressStopped = true
		progressMu.Unlock()
	}

	// Route by URL scheme for FTP rather than by the DownloadType enum: the
	// enum is a wire-protocol contract shared with clients, so extending it
	// would require regenerating descriptors, gateway code, and the OpenAPI
	// document together. The scheme is unambiguous anyway.
	// cfg already carries this task's connection, rate, height, proxy, and cookies.
	isFTP := isFTPURL(downloadTask.DownloadURL)

	var (
		downloader Downloader
		err        error
	)
	switch {
	case downloadTask.DownloadType == uint16(idm.DownloadType_HTTP) || isFTP:
		if isFTP {
			downloader, err = NewFTPDownloader(downloadTask.DownloadURL, cfg, d.fileClient, d.logger, onProgress)
		} else {
			downloader, err = NewHTTPDownloader(downloadTask.DownloadURL, cfg, d.fileClient, d.logger, onProgress)
		}
		if err != nil {
			logger.With(zap.Error(err)).Error("can not create downloader")
			d.markFailed(downloadTask, fileName, err)
			return
		}
	default:
		err = fmt.Errorf("unsupported download type %d for %q", downloadTask.DownloadType, downloadTask.DownloadURL)
		logger.Error("download type not supported", zap.Error(err))
		d.markFailed(downloadTask, fileName, err)
		return
	}

	metadata, err := downloader.Download(runCtx, fileName)
	stopProgress()
	if err != nil {
		if handle.paused.Load() {
			if updateErr := d.downloadTaskDataAccessor.UpdateDownloadTask(dbCtx, downloadTask.DownloadTaskID, DownloadStatusPaused, ""); updateErr != nil {
				logger.With(zap.Error(updateErr)).Error("failed to mark download task paused")
			}
			logger.Info("download task paused")
			return
		}
		if errors.Is(err, context.Canceled) {
			logger.Info("download task interrupted")
			return
		}
		logger.With(zap.Error(err)).Error("filed to download file")
		d.markFailed(downloadTask, fileName, err)
		return
	}

	stampOptions(metadata, opt)
	jsonMetadata, err := json.Marshal(metadata)
	if err != nil {
		logger.With(zap.Error(err)).Error("can not marshal metadata")
		return
	}
	err = d.downloadTaskDataAccessor.UpdateDownloadTask(dbCtx, downloadTask.DownloadTaskID, uint16(idm.DownloadStatus_Success), string(jsonMetadata))
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to update download task status to success")
		return
	}

	logger.Info("download task executed successfully")
}

func (d *downloadTaskLogic) markFailed(downloadTask database.DownloadTask, fileName string, cause error) {
	if d.tryNextMirror(downloadTask.DownloadTaskID, fileName, cause) {
		return
	}
	logger := d.logger.With(zap.Uint64("download_task_id", downloadTask.DownloadTaskID))
	current, readErr := d.downloadTaskDataAccessor.GetDownloadTask(context.Background(), downloadTask.DownloadTaskID)
	base := downloadTask.Metadata
	if readErr == nil {
		base = current.Metadata
	}
	failMeta := mergeMetadata(base, map[string]any{"error": friendlyDownloadError(cause), "file-name": fileName, "stage": ""})
	if updateErr := d.downloadTaskDataAccessor.UpdateDownloadTask(context.Background(), downloadTask.DownloadTaskID, uint16(idm.DownloadStatus_Failed), failMeta); updateErr != nil {
		logger.With(zap.Error(updateErr)).Error("failed to update download task status to failed")
	}
}

// ExecuteAllPendingDownloadTask implements DownloadTaskLogic.
func (d *downloadTaskLogic) ExecuteAllPendingDownloadTask(ctx context.Context) error {
	logger := utils.LoggerWithContext(ctx, d.logger)

	pendingDownloadTaskIDList, err := d.downloadTaskDataAccessor.GetPendingDownloadTaskIDList(ctx)
	if err != nil {
		return err
	}
	if len(pendingDownloadTaskIDList) == 0 {
		logger.Info("no pending download task found")
		return nil
	}

	logger.
		With(zap.Int("len(pending_download_task_id_list)", len(pendingDownloadTaskIDList))).
		Info("pending download task found")

	workerPool := workerpool.New(d.cronConfig.ExecuteAllPendingDownloadTask.ConcurrencyLimit)
	for _, id := range pendingDownloadTaskIDList {
		workerPool.Submit(func() {
			executeDownloadTaskErr := d.ExecuteDownloadTask(ctx, ExecuteDownloadTaskInput{
				DownloadTaskID: id,
			})
			if executeDownloadTaskErr == nil || errors.Is(executeDownloadTaskErr, ErrQueueFull) {
				return
			}
			logger.
				With(zap.Uint64("download_task_id", id)).
				With(zap.Error(executeDownloadTaskErr)).
				Error("failed to execute download_task")
		})
	}

	workerPool.StopWait()
	return nil
}

func (d *downloadTaskLogic) updateDownloadTaskStatusFromPendingToDownloading(ctx context.Context, downloadTaskID uint64) (database.DownloadTask, error) {

	var (
		downloadTask database.DownloadTask
		txErr        error
		err          error
	)

	txErr = d.database.Transaction(func(tx *gorm.DB) error {
		downloadTask, err = d.downloadTaskDataAccessor.WithDatabaseTransaction(tx).GetDownloadTaskForUpdate(ctx, downloadTaskID)
		if err != nil {
			d.logger.With(zap.Error(err)).Error("failed to get download task")
			return err
		}

		if downloadTask.DownloadStatus != uint16(idm.DownloadStatus_Pending) {
			d.logger.Error("download task not in pending status to download")
			return fmt.Errorf("download task not in pending status to download")
		}

		err = d.downloadTaskDataAccessor.WithDatabaseTransaction(tx).UpdateDownloadTask(ctx, downloadTaskID, uint16(idm.DownloadStatus_Downloading), "")
		if err != nil {
			return err
		}

		return nil
	})
	if txErr != nil {
		return database.DownloadTask{}, txErr
	}

	return downloadTask, nil
}

// GetDownloadTaskFile implements DownloadTaskLogic.
func (d *downloadTaskLogic) GetDownloadTaskFile(ctx context.Context, in GetDownloadTaskFileInput) (GetDownloadTaskFileOutput, error) {
	logger := utils.LoggerWithContext(ctx, d.logger).With(zap.Any("get_download_task_file_input", in))

	accountID, _, err := d.tokenLogic.GetAccountIDAndExpireTime(ctx, in.Token)
	if err != nil {
		return GetDownloadTaskFileOutput{}, err
	}

	downloadTask, err := d.downloadTaskDataAccessor.GetDownloadTask(ctx, in.DownloadTaskID)
	if err != nil {
		return GetDownloadTaskFileOutput{}, err
	}

	if accountID != downloadTask.OfAccountID {
		return GetDownloadTaskFileOutput{}, ErrPermissionDenied
	}

	if downloadTask.DownloadStatus != uint16(idm.DownloadStatus_Success) {
		return GetDownloadTaskFileOutput{}, ErrDownloadTaskNotCompleted
	}

	var downloadTaskMetadata map[string]any
	err = json.Unmarshal([]byte(downloadTask.Metadata), &downloadTaskMetadata)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to unmarshal metadata")
		return GetDownloadTaskFileOutput{}, err
	}

	fileName, ok := downloadTaskMetadata[DownloadTaskMetadataKeyFileName]
	if !ok {
		logger.Error("file name not found in metadata")
		return GetDownloadTaskFileOutput{}, ErrDownloadTaskNotCompleted
	}
	storedName, _ := fileName.(string)

	readCloser, err := d.fileClient.Read(ctx, storedName)
	if err != nil {
		logger.With(zap.Error(err)).Error("failed to read file")
		return GetDownloadTaskFileOutput{}, err
	}

	displayName := storedName
	if remote, ok := downloadTaskMetadata[MetadataKeyRemoteName].(string); ok && remote != "" {
		displayName = remote
	}
	contentType, _ := downloadTaskMetadata[HTTPMetadataKeyContentType].(string)

	return GetDownloadTaskFileOutput{
		Reader:      readCloser,
		FileName:    displayName,
		ContentType: contentType,
	}, nil
}

func friendlyDownloadError(cause error) string {
	if cause == nil {
		return ""
	}
	msg := cause.Error()
	for _, marker := range []string{
		"YouTube 要求登录验证",
		"这是私享视频",
		"视频不可用",
		"未安装 yt-dlp",
	} {
		if i := strings.Index(msg, marker); i >= 0 {
			return msg[i:]
		}
	}
	return msg
}
