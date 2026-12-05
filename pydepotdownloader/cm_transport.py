# This file is subject to the terms and conditions defined
# in file 'LICENSE', which is part of this source code package.

"""WebSocket transport to Steam's connection managers (CMs), optionally through an HTTP proxy.

The steam library only speaks raw TCP to CMs, by IP address on port 27017. Current Steam clients
use WebSockets instead: ``wss://<host>/cmsocket/``, one Steam message per binary frame, to the
hostname endpoints ``ISteamDirectory/GetCMListForConnect`` lists (``*.steamserver.net:443``).
That also works through an HTTPS proxy with a hostname allowlist (CONNECT host:443), which raw
TCP to IP addresses does not.

``configure(client)`` switches a ``SteamClient`` to this transport. It is used when ``-websocket``
is given, or automatically when an HTTPS proxy is configured (``HTTPS_PROXY``/``https_proxy``,
honouring ``NO_PROXY``), since everything else here goes through ``requests``, which uses the
proxy already.
"""

import logging
import urllib.parse
import urllib.request

import requests
from gevent import socket, ssl
from gevent.select import select as gselect
from steam.core.cm import CMServerList
from steam.core.connection import Connection
from steam.enums import EResult
from steam.enums.emsg import EMsg
from wsproto import ConnectionType, WSConnection
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Ping,
    RejectConnection,
    RejectData,
    Request,
    TextMessage,
)

LOG = logging.getLogger("CMWebSocket")
DIRECTORY_URL = "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/"
CONNECT_TIMEOUT = 15
_HEADER_SIZE = Connection.FMT_SIZE


def https_proxy_for(host):
    """(proxy_host, proxy_port) to reach host:443 through, or None for a direct connection."""
    proxy = urllib.request.getproxies().get("https")
    if not proxy or urllib.request.proxy_bypass(host):
        return None
    parsed = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
    if parsed.scheme not in ("http", ""):
        raise ValueError(f"only http:// proxies are supported for CONNECT, got {proxy!r}")
    return parsed.hostname, parsed.port or 8080


def open_tunnel(host, port, proxy, timeout=CONNECT_TIMEOUT):
    """A socket connected to host:port, through an HTTP CONNECT proxy when one is given."""
    if proxy is None:
        return socket.create_connection((host, port), timeout=timeout)
    sock = socket.create_connection(proxy, timeout=timeout)
    try:
        target = f"{host}:{port}"
        sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError(f"proxy closed the connection during CONNECT {target}")
            response += chunk
            if len(response) > 65536:
                raise OSError("proxy response too long")
        head, _, rest = response.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = status_line.split()
        if len(parts) < 2 or parts[1] != "200":
            raise OSError(f"proxy refused CONNECT {target}: {status_line}")
        if rest:
            # a proxy must not send tunnel data before we do; anything here is a protocol error
            raise OSError("unexpected data after the proxy's CONNECT response")
        return sock
    except BaseException:
        sock.close()
        raise


class WebSocketConnection(Connection):
    """steam.core.connection.Connection over a CM WebSocket.

    The base class frames outgoing messages as <length><VT01><message> and parses incoming
    bytes the same way; over WebSockets each binary frame is exactly one message, so the
    framing is stripped on the way out and frames are queued directly on the way in.
    """

    def __init__(self):
        super().__init__()
        self.ws = None
        self._fragments = []

    def _new_socket(self):
        self.socket = None
        self.ws = None
        self._fragments = []

    def _connect(self, server_addr):
        host, port = server_addr
        proxy = https_proxy_for(host)
        LOG.debug("connecting to wss://%s:%d/cmsocket/%s", host, port, f" via {proxy[0]}:{proxy[1]}" if proxy else "")
        raw = open_tunnel(host, port, proxy)
        try:
            tls = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            ws = WSConnection(ConnectionType.CLIENT)
            tls.sendall(ws.send(Request(host=host if port == 443 else f"{host}:{port}", target="/cmsocket/")))
            while True:
                data = tls.recv(65536)
                if not data:
                    raise OSError("connection closed during the WebSocket handshake")
                ws.receive_data(data)
                for event in ws.events():
                    if isinstance(event, AcceptConnection):
                        tls.settimeout(None)
                        self.socket, self.ws = tls, ws
                        return
                    if isinstance(event, (RejectConnection, RejectData)):
                        raise OSError(f"WebSocket handshake rejected by {host}")
        except BaseException:
            raw.close()
            raise

    def _read_data(self):
        try:
            data = self.socket.recv(65536)
            # TLS can hold decrypted bytes that select() doesn't see; take them now
            while data and self.socket.pending():
                data += self.socket.recv(self.socket.pending())
            return data
        except (OSError, ValueError):
            return b""

    def _reader_loop(self):
        # Connection._reader_loop keeps select()ing after a close from inside _read_packets
        # (CloseConnection) or from disconnect() elsewhere, which fails on the closed socket
        while self.ws is not None:
            try:
                if not self.socket.pending():
                    gselect([self.socket], [], [])
            except (OSError, ValueError):
                pass
            if self.ws is None:
                return
            data = self._read_data()
            if not data:
                LOG.debug("Connection error (reader).")
                self.disconnect()
                return
            self._readbuf += data
            self._read_packets()

    def _write_data(self, data):
        # drop the <length><magic> header Connection._writer_loop puts in front
        self.socket.sendall(self.ws.send(BytesMessage(data=data[_HEADER_SIZE:])))

    def _read_packets(self):
        buf, self._readbuf = self._readbuf, b""
        self.ws.receive_data(buf)
        for event in self.ws.events():
            if isinstance(event, BytesMessage):
                self._fragments.append(event.data)
                if event.message_finished:
                    self.recv_queue.put(b"".join(self._fragments))
                    self._fragments = []
            elif isinstance(event, Ping):
                self.socket.sendall(self.ws.send(event.response()))
            elif isinstance(event, CloseConnection):
                LOG.debug("CM closed the WebSocket (%s %s)", event.code, event.reason)
                self.disconnect()
                return
            elif isinstance(event, TextMessage):
                LOG.debug("ignoring text frame from CM")

    def disconnect(self):
        super().disconnect()
        self.ws = None


class WebSocketCMServerList(CMServerList):
    """CM list made of GetCMListForConnect's WebSocket endpoints (hostnames, port 443)."""

    def bootstrap_from_webapi(self, cell_id=0):
        try:
            resp = requests.get(DIRECTORY_URL, params={"cellid": cell_id}, timeout=10)
            resp.raise_for_status()
            body = resp.json()["response"]
        except Exception as exp:
            self._LOG.error("GetCMListForConnect failed: %s", exp)
            return False
        if not body.get("success", True) and body.get("result", 1) != EResult.OK:
            self._LOG.error("GetCMListForConnect: %s", body.get("message"))
            return False
        servers = []
        for entry in body.get("serverlist", []):
            if entry.get("type") != "websockets":
                continue
            host, _, port = entry["endpoint"].rpartition(":")
            servers.append((host, int(port or 443)))
        if not servers:
            self._LOG.error("GetCMListForConnect returned no websocket endpoints")
            return False
        self.clear()
        self.cell_id = cell_id
        self.merge_list(servers)
        self._LOG.debug("%d websocket CMs", len(servers))
        return True

    def bootstrap_from_dns(self):
        return False  # cm0.steampowered.com gives TCP addresses only


def wanted(force=False):
    """Whether to use the WebSocket transport: asked for, or an HTTPS proxy is configured."""
    return force or https_proxy_for("cmp1.steamserver.net") is not None


def configure(client):
    """Switch a SteamClient (before connect) to WebSocket CMs."""
    client.connection = WebSocketConnection()
    client.cm_servers = WebSocketCMServerList()
    # ClientCMList carries TCP addresses (IPs, port 27017); keep the websocket list instead
    client.remove_listener(EMsg.ClientCMList, client._handle_cm_list)
    proxy = https_proxy_for("cmp1.steamserver.net")
    LOG.info("using WebSocket CMs%s", f" via proxy {proxy[0]}:{proxy[1]}" if proxy else "")


__all__ = ["WebSocketConnection", "WebSocketCMServerList", "configure", "wanted", "open_tunnel", "https_proxy_for"]
