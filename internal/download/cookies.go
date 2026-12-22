package download

import (
	"net/url"
	"strconv"
	"strings"
	"time"
)

// LooksLikeNetscapeCookies reports whether raw is a cookies.txt export rather
// than a single Cookie header. yt-dlp needs the file form so domain, path, and
// Secure flags survive; a flattened header is not enough for YouTube.
func LooksLikeNetscapeCookies(raw string) bool {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return false
	}
	if strings.Contains(raw, "# Netscape HTTP Cookie File") || strings.Contains(raw, "# HTTP Cookie File") {
		return true
	}
	if !strings.Contains(raw, "\n") && !strings.Contains(raw, "\t") {
		return false
	}
	for _, line := range strings.Split(raw, "\n") {
		if _, ok := parseNetscapeCookieLine(line); ok {
			return true
		}
	}
	return false
}

// HasNetscapeCookieRows reports whether raw contains at least one cookies.txt row.
func HasNetscapeCookieRows(raw string) bool {
	for _, line := range strings.Split(raw, "\n") {
		if _, ok := parseNetscapeCookieLine(line); ok {
			return true
		}
	}
	return false
}

// CookieHeaderForURL turns either a Cookie header or a Netscape cookies.txt
// blob into the Cookie header that should be sent to rawURL. Header cookies
// are returned unchanged. Netscape cookies are filtered by host, path, Secure,
// and expiry so a YouTube export is not sent to an unrelated site.
func CookieHeaderForURL(raw, rawURL string) string {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return ""
	}
	if !LooksLikeNetscapeCookies(raw) {
		return raw
	}
	u, err := url.Parse(rawURL)
	if err != nil || u.Host == "" {
		return ""
	}
	host := strings.ToLower(u.Hostname())
	path := u.EscapedPath()
	if path == "" {
		path = "/"
	}
	secure := strings.EqualFold(u.Scheme, "https")
	now := time.Now().Unix()

	var parts []string
	seen := map[string]struct{}{}
	for _, line := range strings.Split(raw, "\n") {
		cookie, ok := parseNetscapeCookieLine(line)
		if !ok {
			continue
		}
		if cookie.expires > 0 && cookie.expires < now {
			continue
		}
		if cookie.secure && !secure {
			continue
		}
		if !cookieDomainMatch(host, cookie.domain) {
			continue
		}
		if !cookiePathMatch(path, cookie.path) {
			continue
		}
		if _, dup := seen[cookie.name]; dup {
			continue
		}
		seen[cookie.name] = struct{}{}
		parts = append(parts, cookie.name+"="+cookie.value)
	}
	return strings.Join(parts, "; ")
}

type netscapeCookie struct {
	domain  string
	path    string
	secure  bool
	expires int64
	name    string
	value   string
}

func parseNetscapeCookieLine(line string) (netscapeCookie, bool) {
	line = strings.TrimRight(line, "\r")
	if line == "" {
		return netscapeCookie{}, false
	}
	if strings.HasPrefix(line, "#HttpOnly_") {
		line = strings.TrimPrefix(line, "#HttpOnly_")
	} else if strings.HasPrefix(line, "#") {
		return netscapeCookie{}, false
	}
	fields := strings.Split(line, "\t")
	if len(fields) < 7 {
		return netscapeCookie{}, false
	}
	domain := strings.TrimSpace(fields[0])
	name := strings.TrimSpace(fields[5])
	if domain == "" || name == "" {
		return netscapeCookie{}, false
	}
	expires, _ := strconv.ParseInt(strings.TrimSpace(fields[4]), 10, 64)
	path := fields[2]
	if path == "" {
		path = "/"
	}
	return netscapeCookie{
		domain:  strings.ToLower(domain),
		path:    path,
		secure:  strings.EqualFold(strings.TrimSpace(fields[3]), "TRUE"),
		expires: expires,
		name:    name,
		value:   fields[6],
	}, true
}

func cookieDomainMatch(host, domain string) bool {
	domain = strings.TrimPrefix(strings.ToLower(domain), ".")
	host = strings.ToLower(host)
	return host == domain || strings.HasSuffix(host, "."+domain)
}

func cookiePathMatch(requestPath, cookiePath string) bool {
	if cookiePath == "" || cookiePath == "/" {
		return true
	}
	if requestPath == cookiePath {
		return true
	}
	if !strings.HasPrefix(requestPath, cookiePath) {
		return false
	}
	return strings.HasSuffix(cookiePath, "/") || strings.HasPrefix(requestPath[len(cookiePath):], "/")
}
