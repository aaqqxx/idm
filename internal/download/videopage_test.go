package download

import (
	"strings"
	"testing"
)

func TestURLLooksLikeVideoPage(t *testing.T) {
	cases := []struct {
		url  string
		want bool
	}{
		{"https://www.youtube.com/watch?v=x", true},
		{"https://youtu.be/x", true},
		{"https://music.youtube.com/watch?v=x", true},
		{"https://m.youtube.com/watch?v=x", true},
		{"https://vimeo.com/1", true},
		{"https://www.bilibili.com/video/BV1", true},
		{"https://b23.tv/abc", true},
		{"https://www.tiktok.com/@u/video/1", true},
		{"https://example.com/watch?v=x", false},
		{"https://notyoutube.com.evil.test/watch", false},
		{"https://cdn.example.com/movie.mp4", false},
		{"https://cdn.example.com/master.m3u8", false},
		{"ftp://host/file.bin", false},
		{"", false},
		{"://bad", false},
	}
	for _, tc := range cases {
		if got := URLLooksLikeVideoPage(tc.url); got != tc.want {
			t.Fatalf("URLLooksLikeVideoPage(%q) = %v, want %v", tc.url, got, tc.want)
		}
	}
}

func TestFormatSelector(t *testing.T) {
	got := FormatSelector(0)
	want := "bv*+ba[language^=en]/ba/b/best"
	if got != want {
		t.Fatalf("FormatSelector(0) = %q, want %q", got, want)
	}
	got = FormatSelector(720)
	want = "bv*[height<=720]+ba[language^=en]/ba/b[height<=720]/bv*+ba[language^=en]/ba/b/best"
	if got != want {
		t.Fatalf("FormatSelector(720) = %q, want %q", got, want)
	}
	got = SingleStreamSelector(1080)
	want = "b[height<=1080]/best[height<=1080]/best"
	if got != want {
		t.Fatalf("SingleStreamSelector(1080) = %q, want %q", got, want)
	}
}

func TestBuildYtDlpArgsCookiesAndDeno(t *testing.T) {
	opts := YtDlpOptions{
		URL:                "https://www.youtube.com/watch?v=x",
		PreferHeight:       2160,
		Connections:        8,
		MaxRetries:         5,
		IdleTimeoutSeconds: 30,
		CookiesFile:        "/tmp/cookies.txt",
		CookiesFromBrowser: "chrome", // should be ignored when CookiesFile is set
	}
	args := buildYtDlpArgs(opts, "/tmp/out.%(ext)s", true, true)

	join := strings.Join(args, " ")
	if !containsPair(args, "--cookies", "/tmp/cookies.txt") {
		t.Fatalf("expected --cookies file, got %q", join)
	}
	if containsPair(args, "--cookies-from-browser", "chrome") {
		t.Fatalf("cookies file should win over browser profile: %q", join)
	}
	if !containsPair(args, "--js-runtimes", "deno") {
		t.Fatalf("expected deno js runtime, got %q", join)
	}
	if !containsPair(args, "--remote-components", "ejs:github") {
		t.Fatalf("expected ejs:github remote component, got %q", join)
	}
	if !containsPair(args, "--merge-output-format", "mp4") {
		t.Fatalf("expected mp4 merge, got %q", join)
	}
	if args[len(args)-1] != opts.URL {
		t.Fatalf("URL should be last arg, got %q", args[len(args)-1])
	}
}

func containsPair(args []string, flag, value string) bool {
	for i := 0; i+1 < len(args); i++ {
		if args[i] == flag && args[i+1] == value {
			return true
		}
	}
	return false
}

func TestParseYtDlpProgress(t *testing.T) {
	pct, total, speed, ok := parseYtDlpProgress(
		"[download]  45.2% of  10.00MiB at  1.23MiB/s ETA 00:04",
	)
	if !ok {
		t.Fatal("expected a match")
	}
	if pct < 45.1 || pct > 45.3 {
		t.Fatalf("pct = %v", pct)
	}
	if total < 10*1024*1024-1024 || total > 10*1024*1024+1024 {
		t.Fatalf("total = %d", total)
	}
	wantSpeed := parseSizeToken("1.23", "MiB")
	if speed != wantSpeed {
		t.Fatalf("speed = %d, want %d", speed, wantSpeed)
	}

	_, _, _, ok = parseYtDlpProgress("[Merger] Merging formats into \"x.mp4\"")
	if ok {
		t.Fatal("merger line should not match")
	}
}

func TestVideoPageBeforeStream(t *testing.T) {
	// A YouTube watch URL must never be mistaken for an HLS/DASH stream just
	// because stream detection also looks at paths.
	url := "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
	if !URLLooksLikeVideoPage(url) {
		t.Fatal("expected video page")
	}
	if URLLooksLikeStream(url) {
		t.Fatal("watch URL must not look like a stream manifest")
	}
}
