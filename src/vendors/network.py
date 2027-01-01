"""Network boundaries for browser and HTTP recipes (no local/private targets)."""
from __future__ import annotations

import ipaddress
import socket
import sys
from urllib.parse import urljoin, urlsplit

import requests
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError


class UnapprovedHost(ValueError):
    def __init__(self, host: str):
        self.host = host
        super().__init__(f"Host is outside approved vendor scope: {host}")


class _PublicConnection:
    def _new_conn(self):
        try:
            sock = connect_public(self._dns_host, self.port, self.timeout, self.socket_options)
        except socket.timeout as exc:
            raise ConnectTimeoutError(self, f"Connection to {self.host} timed out") from exc
        except OSError as exc:
            raise NewConnectionError(self, f"Failed to connect to {self.host}: {exc}") from exc
        sys.audit("http.client.connect", self, self.host, self.port)
        return sock


class _PublicHTTPConnection(_PublicConnection, HTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicConnection, HTTPSConnection):
    pass


class _PublicHTTPPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class _PublicAdapter(requests.adapters.HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _PublicHTTPPool, "https": _PublicHTTPSPool}


class _ManualRedirectSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.trust_env = False
        for prefix in ("http://", "https://"):
            self.mount(prefix, _PublicAdapter())

    def get_redirect_target(self, response: requests.Response) -> None:
        # Requests otherwise reads the redirect body to prepare Response.next,
        # even when allow_redirects=False and stream=True.
        return None


def bounded_request(session, method, url, timeout, maximum, **kwargs):
    with session.request(method, url, timeout=timeout, stream=True, allow_redirects=False,
                         headers={"Accept-Encoding": "identity"}, **kwargs) as response:
        if response.status_code != 200:
            raise ValueError("Unexpected report response status")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("Unexpected compressed report")
        data = bytearray()
        for chunk in response.iter_content(65536):
            if len(data) + len(chunk) > maximum:
                raise ValueError("Report exceeds size limit")
            data.extend(chunk)
        return bytes(data)


def validate_url(url: str, allowed_hosts: list[str], *, require_https: bool = False) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not host or parts.username is not None:
        raise ValueError("Only HTTP(S) URLs without embedded credentials are allowed")
    if require_https and parts.scheme != "https":
        raise ValueError("HTTP is blocked by vendors.require_https")
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    validate_target(host, port, allowed_hosts)
    return url


def validate_target(host: str, port: int, allowed_hosts: list[str]) -> None:
    if port not in {80, 443}:
        raise ValueError("Only standard HTTP(S) ports are allowed")
    host = host.lower()
    if not any(host == h.lower() or (
        h.startswith("*.") and host.endswith(h[1:].lower()) and host != h[2:].lower()
    ) for h in allowed_hosts):
        raise UnapprovedHost(host)


def _public_addresses(host: str, port: int):
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses or not all(
        family in {socket.AF_INET, socket.AF_INET6}
        and (family != socket.AF_INET6 or address[3] == 0)
        and _is_public(address[0])
        for family, _, _, _, address in addresses
    ):
        raise ValueError(f"Non-public network address blocked: {host}")
    return addresses


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id is not None:
            return False
        ip = ip.ipv4_mapped or ip
    return ip.is_global and not ip.is_multicast


def check_url(url: str, allowed_hosts: list[str]) -> str:
    """Preflight a candidate URL during discovery without opening a connection."""
    parts = urlsplit(validate_url(url, allowed_hosts))
    _public_addresses(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    return url


def connect_public(host: str, port: int, timeout: float, socket_options=()) -> socket.socket:
    # Connect directly to a sockaddr from the validated answer. The original
    # hostname remains available to HTTP and TLS without another DNS lookup.
    last_error = None
    for family, kind, proto, _, address in _public_addresses(host, port):
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            sock.settimeout(timeout)
            for option in socket_options or ():
                sock.setsockopt(*option)
            sock.connect(address)
            return sock
        except OSError as exc:
            last_error = exc
            if sock is not None:
                sock.close()
    raise last_error


def download_pdf(
    url: str, headers: dict, allowed_hosts: list[str], timeout: int, max_bytes: int, *, require_https: bool = False,
) -> bytes:
    # Redirect targets must pass the same checks as the initial URL.
    with _ManualRedirectSession() as session:
        headers = {key: value for key, value in headers.items() if key.lower() not in {"host", "accept-encoding"}}
        # Keep decompression from expanding an oversized body before the byte check.
        headers["Accept-Encoding"] = "identity"
        for _ in range(6):
            request = session.prepare_request(requests.Request("GET", url, headers=headers))
            validate_url(request.url, allowed_hosts, require_https=require_https)
            with session.send(request, timeout=timeout, allow_redirects=False, stream=True) as response:
                if response.is_redirect:
                    url = urljoin(request.url, response.headers["Location"])
                    strip_auth = session.should_strip_auth(request.url, url)
                    stripped = {"cookie", "authorization"} if strip_auth else {"cookie"}
                    headers = {key: value for key, value in headers.items() if key.lower() not in stripped}
                    continue
                response.raise_for_status()
                if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
                    raise ValueError("Unexpected compressed receipt response")
                chunks, size = [], 0
                for chunk in response.iter_content(65536):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("Receipt exceeds configured size limit")
                    chunks.append(chunk)
                data = b"".join(chunks)
                return decode_pdf(data, response.headers.get("Content-Type", ""), max_bytes)
        raise ValueError("Too many receipt redirects")


def download_script(
    url: str, allowed_hosts: list[str], timeout: int, max_bytes=4 * 1024 * 1024, *, require_https: bool = False,
) -> str:
    """Read observed public app code as data, with bounded redirects and size."""
    with _ManualRedirectSession() as session:
        for _ in range(6):
            request = session.prepare_request(requests.Request("GET", url))
            validate_url(request.url, allowed_hosts, require_https=require_https)
            with session.send(request, timeout=timeout, allow_redirects=False, stream=True) as response:
                if response.is_redirect:
                    url = urljoin(request.url, response.headers["Location"])
                    continue
                response.raise_for_status()
                chunks, size = [], 0
                for chunk in response.iter_content(65536):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("Script exceeds inspection size limit")
                    chunks.append(chunk)
                return b"".join(chunks).decode("utf-8", errors="replace")
        raise ValueError("Too many script redirects")


def decode_pdf(data: bytes, content_type: str, max_bytes: int) -> bytes:
    # Existing vendors sometimes wrap PDFs in JSON data URLs.
    if "json" in content_type:
        import base64
        import json
        payload = json.loads(data)
        if isinstance(payload, dict):
            for value in payload.values():
                if isinstance(value, str) and value.startswith("data:application/pdf;base64,"):
                    data = base64.b64decode(value.split(",", 1)[1], validate=True)
                    break
    return validate_pdf(data, max_bytes)


def validate_pdf(data: bytes, max_bytes: int) -> bytes:
    if not data or len(data) > max_bytes or not data.lstrip().startswith(b"%PDF-"):
        raise ValueError("Downloaded content is not a PDF or exceeds the size limit")
    return data
