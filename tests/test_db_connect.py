"""First connection to Postgres, against a fake pool (no server needed)."""

import asyncio
import contextlib
import ssl
import sys
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest

import nx
from nx.db import DB

URL = "postgresql://nx:s3cret@h1:5432,h2:5433/app?password=s3cret2"


class FakePool:
    """Raises `errors` one by one, then connects."""

    def __init__(self, *errors: Exception) -> None:
        self.errors = list(errors)

    @contextlib.asynccontextmanager
    async def acquire(self) -> AsyncIterator[None]:
        if self.errors:
            raise self.errors.pop(0)
        yield


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> DB:
    monkeypatch.setenv("NX_POSTGRES_URL", URL)
    monkeypatch.delenv("NX_POSTGRES_REPLICA_URL", raising=False)
    nx.initialize(standalone=True)
    monkeypatch.setattr(nx.db, "_pool", None)
    monkeypatch.setattr(sys.modules["nx.db"], "CONNECT_RETRY_DELAY", 0.01)
    return nx.db


def use_pool(monkeypatch: pytest.MonkeyPatch, pool: FakePool) -> None:
    async def create_pool(_url: str) -> Any:
        return pool

    monkeypatch.setattr(nx.db, "_create_pool", create_pool)


async def test_unavailable_server_is_retried(
    db: DB, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = FakePool(
        ConnectionRefusedError("refused"),
        TimeoutError(),
        asyncpg.CannotConnectNowError("starting up"),
        asyncpg.TooManyConnectionsError("too many clients"),
    )
    use_pool(monkeypatch, pool)

    await db._connect()  # noqa: SLF001

    assert db._pool is pool  # noqa: SLF001
    log = capsys.readouterr().err
    assert log.count("h1:5432,h2:5433/app") == 4
    assert "TimeoutError" in log  # its str() is empty
    assert "s3cret" not in log


@pytest.mark.parametrize(
    "error",
    [
        asyncpg.InvalidPasswordError("login failed"),
        FileNotFoundError("no client certificate"),
        PermissionError("unreadable client key"),
        ssl.SSLCertVerificationError("self-signed certificate"),
    ],
)
async def test_permanent_error_exits_without_logging_the_password(
    db: DB,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    use_pool(monkeypatch, FakePool(error))

    with pytest.raises(SystemExit):
        await db._connect()  # noqa: SLF001

    log = capsys.readouterr().err
    assert "h1:5432,h2:5433/app" in log
    assert "s3cret" not in log


async def test_acquire_timeout_limits_the_retries(
    db: DB, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_pool(monkeypatch, FakePool(*[ConnectionRefusedError()] * 1000))

    async with asyncio.timeout(5):
        with pytest.raises(ConnectionError, match="pool timeout"):
            async with db.acquire(timeout=0.05):  # type: ignore[arg-type]
                pass
