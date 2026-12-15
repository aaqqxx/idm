package download

import (
	"net/url"
	"path"
	"strings"
)

// URLLooksLikeStream is a cheap pre-check on the URL path. It exists so the
// caller can avoid issuing a ranged probe against a manifest, which would fail
// confusingly. Actual format detection is always by content: signed URLs and
// CDNs routinely hide the extension.
func URLLooksLikeStream(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil {
		return false
	}
	switch strings.ToLower(path.Ext(u.Path)) {
	case ".m3u8", ".m3u", ".mpd":
		return true
	}
	return false
}

// DetectKind inspects a manifest body and reports the stream type.
func DetectKind(body []byte) (MediaKind, bool) {
	switch {
	case LooksLikeHLS(body):
		return MediaKindHLS, true
	case LooksLikeDASH(body):
		return MediaKindDASH, true
	default:
		return "", false
	}
}
