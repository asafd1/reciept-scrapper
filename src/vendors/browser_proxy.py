"""Loopback SOCKS5 proxy for Chromium and its cookie-aware HTTP client."""
import socket
from contextlib import contextmanager
from select import select
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Thread

from .network import connect_public, validate_target


class _BrowserProxyHandler(BaseRequestHandler):
    def _read(self, size):
        data = bytearray()
        while len(data) < size:
            chunk = self.request.recv(size - len(data))
            if not chunk:
                raise EOFError
            data.extend(chunk)
        return data

    def handle(self):
        timeout = self.server.timeout
        self.request.settimeout(timeout)
        try:
            version, methods = self._read(2)
            if version != 5 or 0 not in self._read(methods):
                self.request.sendall(b"\x05\xff")
                return
            self.request.sendall(b"\x05\x00")
            try:
                host, port = self._target()
            except ValueError:
                self._reply(2)
                return
            replied = False
            try:
                validate_target(host, port, self.server.allowed_hosts)
                prefix = b""
                if self.server.require_https:
                    # SOCKS has no URL scheme, and Chromium can follow redirects
                    # without invoking its route handler. Wait for a TLS hello
                    # before dialing, including when HTTP targets port 443.
                    self._reply(0)
                    replied = True
                    prefix = self._read_tls_hello_prefix()
                upstream = connect_public(host, port, timeout)
            except (ValueError, OSError):
                self.server.on_blocked(host)
                if not replied:
                    self._reply(2)
                return
            with upstream:
                if replied:
                    upstream.sendall(prefix)
                else:
                    self._reply(0)
                self._relay(upstream, timeout)
        except (EOFError, OSError):
            return

    def _target(self):
        version, command, reserved, kind = self._read(4)
        if (version, command, reserved) != (5, 1, 0):
            raise ValueError("Only SOCKS5 TCP connections are supported")
        if kind == 1:
            host = socket.inet_ntop(socket.AF_INET, self._read(4))
        elif kind == 3:
            host = self._read(self._read(1)[0]).decode("ascii")
            if not host or "\0" in host:
                raise ValueError("Invalid SOCKS5 hostname")
        elif kind == 4:
            host = socket.inet_ntop(socket.AF_INET6, self._read(16))
        else:
            raise ValueError("Unsupported SOCKS5 address type")
        return host, int.from_bytes(self._read(2), "big")

    def _reply(self, status):
        # The client only needs the status. There is no listening peer socket.
        self.request.sendall(bytes((5, status, 0, 1, 0, 0, 0, 0, 0, 0)))

    def _read_tls_hello_prefix(self):
        record_type, major, minor, length_high, length_low = header = self._read(5)
        if (record_type != 22 or major != 3 or minor > 3
                or not 1 <= (length_high << 8 | length_low) <= 16384):
            raise ValueError("Browser proxy requires TLS")
        handshake_type = self._read(1)
        if handshake_type != b"\x01":  # ClientHello
            raise ValueError("Browser proxy requires a TLS ClientHello")
        return header + handshake_type

    def _relay(self, upstream, timeout):
        peers = {self.request: upstream, upstream: self.request}
        readers = set(peers)
        while readers:
            ready, _, _ = select(list(readers), [], [], timeout)
            if not ready:
                return
            for source in ready:
                data = source.recv(65536)
                if data:
                    peers[source].sendall(data)
                else:
                    readers.remove(source)
                    peers[source].shutdown(socket.SHUT_WR)


class _BrowserProxy(ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 64


@contextmanager
def browser_proxy(allowed_hosts: list[str], timeout: int, on_blocked, *, require_https: bool = False):
    with _BrowserProxy(("127.0.0.1", 0), _BrowserProxyHandler) as server:
        server.allowed_hosts = allowed_hosts
        server.timeout = timeout
        server.on_blocked = on_blocked
        server.require_https = require_https
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        try:
            yield f"socks5://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            thread.join()
