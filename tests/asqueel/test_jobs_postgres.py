# Copyright 2026 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
"""Exercise the data job ledger and the shared PostgreSQL lock."""

import psycopg
import pytest

from kajenn_db.asqueel import AsqueelJobsHandler
from kajenn_db.jobs import JobError


def test_postgres_jobs(pg_source, pg_schema, pg_dsn, tmp_path):
    handler = AsqueelJobsHandler(None)
    handler.add_database("app", {"source": pg_source, "job_modules": {pg_schema: tmp_path}})
    for folder in ("upgrades", "batches"):
        (tmp_path / folder).mkdir()
    (tmp_path / "upgrades/001_notes.py").write_text(
        f"""def main(ctx):
    ctx.db.execute("INSERT INTO {pg_schema}.note(id) VALUES ('first')").close()
"""
    )
    (tmp_path / "batches/align.py").write_text(
        f"""from kajenn_db.jobs import More
def main(ctx):
    i = ctx.checkpoint or 0
    ctx.db.execute("INSERT INTO {pg_schema}.note(id) VALUES (:v)", {{"v": str(i)}}).close()
    if not i: return More(1)
"""
    )
    try:
        with psycopg.connect(pg_dsn) as other:
            other.execute("SELECT pg_advisory_xact_lock(1263152974,1)")
            with pytest.raises(JobError, match="lock"):
                handler.upgrade("app")
        assert handler.upgrade("app")[0]["status"] == "done"
        assert handler.upgrade("app")[0]["status"] == "skipped"
        assert handler.batch("app", job=f"{pg_schema}.align", run_id="a")[0]["blocks"] == 2
        with psycopg.connect(pg_dsn) as conn:
            assert conn.execute(f"SELECT count(*) FROM {pg_schema}.note").fetchone() == (3,)
    finally:
        handler.databases["app"].close()
