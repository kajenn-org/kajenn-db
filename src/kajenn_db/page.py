# Copyright 2026 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
"""A page database uses a handler's native transaction for the current call."""

from __future__ import annotations

import re

_FIELD = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_REFERENCE = re.compile(r"(?:@[A-Za-z_][A-Za-z_0-9]*\.)*[A-Za-z_][A-Za-z_0-9]*")
_OPERATORS = {"exact", "startswith", "istartswith", "contains", "icontains"}


def capabilities(*extended, base=True):
    return {
        "base": dict.fromkeys(("pkey", "caption_field", "query"), base),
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
            if field.startswith("@"):
                # Keep the PageDatabase name when Asqueel 0.11 adds its _at_ prefix.
                alias = field.replace("@", "_").replace(".", "_")
                expressions.append(f"{field} AS {alias}")
            else:
                expressions.append(f"${field}")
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
