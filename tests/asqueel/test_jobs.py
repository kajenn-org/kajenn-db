# Copyright 2026 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
"""Data jobs against a real Asqueel host, without HTTP or a server lifespan."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from kajenn_db.asqueel import AsqueelJobsHandler
from kajenn_db.jobs import JobError


@pytest.fixture
def jobs(tmp_path, sqlite_source):
    handler = AsqueelJobsHandler(None)
    lib = tmp_path / "lib"
    for folder in ("upgrades", "batches"):
        (lib / folder).mkdir(parents=True)
    handler.add_database("app", {"source": sqlite_source, "job_modules": {"shop": lib}})
    try:
        yield handler
    finally:
        handler.databases["app"].close()


def query(tmp_path, sql):
    db = sqlite3.connect(tmp_path / "notes.sqlite")
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


INSERT = """def main(ctx):
    ctx.db.execute("INSERT INTO note(id) VALUES (:v)", {"v":ctx.script}).close()
"""


def test_upgrade_history(jobs, tmp_path):
    folder = tmp_path / "lib/upgrades"
    script = folder / "010_init.py"
    script.write_text(INSERT)
    assert jobs.upgrade("app")[0]["status"] == "done"
    assert jobs.upgrade("app")[0]["status"] == "skipped"
    script.write_text(INSERT + "# changed")
    with pytest.raises(JobError):
        jobs.upgrade("app")
    script.write_text(INSERT)
    earlier = folder / "001_late.py"
    earlier.write_text(INSERT)
    with pytest.raises(JobError):
        jobs.upgrade("app")
    script.unlink()
    with pytest.raises(JobError):
        jobs.upgrade("app")
    assert query(tmp_path, "SELECT id FROM note") == [("010_init",)]


def test_failure_stops_following_upgrades(jobs, tmp_path):
    folder = tmp_path / "lib/upgrades"
    (folder / "001_good.py").write_text(INSERT)
    (folder / "002_error.py").write_text(INSERT + "    raise ValueError('sensitive')\n")
    (folder / "003_wait.py").write_text(INSERT)
    with pytest.raises(JobError):
        jobs.upgrade("app")
    assert query(tmp_path, "SELECT id FROM note") == [("001_good",)]
    assert query(tmp_path, "SELECT status,error_type FROM kajenn_data_jobs ORDER BY script") == [
        ("done", None),
        ("failed", "ValueError"),
    ]


def test_resume_and_repeat(jobs, tmp_path):
    (tmp_path / "lib/batches/align.py").write_text(
        """from kajenn_db.jobs import More
def main(ctx):
    i = ctx.checkpoint or 0
    ctx.db.execute("INSERT INTO note(id) VALUES (:v)", {"v": ctx.run_id + str(i)}).close()
    if i == 1: ctx.db.execute("SELECT id FROM ready").close()
    if i < 2: return More(i + 1)
"""
    )

    def run(key):
        return jobs.batch("app", job="shop.align", run_id=key)[0]

    with pytest.raises(JobError):
        run("a")
    assert query(tmp_path, "SELECT id FROM note") == [("a0",)]
    assert query(tmp_path, "SELECT blocks,checkpoint FROM kajenn_data_jobs") == [(1, "1")]
    query(tmp_path, "CREATE TABLE ready(id TEXT)")
    assert run("a")["blocks"] == 3
    assert run("a")["status"] == "skipped"
    assert run("b")["blocks"] == 3
    assert query(tmp_path, "SELECT count(*) FROM note") == [(6,)]


def test_two_callers(jobs, tmp_path):
    (tmp_path / "lib/upgrades/001_create.py").write_text(INSERT)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(jobs.upgrade, ["app", "app"]))
    assert sorted(result[0]["status"] for result in results) == ["done", "skipped"]
    assert query(tmp_path, "SELECT count(*) FROM note") == [(1,)]


@pytest.mark.parametrize("name", ["shop.abc", "../abc", "shop.../secrets", "unknown.test"])
def test_unregistered_job(jobs, name):
    with pytest.raises(JobError):
        jobs.batch("app", job=name, run_id="a")


@pytest.mark.parametrize(
    "line",
    [
        "ctx.db.commit()",
        "ctx.db.execute('COMMIT')",
        "ctx.db.execute('SELECT 1; COMMIT')",
        "try: ctx.db.execute('SELECT id FROM missing')\n    except Exception: pass",
    ],
)
def test_transaction_boundary(jobs, tmp_path, line):
    (tmp_path / "lib/upgrades/001_notes.py").write_text(INSERT + "    " + line + "\n")
    with pytest.raises(JobError):
        jobs.upgrade("app")
    assert query(tmp_path, "SELECT COUNT(*) FROM note") == [(0,)]


def test_unfinished_block_requires_original_job_and_code(jobs, tmp_path):
    folder = tmp_path / "lib/batches"
    original = folder / "align.py"
    flag = tmp_path / "stop"
    flag.touch()
    code = (
        INSERT
        + f"    from pathlib import Path\n    if Path({str(flag)!r}).exists(): raise KeyboardInterrupt\n"
    )
    original.write_text(code)
    (folder / "other.py").write_text(INSERT)

    def align():
        return jobs.batch("app", job="shop.align", run_id="a")[0]

    with pytest.raises(KeyboardInterrupt):
        align()
    assert query(tmp_path, "SELECT COUNT(*) FROM note") == [(0,)]
    with pytest.raises(JobError, match="unfinished"):
        jobs.batch("app", job="shop.other", run_id="a")
    original.write_text(code + "# changed")
    with pytest.raises(JobError, match="changed"):
        align()
    flag.unlink()
    original.write_text(code)
    assert align()["status"] == "done"
    assert jobs.batch("app", job="shop.other", run_id="a")[0]["status"] == "done"


def test_invalid_checkpoint_rolls_back(jobs, tmp_path):
    (tmp_path / "lib/batches/invalid.py").write_text(
        INSERT + "    from kajenn_db.jobs import More\n    return More(None)\n"
    )
    with pytest.raises(JobError):
        jobs.batch("app", job="shop.invalid", run_id="a")
    assert query(tmp_path, "SELECT COUNT(*) FROM note") == [(0,)]


def test_catalog_is_opt_in_and_requires_a_real_directory(jobs, tmp_path):
    from kajenn_db.jobs import run

    assert {"upgrade", "batch"} <= jobs.capabilities
    db = jobs.databases["app"]
    with pytest.raises(JobError, match="No job modules"):
        run(db, {})
    with pytest.raises(JobError, match="cannot take a run ID"):
        run(db, jobs.catalogs["app"], run_id="a")
    folder = tmp_path / "lib/upgrades"
    (folder / "__init__.py").write_text("raise AssertionError")
    (folder / "README.md").write_text("Ignored")
    assert jobs.upgrade("app") == []
    (folder / "001_alias.py").symlink_to(folder / "__init__.py")
    with pytest.raises(JobError, match="Unexpected job entry"):
        jobs.upgrade("app")
    folder.rename(tmp_path / "saved")
    assert jobs.upgrade("app") == []
    folder.write_text("invalid")
    with pytest.raises(JobError, match="Invalid job directory"):
        jobs.upgrade("app")
    folder.unlink()
    folder.symlink_to(tmp_path / "saved", target_is_directory=True)
    with pytest.raises(JobError, match="unsafe job directory"):
        jobs.upgrade("app")


@pytest.mark.parametrize(
    "body",
    [
        "    return False",
        "    try: ctx.db.execute('SELECT id FROM missing')\n    except Exception: ctx.db.execute('SELECT 1')",
    ],
)
def test_bad_script_cannot_commit(jobs, tmp_path, body):
    (tmp_path / "lib/upgrades/001_notes.py").write_text(INSERT + body + "\n")
    with pytest.raises(JobError):
        jobs.upgrade("app")
    assert query(tmp_path, "SELECT COUNT(*) FROM note") == [(0,)]


def test_unknown_backend_rejected_before_script():
    from types import SimpleNamespace
    from kajenn_db.jobs import _lock

    with pytest.raises(JobError, match="Unsupported database"):
        _lock(SimpleNamespace(implementation="unknown"))
