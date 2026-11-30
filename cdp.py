# -*- coding: utf-8 -*-
"""极简 Chrome DevTools Protocol 客户端。

不用 websocket-client、不用 Playwright。
抢购场景最怕装到一半报错，所以这里零第三方依赖。

能做的事：列标签页、开标签、切标签、刷新、执行 JS、派发真实鼠标事件。
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
import urllib.parse
import urllib.request


# ------------------------------------------------------------------ 标签管理（纯 HTTP）

def http_json(port: int, path: str, method: str = "GET", timeout: float = 2.0):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
    return json.loads(body.decode("utf-8", "replace")) if body else None


def list_targets(port: int) -> list[dict]:
    """所有 page 类型的标签页。"""
    try:
        items = http_json(port, "/json/list") or []
    except Exception:  # noqa: BLE001
        return []
    return [t for t in items if t.get("type") == "page"]


def new_tab(port: int, url: str) -> dict | None:
    q = urllib.parse.quote(url, safe=":/?&=#%")
    try:
        return http_json(port, f"/json/new?{q}", method="PUT")
    except Exception:  # noqa: BLE001
        return None


def activate_tab(port: int, target_id: str) -> None:
    try:
        http_json(port, f"/json/activate/{target_id}")
    except Exception:  # noqa: BLE001
        pass


def close_tab(port: int, target_id: str) -> None:
    try:
        http_json(port, f"/json/close/{target_id}")
    except Exception:  # noqa: BLE001
        pass


def probe_port(port: int, timeout: float = 0.5) -> bool:
    try:
        v = http_json(port, "/json/version", timeout=timeout)
        return bool(v and v.get("Browser"))
    except Exception:  # noqa: BLE001
        return False


def find_port(candidates=(9222, 9223, 9224, 9225)) -> int | None:
    for p in candidates:
        if probe_port(p):
            return p
    return None


# ------------------------------------------------------------------ WebSocket（手写 RFC6455）

class _WS:
    """刚够用的 WebSocket 客户端：文本帧、掩码、分片重组。"""

    def __init__(self, url: str, timeout: float = 10.0):
        u = urllib.parse.urlparse(url)
        host, port = u.hostname, u.port or 80
        path = u.path + (("?" + u.query) if u.query else "")

        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)

        key = base64.b64encode(os.urandom(16)).decode()
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(handshake.encode())

        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self.sock.recv(1)
            if not chunk:
                raise ConnectionError("握手时连接断开")
            header += chunk
        first = header.split(b"\r\n", 1)[0].decode("latin-1")
        if "101" not in first:
            raise ConnectionError(f"握手失败：{first}")

        self._buf = b""

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("连接已关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send(self, text: str) -> None:
        payload = text.encode("utf-8")
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x81, 0x80 | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x81, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
        mask = os.urandom(4)
        masked = bytes(payload[i] ^ mask[i & 3] for i in range(n))
        self.sock.sendall(head + mask + masked)

    def recv(self) -> str:
        parts: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = b1 & 0x80
            opcode = b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read_exact(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if (b2 & 0x80) else None
            data = self._read_exact(n) if n else b""
            if mask:
                data = bytes(data[i] ^ mask[i & 3] for i in range(len(data)))

            if opcode == 0x8:  # close
                raise ConnectionError("服务端关闭连接")
            if opcode == 0x9:  # ping
                self.sock.sendall(struct.pack("!BB", 0x8A, 0x80) + os.urandom(4))
                continue
            if opcode == 0xA:  # pong
                continue

            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ 高层封装

class Tab:
    """一条标签页的调试会话。"""

    def __init__(self, port: int, target_id: str, ws_url: str, timeout: float = 10.0):
        self.port = port
        self.target_id = target_id
        self.ws_url = ws_url
        self._ws = _WS(ws_url, timeout=timeout)
        self._id = 0

    def call(self, method: str, params: dict | None = None, timeout: float = 8.0):
        """同步发一条 CDP 命令，返回 result。"""
        self._id += 1
        mid = self._id
        self._ws.sock.settimeout(timeout)
        self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msg = json.loads(self._ws.recv())
            except socket.timeout:
                break
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(f"{method} 超时")

    def js(self, expression: str, await_promise: bool = True):
        """执行 JS，返回可序列化的值。

        Runtime.evaluate 只做「求值」不负责「调用」。
        所以 `() => 1+1` 求出来是函数对象，序列化就是 {}。
        这里自动把函数表达式包成立即调用。
        """
        expr = self._wrap_call(expression)
        r = self.call("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": await_promise,
            "userGesture": True,
        })
        if "exceptionDetails" in r:
            desc = (r["exceptionDetails"].get("exception") or {}).get("description", "")
            raise RuntimeError(f"JS 异常：{desc[:300]}")
        return (r.get("result") or {}).get("value")

    @staticmethod
    def _wrap_call(expression: str) -> str:
        s = expression.lstrip()
        for pref in ("async () =>", "() =>", "async function", "function"):
            if s.startswith(pref):
                return f"({s})()"
        return expression

    def reload(self) -> None:
        self.call("Page.reload", {"ignoreCache": False})

    def click_xy(self, x: float, y: float) -> None:
        """派发真实鼠标事件。比 el.click() 更接近真人，React 组件也吃得下。"""
        base = {"x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1}
        self.call("Input.dispatchMouseEvent", {**base, "type": "mouseMoved", "buttons": 0})
        time.sleep(0.008)
        self.call("Input.dispatchMouseEvent", {**base, "type": "mousePressed"})
        time.sleep(0.012)
        self.call("Input.dispatchMouseEvent", {**base, "type": "mouseReleased", "buttons": 0})

    def close(self) -> None:
        self._ws.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def attach(port: int, target: dict, timeout: float = 10.0) -> Tab:
    ws_url = target.get("webSocketDebuggerUrl")
    if not ws_url:
        raise RuntimeError("这个标签页没给调试地址（可能是 devtools 面板本身）")
    return Tab(port, target["id"], ws_url, timeout=timeout)


def attach_by_url(port: int, url_substr: str, timeout: float = 10.0) -> Tab | None:
    """按 URL 片段找标签页并连上。"""
    for t in list_targets(port):
        if url_substr in (t.get("url") or ""):
            return attach(port, t, timeout=timeout)
    return None
