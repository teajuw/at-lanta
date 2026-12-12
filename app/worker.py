"""The always-on part: an inbox of @tlanta mentions, drained by a worker loop.

A mention writes an event to the inbox table. The worker claims it, triages it against saved
answers (the agent's shared memory), reuses or searches, and posts the reply back to the room.
"""

from __future__ import annotations

import json
import re
import threading
import time

from . import agent, db

MENTION = re.compile(r"@tlanta\b", re.I)
AGENT_NAME = "@tlanta"
ROOMS = {
    "town-hall": {"name": "Town Hall", "about": "Local government: permits, meetings, rules, who to call", "track": "City Hall"},
    "main-street": {"name": "Main Street", "about": "Starting and running a local business", "track": "Main Street"},
    "ready": {"name": "Ready for Anything", "about": "Weather, outages, closures, where to get help", "track": "Ready"},
    "general": {"name": "General", "about": "Anything else about the city", "track": None},
}


def enqueue(message_id: int, room: str) -> None:
    db.execute("INSERT INTO inbox (message_id, room, created_at) VALUES (?,?,?)", (message_id, room, db.now()))


def _context(room: str, before_id: int, limit: int = 12) -> str:
    recent = db.rows(
        "SELECT author, body FROM messages WHERE room=? AND id<? AND pending=0 ORDER BY id DESC LIMIT ?",
        (room, before_id, limit),
    )
    return "\n".join(f"{m['author']}: {m['body'][:400]}" for m in reversed(recent))


def _finish(reply_id: int, body: str, meta: dict) -> None:
    db.execute(
        "UPDATE messages SET body=?, pending=0, meta=?, created_at=? WHERE id=?",
        (body, json.dumps(meta, ensure_ascii=False), db.now(), reply_id),
    )


def handle(event: dict) -> None:
    msg = db.row("SELECT * FROM messages WHERE id=?", (event["message_id"],))
    room = event["room"]
    reply_id = db.post_message(room, AGENT_NAME, "Checking what the city already asked…", reply_to=msg["id"],
                               is_agent=True, pending=True)
    try:
        text = MENTION.sub("", msg["body"]).strip() or msg["body"]
        context = _context(room, msg["id"])
        t = agent.triage(text, context)

        if not t["is_question"]:
            _finish(reply_id, agent.chat_reply(text, context), {"kind": "chat"})
            return

        question = t["question"].strip() or text
        match = db.row("SELECT * FROM clusters WHERE id=?", (t["match_id"],)) if t["match_id"] else None
        if match and not match["stale"]:
            db.execute("UPDATE clusters SET ask_count=ask_count+1 WHERE id=?", (match["id"],))
            db.log_ask(match["id"], question, reused=True)
            c = db.cluster_detail(match["id"])
            _finish(reply_id, c["answer"], {"kind": "reused", "cluster_id": c["id"], "ask_count": c["ask_count"],
                                            "question": c["question"], "topic": c["topic"], "sources": c["sources"]})
            return

        result = None
        for ev in agent.answer(match["question"] if match else question):
            if ev["type"] == "tool":
                verb = "Searching" if ev["name"] == "tavily_search" else "Reading"
                db.execute("UPDATE messages SET body=? WHERE id=?", (f"{verb}: {ev['detail'][:140]}", reply_id))
            else:
                result = ev
        if not result["ok"]:
            _finish(reply_id, result["answer"], {"kind": "error"})
            return
        track = ROOMS[room]["track"] or t["track"]
        cid = db.save_answer(match["id"] if match else None, question, match["topic"] if match else t["topic"],
                             match["track"] if match else track, result["answer"], result["sources"])
        db.log_ask(cid, question, reused=False)
        c = db.cluster_detail(cid)
        _finish(reply_id, c["answer"], {"kind": "refreshed" if match else "new", "cluster_id": cid,
                                        "ask_count": c["ask_count"], "question": c["question"],
                                        "topic": c["topic"], "sources": c["sources"]})
    except Exception as exc:
        _finish(reply_id, f"I hit a problem and could not answer. {type(exc).__name__}: {str(exc)[:200]}", {"kind": "error"})
        raise


def loop() -> None:
    while True:
        event = None
        try:
            event = db.claim_inbox()
            if not event:
                time.sleep(0.5)
                continue
            handle(event)
            db.execute("UPDATE inbox SET status='done', done_at=? WHERE id=?", (db.now(), event["id"]))
        except Exception as exc:
            if event:
                db.execute("UPDATE inbox SET status='failed', error=?, done_at=? WHERE id=?",
                           (str(exc)[:500], db.now(), event["id"]))
            else:
                time.sleep(1)


_started = False


def start(workers: int = 2) -> None:
    global _started
    if _started:
        return
    _started = True
    # events left mid-flight by a restart go back in the queue; their half-written replies are removed
    db.execute("DELETE FROM messages WHERE pending=1")
    db.execute("UPDATE inbox SET status='pending' WHERE status='processing'")
    for _ in range(workers):
        threading.Thread(target=loop, daemon=True).start()
