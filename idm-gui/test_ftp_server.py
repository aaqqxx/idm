"""A minimal in-process FTP server used by the FTP engine tests.

It implements the subset of RFC 959 that ``ftplib`` exercises: USER, PASS,
TYPE, PASV, SIZE, REST, RETR, QUIT and NOOP. Faults can be injected so retry
and resume behaviour is deterministic.

The server speaks passive mode only, which is what ``ftplib`` uses by default.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Optional


class FTPTestServer:
    """Serves one file over FTP, with optional injected faults."""

    def __init__(
        self,
        payload: bytes,
        user: str = "user",
        password: str = "secret",
        path: str = "/pub/file.bin",
    ):
        self.payload = payload
        self.user = user
        self.password = password
        self.path = path

        # Counters for assertions.
        self.rest_calls = 0
        self.retr_calls = 0
        self.pasv_calls = 0
        self.type_i_calls = 0
        self.max_concurrent_retr = 0

        # Fault injection.
        self.fail_retr = 0          # fail this many RETR commands outright
        self.truncate_after = 0     # cut the data stream after N bytes
        self.refuse_login = False
        self.throttle = 0           # bytes to send per chunk (0 = no limit)
        self.chunk_delay = 0.0     # seconds to pause between chunks
        self.mdtm = "20260101000000"  # modification marker; tests can change it
        self.supports_mdtm = True

        self._lock = threading.Lock()
        self._active_retr = 0

        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self._listener.settimeout(0.5)
        self.port = self._listener.getsockname()[1]
        self.host = "127.0.0.1"

        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        for thread in self._threads:
            thread.join(timeout=2)

    def url(self, user=None, password=None) -> str:
        u = self.user if user is None else user
        p = self.password if password is None else password
        return f"ftp://{u}:{p}@{self.host}:{self.port}{self.path}"

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            thread = threading.Thread(target=self._handle, args=(conn,), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _handle(self, conn: socket.socket) -> None:
        reader = conn.makefile("rb", buffering=0)
        data_listener: Optional[socket.socket] = None
        rest_offset = 0
        authed = False
        try:
            self._send(conn, "220 test FTP ready")
            while True:
                line = reader.readline()
                if not line:
                    return
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                verb, _, arg = text.partition(" ")
                verb = verb.upper()

                if verb == "USER":
                    if arg == self.user and not self.refuse_login:
                        self._send(conn, "331 need password")
                    else:
                        self._send(conn, "530 unknown user")
                elif verb == "PASS":
                    if arg == self.password and not self.refuse_login:
                        authed = True
                        self._send(conn, "230 logged in")
                    else:
                        self._send(conn, "530 bad password")
                elif verb == "TYPE":
                    if arg.upper() == "I":
                        self.type_i_calls += 1
                        self._send(conn, "200 binary")
                    else:
                        self._send(conn, "504 only binary supported")
                elif verb == "PASV":
                    if not authed:
                        self._send(conn, "530 not logged in")
                        continue
                    if data_listener is not None:
                        data_listener.close()
                    data_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    data_listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    data_listener.bind(("127.0.0.1", 0))
                    data_listener.listen(1)
                    data_listener.settimeout(10)
                    port = data_listener.getsockname()[1]
                    self.pasv_calls += 1
                    self._send(
                        conn,
                        f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 0xFF})",
                    )
                elif verb == "SIZE":
                    if not authed:
                        self._send(conn, "530 not logged in")
                        continue
                    self._send(conn, f"213 {len(self.payload)}")
                elif verb == "MDTM":
                    if not authed:
                        self._send(conn, "530 not logged in")
                        continue
                    if not self.supports_mdtm:
                        self._send(conn, "502 command not implemented")
                    else:
                        self._send(conn, f"213 {self.mdtm}")
                elif verb == "REST":
                    try:
                        rest_offset = int(arg)
                    except ValueError:
                        self._send(conn, "501 bad offset")
                        continue
                    self.rest_calls += 1
                    self._send(conn, f"350 restarting at {rest_offset}")
                elif verb == "RETR":
                    if not authed:
                        self._send(conn, "530 not logged in")
                        continue
                    if data_listener is None:
                        self._send(conn, "425 use PASV first")
                        continue
                    self._handle_retr(conn, data_listener, rest_offset)
                    data_listener = None
                    rest_offset = 0
                elif verb == "QUIT":
                    self._send(conn, "221 bye")
                    return
                elif verb == "NOOP":
                    self._send(conn, "200 ok")
                else:
                    self._send(conn, "502 command not implemented")
        except (OSError, ValueError):
            pass
        finally:
            if data_listener is not None:
                try:
                    data_listener.close()
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    def _handle_retr(self, conn, listener, offset: int) -> None:
        with self._lock:
            self.retr_calls += 1
            if self.fail_retr > 0:
                self.fail_retr -= 1
                self._send(conn, "451 requested action aborted")
                listener.close()
                return
            self._active_retr += 1
            self.max_concurrent_retr = max(self.max_concurrent_retr, self._active_retr)

        self._send(conn, "150 opening data connection")
        try:
            data_conn, _ = listener.accept()
        except OSError:
            with self._lock:
                self._active_retr -= 1
            self._send(conn, "425 cannot open data connection")
            listener.close()
            return

        try:
            chunk = self.payload[offset:]
            limit = len(chunk)
            if self.truncate_after and self.truncate_after < limit:
                limit = self.truncate_after
                self.truncate_after = 0  # only truncate once
            if limit:
                if self.throttle:
                    # Send in small pieces with a pause, so a test can cancel
                    # while the transfer is genuinely in flight.
                    step = self.throttle
                    for start in range(0, limit, step):
                        data_conn.sendall(chunk[start : start + step])
                        if self.chunk_delay:
                            time.sleep(self.chunk_delay)
                else:
                    data_conn.sendall(chunk[:limit])
        except OSError:
            pass
        finally:
            try:
                data_conn.close()
            except OSError:
                pass
            listener.close()
            with self._lock:
                self._active_retr -= 1
            self._send(conn, "226 transfer complete")

    @staticmethod
    def _send(conn: socket.socket, text: str) -> None:
        try:
            conn.sendall((text + "\r\n").encode("utf-8"))
        except OSError:
            pass
