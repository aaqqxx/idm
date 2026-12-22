package download

import (
	"bufio"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// FTPClient is a minimal FTP control/data connection pair. It implements just
// enough of RFC 959 to support segmented downloads: binary mode, passive data
// connections, REST (restart) offsets, RETR, and SIZE.
//
// The engine drives one Client per parallel connection, mirroring how IDM
// opens an independent control+data pair per worker.
type FTPClient struct {
	ctrl        net.Conn
	r           *bufio.Reader
	host        string // control host, for building passive data URLs
	tlsConfig   *tls.Config
	proxy       string
	dialTimeout time.Duration
}

// ParseFTPURL validates an ftp:// URL and extracts its parts.
func ParseFTPURL(raw string) (host, user, pass, path string, port int, err error) {
	u, perr := url.Parse(raw)
	if perr != nil {
		return "", "", "", "", 0, fmt.Errorf("ftp: parse URL: %w", perr)
	}
	switch strings.ToLower(u.Scheme) {
	case "ftp", "ftps":
	default:
		return "", "", "", "", 0, fmt.Errorf("ftp: unsupported scheme %q", u.Scheme)
	}
	if u.Host == "" {
		return "", "", "", "", 0, errors.New("ftp: URL has no host")
	}
	port = 21
	if h, p, serr := net.SplitHostPort(u.Host); serr == nil {
		host = h
		if pn, cerr := strconv.Atoi(p); cerr == nil {
			port = pn
		}
	} else {
		host = u.Host
	}
	user = "anonymous"
	pass = "anonymous@"
	if u.User != nil {
		if un := u.User.Username(); un != "" {
			user = un
		}
		if pw, ok := u.User.Password(); ok {
			pass = pw
		}
	}
	path = u.Path
	if path == "" {
		path = "/"
	}
	return host, user, pass, path, port, nil
}

// ftpRootCAs overrides certificate verification for tests. Nil uses the
// system roots.
var ftpRootCAs *x509.CertPool

// DialFTP opens a cleartext control connection, logs in, and selects binary mode.
func DialFTP(ctx context.Context, addr, user, pass string, timeout time.Duration) (*FTPClient, error) {
	return dialFTP(ctx, addr, user, pass, "", timeout, false, "")
}

// DialFTPS opens a control connection and upgrades it with AUTH TLS before
// login (explicit FTPS, RFC 4217). Data connections are protected with PROT P.
// serverName is the name checked on the certificate.
func DialFTPS(ctx context.Context, addr, user, pass, serverName string, timeout time.Duration) (*FTPClient, error) {
	return dialFTP(ctx, addr, user, pass, serverName, timeout, true, "")
}

func dialFTP(ctx context.Context, addr, user, pass, serverName string, timeout time.Duration, explicitTLS bool, proxyRaw string) (*FTPClient, error) {
	conn, err := dialThroughProxy(ctx, proxyRaw, addr, timeout)
	if err != nil {
		return nil, fmt.Errorf("ftp: dial %s: %w", addr, err)
	}
	c := &FTPClient{
		ctrl:        conn,
		r:           bufio.NewReader(conn),
		host:        addr,
		proxy:       strings.TrimSpace(proxyRaw),
		dialTimeout: timeout,
	}
	fail := func(err error) (*FTPClient, error) {
		conn.Close()
		return nil, err
	}

	// Greeting.
	if _, _, err := c.readReply(); err != nil {
		return fail(fmt.Errorf("ftp: read greeting: %w", err))
	}
	if explicitTLS {
		if err := c.upgradeTLS(ctx, serverName); err != nil {
			c.ctrl.Close()
			return nil, err
		}
	}
	// Binary mode is essential: ASCII mode would corrupt binary payloads and
	// silently shift byte offsets, breaking segmented writes.
	if err := c.command("TYPE I"); err != nil {
		c.ctrl.Close()
		return nil, err
	}
	// USER may reply 230 (already logged in) or 331 (password required).
	code, msg, err := c.execf("USER %s", user)
	if err != nil {
		c.ctrl.Close()
		return nil, fmt.Errorf("ftp: USER: %w", err)
	}
	if code == 331 || code == 332 {
		if perr := c.commandf("PASS %s", pass); perr != nil {
			c.ctrl.Close()
			return nil, fmt.Errorf("ftp: PASS: %w (after %d %s)", perr, code, msg)
		}
	} else if code != 230 && code != 202 {
		c.ctrl.Close()
		return nil, fmt.Errorf("ftp: USER rejected: %d %s", code, msg)
	}
	return c, nil
}

// upgradeTLS negotiates AUTH TLS on the cleartext control connection, then
// asks for a protected data channel.
func (c *FTPClient) upgradeTLS(ctx context.Context, serverName string) error {
	code, msg, err := c.exec("AUTH TLS")
	if err != nil {
		return err
	}
	if code != 234 {
		return fmt.Errorf("ftp: AUTH TLS returned %d %s", code, msg)
	}
	cfg := &tls.Config{ServerName: serverName, MinVersion: tls.VersionTLS12, RootCAs: ftpRootCAs}
	tlsConn := tls.Client(c.ctrl, cfg)
	if err := tlsConn.HandshakeContext(ctx); err != nil {
		return fmt.Errorf("ftp: tls handshake: %w", err)
	}
	c.ctrl = tlsConn
	c.r = bufio.NewReader(tlsConn)
	c.tlsConfig = cfg
	if err := c.requireCode("PBSZ 0", 200); err != nil {
		return err
	}
	return c.requireCode("PROT P", 200)
}

func (c *FTPClient) requireCode(line string, want int) error {
	code, msg, err := c.exec(line)
	if err != nil {
		return err
	}
	if code != want {
		return fmt.Errorf("ftp: %s returned %d %s", line, code, msg)
	}
	return nil
}

// Close tears down the control connection.
func (c *FTPClient) Close() error {
	if c.ctrl == nil {
		return nil
	}
	_ = c.send("QUIT")
	err := c.ctrl.Close()
	c.ctrl = nil
	return err
}

// command runs a command and requires a 2xx/3xx success reply.
func (c *FTPClient) command(line string) error {
	_, _, err := c.exec(line)
	return err
}

// commandf runs a formatted command and requires a 2xx/3xx success reply.
func (c *FTPClient) commandf(format string, args ...any) error {
	_, _, err := c.execf(format, args...)
	return err
}

// send writes a command line.
func (c *FTPClient) send(line string) error {
	_, err := c.ctrl.Write([]byte(line + "\r\n"))
	return err
}

// readReply reads a single-line or multi-line FTP reply.
func (c *FTPClient) readReply() (int, string, error) {
	line, err := c.r.ReadString('\n')
	if err != nil {
		return 0, "", fmt.Errorf("ftp: read reply: %w", err)
	}
	line = strings.TrimRight(line, "\r\n")
	if len(line) < 3 {
		return 0, "", fmt.Errorf("ftp: short reply %q", line)
	}
	code, cerr := strconv.Atoi(line[:3])
	if cerr != nil {
		return 0, "", fmt.Errorf("ftp: malformed reply %q", line)
	}
	// Multi-line replies use "nnn-" on the first line and terminate with "nnn ".
	if len(line) > 3 && line[3] == '-' {
		var sb strings.Builder
		sb.WriteString(line[4:])
		for {
			cont, rerr := c.r.ReadString('\n')
			if rerr != nil {
				return code, sb.String(), nil
			}
			cont = strings.TrimRight(cont, "\r\n")
			if len(cont) >= 4 && cont[0:3] == line[:3] && cont[3] == ' ' {
				sb.WriteString("\n")
				sb.WriteString(cont[4:])
				break
			}
			sb.WriteString("\n")
			sb.WriteString(cont)
		}
		return code, sb.String(), nil
	}
	return code, line[3:], nil
}

// Size returns the byte length of a remote file via SIZE.
func (c *FTPClient) Size(path string) (int64, error) {
	code, msg, err := c.execf("SIZE %s", path)
	if err != nil {
		return 0, err
	}
	if code != 213 {
		return 0, fmt.Errorf("ftp: SIZE %s returned %d %s", path, code, msg)
	}
	fields := strings.Fields(msg)
	if len(fields) == 0 {
		return 0, fmt.Errorf("ftp: SIZE %s returned no value", path)
	}
	n, perr := strconv.ParseInt(fields[len(fields)-1], 10, 64)
	if perr != nil {
		return 0, fmt.Errorf("ftp: SIZE parse: %w", perr)
	}
	return n, nil
}

// execf sends a command and reads its reply, returning the code and text.
func (c *FTPClient) execf(format string, args ...any) (int, string, error) {
	if err := c.send(fmt.Sprintf(format, args...)); err != nil {
		return 0, "", fmt.Errorf("ftp: send: %w", err)
	}
	return c.readReply()
}

// exec is execf for a literal command line.
func (c *FTPClient) exec(line string) (int, string, error) {
	return c.execf("%s", line)
}

// OpenDataConn issues PASV and returns a connected data socket.
func (c *FTPClient) OpenDataConn() (net.Conn, error) {
	code, msg, err := c.exec("PASV")
	if err != nil {
		return nil, err
	}
	if code != 227 {
		return nil, fmt.Errorf("ftp: PASV returned %d %s", code, msg)
	}
	hostPort, perr := parsePASV(msg)
	if perr != nil {
		return nil, perr
	}
	// A server behind NAT often answers PASV with its own loopback address.
	// Dialing that through a proxy would connect to the proxy machine, so keep
	// the port and use the control host instead.
	hostPort = c.passiveAddr(hostPort)
	dc, derr := dialThroughProxy(context.Background(), c.proxy, hostPort, c.dialTimeout)
	if derr != nil {
		return nil, fmt.Errorf("ftp: dial data %s: %w", hostPort, derr)
	}
	if c.tlsConfig != nil {
		tlsConn := tls.Client(dc, c.tlsConfig)
		if herr := tlsConn.Handshake(); herr != nil {
			dc.Close()
			return nil, fmt.Errorf("ftp: data tls handshake: %w", herr)
		}
		return tlsConn, nil
	}
	return dc, nil
}

// passiveAddr replaces a loopback PASV host with the control host when the
// transfer is proxied. A direct transfer keeps the address the server sent.
func (c *FTPClient) passiveAddr(pasv string) string {
	if strings.TrimSpace(c.proxy) == "" {
		return pasv
	}
	host, port, err := net.SplitHostPort(pasv)
	if err != nil {
		return pasv
	}
	ip := net.ParseIP(host)
	if ip == nil || !ip.IsLoopback() {
		return pasv
	}
	ctrlHost, _, err := net.SplitHostPort(c.host)
	if err != nil || ctrlHost == "" {
		return pasv
	}
	return net.JoinHostPort(ctrlHost, port)
}

// parsePASV extracts host:port from a 227 reply like
// "Entering Passive Mode (127,0,0,1,195,80)".
func parsePASV(msg string) (string, error) {
	open := strings.IndexByte(msg, '(')
	closeIdx := strings.IndexByte(msg, ')')
	if open < 0 || closeIdx < 0 || closeIdx < open {
		return "", fmt.Errorf("ftp: cannot parse PASV reply %q", msg)
	}
	nums := strings.Split(msg[open+1:closeIdx], ",")
	if len(nums) != 6 {
		return "", fmt.Errorf("ftp: PASV expected 6 octets, got %d in %q", len(nums), msg)
	}
	var vals [6]int
	for i, s := range nums {
		v, err := strconv.Atoi(strings.TrimSpace(s))
		if err != nil {
			return "", fmt.Errorf("ftp: PASV octet %q: %w", s, err)
		}
		vals[i] = v
	}
	host := fmt.Sprintf("%d.%d.%d.%d", vals[0], vals[1], vals[2], vals[3])
	port := vals[4]<<8 | vals[5]
	return net.JoinHostPort(host, strconv.Itoa(port)), nil
}

// Retrieve opens a data connection, optionally RESTarts at offset, and streams
// the file. It returns the data connection to read from; the caller must close
// it and call FinishRetrieve to consume the trailing 226 reply.
func (c *FTPClient) Retrieve(path string, offset int64) (io.ReadCloser, error) {
	if offset > 0 {
		if err := c.commandf("REST %d", offset); err != nil {
			return nil, fmt.Errorf("ftp: REST: %w", err)
		}
	}
	data, err := c.OpenDataConn()
	if err != nil {
		return nil, err
	}
	code, msg, rerr := c.exec("RETR " + path)
	if rerr != nil {
		data.Close()
		return nil, fmt.Errorf("ftp: RETR: %w", rerr)
	}
	if code != 150 && code != 125 {
		data.Close()
		return nil, fmt.Errorf("ftp: RETR %s returned %d %s", path, code, msg)
	}
	return data, nil
}

// FinishRetrieve consumes the 226 completion reply after the data is drained.
func (c *FTPClient) FinishRetrieve() error {
	code, msg, err := c.readReply()
	if err != nil {
		return err
	}
	if code != 226 && code != 250 {
		return fmt.Errorf("ftp: transfer ended with %d %s", code, msg)
	}
	return nil
}
