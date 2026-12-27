# Copyright 2026 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
"""Trusted, offline-capable data scripts. Each call to main owns one data block."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_CREATE = """CREATE TABLE IF NOT EXISTS kajenn_data_jobs (
    module_name TEXT NOT NULL, kind TEXT NOT NULL, script TEXT NOT NULL,
    run_id TEXT NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL,
    checkpoint TEXT, blocks INTEGER NOT NULL, error_type TEXT,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (module_name, kind, script, run_id))"""
_WHERE = "module_name=:module AND kind=:kind AND script=:script AND run_id=:run_id"


class JobError(RuntimeError):
    """The catalog, execution history or result is inconsistent."""


@dataclass(frozen=True)
class More:
    """Commit this block and call main again with the given JSON cursor."""

    checkpoint: Any


class JobDatabase:
    """Narrow DML interface for trusted scripts. Never expose transaction controls."""

    def __init__(self, db):
        self._db = db
        self.failed = False

    def execute(self, sql: str, params=None):
        if self.failed:
            raise JobError("The block already failed")
        if not re.match(r"^\s*(SELECT|INSERT|UPDATE|DELETE|WITH)\b", sql, re.I) or ";" in sql:
            raise JobError("Expected one data statement without a semicolon")
        try:
            return self._db.execute(sql, params)
        except BaseException:
            self.failed = True
            raise


@dataclass(frozen=True)
class JobContext:
    """A borrowed transaction. The script must never commit, roll back or close it."""

    db: JobDatabase
    module: str
    script: str
    run_id: str
    checkpoint: Any


def _key(value: str) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise JobError("Invalid job identifier")
    return value


def _files(root: Path, folder: str) -> dict[str, bytes]:
    directory = root / folder
    if not root.is_dir() or directory.is_symlink():
        raise JobError("Missing or unsafe job directory")
    if not directory.exists():
        return {}
    if not directory.is_dir():
        raise JobError("Invalid job directory")
    files = {}
    for path in sorted(directory.iterdir(), key=lambda p: p.stem):
        if path.suffix != ".py" or path.name == "__init__.py":
            continue
        if path.is_symlink() or not path.is_file():
            raise JobError("Unexpected job entry")
        files[_key(path.stem)] = path.read_bytes()
    return files


def _execute(db, sql, **params):
    with closing(db.execute(sql, params or None)) as cursor:
        if sql.startswith("SELECT"):
            return cursor.fetchall()
    return []


def _digest(code):
    return hashlib.sha256(code).hexdigest()


def _lock(db):
    if db.implementation == "sqlite":
        _execute(db, "BEGIN IMMEDIATE")
    elif db.implementation == "postgres":
        if not _execute(db, "SELECT pg_try_advisory_xact_lock(1263152974, 1) AS acquired")[0][0]:
            raise JobError("Another data job holds the database lock")
    else:
        raise JobError("Unsupported database for transactional jobs")
    _execute(db, _CREATE)


def _history(db, module, files):
    rows = _execute(
        db,
        """SELECT script,digest,status FROM kajenn_data_jobs
        WHERE module_name=:module AND kind='upgrade'""",
        module=module,
    )
    history = {name: (digest, status) for name, digest, status in rows}
    if not history.keys() <= files.keys():
        raise JobError("Registered upgrade missing from catalog")
    pending = False
    for name, code in files.items():
        if name in history:
            digest, status = history[name]
            if digest != _digest(code) or pending:
                raise JobError("Upgrade changed or inserted out of order")
            if status == "done":
                continue
        pending = True


def _step(db, key, code):
    digest = _digest(code)
    query = "SELECT digest,status,checkpoint,blocks FROM kajenn_data_jobs WHERE " + _WHERE
    if db.implementation == "postgres":
        query += " FOR UPDATE"
    rows = _execute(db, query, **key)
    if rows:
        previous, status, checkpoint, blocks = rows[0]
        if previous != digest:
            raise JobError("Script changed since first execution")
        if status == "done":
            return "skipped", blocks, None
    else:
        # Persist identity before user code, even if its process is killed.
        _execute(
            db,
            """INSERT INTO kajenn_data_jobs
            (module_name,kind,script,run_id,digest,status,blocks)
            VALUES (:module,:kind,:script,:run_id,:digest,'pending',0)""",
            **key,
            digest=digest,
        )
        return "pending", 0, None
    _execute(db, "SAVEPOINT kajenn_block")
    try:
        job = key["module"] + "." + key["script"]
        namespace = {"__name__": job}
        exec(compile(code, job, "exec", dont_inherit=True), namespace)
        ctx = JobContext(
            JobDatabase(db),
            key["module"],
            key["script"],
            key["run_id"],
            json.loads(checkpoint) if checkpoint else None,
        )
        result = namespace["main"](ctx)
        if ctx.db.failed:
            raise JobError("Script suppressed a database error")
        if result is None:
            status, checkpoint = "done", None
        elif isinstance(result, More):
            value = json.dumps(result.checkpoint, sort_keys=True, allow_nan=False)
            if value in ("null", checkpoint):
                raise JobError("Checkpoint did not advance")
            status, checkpoint = "pending", value
        else:
            raise JobError("Expected More(checkpoint) or None")
        # A swallowed SQL exception also invalidates this savepoint.
        _execute(db, "RELEASE SAVEPOINT kajenn_block")
        blocks += 1
    except Exception as error:
        # Asqueel may already have rolled back the entire transaction, including
        # the lock. Reacquire it and never overwrite a later successful retry.
        db.rollback()
        _lock(db)
        _execute(
            db,
            """UPDATE kajenn_data_jobs SET status='failed', error_type=:error_type,
            updated_at=CURRENT_TIMESTAMP WHERE """
            + _WHERE
            + " AND blocks=:blocks AND digest=:digest AND status <> 'done'",
            **key,
            blocks=blocks,
            digest=digest,
            error_type=type(error).__name__,
        )
        return "failed", blocks, error
    _execute(
        db,
        """UPDATE kajenn_data_jobs SET checkpoint=:checkpoint, blocks=:blocks,
        status=:status, error_type=NULL, updated_at=CURRENT_TIMESTAMP WHERE """
        + _WHERE,
        **key,
        checkpoint=checkpoint,
        blocks=blocks,
        status=status,
    )
    return status, blocks, None


def run(database, modules, *, job=None, run_id=None):
    """Use only the configured catalog. The caller cannot supply a path or code."""
    if not modules:
        raise JobError("No job modules configured")
    if job is None:
        if run_id is not None:
            raise JobError("Upgrades cannot take a run ID")
        kind, run_id = "upgrade", "once"
        catalogs = {m: _files(root, "upgrades") for m, root in modules.items()}
    else:
        kind = "batch"
        _key(run_id)
        module, _, script = job.partition(".")
        if _key(module) not in modules or _key(script) not in (
            files := _files(modules[module], "batches")
        ):
            raise JobError("Unknown batch")
        catalogs = {module: {script: files[script]}}
    results = []
    with database.open() as db:
        if kind == "upgrade":
            _lock(db)
            for module, files in catalogs.items():
                _history(db, module, files)
            db.commit()
        for module, files in catalogs.items():
            for script, code in files.items():
                key = dict(module=module, kind=kind, script=script, run_id=run_id)
                while True:
                    _lock(db)
                    if kind == "upgrade":
                        _history(db, module, files)
                    # A second caller may resume this exact job between blocks,
                    # but must not interleave unrelated work with unfinished data.
                    unfinished = _execute(
                        db,
                        """SELECT module_name,kind,script,run_id
                        FROM kajenn_data_jobs WHERE status='pending'""",
                    )
                    if any(tuple(row) != (module, kind, script, run_id) for row in unfinished):
                        existing = _execute(
                            db, "SELECT status,digest FROM kajenn_data_jobs WHERE " + _WHERE, **key
                        )
                        if not existing or existing[0][0] != "done":
                            raise JobError("Resume the unfinished data job first")
                    status, blocks, failure = _step(db, key, code)
                    db.commit()
                    if failure is not None:
                        raise JobError(f"{module}.{script} failed") from failure
                    if status != "pending":
                        break
                results.append({**key, "status": status, "blocks": blocks})
    return results
