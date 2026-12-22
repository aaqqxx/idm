package download

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// LookupPageTitle asks a public oEmbed endpoint for the page title. YouTube
// still answers oEmbed when the watch page itself is behind a bot check, so
// the queue can show the real name before the media download starts.
func LookupPageTitle(ctx context.Context, raw string) string {
	endpoint := oembedEndpoint(raw)
	if endpoint == "" {
		return ""
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return ""
	}
	req.Header.Set("User-Agent", "idm-segmented/1.0")
	client := &http.Client{Timeout: 8 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return ""
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return ""
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return ""
	}
	var payload struct {
		Title string `json:"title"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		return ""
	}
	return strings.TrimSpace(payload.Title)
}

func oembedEndpoint(raw string) string {
	u, err := url.Parse(raw)
	if err != nil || u.Host == "" {
		return ""
	}
	host := strings.ToLower(u.Hostname())
	switch {
	case host == "youtu.be" || host == "youtube.com" || strings.HasSuffix(host, ".youtube.com"):
		return "https://www.youtube.com/oembed?format=json&url=" + url.QueryEscape(raw)
	case host == "vimeo.com" || strings.HasSuffix(host, ".vimeo.com"):
		return "https://vimeo.com/api/oembed.json?url=" + url.QueryEscape(raw)
	default:
		return ""
	}
}

// SafeMediaFileName turns a video title into a download name the browser can save.
func SafeMediaFileName(title, ext string) string {
	title = strings.TrimSpace(title)
	if title == "" {
		title = "video"
	}
	var b strings.Builder
	for _, r := range title {
		switch {
		case r < 32 || strings.ContainsRune(`<>:"/\|?*`, r):
			b.WriteByte(' ')
		default:
			b.WriteRune(r)
		}
	}
	name := strings.Join(strings.Fields(b.String()), " ")
	if name == "" {
		name = "video"
	}
	if len([]rune(name)) > 120 {
		name = string([]rune(name)[:120])
	}
	ext = strings.TrimPrefix(strings.ToLower(strings.TrimSpace(ext)), ".")
	if ext == "" {
		ext = "mp4"
	}
	if strings.HasSuffix(strings.ToLower(name), "."+ext) {
		return name
	}
	return fmt.Sprintf("%s.%s", name, ext)
}
