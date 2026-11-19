#!/usr/bin/env python3
"""One-off cleanup of owners.gender values (in place, prints before/after).

Default database is data/opi_host.db (NOT owners.db -- the store keeps a single
SQLite file named opi_host.db). A .bak copy is written next to it before writing.

Usage:
  /usr/bin/python3 scripts/clean_gender.py
  /usr/bin/python3 scripts/clean_gender.py data/opi_host.db
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.ui.enroll import normalize_gender  # noqa: E402


def main() -> int:
    candidates = [Path(arg) for arg in sys.argv[1:]] or [
        Path("data/opi_host.db"),
        Path("data/owners.db"),
    ]
    db = next((path for path in candidates if path.exists()), None)
    if db is None:
        print("database not found, tried: %s" % ", ".join(str(path) for path in candidates))
        return 1
    shutil.copy2(db, db.with_suffix(db.suffix + ".bak"))
    print("backup written: %s.bak" % db)

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT owner_id, gender FROM owners").fetchall()
    print("before:")
    for row in rows:
        print("  %-20s %r -> %r" % (row["owner_id"], row["gender"], normalize_gender(row["gender"])))
    for row in rows:
        conn.execute(
            "UPDATE owners SET gender=? WHERE owner_id=?",
            (normalize_gender(row["gender"]), row["owner_id"]),
        )
    conn.commit()
    print("after:")
    for row in conn.execute("SELECT owner_id, gender FROM owners").fetchall():
        print("  %-20s %r" % (row["owner_id"], row["gender"]))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
