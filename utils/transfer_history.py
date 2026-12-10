"""Persistent snapshots of project changes and their confirmed outcomes."""
from contextlib import contextmanager, closing
import json
import sqlite3

from utils.app_config import RESOURCE_DIR

DATABASE = RESOURCE_DIR / 'transfer_history.sqlite3'


@contextmanager
def history_db():
    with closing(sqlite3.connect(DATABASE)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS batches (
                id INTEGER PRIMARY KEY, created TEXT NOT NULL, target TEXT NOT NULL, title TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS entries (
                batch INTEGER NOT NULL, number TEXT NOT NULL, previous TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', note TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (batch, number)
            );
        """)
        yield db


def start_batch(db, project, title, selected):
    with db:
        batch = db.execute("INSERT INTO batches(created,target,title) VALUES(datetime('now','localtime'),?,?)",
                           (project, title)).lastrowid
        db.executemany("INSERT INTO entries(batch,number,previous) VALUES(?,?,?)",
                       ((batch, n, json.dumps(ids)) for n, ids in selected.items()))
    return batch


def record(db, batch, number, state, note=''):
    with db:
        db.execute('UPDATE entries SET state=?,note=? WHERE batch=? AND number=?',
                   (state, note, batch, number))
