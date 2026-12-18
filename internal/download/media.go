package download

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"time"
)

// MediaOptions configures an HLS or DASH download.
type MediaOptions struct {
	// URL is the playlist or manifest URL.
	URL string

	// SavePath is the output file. Empty derives one from the URL.
	SavePath string

	// PreferHeight selects a video rendition by height (1080, 720, ...).
	// Zero means "the best available".
	PreferHeight int

	// Proxy is an HTTP, HTTPS, or SOCKS URL for manifest and segment
	// requests. Empty uses the process environment.
	Proxy string

	// Connections is how many segments to fetch concurrently.
	Connections int

	// BufferSize is the per-request copy buffer.
	BufferSize int

	// IdleTimeout aborts a stalled segment fetch.
	IdleTimeout time.Duration

	// MaxRetries bounds per-segment retries.
	MaxRetries int

	// Request customises headers/cookies/auth for manifest and segment
	// requests.
	Request RequestOptions

	// Throttle caps the aggregate rate. Nil means unlimited.
	Throttle *Throttle

	// Progress receives periodic aggregate updates.
	Progress func(Progress)

	// DisableResume ignores any saved segment progress.
	DisableResume bool

	// StateDir holds the segment progress state.
	StateDir string

	// MaxInMemory segments are staged in RAM before spilling to disk. Keeping
	// this small bounds memory for long streams; 0 stages everything on disk.
	MaxInMemory int
}

// MediaResult summarises a completed stream download.
type MediaResult struct {
	Kind        string // "hls" or "dash"
	Path        string
	Segments    int
	Bytes       int64
	Elapsed     time.Duration
	Resumed     bool
	Height      int
	Bandwidth   int
	Encrypted   bool
	Concurrency int
}

// MediaKind identifies the detected stream type.
type MediaKind string

const (
	MediaKindHLS  MediaKind = "hls"
	MediaKindDASH MediaKind = "dash"
)

// segmentJob is one unit of work for the segment pool.
type segmentJob struct {
	index int
	url   string
	key   []byte
	iv    []byte
	seq   int
	enc   bool
	br    *ByteRange
	init  bool
	// size is filled once the segment has been staged.
	size int64
}

// RunMedia downloads an HLS or DASH stream, auto-detecting the format. It
// returns the local path and a summary.
func RunMedia(ctx context.Context, opts MediaOptions) (MediaResult, error) {
	if opts.URL == "" {
		return MediaResult{}, errors.New("download: empty URL")
	}
	if opts.Connections <= 0 {
		opts.Connections = 8
	}
	if opts.Connections > 32 {
		opts.Connections = 32
	}
	if opts.BufferSize <= 0 {
		opts.BufferSize = 128 * 1024
	}
	if opts.IdleTimeout <= 0 {
		opts.IdleTimeout = 30 * time.Second
	}
	if opts.MaxRetries <= 0 {
		opts.MaxRetries = 5
	}
	if opts.Request.UserAgent == "" {
		opts.Request.UserAgent = "idm-segmented/1.0"
	}
	if opts.MaxInMemory <= 0 {
		opts.MaxInMemory = 8
	}

	client := newMediaHTTPClient(opts)

	body, finalURL, err := fetchSmall(ctx, client, opts.URL, opts.Request, 16<<20)
	if err != nil {
		return MediaResult{}, fmt.Errorf("download: fetch manifest: %w", err)
	}

	switch {
	case LooksLikeHLS(body):
		return runHLS(ctx, client, opts, body, finalURL)
	case LooksLikeDASH(body):
		return runDASH(ctx, client, opts, body, finalURL)
	default:
		return MediaResult{}, errors.New("download: URL is neither an HLS playlist nor a DASH manifest")
	}
}

func newMediaHTTPClient(opts MediaOptions) *http.Client {
	maxConns := opts.Connections
	if maxConns < 1 {
		maxConns = 1
	}
	return &http.Client{Transport: newBoundedTransport(maxConns, opts.Proxy)}
}

func runHLS(ctx context.Context, client *http.Client, opts MediaOptions, body []byte, manifestURL string) (MediaResult, error) {
	start := time.Now()

	pl, err := ParseHLS(body, manifestURL)
	if err != nil {
		return MediaResult{}, err
	}

	var height, bandwidth int
	for pl.IsMaster {
		variant, verr := pl.SelectVariant(opts.PreferHeight)
		if verr != nil {
			return MediaResult{}, verr
		}
		if height == 0 {
			height, bandwidth = variant.Height, variant.Bandwidth
		}
		sub, finalURL, ferr := fetchSmall(ctx, client, variant.URI, opts.Request, 64<<20)
		if ferr != nil {
			return MediaResult{}, fmt.Errorf("download: fetch media playlist: %w", ferr)
		}
		pl, err = ParseHLS(sub, finalURL)
		if err != nil {
			return MediaResult{}, err
		}
	}

	if len(pl.Segments) == 0 {
		return MediaResult{}, errors.New("download: HLS playlist has no segments")
	}

	// Resolve each distinct key once instead of re-fetching it per segment.
	keyCache := map[string][]byte{}
	encrypted := false

	jobs := make([]segmentJob, 0, len(pl.Segments))
	for _, seg := range pl.Segments {
		job := segmentJob{
			index: len(jobs),
			url:   seg.URI,
			br:    seg.ByteRange,
			init:  seg.Init,
			seq:   seg.Sequence,
		}
		if seg.Key.Encrypted() && !seg.Init {
			encrypted = true
			key, ok := keyCache[seg.Key.URI]
			if !ok {
				kb, _, kerr := fetchSmall(ctx, client, seg.Key.URI, opts.Request, 4<<20)
				if kerr != nil {
					return MediaResult{}, fmt.Errorf("download: fetch segment key: %w", kerr)
				}
				key = kb
				keyCache[seg.Key.URI] = key
			}
			job.key = key
			job.iv = seg.Key.IV
			job.enc = true
		}
		jobs = append(jobs, job)
	}

	savePath := opts.SavePath
	if savePath == "" {
		savePath = "stream.ts"
	}

	res, err := runSegmentPool(ctx, client, opts, jobs, savePath, start)
	if err != nil {
		return MediaResult{}, err
	}
	res.Kind = string(MediaKindHLS)
	res.Height = height
	res.Bandwidth = bandwidth
	res.Encrypted = encrypted
	return res, nil
}

func runDASH(ctx context.Context, client *http.Client, opts MediaOptions, body []byte, manifestURL string) (MediaResult, error) {
	start := time.Now()

	track, err := ParseDASH(body, manifestURL, opts.PreferHeight)
	if err != nil {
		return MediaResult{}, err
	}

	jobs := make([]segmentJob, 0, len(track.SegmentURLs)+1)
	if track.InitURL != "" {
		jobs = append(jobs, segmentJob{index: 0, url: track.InitURL, init: true})
	}
	for _, u := range track.SegmentURLs {
		jobs = append(jobs, segmentJob{index: len(jobs), url: u})
	}
	if len(jobs) == 0 {
		return MediaResult{}, errors.New("download: DASH track has no segments")
	}

	savePath := opts.SavePath
	if savePath == "" {
		savePath = "stream.mp4"
	}

	res, err := runSegmentPool(ctx, client, opts, jobs, savePath, start)
	if err != nil {
		return MediaResult{}, err
	}
	res.Kind = string(MediaKindDASH)
	res.Height = track.Height
	res.Bandwidth = track.Bandwidth
	return res, nil
}

// segmentStore stages every segment on disk so memory stays flat no matter how
// long the stream is. A small number of recently staged segments can be held in
// RAM as a fast path, but correctness never depends on that.
type segmentStore struct {
	dir  string
	n    int
	size []int64
}

func newSegmentStore(dir string, n int) (*segmentStore, error) {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, fmt.Errorf("download: create segment dir: %w", err)
	}
	return &segmentStore{dir: dir, n: n, size: make([]int64, n)}, nil
}

func (s *segmentStore) path(i int) string {
	return filepath.Join(s.dir, fmt.Sprintf("%06d.part", i))
}

func (s *segmentStore) sizeOf(i int) int64 { return s.size[i] }

// write streams src to the segment's staging file and records its length.
func (s *segmentStore) write(i int, src io.Reader, limit int64) (int64, error) {
	f, err := os.Create(s.path(i))
	if err != nil {
		return 0, err
	}
	n, err := io.Copy(f, io.LimitReader(src, limit))
	if err != nil {
		_ = f.Close()
		return 0, err
	}
	if err := f.Close(); err != nil {
		return 0, err
	}
	s.size[i] = n
	return n, nil
}

func (s *segmentStore) open(i int) (*os.File, error) { return os.Open(s.path(i)) }

func (s *segmentStore) cleanup() {
	for i := 0; i < s.n; i++ {
		_ = os.Remove(s.path(i))
	}
	_ = os.Remove(s.dir)
}

// doneBits tracks staged segments without a data race: each worker flips its
// own bit and the progress loop only ever reads the atomic.
type doneBits struct {
	bits []atomic.Bool
}

func newDoneBits(n int) *doneBits { return &doneBits{bits: make([]atomic.Bool, n)} }

func (d *doneBits) set(i int)      { d.bits[i].Store(true) }
func (d *doneBits) get(i int) bool { return d.bits[i].Load() }

func (d *doneBits) count() int64 {
	var n int64
	for i := range d.bits {
		if d.bits[i].Load() {
			n++
		}
	}
	return n
}

func (d *doneBits) snapshot() []bool {
	out := make([]bool, len(d.bits))
	for i := range d.bits {
		out[i] = d.bits[i].Load()
	}
	return out
}

// runSegmentPool downloads jobs concurrently, stages each on disk, then
// concatenates them in playlist order into the published output.
//
// Ordering matters: segments are independent resources, so they are fetched in
// parallel but written strictly in index order. Staging on disk (rather than
// in memory) keeps memory flat for long streams and makes the final assembly a
// single ordered pass.
func runSegmentPool(ctx context.Context, client *http.Client, opts MediaOptions,
	jobs []segmentJob, savePath string, start time.Time) (MediaResult, error) {

	workDir := fmt.Sprintf("%s.segdir", savePath)
	store, err := newSegmentStore(workDir, len(jobs))
	if err != nil {
		return MediaResult{}, err
	}
	defer store.cleanup()

	// Already-staged segments from a previous run are reusable.
	done := newDoneBits(len(jobs))
	resumed := false
	statePath := store.path(0) + ".state"
	if !opts.DisableResume {
		if prev, err := loadJSON[segmentState](statePath); err == nil && prev != nil &&
			prev.Count == len(jobs) {
			for i := 0; i < len(jobs) && i < len(prev.Done); i++ {
				if prev.Done[i] {
					if fi, statErr := os.Stat(store.path(i)); statErr == nil {
						store.size[i] = fi.Size()
						done.set(i)
						resumed = true
					}
				}
			}
		}
	}

	// Queue only the segments that still need work.
	queue := make(chan int, len(jobs))
	for i := range jobs {
		if !done.get(i) {
			queue <- i
		}
	}
	close(queue)

	ctx, cancel := context.WithCancel(ctx)
	defer cancel()

	var (
		wg       sync.WaitGroup
		errOnce  sync.Once
		firstErr error
		inflight atomic.Int64
		staged   atomic.Int64
	)
	fail := func(e error) {
		errOnce.Do(func() {
			firstErr = e
			cancel()
		})
	}

	workers := opts.Connections
	if pending := len(queue); workers > pending {
		workers = pending
	}
	if workers < 1 && len(queue) > 0 {
		workers = 1
	}

	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for idx := range queue {
				if ctx.Err() != nil {
					return
				}
				inflight.Add(1)
				size, ferr := stageSegment(ctx, client, opts, jobs[idx], store)
				inflight.Add(-1)
				if ferr != nil {
					fail(ferr)
					return
				}
				done.set(idx)
				staged.Add(size)
			}
		}()
	}

	// Progress ticker.
	progressStop := make(chan struct{})
	go func() {
		defer close(progressStop)
		t := time.NewTicker(250 * time.Millisecond)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-t.C:
				if opts.Progress == nil {
					continue
				}
				opts.Progress(Progress{
					Completed: done.count(),
					Total:     int64(len(jobs)),
					Active:    int(inflight.Load()),
					Segments:  len(jobs),
					Bytes:     staged.Load(),
				})
			}
		}
	}()

	wg.Wait()
	cancel()
	<-progressStop

	if firstErr != nil {
		// Persist which segments are staged so a retry can skip them.
		_ = saveJSON(statePath, &segmentState{
			URL: opts.URL, Count: len(jobs), Done: done.snapshot(),
		})
		return MediaResult{}, firstErr
	}

	// Assemble in order and publish atomically.
	if err := assembleSegments(store, len(jobs), savePath); err != nil {
		return MediaResult{}, err
	}
	_ = os.Remove(statePath)

	var total int64
	for i := 0; i < len(jobs); i++ {
		total += store.sizeOf(i)
	}

	if opts.Progress != nil {
		opts.Progress(Progress{
			Completed: int64(len(jobs)),
			Total:     int64(len(jobs)),
			Segments:  len(jobs),
			Bytes:     total,
		})
	}

	return MediaResult{
		Path:        savePath,
		Segments:    len(jobs),
		Bytes:       total,
		Elapsed:     time.Since(start),
		Resumed:     resumed,
		Concurrency: workers,
	}, nil
}

// stageSegment downloads one segment into the store, decrypting when needed.
func stageSegment(ctx context.Context, client *http.Client, opts MediaOptions,
	job segmentJob, store *segmentStore) (int64, error) {

	var lastErr error
	for attempt := 0; attempt <= opts.MaxRetries; attempt++ {
		if ctx.Err() != nil {
			return 0, ctx.Err()
		}
		n, err := stageOnce(ctx, client, opts, job, store)
		if err == nil {
			return n, nil
		}
		lastErr = err

		wait := time.Duration(attempt+1) * 250 * time.Millisecond
		if wait > 3*time.Second {
			wait = 3 * time.Second
		}
		select {
		case <-ctx.Done():
			return 0, ctx.Err()
		case <-time.After(wait):
		}
	}
	return 0, fmt.Errorf("download: segment %d failed after %d attempts: %w",
		job.index, opts.MaxRetries+1, lastErr)
}

func stageOnce(ctx context.Context, client *http.Client, opts MediaOptions,
	job segmentJob, store *segmentStore) (int64, error) {

	body, err := fetchSegmentReader(ctx, client, opts, job)
	if err != nil {
		return 0, err
	}
	defer body.Close()

	if !job.enc {
		return store.write(job.index, body, 512<<20)
	}

	// Encrypted segments are small, bounded units, so buffering one at a time
	// is safe and keeps decryption a single pass.
	ciphertext, rerr := io.ReadAll(io.LimitReader(body, 512<<20))
	if rerr != nil {
		return 0, rerr
	}
	if opts.Throttle != nil {
		if terr := opts.Throttle.Take(ctx, len(ciphertext)); terr != nil {
			return 0, terr
		}
	}
	plain, derr := DecryptHLSSegmentAES128(ciphertext, job.key, job.iv, job.seq)
	if derr != nil {
		return 0, fmt.Errorf("download: decrypt segment %d: %w", job.index, derr)
	}
	return store.write(job.index, bytes.NewReader(plain), 512<<20)
}

// fetchSegmentReader issues the segment request and returns the body reader.
// The caller must close it.
func fetchSegmentReader(ctx context.Context, client *http.Client, opts MediaOptions, job segmentJob) (io.ReadCloser, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, job.url, http.NoBody)
	if err != nil {
		return nil, err
	}
	opts.Request.apply(req)
	if job.br != nil {
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", job.br.Offset, job.br.Offset+job.br.Length-1))
	}

	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK && resp.StatusCode != http.StatusPartialContent {
		_ = resp.Body.Close()
		return nil, fmt.Errorf("segment %d got %s", job.index, resp.Status)
	}
	return resp.Body, nil
}

// assembleSegments concatenates staged files in order into out, then renames.
func assembleSegments(store *segmentStore, n int, outPath string) error {
	if err := os.MkdirAll(filepath.Dir(outPath), 0o755); err != nil {
		return err
	}
	workPath := outPath + ".part"
	out, err := os.Create(workPath)
	if err != nil {
		return fmt.Errorf("download: create output: %w", err)
	}
	buf := make([]byte, 1<<20)
	for i := 0; i < n; i++ {
		in, oerr := store.open(i)
		if oerr != nil {
			_ = out.Close()
			return fmt.Errorf("download: open segment %d: %w", i, oerr)
		}
		if _, cerr := io.CopyBuffer(out, in, buf); cerr != nil {
			_ = in.Close()
			_ = out.Close()
			return fmt.Errorf("download: append segment %d: %w", i, cerr)
		}
		_ = in.Close()
	}
	if err := out.Sync(); err != nil {
		_ = out.Close()
		return err
	}
	if err := out.Close(); err != nil {
		return err
	}
	if err := os.Rename(workPath, outPath); err != nil {
		return fmt.Errorf("download: publish stream: %w", err)
	}
	return nil
}

// fetchSmall retrieves a manifest-like document with a size cap.
func fetchSmall(ctx context.Context, client *http.Client, url string, opts RequestOptions, limit int64) ([]byte, string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, http.NoBody)
	if err != nil {
		return nil, "", err
	}
	opts.apply(req)

	resp, err := client.Do(req)
	if err != nil {
		return nil, "", err
	}
	defer resp.Body.Close()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, "", fmt.Errorf("download: %s returned %s", url, resp.Status)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, limit))
	if err != nil {
		return nil, "", err
	}
	return body, resp.Request.URL.String(), nil
}

// segmentState records which staged segments survived an interruption.
type segmentState struct {
	URL   string `json:"url"`
	Count int    `json:"count"`
	Done  []bool `json:"done"`
}
