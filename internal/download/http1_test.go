package download

import (
	"crypto/tls"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestRangeClientStaysOnHTTP1(t *testing.T) {
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.ProtoMajor != 1 {
			t.Errorf("server saw %s", r.Proto)
		}
		w.Header().Set("Content-Length", "2")
		_, _ = w.Write([]byte("ok"))
	}))
	srv.EnableHTTP2 = true
	srv.StartTLS()
	defer srv.Close()

	client := newHTTPClient(SessionConfig{}, 4)
	tr, ok := client.Transport.(*http.Transport)
	if !ok {
		t.Fatal("range client should use its own transport")
	}
	tr.TLSClientConfig = &tls.Config{InsecureSkipVerify: true}

	resp, err := client.Get(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.ProtoMajor != 1 {
		t.Fatalf("range client spoke %s, want HTTP/1.1", resp.Proto)
	}
}

func TestRangeClientCanHoldFourConnections(t *testing.T) {
	var open atomic.Int32
	var peak atomic.Int32
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.ProtoMajor != 1 {
			t.Errorf("server saw %s", r.Proto)
		}
		time.Sleep(250 * time.Millisecond)
		w.Header().Set("Content-Length", "2")
		_, _ = w.Write([]byte("ok"))
	}))
	srv.EnableHTTP2 = true
	srv.Config.ConnState = func(_ net.Conn, state http.ConnState) {
		switch state {
		case http.StateNew:
			n := open.Add(1)
			for {
				prev := peak.Load()
				if n <= prev || peak.CompareAndSwap(prev, n) {
					break
				}
			}
		case http.StateClosed, http.StateHijacked:
			open.Add(-1)
		}
	}
	srv.StartTLS()
	defer srv.Close()

	client := newHTTPClient(SessionConfig{}, 4)
	tr, ok := client.Transport.(*http.Transport)
	if !ok {
		t.Fatal("range client should use its own transport")
	}
	tr.TLSClientConfig = &tls.Config{InsecureSkipVerify: true}

	var wg sync.WaitGroup
	errs := make(chan error, 4)
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			resp, err := client.Get(srv.URL)
			if err != nil {
				errs <- err
				return
			}
			_, copyErr := io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			if copyErr != nil {
				errs <- copyErr
				return
			}
			if resp.ProtoMajor != 1 {
				errs <- &protoMismatch{resp.Proto}
			}
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatal(err)
	}
	if peak.Load() < 4 {
		t.Fatalf("peak connections %d, want at least 4", peak.Load())
	}
}

type protoMismatch struct{ proto string }

func (e *protoMismatch) Error() string {
	return "range client spoke " + e.proto + ", want HTTP/1.1"
}
