#!/usr/bin/env python3
"""Compatibility entry point for the v1 prototype command line.

Same commands and the same default database (.decision-ledger.sqlite3 in the current
directory). On first use a v1 database is backed up next to itself and upgraded in place;
every existing decision is kept with its status. The original v1 script is in legacy/ledger_v1.py.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from decision_ledger.cli import main  # noqa: E402

if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv and argv[0] == "list" and "--legacy-format" not in argv:
        argv = argv + ["--legacy-format"]
    main(argv, default_db=str(Path.cwd() / ".decision-ledger.sqlite3"))
