# Copyright 2026 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
"""A page database uses a handler's native transaction for the current call."""

from __future__ import annotations

import re
from contextlib import contextmanager

_FIELD = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_REFERENCE = re.compile(r"(?:@[A-Za-z_][A-Za-z_0-9]*\.)*[A-Za-z_][A-Za-z_0-9]*")
_OPERATORS = {"exact", "startswith", "istartswith", "contains", "icontains"}


def capabilities(*extended, base=True):
    return {
        "base": dict.fromkeys(("pkey", "caption_field", "query", "save_record", "delete_record", "delete_selection"), base),
        "extended": {key: key in extended for key in ("table", "migration_plan", "migrate")},
    }


def validate(columns, where, order_by, limit, *, relations=False):
    """The portable grammar takes only column names, never an expression or a predicate."""
    projection = _REFERENCE if relations else _FIELD
    if not columns or any(not projection.fullmatch(name) for name in columns):
        raise ValueError("Invalid projection")
    if len(set(columns)) != len(columns):
        raise ValueError("Duplicate column")
    if any(not _FIELD.fullmatch(name.removeprefix("-")) for name in order_by):
        raise ValueError("Invalid ordering")
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError("Invalid limit")
    for name, operator, value in where:
        if not _FIELD.fullmatch(name) or operator not in _OPERATORS:
            raise ValueError("Invalid condition")
        if operator != "exact" and not isinstance(value, str):
            raise ValueError("Text comparison requires text")


class PageQuery:
    """Ordered result metadata and a repeatable read on the current call."""

    def __init__(self, columns, fetch):
        self.columns = columns
        self._fetch = fetch

    def fetch(self):
        return self._fetch()


class AsyncPageQuery:
    def __init__(self, query, server):
        self.columns = query.columns
        self._query = query
        self._server = server

    async def fetch(self):
        return await self._server.run_sync(self._query.fetch)


class PageDatabase:
    """Expose the call's native operations and add the portable page queries."""

    capabilities = capabilities()

    def __init__(self, native):
        self.native = native

    def __getattr__(self, key):
        return getattr(self.native, key)

    @contextmanager
    def _record_transaction(self):
        try:
            yield
            self.native.commit()
        except BaseException:
            self.native.rollback()
            raise

    @staticmethod
    def _check_key(key):
        if not (type(key) is int or (type(key) is str and key and key not in {
            "*newrecord*", "*norecord*", "*loaditem*", "*dismiss*"
        })):
            raise ValueError("Expected a record key")

    def save_record(self, table, pkey, data):
        """One authorized insert or update. The caller supplies only writable scalar fields."""
        if not isinstance(data, dict) or not data or any(
            not isinstance(name, str) or not _FIELD.fullmatch(name) or isinstance(value, (dict, list, tuple, set))
            for name, value in data.items()
        ):
            raise ValueError("Expected a flat record")
        insert = pkey == "*newrecord*"
        if not insert:
            self._check_key(pkey)
        if self.pkey(table) in data:
            raise ValueError("The record key is separate from the writable fields")
        with self._record_transaction():
            saved = self._save_row(table, pkey, dict(data), insert)
            self._check_key(saved)
        return saved

    def delete_record(self, table, pkey):
        return self.delete_selection(table, [pkey])

    def delete_selection(self, table, pkeys):
        """Delete exactly the supplied identities, or roll back the entire request."""
        if not isinstance(pkeys, list) or not pkeys:
            raise ValueError("Expected a nonempty list of record keys")
        for key in pkeys:
            self._check_key(key)
        if len(set(pkeys)) != len(pkeys):
            raise ValueError("Duplicate record key")
        with self._record_transaction():
            for key in pkeys:
                self._delete_row(table, key)
        return len(pkeys)

    def table(self, name):
        raise NotImplementedError("Unsupported database operation: table")

    def migrate(self):
        raise NotImplementedError("Unsupported database operation: migrate")

    def migration_plan(self):
        raise NotImplementedError("Unsupported database operation: migration_plan")


class AsqueelPageDatabase(PageDatabase):
    capabilities = capabilities("table", "migrate", "migration_plan")

    def table(self, name):
        return self.native.table(name)

    def _current_row(self, source, pkey):
        row = source.query(where=f"${source.pkey}=:key", sqlparams={"key": pkey},
                           for_update=True).fetchRecord(ignoreMissing=True)
        if row is None:
            raise LookupError("Record not found")
        return dict(row)

    def _save_row(self, table, pkey, data, insert):
        source = self.table(table)
        if not set(data) <= set(source.model.columns):
            raise ValueError("Unknown model field")
        if insert:
            source.insert(data)
            return data[source.pkey]
        old = self._current_row(source, pkey)
        source.update({**old, **data}, old_record=old)
        return old[source.pkey]

    def _delete_row(self, table, pkey):
        source = self.table(table)
        source.delete(self._current_row(source, pkey))

    def migrate(self):
        return self.native.migrate()

    def migration_plan(self):
        return self.native.migration_plan()

    def pkey(self, table):
        return self.table(table).pkey

    def caption_field(self, table):
        name = self.table(table).model.attributes.get("caption_field")
        if not name:
            raise ValueError(f"No caption_field for {table!r}")
        return name

    def query(self, table, columns, where, order_by, limit):
        validate(columns, where, order_by, limit, relations=True)
        source = self.table(table)
        for name in [*(item[0] for item in where), *(item.removeprefix("-") for item in order_by)]:
            if source.column(name) is None:
                raise ValueError(f"Unknown column {name!r}")
        expressions = []
        for field in columns:
            if source.column(field) is None:
                # A hidden field may refer to a preceding relation's compiled output.
                # Physical fields with that name are separate projections and must
                # still trigger the collision check below.
                if any(expr.startswith("@") for expr in expressions):
                    previous = source.query(columns=",".join(expressions), limit=1).columns
                    if field in {column["name"] for column in previous}:
                        continue
                raise ValueError(f"Unknown column {field!r}")
            # Let Asqueel compile relation names for both metadata and row keys.
            expressions.append(field if field.startswith("@") else f"${field}")
        projection = ",".join(expressions)
        ordering = ",".join(
            f"${name[1:]} DESC" if name.startswith("-") else f"${name}" for name in order_by
        )
        predicates, bindings = [], {}
        for index, (field, operator, value) in enumerate(where):
            key = f"page_{index}"
            column, parameter = f"${field}", f":{key}"
            if operator == "exact":
                if value is None:
                    predicates.append(f"{column} IS NULL")
                    continue
                predicates.append(f"{column} = {parameter}")
            else:
                column = f"CAST({column} AS TEXT)"
                if operator.startswith("i"):
                    column, parameter = f"LOWER({column})", f"LOWER({parameter})"
                if operator.endswith("startswith"):
                    predicates.append(f"SUBSTR({column},1,LENGTH({parameter})) = {parameter}")
                elif value == "":
                    predicates.append(f"{column} IS NOT NULL")
                    continue
                else:
                    predicates.append(f"REPLACE({column},{parameter},'') <> {column}")
            bindings[key] = value
        query = source.query(
            columns=projection,
            where=" AND ".join(predicates) or None,
            sqlparams=bindings,
            order_by=ordering or None,
            limit=limit,
        )
        descriptors = query.columns
        names = [col["name"] for col in descriptors]
        if len(names) != len(expressions) or len(set(names)) != len(names):
            raise ValueError("Ambiguous projection")

        def fetch():
            # Asqueel treats a zero limit as unrestricted.
            if limit == 0:
                return []
            return [{name: row[name] for name in names} for row in query.fetch()]

        return PageQuery(descriptors, fetch)


class SqlAlchemyPageDatabase(PageDatabase):
    """Use only tables in the configured SQLAlchemy model."""

    def __init__(self, native):
        super().__init__(native)
        self.capabilities = capabilities(base=native.info["metadata"] is not None)

    def _save_row(self, table, pkey, data, insert):
        source = self._table(table)
        if not set(data) <= set(source.c.keys()):
            raise ValueError("Unknown model field")
        if insert:
            result = self.native.execute(source.insert().values(**data))
            return result.inserted_primary_key[0]
        column = source.c[self.pkey(table)]
        result = self.native.execute(source.update().where(column == pkey).values(**data))
        if result.rowcount != 1:
            raise LookupError("Record not found")
        return pkey

    def _delete_row(self, table, pkey):
        source = self._table(table)
        result = self.native.execute(source.delete().where(source.c[self.pkey(table)] == pkey))
        if result.rowcount != 1:
            raise LookupError("Record not found")

    def _table(self, table):
        metadata = self.native.info["metadata"]
        if metadata is None:
            raise NotImplementedError("Page access unsupported without SQLAlchemy metadata")
        return metadata.tables[table]

    def pkey(self, table):
        (key,) = self._table(table).primary_key.columns
        return key.name

    def caption_field(self, table):
        return self._table(table).info["caption_field"]

    def query(self, table, columns, where, order_by, limit):
        from sqlalchemy import func, select, types

        validate(columns, where, order_by, limit)
        source = self._table(table)
        fields = [source.c[name] for name in columns]
        statement = select(*fields)
        for field, operator, value in where:
            column = source.c[field]
            if operator == "exact":
                predicate = column.is_(None) if value is None else column == value
            else:
                if operator.startswith("i"):
                    column, value = func.lower(column), value.lower()
                if operator.endswith("startswith"):
                    predicate = func.substr(column, 1, len(value)) == value
                elif not value:
                    predicate = column.is_not(None)
                else:
                    predicate = func.replace(column, value, "") != column
            statement = statement.where(predicate)
        for name in order_by:
            field = source.c[name.removeprefix("-")]
            statement = statement.order_by(field.desc() if name.startswith("-") else field)
        statement = statement.limit(limit)

        codes = {
            types.String: "T",
            types.BigInteger: "L",
            types.Integer: "I",
            types.Boolean: "B",
            types.Float: "R",
            types.Numeric: "N",
            types.DateTime: "DH",
            types.Date: "D",
            types.Time: "H",
        }
        descriptors = [
            dict(
                name=col.name,
                dtype=next((v for t, v in codes.items() if isinstance(col.type, t)), None),
                source=f"{source.fullname}.{col.name}",
                name_long=col.info.get("name_long"),
                name_short=col.info.get("name_short"),
            )
            for col in fields
        ]
        names = [col["name"] for col in descriptors]
        if len(set(names)) != len(names):
            raise ValueError("Ambiguous projection")

        def fetch():
            return [dict(zip(names, row, strict=True)) for row in self.native.execute(statement)]

        return PageQuery(descriptors, fetch)


class DjangoPageDatabase(PageDatabase):
    """Use a Django model label and the connection selected by the Kajenn handler."""

    def _record_transaction(self):
        from django.db import transaction

        return transaction.atomic(using=self.native.alias)

    def _save_row(self, table, pkey, data, insert):
        model = self._model(table)
        fields = {field.attname for field in model._meta.concrete_fields if not field.primary_key and not field.generated}
        if not set(data) <= fields:
            raise ValueError("Unknown model field")
        rows = model.objects.using(self.native.alias)
        if insert:
            return rows.create(**data).pk
        if rows.filter(pk=pkey).update(**data) != 1:
            raise LookupError("Record not found")
        return pkey

    def _delete_row(self, table, pkey):
        model = self._model(table)
        _, counts = model.objects.using(self.native.alias).filter(pk=pkey).delete()
        if counts.get(model._meta.label, 0) != 1:
            raise LookupError("Record not found")

    def _model(self, table):
        from django.apps import apps

        return apps.get_model(table)

    def pkey(self, table):
        return self._model(table)._meta.pk.name

    def caption_field(self, table):
        return self._model(table).caption_field

    def query(self, table, columns, where, order_by, limit):
        from django.db import models

        validate(columns, where, order_by, limit)
        model = self._model(table)
        allowed = {field.name: field for field in model._meta.concrete_fields}
        fields = [
            *columns,
            *(item[0] for item in where),
            *(item.removeprefix("-") for item in order_by),
        ]
        if not set(fields) <= allowed.keys():
            raise ValueError("Unknown model field")
        rows = model.objects.using(self.native.alias).all()
        for name, operator, value in where:
            rows = rows.filter(**{f"{name}__{operator}": value})
        rows = rows.order_by(*order_by).values(*columns)[:limit]

        codes = {
            models.CharField: "T",
            models.TextField: "T",
            models.BigIntegerField: "L",
            models.IntegerField: "I",
            models.BooleanField: "B",
            models.FloatField: "R",
            models.DecimalField: "N",
            models.DateTimeField: "DH",
            models.DateField: "D",
            models.TimeField: "H",
        }
        descriptors = []
        for name in columns:
            field = allowed[name]
            value_field = field.target_field if field.is_relation else field
            descriptors.append(
                dict(
                    name=name,
                    dtype=next((v for t, v in codes.items() if isinstance(value_field, t)), None),
                    source=f"{model._meta.label}.{name}",
                    name_long=str(field.verbose_name) if field.verbose_name is not None else None,
                    name_short=None,
                )
            )
        names = tuple(columns)

        def fetch():
            return [{name: row[name] for name in names} for row in rows.all()]

        return PageQuery(descriptors, fetch)


class AsyncPageDatabase:
    """The native asynchronous view and the same call's portable queries on the server pool."""

    def __init__(self, handler, page, native):
        self._handler = handler
        self._page = page
        self.native = native
        self.capabilities = page.capabilities

    def __getattr__(self, key):
        return getattr(self.native, key)

    async def query(self, table, columns, where, order_by, limit):
        query = await self._handler.server.run_sync(
            lambda: self._page.query(table, columns, where, order_by, limit)
        )
        return AsyncPageQuery(query, self._handler.server)

    async def save_record(self, table, pkey, data):
        return await self._handler.server.run_sync(lambda: self._page.save_record(table, pkey, data))

    async def delete_record(self, table, pkey):
        return await self._handler.server.run_sync(lambda: self._page.delete_record(table, pkey))

    async def delete_selection(self, table, pkeys):
        return await self._handler.server.run_sync(lambda: self._page.delete_selection(table, pkeys))

    async def caption_field(self, table):
        return await self._handler.server.run_sync(lambda: self._page.caption_field(table))

    async def pkey(self, table):
        return await self._handler.server.run_sync(lambda: self._page.pkey(table))


class PageDatabases:
    """Own one page view per taken object, released together with that object."""

    def __init__(self, server):
        super().__init__(server)
        self._pages = {}

    def page_capabilities(self, name):
        """Check the application's database before taking a connection."""
        return self.page_database.capabilities

    def page_db(self, native):
        if native not in self._pages:
            self._pages[native] = self.page_database(native)
        return self._pages[native]

    def async_page_db(self, native):
        return AsyncPageDatabase(self, self.page_db(native), self.async_view(native))

    def forget_page_db(self, native):
        self._pages.pop(native, None)
