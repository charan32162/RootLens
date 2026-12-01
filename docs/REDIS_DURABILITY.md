# Redis durability (Stage 3)

Status: configuration changed in both Compose files and verified by restarting Redis
with queued messages (`tests/integration/test_80_redis_restart.py`).

## 1. The failure being fixed

The development Redis ran with persistence disabled (`--save ""`, no AOF) and the
integration Redis stored its AOF on `tmpfs`. Both mean the queue is empty after any
Redis restart: pending deliveries, the retry ZSET and the dead-letter list vanish. With
at-least-once delivery that is still lost work in the transport; recovery then depends
entirely on the PostgreSQL sweeper.

## 2. Chosen configuration

| Stack | Persistence | fsync | Data path |
|---|---|---|---|
| Development (`docker-compose.yml`) | AOF (`appendonly yes`, RDB preamble) | `everysec` | named volume `redisdata` |
| Integration (`docker-compose.integration.yml`) | AOF (`appendonly yes`, RDB preamble) | `always` | named volume `redis-test-data` |

Integration uses `always` for determinism: a restart test must not be able to lose the
last second of writes. Development uses `everysec` because it is the normal
production trade-off (≈1 s of acknowledged writes can be lost) and because the incident
rows in PostgreSQL are the real source of truth.

The integration `tmpfs` mount was removed: a `tmpfs` directory is discarded when the
container stops, so an AOF there survives a crash but not a graceful restart. The
restart test failed for exactly that reason before the named volume was added.

The test session flushes Redis DB 0 and DB 15 when it starts, so the persistent volume
does not leak state between runs. Flushing is safe because these are disposable
services — the development Redis is never flushed.

## 3. What survives what

| Event | Queue data | Notes |
|---|---|---|
| `docker restart redis` (AOF, volume) | stream, PEL, retry ZSET, DLQ | verified |
| `docker kill` (SIGKILL) then start | same, minus at most the unflushed tail | AOF replay on start |
| Container removed and recreated (same volume) | same | volume outlives the container |
| Host reboot | same | volume is on disk |
| Keys deleted / flushed mid-run | nothing — but the worker heals | see §4 |
| Volume deleted | all queue data lost; incidents survive in PostgreSQL | sweeper re-dispatches |

## 4. Consumer self-healing after key loss

A consumer group lives inside the stream key. If Redis loses the stream (flush, eviction,
restore of an older AOF), every `XREADGROUP`/`XINFO`/`XAUTOCLAIM` fails with `NOGROUP`
and the worker's cached "group ensured" flag is a lie. Previously that poisoned the
process until restart.

`RedisStreamQueue` now wraps `claim`, `recover` and `size` in a single retry: on
`NOGROUP` (or `no such key`) it drops the cached flag, recreates the group with
`XGROUP CREATE ... MKSTREAM`, and retries once. The worker therefore keeps running and
resumes as soon as data exists again. Covered by
`tests/integration/test_50_streams.py::test_queue_recreates_its_group_when_redis_loses_the_stream`.

## 5. Durability guarantees and limits

- **Not zero data loss.** `everysec` allows ≈1 s of lost writes; a crash between fsyncs
  loses the tail. `always` narrows this to the last command but is slower.
- **AOF is not a backup.** `FLUSHALL`, a wrong volume mount or a deleted volume destroys
  the queue; only the PostgreSQL incident rows survive.
- **No Redis authentication.** Both stacks bind to loopback only
  (`127.0.0.1:56379`; the development stack publishes no Redis port). Redis has no
  `requirepass`; do not expose it.
- **AOF growth.** No `auto-aof-rewrite-*` tuning was done; Redis defaults apply.
  Long-running deployments should monitor AOF size.
- **Stream trimming.** Entries are acked but never trimmed, so the stream grows even when
  the queue is idle. A retention policy is future work.
- **RDB snapshots are disabled** in both stacks (`--save ""`); AOF is the only
  mechanism, which is intentional — one mechanism, predictable contents.

## 6. Verification performed

```cmd
docker compose -f infra\docker\docker-compose.integration.yml --project-name rootlens-stage2-it up -d --build --wait postgres-test redis-test api-test worker-test
.venv\Scripts\python.exe -m pytest tests\integration\test_80_redis_restart.py -v
```

The test enqueues two items, restarts the Redis container, reopens the queue with a new
client and asserts both items are still readable and that the consumer group still
exists, then checks the restored `appendonly`/`appendfsync` settings. Result: pass (part
of the 49-test integration run).

Development stack check after the change:

```
$ docker exec rootlens-redis-1 redis-cli CONFIG GET appendonly   -> yes
$ docker exec rootlens-redis-1 redis-cli CONFIG GET appendfsync  -> everysec
$ docker exec rootlens-redis-1 redis-cli DBSIZE                 -> 0
```

The development Redis database was empty before and after the volume was introduced; no
data was migrated, moved or deleted, and the PostgreSQL volume was not touched.
