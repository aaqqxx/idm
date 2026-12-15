package download

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

// Options configures a segmented transfer.
type Options struct {
	URL  string
	Size int64 // expected payload size; 0 means unknown until probe

	// Connections is the initial parallelism. Zero means "decide from size".
	Connections int

	// Engine carries the connection-planning ceilings.
	Engine EngineConfig

	// MinChunk is the per-connection work floor.
	MinChunk int64

	// MinWorkUnit is the smallest slice a split may create.
	MinWorkUnit int64

	// IdleTimeout aborts a connection stalled longer than this.
	IdleTimeout time.Duration

	// MaxRetries bounds per-segment retries.
	MaxRetries int

	// BufferSize is the per-connection copy buffer.
	BufferSize int

	// UserAgent for range requests.
	UserAgent string

	// Request customises headers, Referer, cookies, and Basic Auth on every
	// range request.
	Request RequestOptions

	// Throttle caps the aggregate transfer rate. Nil means unlimited.
	Throttle *Throttle

	// ProbeMS is the measured handshake round-trip in milliseconds. A fast
	// probe authorises a multiplicative burst when widening the pool; a slow
	// one ramps additively. Zero is treated as "fast".
	ProbeMS int64

	// Progress, when set, receives per-segment completion callbacks.
	Progress func(Progress)

	// ResumeFrom, when non-nil, seeds the segment table.
	ResumeFrom *SegmentTable
}

// Progress reports aggregate state to callers (UI, logs, metrics).
type Progress struct {
	Completed int64
	Total     int64
	Active    int
	Segments  int
	BytesPerS int64

	// Bytes is the number of payload bytes already committed to disk. For
	// segmented transfers it mirrors Completed; for stream downloads it is
	// the real unit of progress.
	Bytes int64
}

// Result summarises a completed transfer.
type Result struct {
	Size       int64
	Segments   int
	Elapsed    time.Duration
	PeakActive int
	Retries    int
}

// ErrAlreadyComplete signals the table had nothing left to do.
var ErrAlreadyComplete = errors.New("download: transfer already complete")

// ErrRetriesExhausted means every outstanding span burned its retry budget.
// The transfer is abandoned rather than requeued forever, because a
// consistently failing peer (a dead host, a stalled FTP data connection) will
// never make progress.
var ErrRetriesExhausted = errors.New("download: retries exhausted, transfer abandoned")

// errSegmentReassigned means the scheduler split the span out from under the
// connection. It is a normal control-flow signal, not a failure.
var errSegmentReassigned = errors.New("download: segment reassigned")

// httpStatusError is a retryable HTTP failure. 429/503 carry Retry-After so
// workers can back off instead of hot-looping the CDN rate limiter.
type httpStatusError struct {
	Code       int
	Status     string
	RetryAfter time.Duration
}

func (e *httpStatusError) Error() string {
	return fmt.Sprintf("download: HTTP %s", e.Status)
}

// parseRetryAfter reads a Retry-After header in delta-seconds form. HTTP-date
// values are ignored; a bad or missing header yields zero. Cap at 30s so a
// hostile header cannot hang the transfer.
func parseRetryAfter(h http.Header) time.Duration {
	raw := h.Get("Retry-After")
	if raw == "" {
		return 0
	}
	secs, err := strconv.Atoi(raw)
	if err != nil || secs < 0 {
		return 0
	}
	d := time.Duration(secs) * time.Second
	if d > 30*time.Second {
		return 30 * time.Second
	}
	return d
}

// retryBackoff picks how long a worker should wait before reclaiming work.
func retryBackoff(err error) time.Duration {
	var he *httpStatusError
	if errors.As(err, &he) {
		base := 250 * time.Millisecond
		if he.Code == http.StatusTooManyRequests || he.Code == http.StatusServiceUnavailable {
			base = time.Second
		}
		if he.RetryAfter > base {
			return he.RetryAfter
		}
		return base
	}
	return 0
}

// Engine executes one segmented HTTP transfer. It owns the segment table, the
// worker pool, and the adaptive growth loop �?the same three pieces IDM splits
// across Session, ChunksList, and the optional-connection controller.
type Engine struct {
	opts   Options
	client *http.Client
	table  *SegmentTable
	sink   Sink

	written atomic.Int64

	mu         sync.Mutex
	active     int
	peakActive int
	retries    int

	// fetcher performs the protocol-specific transfer. It is nil for the
	// built-in HTTP transport and set when another protocol reuses the
	// scheduler.
	fetcher fetcher

	// exhausted marks that every unfinished span ran out of retry budget, so
	// the transfer can never complete and must fail instead of spinning.
	exhausted atomic.Bool

	stopCh  chan struct{}
	stopOne sync.Once
}

// NewEngine wires an engine over an existing sink.
func NewEngine(opts Options, client *http.Client, sink Sink) (*Engine, error) {
	if opts.URL == "" {
		return nil, errors.New("download: empty URL")
	}
	if client == nil {
		client = http.DefaultClient
	}
	if opts.MinChunk <= 0 {
		opts.MinChunk = 10 * 1024
	}
	if opts.MinWorkUnit < opts.MinChunk {
		opts.MinWorkUnit = defaultMinWorkUnit
	}
	if opts.BufferSize <= 0 {
		opts.BufferSize = defaultBufferSize
	}
	if opts.IdleTimeout <= 0 {
		opts.IdleTimeout = 30 * time.Second
	}
	if opts.MaxRetries <= 0 {
		opts.MaxRetries = 5
	}
	return &Engine{
		opts:   opts,
		client: client,
		sink:   sink,
		stopCh: make(chan struct{}),
	}, nil
}

// Table exposes the segment table for checkpointing.
func (e *Engine) Table() *SegmentTable { return e.table }

// Seed installs a resumed table.
func (e *Engine) Seed(t *SegmentTable) { e.table = t }

// Run drives the transfer to completion or context cancellation.
func (e *Engine) Run(ctx context.Context, size int64) (Result, error) {
	start := time.Now()

	if e.table == nil {
		initial := e.opts.Connections
		if initial <= 0 {
			initial = PlanConnections(size, e.limits()).WithClamps(e.limits()).Connections
		}
		e.table = NewSegmentTable(size, e.opts.MinChunk, initial)
	}
	if e.table.IsComplete() {
		return Result{Size: size, Segments: 1, Elapsed: time.Since(start)}, ErrAlreadyComplete
	}
	if err := e.sink.Truncate(size); err != nil {
		return Result{}, err
	}

	desired := desiredConns(e.remaining(), e.limits())

	var wg sync.WaitGroup
	// spawnTo widens the pool toward want. A fast handshake bursts (up to x5),
	// a slow one ramps one slot at a time so a congested server is not
	// hammered during ramp-up. Workers never exit while work remains.
	burst := burstAllowed(e.opts.ProbeMS)
	live := 0
	spawnTo := func(want int) {
		for live < want {
			step := GrowthStep(live, want, burst)
			if step <= 0 {
				step = 1
			}
			for i := 0; i < step && live < want; i++ {
				e.spawn(ctx, &wg, live+1)
				live++
			}
		}
	}
	spawnTo(desired)

	ticker := time.NewTicker(250 * time.Millisecond)
	defer ticker.Stop()

	var tp Throughput
	for {
		select {
		case <-ctx.Done():
			e.stop()
			wg.Wait()
			return Result{}, ctx.Err()
		case <-e.stopCh:
			wg.Wait()
			if e.exhausted.Load() {
				return Result{}, ErrRetriesExhausted
			}
			return e.finish(start, size, live)
		case <-ticker.C:
			// Workers record bytes on e.written. Fold that delta into the
			// rate sampler on this goroutine before measuring the tick.
			if delta := e.written.Load() - tp.bits; delta > 0 {
				tp.Add(delta)
			}
			tp.Tick(time.Now())
			if e.opts.Progress != nil {
				e.opts.Progress(Progress{
					Completed: e.table.CompletedBytes(),
					Total:     size,
					Active:    e.activeCount(),
					Segments:  len(e.table.Segments()),
					BytesPerS: int64(tp.BytesPerSec()),
				})
			}
			if e.table.IsComplete() {
				e.stop()
				wg.Wait()
				return e.finish(start, size, live)
			}
			// Decide how wide the transfer should be now, widen the span map so
			// there is a claimable piece per worker, then grow the pool.
			want := desiredConns(e.remaining(), e.limits())
			e.table.EnsureSpans(want, e.opts.MinWorkUnit)
			spawnTo(want)
		}
	}
}

func (e *Engine) finish(start time.Time, size int64, spawned int) (Result, error) {
	// Emit a final progress sample. A fast transfer can finish inside one
	// ticker interval, and a caller that only ever sees periodic samples would
	// never observe completion.
	if e.opts.Progress != nil {
		e.opts.Progress(Progress{
			Completed: size,
			Total:     size,
			Active:    0,
			Segments:  len(e.table.Segments()),
			Bytes:     size,
		})
	}

	if err := e.sink.Commit(context.Background()); err != nil {
		return Result{}, err
	}
	return Result{
		Size:       size,
		Segments:   len(e.table.Segments()),
		Elapsed:    time.Since(start),
		PeakActive: e.peakActive,
		Retries:    e.retries,
	}, nil
}

func (e *Engine) limits() Limits {
	return Limits{
		MaxConnections: e.opts.Engine.MaxConnections,
		HardCap:        e.opts.Engine.HardCap,
		MinChunk:       e.opts.MinChunk,
		MediaCap:       e.opts.Engine.MediaCap,
		HostCap:        e.opts.Engine.HostCap,
		IsMedia:        e.opts.Engine.IsMedia,
		HostLimited:    e.opts.Engine.HostLimited,
	}
}

func (e *Engine) remaining() int64 {
	return e.table.Size() - e.table.CompletedBytes()
}

// fetcher performs the protocol-specific byte transfer for one segment. The
// scheduler (claiming, splitting, retry budgeting, tail stealing) is shared by
// every protocol; only the wire format differs, so it is isolated behind this
// interface. Returning errSegmentReassigned tells the scheduler the span was
// handed off and must not be retried.
type fetcher interface {
	// fetch streams the outstanding part of seg into the sink at absolute
	// offsets, advancing seg as bytes land.
	fetch(ctx context.Context, slot int, seg *Segment) error
}

// EngineOptions is the subset of Options the scheduler needs when the
// transport is supplied externally (e.g. FTP reuses this scheduler).
type EngineOptions struct {
	// Connections is the starting pool width. Zero means "derive from size".
	Connections int
	MinChunk    int64
	MinWorkUnit int64
	MaxRetries  int
	IdleTimeout time.Duration
	Throttle    *Throttle
	Progress    func(Progress)
	HardCap     int
	MaxConns    int
}

// NewEngineWithFetcher wires an Engine over an existing table and a custom
// transport, letting non-HTTP protocols reuse the segment scheduler.
func NewEngineWithFetcher(lim EngineOptions, table *SegmentTable, sink Sink, f fetcher) *Engine {
	if lim.MinChunk <= 0 {
		lim.MinChunk = 10 * 1024
	}
	if lim.MinWorkUnit < lim.MinChunk {
		lim.MinWorkUnit = defaultMinWorkUnit
	}
	if lim.MaxRetries <= 0 {
		lim.MaxRetries = 5
	}
	if lim.IdleTimeout <= 0 {
		lim.IdleTimeout = 30 * time.Second
	}
	return &Engine{
		opts: Options{
			Connections: lim.Connections,
			MinChunk:    lim.MinChunk,
			MinWorkUnit: lim.MinWorkUnit,
			MaxRetries:  lim.MaxRetries,
			IdleTimeout: lim.IdleTimeout,
			Throttle:    lim.Throttle,
			Progress:    lim.Progress,
			Engine: EngineConfig{
				MaxConnections: lim.MaxConns,
				HardCap:        lim.HardCap,
			},
		},
		table:   table,
		sink:    sink,
		fetcher: f,
		stopCh:  make(chan struct{}),
	}
}

func (e *Engine) activeCount() int {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.active
}

func (e *Engine) noteActive(delta int) {
	e.mu.Lock()
	e.active += delta
	if e.active > e.peakActive {
		e.peakActive = e.active
	}
	e.mu.Unlock()
}

func (e *Engine) noteRetry() {
	e.mu.Lock()
	e.retries++
	e.mu.Unlock()
}

func (e *Engine) stop() {
	e.stopOne.Do(func() { close(e.stopCh) })
}

func (e *Engine) stopped() bool {
	select {
	case <-e.stopCh:
		return true
	default:
		return false
	}
}

// spawn starts one worker bound to slot.
func (e *Engine) spawn(ctx context.Context, wg *sync.WaitGroup, slot int) {
	wg.Add(1)
	go func() {
		defer wg.Done()
		e.worker(ctx, slot)
	}()
}

// worker is the per-connection loop. It claims work, fetches it, and on
// completion tries to steal a neighbour's tail before going idle. That last
// step is what keeps a straggler from dominating wall-clock time.
//
// A worker only returns when the transfer is complete, cancelled, or stopped.
// If it temporarily finds nothing claimable (every span is owned and none is
// small enough to steal), it waits briefly instead of exiting, so a span that
// a slower peer releases later still gets picked up.
func (e *Engine) worker(ctx context.Context, slot int) {
	for {
		if ctx.Err() != nil || e.stopped() {
			return
		}

		seg, err := e.table.Claim(slot)
		if err != nil {
			// Nothing unowned. Try to take over a slow neighbour's small tail.
			if tail, terr := e.table.StealTail(slot, e.opts.MinWorkUnit); terr == nil {
				seg = tail
			} else {
				if e.table.IsComplete() {
					e.stop()
					return
				}
				// Everything is owned by peers right now. Wait a beat rather
				// than exiting, otherwise the remaining span would be orphaned
				// the moment its owner finishes and no worker takes over.
				select {
				case <-ctx.Done():
					return
				case <-e.stopCh:
					return
				case <-time.After(25 * time.Millisecond):
				}
				continue
			}
		}

		if err := e.fetchSegment(ctx, slot, seg); err != nil {
			if err == errSegmentReassigned {
				// The span was split and the tail belongs to another worker.
				// Nothing to retry; go find fresh work.
				continue
			}
			if ctx.Err() != nil || e.stopped() {
				return
			}
			e.noteRetry()
			e.table.Release(seg.ID)
			budgetOK := e.table.BumpRetry(seg.ID, e.opts.MaxRetries)
			delay := retryBackoff(err)
			if !budgetOK && delay < time.Second {
				// Exhausted budget: always pause so we never hot-loop.
				delay = time.Second
			}
			if delay > 0 {
				select {
				case <-ctx.Done():
					return
				case <-e.stopCh:
					return
				case <-time.After(delay):
				}
			}
			if !budgetOK {
				e.table.Requeue(seg.ID)

				// If every outstanding span has exhausted its budget, no
				// amount of requeueing will finish the transfer. Stop rather
				// than spin forever.
				if e.table.AllRetriesExhausted(e.opts.MaxRetries) {
					e.exhausted.Store(true)
					e.stop()
					return
				}
			}
			continue
		}

		if e.table.IsComplete() {
			e.stop()
			return
		}
	}
}

// fetchSegment dispatches to the configured transport.
func (e *Engine) fetchSegment(ctx context.Context, slot int, seg *Segment) error {
	if e.fetcher != nil {
		return e.fetcher.fetch(ctx, slot, seg)
	}
	return e.fetchHTTPSegment(ctx, slot, seg)
}

// fetchHTTPSegment issues a Range request for the outstanding part of seg and
// streams bytes into the sink at their absolute offset. It aborts when no
// bytes arrive within IdleTimeout, matching IDM's 30-second stall watchdog.
func (e *Engine) fetchHTTPSegment(ctx context.Context, slot int, seg *Segment) error {
	start := seg.OffsetAt()
	end := seg.EndAt()
	if start > end {
		seg.MarkDone()
		return nil
	}

	segCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	lastByte := time.Now()
	var stalled atomic.Bool
	var watchdogMu sync.Mutex
	var watchdog *time.Timer
	var armWatchdog func()
	armWatchdog = func() {
		watchdogMu.Lock()
		defer watchdogMu.Unlock()
		if watchdog != nil {
			watchdog.Stop()
		}
		watchdog = time.AfterFunc(e.opts.IdleTimeout, func() {
			if time.Since(lastByte) >= e.opts.IdleTimeout {
				stalled.Store(true)
				cancel()
				return
			}
			// Bytes arrived after this timer was scheduled; re-arm so a
			// healthy slow stream is not abandoned by a one-shot fire.
			armWatchdog()
		})
	}
	armWatchdog()
	defer func() {
		watchdogMu.Lock()
		if watchdog != nil {
			watchdog.Stop()
		}
		watchdogMu.Unlock()
	}()

	req, err := http.NewRequestWithContext(segCtx, http.MethodGet, e.opts.URL, http.NoBody)
	if err != nil {
		return err
	}
	// Apply custom headers/auth, then set the Range the engine owns. Order
	// matters: apply() never sets Range, so the engine's boundary always wins.
	ua := e.opts.Request.UserAgent
	if ua == "" {
		ua = e.opts.UserAgent
	}
	reqOpts := e.opts.Request
	reqOpts.UserAgent = ua
	reqOpts.apply(req)
	// Full-file single span: omit Range so CDNs take the curl-class path
	// (HTTP/2, no 206 tax). Partial spans always send Range.
	fullFile := start == 0 && e.opts.Size > 0 && end == e.opts.Size-1
	if !fullFile {
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", start, end))
	}

	e.noteActive(1)
	defer e.noteActive(-1)

	resp, err := e.client.Do(req)
	if err != nil {
		if stalled.Load() {
			return fmt.Errorf("download: segment %d stalled at %d", seg.ID, seg.OffsetAt())
		}
		return err
	}
	defer resp.Body.Close()

	switch resp.StatusCode {
	case http.StatusPartialContent:
		// Expected for a Range request.
	case http.StatusOK:
		// Plain GET of the whole object, or a server that ignored Range.
		// Mid-file 200 would overwrite earlier spans with bytes from offset 0.
		if !fullFile && (start != 0 || (e.opts.Size > 0 && end != e.opts.Size-1)) {
			return fmt.Errorf("download: segment %d range ignored (HTTP 200 for bytes=%d-%d)", seg.ID, start, end)
		}
	case http.StatusTooManyRequests, http.StatusServiceUnavailable:
		return &httpStatusError{
			Code:       resp.StatusCode,
			Status:     resp.Status,
			RetryAfter: parseRetryAfter(resp.Header),
		}
	default:
		if resp.StatusCode >= 400 {
			return &httpStatusError{Code: resp.StatusCode, Status: resp.Status}
		}
		return fmt.Errorf("download: segment %d got %s", seg.ID, resp.Status)
	}

	buf := make([]byte, e.opts.BufferSize)
	for {
		if segCtx.Err() != nil {
			if stalled.Load() {
				return fmt.Errorf("download: segment %d stalled", seg.ID)
			}
			return segCtx.Err()
		}

		// The span's end may shrink underneath us when the scheduler splits it
		// for an idle connection. Re-read the live end every iteration and
		// never read past it, so a shrinking span stops exactly at its new
		// boundary instead of overwriting the split-off tail.
		curEnd := seg.EndAt()
		off := seg.OffsetAt()
		if off > curEnd {
			// Our whole remainder was reassigned. Hand the span back without
			// marking it done: the new owner will finish it.
			return errSegmentReassigned
		}
		// Clamp the read to the current boundary so we never write past it.
		maxRead := curEnd - off + 1
		if maxRead <= 0 {
			return errSegmentReassigned
		}
		readBuf := buf
		if int64(len(readBuf)) > maxRead {
			readBuf = buf[:maxRead]
		}

		n, rerr := resp.Body.Read(readBuf)
		if n > 0 {
			lastByte = time.Now()
			armWatchdog()

			if _, werr := e.sink.WriterAt().WriteAt(readBuf[:n], off); werr != nil {
				return fmt.Errorf("download: write segment %d: %w", seg.ID, werr)
			}
			e.written.Add(int64(n))
			// Throttle after the write: the bucket then reflects bytes that
			// actually landed, and a stalled server never burns tokens.
			if takeErr := e.opts.Throttle.Take(segCtx, n); takeErr != nil {
				return takeErr
			}
			if seg.Advance(int64(n)) {
				seg.MarkDone()
				return nil
			}
			// If the boundary moved while we were reading, stop cleanly here.
			if seg.OffsetAt() >= seg.EndAt()+1 {
				seg.MarkDone()
				return nil
			}
		}
		if rerr != nil {
			if rerr == io.EOF {
				// EOF before the requested span ended: treat as a short read
				// and let the retry path re-request the remainder.
				if seg.OffsetAt() <= seg.EndAt() {
					return fmt.Errorf("download: segment %d short read at %d/%d", seg.ID, seg.OffsetAt(), seg.EndAt())
				}
				seg.MarkDone()
				return nil
			}
			if stalled.Load() {
				return fmt.Errorf("download: segment %d stalled", seg.ID)
			}
			return rerr
		}
	}
}
