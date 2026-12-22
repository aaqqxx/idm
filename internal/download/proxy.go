package download

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	"golang.org/x/net/proxy"
)

// configureProxy points tr at raw, or at the process environment when raw is
// empty. HTTP and HTTPS proxies use the Transport Proxy field. SOCKS proxies
// replace DialContext because net/http does not speak SOCKS itself.
func configureProxy(tr *http.Transport, raw string, dialTimeout time.Duration) error {
	if dialTimeout <= 0 {
		dialTimeout = 15 * time.Second
	}
	raw = strings.TrimSpace(raw)
	if raw == "" {
		tr.Proxy = http.ProxyFromEnvironment
		return nil
	}
	u, err := url.Parse(raw)
	if err != nil {
		return fmt.Errorf("download: proxy: %w", err)
	}
	switch strings.ToLower(u.Scheme) {
	case "http", "https":
		if u.Host == "" {
			return fmt.Errorf("download: proxy %q has no host", raw)
		}
		tr.Proxy = http.ProxyURL(u)
		return nil
	case "socks5", "socks5h":
		base := &net.Dialer{Timeout: dialTimeout, KeepAlive: 30 * time.Second}
		dialer, derr := proxy.FromURL(u, base)
		if derr != nil {
			return fmt.Errorf("download: socks proxy: %w", derr)
		}
		tr.Proxy = nil
		tr.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
			if cd, ok := dialer.(proxy.ContextDialer); ok {
				return cd.DialContext(ctx, network, addr)
			}
			return dialer.Dial(network, addr)
		}
		return nil
	default:
		return fmt.Errorf("download: unsupported proxy scheme %q", u.Scheme)
	}
}
