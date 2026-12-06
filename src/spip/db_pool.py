"""Process-wide, bounded PostgreSQL connection pools (one per DSN).

Opening a connection per request costs a TLS handshake plus SCRAM authentication,
which saturated a 0.25 vCPU API task, and left the number of database connections
unbounded until RDS refused new clients. A pooled connection keeps the same
transaction semantics as ``with psycopg.connect(url)``: the block commits on
success and rolls back on error, so ``SET LOCAL`` / ``set_config(..., true)``
tenant context and transaction advisory locks never outlive one block.

``SPIP_DB_POOL_SIZE`` caps connections per process (``0`` disables pooling);
``SPIP_DB_POOL_TIMEOUT`` bounds the wait for a free connection, after which
``PoolTimeout`` is raised and the API answers 503 instead of queueing forever.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import threading

_pools: dict[str, object] = {}
_lock = threading.Lock()


def pool_size() -> int:
    return int(os.environ.get('SPIP_DB_POOL_SIZE', '8'))


def _pool(url: str, size: int):
    with _lock:
        pool = _pools.get(url)
        if pool is None:
            from psycopg_pool import ConnectionPool
            pool = ConnectionPool(url, min_size=1, max_size=size, open=True, name='spip',
                                  check=ConnectionPool.check_connection, max_idle=300)
            _pools[url] = pool
        return pool


@contextmanager
def connection(url: str):
    """Yield one connection inside one transaction (commit on success, rollback on error)."""
    size = pool_size()
    if size <= 0:
        import psycopg
        with psycopg.connect(url) as conn:
            yield conn
        return
    timeout = float(os.environ.get('SPIP_DB_POOL_TIMEOUT', '10'))
    with _pool(url, size).connection(timeout=timeout) as conn:
        yield conn


def close_all() -> None:
    with _lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()
