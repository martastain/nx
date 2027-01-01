import asyncio
import contextlib
import datetime as dt
import os
import socket
import sys
import uuid
from typing import Any
from urllib.parse import urlparse

import asyncpg
import pytest
import pytest_asyncio

import nx

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("nx_integration"),
]


async def test_db_round_trips_postgres_codecs() -> None:
    table_name = f"test_db_codecs_{uuid.uuid4().hex}"
    payload = {"message": "hello", "value": 42}
    event_id = uuid.uuid4()
    happened_at = dt.datetime.now(dt.UTC).replace(microsecond=0)

    await nx.db.execute(
        f"""
        CREATE TABLE {table_name} (
            id uuid PRIMARY KEY,
            payload jsonb NOT NULL,
            happened_at timestamptz NOT NULL
        )
        """
    )

    try:
        await nx.db.execute(
            f"""
            INSERT INTO {table_name} (id, payload, happened_at)
            VALUES ($1, $2, $3)
            """,
            event_id,
            payload,
            happened_at,
        )

        row = await nx.db.fetchrow(
            f"""
            SELECT id, payload, happened_at
            FROM {table_name}
            WHERE id = $1
            """,
            event_id,
        )
    finally:
        await nx.db.execute(f"DROP TABLE IF EXISTS {table_name}")

    assert row is not None
    assert row["id"] == event_id.hex
    assert row["payload"] == payload
    assert row["happened_at"] == happened_at


async def test_db_reuses_connection_inside_transaction() -> None:
    async with nx.db.transaction() as outer_connection:
        assert nx.db.is_in_transaction is True

        async with nx.db.acquire() as reused_connection:
            assert reused_connection is outer_connection

        async with nx.db.transaction() as nested_connection:
            assert nested_connection is outer_connection

        statement = await nx.db.prepare("SELECT $1::int + 1")
        result = await statement.fetchval(41)

    assert nx.db.is_in_transaction is False
    assert result == 42


async def test_savepoint_isolates_a_statement_error_and_its_hooks() -> None:
    calls: list[str] = []

    async def hook(name: str) -> None:
        calls.append(name)

    async with nx.db.transaction() as conn:
        await nx.db.execute(
            "CREATE TEMP TABLE items (id int PRIMARY KEY) ON COMMIT DROP"
        )
        await nx.db.execute("INSERT INTO items VALUES (1)")
        await nx.db.on_commit(lambda: hook("before"))

        async def insert_batch() -> None:
            async with nx.db.transaction(savepoint=True) as nested:
                assert nested is conn
                await nx.db.on_commit(lambda: hook("discard"))
                await nx.db.execute("INSERT INTO items VALUES (2)")
                await nx.db.execute("INSERT INTO items VALUES (1)")

        with pytest.raises(asyncpg.UniqueViolationError):
            await insert_batch()

        assert await conn.fetchval("SELECT count(*) FROM items") == 1
        async with nx.db.transaction(savepoint=True):
            await nx.db.execute("INSERT INTO items VALUES (2)")
            await nx.db.on_commit(lambda: hook("keep"))
        await nx.db.on_commit(lambda: hook("after"))
        assert calls == []

    assert calls == ["before", "keep", "after"]


async def test_released_savepoint_still_depends_on_outer_commit() -> None:
    calls: list[str] = []

    async def hook() -> None:
        calls.append("committed")

    async def rollback() -> None:
        async with nx.db.transaction(savepoint=True):
            assert nx.db.is_in_transaction
            async with nx.db.transaction(savepoint=True):
                await nx.db.on_commit(hook)
            raise RuntimeError("rollback")

    with pytest.raises(RuntimeError, match="rollback"):
        await rollback()
    assert calls == []


async def test_db_iterate_streams_rows() -> None:
    table_name = f"test_db_iterate_{uuid.uuid4().hex}"

    await nx.db.execute(f"CREATE TABLE {table_name} (value integer NOT NULL)")

    try:
        await nx.db.executemany(
            f"INSERT INTO {table_name} (value) VALUES ($1)",
            [(1,), (2,), (3,)],
        )

        rows = [
            row
            async for row in nx.db.iterate(
                f"SELECT value FROM {table_name} ORDER BY value"
            )
        ]
    finally:
        await nx.db.execute(f"DROP TABLE IF EXISTS {table_name}")

    assert [row["value"] for row in rows] == [1, 2, 3]


async def test_exhausted_pool_fails_instead_of_hanging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys.modules["nx.db"], "ACQUIRE_TIMEOUT", 0.2)
    monkeypatch.setenv("NX_POSTGRES_POOL_SIZE", "1")
    nx.initialize(standalone=True)

    async with asyncio.timeout(5):
        # The loop holds the only connection
        async with contextlib.aclosing(nx.db.iterate("SELECT 1")) as rows:
            async for _ in rows:
                with pytest.raises(ConnectionError, match="pool timeout"):
                    await nx.db.execute("SELECT 1")
                with pytest.raises(ConnectionError, match="pool timeout"):
                    await anext(nx.db.iterate("SELECT 1"))

        # In a transaction both use its connection
        async with nx.db.transaction():
            async for _ in nx.db.iterate("SELECT 1"):
                await nx.db.execute("SELECT 1")


async def test_on_commit_runs_hooks_after_the_outermost_commit() -> None:
    calls: list[str] = []

    async def hook(name: str) -> None:
        # Runs on the same connection, no longer in a transaction
        assert nx.db.is_in_transaction is False
        calls.append(name)

    async with nx.db.transaction():
        await nx.db.on_commit(lambda: hook("outer"))
        async with nx.db.transaction():
            await nx.db.on_commit(lambda: hook("nested"))
        assert calls == []

    assert calls == ["outer", "nested"]


async def test_on_commit_drops_hooks_on_rollback() -> None:
    calls: list[str] = []

    async def hook() -> None:
        calls.append("hook")

    async def failing_transaction() -> None:
        async with nx.db.transaction():
            await nx.db.on_commit(hook)
            raise RuntimeError("rollback")

    with pytest.raises(RuntimeError, match="rollback"):
        await failing_transaction()

    assert calls == []

    # The hooks of a rolled back transaction don't leak into the next one
    async with nx.db.transaction():
        pass
    assert calls == []


async def test_on_commit_runs_at_once_outside_a_transaction() -> None:
    calls: list[str] = []

    async def hook() -> None:
        calls.append("hook")

    await nx.db.on_commit(hook)
    assert calls == ["hook"]

    # Holding a connection is not a transaction
    async with nx.db.acquire():
        await nx.db.on_commit(hook)
        assert calls == ["hook", "hook"]


async def test_on_commit_failing_hook_does_not_stop_the_others() -> None:
    calls: list[str] = []

    async def failing() -> None:
        raise RuntimeError("hook failed")

    async def hook() -> None:
        calls.append("hook")

    async with nx.db.transaction():
        await nx.db.on_commit(failing)
        await nx.db.on_commit(hook)

    assert calls == ["hook"]


async def test_on_commit_hook_can_create_an_index_concurrently() -> None:
    table_name = f"test_db_hook_{uuid.uuid4().hex}"

    async def create_index() -> None:
        await nx.db.execute(
            f"CREATE INDEX CONCURRENTLY {table_name}_idx ON {table_name}(value)"
        )

    try:
        async with nx.db.transaction():
            await nx.db.execute(f"CREATE TABLE {table_name} (value integer)")
            await nx.db.on_commit(create_index)

        rows = await nx.db.fetch(
            "SELECT indexname FROM pg_indexes WHERE tablename = $1", table_name
        )
    finally:
        await nx.db.execute(f"DROP TABLE IF EXISTS {table_name}")

    assert [row["indexname"] for row in rows] == [f"{table_name}_idx"]


async def test_advisory_xact_lock_blocks_until_the_holder_commits() -> None:
    key = f"test:{uuid.uuid4().hex}"
    order: list[str] = []
    holding = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with nx.db.transaction():
            await nx.db.advisory_xact_lock(key)
            holding.set()
            await release.wait()
            order.append("holder")

    async def waiter() -> None:
        await holding.wait()
        async with nx.db.transaction():
            await nx.db.advisory_xact_lock(key)
            order.append("waiter")

    tasks = [asyncio.create_task(holder()), asyncio.create_task(waiter())]
    await holding.wait()
    await asyncio.sleep(0.2)
    assert order == []  # the waiter is blocked
    release.set()
    await asyncio.gather(*tasks)

    assert order == ["holder", "waiter"]


async def test_advisory_xact_lock_shared_locks_do_not_block_each_other() -> None:
    key = f"test:{uuid.uuid4().hex}"

    async with nx.db.transaction():
        await nx.db.advisory_xact_lock(key, shared=True)
        async with nx.db.transaction(force_new=True):
            await asyncio.wait_for(
                nx.db.advisory_xact_lock(key, shared=True), timeout=2
            )


async def test_advisory_xact_lock_requires_a_transaction() -> None:
    with pytest.raises(RuntimeError, match="requires a transaction"):
        await nx.db.advisory_xact_lock("test:no-transaction")


async def test_db_iterate_sees_the_writes_of_its_transaction() -> None:
    table_name = f"test_db_iterate_tx_{uuid.uuid4().hex}"

    await nx.db.execute(f"CREATE TABLE {table_name} (value integer NOT NULL)")
    try:
        async with nx.db.transaction():
            await nx.db.execute(f"INSERT INTO {table_name} VALUES (1), (2)")
            values = []
            async for row in nx.db.iterate(f"SELECT value FROM {table_name}"):
                values.append(row["value"])
                # The connection stays usable while the cursor is open
                await nx.db.fetch("SELECT 1")
    finally:
        await nx.db.execute(f"DROP TABLE IF EXISTS {table_name}")

    assert sorted(values) == [1, 2]


async def test_db_sets_tcp_timeout_on_pool_connections() -> None:
    async with nx.db.acquire() as conn:
        sock = conn._con._transport.get_extra_info("socket")  # noqa: SLF001
        if sock.family not in (socket.AF_INET, socket.AF_INET6):
            pytest.skip("not a TCP connection")
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        if hasattr(socket, "TCP_USER_TIMEOUT"):
            timeout = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT)
            assert timeout == nx.config.postgres_tcp_timeout * 1000


@pytest_asyncio.fixture
async def replica(
    monkeypatch: pytest.MonkeyPatch, nx_integration: dict[str, str]
) -> None:
    """NX_POSTGRES_REPLICA_URL, or else the test Postgres posing as a replica."""
    url = os.environ.get("NX_POSTGRES_REPLICA_URL")
    if url is None:
        url = nx_integration["postgres_url"]
        sep = "&" if "?" in url else "?"
        # asyncpg passes unknown DSN parameters on as server settings
        url = f"{url}{sep}default_transaction_read_only=on"
    monkeypatch.setenv("NX_POSTGRES_REPLICA_URL", url)
    nx.initialize(standalone=True)


async def _on_replica(**kwargs: bool) -> bool:
    # On by default in a hot standby and in the posing replica, off on the primary
    row = await nx.db.fetchrow("SHOW transaction_read_only", **kwargs)
    assert row is not None
    return row[0] == "on"


@pytest.mark.usefixtures("replica")
async def test_readonly_queries_use_the_replica() -> None:
    assert await _on_replica(readonly=True) is True
    assert await _on_replica() is False

    rows = [
        row async for row in nx.db.iterate("SHOW transaction_read_only", readonly=True)
    ]
    assert rows[0][0] == "on"


@pytest.mark.usefixtures("replica")
async def test_replica_sees_the_writes_of_the_primary() -> None:
    table_name = f"test_db_replica_{uuid.uuid4().hex}"

    try:
        # One commit, so the replica never shows the table without the row
        async with nx.db.transaction():
            await nx.db.execute(f"CREATE TABLE {table_name} (value integer NOT NULL)")
            await nx.db.execute(f"INSERT INTO {table_name} VALUES (42)")
        # Streaming replication is asynchronous: wait for it to catch up
        for _ in range(50):
            exists = await nx.db.fetchrow(
                "SELECT to_regclass($1) IS NOT NULL", table_name, readonly=True
            )
            if exists and exists[0]:
                break
            await asyncio.sleep(0.1)
        rows = await nx.db.fetch(f"SELECT value FROM {table_name}", readonly=True)
        assert [row["value"] for row in rows] == [42]

        async with nx.db.acquire(readonly=True) as conn:
            with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
                await conn.execute(f"INSERT INTO {table_name} VALUES (1)")
    finally:
        await nx.db.execute(f"DROP TABLE IF EXISTS {table_name}")


@pytest.mark.usefixtures("replica")
async def test_readonly_inside_a_transaction_stays_on_the_primary() -> None:
    async with nx.db.transaction():
        assert await _on_replica(readonly=True) is False


@pytest.mark.usefixtures("replica")
async def test_readonly_iterate_joins_a_replica_transaction() -> None:
    async with nx.db.acquire(readonly=True) as conn, conn.transaction():
        pid = await conn.fetchval("SELECT pg_backend_pid()")
        rows = [
            row async for row in nx.db.iterate("SELECT pg_backend_pid()", readonly=True)
        ]
        assert rows[0][0] == pid


@pytest.mark.usefixtures("replica")
async def test_writes_nested_in_a_readonly_block_go_to_the_primary() -> None:
    async with nx.db.acquire(readonly=True) as replica_conn:
        async with nx.db.acquire(readonly=True) as nested:
            assert nested is replica_conn
        assert await _on_replica() is False
        assert nx.db.is_in_transaction is False


async def test_dead_replica_trips_the_breaker(
    monkeypatch: pytest.MonkeyPatch, nx_integration: dict[str, str]
) -> None:
    _ = nx_integration
    # Nothing listens on port 1
    monkeypatch.setenv("NX_POSTGRES_REPLICA_URL", "postgresql://nx:nx@127.0.0.1:1/nx")
    nx.initialize(standalone=True)

    assert await _on_replica(readonly=True) is False  # fell back to the primary
    replica_pool = nx.db._replica_pool  # noqa: SLF001
    assert replica_pool is not None

    attempts = 0

    class DeadPool:
        async def acquire(self, **_: Any) -> Any:
            nonlocal attempts
            attempts += 1
            raise ConnectionRefusedError

    nx.db._replica_pool = DeadPool()  # type: ignore[assignment]  # noqa: SLF001
    try:
        # Tripped: the replica is not tried again until the period ends
        assert await _on_replica(readonly=True) is False
        assert attempts == 0

        nx.db._replica_down_until = 0.0  # noqa: SLF001
        assert await _on_replica(readonly=True) is False
        assert attempts == 1
    finally:
        nx.db._replica_pool = replica_pool  # noqa: SLF001


async def test_silent_replica_falls_back_within_the_connect_timeout(
    monkeypatch: pytest.MonkeyPatch, nx_integration: dict[str, str]
) -> None:
    _ = nx_integration
    connects = 0

    # Accepts connections and never answers, like a hung server
    async def ignore(_r: asyncio.StreamReader, _w: asyncio.StreamWriter) -> None:
        nonlocal connects
        connects += 1
        await asyncio.sleep(3600)

    server = await asyncio.start_server(ignore, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(sys.modules["nx.db"], "CONNECT_TIMEOUT", 0.5)
    # One slot: the other reads queue behind the hung connect
    monkeypatch.setenv("NX_POSTGRES_POOL_SIZE", "1")
    monkeypatch.setenv(
        "NX_POSTGRES_REPLICA_URL", f"postgresql://nx:nx@127.0.0.1:{port}/nx"
    )
    nx.initialize(standalone=True)

    async def five_reads() -> list[bool]:
        # Uncapped, the queued reads would wait one connect timeout each
        async with asyncio.timeout(1.5):
            return await asyncio.gather(*(_on_replica(readonly=True) for _ in range(5)))

    try:
        assert await five_reads() == [False] * 5
        assert nx.db._replica_down_until > 0  # noqa: SLF001

        # Retry period over: one read probes, the others use the primary
        connects = 0
        nx.db._replica_down_until = 1.0  # noqa: SLF001
        assert await five_reads() == [False] * 5
        assert connects == 1
    finally:
        server.close()


async def test_lost_replica_connection_trips_the_breaker(
    monkeypatch: pytest.MonkeyPatch, nx_integration: dict[str, str]
) -> None:
    primary = urlparse(nx_integration["postgres_url"])
    writers: list[asyncio.StreamWriter] = []

    # The replica: a proxy to the primary that the test can cut
    async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()

    async def forward(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        up_r, up_w = await asyncio.open_connection(
            primary.hostname, primary.port or 5432
        )
        writers.extend((w, up_w))
        with contextlib.suppress(OSError):
            await asyncio.gather(pipe(r, up_w), pipe(up_r, w))

    server = await asyncio.start_server(forward, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    replica = primary._replace(
        netloc=f"{primary.netloc.split('@')[0]}@127.0.0.1:{port}"
    )
    sep = "&" if replica.query else "?"
    monkeypatch.setenv(
        "NX_POSTGRES_REPLICA_URL",
        f"{replica.geturl()}{sep}default_transaction_read_only=on",
    )
    nx.initialize(standalone=True)

    async def query_while_the_replica_dies() -> None:
        async with nx.db.acquire(readonly=True) as conn:
            query = asyncio.create_task(conn.fetch("SELECT pg_sleep(5)"))
            await asyncio.sleep(0.2)
            for w in writers:
                w.transport.abort()  # the replica host is gone
            await query

    try:
        assert await _on_replica(readonly=True) is True
        with pytest.raises(asyncpg.ConnectionDoesNotExistError):
            await query_while_the_replica_dies()
        assert nx.db._replica_down_until > 0  # noqa: SLF001
        assert await _on_replica(readonly=True) is False
    finally:
        server.close()
