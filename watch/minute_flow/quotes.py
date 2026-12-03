"""Serialized, reconnectable read-only OpenD session with subscription replay."""
import threading
import time


class Quotes:
    def __init__(self, factory, ok):
        self.factory = factory
        self.ok = ok
        self.ctx = None
        self.active = {}
        self.lock = threading.RLock()

    def close(self):
        with self.lock:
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

    def __getattr__(self, method):
        def call(*args, **kwargs):
            with self.lock:
                for attempt in range(3):
                    try:
                        if self.ctx is None:
                            self.ctx = self.factory()
                            for (codes, types) in self.active:
                                self.checked("subscribe", list(codes), list(types), subscribe_push=False)
                                self.active[codes, types] = time.monotonic()
                        if method in ("subscribe", "unsubscribe"):
                            key = tuple(args[0]), tuple(args[1])
                            if method == "unsubscribe" and key in self.active:
                                time.sleep(max(0, self.active[key] + 61 - time.monotonic()))
                        result = self.checked(method, *args, **kwargs)
                        if method == "subscribe":
                            self.active[key] = time.monotonic()
                        elif method == "unsubscribe":
                            self.active.pop(key, None)
                        return result
                    except Exception:
                        self.close()
                        if attempt == 2:
                            raise
                        time.sleep(5 * (attempt + 1))
        return call
