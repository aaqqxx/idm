package download

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const sampleMaster = `#EXTM3U
#EXT-X-VERSION:3
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2"
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"
high/index.m3u8
`

func sampleMedia(prefix string, n int) string {
	var b strings.Builder
	b.WriteString("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:0\n")
	for i := 0; i < n; i++ {
		fmt.Fprintf(&b, "#EXTINF:4.0,\n%s/seg%d.ts\n", prefix, i)
	}
	b.WriteString("#EXT-X-ENDLIST\n")
	return b.String()
}

func TestParseHLSMasterAndMedia(t *testing.T) {
	master, err := ParseHLS([]byte(sampleMaster), "https://cdn.example.com/a/b/master.m3u8")
	if err != nil {
		t.Fatal(err)
	}
	if !master.IsMaster || len(master.Variants) != 2 {
		t.Fatalf("master: isMaster=%v variants=%d", master.IsMaster, len(master.Variants))
	}
	if master.Variants[0].Height != 360 || master.Variants[1].Height != 720 {
		t.Fatalf("heights = %d,%d", master.Variants[0].Height, master.Variants[1].Height)
	}
	// Relative URIs must resolve against the manifest location.
	if want := "https://cdn.example.com/a/b/low/index.m3u8"; master.Variants[0].URI != want {
		t.Fatalf("variant URI = %q, want %q", master.Variants[0].URI, want)
	}

	// Height preference picks the largest that fits.
	v, err := master.SelectVariant(480)
	if err != nil {
		t.Fatal(err)
	}
	if v.Height != 360 {
		t.Fatalf("SelectVariant(480) = %d, want 360", v.Height)
	}
	v, err = master.SelectVariant(0)
	if err != nil {
		t.Fatal(err)
	}
	if v.Bandwidth != 2400000 {
		t.Fatalf("SelectVariant(0) bandwidth = %d, want 2400000", v.Bandwidth)
	}

	media, err := ParseHLS([]byte(sampleMedia("v", 4)), "https://cdn.example.com/x/index.m3u8")
	if err != nil {
		t.Fatal(err)
	}
	if media.IsMaster || len(media.Segments) != 4 {
		t.Fatalf("media: isMaster=%v segments=%d", media.IsMaster, len(media.Segments))
	}
	if !media.EndList {
		t.Fatal("expected ENDLIST")
	}
	if media.Segments[0].Duration != 4.0 {
		t.Fatalf("duration = %v", media.Segments[0].Duration)
	}
	if !strings.HasPrefix(media.Segments[0].URI, "https://cdn.example.com/") {
		t.Fatalf("segment URI not resolved: %q", media.Segments[0].URI)
	}
}

func TestParseHLSByteRangeAndMap(t *testing.T) {
	doc := `#EXTM3U
#EXT-X-VERSION:7
#EXT-X-MAP:URI="init.mp4"
#EXTINF:4.0,
#EXT-X-BYTERANGE:1000@0
media.mp4
#EXTINF:4.0,
#EXT-X-BYTERANGE:500
media.mp4
#EXT-X-ENDLIST
`
	pl, err := ParseHLS([]byte(doc), "https://e.com/v/index.m3u8")
	if err != nil {
		t.Fatal(err)
	}
	if len(pl.Segments) != 3 {
		t.Fatalf("segments = %d, want 3 (init + 2)", len(pl.Segments))
	}
	if !pl.Segments[0].Init {
		t.Fatal("first entry should be the EXT-X-MAP init segment")
	}
	if br := pl.Segments[1].ByteRange; br == nil || br.Length != 1000 || br.Offset != 0 {
		t.Fatalf("first byterange = %+v", pl.Segments[1].ByteRange)
	}
	if br := pl.Segments[2].ByteRange; br == nil || br.Length != 500 || br.Offset != 0 {
		// A byterange without @offset is relative to the previous segment's end;
		// the parser records the literal length and leaves offset resolution to
		// the sequential consumer.
		t.Fatalf("second byterange = %+v", pl.Segments[2].ByteRange)
	}
}

func TestParseHLSAttributeList(t *testing.T) {
	attrs := parseAttributeList(`BANDWIDTH=1280000,CODECS="avc1.42e00a,mp4a.40.2",RESOLUTION=1280x720,AUDIO="aud"`)
	if attrs["BANDWIDTH"] != "1280000" {
		t.Fatalf("BANDWIDTH = %q", attrs["BANDWIDTH"])
	}
	// The comma inside the quoted CODECS value must not split the list.
	if attrs["CODECS"] != "avc1.42e00a,mp4a.40.2" {
		t.Fatalf("CODECS = %q", attrs["CODECS"])
	}
	if attrs["RESOLUTION"] != "1280x720" {
		t.Fatalf("RESOLUTION = %q", attrs["RESOLUTION"])
	}
	if attrs["AUDIO"] != "aud" {
		t.Fatalf("AUDIO = %q", attrs["AUDIO"])
	}
}

func TestLooksLike(t *testing.T) {
	if !LooksLikeHLS([]byte("#EXTM3U\n#EXTINF:1,\na.ts")) {
		t.Fatal("should detect HLS")
	}
	if LooksLikeHLS([]byte("<html>error</html>")) {
		t.Fatal("HTML must not look like HLS")
	}
	if !LooksLikeDASH([]byte(`<?xml version="1.0"?><MPD></MPD>`)) {
		t.Fatal("should detect DASH")
	}
	if LooksLikeDASH([]byte("#EXTM3U")) {
		t.Fatal("HLS must not look like DASH")
	}
}

// hlsTestServer serves a master playlist, two media playlists, and segments.
// It counts segment requests so tests can assert real concurrency.
func hlsTestServer(t *testing.T, segsPerVariant int, segSize int) (*httptest.Server, *atomic.Int64) {
	t.Helper()
	var hits atomic.Int64

	mux := http.NewServeMux()
	mux.HandleFunc("/master.m3u8", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/vnd.apple.mpegurl")
		_, _ = w.Write([]byte(sampleMaster))
	})
	for _, prefix := range []string{"low", "high"} {
		p := prefix
		mux.HandleFunc("/"+p+"/index.m3u8", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/vnd.apple.mpegurl")
			_, _ = w.Write([]byte(sampleMedia(p, segsPerVariant)))
		})
		mux.HandleFunc("/"+p+"/", func(w http.ResponseWriter, r *http.Request) {
			name := filepath.Base(r.URL.Path)
			idxStr := strings.TrimSuffix(strings.TrimPrefix(name, "seg"), ".ts")
			idx, _ := strconv.Atoi(idxStr)
			hits.Add(1)
			body := bytes.Repeat([]byte{byte('a' + idx%26)}, segSize)
			w.Header().Set("Content-Type", "video/mp2t")
			w.Header().Set("Content-Length", strconv.Itoa(len(body)))
			_, _ = w.Write(body)
		})
	}
	return httptest.NewServer(mux), &hits
}

func TestRunMediaHLS(t *testing.T) {
	const (
		nSegs   = 6
		segSize = 32 * 1024
	)
	srv, hits := hlsTestServer(t, nSegs, segSize)
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "out.ts")

	res, err := RunMedia(context.Background(), MediaOptions{
		URL:         srv.URL + "/master.m3u8",
		SavePath:    savePath,
		Connections: 4,
		StateDir:    filepath.Join(dir, "st"),
	})
	if err != nil {
		t.Fatalf("RunMedia: %v", err)
	}
	if res.Kind != "hls" {
		t.Fatalf("kind = %q", res.Kind)
	}
	if res.Height != 720 {
		t.Fatalf("expected the best variant (720p), got height %d", res.Height)
	}
	if res.Segments != nSegs {
		t.Fatalf("segments = %d, want %d", res.Segments, nSegs)
	}

	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != nSegs*segSize {
		t.Fatalf("output size = %d, want %d", len(got), nSegs*segSize)
	}
	// Segments must appear in playlist order, byte-for-byte.
	for i := 0; i < nSegs; i++ {
		chunk := got[i*segSize : (i+1)*segSize]
		want := byte('a' + i%26)
		for j, b := range chunk {
			if b != want {
				t.Fatalf("segment %d byte %d = %q, want %q", i, j, b, want)
			}
		}
	}
	if n := hits.Load(); n < int64(nSegs) {
		t.Fatalf("segment requests = %d, want >= %d", n, nSegs)
	}
	if res.Concurrency < 2 {
		t.Fatalf("concurrency = %d, want >= 2", res.Concurrency)
	}
}

func TestRunMediaHLSHeightPreference(t *testing.T) {
	srv, _ := hlsTestServer(t, 3, 1024)
	defer srv.Close()

	dir := t.TempDir()
	res, err := RunMedia(context.Background(), MediaOptions{
		URL:          srv.URL + "/master.m3u8",
		SavePath:     filepath.Join(dir, "low.ts"),
		Connections:  2,
		PreferHeight: 480,
		StateDir:     filepath.Join(dir, "st"),
	})
	if err != nil {
		t.Fatalf("RunMedia: %v", err)
	}
	if res.Height != 360 {
		t.Fatalf("height preference 480 should pick 360, got %d", res.Height)
	}
}

// An encrypted playlist must decrypt to the original bytes.
func TestRunMediaHLSAES128(t *testing.T) {
	const (
		nSegs   = 4
		segSize = 16 * 1024 // multiple of the AES block size
	)
	key := []byte("0123456789abcdef")

	encrypt := func(plain []byte, seq int) []byte {
		block, err := aes.NewCipher(key)
		if err != nil {
			t.Fatal(err)
		}
		iv := make([]byte, 16)
		iv[15] = byte(seq)
		pad := 16 - len(plain)%16
		buf := append(append([]byte{}, plain...), bytes.Repeat([]byte{byte(pad)}, pad)...)
		out := make([]byte, len(buf))
		cipher.NewCBCEncrypter(block, iv).CryptBlocks(out, buf)
		return out
	}

	var hits atomic.Int64
	mux := http.NewServeMux()
	mux.HandleFunc("/enc/index.m3u8", func(w http.ResponseWriter, r *http.Request) {
		var b strings.Builder
		b.WriteString("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:0\n")
		b.WriteString(`#EXT-X-KEY:METHOD=AES-128,URI="/enc/key.bin"` + "\n")
		for i := 0; i < nSegs; i++ {
			fmt.Fprintf(&b, "#EXTINF:4.0,\nseg%d.ts\n", i)
		}
		b.WriteString("#EXT-X-ENDLIST\n")
		_, _ = w.Write([]byte(b.String()))
	})
	mux.HandleFunc("/enc/key.bin", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(key)
	})
	mux.HandleFunc("/enc/", func(w http.ResponseWriter, r *http.Request) {
		name := filepath.Base(r.URL.Path)
		if name == "index.m3u8" || name == "key.bin" {
			http.NotFound(w, r)
			return
		}
		idx, _ := strconv.Atoi(strings.TrimSuffix(strings.TrimPrefix(name, "seg"), ".ts"))
		hits.Add(1)
		plain := bytes.Repeat([]byte{byte('A' + idx)}, segSize)
		_, _ = w.Write(encrypt(plain, idx))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "enc.ts")
	res, err := RunMedia(context.Background(), MediaOptions{
		URL:         srv.URL + "/enc/index.m3u8",
		SavePath:    savePath,
		Connections: 2,
		StateDir:    filepath.Join(dir, "st"),
	})
	if err != nil {
		t.Fatalf("RunMedia: %v", err)
	}
	if !res.Encrypted {
		t.Fatal("result should report encryption")
	}

	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != nSegs*segSize {
		t.Fatalf("decrypted size = %d, want %d", len(got), nSegs*segSize)
	}
	for i := 0; i < nSegs; i++ {
		want := byte('A' + i)
		for j, b := range got[i*segSize : (i+1)*segSize] {
			if b != want {
				t.Fatalf("segment %d byte %d = %q, want %q", i, j, b, want)
			}
		}
	}
}

func TestDecryptAES128Padding(t *testing.T) {
	key := []byte("0123456789abcdef")
	plain := []byte("hello idm segment") // 17 bytes -> PKCS#7 pad to 32
	block, _ := aes.NewCipher(key)
	iv := make([]byte, 16)
	pad := 16 - len(plain)%16
	buf := append(append([]byte{}, plain...), bytes.Repeat([]byte{byte(pad)}, pad)...)
	ct := make([]byte, len(buf))
	cipher.NewCBCEncrypter(block, iv).CryptBlocks(ct, buf)

	out, err := DecryptHLSSegmentAES128(ct, key, nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(out, plain) {
		t.Fatalf("got %q, want %q", out, plain)
	}

	if _, err := DecryptHLSSegmentAES128(ct, key[:8], nil, 0); err == nil {
		t.Fatal("short key must be rejected")
	}
	if _, err := DecryptHLSSegmentAES128(ct[:15], key, nil, 0); err == nil {
		t.Fatal("non-block-aligned ciphertext must be rejected")
	}
}

func TestRunMediaRejectsNonStream(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte("<html>not a stream</html>"))
	}))
	defer srv.Close()

	_, err := RunMedia(context.Background(), MediaOptions{
		URL:      srv.URL + "/x",
		SavePath: filepath.Join(t.TempDir(), "x.ts"),
	})
	if err == nil {
		t.Fatal("expected an error for a non-stream URL")
	}
}

func TestRunMediaCancellation(t *testing.T) {
	// A slow server makes cancellation observable before completion.
	mux := http.NewServeMux()
	mux.HandleFunc("/slow.m3u8", func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(sampleMedia("s", 20)))
	})
	mux.HandleFunc("/s/", func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-r.Context().Done():
		case <-time.After(5 * time.Second):
		}
		_, _ = w.Write(bytes.Repeat([]byte("x"), 1024))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()

	dir := t.TempDir()
	_, err := RunMedia(ctx, MediaOptions{
		URL:         srv.URL + "/slow.m3u8",
		SavePath:    filepath.Join(dir, "c.ts"),
		Connections: 2,
		StateDir:    filepath.Join(dir, "st"),
		IdleTimeout: 10 * time.Second,
	})
	if err == nil {
		t.Fatal("expected cancellation to surface as an error")
	}
}
