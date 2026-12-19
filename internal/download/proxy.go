package download

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/base64"
	"fmt"
	"io"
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

// dialThroughProxy opens a TCP connection to addr. An empty proxy dials
// directly. HTTP and HTTPS proxies use CONNECT. SOCKS proxies use SOCKS5.
// A proxy that cannot be reached fails the dial; it does not fall back to a
// direct connection.
func dialThroughProxy(ctx context.Context, proxyRaw, addr string, timeout time.Duration) (net.Conn, error) {
	if timeout <= 0 {
		timeout = 15 * time.Second
	}
	proxyRaw = strings.TrimSpace(proxyRaw)
	if proxyRaw == "" {
		return (&net.Dialer{Timeout: timeout}).DialContext(ctx, "tcp", addr)
	}
	u, err := url.Parse(proxyRaw)
	if err != nil {
		return nil, fmt.Errorf("download: proxy: %w", err)
	}
	dialCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	switch strings.ToLower(u.Scheme) {
	case "socks5", "socks5h":
		base := &net.Dialer{Timeout: timeout}
		dialer, derr := proxy.FromURL(u, base)
		if derr != nil {
			return nil, fmt.Errorf("download: socks proxy: %w", derr)
		}
		var conn net.Conn
		if cd, ok := dialer.(proxy.ContextDialer); ok {
			conn, err = cd.DialContext(dialCtx, "tcp", addr)
		} else {
			conn, err = dialer.Dial("tcp", addr)
		}
		if err != nil {
			return nil, fmt.Errorf("download: dial %s via %s: %w", addr, proxyRaw, err)
		}
		return conn, nil
	case "http", "https":
		if u.Host == "" {
			return nil, fmt.Errorf("download: proxy %q has no host", proxyRaw)
		}
		conn, err := dialProxy(dialCtx, u, timeout)
		if err != nil {
			return nil, fmt.Errorf("download: dial proxy %s: %w", proxyRaw, err)
		}
		tunneled, terr := httpConnect(conn, u, addr, timeout)
		if terr != nil {
			conn.Close()
			return nil, terr
		}
		return tunneled, nil
	default:
		return nil, fmt.Errorf("download: unsupported proxy scheme %q", u.Scheme)
	}
}

func dialProxy(ctx context.Context, u *url.URL, timeout time.Duration) (net.Conn, error) {
	host := u.Host
	if u.Port() == "" {
		port := "80"
		if strings.EqualFold(u.Scheme, "https") {
			port = "443"
		}
		host = net.JoinHostPort(u.Hostname(), port)
	}
	conn, err := (&net.Dialer{Timeout: timeout}).DialContext(ctx, "tcp", host)
	if err != nil {
		return nil, err
	}
	if !strings.EqualFold(u.Scheme, "https") {
		return conn, nil
	}
	tlsConn := tls.Client(conn, &tls.Config{ServerName: u.Hostname(), MinVersion: tls.VersionTLS12})
	if err := tlsConn.HandshakeContext(ctx); err != nil {
		conn.Close()
		return nil, err
	}
	return tlsConn, nil
}

func httpConnect(conn net.Conn, proxyURL *url.URL, addr string, timeout time.Duration) (net.Conn, error) {
	_ = conn.SetDeadline(time.Now().Add(timeout))
	var req strings.Builder
	fmt.Fprintf(&req, "CONNECT %s HTTP/1.1\r\nHost: %s\r\n", addr, addr)
	if proxyURL.User != nil {
		user := proxyURL.User.Username()
		pass, _ := proxyURL.User.Password()
		token := base64.StdEncoding.EncodeToString([]byte(user + ":" + pass))
		fmt.Fprintf(&req, "Proxy-Authorization: Basic %s\r\n", token)
	}
	req.WriteString("\r\n")
	if _, err := conn.Write([]byte(req.String())); err != nil {
		return nil, fmt.Errorf("download: proxy connect: %w", err)
	}
	br := bufio.NewReader(conn)
	status, err := br.ReadString('\n')
	if err != nil {
		return nil, fmt.Errorf("download: proxy connect: %w", err)
	}
	parts := strings.SplitN(strings.TrimSpace(status), " ", 3)
	if len(parts) < 2 || parts[1] != "200" {
		return nil, fmt.Errorf("download: proxy connect: %s", strings.TrimSpace(status))
	}
	for {
		line, rerr := br.ReadString('\n')
		if rerr != nil {
			return nil, fmt.Errorf("download: proxy connect headers: %w", rerr)
		}
		if line == "\r\n" || line == "\n" {
			break
		}
	}
	_ = conn.SetDeadline(time.Time{})
	if br.Buffered() == 0 {
		return conn, nil
	}
	leftover := make([]byte, br.Buffered())
	if _, err := io.ReadFull(br, leftover); err != nil {
		return nil, fmt.Errorf("download: proxy connect: %w", err)
	}
	return &prefixConn{Conn: conn, buf: bytes.NewReader(leftover)}, nil
}

// prefixConn returns bytes already buffered by the CONNECT handshake before
// reading the underlying connection.
type prefixConn struct {
	net.Conn
	buf *bytes.Reader
}

func (p *prefixConn) Read(b []byte) (int, error) {
	if p.buf != nil && p.buf.Len() > 0 {
		return p.buf.Read(b)
	}
	return p.Conn.Read(b)
}
