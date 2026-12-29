# kajenn-db

[![PyPI](https://img.shields.io/pypi/v/kajenn-db)](https://pypi.org/project/kajenn-db/)
[![Tests](https://github.com/kajenn-org/kajenn-db/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/kajenn-org/kajenn-db/actions/workflows/tests.yml)
[![Codecov](https://codecov.io/gh/kajenn-org/kajenn-db/branch/main/graph/badge.svg)](https://app.codecov.io/gh/kajenn-org/kajenn-db)
[![Documentation](https://readthedocs.org/projects/kajenn-db/badge/?version=latest)](https://kajenn-db.readthedocs.io/en/latest/)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/kajenn-org/kajenn-db/blob/main/pyproject.toml)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue)](https://github.com/kajenn-org/kajenn-db/blob/main/LICENSE)

**Database handlers for the [kajenn](https://github.com/kajenn-org/kajenn)
ASGI server.** A handler connects a database library to kajenn: each call
(request, task, message) gets its own database session, and kajenn closes it
when the call ends.

kajenn itself never imports a database driver. A site declares its databases
with a handler class; this package provides those classes.

**Status**: Alpha. Version 0.11.2 requires `kajenn>=0.10.3` and Python 3.11+.

## Which handler

| Handler | Library | Sync routes | Async routes | Migrations | Status |
|---|---|---|---|---|---|
| `kajenn_db.asqueel.AsqueelDbHandler` | [asqueel](https://pypi.org/project/asqueel/) 0.12.0 | yes | yes | yes | supported |
| `kajenn_db.sqlalchemy.SqlAlchemyDbHandler` | SQLAlchemy 2 | yes | yes | no | probe |
| `kajenn_db.django.DjangoDbHandler` | Django 4.2+ | yes | no | yes | probe |

- **supported**: the handler meant for real applications.
- **probe**: a handler written to check that kajenn's handler contract works
  on a library other than asqueel. It implements the contract and nothing
  more, and its limits are deliberate. The
  [backend guides](https://kajenn-db.readthedocs.io/en/latest/) list them.

## Install

Install the extra of the library you use:

```bash
pip install "kajenn-db[asqueel]"
```

```bash
pip install "kajenn-db[sqlalchemy]"
```

```bash
pip install "kajenn-db[django]"
```

Each backend module is imported on its own (`kajenn_db.asqueel`). Importing it
without its extra raises an `ImportError` that names the command above.

## Quick start

The site recipe declares an application and one asqueel database:

```python
from uuid import uuid4

from genro_routes import route
from kajenn import AsgiServer, RoutedApplication
from kajenn.config import AsgiConfigBuilder
from kajenn_db.asqueel import AsqueelDbHandler


class Notes(RoutedApplication):
    @route()
    def count(self, _request=None):
        return {"notes": _request.db.table("app.note").query().count()}

    @route()
    async def add(self, text: str, _request=None):
        db = _request.async_db
        await db.table("app.note").insert({"id": uuid4().hex[:22], "text": text})
        await db.commit()
        return {"added": text}


class Configuration(AsgiConfigBuilder):
    default_config = False

    def main(self, root):
        cfg = root.configuration()
        cfg.applications().application(code="notes", app_class=Notes)
        dbs = cfg.databases(handler_class=AsqueelDbHandler)
        dbs.database(code="default", source="models/shop.py")


server = AsgiServer(config=Configuration)
```

- `models/shop.py` is an asqueel recipe that declares the tables.
- `_request.db` returns the call's `ContextDb`. `_request.async_db` returns
  its async view, for `async def` routes.
- At the end of the call the handler ends the `ContextDb`. Work not committed is
  rolled back.

The [Getting started](https://kajenn-db.readthedocs.io/en/latest/getting-started.html)
page has the recipe, the table creation and the commands to run it.

## Application schemas and database selection

The host builds one model per physical database and registers it once.
Each application contributes its own package before registration. For example,
use this in a server-side recipe with a PostgreSQL connection string supplied
by the host. Keep connection settings and model objects in the owning process.

```python
from asqueel import SqlDatabaseConfig
from kajenn_db.asqueel import AsqueelDbHandler


def contribute_orders(packages):
    orders = packages.package("orders", sqlschema="orders", sqlprefix=False)
    note = orders.table("note", pkey="id")
    note.column("id", size=":22")
    note.column("text")


def register(cfg, dsn):
    source = SqlDatabaseConfig()
    packages = source.source.db("site", implementation="postgres", conninfo=dsn).packages()
    contribute_orders(packages)
    # Other applications can add their own packages to the same collection.
    cfg.databases(handler_class=AsqueelDbHandler).database(code="default", source=source)


def store_database(app, name=None):
    key = app.database_name(name)
    handler = app.server.database_handler(key, "asqueel_database")
    return handler.asqueel_database(key)
```

For a dedicated database, build a second source with its own DSN, move
the same contribution there and register it on the application recipe
with `orders.databases().database(code="default", source=dedicated)`
using the server's handler class. Plan and apply migrations explicitly
per registered name with `migration_plan` and `migrate`. Changing a
binding does not move existing data. Separate schemas prevent naming
collisions. PostgreSQL roles and grants determine access.

Kajenn resolves an explicit name verbatim (for example `orders:default`).
Otherwise it tries the application's configured `db_name`, then a registered
`<code>:default`, then the server's `default`. An unknown name raises
`LookupError` at handler lookup. An unsupported capability raises `ValueError`.

Use this capability only for trusted server-side stores requiring transactions
outside a registered call. Borrow the database, use `with db.open() as session:`
for each synchronous operation and commit writes explicitly. The handler
closes the database at shutdown. Request handlers should continue to use
call-scoped sessions. See the [PostgreSQL test](tests/asqueel/test_postgresql.py)
for both layouts and the shutdown checks.

## Documentation

The documentation is on [Read the Docs](https://kajenn-db.readthedocs.io/):

- [Getting started](https://kajenn-db.readthedocs.io/en/latest/getting-started.html)
- [How a handler works](https://kajenn-db.readthedocs.io/en/latest/concepts.html)
- Backend guides:
  [asqueel](https://kajenn-db.readthedocs.io/en/latest/guides/asqueel.html),
  [SQLAlchemy](https://kajenn-db.readthedocs.io/en/latest/guides/sqlalchemy.html),
  [Django](https://kajenn-db.readthedocs.io/en/latest/guides/django.html)
- [API reference](https://kajenn-db.readthedocs.io/en/latest/api/index.html)
- [Changelog](CHANGELOG.md)

## Project

- kajenn: https://github.com/kajenn-org/kajenn
- asqueel: https://github.com/asqueel-org/asqueel
- Organization: https://github.com/kajenn-org
- Issues: https://github.com/kajenn-org/kajenn-db/issues

## License

Apache License 2.0, copyright Softwell S.r.l. See [LICENSE](LICENSE).
