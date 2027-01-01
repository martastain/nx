__all__ = ["db"]

import asyncio
import datetime as dt
import socket
import ssl
import sys
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Self, cast

import asyncpg

from nx.config import config
from nx.logging import logger
from nx.utils import json_dumps, json_loads, normalize_uuid

if TYPE_CHECKING:
    from asyncpg.pool import PoolConnectionProxy
    from asyncpg.prepared_stmt import PreparedStatement

_current_connection: ContextVar["PoolConnectionProxy | None"] = ContextVar(
    "_current_connection", default=None
)

# Kept apart from _current_connection, so writes nested in a readonly block
# don't pick up a replica connection
_current_replica: ContextVar["PoolConnectionProxy | None"] = ContextVar(
    "_current_replica", default=None
)

CommitHook = Callable[[], Awaitable[Any]]

# Hooks of the current (outermost) transaction, run after it commits
_commit_hooks: ContextVar[list[CommitHook] | None] = ContextVar(
    "_commit_hooks", default=None
)

_connection_lock = asyncio.Lock()

# Seconds a failing read replica is skipped before it is tried again
REPLICA_RETRY_AFTER = 30

# Seconds to open a connection; asyncpg's default of 60 stalls every waiting
# query when a server stops answering
CONNECT_TIMEOUT = 10

# Seconds to wait for a free pool connection, unless the caller sets a timeout.
# Without a limit, tasks that hold one connection and need a second one can
# wait for each other forever.
ACQUIRE_TIMEOUT = 30

# Seconds between attempts to open the first connection, doubled up to the max
CONNECT_RETRY_DELAY = 1
CONNECT_RETRY_MAX_DELAY = 30

# The server may come back without a config change. Anything else (rejected
# login, missing database, bad URL) is not worth retrying.
_UNAVAILABLE_ERRORS = (
    OSError,  # refused, timed out, DNS
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,  # starting up or shutting down
    asyncpg.TooManyConnectionsError,
    asyncpg.TargetServerAttributeNotMatched,  # failover in progress
)


async def _run_commit_hooks(hooks: list[CommitHook]) -> None:
    # The data is already committed: one failing hook must not skip the others
    # or turn a finished transaction into an error
    for hook in hooks:
        try:
            await hook()
        except Exception:
            logger.traceback("Post-commit hook failed")


def timestamptz_encoder(v: Any) -> str:
    if isinstance(v, int | float):
        return dt.datetime.fromtimestamp(v, tz=dt.UTC).isoformat()
    if isinstance(v, dt.datetime):
        return v.isoformat()
    if isinstance(v, str):
        return dt.datetime.fromisoformat(v).isoformat()
    raise ValueError(f"Unsupported type for timestamptz_encoder: {type(v).__name__}")


def timestamptz_decoder(v: Any) -> dt.datetime:
    if isinstance(v, int | float):
        return dt.datetime.fromtimestamp(v, tz=dt.UTC)
    if isinstance(v, dt.datetime):
        return v
    if isinstance(v, str):
        return dt.datetime.fromisoformat(v)
    raise ValueError


def set_tcp_timeout(conn: asyncpg.Connection, timeout: int) -> None:
    """Drop the connection when the server stops responding for `timeout` seconds.

    Without this, a query on a connection to a dead host (e.g. after a failover)
    hangs until the kernel gives up retransmitting, about 15 minutes.
    Unlike asyncpg's command_timeout, this does not limit long-running queries:
    a live server keeps acknowledging keepalive probes.
    """
    # asyncpg has no public API for socket options
    sock = conn._transport.get_extra_info("socket")  # type: ignore[attr-defined] # noqa: SLF001
    if sock is None or sock.family not in (socket.AF_INET, socket.AF_INET6):
        return  # unix socket
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # On Linux TCP_USER_TIMEOUT decides when to give up, keepalive only probes.
    # Elsewhere (no TCP_USER_TIMEOUT) idle + intvl * cnt ~= timeout.
    for name, value in (
        ("TCP_KEEPIDLE", max(1, timeout // 2)),
        ("TCP_KEEPINTVL", max(1, timeout // 6)),
        ("TCP_KEEPCNT", 3),
        ("TCP_USER_TIMEOUT", timeout * 1000),
    ):
        if hasattr(socket, name):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)


class DB:
    _instance: "DB | None" = None
    _pool: asyncpg.pool.Pool | None = None
    _replica_pool: asyncpg.pool.Pool | None = None
    _replica_down_until: float = 0.0

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        _ = args, kwargs
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cast("Self", cls._instance)

    async def _init_connection(self, conn) -> None:  # type: ignore[no-untyped-def]
        if config.postgres_tcp_timeout:
            set_tcp_timeout(conn, config.postgres_tcp_timeout)
        await conn.set_type_codec(
            "jsonb",
            encoder=json_dumps,
            decoder=json_loads,
            schema="pg_catalog",
        )
        await conn.set_type_codec(
            "uuid",
            encoder=lambda x: normalize_uuid(x, allow_nulls=True),
            decoder=lambda x: normalize_uuid(x, allow_nulls=True),
            schema="pg_catalog",
        )
        await conn.set_type_codec(
            "timestamptz",
            encoder=timestamptz_encoder,
            decoder=timestamptz_decoder,
            schema="pg_catalog",
        )

    async def _create_pool(self, url: str) -> asyncpg.pool.Pool:
        # min_size=0: opens no connection until the first acquire
        return await asyncpg.create_pool(
            url,
            init=self._init_connection,
            min_size=0,
            max_size=config.postgres_pool_size,
            max_inactive_connection_lifetime=config.postgres_max_inactive_connection_lifetime,
            timeout=CONNECT_TIMEOUT,
        )

    async def _wait_for_server(self, pool: asyncpg.pool.Pool, address: str) -> None:
        """Open a connection, retrying with backoff while the server is down."""
        delay = CONNECT_RETRY_DELAY
        while True:
            try:
                async with pool.acquire():
                    return
            except (FileNotFoundError, PermissionError, ssl.SSLCertVerificationError):
                raise  # OSErrors too, but a bad TLS setup: a retry won't fix it
            except _UNAVAILABLE_ERRORS as e:
                logger.warning(
                    f"Database at {address} is unavailable, retrying in {delay}s: {e!r}"
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, CONNECT_RETRY_MAX_DELAY)

    async def _connect(self) -> None:
        """Create the Postgres connection pools."""
        async with _connection_lock:
            if self._pool is not None:
                return  # Double check

            # Never log the URL itself: its userinfo and query can hold a password
            hosts = ",".join(
                f"{h['host']}:{h['port'] or 5432}" for h in config.postgres_url.hosts()
            )
            address = f"{hosts}{config.postgres_url.path or ''}"

            try:
                pool = await self._create_pool(str(config.postgres_url))
                await self._wait_for_server(pool, address)
            except Exception as e:
                logger.error(
                    f"Unrecoverable error while connecting to the database "
                    f"at {address}: {e!r}. Exiting."
                )
                sys.exit(1)

            if config.postgres_replica_url is not None:
                # Not probed: a dead replica trips the breaker on first use
                self._replica_pool = await self._create_pool(
                    str(config.postgres_replica_url)
                )
            self._pool = pool  # last: it marks the pools as ready

    async def _replica_acquire(
        self,
        timeout: int | None,  # noqa: ASYNC109
    ) -> "PoolConnectionProxy | None":
        """A replica connection, or None while the replica is failing.

        After a failure the replica is skipped for REPLICA_RETRY_AFTER seconds,
        then one query probes it while the others stay on the primary, so an
        outage costs one failed connect per period, not one per query.
        """
        now = time.monotonic()
        if self._replica_pool is None or now < self._replica_down_until:
            return None
        if self._replica_down_until:
            self._replica_down_until = now + CONNECT_TIMEOUT  # probing
        # Capped, so queries queued in the pool when the replica fails don't
        # each wait through connect timeouts the breaker no longer sees
        cap = CONNECT_TIMEOUT if timeout is None else min(timeout, CONNECT_TIMEOUT)
        try:
            conn = await self._replica_pool.acquire(timeout=cap)
        except Exception as e:
            # Any connect failure (bad TLS or DSN too) falls back; a timeout
            # does as well, so a full replica pool also sheds to primary
            self._replica_failed(e)
            return None
        self._replica_down_until = 0.0
        return conn

    def _replica_failed(self, e: BaseException) -> None:
        self._replica_down_until = time.monotonic() + REPLICA_RETRY_AFTER
        logger.warning(
            f"Read replica unavailable, using primary for {REPLICA_RETRY_AFTER}s: {e}"
        )

    def _check_replica_lost(self, pool: asyncpg.pool.Pool, e: Exception) -> None:
        # A replica connection that died mid-query: that query fails, later
        # ones go to the primary. One that died idle is reconnected by
        # pool.acquire, where a failure trips the breaker as well.
        if pool is self._replica_pool and isinstance(
            e, asyncpg.PostgresConnectionError
        ):
            self._replica_failed(e)

    async def _pool_acquire(
        self,
        *,
        readonly: bool,
        timeout: int | None,  # noqa: ASYNC109
    ) -> tuple[asyncpg.pool.Pool, "PoolConnectionProxy"]:
        """Acquire a new connection, from the replica if readonly and available."""
        if self._pool is None:
            try:
                async with asyncio.timeout(timeout):
                    await self._connect()
            except TimeoutError as e:
                raise ConnectionError("Database pool timeout") from e
        assert self._pool is not None, "Database pool is not initialized"

        if readonly and (conn := await self._replica_acquire(timeout)) is not None:
            assert self._replica_pool is not None
            return self._replica_pool, conn

        if timeout is None:
            timeout = ACQUIRE_TIMEOUT
        try:
            return self._pool, await self._pool.acquire(timeout=timeout)
        except TimeoutError as e:
            raise ConnectionError("Database pool timeout") from e

    @asynccontextmanager
    async def acquire(
        self,
        *,
        timeout: int | None = None,  # noqa: ASYNC109
        force_new: bool = False,
        readonly: bool = False,
    ) -> AsyncIterator["PoolConnectionProxy"]:
        """Resolve the current connection from the contextvar or acquire a new one.
        If the connection is not available, create a new one.

        With `readonly`, a new connection comes from the read replica (when
        configured and reachable). Its data may lag behind the primary. A
        connection already held on the primary is still used, so reads in a
        transaction see its writes.
        """
        conn = _current_connection.get()
        if not force_new and conn is not None:
            yield conn
            return
        if readonly and not force_new and (conn := _current_replica.get()):
            yield conn
            return

        pool, connection_proxy = await self._pool_acquire(
            readonly=readonly, timeout=timeout
        )

        var = _current_replica if pool is self._replica_pool else _current_connection
        token = var.set(connection_proxy)

        try:
            yield connection_proxy
        except Exception as e:
            self._check_replica_lost(pool, e)
            raise
        finally:
            var.reset(token)
            await pool.release(connection_proxy)

    @asynccontextmanager
    async def transaction(
        self,
        *,
        timeout: int | None = None,  # noqa: ASYNC109
        force_new: bool = False,
        savepoint: bool = False,
    ) -> AsyncIterator["PoolConnectionProxy"]:
        """Acquire a connection from the pool and manage transaction state.

        Nested blocks join the transaction by default. With savepoint=True,
        an exception rolls back only the nested block and its commit hooks.
        Catch the exception outside that block to continue the transaction.
        """
        async with self.acquire(timeout=timeout, force_new=force_new) as connection:
            nested = connection.is_in_transaction()
            if nested and not savepoint:
                yield connection
                return

            # A fresh connection (force_new) has an independent transaction.
            parent_hooks = _commit_hooks.get() if nested else None
            hooks: list[CommitHook] = []
            token = _commit_hooks.set(hooks)
            try:
                async with connection.transaction():
                    yield connection
            finally:
                _commit_hooks.reset(token)
            if parent_hooks is not None:
                # A released savepoint can still be rolled back by its parent.
                parent_hooks.extend(hooks)
                return

            # Only reached when the transaction committed. The connection is
            # still the current one and no longer in a transaction, so hooks
            # can run statements that refuse a transaction block
            # (CREATE INDEX CONCURRENTLY, VACUUM).
            await _run_commit_hooks(hooks)

    async def on_commit(self, hook: CommitHook) -> None:
        """Run `hook` after the current transaction commits (now if there is none).

        Hooks can be added anywhere inside the transaction, also in nested
        `transaction()` blocks, which join the outer one. They run in the
        order they were added, after the outermost transaction commits, and
        are dropped on rollback. An exception in a hook is logged and doesn't
        stop the others: the data is committed by then.
        """
        hooks = _commit_hooks.get()
        if hooks is not None and self.is_in_transaction:
            hooks.append(hook)
        else:
            await hook()

    async def advisory_xact_lock(self, key: str, *, shared: bool = False) -> None:
        """Wait for an advisory lock on `key`, held until the transaction ends.

        Keys are hashed strings, so all callers share one key space: use a
        "<domain>:<id>" prefix to avoid clashes. Shared locks only block,
        and are blocked by, exclusive ones.
        """
        fn = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
        async with self.acquire() as conn:
            # Outside a transaction the lock would be released immediately
            if not conn.is_in_transaction():
                raise RuntimeError("Advisory xact lock requires a transaction")
            await conn.execute(f"SELECT {fn}(hashtextextended($1, 0))", key)

    @property
    def is_in_transaction(self) -> bool:
        """Check if the current connection is in a transaction."""
        conn = _current_connection.get()
        if conn is None:
            return False
        return conn.is_in_transaction()

    async def execute(self, query: str, *args: Any) -> str:
        """Exeuute a query and return the status."""
        async with self.acquire() as conn:
            return await conn.execute(query, *args)

    async def executemany(self, query: str, *args: Any) -> None:
        """Execute a query multiple times and return the result."""
        async with self.acquire() as conn:
            await conn.executemany(query, *args)

    async def prepare(self, query: str, *args: Any) -> "PreparedStatement":
        """Fetch a query and return the result."""
        async with self.acquire() as conn:
            if not conn.is_in_transaction():
                raise RuntimeError("Transaction not started")
            return await conn.prepare(query, *args)

    async def fetch(
        self, query: str, *args: Any, readonly: bool = False
    ) -> list[asyncpg.Record]:
        """Fetch a query and return the result (see `acquire` for readonly)."""
        async with self.acquire(readonly=readonly) as conn:
            return await conn.fetch(query, *args)

    async def fetchrow(
        self, query: str, *args: Any, readonly: bool = False
    ) -> asyncpg.Record | None:
        """Fetch a query and return the first result (see `acquire` for readonly)."""
        async with self.acquire(readonly=readonly) as conn:
            return await conn.fetchrow(query, *args)

    async def iterate(
        self,
        query: str,
        *args: Any,
        timeout: int | None = None,  # noqa: ASYNC109
        readonly: bool = False,
    ) -> AsyncGenerator[asyncpg.Record]:
        """Run a query and yield its rows, read with a cursor.

        Inside a transaction the query runs in it, so it sees the
        transaction's own writes and locks. Otherwise it gets a connection
        of its own, which `timeout` (seconds) waits for, from the read
        replica with `readonly`. It is held until the loop ends, so a query
        in the loop body needs a second one.
        """
        # No context manager and no ContextVar.set() here: a generator may
        # be resumed in, or abandoned by, a different context

        current = _current_connection.get()
        if current is None and readonly:
            current = _current_replica.get()  # as fetch(readonly=True) does
        if current is not None and current.is_in_transaction():
            # Only then: a cursor opened outside a transaction would need its
            # own, left open on the shared connection if the caller stops early
            statement = await current.prepare(query)
            async for record in statement.cursor(*args):
                yield record
            return

        pool, conn = await self._pool_acquire(readonly=readonly, timeout=timeout)
        try:
            async with conn.transaction():
                statement = await conn.prepare(query)
                async for record in statement.cursor(*args):
                    yield record
        except Exception as e:
            self._check_replica_lost(pool, e)
            raise
        finally:
            await pool.release(conn)


db = DB()
