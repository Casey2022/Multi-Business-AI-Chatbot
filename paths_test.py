#!/usr/bin/env python3
"""paths_test.py: the database and search index can live on a persistent disk.

Run it:  python3 paths_test.py

Render rebuilds the code folder on every deploy, so owners' edits vanished
with each one. paths.py puts both files under DATA_DIR (a Render disk) when
it's set. What has to hold:
  - unset, both stay next to the code, whatever folder a script runs from
    (a relative path once created a second, empty database by accident);
  - set, the app really writes there: a fresh process makes the database
    and its tables inside DATA_DIR and nothing next to the code;
  - set to a folder that isn't there (a disk that didn't mount), the app
    refuses to start, saying why, instead of writing where nothing is kept.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
PYTHON = sys.executable
PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          + (f"\n         {detail}" if detail and not condition else ""))


def run(code, env_extra, cwd):
    env = {k: v for k, v in os.environ.items() if k != "DATA_DIR"}
    env.update(env_extra)
    return subprocess.run([PYTHON, "-c", code], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)


def main():
    elsewhere = tempfile.mkdtemp(prefix="paths_cwd_")
    probe = ("import sys; sys.path.insert(0, %r); import db, rag; "
             "print(db.DB_PATH); print(rag.CHROMA_DB_PATH)" % str(ROOT))

    print("\nDATA_DIR unset")
    r = run(probe, {}, elsewhere)
    lines = r.stdout.split()
    check("the database is next to the code, run from another folder",
          r.returncode == 0 and lines and lines[0] == str(ROOT / "chatbot.db"),
          r.stdout + r.stderr[-400:])
    check("…and so is the search index (it used to follow the working folder)",
          len(lines) > 1 and lines[1] == str(ROOT / "chroma_db"), r.stdout)

    print("\nDATA_DIR set to a disk")
    disk = Path(tempfile.mkdtemp(prefix="paths_disk_"))
    r = run(probe, {"DATA_DIR": str(disk)}, elsewhere)
    lines = r.stdout.split()
    check("both files point at the disk",
          lines[:2] == [str(disk / "chatbot.db"), str(disk / "chroma_db")],
          r.stdout + r.stderr[-400:])
    make = ("import sys; sys.path.insert(0, %r); import db; db.init_db(); "
            "c = db.get_connection(); "
            "print(c.execute(\"SELECT COUNT(*) FROM sqlite_master WHERE name='businesses'\")"
            ".fetchone()[0])" % str(ROOT))
    before = (ROOT / "chatbot.db").stat().st_mtime if (ROOT / "chatbot.db").exists() else None
    r = run(make, {"DATA_DIR": str(disk)}, elsewhere)
    check("a fresh process creates the database and its tables on the disk",
          r.returncode == 0 and r.stdout.strip() == "1" and (disk / "chatbot.db").exists(),
          r.stdout + r.stderr[-400:])
    after = (ROOT / "chatbot.db").stat().st_mtime if (ROOT / "chatbot.db").exists() else None
    check("…and leaves the database next to the code untouched", before == after)

    print("\nDATA_DIR set to a folder that isn't there")
    gone = str(disk / "not-mounted")
    r = run("import sys; sys.path.insert(0, %r); import db" % str(ROOT),
            {"DATA_DIR": gone}, elsewhere)
    check("importing the database layer fails", r.returncode != 0)
    check("…saying what's wrong and where", "DataDirMissing" in r.stderr and gone in r.stderr,
          r.stderr[-400:])
    check("…and creates nothing there", not os.path.exists(gone))

    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    for name in FAILED:
        print(f"  FAILED: {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
