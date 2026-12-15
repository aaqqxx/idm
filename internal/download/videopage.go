package download

import (
	"net/url"
	"strings"
)

// videoPageHosts are sites whose media sits behind a page and is best handled
// by yt-dlp. Not exhaustive (yt-dlp supports ~1800 extractors) but covers the
// cases where a naive HTTP GET of the page URL would just fetch HTML.
var videoPageHosts = []string{
	"youtube.com", "youtu.be", "m.youtube.com", "music.youtube.com",
	"vimeo.com", "dailymotion.com", "dai.ly", "bilibili.com", "b23.tv",
	"youku.com", "iqiyi.com", "twitter.com", "x.com", "facebook.com",
	"instagram.com", "tiktok.com", "nicovideo.jp", "twitch.tv",
	"soundcloud.com", "bandcamp.com",
}

// URLLooksLikeVideoPage reports whether raw is a video *page* URL (YouTube and
// similar) rather than a direct media file or an HLS/DASH manifest. Checked
// before stream detection so a supported site routes even when its URL has no
// stream suffix.
func URLLooksLikeVideoPage(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil {
		return false
	}
	host := strings.ToLower(u.Hostname())
	if host == "" {
		return false
	}
	for _, h := range videoPageHosts {
		if host == h || strings.HasSuffix(host, "."+h) {
			return true
		}
	}
	return false
}
