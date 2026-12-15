package download

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"net"
	"net/http"
	"path/filepath"
	"syscall"
	"time"
)

// SessionConfig is the top-level configuration for one download.
type SessionConfig struct {
	URL string

	// SavePath is the destination file. When empty, it is derived from the
	// URL or the Content-Disposition header.
	SavePath string

	// StateDir holds resume checkpoints. Empty means "next to SavePath".
	StateDir string

	// EnableResume persists and restores segment state.
	EnableResume bool

	// Engine ceilings.
	Engine EngineConfig

	// MaxConnections overrides Engine.MaxConnections when non-zero.
	MaxConnections int

	// MinChunk is the per-connection work floor. Defaults to 10 KiB, the value
	// recovered from IDM.
	MinChunk int64

	// MinWorkUnit is the smallest piece a split creates.
	MinWorkUnit int64

	// IdleTimeout aborts a stalled connection. Defaults to 30s, matching IDM.
	IdleTimeout time.Duration

	// MaxRetries bounds per-segment retries.
	MaxRetries int

	// BufferSize is the per-connection copy buffer.
	BufferSize int

	// UserAgent is sent on probe and range requests.
	UserAgent string

	// Request customises headers, Referer, cookies, and Basic Auth. It is the
	// hook for CDN Referer checks, signed URLs, and authenticated downloads.
	Request RequestOptions

	// DialTimeout bounds connection establishment.
	DialTimeout time.Duration

	// MaxBytesPerSecond caps the aggregate transfer rate across all
	// connections. Zero means unlimited.
	MaxBytesPerSecond int64

	// NoOverwrite keeps an existing file intact by picking a unique name
	// instead of replacing it. Default behaviour (false) is to replace.
	NoOverwrite bool

	// DisablePreallocate skips reserving the full size up front. Useful for
	// sparse-friendly filesystems or when the final size is unknown.
	DisablePreallocate bool

	// Progress receives periodic aggregate updates.
	Progress func(Progress)

	// SinkFactory overrides where payload bytes land. When nil the engine
	// writes straight to SavePath on the local filesystem. A remote backend
	// (object store) supplies a spooling sink here.
	SinkFactory func(ctx context.Context, savePath string) (Sink, error)
}

// SessionResult is the outcome of a completed download.
type SessionResult struct {
	Path     string
	Probe    Probe
	Result   Result
	Resumed  bool
	Segments int
}

// defaultMinWorkUnit mirrors aria2's typical min-split-size (1 MiB): smaller
// slices waste round-trips without raising throughput on CDN edges.
const defaultMinWorkUnit = 1 << 20

// defaultBufferSize feeds multi-connection Range workers without excess RAM.
const defaultBufferSize = 1 << 20

// singleStreamBufferSize is used for the curl-class single-stream path where
// one connection should saturate a fat pipe.
const singleStreamBufferSize = 2 << 20

// newDownloadTransport builds the HTTP stack for a download.
//
// allowHTTP2 must only be true for single-connection transfers. Multi-connection
// Range downloads keep HTTP/1.1: one H2 socket multiplexing every Range stream
// triggers CDN stream rate-limits (OVH 429 hangs). aria2/IDM stay on HTTP/1.1
// for the same reason — one TCP socket per connection keeps parallelism real.
func newDownloadTransport(maxConns int, dialTimeout time.Duration, allowHTTP2 bool) *http.Transport {
	if maxConns < 1 {
		maxConns = 1
	}
	if dialTimeout <= 0 {
		dialTimeout = 15 * time.Second
	}
	dialer := &net.Dialer{
		Timeout:   dialTimeout,
		KeepAlive: 30 * time.Second,
		Control:   enlargeSocketBuffers,
	}
	tr := &http.Transport{
		Proxy:                 http.ProxyFromEnvironment,
		DialContext:           dialer.DialContext,
		MaxIdleConns:          maxConns * 2,
		MaxIdleConnsPerHost:   maxConns,
		MaxConnsPerHost:       maxConns,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   15 * time.Second,
		ExpectContinueTimeout: time.Second,
		ResponseHeaderTimeout: 60 * time.Second,
		// Payloads must not be transparently decompressed, otherwise byte
		// offsets stop matching the remote resource.
		DisableCompression: true,
		WriteBufferSize:    64 << 10,
		ReadBufferSize:     64 << 10,
	}
	if allowHTTP2 {
		// Let net/http negotiate h2 via ALPN — matches curl's single-stream path.
		tr.ForceAttemptHTTP2 = true
	} else {
		tr.ForceAttemptHTTP2 = false
		// Empty map disables automatic HTTP/2 so ALPN cannot re-enable h2.
		tr.TLSNextProto = map[string]func(string, *tls.Conn) http.RoundTripper{}
	}
	return tr
}

// enlargeSocketBuffers raises SO_RCVBUF/SO_SNDBUF best-effort so a saturated
// link spends less time in recv syscalls. Failures are ignored: some sandboxes
// cap the buffer size.
func enlargeSocketBuffers(network, address string, c syscall.RawConn) error {
	_ = network
	_ = address
	_ = c.Control(func(fd uintptr) {
		_ = syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_RCVBUF, 4<<20)
		_ = syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_SNDBUF, 1<<20)
	})
	return nil
}

// newRangeTransport is the multi-connection (HTTP/1.1) transport.
func newRangeTransport(maxConns int, dialTimeout time.Duration) *http.Transport {
	return newDownloadTransport(maxConns, dialTimeout, false)
}

// newBoundedTransport builds a transport that keeps parallelism honest: without
// MaxConnsPerHost the pool would silently serialise on the shared default
// transport's idle connection limit.
func newBoundedTransport(maxConns int) *http.Transport {
	return newDownloadTransport(maxConns, 15*time.Second, maxConns <= 1)
}

// newHTTPClient builds the per-download client. A dedicated client (rather
// than http.DefaultClient) lets every connection carry its own idle pool entry
// so that MaxConnsPerHost actually bounds parallelism instead of serialising
// on the shared default transport.
func newHTTPClient(cfg SessionConfig, parallelism int, allowHTTP2 bool) *http.Client {
	dial := cfg.DialTimeout
	if dial <= 0 {
		dial = 15 * time.Second
	}
	if parallelism > 1 {
		allowHTTP2 = false
	}
	return &http.Client{
		Transport: newDownloadTransport(parallelism, dial, allowHTTP2),
		Timeout:   0, // managed per-connection via context and idle watchdog
	}
}

// preferSingleStream reports whether one H2/TCP stream should beat multi-conn
// Range fan-out. Default is single-stream (curl-class): multi-conn HTTP/1.1 is
// reserved for HostLimited / media hosts that throttle per connection. A fast
// CDN with high RTT still saturates one stream — fanning out there mostly
// buys TLS handshakes and 429 storms (OVH).
func preferSingleStream(probeMS int64, engine EngineConfig, supportsRange bool) bool {
	_ = probeMS
	if !supportsRange {
		return true
	}
	if engine.HostLimited || engine.IsMedia {
		return false
	}
	return true
}

// RunSession performs a complete segmented download: probe, plan, resume or
// start fresh, execute, then clean up the checkpoint.
func RunSession(ctx context.Context, cfg SessionConfig) (SessionResult, error) {
	if cfg.URL == "" {
		return SessionResult{}, errors.New("download: empty URL")
	}

	engine := cfg.Engine
	def := DefaultEngineConfig()
	if engine.MaxConnections <= 0 {
		engine.MaxConnections = def.MaxConnections
	}
	if engine.HardCap <= 0 {
		engine.HardCap = def.HardCap
	}
	if cfg.MaxConnections > 0 {
		engine.MaxConnections = cfg.MaxConnections
	}
	if engine.MaxConnections > engine.HardCap {
		engine.MaxConnections = engine.HardCap
	}
	if engine.MediaCap <= 0 {
		engine.MediaCap = def.MediaCap
	}
	if engine.HostCap <= 0 {
		engine.HostCap = def.HostCap
	}

	minChunk := cfg.MinChunk
	if minChunk <= 0 {
		minChunk = 10 * 1024
	}
	minUnit := cfg.MinWorkUnit
	if minUnit < minChunk {
		minUnit = defaultMinWorkUnit
	}
	idle := cfg.IdleTimeout
	if idle <= 0 {
		idle = 30 * time.Second
	}
	retries := cfg.MaxRetries
	if retries <= 0 {
		retries = 5
	}
	bufSize := cfg.BufferSize
	if bufSize <= 0 {
		bufSize = defaultBufferSize
	}
	ua := cfg.UserAgent
	if ua == "" {
		ua = "idm-segmented/1.0"
	}

	// Fold the User-Agent into the request options so probe and range
	// requests share exactly the same customisation.
	reqOpts := cfg.Request
	if reqOpts.UserAgent == "" {
		reqOpts.UserAgent = ua
	}
	if err := reqOpts.Validate(); err != nil {
		return SessionResult{}, err
	}

	// Probe over HTTP/1.1: capability negotiation must not depend on H2.
	client := newHTTPClient(cfg, engine.MaxConnections, false)

	// Probe first: size, Range support, and validators. The probe round-trip
	// also seeds the growth policy: a fast handshake authorises a burst ramp.
	probeStart := time.Now()
	probe, err := ProbeURL(ctx, client, cfg.URL, reqOpts)
	if err != nil {
		return SessionResult{}, fmt.Errorf("download: probe failed: %w", err)
	}
	probeMS := time.Since(probeStart).Milliseconds()

	if probe.Size <= 0 {
		return SessionResult{}, errors.New("download: server did not report a content length")
	}

	savePath := cfg.SavePath
	if savePath == "" {
		savePath = filepath.Join(".", probe.FileName)
	}

	// Decide parallelism. Fast handshakes may burst; slow ones ramp up.
	lim := Limits{
		MaxConnections: engine.MaxConnections,
		HardCap:        engine.HardCap,
		MinChunk:       minChunk,
		MediaCap:       engine.MediaCap,
		HostCap:        engine.HostCap,
		IsMedia:        engine.IsMedia,
		HostLimited:    engine.HostLimited,
	}
	plan := PlanConnections(probe.Size, lim).WithClamps(lim)
	initial := plan.Connections

	var table *SegmentTable
	var ckptPath string
	resumedPath := ""

	if cfg.EnableResume {
		stateDir := StateDir(cfg.StateDir, filepath.Dir(savePath))
		ckptPath = CheckpointPath(stateDir, probe.FinalURL)
		cp, cerr := LoadCheckpoint(ckptPath, probe)
		if cerr != nil {
			return SessionResult{}, cerr
		}
		if cp != nil {
			table = RestoreSegmentTable(cp.Size, minChunk, cp.Segments)
			// Resume must target the exact path the checkpoint was taken for,
			// otherwise we would scatter partial bytes across two files.
			if cfg.SavePath == "" && cp.SavePath != "" {
				resumedPath = cp.SavePath
			}
		}
	}

	// Pick the destination. A resumed transfer keeps its original path; a
	// fresh one may take a unique name so an existing file is never clobbered.
	if resumedPath != "" {
		savePath = resumedPath
	} else if cfg.NoOverwrite && cfg.SinkFactory == nil {
		savePath = UniquePath(savePath)
	}

	result := SessionResult{Path: savePath, Probe: probe, Resumed: table != nil}

	var sink Sink
	if cfg.SinkFactory != nil {
		var err error
		sink, err = cfg.SinkFactory(ctx, savePath)
		if err != nil {
			return SessionResult{}, err
		}
	} else {
		fs, ferr := NewFileSinkWithOptions(savePath, FileSinkOptions{
			Preallocate: !cfg.DisablePreallocate,
		})
		if ferr != nil {
			return SessionResult{}, ferr
		}
		sink = fs
	}
	if closer, ok := sink.(interface{ Close() error }); ok {
		defer closer.Close()
	}

	// Single-stream fast path: no Range, fat-pipe CDN, or explicit 1-conn.
	// Skip fat-pipe collapse when resuming a multi-span checkpoint — those
	// spans still need Range fan-out on HTTP/1.1.
	single := !probe.SupportsRange ||
		(table == nil && preferSingleStream(probeMS, engine, probe.SupportsRange))
	if single {
		initial = 1
		engine.MaxConnections = 1
		engine.HardCap = 1
		if bufSize < singleStreamBufferSize {
			bufSize = singleStreamBufferSize
		}
		client = newHTTPClient(cfg, 1, true)
	} else {
		client = newHTTPClient(cfg, engine.MaxConnections, false)
	}

	eng, err := NewEngine(Options{
		URL:         probe.FinalURL,
		Size:        probe.Size,
		Connections: initial,
		Engine:      engine,
		MinChunk:    minChunk,
		MinWorkUnit: minUnit,
		IdleTimeout: idle,
		MaxRetries:  retries,
		BufferSize:  bufSize,
		UserAgent:   ua,
		Request:     reqOpts,
		Throttle:    NewThrottle(cfg.MaxBytesPerSecond),
		ProbeMS:     probeMS,
		Progress:    cfg.Progress,
	}, client, sink)
	if err != nil {
		return SessionResult{}, err
	}
	if table != nil {
		eng.Seed(table)
	}

	res, runErr := eng.Run(ctx, probe.Size)
	if runErr != nil && !errors.Is(runErr, ErrAlreadyComplete) {
		// Persist whatever progress was made so a retry can resume.
		if cfg.EnableResume && eng.Table() != nil {
			_ = SaveCheckpoint(ckptPath, SnapshotCheckpoint(probe, eng.Table(), savePath))
		}
		return result, runErr
	}

	result.Result = res
	result.Segments = res.Segments

	if cfg.EnableResume && ckptPath != "" {
		_ = DropCheckpoint(ckptPath)
	}

	return result, nil
}
