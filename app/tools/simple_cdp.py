# Minimal Chrome DevTools Protocol client (HTTP + WebSocket) for Anonymous Agent
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import struct
import urllib.request
from dataclasses import dataclass
from typing import Any

CDP_HTTP = "http://127.0.0.1:9222"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class CDPError(RuntimeError):
    pass


def http_json(path: str, timeout: float = 2.0):
    req = urllib.request.Request(CDP_HTTP + path, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read().decode("utf-8", errors="replace")
        if not data:
            return None
        return json.loads(data)


def http_get_text(path: str, timeout: float = 2.0) -> str:
    req = urllib.request.Request(CDP_HTTP + path)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


class SimpleWS:
    def __init__(self, ws_url: str, timeout: float = 8.0):
        self.ws_url = ws_url
        self.timeout = timeout
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def connect(self):
        # parse ws://host:port/path
        u = self.ws_url
        assert u.startswith("ws://")
        rest = u[len("ws://"):]
        host_port, _, path = rest.partition("/")
        path = "/" + path
        if ":" in host_port:
            host, port_s = host_port.rsplit(":", 1)
            port = int(port_s)
        else:
            host, port = host_port, 80
        self.reader, self.writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=self.timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.writer.write(req.encode("ascii"))
        await asyncio.wait_for(self.writer.drain(), timeout=self.timeout)
        # read response headers
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = await asyncio.wait_for(self.reader.read(4096), timeout=self.timeout)
            if not chunk:
                raise CDPError("WebSocket handshake failed (connection closed)")
            raw += chunk
            if len(raw) > 65536:
                raise CDPError("WebSocket handshake too large")
        header_text = raw.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1", errors="replace")
        lines = header_text.split("\r\n")
        if not lines or "101" not in lines[0]:
            raise CDPError(f"WebSocket handshake rejected: {lines[0] if lines else 'empty'}")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        accept = headers.get("sec-websocket-accept", "")
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        if accept != expected:
            raise CDPError("WebSocket handshake bad Sec-WebSocket-Accept")
        # any leftover bytes after headers belong to first frame (unlikely)
        leftover = raw.split(b"\r\n\r\n", 1)[1]
        self._buf = bytearray(leftover)

    async def close(self):
        try:
            if self.writer:
                try:
                    await self._send_frame(0x8, b"")
                except Exception:
                    pass
                self.writer.close()
                try:
                    await asyncio.wait_for(self.writer.wait_closed(), timeout=1)
                except Exception:
                    pass
        finally:
            self.writer = None
            self.reader = None

    async def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = await asyncio.wait_for(self.reader.read(max(4096, n - len(self._buf))), timeout=self.timeout)
            if not chunk:
                raise CDPError("WebSocket connection closed")
            self._buf.extend(chunk)
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    async def _send_frame(self, opcode: int, payload: bytes):
        if not self.writer:
            raise CDPError("WebSocket not connected")
        fin_opcode = 0x80 | (opcode & 0x0F)
        mask_bit = 0x80
        length = len(payload)
        hdr = bytearray([fin_opcode])
        if length < 126:
            hdr.append(mask_bit | length)
        elif length < (1 << 16):
            hdr.append(mask_bit | 126)
            hdr.extend(struct.pack("!H", length))
        else:
            hdr.append(mask_bit | 127)
            hdr.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.writer.write(bytes(hdr) + masked)
        await asyncio.wait_for(self.writer.drain(), timeout=self.timeout)

    async def send_text(self, text: str):
        await self._send_frame(0x1, text.encode("utf-8"))

    async def recv_text(self) -> str:
        while True:
            b1, b2 = await self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", await self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self._read_exact(8))[0]
            mask_key = b""
            if masked:
                mask_key = await self._read_exact(4)
            payload = await self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:  # close
                raise CDPError("WebSocket closed by remote")
            if opcode == 0x9:  # ping
                await self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x1:  # text
                # ignore fragmentation for simplicity; CDP usually single-frame
                return payload.decode("utf-8", errors="replace")
            # ignore other opcodes


class CDPSession:
    """Multiplexed CDP session with one reader for replies and protocol events."""

    def __init__(self, ws_url: str, timeout: float = 8.0):
        self.ws = SimpleWS(ws_url, timeout=timeout)
        self._id = 0
        self._connected = False
        self.events: list[dict[str, Any]] = []
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: asyncio.Task | None = None
        self._send_lock = asyncio.Lock()
        self._event_subscribers: dict[str, set[asyncio.Queue]] = {}

    async def connect(self):
        if self._connected and self._reader_task and not self._reader_task.done():
            return
        if not self._connected:
            await self.ws.connect()
            self._connected = True
        self.ws.timeout = 60.0
        self._reader_task = asyncio.create_task(self._reader_loop(), name="nemo-cdp-reader")

    async def close(self):
        self._connected = False
        task, self._reader_task = self._reader_task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(CDPError("CDP session closed"))
        self._pending.clear()
        self._event_subscribers.clear()
        await self.ws.close()

    async def _reader_loop(self):
        try:
            while self._connected:
                raw = await self.ws.recv_text()
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                req_id = data.get("id")
                if isinstance(req_id, int):
                    future = self._pending.pop(req_id, None)
                    if future and not future.done():
                        if "error" in data:
                            future.set_exception(CDPError(str(data["error"])))
                        else:
                            future.set_result(data.get("result") or {})
                    continue
                method = str(data.get("method") or "")
                if method:
                    self.events.append(data)
                    if len(self.events) > 200:
                        del self.events[:-160]
                    for queue in tuple(self._event_subscribers.get(method, ())):
                        if queue.full():
                            try:
                                queue.get_nowait()
                            except asyncio.QueueEmpty:
                                pass
                        try:
                            queue.put_nowait(data)
                        except asyncio.QueueFull:
                            pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._connected = False
            error = CDPError(f"CDP WebSocket reader stopped: {type(exc).__name__}")
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(error)
            self._pending.clear()

    def subscribe_events(self, method: str, maxsize: int = 2) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(maxsize)))
        self._event_subscribers.setdefault(str(method), set()).add(queue)
        return queue

    def unsubscribe_events(self, method: str, queue: asyncio.Queue) -> None:
        subscribers = self._event_subscribers.get(str(method))
        if subscribers:
            subscribers.discard(queue)
            if not subscribers:
                self._event_subscribers.pop(str(method), None)

    async def call(self, method: str, params: dict[str, Any] | None = None,
                   timeout: float = 10.0) -> dict[str, Any]:
        await self.connect()
        self._id += 1
        req_id = self._id
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._pending[req_id] = future
        msg = {"id": req_id, "method": method, "params": params or {}}
        try:
            async with self._send_lock:
                await self.ws.send_text(json.dumps(msg, ensure_ascii=False))
            return await asyncio.wait_for(future, timeout=max(.1, float(timeout)))
        except Exception:
            self._pending.pop(req_id, None)
            if not future.done():
                future.cancel()
            raise
