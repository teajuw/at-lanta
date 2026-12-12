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
    "neurips-atlanta": {"name": "NeurIPS Atlanta", "about": "The conference in town this week: sessions, getting around, events", "track": None},
    "general": {"name": "General", "about": "Anything else about the city", "track": None},
}


def enqueue(message_id: int, room: str) -> None:
    db.execute("INSERT INTO inbox (message_id, room, created_at) VALUES (?,?,?)", (message_id, room, db.now()))


def step(event: dict, kind: str, text: str) -> None:
    """Record one visible step of an agent run, for the Under the hood panel."""
    db.execute("INSERT INTO inbox_steps (inbox_id, kind, text, created_at) VALUES (?,?,?,?)",
               (event["id"], kind, text[:300], db.now()))


def record_eval(source: str, question: str, matched_id: int, saved: list[dict]) -> None:
    """Log a semantic-match decision, then have the larger model judge it in the background."""
    names = {s["id"]: s["question"] for s in saved}
    eid = db.execute(
        "INSERT INTO match_evals (source, question, matched_id, matched_question, created_at) VALUES (?,?,?,?,?)",
        (source, question, matched_id, names.get(matched_id), db.now()),
    )
    if not saved:
        db.execute("UPDATE match_evals SET judge_id=0, judge_reason='Nothing was saved yet, so no match was possible.' WHERE id=?", (eid,))
        return

    def run():
        try:
            j = agent.judge_match(question, saved)
            db.execute("UPDATE match_evals SET judge_id=?, judge_question=?, judge_reason=? WHERE id=?",
                       (j["match_id"], names.get(j["match_id"]), j["reason"][:400], eid))
        except Exception as exc:
            db.execute("UPDATE match_evals SET judge_reason=? WHERE id=?", (f"Judge failed: {type(exc).__name__}", eid))

    threading.Thread(target=run, daemon=True).start()


def record_scope(cluster_id: int, question: str, answer_text: str) -> None:
    eid = db.execute("INSERT INTO answer_evals (cluster_id, question, created_at) VALUES (?,?,?)",
                     (cluster_id, question, db.now()))

    def run():
        try:
            j = agent.judge_scope(question, answer_text)
            db.execute("UPDATE answer_evals SET in_scope=?, reason=? WHERE id=?", (int(j["in_scope"]), j["reason"][:400], eid))
        except Exception as exc:
            db.execute("UPDATE answer_evals SET reason=? WHERE id=?", (f"Judge failed: {type(exc).__name__}", eid))

    threading.Thread(target=run, daemon=True).start()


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


def handle_followup(event: dict) -> None:
    """A deeper second pass, queued by the agent for itself when the first pass came up empty."""
    info = json.loads(event["followup"])
    room, question, started = event["room"], info["question"], time.time()
    reply_id = db.post_message(room, AGENT_NAME, "Still looking. Running a deeper search…", reply_to=info["reply_id"],
                               is_agent=True, pending=True)
    try:
        step(event, "plan", f"Follow-up: deeper pass on \"{question[:140]}\"")
        result, via = None, "research"
        try:  # first choice: Tavily Research, a multi-step research task with citations
            db.execute("UPDATE messages SET body=? WHERE id=?", ("Still looking. Running Tavily Research…", reply_id))
            step(event, "search", f"Tavily Research: {question[:160]}")
            result = agent.research(question)
            step(event, "read", f"Tavily Research finished in {result['research_seconds']}s with {result['research_sources']} sources")
        except Exception as exc:  # fall back to our own deeper search and extract pass
            step(event, "error", f"Tavily Research failed ({type(exc).__name__}: {str(exc)[:120]}). Falling back to search and extract")
            result, via = None, "search"
        if result is None:
            for ev in agent.answer(question, max_turns=12, deep=True):
                if ev["type"] == "tool":
                    verb = "Searching" if ev["name"] == "tavily_search" else "Reading"
                    db.execute("UPDATE messages SET body=? WHERE id=?", (f"Still looking. {verb}: {ev['detail'][:140]}", reply_id))
                    step(event, "search" if ev["name"] == "tavily_search" else "read", f"{ev['name']}: {ev['detail']}")
                else:
                    result = ev
        meta = {"sources": result["sources"], "seconds": round(time.time() - started, 1), "question": question, "via": via}
        if result["ok"] and result["found"]:
            cid = db.save_answer(None, question, info["topic"], info["track"], result["answer"], result["sources"])
            db.log_ask(cid, question, reused=False, room=room)
            record_scope(cid, question, result["answer"])
            step(event, "saved", "Found it on the deeper pass. Answer saved for the city")
            _finish(reply_id, result["answer"], {**meta, "kind": "followup", "cluster_id": cid, "topic": info["topic"], "ask_count": 1})
        else:
            step(event, "error", "Still not found after the deeper pass. Not saved, so the next ask searches again")
            _finish(reply_id, result["answer"], {**meta, "kind": "notfound"})
    except Exception as exc:
        step(event, "error", f"{type(exc).__name__}: {str(exc)[:200]}")
        _finish(reply_id, f"The deeper search hit a problem. {type(exc).__name__}: {str(exc)[:200]}", {"kind": "error"})
        raise


def handle(event: dict) -> None:
    if event.get("followup"):
        return handle_followup(event)
    msg = db.row("SELECT * FROM messages WHERE id=?", (event["message_id"],))
    room = event["room"]
    started = time.time()
    reply_id = db.post_message(room, AGENT_NAME, "Checking what the city already asked…", reply_to=msg["id"],
                               is_agent=True, pending=True)
    try:
        text = MENTION.sub("", msg["body"]).strip() or msg["body"]
        context = _context(room, msg["id"])
        if msg["reply_to"]:  # a reply continues the thread: include the messages being replied to in full
            chain, cur = [], msg["reply_to"]
            while cur and len(chain) < 4:
                parent = db.row("SELECT id, author, body, reply_to FROM messages WHERE id=?", (cur,))
                if not parent:
                    break
                chain.append(f"{parent['author']}: {parent['body'][:3000]}")
                cur = parent["reply_to"]
            context += "\n\nThread this message replies to (oldest first):\n" + "\n".join(reversed(chain))
        step(event, "triage", "Reading the room and comparing with saved answers")
        t = agent.triage(text, context)

        related = t.get("related", [])
        if not t["is_question"]:
            step(event, "chat", "Not a question. Short reply, nothing saved")
            _finish(reply_id, agent.chat_reply(text, context), {"kind": "chat"})
            return

        question = t["question"].strip() or text
        record_eval(f"#{room}", question, t["match_id"], t.get("saved", []))
        if related:
            step(event, "channel", f"Found {len(related)} related messages in the channels")
        match = db.row("SELECT * FROM clusters WHERE id=?", (t["match_id"],)) if t["match_id"] else None
        if match and not match["stale"]:
            db.execute("UPDATE clusters SET ask_count=ask_count+1 WHERE id=?", (match["id"],))
            db.log_ask(match["id"], question, reused=True, room=room)
            c = db.cluster_detail(match["id"])
            step(event, "reused", f"Cache hit: same as \"{c['question'][:120]}\". Reused, asked {c['ask_count']}×")
            db.timing("reused", time.time() - started)
            _finish(reply_id, c["answer"], {"kind": "reused", "cluster_id": c["id"], "ask_count": c["ask_count"],
                                            "question": c["question"], "topic": c["topic"], "sources": c["sources"],
                                            "related": related, "seconds": round(time.time() - started, 1)})
            return

        step(event, "plan", ("Saved answer was voted down. Searching the web again" if (match["stale_reason"] or "").startswith("Voted down")
                             else "Saved answer is stale. Refreshing from the web") if match
             else f"New question: \"{question[:140]}\". Searching the web")
        feedback = [r["reason"] for r in db.rows(
            "SELECT reason FROM vote_reasons WHERE cluster_id=? AND created_at>=? ORDER BY id DESC LIMIT 5",
            (match["id"], match["updated_at"]))] if match else []
        for f in feedback:
            step(event, "plan", f"Resident feedback passed to the new search: \"{f[:160]}\"")
        result = None
        for ev in agent.answer(match["question"] if match else question, feedback=feedback):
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
        if not result["found"] and not match:
            # do not cache a non-answer: reply honestly, then queue a deeper pass for ourselves
            step(event, "plan", "Not found on the first pass. Queued a follow-up event for a deeper search")
            _finish(reply_id, result["answer"] + "\n\n_I couldn't find this yet. I'm still looking and will reply here._",
                    {"kind": "looking", "sources": result["sources"], "related": related,
                     "seconds": round(time.time() - started, 1)})
            db.execute(
                "INSERT INTO inbox (message_id, room, created_at, followup) VALUES (?,?,?,?)",
                (msg["id"], room, db.now(), json.dumps({"question": question, "reply_id": reply_id,
                                                        "topic": t["topic"], "track": track})),
            )
            return
        cid = db.save_answer(match["id"] if match else None, question, match["topic"] if match else t["topic"],
                             match["track"] if match else track, result["answer"], result["sources"])
        db.log_ask(cid, question, reused=False, room=room)
        c = db.cluster_detail(cid)
        step(event, "saved", f"Answer saved for the city under \"{c['topic']}\" with {len(c['sources'])} sources")
        db.timing("web", time.time() - started)
        record_scope(cid, question, result["answer"])
        _finish(reply_id, c["answer"], {"kind": "refreshed" if match else "new", "cluster_id": cid,
                                        "ask_count": c["ask_count"], "question": c["question"],
                                        "topic": c["topic"], "sources": c["sources"],
                                        "related": related, "seconds": round(time.time() - started, 1)})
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


# ---------- scheduled prompt: the daily roundup ----------

DIGEST_INTERVAL = int(__import__("os").getenv("DIGEST_INTERVAL", "86400"))
_digest = {"next_at": time.time() + DIGEST_INTERVAL, "last_at": None, "last": "Not run yet", "running": False}
SEARCHES: list[dict] = []  # recent Ask bar lookups, newest first, for the Under the hood panel


def digest_state() -> dict:
    return {"next_in": max(0, round(_digest["next_at"] - time.time())), "last_at": _digest["last_at"],
            "last": _digest["last"], "running": _digest["running"], "interval": DIGEST_INTERVAL}


def run_digest() -> dict:
    """Post a "Today in the city" roundup to #general from the last day's questions and watcher results."""
    if _digest["running"]:
        return digest_state()
    _digest["running"] = True
    try:
        since = time.time() - 86400
        top = db.rows(
            "SELECT c.question, c.topic, COUNT(*) n FROM asks a JOIN clusters c ON c.id=a.cluster_id "
            "WHERE a.created_at>? GROUP BY c.id ORDER BY n DESC LIMIT 8", (since,))
        total = db.row("SELECT COUNT(*) n, COALESCE(SUM(reused),0) r FROM asks WHERE created_at>?", (since,))
        stale = db.rows("SELECT question, stale_reason FROM clusters WHERE stale=1 LIMIT 5")
        if not top:
            _digest["last"] = "Nothing to summarize yet"
            return digest_state()
        facts = (
            f"Date: {time.strftime('%A, %B %d')}\nQuestions asked in the last day: {total['n']} "
            f"({total['r']} answered from saved answers without a new search)\n"
            f"Most asked (times, topic, question):\n" + "\n".join(f"- {t['n']}x [{t['topic']}] {t['question']}" for t in top)
            + "\nWatcher results:\n" + ("\n".join(f"- {w['topic']}: {w['last']}" for w in watchers()) or "- none")
            + "\nAnswers flagged stale:\n" + ("\n".join(f"- {s['question']}" for s in stale) or "- none")
        )
        body = agent.digest(facts) or "No roundup today."
        mid = db.post_message("general", AGENT_NAME, f"**Today in {agent.CITY}**\n\n{body}", is_agent=True)
        db.execute("UPDATE messages SET meta=? WHERE id=?", (json.dumps({"kind": "digest"}), mid))
        _digest["last"] = f"Posted to #general, covering {total['n']} questions"
    except Exception as exc:
        _digest["last"] = f"Failed. {type(exc).__name__}: {str(exc)[:120]}"
    finally:
        _digest["running"] = False
        _digest["last_at"] = time.time()
        _digest["next_at"] = time.time() + DIGEST_INTERVAL
    return digest_state()


def timer_loop() -> None:
    while True:
        time.sleep(1)
        try:
            if time.time() >= _digest["next_at"] and not _digest["running"]:
                threading.Thread(target=run_digest, daemon=True).start()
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
