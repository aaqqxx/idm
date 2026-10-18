package download

import (
	"bytes"
	"context"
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

const sampleMPD = `<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
     mediaPresentationDuration="PT12S">
  <Period id="p0" duration="PT12S">
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <SegmentTemplate media="seg-$Number$.m4s" initialization="init.mp4"
                       timescale="1000" duration="4000" startNumber="1"/>
      <Representation id="v360" bandwidth="500000" width="640" height="360" codecs="avc1.4d401e"/>
      <Representation id="v720" bandwidth="2000000" width="1280" height="720" codecs="avc1.4d401f"/>
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4" contentType="audio">
      <SegmentTemplate media="aud-$Number$.m4s" initialization="aud-init.mp4"
                       timescale="1000" duration="4000" startNumber="1"/>
      <Representation id="a1" bandwidth="128000"/>
    </AdaptationSet>
  </Period>
</MPD>
`

func TestParseDASHTemplate(t *testing.T) {
	tr, err := ParseDASH([]byte(sampleMPD), "https://e.com/m/manifest.mpd", 0)
	if err != nil {
		t.Fatal(err)
	}
	if tr.Width != 1280 || tr.Height != 720 {
		t.Fatalf("picked %dx%d, want 1280x720 (highest bandwidth)", tr.Width, tr.Height)
	}
	// 12s presentation / 4s per segment = 3 segments.
	if len(tr.SegmentURLs) != 3 {
		t.Fatalf("segments = %d, want 3", len(tr.SegmentURLs))
	}
	if want := "https://e.com/m/init.mp4"; tr.InitURL != want {
		t.Fatalf("init URL = %q, want %q", tr.InitURL, want)
	}
	if want := "https://e.com/m/seg-1.m4s"; tr.SegmentURLs[0] != want {
		t.Fatalf("segment 0 = %q, want %q", tr.SegmentURLs[0], want)
	}
	if want := "https://e.com/m/seg-3.m4s"; tr.SegmentURLs[2] != want {
		t.Fatalf("segment 2 = %q, want %q", tr.SegmentURLs[2], want)
	}

	// Height preference must select the 360p rendition.
	tr, err = ParseDASH([]byte(sampleMPD), "https://e.com/m/manifest.mpd", 480)
	if err != nil {
		t.Fatal(err)
	}
	if tr.Height != 360 {
		t.Fatalf("preferHeight 480 picked %d, want 360", tr.Height)
	}
	if tr.ID != "v360" {
		t.Fatalf("picked representation %q, want v360", tr.ID)
	}
}

func TestParseDASHSegmentTimeline(t *testing.T) {
	doc := `<?xml version="1.0"?>
<MPD mediaPresentationDuration="PT10S">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v" bandwidth="1000" width="320" height="180">
        <SegmentTemplate media="t$Time$.m4s" timescale="1000" startNumber="1">
          <SegmentTimeline>
            <S t="0" d="2000" r="2"/>
            <S d="3000"/>
          </SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
`
	tr, err := ParseDASH([]byte(doc), "https://e.com/x.mpd", 0)
	if err != nil {
		t.Fatal(err)
	}
	// r=2 means 3 repetitions of d=2000, plus one more d=3000 => 4 segments.
	if len(tr.SegmentURLs) != 4 {
		t.Fatalf("segments = %d, want 4: %v", len(tr.SegmentURLs), tr.SegmentURLs)
	}
	want := []string{"t0.m4s", "t2000.m4s", "t4000.m4s", "t6000.m4s"}
	for i, w := range want {
		if got := tr.SegmentURLs[i]; !strings.HasSuffix(got, w) {
			t.Fatalf("segment %d = %q, want suffix %q", i, got, w)
		}
	}
}

func TestParseDASHPaddedNumber(t *testing.T) {
	doc := `<?xml version="1.0"?>
<MPD mediaPresentationDuration="PT4S">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v" bandwidth="1000">
        <SegmentTemplate media="chunk-$Number%05d$.m4s" initialization="init.mp4"
                         timescale="1000" duration="4000" startNumber="7"/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
`
	tr, err := ParseDASH([]byte(doc), "https://e.com/p.mpd", 0)
	if err != nil {
		t.Fatal(err)
	}
	if len(tr.SegmentURLs) != 1 {
		t.Fatalf("segments = %d, want 1", len(tr.SegmentURLs))
	}
	if want := "chunk-00007.m4s"; !strings.HasSuffix(tr.SegmentURLs[0], want) {
		t.Fatalf("segment = %q, want suffix %q", tr.SegmentURLs[0], want)
	}
}

func TestParseISODuration(t *testing.T) {
	cases := map[string]time.Duration{
		"PT12S":    12 * time.Second,
		"PT1M30S":  90 * time.Second,
		"PT1H2M3S": time.Hour + 2*time.Minute + 3*time.Second,
		"P1DT1H":   25 * time.Hour,
		"PT0.5S":   500 * time.Millisecond,
		"12s":      12 * time.Second,
	}
	for in, want := range cases {
		got, err := parseISODuration(in)
		if err != nil {
			t.Fatalf("%q: %v", in, err)
		}
		if got != want {
			t.Fatalf("%q = %v, want %v", in, got, want)
		}
	}
	if _, err := parseISODuration("bogus"); err == nil {
		t.Fatal("expected an error for a bogus duration")
	}
}

// dashServer serves an MPD plus init and media segments.
func dashServer(t *testing.T, segCount, segSize int) (*httptest.Server, *atomic.Int64) {
	t.Helper()
	var hits atomic.Int64

	mpd := fmt.Sprintf(`<?xml version="1.0"?>
<MPD mediaPresentationDuration="PT%dS">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="v" bandwidth="1000000" width="1280" height="720">
        <SegmentTemplate media="seg-$Number$.m4s" initialization="init.mp4"
                         timescale="1000" duration="4000" startNumber="1"/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
`, segCount*4)

	mux := http.NewServeMux()
	mux.HandleFunc("/manifest.mpd", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/dash+xml")
		_, _ = w.Write([]byte(mpd))
	})
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		name := filepath.Base(r.URL.Path)
		if name == "manifest.mpd" {
			http.NotFound(w, r)
			return
		}
		hits.Add(1)
		// The init segment has its own marker so ordering is verifiable.
		if name == "init.mp4" {
			_, _ = w.Write(bytes.Repeat([]byte{'I'}, 64))
			return
		}
		idxStr := strings.TrimSuffix(strings.TrimPrefix(name, "seg-"), ".m4s")
		idx, _ := strconv.Atoi(idxStr)
		_, _ = w.Write(bytes.Repeat([]byte{byte('0' + idx%10)}, segSize))
	})
	return httptest.NewServer(mux), &hits
}

func TestRunMediaDASH(t *testing.T) {
	const (
		nSegs   = 5
		segSize = 8 * 1024
	)
	srv, _ := dashServer(t, nSegs, segSize)
	defer srv.Close()

	dir := t.TempDir()
	savePath := filepath.Join(dir, "out.mp4")

	res, err := RunMedia(context.Background(), MediaOptions{
		URL:         srv.URL + "/manifest.mpd",
		SavePath:    savePath,
		Connections: 3,
		StateDir:    filepath.Join(dir, "st"),
	})
	if err != nil {
		t.Fatalf("RunMedia: %v", err)
	}
	if res.Kind != "dash" {
		t.Fatalf("kind = %q", res.Kind)
	}
	if res.Height != 720 {
		t.Fatalf("height = %d, want 720", res.Height)
	}
	// init (1) + media segments (nSegs).
	if res.Segments != nSegs+1 {
		t.Fatalf("segments = %d, want %d", res.Segments, nSegs+1)
	}

	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	wantLen := 64 + nSegs*segSize
	if len(got) != wantLen {
		t.Fatalf("output = %d bytes, want %d", len(got), wantLen)
	}
	// The init segment must come first.
	for i := 0; i < 64; i++ {
		if got[i] != 'I' {
			t.Fatalf("init segment not first: byte %d = %q", i, got[i])
		}
	}
	// Then media segments in number order.
	for s := 0; s < nSegs; s++ {
		base := 64 + s*segSize
		want := byte('0' + (s+1)%10)
		for j := 0; j < segSize; j++ {
			if got[base+j] != want {
				t.Fatalf("segment %d byte %d = %q, want %q", s, j, got[base+j], want)
			}
		}
	}
}

func TestParseDASHNoVideoTrack(t *testing.T) {
	doc := `<?xml version="1.0"?>
<MPD mediaPresentationDuration="PT4S">
  <Period>
    <AdaptationSet mimeType="audio/mp4" contentType="audio">
      <Representation id="a" bandwidth="128000">
        <SegmentTemplate media="a-$Number$.m4s" timescale="1000" duration="4000"/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
`
	if _, err := ParseDASH([]byte(doc), "https://e.com/a.mpd", 0); err == nil {
		t.Fatal("expected an error when no video track exists")
	}
}
