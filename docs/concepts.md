# How a handler works

kajenn defines the contract in `kajenn.db.DbHandlerBase`. Every handler of this
package is a subclass of it. This page describes what kajenn calls, and when.

## One handler per class

- A database is declared with a `handler_class`. The first database of a class
  builds the handler, `handler_class(server)`; the next ones reuse it.
- kajenn hands each database to the handler with
  `add_database(name, params)`. `params` are the arguments of the
  `database(...)` declaration, without `code` and `handler_class`. No I/O
  happens here.
- `open()` runs at lifespan startup and `close()` at lifespan shutdown. The
  handlers of this package open nothing at startup; at shutdown they close
  what they built (the `AsqueelDb`, the SQLAlchemy `Engine`).

```python
dbs = cfg.databases(handler_class=AsqueelDbHandler)
dbs.database(code="default", source="models/shop.py")
dbs.database(code="archive", source="models/archive.py")
```

Both databases are served by the same `AsqueelDbHandler`.

## Database names

- A database declared at server level is registered under its `code`.
- A database declared inside an application `chat` is registered as
  `chat:<code>`.
- `request.db` without a name takes the application's default: its
  `db_name` when it declares one, else `<app>:default` when that database
  exists, else `default`. `request.async_db` follows the same rule.

## One object per name per call

- `request.get_db(name)` calls `take(name, call)` the first time a call asks for
  `name`. The next `get_db(name)` of the same call returns the same object.
- `take` is sync and does no I/O. What it returns depends on the backend: a
  `ContextDb`, a `Session`, a Django connection.
- A call is a request, a task, a kbus call or a WSX message. Access to `db` outside a
  call raises `RuntimeError`; an unknown name raises `LookupError`.

## Release at the end of the call

- At the end of the call kajenn calls `release(call)` once for every handler
  the call took from, on a pool thread.
- `call.databases` maps each name to the object taken. A handler releases only
  the names it serves.
- A `release` that raises is logged by kajenn, and the next handler is still
  released.

## Async routes

- `request.get_async_db(name)` takes the same object as `request.get_db(name)` and
  returns `handler.async_view(obj)`.
- In the default view, `kajenn.db.AsyncDbView`, the methods named in the
  handler's `terminals` are awaitable: each call runs with
  `server.run_sync`, on a pool thread, with the call's context. Every other
  attribute passes through unchanged.
- For a given database, `db` and `async_db` share the same underlying session
  and transaction within the call. A handler can create a fresh async view
  on each access.
- Each handler decides its own view. {doc}`guides/asqueel` has a view of its
  own; {doc}`guides/sqlalchemy` uses kajenn's; {doc}`guides/django` refuses
  async routes.

## Migrations

- `capabilities` names the optional operations a handler offers:
  `migration_plan` and `migrate`, or none.
- kajenn does not call them. The site calls them on the handler, with the
  database name.
- They are sync. An async caller runs them with `server.run_sync`:

```python
handler = server.databases["default"]
if "migrate" in handler.capabilities:
    await server.run_sync(handler.migrate, "default")
```

## Probes

`SqlAlchemyDbHandler` and `DjangoDbHandler` are probes. They were written to
check that the contract above works on libraries other than asqueel:

- they implement `add_database`, `take`, `release` and `async_view`, and
  nothing more;
- their limits are deliberate and are not planned to be lifted;
- the contract suite, `tests/contract/`, runs the same tests on the three
  handlers.

## Page databases

A page host calls `handler.page_db(native)` with the object that Kajenn
took for the current call. The page and the native object share a transaction.
The handler releases both when the call ends. Where the handler supports
asynchronous routes, `handler.async_page_db(native)` uses that transaction
for asynchronous operations on the server pool.

The page view has `capabilities["base"]` for `pkey(table)`,
`caption_field(table)`, `query(table, columns, where, order_by, limit)` and
the single-operation writes below.

* `save_record(table, pkey, data)` takes a flat dictionary of editable fields
  without the primary key. Use `"*newrecord*"` to insert. An update requires
  an existing key. The return value is the stored key.
* `delete_record(table, pkey)` deletes one record and returns 1.
* `delete_selection(table, pkeys)` takes a nonempty list of distinct keys.
  It returns the number of selected records. A missing row aborts the selection.

The page must authorize the operation, table, keys and fields. Each call owns
the transaction. Use a dedicated request without pending unrelated work.
Django uses an atomic block. The Asqueel and SQLAlchemy page views commit
the call's transaction on success and roll it back on failure. Asynchronous
views execute each whole operation in one worker call. The portable contract
does not merge concurrent edits. The separate Asqueel table method
`writeRecordCluster` requires Asqueel #144 and leaves commit to the caller.

For `query`, each condition is a triple of field, operator and value. The operators are
`exact`, `startswith`, `istartswith`, `contains` and `icontains`. Conditions
are combined with AND. Prefix a field with `-` for descending order.
Page queries now return a query object. Migrate each caller that reads, iterates
or tests the old list to call `fetch()` first, including empty-result fallbacks.

```python
query = db.query("app.note", ["text", "id"], [], ["id"], 10)
names = [column["name"] for column in query.columns]
rows = query.fetch()
if not rows:
    return {"columns": names, "rows": []}
return {"columns": names, "rows": rows}
```

`columns` describes the result before execution, even when no records match.
Each dictionary has the actual output key `name`, type code `dtype`, qualified
model column `source`, display label `name_long` and short label `name_short`.
Only `name` is required to have a value. Unavailable attributes are `None`.
Each fetch runs the read again within the current call and returns a list of
dictionaries in projection order. Native execution errors propagate at fetch.
On asynchronous page views use `query = await db.query(...)`, read
`query.columns` directly and use `rows = await query.fetch()`.

Asqueel page queries require the public metadata API introduced in Asqueel
0.11.0. SQLAlchemy and Django support simple fields only.
The adapters map common model types to Asqueel codes (for example `T` for text
and `I` for integers). SQLAlchemy reads labels from column `info` keys
`name_long` and `name_short`. Django uses the field's verbose name.

* Asqueel uses package and table names, e.g. `app.note`, and the model's
  `caption_field`. Rows use the compiled output names in projection order.
  Asqueel compiles `@state.name` to `_at_state_name` and
  `@state.@country.name` to `_at_state_at_country_name`. A later request for the
  compiled name in the same projection reuses that field. Different model
  fields with the same output name are rejected. The extended group includes the native
  `table`, `migration_plan` and `migrate` operations.
* SQLAlchemy uses the keys of the application's `MetaData.tables`. Supply
  `metadata` alongside the handler's `url` for page access. Set the caption
  in `Table.info["caption_field"]`.
* Django uses an installed model label and the model's `caption_field`
  attribute. Its page view is synchronous. Django migrations remain an
  administrative operation on the handler.

Page queries can read model fields available to the database account.
Give a public page a database role and model limited to its intended data.
