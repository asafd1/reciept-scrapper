"""Network boundaries for browser and HTTP recipes (no local/private targets)."""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import requests


class UnapprovedHost(ValueError):
    def __init__(self, host: str):
        self.host = host
        super().__init__(f"Host is outside approved vendor scope: {host}")


class _ManualRedirectSession(requests.Session):
    def get_redirect_target(self, response: requests.Response) -> None:
        # Requests otherwise reads the redirect body to prepare Response.next,
        # even when allow_redirects=False and stream=True.
        return None


def check_url(url: str, allowed_hosts: list[str]) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not host or parts.username is not None:
        raise ValueError("Only HTTP(S) URLs without embedded credentials are allowed")
    if parts.port not in {None, 80, 443}:
        raise ValueError("Only standard HTTP(S) ports are allowed")
    if not any(host == h.lower() or (
        h.startswith("*.") and host.endswith(h[1:].lower()) and host != h[2:].lower()
    ) for h in allowed_hosts):
        raise UnapprovedHost(host)
    addresses = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError(f"Non-public network address blocked: {host}")
    return url


def download_pdf(url: str, headers: dict, allowed_hosts: list[str], timeout: int, max_bytes: int) -> bytes:
    # Redirect targets must pass the same checks as the initial URL.
    with _ManualRedirectSession() as session:
        session.trust_env = False
        headers = {key: value for key, value in headers.items() if key.lower() not in {"host", "accept-encoding"}}
        # Keep decompression from expanding an oversized body before the byte check.
        headers["Accept-Encoding"] = "identity"
        for _ in range(6):
            request = session.prepare_request(requests.Request("GET", url, headers=headers))
            check_url(request.url, allowed_hosts)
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


def download_script(url: str, allowed_hosts: list[str], timeout: int, max_bytes=4 * 1024 * 1024) -> str:
    """Read observed public app code as data, with bounded redirects and size."""
    with requests.Session() as session:
        for _ in range(6):
            check_url(url, allowed_hosts)
            with session.get(url, timeout=timeout, allow_redirects=False, stream=True) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["Location"])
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
