# Copyright 2026 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
"""The page contract runs on the handler's actual SQLite transaction."""

import asyncio
from types import SimpleNamespace

import pytest


async def run_sync(fn):
    return fn()


@pytest.fixture
def database(request):
    backend = request.getfixturevalue(request.param + "_backend")
    server = SimpleNamespace(databases={}, run_sync=run_sync)
    handler = backend.handler_class(server)
    server.databases["main"] = handler
    if request.param == "sqlalchemy":
        from sqlalchemy import Table, MetaData, Integer, Column, String

        metadata = MetaData()
        table = Table(
            "note",
            metadata,
            Column("id", Integer, primary_key=True),
            Column("text", String, info={"name_long": "Text", "name_short": "Txt"}),
            info={"caption_field": "text"},
        )
        backend.params["metadata"] = metadata
    handler.add_database("main", backend.params)
    call = SimpleNamespace(databases={})
    native = call.databases["main"] = handler.take("main", call)
    try:
        labels = ["First", "Second", "100%_Real"]
        if request.param == "asqueel":
            key, caption = "app.note", "text"
            native.table(key).sql_insert([{"id": str(i), "text": v} for i, v in enumerate(labels)])
        elif request.param == "sqlalchemy":
            key, caption = "note", "text"
            metadata.create_all(handler.engines["main"])
            native.execute(table.insert(), [{"id": i, "text": v} for i, v in enumerate(labels)])
        else:
            from django.contrib.contenttypes.models import ContentType

            key, caption = "contenttypes.ContentType", "model"
            request.getfixturevalue("monkeypatch").setattr(
                ContentType, "caption_field", caption, raising=False
            )
            with native.schema_editor() as editor:
                editor.create_model(ContentType)
            ContentType.objects.bulk_create(
                [ContentType(id=i, app_label="app", model=v) for i, v in enumerate(labels)]
            )
        try:
            yield handler, native, key, caption
        finally:
            if request.param == "django":
                with native.schema_editor() as editor:
                    editor.delete_model(ContentType)
    finally:
        handler.release(call)
        assert not handler._pages
        asyncio.run(handler.close())


@pytest.mark.parametrize("database", ["asqueel", "sqlalchemy", "django"], indirect=True)
def test_projection(database):
    handler, native, key, caption = database
    db = handler.page_db(native)
    assert db is handler.page_db(native)
    assert db.capabilities == handler.page_capabilities("main")
    assert db.native is native
    assert db.pkey(key) == "id"
    assert db.caption_field(key) == caption
    assert db.capabilities["base"] == {
        "query": True, "pkey": True, "caption_field": True,
        "save_record": True, "delete_record": True, "delete_selection": True,
    }
    assert db.capabilities["extended"]["table"] == (key == "app.note")
    if key != "app.note":
        with pytest.raises(NotImplementedError):
            db.table(key)
    query = db.query(key, [caption, "id"], [], ["id"], 1)
    assert [col["name"] for col in query.columns] == [caption, "id"]
    for column in query.columns:
        assert {"name", "dtype", "source", "name_long", "name_short"} <= column.keys()
        assert column["source"] == f"{key}.{column['name']}"
    assert query.columns[0]["dtype"] == "T"
    if key == "note":
        assert query.columns[0]["name_long"] == "Text"
        assert query.columns[0]["name_short"] == "Txt"
    rows = query.fetch()
    assert list(rows[0]) == [caption, "id"]
    assert rows[0][caption] == "First"
    assert query.fetch() == rows
    empty = db.query(key, [caption, "id"], [[caption, "exact", "missing"]], [], None)
    assert empty.columns == query.columns
    assert empty.fetch() == []
    assert db.query(key, [caption], [], [], 0).fetch() == []
    with pytest.raises(ValueError, match="Duplicate"):
        db.query(key, [caption, caption], [], [], None)
    if key != "app.note":
        with pytest.raises(ValueError, match="projection"):
            db.query(key, ["@state.name"], [], [], None)
    for op, value, expected in [
        ("exact", "First", "First"),
        ("startswith", "Sec", "Second"),
        ("istartswith", "fi", "First"),
        ("contains", "%_", "100%_Real"),
        ("icontains", "EC", "Second"),
    ]:
        assert db.query(key, [caption], [[caption, op, value]], ["id"], 1).fetch() == [
            {caption: expected}
        ]
    assert db.query(key, [caption], [], ["-id"], 1).fetch() == [{caption: "100%_Real"}]
    assert (
        db.query(
            key, [caption], [[caption, "contains", "i"], [caption, "exact", "Second"]], [], 2
        ).fetch()
        == []
    )
    for columns, where, order in [
        (["*"], [], []),
        ([caption], [[caption, "sql", "x"]], []),
        ([caption], [], ["id DESC"]),
    ]:
        with pytest.raises(ValueError):
            db.query(key, columns, where, order, 1)
    if key != "contenttypes.ContentType":
        view = handler.async_page_db(native)
        assert asyncio.run(view.pkey(key)) == "id"
        assert asyncio.run(view.caption_field(key)) == caption
        query = asyncio.run(view.query(key, [caption], [], ["id"], 1))
        assert query.columns[0]["name"] == caption
        assert asyncio.run(query.fetch()) == [{caption: "First"}]


def test_sqlalchemy_without_a_model_keeps_native_access_only(sqlalchemy_backend):
    server = SimpleNamespace(databases={}, run_sync=run_sync)
    handler = sqlalchemy_backend.handler_class(server)
    server.databases["main"] = handler
    handler.add_database("main", sqlalchemy_backend.params)
    call = SimpleNamespace(databases={})
    native = call.databases["main"] = handler.take("main", call)
    try:
        db = handler.page_db(native)
        assert not any(handler.page_capabilities("main")["base"].values())
        assert db.capabilities == handler.page_capabilities("main")
        with pytest.raises(NotImplementedError, match="unsupported"):
            db.pkey("note")
    finally:
        handler.release(call)
        asyncio.run(handler.close())


@pytest.mark.parametrize("database", ["asqueel", "sqlalchemy"], indirect=True)
def test_deferred_read_and_null(database):
    handler, native, key, caption = database
    query = handler.page_db(native).query(key, [caption], [[caption, "exact", None]], [], None)
    assert query.columns[0]["name"] == caption
    assert query.fetch() == []
    record = {"id": "9" if key == "app.note" else 9, caption: None}
    if key == "app.note":
        native.table(key).sql_insert([record])
    else:
        native.execute(native.info["metadata"].tables[key].insert(), record)
    assert query.fetch() == [{caption: None}]


def test_django_nullable_field_and_native_error(django_configured, monkeypatch):
    from django.db import connection, models, OperationalError
    from django.test.utils import isolate_apps
    from kajenn_db.page import DjangoPageDatabase

    with isolate_apps("django.contrib.contenttypes") as registry:

        class Entry(models.Model):
            text = models.CharField(max_length=32, null=True, verbose_name="Note")

            class Meta:
                app_label = "contenttypes"

        db = DjangoPageDatabase(connection)
        assert registry.get_model("contenttypes.Entry") is Entry
        monkeypatch.setattr("django.apps.apps", registry)
        query = db.query("contenttypes.Entry", ["text"], [], [], None)
        assert query.columns[0]["name_long"] == "Note"
        assert query.columns[0]["name_short"] is None
        with connection.schema_editor() as editor:
            editor.create_model(Entry)
        try:
            assert query.fetch() == []
            Entry.objects.create(text=None)
            assert query.fetch() == [{"text": None}]
        finally:
            with connection.schema_editor() as editor:
                editor.delete_model(Entry)
        with pytest.raises(OperationalError):
            query.fetch()


def test_sqlalchemy_model_key_and_native_error():
    from sqlalchemy import Column, MetaData, String, Table, create_engine
    from sqlalchemy.exc import OperationalError
    from kajenn_db.page import SqlAlchemyPageDatabase

    metadata = MetaData()
    table = Table("item", metadata, Column("label", String, key="display"))
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        connection.info["metadata"] = metadata
        db = SqlAlchemyPageDatabase(connection)
        query = db.query("item", ["display"], [], [], None)
        assert query.columns[0]["name"] == "label"
        with pytest.raises(OperationalError):
            query.fetch()
        metadata.create_all(connection)
        connection.execute(table.insert(), {"display": "A"})
        assert query.fetch() == [{"label": "A"}]
    engine.dispose()


@pytest.mark.postgresql
def test_postgres_page_metadata(pg_source):
    from asqueel import AsqueelDb
    from kajenn_db.page import AsqueelPageDatabase

    owner = AsqueelDb(pg_source)
    try:
        with owner.open() as native:
            query = AsqueelPageDatabase(native).query("app.note", ["text", "id"], [], [], None)
            assert [col["name"] for col in query.columns] == ["text", "id"]
            assert query.fetch() == []
            native.table("app.note").sql_insert([{"id": "1", "text": None}])
            assert query.fetch() == [{"text": None, "id": "1"}]
            native.abort()
    finally:
        owner.close()


def test_asqueel_resolved_hidden_column_and_native_error():
    import sqlite3

    from asqueel import AsqueelDb, SqlDatabaseConfig
    from kajenn_db.page import AsqueelPageDatabase

    config = SqlDatabaseConfig()
    root = config.source.db("relations", implementation="sqlite")
    root.connection("main", database=":memory:")
    package = root.packages().package("demo", sqlschema="main", sqlprefix=False)
    state = package.table("state", pkey="id")
    state.column("id", dtype="I")
    state.column("name", dtype="T", name_long="State", name_short="St")
    city = package.table("city", pkey="id")
    city.column("id", dtype="I")
    city.column("state", dtype="I").relation("demo.state.id")
    owner = AsqueelDb(config)
    try:
        with owner.open() as native:
            db = AsqueelPageDatabase(native)
            fields = ["@state.name", "id", "_at_state_name"]
            query = db.query("demo.city", fields, [], ["id"], None)
            assert [col["name"] for col in query.columns] == ["_at_state_name", "id"]
            assert query.columns[0]["source"] == "demo.state.name"
            assert query.columns[0]["name_short"] == "St"
            with pytest.raises(ValueError, match="Unknown column"):
                db.query("demo.city", fields[::-1], [], [], None)
            with pytest.raises(sqlite3.OperationalError):
                query.fetch()
            native.execute("CREATE TABLE state (id INTEGER PRIMARY KEY, name TEXT)").close()
            native.execute("CREATE TABLE city (id INTEGER PRIMARY KEY, state INTEGER)").close()
            assert query.fetch() == []
            native.execute("INSERT INTO state VALUES (1, 'West')").close()
            native.execute("INSERT INTO city VALUES (1, 1), (2, NULL)").close()
            assert query.fetch() == [
                {"_at_state_name": "West", "id": 1},
                {"_at_state_name": None, "id": 2},
            ]
            native.abort()
    finally:
        owner.close()


@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.postgresql)])
def test_asqueel_page_matches_native_relations(request, backend, tmp_path):
    from asqueel import AsqueelDb, SqlDatabaseConfig

    from kajenn_db.page import AsqueelPageDatabase

    config = SqlDatabaseConfig()
    if backend == "postgres":
        schema = request.getfixturevalue("pg_schema")
        root = config.source.db(
            "relations", implementation=backend, conninfo=request.getfixturevalue("pg_dsn")
        )
    else:
        schema = "main"
        root = config.source.db("relations", implementation=backend)
        root.connection("main", database=str(tmp_path / "relations.sqlite"))
    package = root.packages().package("invc", sqlschema=schema, sqlprefix=False)
    country = package.table("country", pkey="id")
    country.column("id", dtype="I")
    country.column("name", dtype="T")
    state = package.table("state", pkey="id")
    state.column("id", dtype="I")
    state.column("country", dtype="I").relation("invc.country.id")
    state.column("name", dtype="T", name_long="State")
    customer = package.table("customer", pkey="id", caption_field="account_name")
    customer.column("id", dtype="I")
    customer.column("account_name", dtype="T")
    customer.column("state", dtype="I").relation("invc.state.id")
    customer.column("_at_state_name", dtype="T")
    owner = AsqueelDb(config)
    try:
        owner.migrate()
        with owner.open() as native:
            db = AsqueelPageDatabase(native)
            table = native.table("invc.customer")
            fields = ["account_name", "@state.name", "@state.@country.name"]
            names = ["account_name", "_at_state_name", "_at_state_at_country_name"]
            direct = table.query(columns="$account_name,@state.name,@state.@country.name")
            page = db.query("invc.customer", fields + [names[-1]], [], [], None)
            assert page.columns == direct.columns
            assert [col["name"] for col in page.columns] == names
            assert page.fetch() == []
            native.table("invc.country").insert({"id": 1, "name": "Australia"})
            native.table("invc.state").insert({"id": 1, "name": "Tasmania", "country": 1})
            table.insert({"id": 1, "account_name": "Alpha", "state": 1})
            (row,) = page.fetch()
            assert list(row) == names
            assert list(row.values()) == ["Alpha", "Tasmania", "Australia"]
            with pytest.raises(ValueError, match="_at_state_name"):
                db.query("invc.customer", fields + [names[1]], [], [], None)
            with pytest.raises(ValueError, match="Invalid projection"):
                db.query("invc.customer", ["@state.name AS city"], [], [], None)
            native.abort()
    finally:
        owner.close()


@pytest.mark.parametrize("database", ["asqueel", "sqlalchemy", "django"], indirect=True)
def test_record_writes(database):
    handler, native, key, caption = database
    db = handler.page_db(native)
    ids = ["0", "1", "2"] if key == "app.note" else [0, 1, 2]

    def names():
        return [r[caption] for r in db.query(key, [caption], [], ["id"], None).fetch()]

    assert db.save_record(key, ids[0], {caption: "Edited"}) == ids[0]
    assert "Edited" in names()
    with pytest.raises(LookupError):
        db.delete_selection(key, [ids[0], "999" if key == "app.note" else 999])
    assert "Edited" in names()
    for invalid in [[], [ids[0], ids[0]], [None], [True], ["*newrecord*"], ["*norecord*"]]:
        with pytest.raises(ValueError):
            db.delete_selection(key, invalid)
    with pytest.raises(ValueError):
        db.save_record(key, ids[0], {"id": ids[2]})
    with pytest.raises(ValueError):
        db.save_record(key, ids[0], {"unknown": "x"})
    with pytest.raises(LookupError):
        db.save_record(key, "999" if key == "app.note" else 999, {caption: "Lost"})
    inserted = db.save_record(key, "*newrecord*", {caption: "Added"})
    assert inserted not in ids and "Added" in names()
    assert db.delete_record(key, inserted) == 1
    assert db.delete_selection(key, ids[:2]) == 2
    assert names() == ["100%_Real"]


@pytest.mark.parametrize("database", ["asqueel", "sqlalchemy"], indirect=True)
def test_async_record_writes(database):
    handler, native, key, caption = database
    view = handler.async_page_db(native)
    a = asyncio.run(view.save_record(key, "*newrecord*", {caption: "Alpha"}))
    b = asyncio.run(view.save_record(key, "*newrecord*", {caption: "Beta"}))
    c = asyncio.run(view.save_record(key, "*newrecord*", {caption: "Gamma"}))
    assert asyncio.run(view.save_record(key, a, {caption: "Edited"})) == a
    assert asyncio.run(view.delete_record(key, c)) == 1
    assert asyncio.run(view.delete_selection(key, [a, b])) == 2


@pytest.mark.postgresql
def test_postgres_page_record_writes(pg_source):
    from asqueel import AsqueelDb
    from kajenn_db.page import AsqueelPageDatabase

    owner = AsqueelDb(pg_source)
    try:
        with owner.open() as native:
            db = AsqueelPageDatabase(native)
            key = "app.note"

            def names():
                return sorted(row["text"] for row in db.query(key, ["text"], [], [], None).fetch())

            a, b, c = [
                db.save_record(key, "*newrecord*", {"text": name})
                for name in ("Alpha", "Beta", "Gamma")
            ]
            assert db.save_record(key, a, {"text": "Edited"}) == a
            assert names() == ["Beta", "Edited", "Gamma"]
            with pytest.raises(LookupError):
                db.delete_selection(key, [a, "missing"])
            assert names() == ["Beta", "Edited", "Gamma"]
            assert db.delete_record(key, c) == 1
            assert db.delete_selection(key, [a, b]) == 2
            assert names() == []
    finally:
        owner.close()
