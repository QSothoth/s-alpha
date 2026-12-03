"""Serialized, reconnectable read-only OpenD session with subscription replay."""
import fcntl
import os
from pathlib import Path
import tempfile
import threading
import time


class SubscriptionLimit(RuntimeError):
    pass


class BudgetedContext:
    """Serialize quota check + subscribe across local quote consumers."""

    def __init__(self, ctx):
        self.ctx = ctx

    def __getattr__(self, method):
        return getattr(self.ctx, method)

    def subscribe(self, codes, types, *args, **kwargs):
        root = Path(tempfile.gettempdir()) / f"minute-flow-{os.getuid()}"
        root.mkdir(mode=0o700, exist_ok=True)
        if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
            raise RuntimeError("unsafe quote lock directory")
        with (root / "quota.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ret, state = self.ctx.query_subscription(is_all_conn=False)
            if ret != 0:
                raise RuntimeError(f"subscription quota unavailable: {state}")
            additional = sum(len(set(codes) - set(state["sub_list"].get(kind, ()))) for kind in set(types))
            if additional > min(300 - state["total_used"], state["remain"]):
                raise SubscriptionLimit("OpenD subscription budget exhausted")
            return self.ctx.subscribe(codes, types, *args, **kwargs)


class Quotes:
    METHODS = frozenset({"subscribe", "unsubscribe", "get_cur_kline", "request_trading_days",
                         "get_stock_basicinfo", "get_option_event", "get_option_chain",
                         "get_market_snapshot", "get_capital_flow"})

    def __init__(self, factory, ok, allowed=None):
        self.allowed = self.METHODS if allowed is None else self.METHODS.intersection(allowed)
        self.factory = factory
        self.ok = ok
        self.ctx = None
        self.closed = False
        self.active = {}
        self.condition = threading.Condition()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
            self._disconnect()

    def _disconnect(self):
        ctx, self.ctx = self.ctx, None
        if ctx is not None:
            ctx.close()

    def checked(self, method, *args, **kwargs):
        ret, data = getattr(self.ctx, method)(*args, **kwargs)
        if ret != self.ok:
            if method == "get_cur_kline" and any(
                message in str(data).lower() for message in ("no data", "无数据", "没有数据", "暂无数据")
            ):
                return ret, None
            raise RuntimeError(f"{method}: {data}")
        return ret, data

    def _connect(self):
        self.ctx = self.factory()
        try:
            for codes, types in self.active:
                self.checked("subscribe", list(codes), list(types), subscribe_push=False)
                self.active[codes, types] = time.monotonic()
        except Exception:
            self._disconnect()
            raise

    def __getattr__(self, method):
        if method not in self.allowed:
            raise AttributeError(method)

        def call(*args, **kwargs):
            key = (tuple(args[0]), tuple(args[1])) if method in ("subscribe", "unsubscribe") else None
            failures = 0
            with self.condition:
                while not self.closed:
                    try:
                        if self.ctx is None:
                            self._connect()
                        if method == "unsubscribe" and key in self.active:
                            remaining = self.active[key] + 61 - time.monotonic()
                            if remaining > 0:
                                self.condition.wait(remaining)
                                continue
                        result = self.checked(method, *args, **kwargs)
                        if method == "subscribe":
                            self.active[key] = time.monotonic()
                        elif method == "unsubscribe":
                            self.active.pop(key, None)
                        return result
                    except SubscriptionLimit:
                        raise
                    except Exception:
                        self._disconnect()
                        failures += 1
                        if failures == 3:
                            raise
                        self.condition.wait(5 * failures)
                raise RuntimeError("quote session closed")
        return call
