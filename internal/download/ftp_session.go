package download

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"path/filepath"
	"strings"
	"sync/atomic"
	"time"
)

// FTPOptions configures a segmented FTP download.
type FTPOptions struct {
	// URL is an ftp:// URL. Credentials may be embedded (ftp://user:pass@host)
	// or supplied via User/Password.
	URL string

	// User and Password override credentials parsed from the URL.
	User     string
	Password string

	// Port defaults to 21 when zero.
	Port int

	// Sink receives the payload. When nil a local file at SavePath is used.
	Sink Sink

	// SavePath is the local destination when Sink is nil.
	SavePath string

	// MinChunk is the per-connection work floor. Defaults to 10 KiB.
	MinChunk int64

	// MinWorkUnit is the smallest piece a runtime split creates.
	MinWorkUnit int64

	// MaxConnections is the user ceiling for parallel connections.
	MaxConnections int

	// HardCap is the absolute ceiling (IDM uses 32).
	HardCap int

	// IdleTimeout bounds a stalled data connection. Defaults to 30s.
	IdleTimeout time.Duration

	// MaxRetries bounds per-segment retries.
	MaxRetries int

	// BufferSize is the per-connection copy buffer.
	BufferSize int

	// DialTimeout bounds control/data connection establishment.
	DialTimeout time.Duration

	// Progress receives periodic aggregate updates.
	Progress func(Progress)

	// Throttle caps the aggregate transfer rate. Nil means unlimited.
	Throttle *Throttle

	// EnableResume restores a prior segment table.
	EnableResume bool

	// StateDir locates the persisted segment table; CheckpointPathKey is the
	// stable identity of this transfer within it.
	StateDir          string
	CheckpointPathKey string

	// NoOverwrite picks a unique destination instead of replacing a file.
	NoOverwrite bool

	// Proxy is an HTTP, HTTPS, or SOCKS URL for the control and data
	// connections. Empty dials the server directly.
	Proxy string

	// DisablePreallocate skips reserving the full size before the transfer.
	DisablePreallocate bool
}

// FTPResult summarises a completed FTP download.
type FTPResult struct {
	Path        string
	Size        int64
	Segments    int
	PeakActive  int
	Retries     int
	Resumed     bool
	Elapsed     time.Duration
	Connections int
}

// RunFTP downloads an FTP file with the same segmented strategy as HTTP.
//
// FTP has no Range header: parallelism comes from REST, which lets each data
// connection start at an arbitrary offset. One control connection serves
// exactly one data stream, so every worker opens its own control+data pair,
// which is also how IDM's FTP grabber works.
func RunFTP(ctx context.Context, opts FTPOptions) (FTPResult, error) {
	host, user, pass, path, port, err := ParseFTPURL(opts.URL)
	if err != nil {
		return FTPResult{}, err
	}
	if opts.User != "" {
		user = opts.User
	}
	if opts.Password != "" {
		pass = opts.Password
	}
	if opts.Port > 0 {
		port = opts.Port
	}
	addr := net.JoinHostPort(host, fmt.Sprintf("%d", port))

	if opts.MinChunk <= 0 {
		opts.MinChunk = 10 * 1024
	}
	if opts.MinWorkUnit < opts.MinChunk {
		opts.MinWorkUnit = 256 * 1024
	}
	if opts.HardCap <= 0 {
		opts.HardCap = 32
	}
	if opts.IdleTimeout <= 0 {
		opts.IdleTimeout = 30 * time.Second
	}
	if opts.MaxRetries <= 0 {
		opts.MaxRetries = 5
	}
	if opts.BufferSize <= 0 {
		opts.BufferSize = 128 * 1024
	}
	if opts.DialTimeout <= 0 {
		opts.DialTimeout = 15 * time.Second
	}

	// ftps:// means explicit TLS (AUTH TLS) before login. The plain ftp://
	// path stays cleartext.
	explicitTLS := strings.HasPrefix(strings.ToLower(strings.TrimSpace(opts.URL)), "ftps://")

	// Probe the size on a throwaway connection: FTP has no HEAD, so SIZE is
	// the equivalent probe.
	size, err := ftpProbeSize(ctx, addr, user, pass, path, host, opts.DialTimeout, explicitTLS, opts.Proxy)
	if err != nil {
		return FTPResult{}, fmt.Errorf("ftp: probe size: %w", err)
	}
	if size <= 0 {
		return FTPResult{}, errors.New("ftp: server did not report a size")
	}

	// The destination must be settled before the sink is opened, because a
	// resumed transfer has to reopen the exact file its checkpoint was taken
	// for; picking a different name would scatter partial bytes.
	savePath := opts.SavePath
	if savePath == "" {
		savePath = filepath.Base(path)
	}

	// Resume: restore the table when a checkpoint for this exact size exists.
	var (
		table    *SegmentTable
		ckptPath string
		resumed  bool
	)
	if opts.EnableResume {
		dir := StateDir(opts.StateDir, dirOf(savePath))
		ckptPath = CheckpointPath(dir, "ftp:"+opts.CheckpointPathKey+":"+opts.URL)
		if cp, cerr := LoadFTPCheckpoint(ckptPath, size); cerr != nil {
			return FTPResult{}, cerr
		} else if cp != nil {
			if cp.SavePath != "" && opts.SavePath == "" {
				savePath = cp.SavePath
			}
			table = RestoreSegmentTable(size, opts.MinChunk, cp.Segments)
			resumed = true
		}
	}

	if opts.NoOverwrite && opts.Sink == nil && !resumed {
		savePath = UniquePath(savePath)
	}

	sink := opts.Sink
	if sink == nil {
		fs, ferr := NewFileSinkWithOptions(savePath, FileSinkOptions{
			Preallocate: !opts.DisablePreallocate,
		})
		if ferr != nil {
			return FTPResult{}, ferr
		}
		sink = fs
	}
	// The sink is finalised by Engine.Run (which commits on success) and by
	// Abort on failure, so no extra deferred close is registered here.

	lim := Limits{
		MaxConnections: opts.MaxConnections,
		HardCap:        opts.HardCap,
		MinChunk:       opts.MinChunk,
	}
	plan := PlanConnections(size, lim).WithClamps(lim)

	if table == nil {
		table = NewSegmentTable(size, opts.MinChunk, plan.Connections)
	}

	f := &ftpFetcher{
		addr:        addr,
		user:        user,
		pass:        pass,
		path:        path,
		serverName:  host,
		explicitTLS: explicitTLS,
		sink:        sink,
		opts:        opts,
		peak:        &atomic.Int64{},
		live:        &atomic.Int64{},
		throt:       opts.Throttle,
	}

	eng := NewEngineWithFetcher(EngineOptions{
		Connections: plan.Connections,
		MaxConns:    opts.MaxConnections,
		HardCap:     opts.HardCap,
		MinChunk:    opts.MinChunk,
		MinWorkUnit: opts.MinWorkUnit,
		MaxRetries:  opts.MaxRetries,
		IdleTimeout: opts.IdleTimeout,
		Throttle:    opts.Throttle,
		Progress:    opts.Progress,
	}, table, sink, f)

	res, runErr := eng.Run(ctx, size)
	// ErrAlreadyComplete is a success signal: the table reached a fully done
	// state, so there is nothing left to transfer. Treating it as a failure
	// would abort the sink and discard a finished file.
	if runErr != nil && !errors.Is(runErr, ErrAlreadyComplete) {
		if opts.EnableResume && ckptPath != "" {
			_ = SaveFTPCheckpoint(ckptPath, &Checkpoint{
				Version:  checkpointVersion,
				URL:      opts.URL,
				Size:     size,
				SavePath: savePath,
				Segments: eng.Table().Segments(),
			})
		}
		_ = sink.Abort(ctx)
		return FTPResult{}, runErr
	}

	// A resumed transfer can arrive with every span already satisfied, in
	// which case Run returns before committing.
	if errors.Is(runErr, ErrAlreadyComplete) {
		if err := sink.Commit(ctx); err != nil {
			return FTPResult{}, err
		}
	}
	if ckptPath != "" {
		_ = DropCheckpoint(ckptPath)
	}

	return FTPResult{
		Path:        savePath,
		Size:        size,
		Segments:    res.Segments,
		PeakActive:  f.peakCount(),
		Retries:     res.Retries,
		Resumed:     resumed,
		Elapsed:     res.Elapsed,
		Connections: plan.Connections,
	}, nil
}

func ftpProbeSize(ctx context.Context, addr, user, pass, path, serverName string, timeout time.Duration, explicitTLS bool, proxyRaw string) (int64, error) {
	c, err := dialControl(ctx, addr, user, pass, serverName, timeout, explicitTLS, proxyRaw)
	if err != nil {
		return 0, err
	}
	defer c.Close()
	return c.Size(path)
}

func dialControl(ctx context.Context, addr, user, pass, serverName string, timeout time.Duration, explicitTLS bool, proxyRaw string) (*FTPClient, error) {
	return dialFTP(ctx, addr, user, pass, serverName, timeout, explicitTLS, proxyRaw)
}

// ftpFetcher is the FTP transport plugged into the shared segment scheduler.
type ftpFetcher struct {
	addr        string
	user        string
	pass        string
	path        string
	serverName  string
	explicitTLS bool
	sink        Sink
	opts        FTPOptions
	throt       *Throttle

	peak *atomic.Int64
	live *atomic.Int64
}

func (f *ftpFetcher) peakCount() int { return int(f.peak.Load()) }

// fetch streams one segment using REST+RETR. Each attempt opens a fresh
// control+data pair, because an FTP data stream cannot be resumed in place.
func (f *ftpFetcher) fetch(ctx context.Context, slot int, seg *Segment) error {
	start := seg.OffsetAt()
	end := seg.EndAt()
	if start > end {
		seg.MarkDone()
		return nil
	}

	cur := f.live.Add(1)
	for {
		p := f.peak.Load()
		if cur <= p || f.peak.CompareAndSwap(p, cur) {
			break
		}
	}
	defer f.live.Add(-1)

	c, err := dialControl(ctx, f.addr, f.user, f.pass, f.serverName, f.opts.DialTimeout, f.explicitTLS, f.opts.Proxy)
	if err != nil {
		return err
	}
	defer c.Close()

	data, err := c.Retrieve(f.path, start)
	if err != nil {
		return err
	}
	defer data.Close()

	buf := make([]byte, f.opts.BufferSize)
	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}

		// The span's end can shrink when the scheduler splits it, so re-read
		// the live boundary and never write past it.
		curEnd := seg.EndAt()
		off := seg.OffsetAt()
		if off > curEnd {
			return errSegmentReassigned
		}
		want := curEnd - off + 1
		if want <= 0 {
			return errSegmentReassigned
		}
		if want > int64(len(buf)) {
			want = int64(len(buf))
		}

		n, rerr := readWithIdle(data, buf[:want], f.opts.IdleTimeout)
		if n > 0 {
			written, done, reassigned, werr := seg.Commit(f.sink.WriterAt(), buf[:n])
			if werr != nil {
				return fmt.Errorf("ftp: write segment %d: %w", seg.ID, werr)
			}
			if written > 0 && f.throt != nil {
				if terr := f.throt.Take(ctx, written); terr != nil {
					return terr
				}
			}
			if reassigned {
				return errSegmentReassigned
			}
			if done {
				seg.MarkDone()
				return nil
			}
		}
		if rerr != nil {
			if rerr == io.EOF {
				// The server closed before the span was filled. This is
				// retryable: the next attempt RESTarts at the live offset.
				return fmt.Errorf("ftp: segment %d truncated at %d", seg.ID, seg.OffsetAt())
			}
			return rerr
		}
	}
}

// readWithIdle performs one read but aborts if the peer stalls past timeout,
// mirroring the HTTP engine's idle watchdog.
func readWithIdle(r io.Reader, buf []byte, timeout time.Duration) (int, error) {
	type result struct {
		n   int
		err error
	}
	ch := make(chan result, 1)
	go func() {
		n, err := r.Read(buf)
		ch <- result{n, err}
	}()
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	select {
	case v := <-ch:
		return v.n, v.err
	case <-timer.C:
		return 0, fmt.Errorf("ftp: data connection idle for %s", timeout)
	}
}

// LoadFTPCheckpoint restores a checkpoint whose size matches the remote file.
func LoadFTPCheckpoint(path string, size int64) (*Checkpoint, error) {
	cp, err := loadJSON[Checkpoint](path)
	if err != nil || cp == nil {
		return nil, err
	}
	if cp.Size != size {
		return nil, nil
	}
	return cp, nil
}

// SaveFTPCheckpoint persists the segment table.
func SaveFTPCheckpoint(path string, cp *Checkpoint) error {
	return saveJSON(path, cp)
}
