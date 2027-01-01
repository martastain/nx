# nx
Very opinionated set of tools


## PostgreSQL

### First connection

The connection pool is created by the first query. While the server can't be
reached, that query waits and retries with a growing delay (1 to 30 seconds);
`nx.db.acquire(timeout=...)` limits the wait. Errors that a retry won't fix, such
as a rejected password, a missing database or an untrusted certificate, end the
process.

### Connection pool

Each process has up to `NX_POSTGRES_POOL_SIZE` (10) connections. A query that gets
no free connection within 30 seconds raises `ConnectionError`.

A loop over `nx.db.iterate()` holds a connection until it ends, so a query in its
body needs a second one. When many such loops run at once, they can use up the
pool and wait for each other. Wrap the loop in a transaction to use one
connection for both:

```python
async with nx.db.transaction():
    async for row in nx.db.iterate("SELECT id FROM items"):
        await nx.db.execute("UPDATE items SET seen = true WHERE id = $1", row["id"])
```

### Transaction savepoints

Nested `nx.db.transaction()` blocks share the outer transaction. To undo just
one operation on the same connection, request a savepoint:

```python
async with nx.db.transaction():
    await nx.db.execute("INSERT INTO items (id) VALUES ($1)", 1)
    try:
        async with nx.db.transaction(savepoint=True):
            await nx.db.execute("INSERT INTO items (id) VALUES ($1)", 2)
    except asyncpg.UniqueViolationError:
        pass
    # The outer transaction is still usable if item 2 already existed.
```

Catch database errors **outside** the savepoint block so asyncpg can roll it
back. A successful block releases its savepoint and defers its `on_commit`
hooks until the outer transaction commits. Rollback discards the block's hooks.
With no active transaction, `savepoint=True` starts a normal transaction.

Each savepoint creates a PostgreSQL subtransaction. More than 64 open
subtransactions can overflow the per-backend cache and slow visibility checks
in other sessions. Avoid a savepoint per row in large batches.

### Read replica

Set `NX_POSTGRES_REPLICA_URL` to send queries run with `readonly=True` to a
read replica. Its data may lag behind the primary. When the replica can't be
reached, those queries use `NX_POSTGRES_URL` for 30 seconds, then the replica
is tried again.

The URL can list several replicas, and should ask for a read-only server:

```
NX_POSTGRES_REPLICA_URL=postgresql://nx:pass@replica1:5432,replica2:5432/nx?target_session_attrs=read-only
```

- Each new connection tries the hosts in order and uses the first one that
  works. This is failover, not load balancing: all reads go to the first
  healthy replica. To spread reads, point the URL at a load balancer or a
  Kubernetes Service in front of the replicas.
- The next host is only tried when a host refuses the connection. A host that
  hangs uses up the whole 10 second connect timeout, and the read falls back
  to the primary instead.
- `target_session_attrs=read-only` refuses a replica that was promoted to
  primary after a failover, so `readonly` queries don't end up running on it.

## Testing

Run the fast test suite with:

```bash
uv run pytest -m "not integration"
```

Run the integration suite against Docker-backed Postgres and Redis with:

```bash
make test-integration
```

That starts the services, runs the suite and tears them down again. To iterate
against a stack you keep running yourself:

```bash
docker compose -f docker-compose.test.yml up -d
uv run pytest -m integration
docker compose -f docker-compose.test.yml down
```

`NX_POSTGRES_URL` and `NX_REDIS_URL` override the services the suite connects
to; they default to the ports in `docker-compose.test.yml`. Set
`NX_POSTGRES_REPLICA_URL` (the compose file's streaming replica is
`postgresql://nx:nx@127.0.0.1:55433/nx_test`) to test read replica support
against a real standby; without it those tests use the primary set read-only. Each test works in
its own Redis namespace and its own Postgres table, so the suite can be re-run
against long-lived services without resetting them.
