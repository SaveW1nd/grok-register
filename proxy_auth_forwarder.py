from __future__ import annotations

import base64
import select
import socket
import socketserver
import threading
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote, urlsplit


@dataclass
class UpstreamProxy:
    scheme: str
    host: str
    port: int
    username: str
    password: str

    @property
    def auth_header(self) -> str:
        raw = f"{self.username}:{self.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")


def parse_upstream_proxy(proxy_url: str) -> Optional[UpstreamProxy]:
    raw = str(proxy_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw

    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"}:
        return None
    if not parsed.hostname or parsed.port is None:
        return None
    if parsed.username is None or parsed.password is None:
        return None

    return UpstreamProxy(
        scheme=parsed.scheme,
        host=parsed.hostname,
        port=int(parsed.port),
        username=unquote(parsed.username),
        password=unquote(parsed.password),
    )


class _ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        upstream: UpstreamProxy = self.server.upstream_proxy  # type: ignore[attr-defined]
        client = self.request
        client.settimeout(30)

        try:
            initial = self._read_until(client, b"\r\n\r\n")
            if not initial:
                return
            first_line = initial.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
            parts = first_line.split()
            if len(parts) < 3:
                return

            method = parts[0].upper()
            if method == "CONNECT":
                self._handle_connect(client, upstream, parts[1])
            else:
                self._handle_http(client, upstream, initial)
        except Exception:
            return

    @staticmethod
    def _read_until(sock: socket.socket, marker: bytes, max_bytes: int = 65536) -> bytes:
        data = b""
        while marker not in data and len(data) < max_bytes:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        return data

    @staticmethod
    def _connect_upstream(upstream: UpstreamProxy) -> socket.socket:
        s = socket.create_connection((upstream.host, upstream.port), timeout=30)
        s.settimeout(30)
        return s

    def _handle_connect(self, client: socket.socket, upstream: UpstreamProxy, target: str) -> None:
        remote = self._connect_upstream(upstream)
        try:
            request = (
                f"CONNECT {target} HTTP/1.1\r\n"
                f"Host: {target}\r\n"
                f"Proxy-Authorization: {upstream.auth_header}\r\n"
                "Proxy-Connection: Keep-Alive\r\n"
                "\r\n"
            ).encode("latin1")
            remote.sendall(request)
            response = self._read_until(remote, b"\r\n\r\n")
            if response:
                client.sendall(response)
            first_line = response.split(b"\r\n", 1)[0] if response else b""
            if b" 200 " not in first_line:
                return
            self._tunnel(client, remote)
        finally:
            try:
                remote.close()
            except Exception:
                pass

    def _handle_http(self, client: socket.socket, upstream: UpstreamProxy, initial: bytes) -> None:
        remote = self._connect_upstream(upstream)
        try:
            if b"\r\n\r\n" in initial:
                head, rest = initial.split(b"\r\n\r\n", 1)
                lines = head.split(b"\r\n")
                filtered = [
                    line for line in lines if not line.lower().startswith(b"proxy-authorization:")
                ]
                filtered.append(f"Proxy-Authorization: {upstream.auth_header}".encode("latin1"))
                initial = b"\r\n".join(filtered) + b"\r\n\r\n" + rest
            remote.sendall(initial)
            self._tunnel(client, remote)
        finally:
            try:
                remote.close()
            except Exception:
                pass

    @staticmethod
    def _tunnel(left: socket.socket, right: socket.socket) -> None:
        sockets = [left, right]
        for s in sockets:
            s.setblocking(False)

        while True:
            readable, _, exceptional = select.select(sockets, [], sockets, 30)
            if exceptional or not readable:
                return
            for src in readable:
                try:
                    chunk = src.recv(16384)
                except Exception:
                    return
                if not chunk:
                    return
                dst = right if src is left else left
                try:
                    dst.sendall(chunk)
                except Exception:
                    return


class ProxyAuthForwarder:
    def __init__(self, upstream: UpstreamProxy) -> None:
        self.upstream = upstream
        self._server: Optional[_ThreadingTCPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.local_port: Optional[int] = None

    @property
    def proxy_url(self) -> str:
        if self.local_port is None:
            raise RuntimeError("proxy forwarder is not started")
        return f"http://127.0.0.1:{self.local_port}"

    def start(self) -> "ProxyAuthForwarder":
        server = _ThreadingTCPServer(("127.0.0.1", 0), _ProxyHandler)
        server.upstream_proxy = self.upstream  # type: ignore[attr-defined]
        self._server = server
        self.local_port = int(server.server_address[1])
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        self._thread = None
        self.local_port = None


def start_proxy_auth_forwarder(proxy_url: str) -> Optional[ProxyAuthForwarder]:
    upstream = parse_upstream_proxy(proxy_url)
    if upstream is None:
        return None
    return ProxyAuthForwarder(upstream).start()
