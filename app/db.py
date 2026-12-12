"""SQLite storage: clusters (one saved answer per information need), asks, sources, entities."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager

DB_PATH = os.getenv("DB_PATH", "communal.db")
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS clusters (
    id INTEGER PRIMARY KEY,
    question TEXT NOT NULL,
    topic TEXT NOT NULL,
    track TEXT NOT NULL DEFAULT 'Other',
    answer TEXT NOT NULL,
    ask_count INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1,
    stale INTEGER NOT NULL DEFAULT 0,
    stale_reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    checked_at REAL
);
CREATE TABLE IF NOT EXISTS asks (
    id INTEGER PRIMARY KEY,
    cluster_id INTEGER,
    question TEXT NOT NULL,
    reused INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    cluster_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    title TEXT,
    content_hash TEXT,
    checked_at REAL
);
CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    type TEXT NOT NULL,
    profile TEXT,
    profile_sources TEXT,
    profiled_at REAL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    room TEXT NOT NULL,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    reply_to INTEGER,
    is_agent INTEGER NOT NULL DEFAULT 0,
    pending INTEGER NOT NULL DEFAULT 0,
    meta TEXT,
    up INTEGER NOT NULL DEFAULT 0,
    down INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL,
    room TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    created_at REAL NOT NULL,
    done_at REAL
);
CREATE TABLE IF NOT EXISTS inbox_steps (
    id INTEGER PRIMARY KEY,
    inbox_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS timings (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    seconds REAL NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS match_evals (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    question TEXT NOT NULL,
    matched_id INTEGER NOT NULL,
    matched_question TEXT,
    judge_id INTEGER,
    judge_question TEXT,
    judge_reason TEXT,
    human TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS answer_evals (
    id INTEGER PRIMARY KEY,
    cluster_id INTEGER,
    question TEXT NOT NULL,
    in_scope INTEGER,
    reason TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS votes (
    message_id INTEGER NOT NULL,
    voter TEXT NOT NULL,
    vote INTEGER NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (message_id, voter)
);
CREATE TABLE IF NOT EXISTS vote_reasons (
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL,
    cluster_id INTEGER,
    question TEXT,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cluster_entities (
    cluster_id INTEGER NOT NULL,
    entity_id INTEGER NOT NULL,
    PRIMARY KEY (cluster_id, entity_id)
);
"""


@contextmanager
def conn():
    """One connection per operation, serialized by a process lock. Plenty for a demo."""
    with _lock:
        c = sqlite3.connect(DB_PATH)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()


def init() -> None:
    with conn() as c:
        c.executescript(SCHEMA)
        try:  # added after the first version; older databases get the column here
            c.execute("ALTER TABLE asks ADD COLUMN room TEXT")
        except sqlite3.OperationalError:
            pass
        # votes cast before one-vote-per-person existed are kept as one placeholder voter per answer
        if not c.execute("SELECT 1 FROM votes LIMIT 1").fetchone():
            for m in c.execute("SELECT id, up, down FROM messages WHERE up>0 OR down>0").fetchall():
                for kind, n in ((1, m["up"]), (-1, m["down"])):
                    c.executemany("INSERT OR IGNORE INTO votes (message_id, voter, vote, created_at) VALUES (?,?,?,?)",
                                  [(m["id"], f"earlier-{kind}-{i}", kind, now()) for i in range(min(n, 1))])
                # repeat presses by one person used to count more than once: keep one per answer
                c.execute("UPDATE messages SET up=MIN(up,1), down=MIN(down,1) WHERE id=?", (m["id"],))
        try:  # follow-up events: a deeper second pass on a question the first pass could not answer
            c.execute("ALTER TABLE inbox ADD COLUMN followup TEXT")
        except sqlite3.OperationalError:
            pass


def rows(sql: str, args: tuple = ()) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def row(sql: str, args: tuple = ()) -> dict | None:
    found = rows(sql, args)
    return found[0] if found else None


def execute(sql: str, args: tuple = ()) -> int:
    with conn() as c:
        return c.execute(sql, args).lastrowid


def now() -> float:
    return time.time()


def log_ask(cluster_id: int | None, question: str, reused: bool, room: str | None = None) -> None:
    execute(
        "INSERT INTO asks (cluster_id, question, reused, created_at, room) VALUES (?,?,?,?,?)",
        (cluster_id, question, int(reused), now(), room),
    )


def save_answer(cluster_id: int | None, question: str, topic: str, track: str, answer: str, sources: list[dict]) -> int:
    """Create a cluster, or replace the answer of an existing one (a refresh). Returns its id."""
    t = now()
    with conn() as c:
        if cluster_id is None:
            cluster_id = c.execute(
                "INSERT INTO clusters (question, topic, track, answer, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (question, topic, track, answer, t, t),
            ).lastrowid
        else:
            c.execute(
                "UPDATE clusters SET answer=?, version=version+1, stale=0, stale_reason=NULL, "
                "updated_at=?, checked_at=NULL, ask_count=ask_count+1 WHERE id=?",
                (answer, t, cluster_id),
            )
            c.execute("DELETE FROM sources WHERE cluster_id=?", (cluster_id,))
        c.executemany(
            "INSERT INTO sources (cluster_id, url, title) VALUES (?,?,?)",
            [(cluster_id, s["url"], s.get("title")) for s in sources],
        )
    return cluster_id


def link_entities(cluster_id: int, entities: list[dict]) -> None:
    with conn() as c:
        c.execute("DELETE FROM cluster_entities WHERE cluster_id=?", (cluster_id,))
        for e in entities:
            name = e["name"].strip()
            if not name:
                continue
            c.execute("INSERT OR IGNORE INTO entities (name, type) VALUES (?,?)", (name, e["type"]))
            eid = c.execute("SELECT id FROM entities WHERE name=?", (name,)).fetchone()["id"]
            c.execute("INSERT OR IGNORE INTO cluster_entities VALUES (?,?)", (cluster_id, eid))


def cluster_detail(cluster_id: int) -> dict | None:
    cl = row("SELECT * FROM clusters WHERE id=?", (cluster_id,))
    if not cl:
        return None
    cl["sources"] = rows("SELECT url, title, checked_at FROM sources WHERE cluster_id=?", (cluster_id,))
    cl["entities"] = rows(
        "SELECT e.id, e.name, e.type FROM entities e JOIN cluster_entities ce ON ce.entity_id=e.id "
        "WHERE ce.cluster_id=? ORDER BY e.name",
        (cluster_id,),
    )
    cl["variants"] = [
        r["question"]
        for r in rows(
            "SELECT question, MAX(created_at) t FROM asks WHERE cluster_id=? GROUP BY question ORDER BY t DESC LIMIT 12",
            (cluster_id,),
        )
    ]
    return cl


def post_message(room: str, author: str, body: str, reply_to: int | None = None,
                 is_agent: bool = False, pending: bool = False) -> int:
    return execute(
        "INSERT INTO messages (room, author, body, reply_to, is_agent, pending, created_at) VALUES (?,?,?,?,?,?,?)",
        (room, author, body, reply_to, int(is_agent), int(pending), now()),
    )


def claim_inbox() -> dict | None:
    """Atomically take the oldest pending inbox event."""
    with conn() as c:
        r = c.execute("SELECT * FROM inbox WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
        if not r:
            return None
        c.execute("UPDATE inbox SET status='processing' WHERE id=?", (r["id"],))
        return dict(r)


def timing(path: str, seconds: float) -> None:
    execute("INSERT INTO timings (path, seconds, created_at) VALUES (?,?,?)", (path, seconds, now()))
