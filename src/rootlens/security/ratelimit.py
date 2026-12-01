"""Fixed-window rate limiter on top of the KeyValueStore port (Redis INCR + EXPIRE in production)."""

from __future__ import annotations

from rootlens.errors import RootLensError
from rootlens.ports import KeyValueStore
from rootlens.runtime import Clock


class RateLimitExceeded(RootLensError):
    code = "rate_limited"
    retryable = True


class RateLimiter:
    def __init__(self, kv: KeyValueStore, clock: Clock, limit: int, window_s: int = 60) -> None:
        self._kv, self._clock, self._limit, self._window = kv, clock, limit, window_s

    def check(self, identity: str) -> int:
        bucket = int(self._clock.now().timestamp() // self._window)
        count = self._kv.incr(f"rl:{identity}:{bucket}", ttl_s=self._window * 2)
        if count > self._limit:
            raise RateLimitExceeded("rate limit exceeded", identity=identity, limit=self._limit)
        return self._limit - count
