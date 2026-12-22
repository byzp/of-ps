"""请求触发的整数计数衰减；不创建线程或定时器。"""

import threading
import time


class DecayingCounter:
    __slots__ = ("interval", "decrement", "count", "updated")

    def __init__(self, interval, decrement, now=None):
        if interval <= 0 or decrement <= 0:
            raise ValueError("counter interval and decrement must be positive")
        self.interval = interval
        self.decrement = decrement
        self.count = 0
        self.updated = time.monotonic() if now is None else now

    def value(self, now):
        periods = int((now - self.updated) // self.interval)
        return max(0, self.count - periods * self.decrement)

    def hit(self, now=None):
        now = time.monotonic() if now is None else now
        periods = int((now - self.updated) // self.interval)
        self.count = max(0, self.count - periods * self.decrement)
        self.updated = now if not self.count else self.updated + periods * self.interval
        self.count += 1
        return self.count


class IpRateLimiter:
    def __init__(self, settings):
        self.limit, self.interval, self.decrement = settings
        if self.limit < 0 or self.interval <= 0 or self.decrement <= 0:
            raise ValueError("invalid HTTP rate limit")
        self.counters = {}
        self._next_cleanup = 0
        self._lock = threading.Lock()

    def limited(self, ip, now=None):
        if not self.limit:
            return False
        with self._lock:
            now = time.monotonic() if now is None else now
            if now >= self._next_cleanup:
                expired = [key for key, counter in self.counters.items() if not counter.value(now)]
                for key in expired:
                    del self.counters[key]
                self._next_cleanup = now + self.interval
            counter = self.counters.get(ip)
            if counter is None:
                counter = self.counters[ip] = DecayingCounter(self.interval, self.decrement, now)
            return counter.hit(now) >= self.limit
