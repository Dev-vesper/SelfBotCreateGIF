from __future__ import annotations

import threading
import asyncio
import time
import functools
import pickle
import os
import logging
import hashlib
import zlib
import inspect
from collections import OrderedDict, defaultdict, deque
from typing import Optional, Callable, Any, Dict, Tuple, NamedTuple, TypeVar, ParamSpec

# typing niceties
P = ParamSpec("P")
R = TypeVar("R")

logger = logging.getLogger("microcache_v2")
if not logger.handlers:
    # basic logging to stderr if user hasn't configured
    logging.basicConfig(level=logging.INFO)


class CacheEntry(NamedTuple):
    value: Any
    ts: float
    ttl: Optional[float]


class Stats:
    def __init__(self):
        self.hits = 0
        self.misses = 0
        self.stale_hits = 0
        self.sets = 0
        self.evictions = 0

    def snapshot(self) -> Dict[str, int]:
        return {
            "hits": int(self.hits),
            "misses": int(self.misses),
            "stale_hits": int(self.stale_hits),
            "sets": int(self.sets),
            "evictions": int(self.evictions),
        }


# Backend protocol / interface
class CacheBackend:
    """Abstract minimal backend interface. Implementations should be safe for use
    from either sync or async decorators depending on context.
    Methods may be blocking (sync) or non-blocking depending on implementation.
    """

    def get(self, key: str) -> Optional[CacheEntry]:
        raise NotImplementedError

    def set(self, key: str, value: Any, ttl: Optional[float]) -> None:
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def keys(self) -> list:
        raise NotImplementedError

    def clear(self) -> None:
        raise NotImplementedError

    def approx_size_bytes(self) -> Optional[int]:
        """Optional: return approximate memory usage in bytes. """
        return None

    def info(self) -> Dict[str, Any]:
        return {}


# In-memory backend
class InMemoryBackend(CacheBackend):
    def __init__(
        self,
        max_items: Optional[int] = 1024,
        max_bytes: Optional[int] = None,
        strategy: str = "LRU",
    ):
        self.max_items = max_items
        self.max_bytes = max_bytes
        self.strategy = strategy.upper()
        self._lock = threading.RLock()
        # core structures
        # for LRU/FIFO we use OrderedDict: key -> CacheEntry
        self._store: "OrderedDict[str, CacheEntry]" = OrderedDict()
        # for LFU keep counts
        self._freq: Dict[str, int] = defaultdict(int)
        # approximate size tracking
        self._approx_bytes = 0

    def _estimate_size(self, value: Any) -> int:
        try:
            b = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
            return len(b)
        except Exception:
            try:
                return len(repr(value))
            except Exception:
                return 0

    def get(self, key: str) -> Optional[CacheEntry]:
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            # LRU: move to end as MRU
            if self.strategy == "LRU":
                try:
                    self._store.move_to_end(key)
                except Exception:
                    pass
            # LFU: increment frequency
            if self.strategy == "LFU":
                self._freq[key] += 1
            return entry

    def set(self, key: str, value: Any, ttl: Optional[float]) -> None:
        with self._lock:
            old = self._store.get(key)
            if old is not None:
                # adjust size
                try:
                    self._approx_bytes -= self._estimate_size(old.value)
                except Exception:
                    pass
            entry = CacheEntry(value=value, ts=time.monotonic(), ttl=ttl)
            self._store[key] = entry
            if self.strategy == "LRU":
                try:
                    self._store.move_to_end(key)
                except Exception:
                    pass
            if self.strategy == "LFU":
                self._freq[key] = self._freq.get(key, 0) + 1
            # update size
            try:
                self._approx_bytes += self._estimate_size(value)
            except Exception:
                pass
            self._evict_if_needed_locked()

    def delete(self, key: str) -> None:
        with self._lock:
            ent = self._store.pop(key, None)
            if ent is not None:
                try:
                    self._approx_bytes -= self._estimate_size(ent.value)
                except Exception:
                    pass
            self._freq.pop(key, None)

    def keys(self) -> list:
        with self._lock:
            return list(self._store.keys())

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._freq.clear()
            self._approx_bytes = 0

    def approx_size_bytes(self) -> Optional[int]:
        with self._lock:
            return self._approx_bytes

    def _evict_if_needed_locked(self) -> None:
        # call with lock held
        # evict by count
        if self.max_items is not None:
            while len(self._store) > self.max_items:
                self._evict_one_locked()
        # evict by bytes
        if self.max_bytes is not None:
            while self._approx_bytes > self.max_bytes and len(self._store) > 0:
                self._evict_one_locked()

    def _evict_one_locked(self) -> None:
        # remove an entry according to strategy
        if not self._store:
            return
        if self.strategy == "LRU" or self.strategy == "FIFO":
            # pop oldest (FIFO) or least recently used (LRU stored oldest at beginning)
            k, v = self._store.popitem(last=False)
            try:
                self._approx_bytes -= self._estimate_size(v.value)
            except Exception:
                pass
            self._freq.pop(k, None)
        elif self.strategy == "LFU":
            # find smallest freq
            key_min = min(self._freq.items(), key=lambda kv: kv[1])[0]
            val = self._store.pop(key_min, None)
            self._freq.pop(key_min, None)
            if val is not None:
                try:
                    self._approx_bytes -= self._estimate_size(val.value)
                except Exception:
                    pass
        else:
            # default: pop oldest
            k, v = self._store.popitem(last=False)
            try:
                self._approx_bytes -= self._estimate_size(v.value)
            except Exception:
                pass

    def info(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "len": len(self._store),
                "max_items": self.max_items,
                "max_bytes": self.max_bytes,
                "approx_bytes": self._approx_bytes,
                "strategy": self.strategy,
            }


# File persistence backend (best-effort but logs errors)
class FileBackend(CacheBackend):
    def __init__(self, path: str, compress: bool = False):
        self.path = path
        self.compress = compress
        self._lock = threading.RLock()
        self._store: Dict[str, Tuple[Any, float, Optional[float]]] = {}
        # try load
        try:
            if os.path.exists(self.path):
                with open(self.path, "rb") as f:
                    raw = f.read()
                    if self.compress:
                        try:
                            raw = zlib.decompress(raw)
                        except Exception as e:
                            logger.exception("FileBackend: failed to decompress on load: %s", e)
                    obj = pickle.loads(raw)
                    if isinstance(obj, dict):
                        self._store = obj
        except Exception as e:
            logger.exception("FileBackend: failed to load persisted cache: %s", e)

    def _persist(self) -> None:
        try:
            with self._lock:
                raw = pickle.dumps(self._store, protocol=pickle.HIGHEST_PROTOCOL)
                if self.compress:
                    raw = zlib.compress(raw)
                tmp = self.path + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(raw)
                os.replace(tmp, self.path)
        except Exception as e:
            logger.exception("FileBackend: error while persisting cache: %s", e)

    def get(self, key: str) -> Optional[CacheEntry]:
        with self._lock:
            v = self._store.get(key)
            if v is None:
                return None
            return CacheEntry(value=v[0], ts=v[1], ttl=v[2])

    def set(self, key: str, value: Any, ttl: Optional[float]) -> None:
        with self._lock:
            self._store[key] = (value, time.monotonic(), ttl)
            # persist synchronously to keep file consistent
            self._persist()

    def delete(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)
            self._persist()

    def keys(self) -> list:
        with self._lock:
            return list(self._store.keys())

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._persist()

    def approx_size_bytes(self) -> Optional[int]:
        try:
            with self._lock:
                raw = pickle.dumps(self._store, protocol=pickle.HIGHEST_PROTOCOL)
                return len(raw)
        except Exception:
            return None

    def info(self) -> Dict[str, Any]:
        with self._lock:
            return {"len": len(self._store), "path": self.path}


# Optional Redis backend (best-effort; requires redis package)
class RedisBackend(CacheBackend):
    def __init__(self, redis_client):
        # redis_client should be a redis.StrictRedis or compatible client
        self.client = redis_client

    def get(self, key: str) -> Optional[CacheEntry]:
        raw = self.client.get(key)
        if raw is None:
            return None
        try:
            obj = pickle.loads(raw)
            return CacheEntry(value=obj[0], ts=obj[1], ttl=obj[2])
        except Exception:
            return None

    def set(self, key: str, value: Any, ttl: Optional[float]) -> None:
        try:
            payload = pickle.dumps((value, time.monotonic(), ttl), protocol=pickle.HIGHEST_PROTOCOL)
            self.client.set(key, payload)
        except Exception:
            logger.exception("RedisBackend: set failed")

    def delete(self, key: str) -> None:
        try:
            self.client.delete(key)
        except Exception:
            logger.exception("RedisBackend: delete failed")

    def keys(self) -> list:
        try:
            return [k.decode() if isinstance(k, bytes) else k for k in self.client.keys()]
        except Exception:
            return []

    def clear(self) -> None:
        # cautious: we don't know namespace; not implemented
        raise NotImplementedError("RedisBackend.clear not implemented")

    def approx_size_bytes(self) -> Optional[int]:
        return None


# key function

def _default_keyfunc(func: Callable[..., Any], args: tuple, kwargs: dict) -> str:
    h = hashlib.sha256()
    h.update(func.__module__.encode("utf-8", errors="ignore"))
    h.update(b"|")
    h.update(func.__qualname__.encode("utf-8", errors="ignore"))
    h.update(b"|")
    for a in args:
        try:
            h.update(pickle.dumps(a, protocol=pickle.HIGHEST_PROTOCOL))
        except Exception:
            h.update(repr(a).encode("utf-8", errors="ignore"))
    for k, v in sorted(kwargs.items()):
        h.update(k.encode("utf-8", errors="ignore") if isinstance(k, str) else pickle.dumps(k))
        h.update(b"=")
        try:
            h.update(pickle.dumps(v, protocol=pickle.HIGHEST_PROTOCOL))
        except Exception:
            h.update(repr(v).encode("utf-8", errors="ignore"))
    return h.hexdigest()


# Decorator implementations (sync and async separate)

def microcache(
    *,
    backend: Optional[CacheBackend] = None,
    ttl: Optional[float] = None,
    stale_while_revalidate: Optional[float] = None,
    keyfunc: Optional[Callable[[Callable[..., Any], tuple, dict], str]] = None,
    strategy: str = "LRU",
    max_items: Optional[int] = 1024,
    max_bytes: Optional[int] = None,
    persist_path: Optional[str] = None,
    compress_persist: bool = False,
    on_set: Optional[Callable[[str, Any], None]] = None,
    on_evict: Optional[Callable[[str, Any], None]] = None,
    on_miss: Optional[Callable[[str], None]] = None,
):
    """Decorator for sync functions. Returns a wrapper preserving signature.

    If backend is None, an InMemoryBackend is created according to strategy/max params.
    If persist_path is provided, FileBackend will be used (wrapping InMemory features is left to user).
    """
    if keyfunc is None:
        keyfunc = _default_keyfunc

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        # create backend if needed
        chosen_backend = backend
        if persist_path is not None:
            # file backend -> acts as primary backend
            chosen_backend = FileBackend(persist_path, compress=compress_persist)
        if chosen_backend is None:
            chosen_backend = InMemoryBackend(max_items=max_items, max_bytes=max_bytes, strategy=strategy)

        stats = Stats()
        # per-key threading locks
        per_key_locks: Dict[str, threading.Lock] = {}
        per_key_locks_lock = threading.RLock()

        def _get_lock_for(key: str) -> threading.Lock:
            with per_key_locks_lock:
                lk = per_key_locks.get(key)
                if lk is None:
                    lk = threading.Lock()
                    per_key_locks[key] = lk
                return lk

        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            key = keyfunc(func, args, kwargs)
            # quick-path: check backend
            ent = chosen_backend.get(key)
            now = time.monotonic()
            if ent is not None:
                # check ttl
                if ent.ttl is None or (now - ent.ts) <= ent.ttl:
                    stats.hits += 1
                    return ent.value  # type: ignore
                # expired; check SWR window
                age = now - ent.ts
                if stale_while_revalidate is not None and ent.ttl is not None and age <= ent.ttl + stale_while_revalidate:
                    stats.stale_hits += 1
                    # background refresh
                    def _bg():
                        lk = _get_lock_for(key)
                        acquired = lk.acquire(blocking=False)
                        if not acquired:
                            return
                        try:
                            try:
                                val = func(*args, **kwargs)
                                chosen_backend.set(key, val, ttl)
                                if on_set:
                                    try:
                                        on_set(key, val)
                                    except Exception:
                                        logger.exception("on_set hook failed")
                                stats.sets += 1
                            except Exception:
                                logger.exception("background refresh failed for key %s", key)
                        finally:
                            try:
                                lk.release()
                            except Exception:
                                pass
                    threading.Thread(target=_bg, daemon=True).start()
                    return ent.value  # return stale
                # hard expired -> fall through to recompute
            # miss path
            if on_miss:
                try:
                    on_miss(key)
                except Exception:
                    logger.exception("on_miss hook failed")
            lk = _get_lock_for(key)
            with lk:
                # double-check after acquiring lock
                ent2 = chosen_backend.get(key)
                now2 = time.monotonic()
                if ent2 is not None and (ent2.ttl is None or (now2 - ent2.ts) <= ent2.ttl):
                    stats.hits += 1
                    return ent2.value  # type: ignore
                # compute
                stats.misses += 1
                result = func(*args, **kwargs)
                chosen_backend.set(key, result, ttl)
                stats.sets += 1
                return result

        # attach helper attributes
        def clear() -> None:
            chosen_backend.clear()

        def delete(*a, **kw) -> None:
            k = keyfunc(func, a, kw)
            chosen_backend.delete(k)

        def info() -> Dict[str, Any]:
            return {"backend": chosen_backend.info(), "stats": stats.snapshot()}

        wrapper.clear = clear
        wrapper.delete = delete
        wrapper.info = info
        wrapper._backend = chosen_backend
        wrapper._stats = stats
        return wrapper

    return decorator


# Async variant: similar semantics but uses asyncio locks for per-key stampede protection

def async_microcache(
    *,
    backend: Optional[CacheBackend] = None,
    ttl: Optional[float] = None,
    stale_while_revalidate: Optional[float] = None,
    keyfunc: Optional[Callable[[Callable[..., Any], tuple, dict], str]] = None,
    strategy: str = "LRU",
    max_items: Optional[int] = 1024,
    max_bytes: Optional[int] = None,
    persist_path: Optional[str] = None,
    compress_persist: bool = False,
    on_set: Optional[Callable[[str, Any], None]] = None,
    on_evict: Optional[Callable[[str, Any], None]] = None,
    on_miss: Optional[Callable[[str], None]] = None,
):
    if keyfunc is None:
        keyfunc = _default_keyfunc

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        chosen_backend = backend
        if persist_path is not None:
            chosen_backend = FileBackend(persist_path, compress=compress_persist)
        if chosen_backend is None:
            chosen_backend = InMemoryBackend(max_items=max_items, max_bytes=max_bytes, strategy=strategy)

        stats = Stats()
        per_key_alocks: Dict[str, asyncio.Lock] = {}
        per_key_alocks_lock = threading.RLock()  # creation protected by thread lock

        async def _get_alock_for(key: str) -> asyncio.Lock:
            with per_key_alocks_lock:
                lk = per_key_alocks.get(key)
                if lk is None:
                    lk = asyncio.Lock()
                    per_key_alocks[key] = lk
                return lk

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            key = keyfunc(func, args, kwargs)
            ent = chosen_backend.get(key)
            now = time.monotonic()
            if ent is not None:
                if ent.ttl is None or (now - ent.ts) <= ent.ttl:
                    stats.hits += 1
                    return ent.value  # type: ignore
                age = now - ent.ts
                if stale_while_revalidate is not None and ent.ttl is not None and age <= ent.ttl + stale_while_revalidate:
                    stats.stale_hits += 1
                    # background refresh via asyncio.create_task
                    async def _bg_async():
                        alock = await _get_alock_for(key)
                        if alock.locked():
                            return
                        async with alock:
                            try:
                                val = await func(*args, **kwargs)
                                chosen_backend.set(key, val, ttl)
                                if on_set:
                                    try:
                                        on_set(key, val)
                                    except Exception:
                                        logger.exception("on_set hook failed")
                                stats.sets += 1
                            except Exception:
                                logger.exception("async background refresh failed for %s", key)
                    try:
                        asyncio.create_task(_bg_async())
                    except RuntimeError:
                        # no running loop; run in thread as fallback
                        def _bg_thread():
                            loop = asyncio.new_event_loop()
                            try:
                                val = loop.run_until_complete(func(*args, **kwargs))
                                chosen_backend.set(key, val, ttl)
                            except Exception:
                                logger.exception("fallback bg thread failed")
                            finally:
                                try:
                                    loop.close()
                                except Exception:
                                    pass
                        threading.Thread(target=_bg_thread, daemon=True).start()
                    return ent.value  # stale return
            # miss path
            if on_miss:
                try:
                    on_miss(key)
                except Exception:
                    logger.exception("on_miss hook failed")
            alock = await _get_alock_for(key)
            async with alock:
                ent2 = chosen_backend.get(key)
                now2 = time.monotonic()
                if ent2 is not None and (ent2.ttl is None or (now2 - ent2.ts) <= ent2.ttl):
                    stats.hits += 1
                    return ent2.value  # type: ignore
                stats.misses += 1
                result = await func(*args, **kwargs)
                chosen_backend.set(key, result, ttl)
                stats.sets += 1
                return result

        def clear() -> None:
            chosen_backend.clear()

        async def delete(*a, **kw) -> None:
            k = keyfunc(func, a, kw)
            chosen_backend.delete(k)

        def info() -> Dict[str, Any]:
            return {"backend": chosen_backend.info(), "stats": stats.snapshot()}

        wrapper.clear = clear
        wrapper.delete = delete
        wrapper.info = info
        wrapper._backend = chosen_backend
        wrapper._stats = stats
        return wrapper

    return decorator


# Small self-test when run as script
if __name__ == "__main__":
    import random

    @microcache(ttl=1.0, stale_while_revalidate=2.0, max_items=8, strategy="LRU")
    def slow(x):
        print("compute", x)
        time.sleep(0.3)
        return {"x": x, "v": random.random()}

    print("first call")
    print(slow(1))
    print("second (cached)")
    print(slow(1))
    time.sleep(1.2)
    print("after TTL (stale) -> should return stale and refresh in bg")
    print(slow(1))
    print("info:", slow.info())

    async def async_demo():
        @async_microcache(ttl=0.7, stale_while_revalidate=1.5)
        async def async_slow(x):
            print("async compute", x)
            await asyncio.sleep(0.2)
            return {"x": x, "v": random.random()}

        print(await async_slow(2))
        print(await async_slow(2))
        await asyncio.sleep(0.8)
        print(await async_slow(2))
        print("async info:", async_slow.info())

    asyncio.run(async_demo())
