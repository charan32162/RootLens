"""Redis implementations of KeyValueStore, WorkQueue and ReliableQueue. UNVERIFIED - see integrations/__init__.py.

Queues:
- `RedisWorkQueue` is the raw RPUSH/LPOP list used for simulation commands and the dead-letter list.
- `RedisStreamQueue` is the reliable incident queue: a consumer group over a stream, where a claimed
  message stays in the pending-entries list until XACK, abandoned messages are recovered with
  XAUTOCLAIM, and retries are scheduled in a sorted set (durable with AOF).
- `ReliableListQueue` preserves the pre-Stage-3 RPUSH/LPOP behaviour behind ROOTLENS_QUEUE_MODE=list
  as a rollback path; it has no pending list, so `IncidentProcessor.reconcile()` remains its recovery.

Delivery is at-least-once, never exactly-once. Verify with tests/contract and tests/integration.
"""

from __future__ import annotations

import json
import math
import time
import uuid
from typing import Any

import redis

from rootlens.ports import Delivery, WorkQueue


def _text(value: object) -> str | None:
    """Redis stubs type replies as `bytes | str`; this client uses decode_responses=True."""
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else str(value)


# Fencing: the token embeds a per-acquisition epoch issued atomically, so a token from an older
# acquisition can never renew or release a lock that a newer owner holds.
_ACQUIRE_FENCED = """
local epoch = redis.call('INCR', KEYS[2])
local token = ARGV[1] .. ':' .. epoch
if redis.call('SET', KEYS[1], token, 'NX', 'PX', ARGV[2]) then
  return token
end
return false
"""


def _id_tuple(value: str) -> tuple[int, int]:
    """Compare stream ids numerically: '10-0' is newer than '9-0' (string order says otherwise)."""
    ms, _, seq = str(value).partition("-")
    try:
        return int(ms), int(seq or 0)
    except ValueError:
        return 0, 0


class RedisKeyValueStore:
    _RELEASE = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
    _RENEW = ("if redis.call('get', KEYS[1]) == ARGV[1] then "
              "return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end")

    def __init__(self, client: redis.Redis, prefix: str = "rootlens:") -> None:
        self._r = client
        self._p = prefix
        self._release = client.register_script(self._RELEASE)
        self._renew = client.register_script(self._RENEW)
        self._acquire_fenced = client.register_script(_ACQUIRE_FENCED)

    @classmethod
    def from_url(cls, url: str, prefix: str = "rootlens:") -> "RedisKeyValueStore":
        return cls(redis.Redis.from_url(url, decode_responses=True), prefix)

    def _k(self, key: str) -> str:
        return self._p + key

    @staticmethod
    def _ms(ttl_s: float) -> int:
        return max(1, math.ceil(ttl_s * 1000))

    def set_nx(self, key: str, value: str, ttl_s: float) -> bool:
        return bool(self._r.set(self._k(key), value, nx=True, px=self._ms(ttl_s)))

    def get(self, key: str) -> str | None:
        return _text(self._r.get(self._k(key)))

    def set(self, key: str, value: str, ttl_s: float | None = None) -> None:
        self._r.set(self._k(key), value, px=None if ttl_s is None else self._ms(ttl_s))

    def delete(self, key: str) -> None:
        self._r.delete(self._k(key))

    def incr(self, key: str, ttl_s: float | None = None) -> int:
        pipe = self._r.pipeline()
        pipe.incr(self._k(key))
        if ttl_s is not None:
            pipe.pexpire(self._k(key), self._ms(ttl_s), nx=True)     # only set the TTL on first increment
        return int(pipe.execute()[0])

    def acquire_lock(self, name: str, ttl_s: float, *, owner: str | None = None) -> str | None:
        if owner is None:
            token = uuid.uuid4().hex
            return token if self._r.set(self._k(f"lock:{name}"), token, nx=True,
                                        px=self._ms(ttl_s)) else None
        issued = self._acquire_fenced(keys=[self._k(f"lock:{name}"), self._k(f"lockseq:{name}")],
                                      args=[owner, self._ms(ttl_s)])
        return None if issued in (None, False) else str(issued)

    def renew_lock(self, name: str, token: str, ttl_s: float) -> bool:
        return bool(self._renew(keys=[self._k(f"lock:{name}")], args=[token, self._ms(ttl_s)]))

    def lock_token(self, name: str) -> str | None:
        return _text(self._r.get(self._k(f"lock:{name}")))

    def release_lock(self, name: str, token: str) -> bool:
        return bool(self._release(keys=[self._k(f"lock:{name}")], args=[token]))

    def break_lock(self, name: str) -> bool:
        """Force-release a lock. Administrative/test only: incident processing never calls it."""
        return bool(self._r.delete(self._k(f"lock:{name}")))

    def ping(self) -> bool:
        return bool(self._r.ping())


class RedisWorkQueue:
    def __init__(self, client: redis.Redis, prefix: str = "rootlens:q:") -> None:
        self._r, self._p = client, prefix

    @classmethod
    def from_url(cls, url: str, prefix: str = "rootlens:q:") -> "RedisWorkQueue":
        return cls(redis.Redis.from_url(url, decode_responses=True), prefix)

    def enqueue(self, queue: str, item: str) -> None:
        self._r.rpush(self._p + queue, item)

    def dequeue(self, queue: str) -> str | None:
        return _text(self._r.lpop(self._p + queue))

    def size(self, queue: str) -> int:
        return int(self._r.llen(self._p + queue))


class RedisStreamQueue:
    """Consumer-group stream queue with pending recovery and delayed retries.

    Keys: `<prefix><queue>` (stream), `<prefix><queue>:retry` (sorted set of due retries).
    Stream entries carry `item` and `attempts` (delivery attempts already made).
    """

    def __init__(self, client: redis.Redis, *, group: str = "rootlens-workers",
                 prefix: str = "rootlens:q:", maxlen: int = 10_000) -> None:
        self._r, self._group, self._p, self._maxlen = client, group, prefix, maxlen
        self._ensured: set[str] = set()

    @classmethod
    def from_url(cls, url: str, *, group: str = "rootlens-workers",
                 prefix: str = "rootlens:q:", maxlen: int = 10_000) -> "RedisStreamQueue":
        return cls(redis.Redis.from_url(url, decode_responses=True), group=group, prefix=prefix, maxlen=maxlen)

    # ---- keys ------------------------------------------------------------------------------
    def _stream(self, queue: str) -> str:
        return self._p + queue

    def _retries(self, queue: str) -> str:
        return self._stream(queue) + ":retry"

    # ---- group bootstrap -------------------------------------------------------------------
    def _ensure(self, queue: str) -> None:
        """Create the consumer group once per process; BUSYGROUP means another process won the race."""
        if queue in self._ensured:
            return
        try:
            self._r.xgroup_create(self._stream(queue), self._group, id="0", mkstream=True)
        except redis.exceptions.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        self._ensured.add(queue)

    # ---- producer --------------------------------------------------------------------------
    def enqueue(self, queue: str, item: str) -> str:
        self._ensure(queue)
        # No MAXLEN here on purpose: an approximate cap can trim an entry that is still pending,
        # which makes it unrecoverable (see docs/QUEUE_RETENTION.md). Retention is an explicit,
        # provably-safe operation in `trim`.
        return str(self._r.xadd(self._stream(queue), {"item": item, "attempts": 0}))

    def schedule_retry(self, queue: str, item: str, *, attempts: int, delay_s: float) -> None:
        """One scheduled retry per (queue, item); a newer failure replaces the earlier one."""
        member = json.dumps({"q": queue, "i": item}, separators=(",", ":"), sort_keys=True)
        self._r.zadd(self._retries(queue), {member: time.time() + max(0.0, delay_s), })
        # Attach the attempt count in a parallel field so promote_due does not need a second lookup.
        self._r.hset(self._retries(queue) + ":attempts", member, int(attempts))

    # ---- consumer --------------------------------------------------------------------------
    def _call(self, queue: str, fn: Any) -> Any:
        """Run a command, recreating the consumer group once if Redis lost the stream (NOGROUP).

        Without this, a flush or a Redis restart without persistence would poison the process's
        cached group name and the worker would keep failing instead of resuming.
        """
        try:
            return fn()
        except redis.exceptions.ResponseError as exc:
            message = str(exc)
            if "NOGROUP" not in message and "no such key" not in message.lower():
                raise
            self._ensured.discard(queue)
            self._ensure(queue)
            return fn()

    def claim(self, queue: str, consumer: str, *, count: int = 1, block_ms: int = 0) -> list[Delivery]:
        def read() -> Any:
            self._ensure(queue)
            return self._r.xreadgroup(self._group, consumer, {self._stream(queue): ">"},
                                      count=max(1, count), block=block_ms or None)

        response = self._call(queue, read)
        return [self._delivery(queue, mid, fields)
                for _stream, entries in (response or []) for mid, fields in entries if fields]

    def ack(self, queue: str, *delivery_ids: str) -> int:
        return int(self._r.xack(self._stream(queue), self._group, *delivery_ids)) if delivery_ids else 0

    def recover(self, queue: str, consumer: str, *, min_idle_ms: int, count: int = 100) -> list[Delivery]:
        """Re-claim entries that another consumer (or a dead process) left pending."""
        def reclaim() -> list[Delivery]:
            self._ensure(queue)
            cursor: str = "0-0"
            found: list[Delivery] = []
            while len(found) < count:
                response = self._r.xautoclaim(self._stream(queue), self._group, consumer,
                                              min_idle_time=max(0, int(min_idle_ms)), start_id=cursor,
                                              count=count)
                cursor, messages = response[0], response[1]
                found.extend(self._delivery(queue, mid, fields) for mid, fields in messages if fields)
                if str(cursor) in ("0-0", "0") or not messages:
                    break
            return found

        return self._call(queue, reclaim)

    def promote_due(self, queue: str) -> int:
        """Move due retries back into the stream. XADD precedes ZREM so a crash duplicates, never loses."""
        due = self._r.zrangebyscore(self._retries(queue), 0, time.time(), start=0, num=100)
        attempts_key = self._retries(queue) + ":attempts"
        promoted = 0
        for raw in due:
            if not isinstance(raw, str):
                continue
            payload = json.loads(raw)
            if payload.get("q") != queue:
                continue
            raw_attempts = self._r.hget(attempts_key, raw)
            try:
                attempts = int(raw_attempts or payload.get("a") or 0)
            except (TypeError, ValueError):
                attempts = 0
            self._r.xadd(self._stream(queue), {"item": payload["i"], "attempts": attempts})
            self._r.zrem(self._retries(queue), raw)
            self._r.hdel(attempts_key, raw)
            promoted += 1
        return promoted

    def size(self, queue: str) -> int:
        """Undelivered + delivered-but-unacknowledged entries (not the raw stream length)."""
        def outstanding() -> int:
            self._ensure(queue)
            for group in self._r.xinfo_groups(self._stream(queue)):
                if group.get("name") == self._group:
                    pending = int(group.get("pending") or 0)
                    lag = group.get("lag")
                    return pending + (int(lag) if lag is not None else 0)
            return 0

        return int(self._call(queue, outstanding))

    def trim(self, queue: str, *, keep_min: int = 1000, max_age_s: float = 86400.0) -> int:
        """Trim only entries that are provably settled, and refuse when that cannot be proven.

        The boundary is the *smallest* of three upper bounds:
          - the oldest pending id (a pending message is never trimmed away),
          - the id just after the retention window (entries newer than max_age_s are kept),
          - the id of the keep_min-th newest entry (a floor of keep_min entries is kept).
        If any of them is unknown, nothing is trimmed.
        """
        stream = self._stream(queue)
        self._ensure(queue)
        if not self._r.exists(stream):
            return 0
        length = int(self._r.xlen(stream))
        floor = max(0, int(keep_min))
        if length <= floor:
            return 0
        group = next((g for g in self._r.xinfo_groups(stream) if g.get("name") == self._group), None)
        if group is None:
            return 0
        if int(group.get("pending") or 0) > 0:
            summary = self._r.xpending(stream, self._group)
            oldest = summary.get("min") if isinstance(summary, dict) else None
            if not oldest:
                return 0                                        # pending exists but its id is unknown
            boundary = str(oldest)
        else:
            last = str(group.get("last-delivered-id") or "0-0")
            if last in ("0-0", "0"):
                return 0                                        # nothing delivered yet: unprovable
            boundary = last
        if floor:
            newest = self._r.xrevrange(stream, count=floor)
            if newest and len(newest) >= floor:
                boundary = min(boundary, str(newest[-1][0]), key=_id_tuple)
        if max_age_s and max_age_s > 0:
            cutoff_ms = int((time.time() - max_age_s) * 1000)
            boundary = min(boundary, f"{max(0, cutoff_ms)}-0", key=_id_tuple)
        if boundary in ("0-0", "0"):
            return 0
        return int(self._r.xtrim(stream, minid=boundary, approximate=False))

    # ---- helpers ---------------------------------------------------------------------------
    def _delivery(self, queue: str, delivery_id: str, fields: dict[str, str]) -> Delivery:
        try:
            made = int(fields.get("attempts", 0))
        except (TypeError, ValueError):
            made = 0
        # The entry field counts processing retries; XPENDING counts every delivery, including
        # redelivery after a crash. The larger number is the honest attempt count.
        attempts = max(made + 1, self._times_delivered(queue, str(delivery_id)), 1)
        return Delivery(queue=queue, id=str(delivery_id), item=str(fields.get("item", "")), attempts=attempts)

    def _times_delivered(self, queue: str, delivery_id: str) -> int:
        try:
            rows = self._r.xpending_range(self._stream(queue), self._group,
                                          min=delivery_id, max=delivery_id, count=1)
        except redis.exceptions.ResponseError:
            return 0
        if not rows:
            return 0
        try:
            return int(rows[0].get("times_delivered") or 0)
        except (TypeError, ValueError):
            return 0


class ReliableListQueue:
    """Rollback adapter (ROOTLENS_QUEUE_MODE=list): RPUSH/LPOP with no pending list.

    `ack` is a no-op because LPOP already removed the message, retries are immediate, and
    `recover` returns nothing - exactly the Stage 2 behaviour, where reconcile() is the only
    recovery path. Kept so the queue switch can be reverted by configuration, not a code revert.
    """

    def __init__(self, queue: WorkQueue) -> None:
        self._queue = queue

    def enqueue(self, queue: str, item: str) -> str:
        self._queue.enqueue(queue, item)
        return ""

    def claim(self, queue: str, consumer: str, *, count: int = 1, block_ms: int = 0) -> list[Delivery]:
        item = self._queue.dequeue(queue)
        return [] if item is None else [Delivery(queue=queue, id=uuid.uuid4().hex, item=item, attempts=1)]

    def ack(self, queue: str, *delivery_ids: str) -> int:
        return 0

    def schedule_retry(self, queue: str, item: str, *, attempts: int, delay_s: float) -> None:
        self._queue.enqueue(queue, item)          # no delay: legacy behaviour

    def recover(self, queue: str, consumer: str, *, min_idle_ms: int, count: int = 100) -> list[Delivery]:
        return []

    def promote_due(self, queue: str) -> int:
        return 0

    def size(self, queue: str) -> int:
        return self._queue.size(queue)

    def trim(self, queue: str, *, keep_min: int = 1000, max_age_s: float = 86400.0) -> int:
        """No pending list exists in this mode, so no settled boundary can be proven: never trim."""
        return 0
