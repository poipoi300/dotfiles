"""Minimal WebDriver BiDi client over a loopback WebSocket (RFC 6455), standard library only.

Zen listens on 127.0.0.1 without TLS, so this client speaks plain ``ws://`` to loopback only.
Errors carry the BiDi error code alone, never the browser's message, which can quote arguments.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
import hashlib
import json
import os
import socket
import struct
import time

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_HANDSHAKE = 16384
# Screenshots and page text are the largest answers; anything past this is refused.
MAX_MESSAGE = 64 * 1024 * 1024
_TEXT, _BINARY, _CONTINUATION, _CLOSE, _PING, _PONG = 0x1, 0x2, 0x0, 0x8, 0x9, 0xA


class ProtocolError(Exception):
    """The connection broke or the peer broke the protocol."""


class BiDiError(Exception):
    """A BiDi command failed; ``code`` is the spec's error code, such as ``no such frame``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class WebSocket:
    """Blocking client for one loopback WebSocket connection."""

    def __init__(self, port: int, path: str, *, timeout: float = 10.0) -> None:
        self._sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self._buffer = bytearray()  # appended in place: large replies stay linear
        self._parts: list[bytes] = []
        self._size = 0
        try:
            self._handshake(port, path)
        except BaseException:
            self._sock.close()
            raise

    def _handshake(self, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        self._sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        while b"\r\n\r\n" not in self._buffer:
            if len(self._buffer) > _MAX_HANDSHAKE:
                raise ProtocolError("handshake too long")
            self._buffer += self._recv_some()
        head, rest = bytes(self._buffer).split(b"\r\n\r\n", 1)
        self._buffer = bytearray(rest)
        lines = head.decode("latin-1").split("\r\n")
        if lines[0].split(" ")[1:2] != ["101"]:
            raise ProtocolError("upgrade refused")
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        if headers.get("sec-websocket-accept") != expected:
            raise ProtocolError("bad accept key")

    def _recv_some(self) -> bytes:
        chunk = self._sock.recv(65536)
        if not chunk:
            raise ProtocolError("connection closed")
        return chunk

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        length = len(payload)
        if length < 126:
            header = struct.pack("!BB", 0x80 | opcode, 0x80 | length)
        elif length < 65536:
            header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, length)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, length)
        mask = os.urandom(4)
        key_stream = (mask * (length // 4 + 1))[:length]
        masked = (int.from_bytes(payload, "big") ^ int.from_bytes(key_stream, "big")).to_bytes(length, "big")
        self._sock.sendall(header + mask + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(_TEXT, text.encode())

    def _frame(self) -> tuple[bool, int, bytes] | None:
        """Take one whole frame off the buffer, or None while it is still arriving.

        Nothing is consumed until the whole frame is buffered, so a timeout part way through a
        frame leaves the stream in step for the next call.
        """
        if len(self._buffer) < 2:
            return None
        first, second = self._buffer[0], self._buffer[1]
        if second & 0x80 or first & 0x70:
            raise ProtocolError("bad frame")
        length, offset = second & 0x7F, 2
        if length == 126:
            if len(self._buffer) < 4:
                return None
            (length,), offset = struct.unpack("!H", self._buffer[2:4]), 4
        elif length == 127:
            if len(self._buffer) < 10:
                return None
            (length,), offset = struct.unpack("!Q", self._buffer[2:10]), 10
        if self._size + length > MAX_MESSAGE:
            raise ProtocolError("message too large")
        if len(self._buffer) < offset + length:
            return None
        payload = bytes(self._buffer[offset:offset + length])
        del self._buffer[:offset + length]
        return bool(first & 0x80), first & 0x0F, payload

    def recv_text(self, timeout: float) -> str:
        """Return the next whole text message, answering pings; raise TimeoutError past ``timeout``.

        A message split over several frames is kept between calls, so a timeout loses nothing.
        """
        deadline = time.monotonic() + timeout
        while True:
            frame = self._frame()
            if frame is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self._sock.settimeout(remaining)
                try:
                    self._buffer += self._recv_some()
                except socket.timeout:
                    raise TimeoutError from None
                continue
            fin, opcode, payload = frame
            if opcode == _PING:
                self._send_frame(_PONG, payload)
                continue
            if opcode == _PONG:
                continue
            if opcode == _CLOSE:
                raise ProtocolError("connection closed")
            if opcode not in (_TEXT, _BINARY, _CONTINUATION) or (opcode == _CONTINUATION) != bool(self._parts):
                raise ProtocolError("bad frame")
            self._parts.append(payload)
            self._size += len(payload)
            if fin:
                message = b"".join(self._parts)
                self._parts, self._size = [], 0
                return message.decode()

    def close(self) -> None:
        try:
            self._send_frame(_CLOSE, struct.pack("!H", 1000))
        except OSError:
            pass
        self._sock.close()


class BiDi:
    """One WebDriver BiDi session's command channel. Events are dropped: none are subscribed."""

    def __init__(self, socket_: WebSocket) -> None:
        self._socket = socket_
        self._next_id = 0

    def command(self, method: str, params: Mapping[str, object], *, timeout: float = 30.0) -> dict:
        self._next_id += 1
        command_id = self._next_id
        self._socket.send_text(json.dumps({"id": command_id, "method": method, "params": params}))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            try:
                message = json.loads(self._socket.recv_text(remaining))
            except ValueError:
                raise ProtocolError("bad message") from None
            if not isinstance(message, dict) or message.get("id") != command_id:
                continue
            if message.get("type") == "error":
                code = message.get("error")
                raise BiDiError(code if isinstance(code, str) else "unknown error")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def close(self) -> None:
        self._socket.close()


def local_value(value: object) -> dict:
    """Serialize a JSON-like Python value as a BiDi LocalValue argument."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean", "value": value}
    if isinstance(value, (int, float)):
        return {"type": "number", "value": value}
    if isinstance(value, str):
        return {"type": "string", "value": value}
    if isinstance(value, (list, tuple)):
        return {"type": "array", "value": [local_value(item) for item in value]}
    if isinstance(value, Mapping) and all(isinstance(key, str) for key in value):
        return {"type": "object", "value": [[key, local_value(item)] for key, item in value.items()]}
    raise TypeError("unsupported argument type")


def remote_value(value: object) -> object:
    """Turn a BiDi RemoteValue into Python: primitives, lists, dicts, and ``{"node": sharedId}``."""
    if not isinstance(value, Mapping):
        return None
    kind, inner = value.get("type"), value.get("value")
    if kind in ("string", "boolean"):
        return inner
    if kind == "number":
        return inner if isinstance(inner, (int, float)) else None
    if kind == "array" and isinstance(inner, list):
        return [remote_value(item) for item in inner]
    if kind == "object" and isinstance(inner, list):
        return {
            pair[0]: remote_value(pair[1]) for pair in inner
            if isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
        }
    if kind == "node" and isinstance(value.get("sharedId"), str):
        return {"node": value["sharedId"]}
    return None
