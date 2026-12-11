"""Framed TCP links for the matched downlink experiment, with optional fan-out at C0."""

import ipaddress
import json
import queue
import select
import socket
import struct
import threading
import time

from live.link import ALL, CLIENT_CONTROL, MAX_PAYLOAD, MODEL, SERVER_CONTROL, UPDATE, digest


# Setup frames are exchanged before the application starts. Downlink ordering
# is per intended client even when grants and relayed publications take different paths.
_HELLO, _GO, _FIN = 240, 241, 242
_HEADER = struct.Struct("!IBB")
_WORD = struct.Struct("!I")
_TICKET = struct.Struct("!Q")
_LIMIT = MAX_PAYLOAD + 2 + 254 * _TICKET.size


def _until(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("TCP deadline expired")
    return remaining


def _frame(kind, cid, payload):
    return _HEADER.pack(2 + len(payload), kind, cid) + payload


def _read(sock, count, deadline):
    chunks = bytearray()
    while len(chunks) < count:
        wait = None if deadline is None else _until(deadline)
        if not select.select([sock], [], [], wait)[0]:
            raise TimeoutError("TCP frame read timed out")
        data = sock.recv(count - len(chunks))
        if not data:
            raise EOFError("TCP peer closed the connection")
        chunks.extend(data)
    return bytes(chunks)


def _receive(sock, deadline=None):
    length, kind, cid = _HEADER.unpack(_read(sock, _HEADER.size, deadline))
    if not 2 <= length <= _LIMIT:
        raise ValueError("invalid TCP frame length")
    return kind, cid, _read(sock, length - 2, deadline)


def _write(sock, packet, deadline):
    pending = memoryview(packet)
    while pending:
        if not select.select([], [sock], [], _until(deadline))[1]:
            raise TimeoutError("TCP frame write timed out")
        try:
            count = sock.send(pending, socket.MSG_DONTWAIT)
        except BlockingIOError:
            continue
        if count == 0:
            raise EOFError("TCP peer closed while sending")
        pending = pending[count:]


def _body(message, blob):
    meta = dict(message)
    if not isinstance(meta.get("op"), str):
        raise ValueError("missing TCP operation")
    if blob:
        meta.update(sha256=digest(blob), nbytes=len(blob))
    header = json.dumps(meta, allow_nan=False, separators=(",", ":")).encode("utf-8")
    body = _WORD.pack(len(header)) + header + blob
    if len(body) > MAX_PAYLOAD:
        raise ValueError("TCP application payload exceeds size limit")
    return body


def _decode(kind, data):
    if not 4 <= len(data) <= MAX_PAYLOAD:
        raise ValueError("invalid TCP application payload")
    size = _WORD.unpack_from(data)[0]
    if size > len(data) - 4:
        raise ValueError("truncated TCP metadata")
    meta = json.loads(data[4:4 + size].decode("utf-8"))
    blob = data[4 + size:]
    if not isinstance(meta, dict) or not isinstance(meta.get("op"), str):
        raise ValueError("invalid TCP operation metadata")
    if kind in (MODEL, UPDATE):
        if len(blob) != 13712 or meta.get("nbytes") != len(blob) or meta.get("sha256") != digest(blob):
            raise ValueError("incorrect TCP model or update size/digest")
    elif blob:
        raise ValueError("unexpected TCP control payload")
    return meta, blob


class TcpLink:
    def __init__(self, args):
        self.n = args.clients
        self.cid = args.cid
        self.server = args.role == "server"
        self.relay = args.transport == "tcp-relay"
        if args.role not in ("client", "server") or args.transport not in ("tcp", "tcp-relay"):
            raise ValueError("invalid TCP role or transport")
        if not 1 <= self.n <= 254 or not (self.cid == -1 if self.server else 0 <= self.cid < self.n):
            raise ValueError("invalid TCP client count or ID")
        if not 1 <= args.port <= (65534 if self.relay else 65535):
            raise ValueError("invalid TCP port")
        self.ip = str(ipaddress.IPv4Address(args.ip))
        self.server_ip = str(ipaddress.IPv4Address(args.server_ip))
        self.relay_ip = str(ipaddress.IPv4Address(args.relay_ip)) if self.relay else None
        if self.server and self.ip != self.server_ip:
            raise ValueError("server data IP must match server_ip")
        if self.relay and self.cid == 0 and self.ip != self.relay_ip:
            raise ValueError("C0 data IP must match relay_ip")
        self.port = args.port
        self.timeout = args.timeout
        self.identity = json.dumps([args.session, args.transport, self.n], separators=(",", ":")).encode("utf-8")
        if len(self.identity) > 1024 or self.timeout <= 0:
            raise ValueError("invalid TCP session or timeout")

        self.direct = {}
        self.branches = {}
        self.resources = []
        self.workers = []
        self.condition = threading.Condition()
        self.finished_peers = set()
        self.failure = None
        self.closed = False
        self.started = False
        self.incoming = queue.Queue()
        self.order_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.next_send = [0] * self.n
        self.next_receive = 0
        self.pending = {}
        self.forward = {}
        self.stats = {
            "model_requests": 0, "model_writes": 0, "model_applied": 0,
            "model_discarded": 0, "relay_received": 0, "relay_writes": 0,
            "relay_model_bytes_received": 0, "relay_model_bytes_forwarded": 0,
        }

    def _socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.resources.append(sock)
        return sock

    def _listen(self, port):
        sock = self._socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.ip, port))
        sock.listen(self.n)
        return sock

    def _connect(self, address, port, deadline):
        while True:
            sock = self._socket()
            try:
                sock.bind((self.ip, 0))
                sock.settimeout(min(0.5, _until(deadline)))
                sock.connect((address, port))
            except (ConnectionRefusedError, TimeoutError, socket.timeout):
                sock.close()
                self.resources.remove(sock)
                time.sleep(min(0.04, _until(deadline)))
                continue
            sock.settimeout(None)
            _write(sock, _frame(_HELLO, self.cid, self.identity), deadline)
            return sock

    def _accept(self, listener, ids, deadline):
        peers = {}
        while len(peers) < len(ids):
            if not select.select([listener], [], [], _until(deadline))[0]:
                raise TimeoutError("TCP discovery timed out")
            sock, _ = listener.accept()
            self.resources.append(sock)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            kind, cid, label = _receive(sock, deadline)
            if kind != _HELLO or label != self.identity or cid not in ids or cid in peers:
                raise ValueError("unknown session, duplicate client, or unexpected TCP peer")
            peers[cid] = sock
        listener.close()
        return peers

    def _go(self, sock, deadline):
        if _receive(sock, deadline) != (_GO, self.cid, self.identity):
            raise ValueError("TCP discovery handshake mismatch")

    def _worker(self, fn, *args):
        def run():
            try:
                fn(*args)
            except (OSError, EOFError, ValueError, RuntimeError) as exc:
                with self.condition:
                    if not self.closed and self.failure is None:
                        self.failure = exc
                        self.incoming.put(exc)
                    self.condition.notify_all()

        thread = threading.Thread(target=run, daemon=True, name="cache-tcp-" + fn.__name__)
        self.workers.append(thread)
        thread.start()

    def ready(self, timeout):
        if self.started or self.closed:
            raise RuntimeError("TCP discovery already attempted")
        deadline = time.monotonic() + timeout
        try:
            if self.server:
                self.direct = self._accept(self._listen(self.port), range(self.n), deadline)
                for cid, sock in self.direct.items():
                    _write(sock, _frame(_GO, cid, self.identity), deadline)
                    self._worker(self._read_peer, sock, cid, False)
            else:
                root = self.relay and self.cid == 0
                if root:
                    listener = self._listen(self.port + 1)
                elif self.relay:
                    branch = self._connect(self.relay_ip, self.port + 1, deadline)
                server = self._connect(self.server_ip, self.port, deadline)
                self.direct[self.cid] = server
                if root:
                    self.branches = self._accept(listener, range(1, self.n), deadline)
                    for cid, sock in self.branches.items():
                        _write(sock, _frame(_GO, cid, self.identity), deadline)
                        self.forward[cid] = queue.Queue()
                        self._worker(self._forward_peer, sock, self.forward[cid])
                elif self.relay:
                    self._go(branch, deadline)
                    self._worker(self._read_peer, branch, self.cid, True)
                self._go(server, deadline)
                self._worker(self._read_peer, server, self.cid, False)
            self.started = True
        except BaseException:
            self.close(False)
            raise

    def _forward_peer(self, sock, mailbox):
        while True:
            packet = mailbox.get()
            if packet is None:
                return
            _write(sock, packet, time.monotonic() + self.timeout)
            with self.condition:
                self.stats["relay_writes"] += 1
                self.stats["relay_model_bytes_forwarded"] += 13712
                self.condition.notify_all()

    def _deliver(self, ticket, item):
        with self.order_lock:
            if ticket < self.next_receive or ticket in self.pending:
                raise ValueError("duplicate TCP downlink sequence")
            if item[0] == MODEL:
                self.stats["model_applied"] += 1
            self.pending[ticket] = item
            while self.next_receive in self.pending:
                self.incoming.put(self.pending.pop(self.next_receive))
                self.next_receive += 1

    def _read_peer(self, sock, peer, branch):
        while True:
            kind, cid, payload = _receive(sock)
            if kind == _FIN:
                if cid != peer or payload:
                    raise ValueError("invalid TCP finish frame")
                with self.condition:
                    self.finished_peers.add((peer, branch))
                    self.condition.notify_all()
                return
            if self.server:
                if cid != peer or kind not in (CLIENT_CONTROL, UPDATE):
                    raise ValueError("unexpected TCP uplink frame")
                meta, blob = _decode(kind, payload)
                self.incoming.put((kind, peer, meta, blob))
                continue
            broadcast = cid == ALL
            if kind not in (SERVER_CONTROL, MODEL) or (broadcast and kind != MODEL):
                raise ValueError("invalid TCP downlink kind")
            if branch and not broadcast:
                raise ValueError("unexpected direct message on TCP relay")
            if not broadcast and cid != self.cid:
                raise ValueError("TCP recipient mismatch")
            if broadcast and self.relay and self.cid != 0 and not branch:
                raise ValueError("relayed broadcast arrived through server socket")
            prefix = _TICKET.size * (self.n if broadcast else 1)
            if len(payload) < prefix:
                raise ValueError("truncated downlink sequence")
            ticket = _TICKET.unpack_from(payload, self.cid * _TICKET.size if broadcast else 0)[0]
            meta, blob = _decode(kind, payload[prefix:])
            if self.relay and self.cid == 0 and broadcast:
                # Validate the complete copy before sending it to the other
                # clients. Each outbound connection drains independently of C0's app.
                packet = _frame(kind, ALL, payload)
                with self.condition:
                    self.stats["relay_received"] += 1
                    self.stats["relay_model_bytes_received"] += len(blob)
                for mailbox in self.forward.values():
                    mailbox.put(packet)
            self._deliver(ticket, (kind, self.cid, meta, blob))

    def send(self, kind, cid, message, blob=b""):
        if not self.started or self.closed:
            raise RuntimeError("TCP link is not ready")
        body = _body(message, blob)
        deadline = time.monotonic() + self.timeout
        with self.write_lock:
            if self.server:
                if cid == ALL and kind == MODEL:
                    # Identical frames in both arms. Only the number of server
                    # copies differs. Tickets order a direct grant racing a relay.
                    body = b"".join(_TICKET.pack(s) for s in self.next_send) + body
                    self.next_send = [s + 1 for s in self.next_send]
                    targets = [0] if self.relay else self.direct
                elif kind in (SERVER_CONTROL, MODEL) and cid in self.direct:
                    body = _TICKET.pack(self.next_send[cid]) + body
                    self.next_send[cid] += 1
                    targets = [cid]
                else:
                    raise ValueError("invalid server TCP destination or kind")
            else:
                if kind not in (CLIENT_CONTROL, UPDATE) or cid != self.cid:
                    raise ValueError("invalid client TCP destination or kind")
                targets = [cid]
            packet = _frame(kind, cid, body)
            for target in targets:
                _write(self.direct[target], packet, deadline)
                if kind == MODEL:
                    self.stats["model_writes"] += 1
            if kind == MODEL:
                self.stats["model_requests"] += 1

    def recv(self, timeout=None):
        try:
            item = self.incoming.get(timeout=self.timeout if timeout is None else timeout)
        except queue.Empty:
            if self.failure is not None:
                raise self.failure
            raise TimeoutError("TCP application receive timed out") from None
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self, successful=False):
        if self.closed:
            return
        try:
            if successful:
                self._finish()
        finally:
            self.closed = True
            for mailbox in self.forward.values():
                mailbox.put(None)
            for sock in self.resources:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            for thread in self.workers:
                thread.join(timeout=1)

    def _finish(self):
        # A terminal record prevents an early-finishing client's normal EOF from
        # interrupting other clients' application ACKs still in flight.
        deadline = time.monotonic() + self.timeout
        if self.relay and self.cid == 0:
            with self.condition:
                expected = self.stats["relay_received"] * len(self.forward)
                while self.stats["relay_writes"] < expected:
                    if self.failure is not None:
                        raise self.failure
                    self.condition.wait(_until(deadline))
            for cid, sock in self.branches.items():
                _write(sock, _frame(_FIN, cid, b""), deadline)
        for cid, sock in self.direct.items():
            _write(sock, _frame(_FIN, cid, b""), deadline)
        expected_peers = {(cid, False) for cid in self.direct}
        if self.relay and self.cid > 0:
            expected_peers.add((self.cid, True))
        with self.condition:
            while self.finished_peers != expected_peers:
                if self.failure is not None:
                    raise self.failure
                self.condition.wait(_until(deadline))
        if self.pending:
            raise RuntimeError("missing downlink sequence on TCP shutdown")
