"""最小 Chrome DevTools Protocol 客户端（零第三方依赖，仅标准库）。

提供：
  - discover_target(endpoint, url_match) -> dict  发现目标页面
  - CdpClient.call(method, params)                同步调用，等结果
  - CdpClient.send(method, params)                只发不等（用于高速连点）
  - CdpClient.evaluate(expression)                执行只读 JS 并按值返回
  - add_event_listener / remove_event_listener    多订阅者接收 CDP 事件（Network / Page 等）

注意：切勿在 event listener 回调（运行于 cdp-reader 线程）内同步调用 call()，
否则会导致死锁；请在监听回调中将事件投递至队列，由独立 worker 线程调用 call()。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable
from urllib.parse import urlparse

__all__ = ["CdpClient", "CdpError", "discover_target", "list_targets", "create_target"]


class CdpError(RuntimeError):
    pass


def list_targets(endpoint: str, url_match: str = "", timeout: float = 3.0) -> list[dict]:
    """从 Chrome /json 端点列出所有匹配的 page target。"""
    url = endpoint.rstrip("/") + "/json"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        targets = json.load(resp)
    out: list[dict] = []
    for t in targets:
        if t.get("type") != "page":
            continue
        if not t.get("webSocketDebuggerUrl"):
            continue
        page_url = str(t.get("url", ""))
        if url_match and url_match not in page_url:
            continue
        out.append(t)
    return out


def discover_target(endpoint: str, url_match: str, timeout: float = 3.0) -> dict:
    """从 Chrome /json 端点查找首个匹配的 page target。"""
    targets = list_targets(endpoint, url_match, timeout=timeout)
    if targets:
        return targets[0]
    raise CdpError(f"没有匹配 '{url_match}' 的 Chrome 页面（端点: {endpoint}）")


def create_target(endpoint: str, target_url: str, timeout: float = 4.0) -> dict:
    """在 Chrome 当前窗口新建一个标签页并返回 target 信息（兼容新版 PUT / 旧版 GET）。"""
    encoded = urllib.parse.quote(target_url, safe=":/#?=&")
    url = f"{endpoint.rstrip('/')}/json/new?{encoded}"
    for method in ("PUT", "GET"):
        req = urllib.request.Request(url, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.load(resp)
            if isinstance(data, dict) and data.get("id"):
                return data
        except urllib.error.HTTPError as exc:
            if method == "PUT" and exc.code in (405, 400):
                continue
            raise CdpError(f"新建标签页失败 (HTTP {exc.code})") from exc
    raise CdpError("新建标签页返回空 target")


class CdpClient:
    def __init__(self, ws_url: str, recv_timeout: float = 5.0):
        u = urlparse(ws_url)
        if u.scheme != "ws":
            raise CdpError(f"unsupported websocket url: {ws_url}")
        self._ws_url = ws_url
        self._host = u.hostname
        self._port = u.port or 80
        self._path = u.path or "/"
        if u.query:
            self._path += "?" + u.query

        self._sock: socket.socket | None = None
        self._buf = b""
        self._lock = threading.Lock()
        self._pending: dict[int, list] = {}
        self._next_id = 0
        self._closed = False
        self._reader: threading.Thread | None = None
        self._recv_timeout = recv_timeout

        self._listeners_lock = threading.Lock()
        self._listeners: list[Callable[[dict], None]] = []
        self.on_event: Callable[[dict], None] | None = None

    # ---------------- events ----------------

    def add_event_listener(self, fn: Callable[[dict], None]) -> None:
        with self._listeners_lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def remove_event_listener(self, fn: Callable[[dict], None]) -> None:
        with self._listeners_lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def _dispatch_event(self, msg: dict) -> None:
        if self.on_event is not None:
            try:
                self.on_event(msg)
            except Exception:  # noqa: BLE001
                pass
        with self._listeners_lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(msg)
            except Exception:  # noqa: BLE001
                pass

    # ---------------- connection ----------------

    def connect(self, timeout: float = 10.0) -> None:
        sock = socket.create_connection((self._host, self._port), timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            req = (
                f"GET {self._path} HTTP/1.1\r\n"
                f"Host: {self._host}:{self._port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(req.encode())

            head = b""
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(4096)
                if not chunk:
                    raise CdpError("connection closed during handshake")
                head += chunk
            header, rest = head.split(b"\r\n\r\n", 1)
            status = header.split(b"\r\n", 1)[0]
            if b" 101 " not in status:
                raise CdpError(f"handshake failed: {status!r}")

            sock.settimeout(self._recv_timeout)
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise
        with self._lock:
            self._sock = sock
            self._buf = rest
            self._closed = False
        self._reader = threading.Thread(target=self._read_loop, name="cdp-reader", daemon=True)
        self._reader.start()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        for slot in list(self._pending.values()):
            slot[0].set()

    # ---------------- public API ----------------

    @property
    def ws_url(self) -> str:
        return self._ws_url

    @property
    def alive(self) -> bool:
        return self._sock is not None and not self._closed

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        ev = threading.Event()
        slot: list = [ev, None]
        msg_id = self._send(method, params, slot=slot)
        if not ev.wait(timeout):
            self._pending.pop(msg_id, None)
            raise CdpError(f"timeout waiting for {method}")
        self._pending.pop(msg_id, None)
        if len(slot) > 2:
            error = slot[2]
            raise CdpError(f"{method}: {error.get('message', error) if isinstance(error, dict) else error}")
        if slot[1] is None and self._closed:
            raise CdpError(f"{method}: connection closed")
        return slot[1] or {}

    def send(self, method: str, params: dict | None = None) -> None:
        """Fire-and-forget：只发包，不等响应。"""
        self._send(method, params)

    def evaluate(self, expression: str, timeout: float = 15.0):
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            raise CdpError(f"js exception: {res['exceptionDetails'].get('text')}")
        if not isinstance(res, dict) or "result" not in res:
            raise CdpError("Runtime.evaluate 没有返回结果（页面可能已关闭或跳转中）")
        return res["result"].get("value")

    # ---------------- internals ----------------

    def _send(self, method: str, params: dict | None, slot: list | None = None) -> int:
        with self._lock:
            if self._closed or self._sock is None:
                raise CdpError("not connected")
            self._next_id += 1
            msg_id = self._next_id
            if slot is not None:
                self._pending[msg_id] = slot
            payload = json.dumps({"id": msg_id, "method": method, "params": params or {}})
            try:
                self._write_frame(0x1, payload.encode())
            except Exception:
                if slot is not None:
                    self._pending.pop(msg_id, None)
                raise
        return msg_id

    def _write_frame(self, opcode: int, data: bytes) -> None:
        sock = self._sock
        if sock is None or self._closed:
            raise CdpError("not connected")
        header = bytes([0x80 | opcode])
        n = len(data)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        key = os.urandom(4)
        masked = bytes(b ^ key[i % 4] for i, b in enumerate(data))
        try:
            sock.sendall(header + key + masked)
        except OSError as exc:
            raise CdpError(f"send failed: {exc}") from exc

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            sock = self._sock
            if self._closed or sock is None:
                raise CdpError("connection closed")
            if self._buf:
                take = self._buf[: n - len(out)]
                out += take
                self._buf = self._buf[len(take):]
                continue
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                continue
            if not chunk:
                raise CdpError("connection closed")
            self._buf = chunk
        return bytes(out)

    def _read_loop(self) -> None:
        frag_opcode = 0
        frag_buf = bytearray()
        try:
            while not self._closed:
                b1, b2 = self._recv_exact(2)
                fin = bool(b1 & 0x80)
                opcode = b1 & 0x0F
                masked = b2 & 0x80
                length = b2 & 0x7F
                if length == 126:
                    length = struct.unpack(">H", self._recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", self._recv_exact(8))[0]
                key = self._recv_exact(4) if masked else b""
                data = self._recv_exact(length)
                if masked:
                    data = bytes(b ^ key[i % 4] for i, b in enumerate(data))

                if opcode == 0x8:  # close
                    break
                if opcode == 0x9:  # ping
                    with self._lock:
                        self._write_frame(0xA, data)
                    continue
                if opcode == 0xA:  # pong
                    continue

                if opcode == 0x0:  # continuation frame
                    if not frag_opcode:
                        continue
                    frag_buf += data
                    if not fin:
                        continue
                    opcode = frag_opcode
                    data = bytes(frag_buf)
                    frag_opcode = 0
                    frag_buf.clear()
                elif not fin:
                    frag_opcode = opcode
                    frag_buf = bytearray(data)
                    continue

                if opcode != 0x1:
                    continue

                try:
                    msg = json.loads(data)
                except ValueError:
                    continue
                msg_id = msg.get("id")
                if msg_id is None:
                    self._dispatch_event(msg)
                    continue
                slot = self._pending.get(msg_id)
                if slot is None:
                    continue
                if "error" in msg:
                    slot.append(msg["error"])
                else:
                    slot[1] = msg.get("result", {})
                slot[0].set()
        except (CdpError, OSError):
            pass
        finally:
            self._closed = True
            for slot in list(self._pending.values()):
                slot[0].set()
