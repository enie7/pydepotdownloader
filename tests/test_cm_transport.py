import struct

import gevent
import pytest
from gevent import socket as gsocket
from steam.core.connection import Connection
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, Ping, Request

from pydepotdownloader import cm_transport

# ---- proxy settings ------------------------------------------------------------------------


@pytest.fixture
def no_proxy_env(monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_no_proxy_configured(no_proxy_env):
    assert cm_transport.https_proxy_for("cmp1.steamserver.net") is None
    assert not cm_transport.wanted()
    assert cm_transport.wanted(force=True)


def test_https_proxy_from_env(no_proxy_env):
    no_proxy_env.setenv("https_proxy", "http://10.0.0.1:3128")
    assert cm_transport.https_proxy_for("cmp1.steamserver.net") == ("10.0.0.1", 3128)
    assert cm_transport.wanted()


def test_no_proxy_bypass(no_proxy_env):
    no_proxy_env.setenv("https_proxy", "http://10.0.0.1:3128")
    no_proxy_env.setenv("no_proxy", "steamserver.net")
    assert cm_transport.https_proxy_for("cmp1.steamserver.net") is None


# ---- CONNECT tunnel ------------------------------------------------------------------------


def fake_proxy(reply):
    """A one-shot proxy (a greenlet) that answers CONNECT with `reply`, then echoes."""
    server = gsocket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    seen = {}

    def serve():
        conn, _ = server.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(1024)
            seen["request"] = data
            conn.sendall(reply)
            if reply.startswith(b"HTTP/1.1 200"):
                conn.sendall(conn.recv(1024))
        server.close()

    gevent.spawn(serve)
    return server.getsockname(), seen


def test_open_tunnel_through_proxy():
    addr, seen = fake_proxy(b"HTTP/1.1 200 Connection established\r\n\r\n")
    sock = cm_transport.open_tunnel("cmp1.steamserver.net", 27018, addr, timeout=5)
    try:
        sock.sendall(b"ping")
        assert sock.recv(16) == b"ping"
    finally:
        sock.close()
    assert seen["request"].startswith(b"CONNECT cmp1.steamserver.net:27018 HTTP/1.1\r\n")


def test_open_tunnel_refused():
    addr, _ = fake_proxy(b"HTTP/1.1 403 Filtered\r\n\r\n")
    with pytest.raises(OSError, match="403"):
        cm_transport.open_tunnel("blocked.example", 443, addr, timeout=5)


# ---- CM list -------------------------------------------------------------------------------


def test_server_list_keeps_websocket_endpoints(monkeypatch):
    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "response": {
                    "serverlist": [
                        {"endpoint": "162.254.192.101:27017", "type": "netfilter"},
                        {"endpoint": "cmp1-fra1.steamserver.net:27021", "type": "websockets"},
                        {"endpoint": "cmp2-sea1.steamserver.net:443", "type": "websockets"},
                    ],
                    "success": True,
                }
            }

    monkeypatch.setattr(cm_transport.requests, "get", lambda *a, **k: Resp())
    servers = cm_transport.WebSocketCMServerList()
    assert servers.bootstrap_from_webapi()
    assert sorted(servers.list) == [("cmp1-fra1.steamserver.net", 27021), ("cmp2-sea1.steamserver.net", 443)]


# ---- framing -------------------------------------------------------------------------------


class FakeSocket:
    def __init__(self):
        self.sent = b""

    def sendall(self, data):
        self.sent += data

    def pending(self):
        return 0

    def close(self):
        pass


def connected_pair():
    """A WebSocketConnection after a real wsproto handshake with a wsproto server."""
    client, server = WSConnection(ConnectionType.CLIENT), WSConnection(ConnectionType.SERVER)
    server.receive_data(client.send(Request(host="cm.example", target="/cmsocket/")))
    assert any(isinstance(e, Request) for e in server.events())
    client.receive_data(server.send(AcceptConnection()))
    assert any(isinstance(e, AcceptConnection) for e in client.events())
    conn = cm_transport.WebSocketConnection()
    conn.socket, conn.ws = FakeSocket(), client
    conn.event_connected.set()
    return conn, server


def test_outgoing_message_is_one_frame_without_vt01_header():
    conn, server = connected_pair()
    message = b"\x01\x02steam-message"
    conn._write_data(struct.pack(Connection.FMT, len(message), Connection.MAGIC) + message)
    server.receive_data(conn.socket.sent)
    assert [e.data for e in server.events() if isinstance(e, BytesMessage)] == [message]


def test_incoming_frames_are_queued_and_pings_answered():
    conn, server = connected_pair()
    conn._readbuf = server.send(BytesMessage(data=b"first")) + server.send(Ping(payload=b"p"))
    conn._readbuf += server.send(BytesMessage(data=b"sec", message_finished=False))
    conn._readbuf += server.send(BytesMessage(data=b"ond"))
    conn._read_packets()
    assert [conn.recv_queue.get_nowait(), conn.recv_queue.get_nowait()] == [b"first", b"second"]
    server.receive_data(conn.socket.sent)
    assert any(e.__class__.__name__ == "Pong" for e in server.events())


def test_close_frame_disconnects():
    conn, server = connected_pair()
    conn._readbuf = server.send(CloseConnection(code=1000))
    conn._read_packets()
    assert conn.ws is None and not conn.event_connected.is_set()
