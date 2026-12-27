# Copyright 2026 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
"""Paired checkout contract test. No web server or external service required."""

import json
import os
import sqlite3
import subprocess
import sys


CONFIG = """
from kajenn.config import AsgiConfigBuilder
from kajenn_db.asqueel import AsqueelJobsHandler
from asqueel import SqlDatabaseConfig
from pathlib import Path
base=Path(__file__).parent
class ServerConfiguration(AsgiConfigBuilder):
    def main(self, root):
        source=SqlDatabaseConfig()
        r=source.source.db("testdb",implementation="sqlite")
        r.connection("main",database=str(base/"test.sqlite"))
        r.packages().package("app",sqlschema="main",sqlprefix=False).table("note",pkey="id").column("id")
        dbs=root.configuration().databases(handler_class=AsqueelJobsHandler)
        dbs.database(code="default",source=source,job_modules={"shop":str(base/"lib")})
"""


def test_no_listener_and_crash_resume(tmp_path):
    recipe = tmp_path / "config.py"
    recipe.write_text(CONFIG)
    # An audit hook prevents network listeners even if the CLI regresses.
    (tmp_path / "sitecustomize.py").write_text(
        "import sys, os\ndef check(event, args):\n"
        "    if event == 'socket.bind': os._exit(91)\nsys.addaudithook(check)\n"
    )
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(tmp_path), *sys.path]))
    upgrades = tmp_path / "lib/upgrades"
    batches = tmp_path / "lib/batches"
    upgrades.mkdir(parents=True)
    batches.mkdir()
    (upgrades / "010_init.py").write_text(
        """import os
def main(ctx):
    ctx.db.execute("INSERT INTO note(id) VALUES ('upgrade')").close()
    if os.getenv("KJ_TEST_CRASH") == "1": os._exit(82)
"""
    )
    (batches / "align.py").write_text(
        """import os
from kajenn_db.jobs import More
def main(ctx):
    i = ctx.checkpoint or 0
    ctx.db.execute("INSERT INTO note(id) VALUES (:v)", {"v":ctx.run_id + str(i)}).close()
    if i == 1 and os.getenv("KJ_TEST_CRASH") == "1": os._exit(82)
    if i < 2: return More(i+1)
"""
    )

    def run(operation, *options, crash=False):
        result = subprocess.run(
            [sys.executable, "-m", "kajenn", "db", operation, str(recipe), "default", *options],
            env={**env, "KJ_TEST_CRASH": str(int(crash))},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == (82 if crash else 0), result.stderr
        if not crash:
            return json.loads(result.stdout)["result"][0]

    db = sqlite3.connect(tmp_path / "test.sqlite")
    try:
        db.execute("CREATE TABLE note(id TEXT PRIMARY KEY)")
        run("upgrade", crash=True)
        assert db.execute("SELECT COUNT(*) FROM note").fetchone() == (0,)
        assert run("upgrade")["status"] == "done"
        assert run("upgrade")["status"] == "skipped"
        args = ["batch", "--job", "shop.align", "--run-id", "first"]
        run(*args, crash=True)
        assert db.execute("SELECT id FROM note ORDER BY id").fetchall() == [
            ("first0",),
            ("upgrade",),
        ]
        assert run(*args)["blocks"] == 3
        assert run(*args)["status"] == "skipped"
        assert run(*args[:-1], "second")["blocks"] == 3
        assert db.execute("SELECT COUNT(*) FROM note").fetchone() == (7,)
    finally:
        db.close()
