"""Concurrent cache misses of one key must compute it once (no stampede)."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time

from spip.datastore import KeyedGates, _TtlCache


def test_concurrent_misses_load_once_and_distinct_keys_do_not_block():
    cache, calls, lock = _TtlCache(60), [], threading.Lock()

    def loader(key):
        def load():
            with lock:
                calls.append(key)
            time.sleep(0.2)
            return key
        return load

    with ThreadPoolExecutor(32) as pool:
        start = time.monotonic()
        results = list(pool.map(lambda i: cache.get_or_load(('k', i % 2), loader(('k', i % 2))), range(32)))
        elapsed = time.monotonic() - start
    assert sorted(calls) == [('k', 0), ('k', 1)]
    assert results == [('k', i % 2) for i in range(32)]
    assert elapsed < 1.0  # the two keys load in parallel, not one after another


def test_failed_load_releases_the_gate_and_is_not_cached():
    cache = _TtlCache(60)
    def boom():
        raise RuntimeError('database down')
    for _ in range(2):
        try:
            cache.get_or_load(('x',), boom)
        except RuntimeError:
            pass
    assert cache.get_or_load(('x',), lambda: 'ok') == 'ok'
    assert KeyedGates()._gates == {} and cache._gates._gates == {}


def test_bounded_cache_evicts_oldest():
    cache = _TtlCache(60, max_entries=2)
    for i in range(3):
        cache.put((i,), i)
    assert cache.get((0,)) is None and cache.get((2,)) == 2
