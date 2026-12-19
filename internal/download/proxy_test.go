package download

import (
	"bufio"
	"context"
	"encoding/base64"
	"net"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestConfigureProxyHTTP(t *testing.T) {
	tr := &http.Transport{}
	if err := configureProxy(tr, "http://127.0.0.1:7890", time.Second); err != nil {
		t.Fatal(err)
	}
	req, err := http.NewRequest(http.MethodGet, "https://example.com/a", nil)
	if err != nil {
		t.Fatal(err)
	}
	got, err := tr.Proxy(req)
	if err != nil {
		t.Fatal(err)
	}
	if got == nil || got.Host != "127.0.0.1:7890" {
		t.Fatalf("proxy = %v", got)
	}
}

func TestConfigureProxySocksReplacesDial(t *testing.T) {
	tr := &http.Transport{Proxy: http.ProxyFromEnvironment}
	if err := configureProxy(tr, "socks5://127.0.0.1:1080", time.Second); err != nil {
		t.Fatal(err)
	}
	if tr.Proxy != nil {
		t.Fatal("socks proxy should dial directly")
	}
	if tr.DialContext == nil {
		t.Fatal("socks proxy should install a dialer")
	}
}

func TestConfigureProxyRejectsScheme(t *testing.T) {
	tr := &http.Transport{}
	if err := configureProxy(tr, "file:///tmp/x", time.Second); err == nil {
		t.Fatal("file proxy should be rejected")
	}
}

func TestDialThroughProxySendsBasicAuth(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	got := make(chan string, 1)
	go func() {
		c, aerr := ln.Accept()
		if aerr != nil {
			return
		}
		defer c.Close()
		br := bufio.NewReader(c)
		var b strings.Builder
		for {
			line, rerr := br.ReadString('\n')
			b.WriteString(line)
			if line == "\r\n" || line == "\n" || rerr != nil {
				break
			}
		}
		got <- b.String()
		_, _ = c.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n"))
	}()

	conn, err := dialThroughProxy(context.Background(), "http://user:secret@"+ln.Addr().String(), "files.example:21", time.Second)
	if err != nil {
		t.Fatal(err)
	}
	conn.Close()
	body := <-got
	if !strings.Contains(body, "CONNECT files.example:21 HTTP/1.1") {
		t.Fatalf("request = %q", body)
	}
	token := base64.StdEncoding.EncodeToString([]byte("user:secret"))
	if !strings.Contains(body, "Proxy-Authorization: Basic "+token) {
		t.Fatalf("request = %q", body)
	}
}

func TestDialThroughProxyRejectsScheme(t *testing.T) {
	_, err := dialThroughProxy(context.Background(), "file:///tmp/x", "127.0.0.1:21", time.Second)
	if err == nil {
		t.Fatal("file proxy should be rejected")
	}
}
