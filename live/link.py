"""Binary IPC with the local reliable DDS bridge. Each delivered frame retains its client ID."""

import hashlib
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import time


SERVER_CONTROL, MODEL, CLIENT_CONTROL, UPDATE = 1, 2, 3, 4
ALL = 255
MAX_PAYLOAD = 1 << 20


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


class Link:
    def __init__(self, args):
        self.timeout = args.timeout
        argv = [
            str(Path(args.bridge).resolve()),
            args.role,
            args.mode,
            str(args.clients),
            str(args.cid),
            args.ip,
            str(args.domain),
            args.session,
        ]
        with (args.out / "bridge.log").open("xb") as log:
            self.process = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, bufsize=0
            )
        self.rfd, self.wfd = self.process.stdout.fileno(), self.process.stdin.fileno()
        os.set_blocking(self.rfd, False)
        os.set_blocking(self.wfd, False)

    @staticmethod
    def _wait(fd, deadline, writing=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("DDS frame deadline expired")
        read, write, _ = select.select([] if writing else [fd], [fd] if writing else [], [], remaining)
        if not (read or write):
            raise TimeoutError("no response from DDS bridge before deadline")

    def _read(self, count, deadline):
        result = bytearray()
        while len(result) < count:
            self._wait(self.rfd, deadline)
            part = os.read(self.rfd, count - len(result))
            if not part:
                raise EOFError("DDS bridge exited; see bridge.log")
            result.extend(part)
        return bytes(result)

    def _write(self, kind, cid, payload):
        packet = memoryview(struct.pack("!IBB", len(payload) + 2, kind, cid) + payload)
        deadline = time.monotonic() + self.timeout
        while packet:
            self._wait(self.wfd, deadline, writing=True)
            packet = packet[os.write(self.wfd, packet) :]

    def _frame(self, deadline):
        size = struct.unpack("!I", self._read(4, deadline))[0]
        if not 2 <= size <= MAX_PAYLOAD + 2:
            raise ValueError("invalid DDS IPC frame length")
        frame = self._read(size, deadline)
        return frame[0], frame[1], frame[2:]

    def ready(self, timeout):
        if self._frame(time.monotonic() + timeout) != (0, ALL, b""):
            raise ValueError("expected DDS discovery-ready frame")

    def send(self, kind, cid, message, blob=b""):
        metadata = dict(message)
        if blob:
            metadata["sha256"] = digest(blob)
            metadata["nbytes"] = len(blob)
        raw = json.dumps(metadata, allow_nan=False, separators=(",", ":")).encode("utf-8")
        data = struct.pack("!I", len(raw)) + raw + blob
        if len(data) > MAX_PAYLOAD:
            raise ValueError("application payload exceeds bridge limit")
        self._write(kind, cid, data)

    def recv(self, timeout=None):
        kind, cid, payload = self._frame(time.monotonic() + (self.timeout if timeout is None else timeout))
        if len(payload) < 4:
            raise ValueError("truncated application message")
        size = struct.unpack_from("!I", payload)[0]
        if size > len(payload) - 4:
            raise ValueError("invalid metadata length")
        meta = json.loads(payload[4 : 4 + size])
        blob = payload[4 + size :]
        if not isinstance(meta, dict) or not isinstance(meta.get("op"), str):
            raise ValueError("invalid operation metadata")
        if kind in (MODEL, UPDATE):
            if len(blob) != 13712 or meta.get("nbytes") != len(blob) or meta.get("sha256") != digest(blob):
                raise ValueError("incorrect model or update size/digest")
        elif blob:
            raise ValueError("unexpected payload on control channel")
        return kind, cid, meta, blob

    def close(self, successful=False):
        try:
            if successful:
                self._write(255, ALL, b"")
                if self.process.wait(timeout=self.timeout) != 0:
                    raise RuntimeError("DDS bridge close failed; see bridge.log")
        finally:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process.stdout.close()
            self.process.stdin.close()
