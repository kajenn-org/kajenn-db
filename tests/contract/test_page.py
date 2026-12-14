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
            Column("text", String),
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
    assert db.capabilities["base"] == {"query": True, "pkey": True, "caption_field": True}
    assert db.capabilities["extended"]["table"] == (key == "app.note")
    if key != "app.note":
        with pytest.raises(NotImplementedError):
            db.table(key)
    for op, value, expected in [
        ("exact", "First", "First"),
        ("startswith", "Sec", "Second"),
        ("istartswith", "fi", "First"),
        ("contains", "%_", "100%_Real"),
        ("icontains", "EC", "Second"),
    ]:
        assert db.query(key, [caption], [[caption, op, value]], ["id"], 1) == [{caption: expected}]
    assert db.query(key, [caption], [], ["-id"], 1) == [{caption: "100%_Real"}]
    assert (
        db.query(key, [caption], [[caption, "contains", "i"], [caption, "exact", "Second"]], [], 2)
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
        assert asyncio.run(view.query(key, [caption], [], ["id"], 1)) == [{caption: "First"}]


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
