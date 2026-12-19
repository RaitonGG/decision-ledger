# Decision Ledger

A local command-line ledger for project decisions, their source references, and explicit human review. Requires Python 3; no packages or network access. Run commands from the project being recorded; the database is `.decision-ledger.sqlite3` in that directory. Keep it out of version control if it contains private conversations.

```sh
python3 /path/to/ledger.py add 'Keep self-hosting free of subscription requirements' --source 'Conversation 2026-12-19, message 42'
python3 /path/to/ledger.py list --status pending
python3 /path/to/ledger.py approve 1
python3 /path/to/ledger.py export
```

Paste the export into a new coding-agent session. `edit ID 'new text' --source 'reference'` returns an edited decision to pending review. `reject ID` excludes it from export; `delete ID` removes it. Source references are supplied by the user and are not automatically checked. Back up the SQLite database to preserve the ledger.

This first version does not read conversations, automatically identify decisions, connect to Claude Code or Codex, or inject context after compaction. Export is manual; the agent may still ignore instructions. Do not mistake it for a complete integration.
