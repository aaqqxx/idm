package download

import (
	"net/http"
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
