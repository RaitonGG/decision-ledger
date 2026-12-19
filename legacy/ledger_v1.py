#!/usr/bin/env python3
"""Local, human-reviewed project decision ledger."""
import argparse
import json
import sqlite3
from pathlib import Path

def connect(path):
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY, decision TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL DEFAULT "pending")')
    return db

def main():
    parser = argparse.ArgumentParser(description='Keep and export reviewed project decisions.')
    parser.add_argument('--db', default=str(Path.cwd() / '.decision-ledger.sqlite3'))
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add'); add.add_argument('decision'); add.add_argument('--source', required=True)
    listing = sub.add_parser('list'); listing.add_argument('--status', choices=['pending', 'approved', 'rejected'])
    for name in ('approve', 'reject', 'delete'):
        action = sub.add_parser(name); action.add_argument('id', type=int)
    edit = sub.add_parser('edit'); edit.add_argument('id', type=int); edit.add_argument('decision'); edit.add_argument('--source', required=True)
    sub.add_parser('export')
    args = parser.parse_args()
    with connect(args.db) as db:
        if args.command == 'add':
            if not args.decision.strip() or not args.source.strip(): parser.error('decision and source must not be empty')
            cur = db.execute('INSERT INTO decisions(decision,source) VALUES (?,?)', (args.decision.strip(), args.source.strip())); print(f'Added pending decision {cur.lastrowid}.')
        elif args.command == 'list':
            rows = db.execute('SELECT id,decision,source,status FROM decisions WHERE (? IS NULL OR status=?) ORDER BY id', (args.status, args.status))
            print(json.dumps([dict(zip(('id','decision','source','status'), row)) for row in rows], indent=2, ensure_ascii=False))
        elif args.command == 'export':
            print('# Approved project decisions\n')
            for ident, decision, source in db.execute("SELECT id,decision,source FROM decisions WHERE status='approved' ORDER BY id"):
                print(f'- {decision}\n  Source: {source} (decision {ident})')
        else:
            if args.command == 'delete': cur = db.execute('DELETE FROM decisions WHERE id=?', (args.id,))
            elif args.command == 'edit':
                if not args.decision.strip() or not args.source.strip(): parser.error('decision and source must not be empty')
                cur = db.execute("UPDATE decisions SET decision=?, source=?, status='pending' WHERE id=?", (args.decision.strip(), args.source.strip(), args.id))
            else: cur = db.execute('UPDATE decisions SET status=? WHERE id=?', ('approved' if args.command == 'approve' else 'rejected', args.id))
            if not cur.rowcount: parser.error('decision not found')
            print('Done.')

if __name__ == '__main__': main()
