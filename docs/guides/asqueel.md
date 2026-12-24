# asqueel

`kajenn_db.asqueel.AsqueelDbHandler` serves databases built with
[asqueel](https://pypi.org/project/asqueel/) 0.12.0 or later. It is the supported handler
of this package.

```bash
pip install "kajenn-db[asqueel]"
```

## Declare a database

```python
from kajenn_db.asqueel import AsqueelDbHandler

dbs = cfg.databases(handler_class=AsqueelDbHandler)
dbs.database(code="default", source="models/shop.py")
```

Each database accepts:

- `source`: anything `AsqueelDb(source, parents=...)` accepts:
  - a path to a recipe `.py` file, a directory holding `configure.py`, or a
    `.tytx` file; a relative path resolves against the process's current
    directory;
  - a name without `/` and without `.py`, looked up in asqueel's registry;
  - a recipe class or instance, or a mounted `db` node.
- `parents`: passed to `AsqueelDb` as it is.
- `db_class`: an `AsqueelDb` subclass to build instead of `AsqueelDb`.

The handler builds one `AsqueelDb` per database when the database is declared.
No connection is opened at that point. At server shutdown the handler closes
every `AsqueelDb`.

## One ContextDb per call

- Use `request.db` for the default database and `request.get_db(name)` for a named
  database. On first access, the handler calls `shared.open_call()`. Kajenn stores
  that context on the registered call and reuses it across workers.
- A separately registered nested call receives its own context. Its cleanup
  passes that context to `shared.release_call(main)`, leaving the parent active.
- The `ContextDb` of a call has no `close()`, no `abort()` and no `with`. The
  end of the call ends it.
- A separate transaction in a call is a channel:
  `with db.tempEnv(connectionName="log"):`. The name is a connection declared
  in the database recipe. Statements, `commit()` and `rollback()` in the block
  go to the channel.
- At the end of the call the handler ends the channels of the call, then the
  main `ContextDb`. Every `ContextDb` is ended even when one of them raises.
  The first error is raised at the end, and kajenn logs it.
- Work not committed is rolled back, and asqueel logs a warning.
- Code outside a call uses `with AsqueelDb(...).open() as mydb:`. The `with`
  calls `close()` on a normal exit and `abort()` on an exception.
- A `ContextDb` opens with no environment: `currentUser` is `None`, and
  `workdate` and `locale` take asqueel's defaults. `AsqueelDb` accepts an
  `environment` argument, but the handler does not pass one: a database
  declaration has no parameter for it in this release.

## Async routes

An `async def` route takes `request.get_async_db(name)`: the async view of the same
main `ContextDb`. Its I/O methods are awaitable and run on the server pool, so
the event loop keeps serving other calls.

```python
class Notes(RoutedApplication):
    @route()
    async def add(self, _request=None):
        db = _request.async_db
        notes = db.table("app.note")
        await notes.insert({"id": "n1", "text": "first"})
        await db.commit()
        return await notes.query(columns="$id").fetchPkeys()
```

The view has three levels, plus the cursor and the cached fetch:

| Level | Awaitable | Returns a view |
|---|---|---|
| session | `execute`, `executemany`, `commit`, `rollback`, `vacuum`, `analyze`, `cleanup_cached_tables`, `emptyAttachmentTrash` | `table(name)`, `attachmentTrash()` |
| table | `insert`, `update`, `delete`, `insertOrUpdate`, `lock`, `cached`, `addAttachment`, `listAttachments`, `embeddingJobs`, `storeEmbedding`, `freeCounterSequences`, `guessCounter`, `lastCounterSequence`, `realignCounterColumn` | `query(...)`, `tsQuery(...)`, `vectorQuery(...)`, `hybridQuery(...)`, `attachmentTable()` |
| query | `fetch`, `fetchRecord`, `fetchPkeys`, `fetchAsJson`, `fetchAsDict`, `fetchAsBag`, `fetchGrouped`, `count`, `delete`, `update`, `execute`, `cursor` | `query(...)`, `cte(...)` |
| cursor | `fetchone`, `fetchmany`, `fetchall`, `close` | |
| cached fetch | `sort`, `search` | `query(...)` |
| cached page | `fetch`, `count` | `query(...)` |

- The cursor view is returned by the session's `execute` and `executemany` and
  by the query's `execute` and `cursor`.
- `await table(name).cached("owner:name")` returns the cached fetch view; its
  `query(...)` returns the cached page view. A cached fetch is created with
  `await query(...).fetch(destinationName="owner:name")`, on a model that
  declares the db-level option `cachedFetch()`.
- The `query(...)` of a cached page returns another cached page view. Its
  `count()` gives the number of rows before paging.
- Every other I/O method raises `UnsupportedFeatureError` on the view, naming
  what to use instead. For example, `iterfetch` and `serverfetch` name
  `cursor()`; `closeConnection` belongs to the end of the call; `migrate` and
  `migration_plan` belong to the handler.
- Methods that do no I/O pass through as asqueel has them.
- The set operations of a query are not available on the view. The methods
  `union`, `unionAll`, `intersect` and `except_` raise
  `UnsupportedFeatureError`. The operators `+`, `|`, `&` and `-` raise
  `TypeError`. Use them in a sync route.

The refused methods and what to use instead:

| Level | Refused | Use instead |
|---|---|---|
| session | `insert`, `update`, `delete` | `await table(name).insert()`, `.update()`, `.delete()` |
| session | `cursor` | `await table(name).query(...).cursor()` |
| session | `migrate`, `migration_plan` | the handler's `migrate(name)`, `migration_plan(name)` |
| session | `closeConnection` | the end of the call ends the `ContextDb` |
| session | `open` | `tempEnv(connectionName=...)` for a separate transaction |
| session | `reloadModel` | not offered in a call |
| session | `setConstraintsDeferred` | `await execute()` with the statement |
| table | `record` | `await query(...).fetchRecord()` (`record` is not available in asqueel) |
| table | `sql_insert`, `sql_update`, `sql_delete` | `await insert()`, `update()`, `delete()` |
| table | `deleteRelated`, `archiveRelatedRecords` | `await delete()`, which applies it |
| table | `updateRelated` | `await update()`, which applies it |
| query | `iterfetch`, `serverfetch`, `servercursor` | `await cursor()` and read it |
| query | `selection` | `await fetch()` (`selection` is not available in asqueel) |
| query | `sql_delete`, `sql_update` | `await delete()`, `update()` |
| query | `union`, `unionAll`, `intersect`, `except_` | a sync route |

### Rules

- In an async route, never call a `ContextDb` method on `request.db`: it
  runs on the event loop and blocks every other call, with no error.
- Consume a cursor before the call ends: the end of the call ends the
  `ContextDb`, and the cursor with it.
- A streaming response that reads a cursor registers the release after its
  last chunk.
- `query(...).fetch()` loads every row in memory. For large results, read a
  server-side cursor (`cursorname`) in chunks.

## Serialising rows

kajenn serialises a `dict`/`list` result with `genro_tytx.json_dumps`
(genro-tytx 0.16.4). Rows returned as asqueel gives them do not survive it:

- a row of `fetch()` or `fetchAsDict()` (`NamedList`) becomes a bare list of
  values: the column names are lost;
- `date`, `datetime`, `Decimal` and `UUID` values raise `TypeError`.

Convert in the route: `dict(row.items())` keeps the column names, and the
values of those four types need converting too. `fetchAsJson()` returns the
JSON text itself: kajenn serves a `str` result as `text/plain`. The handler
converts nothing, so a query gives the same types in a sync and in an async
route.

## Migrations

`capabilities` is `{"migration_plan", "migrate"}`:

- `migration_plan(name)` returns the DDL that would bring database `name` to
  its model, as asqueel's plan `dict`. It changes nothing.
- `migrate(name)` applies it.
- Both are sync and work on a connection of their own, not on the
  `ContextDb` of a call.

```python
handler = server.databases["default"]
plan = await server.run_sync(handler.migration_plan, "default")
if not plan["empty"]:
    await server.run_sync(handler.migrate, "default")
```

Both are tested on PostgreSQL and SQLite.
