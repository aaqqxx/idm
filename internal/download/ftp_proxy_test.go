package download

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestRunFTPGoesThroughHTTPProxy(t *testing.T) {
	payload := make([]byte, 48*1024)
	if _, err := rand.Read(payload); err != nil {
		t.Fatal(err)
	}
	srv := newFTPTestServer(t, payload, "user", "secret")
	proxyAddr, targets := serveConnectProxy(t)

	dir := t.TempDir()
	savePath := filepath.Join(dir, "out.bin")
	_, err := RunFTP(context.Background(), FTPOptions{
		URL:               srv.URL(),
		MaxConnections:    1,
		HardCap:           4,
		MinChunk:          16 * 1024,
		StateDir:          filepath.Join(dir, "ckpt"),
		CheckpointPathKey: "proxied",
		SavePath:          savePath,
		Proxy:             "http://" + proxyAddr,
		DialTimeout:       2 * time.Second,
	})
	if err != nil {
		t.Fatalf("RunFTP: %v", err)
	}
	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, payload) {
		t.Fatalf("payload mismatch: got %d bytes", len(got))
	}
	seen := targets()
	controlHits, dataHits := 0, 0
	for _, target := range seen {
		if target == srv.Addr() {
			controlHits++
		} else if target != "" {
			dataHits++
		}
	}
	if controlHits == 0 || dataHits == 0 {
		t.Fatalf("proxy targets = %v, want control %s and a data address", seen, srv.Addr())
	}
}

func TestRunFTPGoesThroughSocksProxy(t *testing.T) {
	payload := []byte("socks-ftp-payload")
	srv := newFTPTestServer(t, payload, "user", "secret")
	proxyAddr := serveSocks5(t)

	dir := t.TempDir()
	savePath := filepath.Join(dir, "out.bin")
	_, err := RunFTP(context.Background(), FTPOptions{
		URL:               srv.URL(),
		MaxConnections:    1,
		HardCap:           2,
		MinChunk:          8,
		StateDir:          filepath.Join(dir, "ckpt"),
		CheckpointPathKey: "socks",
		SavePath:          savePath,
		Proxy:             "socks5://" + proxyAddr,
		DialTimeout:       2 * time.Second,
	})
	if err != nil {
		t.Fatalf("RunFTP: %v", err)
	}
	got, err := os.ReadFile(savePath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, payload) {
		t.Fatalf("payload = %q", got)
	}
}

func TestPassiveAddrRewritesLoopbackWhenProxied(t *testing.T) {
	c := &FTPClient{host: "files.example:21", proxy: "http://127.0.0.1:7890"}
	if got := c.passiveAddr("127.0.0.1:50000"); got != "files.example:50000" {
		t.Fatalf("proxied loopback = %s", got)
	}
	if got := c.passiveAddr("203.0.113.8:50000"); got != "203.0.113.8:50000" {
		t.Fatalf("public pasv = %s", got)
	}
	direct := &FTPClient{host: "files.example:21"}
	if got := direct.passiveAddr("127.0.0.1:50000"); got != "127.0.0.1:50000" {
		t.Fatalf("direct pasv = %s", got)
	}
}

func TestRunFTPDoesNotBypassDeadProxy(t *testing.T) {
	payload := []byte("should-not-be-fetched")
	srv := newFTPTestServer(t, payload, "user", "secret")
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := ln.Addr().String()
	ln.Close()

	dir := t.TempDir()
	_, err = RunFTP(context.Background(), FTPOptions{
		URL:               srv.URL(),
		MaxConnections:    1,
		MinChunk:          8,
		StateDir:          filepath.Join(dir, "ckpt"),
		CheckpointPathKey: "dead",
		SavePath:          filepath.Join(dir, "out.bin"),
		Proxy:             "http://" + addr,
		DialTimeout:       500 * time.Millisecond,
	})
	if err == nil {
		t.Fatal("a dead proxy should fail the transfer")
	}
}

func serveConnectProxy(t *testing.T) (string, func() []string) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	var mu sync.Mutex
	var targets []string
	go func() {
		for {
			c, aerr := ln.Accept()
			if aerr != nil {
				return
			}
			go handleConnect(c, &mu, &targets)
		}
	}()
	return ln.Addr().String(), func() []string {
		mu.Lock()
		defer mu.Unlock()
		out := append([]string(nil), targets...)
		return out
	}
}

func handleConnect(c net.Conn, mu *sync.Mutex, targets *[]string) {
	defer c.Close()
	br := bufio.NewReader(c)
	line, err := br.ReadString('\n')
	if err != nil {
		return
	}
	fields := strings.Fields(line)
	if len(fields) < 2 {
		return
	}
	for {
		h, rerr := br.ReadString('\n')
		if rerr != nil || h == "\r\n" || h == "\n" {
			break
		}
	}
	mu.Lock()
	*targets = append(*targets, fields[1])
	mu.Unlock()
	up, err := net.Dial("tcp", fields[1])
	if err != nil {
		_, _ = c.Write([]byte("HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n"))
		return
	}
	defer up.Close()
	if _, err := c.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n")); err != nil {
		return
	}
	done := make(chan struct{})
	go func() {
		_, _ = io.Copy(up, br)
		_ = up.Close()
		close(done)
	}()
	_, _ = io.Copy(c, up)
	<-done
}

func serveSocks5(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	go func() {
		for {
			c, aerr := ln.Accept()
			if aerr != nil {
				return
			}
			go handleSocks5(c)
		}
	}()
	return ln.Addr().String()
}

func handleSocks5(c net.Conn) {
	defer c.Close()
	buf := make([]byte, 512)
	if _, err := io.ReadFull(c, buf[:2]); err != nil {
		return
	}
	if _, err := io.ReadFull(c, buf[:buf[1]]); err != nil {
		return
	}
	if _, err := c.Write([]byte{0x05, 0x00}); err != nil {
		return
	}
	if _, err := io.ReadFull(c, buf[:4]); err != nil {
		return
	}
	var host string
	switch buf[3] {
	case 0x01:
		if _, err := io.ReadFull(c, buf[:4]); err != nil {
			return
		}
		host = net.IP(buf[:4]).String()
	case 0x03:
		if _, err := io.ReadFull(c, buf[:1]); err != nil {
			return
		}
		n := int(buf[0])
		if _, err := io.ReadFull(c, buf[:n]); err != nil {
			return
		}
		host = string(buf[:n])
	case 0x04:
		if _, err := io.ReadFull(c, buf[:16]); err != nil {
			return
		}
		host = net.IP(buf[:16]).String()
	default:
		return
	}
	if _, err := io.ReadFull(c, buf[:2]); err != nil {
		return
	}
	port := int(buf[0])<<8 | int(buf[1])
	up, err := net.Dial("tcp", net.JoinHostPort(host, strconv.Itoa(port)))
	if err != nil {
		_, _ = c.Write([]byte{0x05, 0x05, 0x00, 0x01, 0, 0, 0, 0, 0, 0})
		return
	}
	defer up.Close()
	if _, err := c.Write([]byte{0x05, 0x00, 0x00, 0x01, 0, 0, 0, 0, 0, 0}); err != nil {
		return
	}
	done := make(chan struct{})
	go func() {
		_, _ = io.Copy(up, c)
		_ = up.Close()
		close(done)
	}()
	_, _ = io.Copy(c, up)
	<-done
}
