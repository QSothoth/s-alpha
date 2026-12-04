#!/usr/bin/env python3
"""Local read-only Unix-domain-socket bridge for sharing minute_flow live bars."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import stat
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from watch.feeds import Bar, coerce_bars


def default_socket_path(cfg: Mapping[str, Any] | None = None) -> Path:
    env_path = os.environ.get("MINUTE_FLOW_SOCKET", "").strip()
    if env_path:
        return Path(env_path)
    if cfg and cfg.get("live_socket"):
        return Path(str(cfg["live_socket"]))
    uid = os.getuid()
    runtime = Path("/run") if uid == 0 else Path("/run/user") / str(uid)
    return runtime / "minute-flow" / "live.sock"


def bars_to_wire(bars: Sequence[Bar]) -> list[list[Any]]:
    return [[b.time_key, b.open, b.high, b.low, b.close, b.volume] for b in bars]


def wire_to_bars(rows: Sequence[Sequence[Any]]) -> list[Bar]:
    return coerce_bars(rows)


def _send_json_line(conn: socket.socket, payload: Mapping[str, Any]) -> None:
    data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    conn.sendall(data)


def _recv_json_line(conn: socket.socket, *, max_bytes: int = 64 * 1024 * 1024) -> dict[str, Any] | None:
    timeout = conn.gettimeout()
    deadline = None if timeout is None else time.monotonic() + timeout
    data = bytearray()
    while len(data) <= max_bytes:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("live feed read deadline")
            conn.settimeout(left)
        buf = conn.recv(min(65536, max_bytes + 1 - len(data)))
        if not buf:
            return None
        nl = buf.find(b"\n")
        if nl >= 0:
            data.extend(buf[:nl])
            return json.loads(data)
        data.extend(buf)
    raise ValueError("live feed message too large")


class LiveFeedServer:
    """Serve read-only cached/subscribed bars from a running minute_flow daemon."""

    def __init__(self, sock_path: Path, handler: Callable[[dict[str, Any]], dict[str, Any]]):
        self.sock_path = Path(sock_path)
        self._handler = handler
        self._stop = threading.Event()
        self._workers = set()
        self._workers_lock = threading.Condition()
        self._sock: socket.socket | None = None
        self._identity = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if len(os.fsencode(self.sock_path)) >= 108:
            raise ValueError("Unix socket path must be shorter than 108 bytes")
        self.sock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.sock_path.exists():
            existing = self.sock_path.lstat()
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.getuid():
                raise RuntimeError(f"live feed path is not an owned socket: {self.sock_path}")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.5)
                try:
                    probe.connect(str(self.sock_path))
                except ConnectionRefusedError:
                    self.sock_path.unlink()
                else:
                    raise RuntimeError(f"live feed socket already active: {self.sock_path}")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(self.sock_path))
            os.chmod(self.sock_path, 0o600)
            info = self.sock_path.lstat()
            self._identity = (info.st_dev, info.st_ino)
            srv.listen(16)
            srv.settimeout(0.5)
        except BaseException:
            srv.close()
            raise
        self._sock = srv
        self._thread = threading.Thread(target=self._serve_loop, name="minute-flow-uds", daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self.close()
            raise

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            with self._workers_lock:
                self._workers_lock.wait_for(lambda: len(self._workers) < 2 or self._stop.is_set())
                if self._stop.is_set():
                    return
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._workers_lock:
                worker = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
                self._workers.add(worker)
                try:
                    worker.start()
                except RuntimeError:
                    self._workers.remove(worker)
                    conn.close()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            req = _recv_json_line(conn, max_bytes=32 * 1024)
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

            with self._workers_lock:
                self._workers.discard(threading.current_thread())
                self._workers_lock.notify()

    def close(self) -> None:
        self._stop.set()
        with self._workers_lock:
            self._workers_lock.notify_all()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join()
        with self._workers_lock:
            workers = list(self._workers)
        for worker in workers:
            worker.join()
        if self._sock is None:
            return
        self._sock = None
        try:
            info = self.sock_path.lstat()
            if self._identity == (info.st_dev, info.st_ino):
                self.sock_path.unlink()
        except FileNotFoundError:
            pass


def query_live_feed(
    payload: Mapping[str, Any],
    sock_path: Path | None = None,
    *,
    timeout: float = 10.0,
    require_response: bool = False,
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
            if require_response:
                raise RuntimeError("minute_flow returned an incomplete response")
            return None
        return resp
    except (ConnectionRefusedError, FileNotFoundError):
        return None
    except (OSError, ValueError) as exc:
        if require_response:
            raise RuntimeError("minute_flow request failed") from exc
        return None
    finally:
        try:
            cli.close()
        except OSError:
            pass


def probe_live_feed(sock_path: Path | None = None, *, timeout: float = 0.5) -> dict[str, Any] | None:
    return query_live_feed({"op": "ping"}, sock_path=sock_path, timeout=timeout)
