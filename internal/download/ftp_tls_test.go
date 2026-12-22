package download

import (
	"bufio"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"math/big"
	"net"
	"strings"
	"testing"
	"time"
)

func TestDialFTPSUpgradesBeforeLogin(t *testing.T) {
	cert, leaf := mustLocalhostCert(t)
	pool := x509.NewCertPool()
	pool.AddCert(leaf)
	ftpRootCAs = pool
	t.Cleanup(func() { ftpRootCAs = nil })
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	errCh := make(chan error, 1)
	go func() {
		errCh <- serveExplicitFTPS(ln, cert)
	}()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	client, err := DialFTPS(ctx, ln.Addr().String(), "user", "secret", "localhost", 3*time.Second)
	if err != nil {
		t.Fatalf("DialFTPS: %v", err)
	}
	_ = client.Close()
	if err := <-errCh; err != nil {
		t.Fatal(err)
	}
}

func serveExplicitFTPS(ln net.Listener, cert tls.Certificate) error {
	defer ln.Close()
	conn, err := ln.Accept()
	if err != nil {
		return err
	}
	defer conn.Close()
	r := bufio.NewReader(conn)
	if _, err := conn.Write([]byte("220 ready\r\n")); err != nil {
		return err
	}
	line, err := r.ReadString('\n')
	if err != nil {
		return err
	}
	if strings.TrimSpace(line) != "AUTH TLS" {
		return errString("expected AUTH TLS, got " + strings.TrimSpace(line))
	}
	if _, err := conn.Write([]byte("234 go ahead\r\n")); err != nil {
		return err
	}
	tlsConn := tls.Server(conn, &tls.Config{Certificates: []tls.Certificate{cert}, MinVersion: tls.VersionTLS12})
	if err := tlsConn.Handshake(); err != nil {
		return err
	}
	defer tlsConn.Close()
	r = bufio.NewReader(tlsConn)
	replies := []struct{ cmd, reply string }{
		{"PBSZ 0", "200 ok\r\n"},
		{"PROT P", "200 ok\r\n"},
		{"TYPE I", "200 ok\r\n"},
		{"USER user", "331 need password\r\n"},
		{"PASS secret", "230 logged in\r\n"},
	}
	for _, step := range replies {
		got, rerr := r.ReadString('\n')
		if rerr != nil {
			return rerr
		}
		if strings.TrimSpace(got) != step.cmd {
			return errString("expected " + step.cmd + ", got " + strings.TrimSpace(got))
		}
		if _, werr := tlsConn.Write([]byte(step.reply)); werr != nil {
			return werr
		}
	}
	return nil
}

type errString string

func (e errString) Error() string { return string(e) }

func mustLocalhostCert(t *testing.T) (tls.Certificate, *x509.Certificate) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1),
		Subject:      pkix.Name{CommonName: "localhost"},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(time.Hour),
		DNSNames:     []string{"localhost"},
		KeyUsage:     x509.KeyUsageDigitalSignature | x509.KeyUsageKeyEncipherment,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	leaf, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}, leaf
}
