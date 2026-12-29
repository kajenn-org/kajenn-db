# Changelog

All notable changes to kajenn-db are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.13.0] — 2026-12-29

### Added

- Server-side stores can borrow the registered Asqueel database outside
  a request through the `asqueel_database` capability. Kajenn resolves the
  shared or dedicated database name. The handler retains ownership and
  closes the database at shutdown (#36, #37).

### Changed

- The `asqueel` extra now requires Asqueel 0.12.1 or later (#35).
- Distribution checks run on PostgreSQL 19 and Python 3.15.

## [0.12.0] — 2026-12-24

### Changed

- The `asqueel` extra requires Asqueel 0.12.0 or later and asqueel-migration
  0.7.2 or later (#31). The upper limit on Asqueel is removed.
- On the async view, a cached page now has an awaitable `count()`. Its
  `query(...)` returns another cached page view.

## [0.11.2] — 2026-12-22

### Added

- Page database handlers now support flat inserts and updates with
  `save_record`, single deletes with `delete_record`, and atomic multi-row
  deletes with `delete_selection` (#29). The page must authorize each operation.
  If a requested row is missing, the selection remains unchanged.

## [0.11.1] — 2026-12-22

### Fixed

- Page queries now use Asqueel's native relation names in metadata and rows
  (#27). Callers using the 0.11.0 alias `_state_name` for `@state.name` should
  use `_at_state_name` or read the name from `query.columns`.

## [0.11.0] — 2026-12-21

### Changed

- Support Asqueel 0.11 and asqueel-migration 0.6.1 (#25). Async routes
  can chain CTEs and search queries and await attachment, embedding and
  counter operations. Page queries retain their existing relation aliases.

## [0.10.1] — 2026-12-15

### Added

- Page hosts can use database views that share the current call's transaction.
  Read ordered result metadata with `query.columns` before calling
  `query.fetch()`, including for empty results (#22).
- The Asqueel handler preserves compiled column names and labels. SQLAlchemy
  and Django support simple field projections.

### Changed

- The `asqueel` extra requires Asqueel 0.10.4 or later in the 0.10 series
  for the result metadata API.

## [0.10.0] — 2026-12-13

### Changed

- Requires Kajenn 0.10.3 or later. Use `request.db` and `request.async_db`
  for the default database. Use `request.get_db(name)` and
  `request.get_async_db(name)` for a named database.
- The `asqueel` extra requires Asqueel `>=0.10.3,<0.11`. Each call receives
  a `ContextDb`. Scripts can use `with shared.open() as db` and commit
  writes explicitly.

### Fixed

- A nested call can finish without closing its caller's Asqueel session.
  Cleanup releases the channels and main context owned by that call,
  including when the first access ran on a worker (#17, #20).

## [0.1.2] — 2026-12-02

### Changed

- The `asqueel` extra requires asqueel 0.10 (`>=0.10,<0.11`). asqueel 0.10
  removes the `with` protocol from `SessionDb`: code of your own that opens a
  session with `with` must close it explicitly (#12).

### Added

- The asqueel async view: `query(...)` on a query view gives a query view,
  as `SqlQuery.query()` of asqueel 0.10 does (#12).

## [0.1.1] — 2026-11-26

### Fixed

- `DjangoDbHandler`: a task, a kbus call or a WSX message no longer leaves its
  connection open. Each call takes a connection of its own, shared between
  threads, so kajenn closes it on whatever pool thread releases the call
  (#1).
- The asqueel async view classifies the methods asqueel 0.9.5 added:
  `SessionDb.cleanup_cached_tables` is awaitable, and `SqlTable.cached` is
  awaitable and returns a cached fetch view (`sort` and `search` awaitable,
  `query()` giving a page view whose `fetch` is awaitable). The `asqueel`
  extra requires asqueel 0.9.5.
- `SqlAlchemyDbHandler`: the end of a call closes every `Session` of the call
  even when one `close()` raises, and raises the first error at the end.
  Before, the first error left the call's other sessions open.

## [0.1.0] — 2026-10-27

First release. Requires `kajenn>=0.6.0`, the first kajenn with the
`DbHandlerBase` contract.

### Added

- `kajenn_db.asqueel.AsqueelDbHandler` (extra `[asqueel]`, asqueel 0.9): one
  `AsqueelDb` per database, built from `source`, `parents` and `db_class`; one
  main `SessionDb` per name per call; the end of the call closes the call's
  named sessions, then the main one.
- The asqueel async view: session, table, query and cursor levels, with
  awaitable terminals run on the server pool and blocked methods that name
  what to use instead.
- `AsqueelDbHandler.migration_plan(name)` and `migrate(name)`, tested on
  PostgreSQL and SQLite.
- `kajenn_db.sqlalchemy.SqlAlchemyDbHandler` (extra `[sqlalchemy]`), a probe:
  one `Engine` per database, one `Session` per call, kajenn's `AsyncDbView`
  over the same `Session` for async routes; no migration.
- `kajenn_db.django.DjangoDbHandler` (extra `[django]`), a probe:
  `connections[alias]` per call, closed at the end of the call; sync routes
  only; `migration_plan(name)` and `migrate(name)`.
- A contract suite that runs kajenn's handler contract on every installed
  backend.

### Known limits

- A session opens with no environment: `currentUser` is `None`.
- Rows as asqueel returns them do not survive kajenn's JSON serialisation:
  convert them in the route.
- The Django probe cannot serve `async def` routes: kajenn takes their
  databases on the event-loop thread, and Django binds a connection to its
  thread.
