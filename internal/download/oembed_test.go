package download

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestOEmbedEndpoint(t *testing.T) {
	got := oembedEndpoint("https://www.youtube.com/watch?v=DXkHjGL9CaA&pp=abc")
	if got != "https://www.youtube.com/oembed?format=json&url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3DDXkHjGL9CaA%26pp%3Dabc" {
		t.Fatalf("youtube endpoint = %q", got)
	}
	if oembedEndpoint("https://vimeo.com/123") == "" {
		t.Fatal("vimeo should have an oembed endpoint")
	}
	if oembedEndpoint("https://example.com/file.zip") != "" {
		t.Fatal("plain files should not use oembed")
	}
}

func TestSafeMediaFileName(t *testing.T) {
	got := SafeMediaFileName(`How to make: a Spectrometer?`, "mp4")
	if got != "How to make a Spectrometer.mp4" {
		t.Fatalf("name = %q", got)
	}
	if SafeMediaFileName("clip.mp4", "mp4") != "clip.mp4" {
		t.Fatal("existing extension should stay")
	}
	if SafeMediaFileName("   ", "") != "video.mp4" {
		t.Fatal("empty title should fall back")
	}
}

func TestLookupPageTitleRejectsEmpty(t *testing.T) {
	if LookupPageTitle(context.Background(), "https://example.com/a") != "" {
		t.Fatal("unknown hosts should return no title")
	}
}

func TestFriendlyYtDlpError(t *testing.T) {
	got := friendlyYtDlpError("ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies")
	if got != "YouTube 要求登录验证，当前网络被判定为机器人。可导入 cookies.txt，或选择浏览器 Cookie 后重试。" {
		t.Fatalf("bot wall = %q", got)
	}
}

func TestResolveYtDlpRequiresModule(t *testing.T) {
	if !YtDlpAvailable() {
		t.Skip("yt-dlp is not installed in this environment")
	}
}

func TestStreamStage(t *testing.T) {
	if streamStage(1) != "正在下载视频" || streamStage(2) != "正在下载音频" {
		t.Fatal("unexpected stage labels")
	}
}

func TestDestinationLine(t *testing.T) {
	m := destinationLine.FindStringSubmatch("[download] Destination: media.f137.mp4")
	if m == nil || m[1] != "media.f137.mp4" {
		t.Fatalf("destination = %#v", m)
	}
}

func TestLookupPageTitleLiveYouTube(t *testing.T) {
	title := LookupPageTitle(context.Background(), "https://www.youtube.com/watch?v=DXkHjGL9CaA")
	if title == "" {
		t.Skip("youtube oembed is unreachable")
	}
	if title != "How to make a High Resolution Spectrometer" {
		t.Fatalf("title = %q", title)
	}
}

func TestRunYtDlpReadsTitleAndStages(t *testing.T) {
	dir := t.TempDir()
	bin := filepath.Join(dir, "yt-dlp")
	script := `#!/bin/sh
spool=""
title=""
cookies=""
prev=""
for arg in "$@"; do
  if [ "$prev" = "-o" ]; then spool=$(dirname "$arg"); fi
  if [ "$prev" = "%(title)s" ]; then title="$arg"; fi
  if [ "$prev" = "--cookies" ]; then cookies="$arg"; fi
  prev="$arg"
done
if [ -z "$cookies" ] || [ ! -f "$cookies" ]; then
  echo "missing cookie file" >&2
  exit 1
fi
printf 'Demo Video\n' > "$title"
echo '[download] Destination: media.f137.mp4'
echo '[download]  50.0% of  2.00MiB at  1.00MiB/s ETA 00:01'
echo '[download] Destination: media.f140.m4a'
echo '[download]  50.0% of  1.00MiB at  1.00MiB/s ETA 00:01'
echo '[Merger] Merging formats into "media.mp4"'
printf 'fake-mp4' > "$spool/media.mp4"
`
	if err := os.WriteFile(bin, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}

	var stages []string
	var names []string
	res, err := RunYtDlp(context.Background(), YtDlpOptions{
		URL:      "https://www.youtube.com/watch?v=demo",
		SavePath: filepath.Join(dir, "out.mp4"),
		Binary:   bin,
		Cookie:   "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tabc\n",
		Progress: func(p Progress) {
			if p.Stage != "" {
				stages = append(stages, p.Stage)
			}
			if p.Name != "" {
				names = append(names, p.Name)
			}
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if res.Title != "Demo Video" || res.Bytes != 8 {
		t.Fatalf("result = %+v", res)
	}
	if len(names) == 0 || names[len(names)-1] != "Demo Video.mp4" {
		t.Fatalf("names = %v", names)
	}
	joined := strings.Join(stages, "|")
	for _, want := range []string{"正在下载视频", "正在下载音频", "正在合并音视频"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("stages = %v", stages)
		}
	}
}
