"""
Batch 63b: a Redis cache that never takes the site down.

settings.CACHES["default"]["BACKEND"] = "common.cache.SafeRedisCache"

Every call goes to Redis as usual. If Redis does not answer (stopped, restarting, network), the call is served
from this process's own memory instead, a warning is logged (at most once a minute), and Redis is not tried again
for RETRY_SECONDS, so requests stay fast. When Redis is back, calls go to it again by themselves.
While Redis is down, rate limits and cached settings are per worker (as before CACHES existed); nothing fails.

Connection / read timeouts default to 1 second (override in CACHES OPTIONS: socket_connect_timeout, socket_timeout).
Celery is separate: with Redis down, background jobs wait; logins and APIs keep working.
"""
import logging
import threading
import time

from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.core.cache.backends.locmem import LocMemCache
from django.core.cache.backends.redis import RedisCache

logger = logging.getLogger(__name__)
RETRY_SECONDS = 30
WARN_EVERY = 60


class SafeRedisCache(RedisCache):
    def __init__(self, server, params):
        params = dict(params or {})
        options = dict(params.get("OPTIONS") or {})
        options.setdefault("socket_connect_timeout", 1)
        options.setdefault("socket_timeout", 1)
        options.setdefault("retry_on_timeout", False)
        params["OPTIONS"] = options
        super().__init__(server, params)
        self._fallback = LocMemCache("safe-redis-fallback", {
            "TIMEOUT": params.get("TIMEOUT", 300), "KEY_PREFIX": params.get("KEY_PREFIX", ""),
            "VERSION": params.get("VERSION", 1), "OPTIONS": {"MAX_ENTRIES": 5000}})
        self._down_until = 0.0
        self._warned_at = 0.0
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- state
    @property
    def redis_down(self):
        return time.monotonic() < self._down_until

    def _failed(self, op, exc):
        now = time.monotonic()
        with self._lock:
            self._down_until = now + RETRY_SECONDS
            warn = now - self._warned_at >= WARN_EVERY
            if warn:
                self._warned_at = now
        if warn:
            logger.warning("Redis cache unreachable (%s: %s). Using in-process memory for %ss.", op,
                           exc.__class__.__name__, RETRY_SECONDS)

    def _call(self, op, *args, **kwargs):
        if not self.redis_down:
            try:
                return getattr(super(), op)(*args, **kwargs)
            except Exception as exc:                           # noqa: BLE001 - any Redis / socket error
                if isinstance(exc, ValueError) and op in ("incr", "decr"):
                    raise                                       # missing key: normal cache behaviour
                self._failed(op, exc)
        return getattr(self._fallback, op)(*args, **kwargs)

    # ---------------------------------------------------------------- cache API
    def add(self, key, value, timeout=DEFAULT_TIMEOUT, version=None):
        return self._call("add", key, value, timeout, version)

    def get(self, key, default=None, version=None):
        return self._call("get", key, default, version)

    def set(self, key, value, timeout=DEFAULT_TIMEOUT, version=None):
        return self._call("set", key, value, timeout, version)

    def touch(self, key, timeout=DEFAULT_TIMEOUT, version=None):
        return self._call("touch", key, timeout, version)

    def delete(self, key, version=None):
        return self._call("delete", key, version)

    def get_many(self, keys, version=None):
        return self._call("get_many", keys, version)

    def has_key(self, key, version=None):
        return self._call("has_key", key, version)

    def incr(self, key, delta=1, version=None):
        return self._call("incr", key, delta, version)

    def decr(self, key, delta=1, version=None):
        return self._call("decr", key, delta, version)

    def set_many(self, data, timeout=DEFAULT_TIMEOUT, version=None):
        return self._call("set_many", data, timeout, version)

    def delete_many(self, keys, version=None):
        return self._call("delete_many", keys, version)

    def clear(self):
        try:
            self._fallback.clear()
        except Exception:                                      # noqa: BLE001
            pass
        return self._call("clear")
