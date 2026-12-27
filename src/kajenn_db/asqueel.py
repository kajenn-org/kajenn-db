# Copyright 2026 Softwell S.r.l.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The asqueel handler: kajenn databases served by ``AsqueelDb``.

One ``AsqueelDbHandler`` serves every database declared with it. A database is
an ``AsqueelDb`` built from its ``source`` (and ``parents``). A call takes the
``ContextDb`` of the call. The end of the call ends the call's channels, then
the main ``ContextDb``, with a rollback of the work not committed.

An ``async def`` route works on the async view of the main ``ContextDb``
(``request.async_db``): three levels — session, table, query — plus the
cursor and the cached fetch, each with its own ``terminals`` (awaitable, run on
the server pool) and
its own ``blocked`` methods (refused, naming what to use instead). Every other
attribute passes through as asqueel has it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from kajenn import DbHandlerBase

from .page import AsqueelPageDatabase, PageDatabases

try:
    from asqueel import AsqueelDb, ContextDb, UnsupportedFeatureError
except ImportError as error:
    raise ImportError("kajenn_db.asqueel needs asqueel: pip install kajenn-db[asqueel]") from error

if TYPE_CHECKING:
    from kajenn.request_registry import RegisteredRequest

__all__ = [
    "AsqueelDbHandler",
    "AsyncAsqueelView",
    "AsyncCachedFetchView",
    "AsyncCachedQueryView",
    "AsyncCursorView",
    "AsyncQueryView",
    "AsyncSessionView",
    "AsyncTableView",
]


class AsqueelDbHandler(PageDatabases, DbHandlerBase):
    """``AsqueelDb`` databases by name; one main ``ContextDb`` per name per call.

    A database's params: ``source`` (anything ``AsqueelDb`` accepts),
    ``parents`` and ``db_class`` (an ``AsqueelDb`` subclass, ``AsqueelDb`` by
    default).
    """

    page_database = AsqueelPageDatabase

    def __init__(self, server: Any) -> None:
        super().__init__(server)
        self.databases: dict[str, AsqueelDb] = {}

    @property
    def capabilities(self) -> frozenset[str]:
        """The optional operations offered, ``migration_plan`` and ``migrate``."""
        return frozenset({"migration_plan", "migrate"})

    def migration_plan(self, name: str) -> dict[str, Any]:
        """The DDL that would bring database ``name`` to its model; changes nothing.

        Sync, on a connection of its own: an async caller uses ``server.run_sync``.
        """
        return self.databases[name].migration_plan()

    def migrate(self, name: str) -> dict[str, Any]:
        """Bring database ``name`` to its model; sync, on a connection of its own."""
        return self.databases[name].migrate()

    def add_database(self, name: str, params: dict[str, Any]) -> None:
        db_class = params.get("db_class", AsqueelDb)
        self.databases[name] = db_class(params.get("source"), parents=params.get("parents"))

    async def close(self) -> None:
        for db in self.databases.values():
            await self.server.run_sync(db.close)

    def take(self, name: str, call: RegisteredRequest) -> ContextDb:
        return self.databases[name].open_call()

    def release(self, call: RegisteredRequest) -> None:
        error = None
        for name, main in call.databases.items():
            if self.server.databases[name] is self:
                self.forget_page_db(main)
                try:
                    self.databases[name].release_call(main)
                except BaseException as failure:
                    error = error or failure
        if error is not None:
            raise error

    def async_view(self, obj: ContextDb) -> AsyncSessionView:
        return AsyncSessionView(obj, self)


class AsyncAsqueelView:
    """An asqueel object with its ``terminals`` awaitable and its ``blocked`` refused.

    A terminal runs with ``server.run_sync``, on a pool thread with the call's
    context. ``views`` names the methods whose result comes back wrapped in
    another view: a terminal's result once awaited, any other method's at once.
    """

    terminals: tuple[str, ...] = ()
    """The methods made awaitable: each call runs on a pool thread with ``server.run_sync``."""
    blocked: dict[str, str] = {}
    """The methods refused with ``UnsupportedFeatureError``, mapped to what to use instead."""
    views: dict[str, type[AsyncAsqueelView]] = {}

    __slots__ = ("_obj", "_handler")

    def __init__(self, obj: Any, handler: AsqueelDbHandler) -> None:
        self._obj = obj
        self._handler = handler

    def __getattr__(self, name: str) -> Any:
        # Underscore names are never forwarded, as in kajenn's AsyncDbView.
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self.blocked:
            raise UnsupportedFeatureError(
                f"{name}() is not offered on the async view: {self.blocked[name]}"
            )
        value = getattr(self._obj, name)
        view = self.views.get(name)
        handler = self._handler
        if name in self.terminals:

            async def terminal(*args: Any, **kwargs: Any) -> Any:
                result = await handler.server.run_sync(lambda: value(*args, **kwargs))
                return result if view is None else view(result, handler)

            return terminal
        if view is None:
            return value

        def wrapped(*args: Any, **kwargs: Any) -> AsyncAsqueelView:
            return view(value(*args, **kwargs), handler)

        return wrapped

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._obj!r})"


class AsyncCursorView(AsyncAsqueelView):
    """A ``SqlCursor``: its reads and ``close`` awaitable."""

    terminals = ("fetchone", "fetchmany", "fetchall", "close")


class AsyncQueryView(AsyncAsqueelView):
    """A ``SqlQuery``: every fetch awaitable; ``execute``/``cursor`` give a cursor view,
    ``query()`` a query view."""

    terminals = (
        "fetch",
        "fetchRecord",
        "fetchPkeys",
        "fetchAsJson",
        "fetchAsDict",
        "fetchAsBag",
        "fetchGrouped",
        "count",
        "delete",
        "update",
        "execute",
        "cursor",
    )
    blocked = {
        "iterfetch": "await cursor() and read it",
        "serverfetch": "await cursor() and read it",
        "servercursor": "await cursor() and read it",
        "selection": "not available in asqueel; await fetch()",
        "sql_delete": "await delete()",
        "sql_update": "await update()",
        "union": "not available on the async view; use it in a sync route",
        "unionAll": "not available on the async view; use it in a sync route",
        "intersect": "not available on the async view; use it in a sync route",
        "except_": "not available on the async view; use it in a sync route",
    }
    views = {"execute": AsyncCursorView, "cursor": AsyncCursorView}


AsyncQueryView.views.update(query=AsyncQueryView, cte=AsyncQueryView)


class AsyncCachedQueryView(AsyncAsqueelView):
    """A ``CachedQuery``, one page of a cached fetch: ``fetch`` and ``count`` awaitable;
    ``query()`` gives another page view."""

    terminals = ("fetch", "count")


AsyncCachedQueryView.views = {"query": AsyncCachedQueryView}


class AsyncCachedFetchView(AsyncAsqueelView):
    """A ``CachedFetch``: ``sort`` and ``search`` awaitable; ``query()`` gives a page view."""

    terminals = ("sort", "search")
    views = {"query": AsyncCachedQueryView}


class AsyncTableView(AsyncAsqueelView):
    """A ``SqlTable``: its writes, ``lock`` and ``cached`` awaitable; ``query()`` gives a
    query view, ``cached()`` a cached fetch view once awaited."""

    terminals = (
        "insert", "update", "delete", "insertOrUpdate", "lock", "cached",
        "addAttachment", "listAttachments", "embeddingJobs", "storeEmbedding",
        "freeCounterSequences", "guessCounter", "lastCounterSequence", "realignCounterColumn",
    )
    blocked = {
        "record": "not available in asqueel; await query(...).fetchRecord()",
        "sql_insert": "await insert()",
        "sql_update": "await update()",
        "sql_delete": "await delete()",
        "deleteRelated": "await delete(), which applies it",
        "updateRelated": "await update(), which applies it",
        "archiveRelatedRecords": "await delete(), which applies it",
    }
    views = {
        "query": AsyncQueryView,
        "tsQuery": AsyncQueryView,
        "vectorQuery": AsyncQueryView,
        "hybridQuery": AsyncQueryView,
        "cached": AsyncCachedFetchView,
    }


AsyncTableView.views["attachmentTable"] = AsyncTableView


class AsyncSessionView(AsyncAsqueelView):
    """A ``ContextDb``: statements and the transaction awaitable; tables as views."""

    terminals = (
        "execute",
        "executemany",
        "commit",
        "rollback",
        "vacuum",
        "analyze",
        "cleanup_cached_tables",
        "emptyAttachmentTrash",
    )
    blocked = {
        "insert": "await table(name).insert()",
        "update": "await table(name).update()",
        "delete": "await table(name).delete()",
        "cursor": "await table(name).query(...).cursor()",
        "migrate": "the handler's migrate(name)",
        "migration_plan": "the handler's migration_plan(name)",
        "closeConnection": "the end of the call ends the ContextDb",
        "open": "a separate transaction in a call is tempEnv(connectionName=...)",
        "reloadModel": "not offered in a call",
        "setConstraintsDeferred": "await execute() with the statement",
    }
    views = {
        "execute": AsyncCursorView,
        "executemany": AsyncCursorView,
        "table": AsyncTableView,
        "attachmentTrash": AsyncQueryView,
    }


class AsqueelJobsHandler(AsqueelDbHandler):
    """Opt in to trusted catalog scripts, shared by the CLI and the server."""

    def __init__(self, server: Any) -> None:
        super().__init__(server)
        self.catalogs = {}

    @property
    def capabilities(self) -> frozenset[str]:
        return super().capabilities | {"upgrade", "batch"}

    def add_database(self, name: str, params: dict[str, Any]) -> None:
        from pathlib import Path

        from .jobs import _key

        self.catalogs[name] = {
            _key(key): Path(root).resolve(strict=True)
            for key, root in params["job_modules"].items()
        }
        super().add_database(name, params)

    def upgrade(self, name: str):
        from .jobs import run

        return run(self.databases[name], self.catalogs[name])

    def batch(self, name: str, *, job: str, run_id: str):
        from .jobs import run

        return run(self.databases[name], self.catalogs[name], job=job, run_id=run_id)
