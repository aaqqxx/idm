package download

import (
	"bufio"
	"fmt"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

// verboseFTP, when non-nil, receives every received command line for
// diagnosis. Tests set it to a buffered channel.
var verboseFTP chan<- string

// ftpTestServer is an in-process FTP server covering the commands the engine
// uses: USER/PASS/TYPE/PASV/SIZE/REST/RETR/QUIT. It supports injected faults so
// retry and resume behaviour can be tested deterministically.
type ftpTestServer struct {
	t        *testing.T
	ln       net.Listener
	payload  []byte
	path     string

	user string
	pass string

	mu sync.Mutex
	// restOffsets counts REST commands per connection to observe resume.
	retrieved atomic.Int64
	restUsed  atomic.Int64
	pasvCalls atomic.Int64

	// failRetr makes the next N RETR commands fail with 451, exercising the
	// retry path.
	failRetr atomic.Int64
	// truncateRetr closes the data connection after N bytes on the first RETR,
	// producing a mid-segment disconnect.
	truncateAt atomic.Int64
	stall      atomic.Bool
	wg         sync.WaitGroup
}

func newFTPTestServer(t *testing.T, payload []byte, user, pass string) *ftpTestServer {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	s := &ftpTestServer{
		t:       t,
		ln:      ln,
		payload: payload,
		path:    "/pub/file.bin",
		user:    user,
		pass:    pass,
	}
	s.wg.Add(1)
	go s.serve()
	t.Cleanup(s.Close)
	return s
}

func (s *ftpTestServer) Addr() string { return s.ln.Addr().String() }

func (s *ftpTestServer) URL() string {
	return fmt.Sprintf("ftp://%s:%s@%s%s", s.user, s.pass, s.Addr(), s.path)
}

func (s *ftpTestServer) Close() {
	_ = s.ln.Close()
	s.wg.Wait()
}

func (s *ftpTestServer) serve() {
	defer s.wg.Done()
	for {
		conn, err := s.ln.Accept()
		if err != nil {
			return
		}
		s.wg.Add(1)
		go func() {
			defer s.wg.Done()
			s.handle(conn)
		}()
	}
}

func (s *ftpTestServer) handle(conn net.Conn) {
	defer conn.Close()
	r := bufio.NewReader(conn)

	reply := func(format string, args ...any) {
		fmt.Fprintf(conn, format+"\r\n", args...)
	}
	reply("220 test FTP ready")

	var (
		authed    bool
		restOff   int64
		dataLn    net.Listener
		dataReady bool
	)
	// closeData is reached from both the command loop and the per-RETR data
	// goroutine, so listener state must be guarded.
	var dataMu sync.Mutex
	closeData := func() {
		dataMu.Lock()
		defer dataMu.Unlock()
		if dataLn != nil {
			_ = dataLn.Close()
			dataLn = nil
		}
		dataReady = false
	}
	defer closeData()

	for {
		line, err := r.ReadString('\n')
		if err != nil {
			return
		}
		line = strings.TrimRight(line, "\r\n")
		verb, arg, _ := strings.Cut(line, " ")
		verb = strings.ToUpper(verb)
		if verboseFTP != nil {
			verboseFTP <- line
		}

		switch verb {
		case "USER":
			if arg == s.user {
				reply("331 need password")
			} else {
				reply("530 unknown user")
			}
		case "PASS":
			if arg == s.pass {
				authed = true
				reply("230 logged in")
			} else {
				reply("530 bad password")
			}
		case "TYPE":
			if strings.EqualFold(arg, "I") {
				reply("200 binary")
			} else {
				reply("504 only binary supported")
			}
		case "PASV":
			if !authed {
				reply("530 not logged in")
				continue
			}
			closeData()
			var derr error
			dataLn, derr = net.Listen("tcp", "127.0.0.1:0")
			if derr != nil {
				reply("425 cannot open data connection")
				continue
			}
			p := dataLn.Addr().(*net.TCPAddr).Port
			s.pasvCalls.Add(1)
			// 227 (not 230) is the standard PASV reply; clients key off it.
			reply("227 Entering Passive Mode (%d,%d,%d,%d,%d,%d)",
				127, 0, 0, 1, p>>8, p&0xFF)
			dataReady = true

		case "SIZE":
			if !authed {
				reply("530 not logged in")
				continue
			}
			reply("213 %d", len(s.payload))

		case "REST":
			off, perr := strconv.ParseInt(arg, 10, 64)
			if perr != nil {
				reply("501 bad offset")
				continue
			}
			restOff = off
			s.restUsed.Add(1)
			reply("350 restarting at %d", off)

		case "RETR":
			if !authed {
				reply("530 not logged in")
				closeData()
				continue
			}
			if !dataReady || dataLn == nil {
				reply("425 use PASV first")
				continue
			}
			if s.failRetr.Load() > 0 {
				s.failRetr.Add(-1)
				closeData()
				reply("451 requested action aborted")
				continue
			}
			if s.stall.Load() {
				// Never open the data connection: the client must time out.
				closeData()
				reply("150 opening data connection")
				continue
			}

			off := restOff
			restOff = 0
			reply("150 opening data connection")

			// Accept the data connection on another goroutine: the control
			// loop must stay responsive.
			go func() {
				defer closeData()
				dc, aerr := dataLn.Accept()
				if aerr != nil {
					return
				}
				defer dc.Close()

				chunk := s.payload[off:]
				limit := int64(len(chunk))
				if cut := s.truncateAt.Load(); cut > 0 && cut < limit {
					limit = cut
					s.truncateAt.Store(0) // only truncate once
				}
				written, _ := dc.Write(chunk[:limit])
				if written > 0 {
					s.retrieved.Add(int64(written))
				}
				// 226 must be sent on the control connection after the data
				// stream closes.
				reply("226 transfer complete")
			}()

		case "QUIT":
			reply("221 bye")
			return

		case "NOOP":
			reply("200 ok")

		default:
			reply("502 command not implemented")
		}
	}
}

func (s *ftpTestServer) DataConns() int64 { return s.pasvCalls.Load() }
func (s *ftpTestServer) RestCalls() int64 { return s.restUsed.Load() }