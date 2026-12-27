"""
Connecting to a provider address gives up after CONNECT_TIMEOUT_S (0.8.0), so a
dead address costs seconds instead of the operating system's limit, while a
connected server may still take the client's full timeout to reply.

A local HTTP server stands in for a provider; no external network.
"""

import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import groundtrack.download as gd


class _Handler(BaseHTTPRequestHandler):
    delay_s = 0.0

    def do_GET(self):
        time.sleep(self.delay_s)
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    _Handler.delay_s = 0.0


def _opener():
    return urllib.request.build_opener(gd._LimitedHTTPHandler(), gd._LimitedHTTPSHandler())


def test_dead_address_falls_back_to_a_working_one(server, monkeypatch):
    monkeypatch.setattr(gd, "CONNECT_TIMEOUT_S", 0.5)
    port = server.server_address[1]
    real_getaddrinfo, real_socket = socket.getaddrinfo, socket.socket
    dead = ("192.0.2.1", port)               # TEST-NET-1: documentation address, never used for real

    def getaddrinfo(host, p, *a, **k):
        if host == "provider.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", dead),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        return real_getaddrinfo(host, p, *a, **k)

    attempts = []

    class RecordingSocket(real_socket):
        def connect(self, address):
            attempts.append(address[0])
            if address == dead:
                time.sleep(self.gettimeout())
                raise socket.timeout("timed out")
            return super().connect(address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "socket", RecordingSocket)

    monkeypatch.setattr(gd, "_PREFERRED_ADDRESS", {})
    t = time.perf_counter()
    body = _opener().open(f"http://provider.test:{port}/", timeout=120).read()
    elapsed = time.perf_counter() - t

    assert body == b"ok"
    assert attempts == ["192.0.2.1", "127.0.0.1"]
    assert 0.5 <= elapsed < 3.0

    # The next connection goes straight to the address that worked.
    attempts.clear()
    t = time.perf_counter()
    assert _opener().open(f"http://provider.test:{port}/", timeout=120).read() == b"ok"
    assert attempts == ["127.0.0.1"]
    assert time.perf_counter() - t < 0.5


def test_slow_reply_is_not_cut_off_by_the_connect_limit(server, monkeypatch):
    monkeypatch.setattr(gd, "CONNECT_TIMEOUT_S", 0.3)
    _Handler.delay_s = 1.2
    port = server.server_address[1]

    t = time.perf_counter()
    body = _opener().open(f"http://127.0.0.1:{port}/", timeout=10).read()

    assert body == b"ok"
    assert time.perf_counter() - t >= 1.2


def test_reads_keep_the_clients_own_timeout(monkeypatch):
    """Both connection classes (HTTPS included) connect with the limit, then read with the client's timeout."""
    seen = []

    class FakeSock:
        def settimeout(self, t):
            seen.append(("read", t))

    def open_socket(address, source_address=None):
        seen.append(("connect", address))
        return FakeSock()

    monkeypatch.setattr(gd, "_open_socket", open_socket)
    for cls in (gd._LimitedHTTPConnection, gd._LimitedHTTPSConnection):
        seen.clear()
        conn = cls("provider.test", timeout=120)
        conn._create_connection(("provider.test", 443), conn.timeout, None)
        assert seen == [("connect", ("provider.test", 443)), ("read", 120)]


def test_new_client_installs_the_limit_before_discovering_services(monkeypatch):
    order = []

    class FakeOpener:
        def add_handler(self, h):
            order.append(type(h).__name__)

    class FakeClient:
        def __init__(self, name, _discover_services=True):
            assert _discover_services is False
            self._url_opener = FakeOpener()

        def _discover_services(self):
            order.append("discover")

    monkeypatch.setattr(gd, "Client", FakeClient)
    gd._new_client("ANY")
    assert order == ["_LimitedHTTPHandler", "_LimitedHTTPSHandler", "discover"]


def test_real_obspy_client_uses_the_limited_handlers(server, monkeypatch):
    """A real ObsPy Client built by _new_client sends its requests through the limited handlers."""
    from obspy.clients.fdsn import Client as ObspyClient
    monkeypatch.setattr(ObspyClient, "_discover_services", lambda self: None)   # the stand-in server has no WADLs
    port = server.server_address[1]
    client = gd._new_client(f"http://127.0.0.1:{port}")
    handlers = {type(h).__name__ for h in client._url_opener.handlers}
    assert {"_LimitedHTTPHandler", "_LimitedHTTPSHandler"} <= handlers
    assert client._url_opener.handle_open["http"][0].__class__ is gd._LimitedHTTPHandler


def test_preferred_address_is_dropped_when_it_stops_answering(server, monkeypatch):
    monkeypatch.setattr(gd, "CONNECT_TIMEOUT_S", 0.3)
    port = server.server_address[1]
    gone = ("192.0.2.2", port)
    monkeypatch.setattr(gd, "_PREFERRED_ADDRESS",
                        {("provider.test", port): (socket.AF_INET, socket.SOCK_STREAM, 6, gone)})
    real_getaddrinfo, real_socket = socket.getaddrinfo, socket.socket

    def getaddrinfo(host, p, *a, **k):
        if host == "provider.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        return real_getaddrinfo(host, p, *a, **k)

    class S(real_socket):
        def connect(self, address):
            if address == gone:
                time.sleep(self.gettimeout())
                raise socket.timeout("timed out")
            return super().connect(address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "socket", S)
    assert _opener().open(f"http://provider.test:{port}/", timeout=10).read() == b"ok"
    assert gd._PREFERRED_ADDRESS[("provider.test", port)][3] == ("127.0.0.1", port)
