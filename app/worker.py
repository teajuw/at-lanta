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


def step(event: dict, kind: str, text: str) -> None:
    """Record one visible step of an agent run, for the Under the hood panel."""
    db.execute("INSERT INTO inbox_steps (inbox_id, kind, text, created_at) VALUES (?,?,?,?)",
               (event["id"], kind, text[:300], db.now()))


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
        step(event, "triage", "Reading the room and comparing with saved answers")
        t = agent.triage(text, context)

        if not t["is_question"]:
            step(event, "chat", "Not a question. Short reply, nothing saved")
            _finish(reply_id, agent.chat_reply(text, context), {"kind": "chat"})
            return

        question = t["question"].strip() or text
        match = db.row("SELECT * FROM clusters WHERE id=?", (t["match_id"],)) if t["match_id"] else None
        if match and not match["stale"]:
            db.execute("UPDATE clusters SET ask_count=ask_count+1 WHERE id=?", (match["id"],))
            db.log_ask(match["id"], question, reused=True, room=room)
            c = db.cluster_detail(match["id"])
            step(event, "reused", f"Cache hit: same as \"{c['question'][:120]}\". Reused, asked {c['ask_count']}×")
            _finish(reply_id, c["answer"], {"kind": "reused", "cluster_id": c["id"], "ask_count": c["ask_count"],
                                            "question": c["question"], "topic": c["topic"], "sources": c["sources"]})
            return

        step(event, "plan", "Saved answer is stale. Refreshing from the web" if match
             else f"New question: \"{question[:140]}\". Searching the web")
        result = None
        for ev in agent.answer(match["question"] if match else question):
            if ev["type"] == "tool":
                verb = "Searching" if ev["name"] == "tavily_search" else "Reading"
                db.execute("UPDATE messages SET body=? WHERE id=?", (f"{verb}: {ev['detail'][:140]}", reply_id))
                step(event, "search" if ev["name"] == "tavily_search" else "read", f"{ev['name']}: {ev['detail']}")
            else:
                result = ev
        if not result["ok"]:
            _finish(reply_id, result["answer"], {"kind": "error"})
            return
        track = ROOMS[room]["track"] or t["track"]
        cid = db.save_answer(match["id"] if match else None, question, match["topic"] if match else t["topic"],
                             match["track"] if match else track, result["answer"], result["sources"])
        db.log_ask(cid, question, reused=False, room=room)
        c = db.cluster_detail(cid)
        step(event, "saved", f"Answer saved for the city under \"{c['topic']}\" with {len(c['sources'])} sources")
        _finish(reply_id, c["answer"], {"kind": "refreshed" if match else "new", "cluster_id": cid,
                                        "ask_count": c["ask_count"], "question": c["question"],
                                        "topic": c["topic"], "sources": c["sources"]})
    except Exception as exc:
        step(event, "error", f"{type(exc).__name__}: {str(exc)[:200]}")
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


# ---------- timers: one watcher per top topic re-checks the sources behind its answers ----------

WATCH_INTERVAL = int(__import__("os").getenv("WATCH_INTERVAL", "300"))
WATCH_TOPICS = 4
_watch: dict[str, dict] = {}
_watch_lock = threading.Lock()


def watchers() -> list[dict]:
    """The current watcher list: one per top topic, created on first sight with a staggered timer."""
    top = db.rows("SELECT topic, SUM(ask_count) asks FROM clusters GROUP BY topic ORDER BY asks DESC LIMIT ?", (WATCH_TOPICS,))
    out = []
    with _watch_lock:
        for i, t in enumerate(top):
            w = _watch.setdefault(t["topic"], {"next_at": time.time() + WATCH_INTERVAL * (i + 1) / (len(top) + 1),
                                               "last_at": None, "last": "Not checked yet", "running": False})
            out.append({"topic": t["topic"], "asks": t["asks"], "next_in": max(0, round(w["next_at"] - time.time())),
                        "last_at": w["last_at"], "last": w["last"], "running": w["running"]})
    return out


def run_watcher(topic: str) -> dict:
    """Re-read the sources behind the topic's most asked answers. A changed page marks the answer stale."""
    with _watch_lock:
        w = _watch.setdefault(topic, {"next_at": 0, "last_at": None, "last": "", "running": False})
        if w["running"]:
            return w
        w["running"] = True
    try:
        clusters = db.rows("SELECT id FROM clusters WHERE topic=? AND stale=0 ORDER BY ask_count DESC LIMIT 2", (topic,))
        pages, changed, first = 0, [], False
        for c in clusters:
            first = first or not db.row("SELECT 1 x FROM sources WHERE cluster_id=? AND content_hash IS NOT NULL", (c["id"],))
            r = agent.check_sources(c["id"])
            pages += r["checked"]
            changed += r["changed"]
        if changed:
            w["last"] = f"Source changed ({changed[0][:60]}). Answer marked stale and refreshes on the next ask"
        elif not clusters:
            w["last"] = "Answers already marked stale, waiting for the next ask to refresh"
        elif first:
            w["last"] = f"Baseline saved for {pages} source pages"
        else:
            w["last"] = f"Re-read {pages} source pages, no changes"
    except Exception as exc:
        w["last"] = f"Check failed. {type(exc).__name__}: {str(exc)[:120]}"
    finally:
        w["running"] = False
        w["last_at"] = time.time()
        w["next_at"] = time.time() + WATCH_INTERVAL
    return w


def timer_loop() -> None:
    while True:
        time.sleep(1)
        try:
            for w in watchers():
                if w["next_in"] == 0 and not w["running"]:
                    threading.Thread(target=run_watcher, args=(w["topic"],), daemon=True).start()
        except Exception:
            pass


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
    threading.Thread(target=timer_loop, daemon=True).start()
