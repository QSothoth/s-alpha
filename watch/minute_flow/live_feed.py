#!/usr/bin/env python3
"""Local read-only Unix-domain-socket bridge for sharing minute_flow live bars."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import tempfile
import threading
from typing import Any, Callable, Mapping, Sequence

from watch.feeds import Bar, coerce_bars


def default_socket_path(cfg: Mapping[str, Any] | None = None) -> Path:
    env_path = os.environ.get("MINUTE_FLOW_SOCKET", "").strip()
    if env_path:
        return Path(env_path)
    if cfg and cfg.get("live_socket"):
        return Path(str(cfg["live_socket"]))
    return Path(tempfile.gettempdir()) / f"minute-flow-{os.getuid()}" / "live.sock"


def bars_to_wire(bars: Sequence[Bar]) -> list[list[Any]]:
    return [[b.time_key, b.open, b.high, b.low, b.close, b.volume] for b in bars]


def wire_to_bars(rows: Sequence[Sequence[Any]]) -> list[Bar]:
    return coerce_bars(rows)


def _send_json_line(conn: socket.socket, payload: Mapping[str, Any]) -> None:
    data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    conn.sendall(data)


def _recv_json_line(conn: socket.socket, *, max_bytes: int = 64 * 1024 * 1024) -> dict[str, Any] | None:
    chunks: list[bytes] = []
    total = 0
    while total < max_bytes:
        buf = conn.recv(65536)
        if not buf:
            break
        nl = buf.find(b"\n")
        if nl >= 0:
            chunks.append(buf[:nl])
            break
        chunks.append(buf)
        total += len(buf)
    if not chunks:
        return None
    return json.loads(b"".join(chunks).decode("utf-8"))


class LiveFeedServer:
    """Serve read-only cached/subscribed bars from a running minute_flow daemon."""

    def __init__(self, sock_path: Path, handler: Callable[[dict[str, Any]], dict[str, Any]]):
        self.sock_path = Path(sock_path)
        self._handler = handler
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.sock_path.parent, 0o700)
        except OSError:
            pass
        if self.sock_path.exists():
            if probe_live_feed(self.sock_path, timeout=0.3) is not None:
                raise RuntimeError(f"live feed socket already active: {self.sock_path}")
            try:
                self.sock_path.unlink()
            except OSError:
                pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        try:
            os.chmod(self.sock_path, 0o600)
        except OSError:
            pass
        srv.listen(16)
        srv.settimeout(0.5)
        self._sock = srv
        self._thread = threading.Thread(target=self._serve_loop, name="minute-flow-uds", daemon=True)
        self._thread.start()

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            req = _recv_json_line(conn, max_bytes=1024 * 1024)
            if not isinstance(req, dict):
                _send_json_line(conn, {"ok": False, "error": "invalid_request"})
                return
            resp = self._handler(req)
            _send_json_line(conn, resp)
        except Exception as exc:
            try:
                _send_json_line(conn, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            except OSError:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        try:
            if self.sock_path.exists():
                self.sock_path.unlink()
        except OSError:
            pass


def query_live_feed(
    payload: Mapping[str, Any],
    sock_path: Path | None = None,
    *,
    timeout: float = 10.0,
) -> dict[str, Any] | None:
    path = Path(sock_path) if sock_path is not None else default_socket_path()
    if not path.exists():
        return None
    cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        cli.settimeout(timeout)
        cli.connect(str(path))
        _send_json_line(cli, payload)
        resp = _recv_json_line(cli)
        if not isinstance(resp, dict) or not resp.get("ok"):
            return None
        return resp
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    finally:
        try:
            cli.close()
        except OSError:
            pass


def probe_live_feed(sock_path: Path | None = None, *, timeout: float = 0.5) -> dict[str, Any] | None:
    return query_live_feed({"op": "ping"}, sock_path=sock_path, timeout=timeout)
