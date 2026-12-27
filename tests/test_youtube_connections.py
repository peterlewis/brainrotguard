"""How lookups connect to YouTube: the real yt-dlp with the app's options, against a local server."""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yt_dlp

import youtube.extractor as yt

DEAD_ADDRESS = "192.0.2.1"  # reserved for documentation, so nothing answers there


@pytest.fixture
def server():
    """A web server that keeps connections open, as YouTube's do, and counts them."""
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            self.server.connections += 1

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.connections = 0
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def dead_address_first(monkeypatch):
    """Give every name a dead address before its working one.

    Returns the seconds that each wait for the dead address would have taken.
    """
    waits = []
    connect = socket.socket.connect

    def getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                for address in (DEAD_ADDRESS, "127.0.0.1")]

    def connect_unless_dead(sock, address):
        if address[0] == DEAD_ADDRESS:
            waits.append(sock.gettimeout())
            raise TimeoutError("timed out")
        return connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect_unless_dead)
    return waits


def _read_pages(server, count):
    with yt_dlp.YoutubeDL(yt._ydl_opts()) as ydl:
        return [ydl.urlopen(f"http://youtube.test:{server.server_port}/{page}").read() for page in range(count)]


def test_a_dead_address_costs_one_wait_however_many_pages_are_read(server, dead_address_first):
    """Some channels take 28 requests. On a new connection each time, every one could meet the dead address."""
    assert _read_pages(server, 28) == [b"ok"] * 28

    assert server.connections == 1
    assert len(dead_address_first) == 1


@pytest.mark.parametrize("ydl_timeout, wait", [
    (30, 5),   # the default: even four waits, the most seen in one lookup, fit in the 30 seconds
    (60, 10),  # a longer limit, for a slow connection, gives each address longer too
    (12, 5),   # a short limit still leaves a slow address time to answer
])
def test_a_dead_address_is_given_up_long_before_the_lookup(
        server, dead_address_first, monkeypatch, ydl_timeout, wait):
    monkeypatch.setattr(yt, "_YDL_TIMEOUT", ydl_timeout)

    assert _read_pages(server, 1) == [b"ok"]

    assert dead_address_first == [wait]
