package logic

import (
	"context"
	"fmt"
	"strings"
	"time"

	"github.com/maxuanquang/idm/internal/configs"
	"github.com/maxuanquang/idm/internal/dataaccess/file"
	"github.com/maxuanquang/idm/internal/download"
	"github.com/maxuanquang/idm/internal/utils"
	"go.uber.org/zap"
)

const (
	HTTPMetadataKeyContentType    = "Content-Type"
	HTTPResponseHeaderContentType = "Content-Type"

	MetadataKeyFileName     = "file-name"
	MetadataKeySize         = "size"
	MetadataKeySegments     = "segments"
	MetadataKeyConnections  = "peak-connections"
	MetadataKeyResumed      = "resumed"
	MetadataKeyElapsedMS    = "elapsed-ms"
	MetadataKeyRemoteName   = "remote-name"
	MetadataKeySupportsRage = "supports-range"
	MetadataKeyKind         = "kind"
	MetadataKeyHeight       = "height"
	MetadataKeyBandwidth    = "bandwidth"
	MetadataKeyEncrypted    = "encrypted"
	MetadataKeyHasFFmpeg    = "has-ffmpeg"
)

type Downloader interface {
	Download(ctx context.Context, fileName string) (map[string]any, error)
}

func NewHTTPDownloader(
	url string,
	downloadConfig configs.Download,
	fileClient file.Client,
	logger *zap.Logger,
	onProgress func(download.Progress),
) (Downloader, error) {
	return &httpDownloader{
		url:        url,
		cfg:        downloadConfig,
		files:      fileClient,
		logger:     logger,
		onProgress: onProgress,
	}, nil
}

// NewFTPDownloader builds a downloader for ftp:// URLs.
//
// FTP parallelism comes from REST rather than Range: each connection opens its
// own control+data pair and restarts the transfer at its own offset. The
// segment scheduler is the same one the HTTP engine uses.
func NewFTPDownloader(
	url string,
	downloadConfig configs.Download,
	fileClient file.Client,
	logger *zap.Logger,
	onProgress func(download.Progress),
) (Downloader, error) {
	return &ftpDownloader{
		url:        url,
		cfg:        downloadConfig,
		files:      fileClient,
		logger:     logger,
		onProgress: onProgress,
	}, nil
}

type ftpDownloader struct {
	url        string
	cfg        configs.Download
	files      file.Client
	logger     *zap.Logger
	onProgress func(download.Progress)
}

// Download implements Downloader for FTP transfers.
func (f *ftpDownloader) Download(ctx context.Context, fileName string) (map[string]any, error) {
	logger := utils.LoggerWithContext(ctx, f.logger).With(
		zap.String("url", f.url),
		zap.String("file_name", fileName),
	)

	eng := f.cfg.Engine.Normalize()

	var lastLog time.Time
	res, err := download.RunFTP(ctx, download.FTPOptions{
		URL:      f.url,
		User:     eng.Username,
		Password: eng.Password,

		MaxConnections: eng.MaxConnections,
		HardCap:        eng.HardCap,
		MinChunk:       eng.MinChunkSize,
		MinWorkUnit:    eng.MinWorkUnit,
		IdleTimeout:    mustParseDuration(eng.IdleTimeout, 30*time.Second),
		MaxRetries:     eng.MaxRetries,
		BufferSize:     eng.BufferSize,
		DialTimeout:    mustParseDuration(eng.DialTimeout, 15*time.Second),

		NoOverwrite:        eng.NoOverwrite,
		DisablePreallocate: eng.DisablePreallocate,
		Proxy:              eng.Proxy,
		Throttle:           download.NewThrottle(eng.MaxBytesPerSecond),

		EnableResume:      eng.EnableResume,
		StateDir:          eng.StateDirectory,
		CheckpointPathKey: fileName,

		SavePath: fileName,

		Progress: func(p download.Progress) {
			if f.onProgress != nil {
				f.onProgress(p)
			}
			now := time.Now()
			if now.Sub(lastLog) < 5*time.Second && p.Completed != p.Total {
				return
			}
			lastLog = now
			pct := 0.0
			if p.Total > 0 {
				pct = float64(p.Completed) / float64(p.Total) * 100
			}
			logger.Info("ftp progress",
				zap.Int64("completed", p.Completed),
				zap.Int64("total", p.Total),
				zap.Float64("percent", pct),
				zap.Int("active", p.Active),
				zap.Int("segments", p.Segments),
			)
		},
	})
	if err != nil {
		logger.With(zap.Error(err)).Error("ftp download failed")
		return nil, fmt.Errorf("ftp download %s: %w", f.url, err)
	}

	logger.Info("ftp download complete",
		zap.Int64("size", res.Size),
		zap.Int("segments", res.Segments),
		zap.Int("connections", res.PeakActive),
		zap.Int("retries", res.Retries),
		zap.Bool("resumed", res.Resumed),
		zap.Duration("elapsed", res.Elapsed),
	)

	return map[string]any{
		HTTPMetadataKeyContentType: "application/octet-stream",
		MetadataKeyFileName:        fileName,
		MetadataKeySize:            res.Size,
		MetadataKeySegments:        res.Segments,
		MetadataKeyConnections:     res.PeakActive,
		MetadataKeyResumed:         res.Resumed,
		MetadataKeyElapsedMS:       res.Elapsed.Milliseconds(),
	}, nil
}

type httpDownloader struct {
	url        string
	cfg        configs.Download
	files      file.Client
	logger     *zap.Logger
	onProgress func(download.Progress)
}

// Download implements Downloader.
//
// The segmented engine probes the server first (size, Range support, ETag),
// plans parallelism from the byte count, then drives a worker pool that
// claims, splits, and steals segments until the table completes. The payload
// lands in the file sink via random-access writes, so there is no join step.
func (h *httpDownloader) Download(ctx context.Context, fileName string) (map[string]any, error) {
	logger := utils.LoggerWithContext(ctx, h.logger).With(
		zap.String("url", h.url),
		zap.String("file_name", fileName),
	)

	eng := h.cfg.Engine.Normalize()

	reqOpts := download.RequestOptions{
		UserAgent: eng.UserAgent,
		Headers:   eng.Headers,
		Referer:   eng.Referer,
		Cookies:   eng.Cookies,
		Username:  eng.Username,
		Password:  eng.Password,
	}

	// Video pages (YouTube and similar) need yt-dlp: the media is behind a
	// page and often split into tracks. Checked before the raw-stream cases
	// so a supported site is routed even when its URL has no stream suffix.
	if eng.EnableVideoPageDetection && download.URLLooksLikeVideoPage(h.url) {
		return h.downloadVideoPage(ctx, fileName, eng, logger)
	}

	// Streams (HLS/DASH) are many small resources rather than one ranged
	// object, so they get their own pool-based path. Detection is content
	// based, not extension based, because signed URLs usually hide it.
	if eng.EnableStreamDetection && download.URLLooksLikeStream(h.url) {
		return h.downloadStream(ctx, fileName, eng, reqOpts, logger)
	}

	var lastLog time.Time
	res, err := download.RunSession(ctx, download.SessionConfig{
		URL:          h.url,
		Engine:       download.EngineConfig{MaxConnections: eng.MaxConnections, HardCap: eng.HardCap},
		MinChunk:     eng.MinChunkSize,
		MinWorkUnit:  eng.MinWorkUnit,
		IdleTimeout:  mustParseDuration(eng.IdleTimeout, 30*time.Second),
		MaxRetries:   eng.MaxRetries,
		BufferSize:   eng.BufferSize,
		UserAgent:    eng.UserAgent,
		EnableResume: eng.EnableResume,
		StateDir:     eng.StateDirectory,
		DialTimeout:  mustParseDuration(eng.DialTimeout, 15*time.Second),

		MaxBytesPerSecond:  eng.MaxBytesPerSecond,
		NoOverwrite:        eng.NoOverwrite,
		DisablePreallocate: eng.DisablePreallocate,
		Proxy:              eng.Proxy,

		Request: reqOpts,

		SinkFactory: func(ctx context.Context, _ string) (download.Sink, error) {
			return h.files.Sink(ctx, fileName)
		},
		Progress: func(p download.Progress) {
			if h.onProgress != nil {
				h.onProgress(p)
			}
			now := time.Now()
			if now.Sub(lastLog) < 5*time.Second && p.Completed != p.Total {
				return
			}
			lastLog = now
			pct := 0.0
			if p.Total > 0 {
				pct = float64(p.Completed) / float64(p.Total) * 100
			}
			logger.Info("download progress",
				zap.Int64("completed", p.Completed),
				zap.Int64("total", p.Total),
				zap.Float64("percent", pct),
				zap.Int("active", p.Active),
				zap.Int("segments", p.Segments),
				zap.Int64("speed_bps", p.BytesPerS),
			)
		},
	})
	if err != nil {
		logger.With(zap.Error(err)).Error("segmented download failed")
		return nil, fmt.Errorf("download %s: %w", h.url, err)
	}

	logger.Info("download complete",
		zap.Int64("size", res.Result.Size),
		zap.Int("segments", res.Segments),
		zap.Int("peak_active", res.Result.PeakActive),
		zap.Int("retries", res.Result.Retries),
		zap.Duration("elapsed", res.Result.Elapsed),
		zap.Bool("resumed", res.Resumed),
	)

	return map[string]any{
		HTTPMetadataKeyContentType: res.Probe.ContentType,
		MetadataKeyFileName:        fileName,
		MetadataKeyRemoteName:      res.Probe.FileName,
		MetadataKeySize:            res.Result.Size,
		MetadataKeySegments:        res.Segments,
		MetadataKeyConnections:     res.Result.PeakActive,
		MetadataKeyResumed:         res.Resumed,
		MetadataKeyElapsedMS:       res.Result.Elapsed.Milliseconds(),
		MetadataKeySupportsRage:    res.Probe.SupportsRange,
	}, nil
}

func mustParseDuration(raw string, fallback time.Duration) time.Duration {
	d, err := time.ParseDuration(raw)
	if err != nil || d <= 0 {
		return fallback
	}
	return d
}

// downloadVideoPage fetches a YouTube-style video page via yt-dlp, then
// publishes the merged file through the file client (local or S3).
func (h *httpDownloader) downloadVideoPage(
	ctx context.Context,
	fileName string,
	eng configs.Engine,
	logger *zap.Logger,
) (map[string]any, error) {
	var lastLog time.Time
	title := download.LookupPageTitle(ctx, h.url)
	if title != "" && h.onProgress != nil {
		h.onProgress(download.Progress{Name: download.SafeMediaFileName(title, "mp4"), Stage: "正在解析视频", Active: 1})
	}

	res, err := download.RunYtDlp(ctx, download.YtDlpOptions{
		URL:                h.url,
		SavePath:           fileName,
		PreferHeight:       eng.PreferHeight,
		Connections:        eng.MaxConnections,
		MaxRetries:         eng.MaxRetries,
		IdleTimeoutSeconds: int(mustParseDuration(eng.IdleTimeout, 30*time.Second).Seconds()),
		EnableResume:       eng.EnableResume,
		Proxy:              eng.Proxy,
		CookiesFromBrowser: eng.CookiesFromBrowser,
		Referer:            eng.Referer,
		Cookie:             strings.Join(eng.Cookies, "; "),
		MaxBytesPerSecond:  eng.MaxBytesPerSecond,
		InitialTitle:       title,
		Binary:             eng.YtDlpBinary,
		SinkFactory: func(ctx context.Context, name string) (download.Sink, error) {
			return h.files.Sink(ctx, name)
		},
		Progress: func(p download.Progress) {
			if h.onProgress != nil {
				h.onProgress(p)
			}
			now := time.Now()
			if now.Sub(lastLog) < 5*time.Second && p.Completed != p.Total {
				return
			}
			lastLog = now
			pct := 0.0
			if p.Total > 0 {
				pct = float64(p.Completed) / float64(p.Total) * 100
			}
			logger.Info("video-page progress",
				zap.Int64("completed", p.Completed),
				zap.Int64("total", p.Total),
				zap.Float64("percent", pct),
				zap.Int64("speed_bps", p.BytesPerS),
			)
		},
	})
	if err != nil {
		logger.With(zap.Error(err)).Error("video-page download failed")
		return nil, err
	}
	if res.Title != "" {
		title = res.Title
	}

	logger.Info("video-page download complete",
		zap.Int64("bytes", res.Bytes),
		zap.Bool("has_ffmpeg", res.HasFFmpeg),
		zap.Duration("elapsed", res.Elapsed),
		zap.String("title", title),
	)

	meta := map[string]any{
		HTTPMetadataKeyContentType: "video/mp4",
		MetadataKeyFileName:        fileName,
		MetadataKeyKind:            "video-page",
		MetadataKeySize:            res.Bytes,
		MetadataKeyElapsedMS:       res.Elapsed.Milliseconds(),
		MetadataKeyHasFFmpeg:       res.HasFFmpeg,
	}
	if title != "" {
		meta[MetadataKeyRemoteName] = download.SafeMediaFileName(title, "mp4")
	}
	return meta, nil
}

// downloadStream fetches an HLS or DASH presentation into a single local file.
// Segments are fetched concurrently and appended in playlist order, so the
// result is directly playable.
func (h *httpDownloader) downloadStream(
	ctx context.Context,
	fileName string,
	eng configs.Engine,
	reqOpts download.RequestOptions,
	logger *zap.Logger,
) (map[string]any, error) {
	var lastLog time.Time

	res, err := download.RunMedia(ctx, download.MediaOptions{
		URL:           h.url,
		SavePath:      fileName,
		PreferHeight:  eng.PreferHeight,
		Proxy:         eng.Proxy,
		Connections:   eng.MaxConnections,
		BufferSize:    eng.BufferSize,
		IdleTimeout:   mustParseDuration(eng.IdleTimeout, 30*time.Second),
		MaxRetries:    eng.MaxRetries,
		Request:       reqOpts,
		Throttle:      download.NewThrottle(eng.MaxBytesPerSecond),
		DisableResume: !eng.EnableResume,
		StateDir:      eng.StateDirectory,
		Progress: func(p download.Progress) {
			if h.onProgress != nil {
				h.onProgress(p)
			}
			now := time.Now()
			if now.Sub(lastLog) < 5*time.Second && p.Completed != p.Total {
				return
			}
			lastLog = now
			pct := 0.0
			if p.Total > 0 {
				pct = float64(p.Completed) / float64(p.Total) * 100
			}
			logger.Info("stream progress",
				zap.Int64("segments_done", p.Completed),
				zap.Int64("segments_total", p.Total),
				zap.Float64("percent", pct),
				zap.Int("active", p.Active),
				zap.Int64("bytes", p.Bytes),
			)
		},
	})
	if err != nil {
		logger.With(zap.Error(err)).Error("stream download failed")
		return nil, fmt.Errorf("stream download %s: %w", h.url, err)
	}

	logger.Info("stream download complete",
		zap.String("kind", res.Kind),
		zap.Int("segments", res.Segments),
		zap.Int64("bytes", res.Bytes),
		zap.Int("height", res.Height),
		zap.Int("bandwidth", res.Bandwidth),
		zap.Bool("encrypted", res.Encrypted),
		zap.Bool("resumed", res.Resumed),
		zap.Duration("elapsed", res.Elapsed),
	)

	return map[string]any{
		MetadataKeyFileName:    fileName,
		MetadataKeyKind:        res.Kind,
		MetadataKeySize:        res.Bytes,
		MetadataKeySegments:    res.Segments,
		MetadataKeyConnections: res.Concurrency,
		MetadataKeyResumed:     res.Resumed,
		MetadataKeyElapsedMS:   res.Elapsed.Milliseconds(),
		MetadataKeyHeight:      res.Height,
		MetadataKeyBandwidth:   res.Bandwidth,
		MetadataKeyEncrypted:   res.Encrypted,
	}, nil
}
