"""Communal city agent: web app. Run with `uv run uvicorn app.main:app --reload`."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv(usecwd=True))

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from . import agent, db, worker  # noqa: E402

app = FastAPI(title="ATLas")
db.init()
STATIC = Path(__file__).parent / "static"
from fastapi.staticfiles import StaticFiles  # noqa: E402

app.mount("/static", StaticFiles(directory=STATIC), name="static")


class Ask(BaseModel):
    question: str
    force: bool = False  # skip reuse and answer fresh


def _explain(exc: Exception) -> str:
    text = str(exc)
    name = type(exc).__name__
    if "AuthenticationError" in name or "InvalidAPIKey" in name or "MissingAPIKey" in name:
        return "An API key is missing or was rejected. Check ANTHROPIC_API_KEY and TAVILY_API_KEY in .env."
    if "credit balance" in text.lower() or "UsageLimit" in name:
        return "The API account is out of credits."
    return f"{name}: {text[:300]}"


def _baseline(cluster_id: int) -> None:
    try:
        agent.check_sources(cluster_id)
    except Exception:
        pass  # the baseline is retried on the next monitor run


def _ask_events(question: str, force: bool):
    yield {"type": "status", "text": "Checking what the community already asked…"}
    t = agent.triage(question)
    match = db.row("SELECT * FROM clusters WHERE id=?", (t["match_id"],)) if t["match_id"] else None

    if match and not match["stale"] and not force:
        db.execute("UPDATE clusters SET ask_count=ask_count+1 WHERE id=?", (match["id"],))
        db.log_ask(match["id"], question, reused=True)
        yield {"type": "done", "reused": True, "cluster": db.cluster_detail(match["id"])}
        return

    if match:
        yield {"type": "status", "text": "A saved answer exists but needs a refresh. Searching again…"}
    else:
        yield {"type": "status", "text": "New question. Searching the web…"}

    result = None
    for event in agent.answer(match["question"] if match else question):
        if event["type"] == "tool":
            yield event
        else:
            result = event

    if not result["ok"]:
        db.log_ask(None, question, reused=False)
        yield {
            "type": "done",
            "reused": False,
            "saved": False,
            "cluster": {"question": question, "answer": result["answer"], "sources": result["sources"],
                        "entities": [], "variants": [], "ask_count": 1, "topic": t["topic"], "stale": 0},
        }
        return

    cluster_id = db.save_answer(
        match["id"] if match else None, question, match["topic"] if match else t["topic"],
        match["track"] if match else t["track"], result["answer"], result["sources"],
    )
    db.log_ask(cluster_id, question, reused=False)
    yield {"type": "answer", "cluster": db.cluster_detail(cluster_id)}

    yield {"type": "status", "text": "Linking the people, agencies and businesses involved…"}
    try:
        db.link_entities(cluster_id, agent.extract_entities(question, result["answer"]))
    except Exception:
        pass  # the answer is already saved; entities are a bonus
    threading.Thread(target=_baseline, args=(cluster_id,), daemon=True).start()
    yield {"type": "done", "reused": False, "saved": True, "refreshed": bool(match), "cluster": db.cluster_detail(cluster_id)}


@app.post("/api/ask")
def ask(body: Ask):
    question = body.question.strip()
    if not question:
        raise HTTPException(400, "Ask a question.")

    def stream():
        try:
            for event in _ask_events(question, body.force):
                yield json.dumps(event, ensure_ascii=False) + "\n"
        except Exception as exc:
            yield json.dumps({"type": "error", "text": _explain(exc)}) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson")


@app.get("/api/board")
def board(room: str | None = None):
    """Trending topics. With a room, counts only the questions asked in that room."""
    if room:
        clusters = db.rows(
            "SELECT c.id, c.question, c.topic, c.track, COUNT(a.id) ask_count, c.stale, c.version, c.updated_at "
            "FROM clusters c JOIN asks a ON a.cluster_id=c.id AND a.room=? GROUP BY c.id "
            "ORDER BY ask_count DESC, c.updated_at DESC", (room,))
    else:
        clusters = db.rows(
            "SELECT id, question, topic, track, ask_count, stale, version, updated_at FROM clusters ORDER BY ask_count DESC, updated_at DESC"
        )
    topics: dict[str, dict] = {}
    for c in clusters:
        t = topics.setdefault(c["topic"], {"topic": c["topic"], "track": c["track"], "asks": 0, "stale": 0, "questions": []})
        t["asks"] += c["ask_count"]
        t["stale"] += c["stale"]
        t["questions"].append(c)
    stats = (db.row("SELECT COUNT(*) asks, COALESCE(SUM(reused),0) reused FROM asks WHERE room=?", (room,)) if room
             else db.row("SELECT COUNT(*) asks, COALESCE(SUM(reused),0) reused FROM asks"))
    return {
        "city": agent.CITY,
        "topics": sorted(topics.values(), key=lambda t: -t["asks"]),
        "stats": {"asks": stats["asks"], "reused": stats["reused"], "answers": len(clusters),
                  "stale": sum(c["stale"] for c in clusters)},
    }


@app.get("/api/clusters/{cluster_id}")
def cluster(cluster_id: int):
    found = db.cluster_detail(cluster_id)
    if not found:
        raise HTTPException(404, "No such answer.")
    return found


@app.get("/api/entities")
def entities():
    return db.rows(
        "SELECT e.id, e.name, e.type, COUNT(ce.cluster_id) answers, COALESCE(SUM(c.ask_count),0) asks "
        "FROM entities e JOIN cluster_entities ce ON ce.entity_id=e.id JOIN clusters c ON c.id=ce.cluster_id "
        "GROUP BY e.id ORDER BY answers DESC, asks DESC LIMIT 40"
    )


@app.get("/api/entities/{entity_id}")
def entity(entity_id: int):
    e = db.row("SELECT * FROM entities WHERE id=?", (entity_id,))
    if not e:
        raise HTTPException(404, "No such entity.")
    if not e["profile"]:
        try:
            p = agent.entity_profile(e["name"])
            db.execute(
                "UPDATE entities SET profile=?, profile_sources=?, profiled_at=? WHERE id=?",
                (p["profile"], json.dumps(p["sources"]), db.now(), entity_id),
            )
            e["profile"], e["profile_sources"] = p["profile"], json.dumps(p["sources"])
        except Exception as exc:
            e["profile"] = f"Profile unavailable. {_explain(exc)}"
    e["sources"] = json.loads(e.pop("profile_sources") or "[]")
    e["questions"] = db.rows(
        "SELECT c.id, c.question, c.topic, c.ask_count, c.stale FROM clusters c "
        "JOIN cluster_entities ce ON ce.cluster_id=c.id WHERE ce.entity_id=? ORDER BY c.ask_count DESC",
        (entity_id,),
    )
    return e


@app.post("/api/monitor/run")
def monitor_run(limit: int = 5):
    """Re-read the sources behind the most asked answers and flag any whose pages changed."""
    top = db.rows("SELECT id, question FROM clusters WHERE stale=0 ORDER BY ask_count DESC LIMIT ?", (limit,))
    results = []
    for c in top:
        try:
            results.append({**agent.check_sources(c["id"]), "question": c["question"]})
        except Exception as exc:
            results.append({"cluster_id": c["id"], "question": c["question"], "error": _explain(exc)})
    return {"checked": len(results), "flagged": sum(1 for r in results if r.get("changed")), "results": results}


@app.post("/api/clusters/{cluster_id}/simulate-change")
def simulate_change(cluster_id: int):
    """Demo helper: pretend a source page changed, so the stale flag and refresh can be shown on demand."""
    db.execute(
        "UPDATE clusters SET stale=1, stale_reason='Simulated source change (demo)' WHERE id=?", (cluster_id,)
    )
    return db.cluster_detail(cluster_id)


# ---------- rooms: the shared group chat ----------


class Post(BaseModel):
    author: str
    body: str
    reply_to: int | None = None


@app.on_event("startup")
def _start_worker():
    worker.start()


@app.get("/api/rooms")
def rooms():
    counts = {r["room"]: r["n"] for r in db.rows("SELECT room, COUNT(*) n FROM messages GROUP BY room")}
    return [{"id": k, **v, "messages": counts.get(k, 0)} for k, v in worker.ROOMS.items()]


@app.get("/api/rooms/{room}/messages")
def room_messages(room: str, limit: int = 150, voter: str = ""):
    if room not in worker.ROOMS:
        raise HTTPException(404, "No such room.")
    found = db.rows("SELECT * FROM messages WHERE room=? ORDER BY id DESC LIMIT ?", (room, limit))[::-1]
    by_id = {m["id"]: m for m in found}
    mine = {v["message_id"]: v["vote"] for v in db.rows("SELECT message_id, vote FROM votes WHERE voter=?", (voter[:64],))} if voter else {}
    for m in found:
        m["my_vote"] = mine.get(m["id"], 0)
        m["meta"] = json.loads(m["meta"]) if m["meta"] else None
        parent = by_id.get(m["reply_to"]) or (db.row("SELECT author, body FROM messages WHERE id=?", (m["reply_to"],)) if m["reply_to"] else None)
        m["parent"] = {"author": parent["author"], "body": parent["body"][:140]} if parent else None
    pending = db.row("SELECT COUNT(*) n FROM inbox WHERE status IN ('pending','processing')")["n"]
    return {"messages": found, "inbox_pending": pending}


# ---------- guards for visitors who are not on this machine (for example through a public tunnel) ----------

ADMIN_POSTS = re.compile(r"^/api/(monitor/run|digest/run|watchers/run|search|ask|clusters/\d+/simulate-change|evals/\d+/rate)$")
ADMIN_GETS = re.compile(r"^/(admin|evals|api/evals|api/hood)$")  # the admin page and the data behind its panels
ASKS_PER_IP, ASKS_WINDOW, ASKS_GLOBAL_PER_HOUR, POSTS_PER_MINUTE = 10, 600, 120, 20
_asks: dict[str, list[float]] = {}
_posts: dict[str, list[float]] = {}


def visitor_ip(request: Request) -> str | None:
    """None for someone on this machine. A tunnel connects from localhost, so its forwarding headers count as outside."""
    fwd = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    host = request.client.host if request.client else ""
    return None if host in ("127.0.0.1", "::1", "localhost") else host


def _allow(log: dict[str, list[float]], key: str, limit: int, window: float) -> bool:
    t = time.time()
    hits = log[key] = [x for x in log.get(key, []) if t - x < window]
    if len(hits) >= limit:
        return False
    hits.append(t)
    return True


@app.middleware("http")
async def outside_guard(request: Request, call_next):
    if request.method != "GET" and ADMIN_POSTS.match(request.url.path) and visitor_ip(request):
        return JSONResponse({"detail": "Only available on the host machine."}, status_code=403)
    if request.method == "GET" and ADMIN_GETS.match(request.url.path) and visitor_ip(request):
        return JSONResponse({"detail": "Only available on the host machine."}, status_code=403)
    return await call_next(request)


@app.post("/api/rooms/{room}/messages")
def post_message(room: str, body: Post, request: Request):
    if room not in worker.ROOMS:
        raise HTTPException(404, "No such room.")
    author = body.author.strip()[:40] or "Neighbor"
    text = body.body.strip()[:4000]
    if not text:
        raise HTTPException(400, "Write a message.")
    if author.lower().lstrip("@") in ("tlanta", "atlanta"):
        raise HTTPException(400, "That name is taken by the agent.")
    ip = visitor_ip(request)
    parent = db.row("SELECT is_agent FROM messages WHERE id=?", (body.reply_to,)) if body.reply_to else None
    asks_agent = bool(worker.MENTION.search(text) or (parent and parent["is_agent"]))
    if ip:
        if not _allow(_posts, ip, POSTS_PER_MINUTE, 60):
            raise HTTPException(429, "Slow down a little. Try again in a minute.")
        if asks_agent and not (_allow(_asks, ip, ASKS_PER_IP, ASKS_WINDOW) and _allow(_asks, "*", ASKS_GLOBAL_PER_HOUR, 3600)):
            raise HTTPException(429, f"@tlanta takes {ASKS_PER_IP} questions per person every {ASKS_WINDOW // 60} minutes. Try again soon.")
    mid = db.post_message(room, author, text, body.reply_to)
    # a mention, or a reply to one of @tlanta's messages that mentions it, goes to the agent's inbox
    if asks_agent:
        worker.enqueue(mid, room)
    return {"id": mid}


@app.post("/api/messages/{message_id}/vote")
def vote(message_id: int, request: Request, up: bool = True, voter: str = ""):
    """One vote per person per answer. Pressing the same thumb again takes it back; the other thumb replaces it."""
    m = db.row("SELECT meta FROM messages WHERE id=? AND is_agent=1", (message_id,))
    if not m:
        raise HTTPException(404, "No such answer.")
    who = voter.strip()[:64] or f"ip-{visitor_ip(request) or 'host'}"
    want = 1 if up else -1
    had = db.row("SELECT vote FROM votes WHERE message_id=? AND voter=?", (message_id, who))
    if had and had["vote"] == want:
        db.execute("DELETE FROM votes WHERE message_id=? AND voter=?", (message_id, who))
        want = 0
    else:
        db.execute("INSERT OR REPLACE INTO votes (message_id, voter, vote, created_at) VALUES (?,?,?,?)", (message_id, who, want, db.now()))
    n = db.row("SELECT COALESCE(SUM(vote=1),0) up, COALESCE(SUM(vote=-1),0) down FROM votes WHERE message_id=?", (message_id,))
    db.execute("UPDATE messages SET up=?, down=? WHERE id=?", (n["up"], n["down"], message_id))
    # more thumbs down than up: stop reusing the saved answer, so the next ask searches the web again
    cid = (json.loads(m["meta"]) if m["meta"] else {}).get("cluster_id")
    if cid and n["down"] > n["up"]:
        db.execute("UPDATE clusters SET stale=1, stale_reason=? WHERE id=? AND stale=0", ("Voted down by residents", cid))
    elif cid:  # the thumbs down were taken back: the saved answer can be reused again
        db.execute("UPDATE clusters SET stale=0, stale_reason=NULL WHERE id=? AND stale_reason=?", (cid, "Voted down by residents"))
    return {"up": n["up"], "down": n["down"], "mine": want}


class Reason(BaseModel):
    reason: str


@app.post("/api/messages/{message_id}/reason")
def vote_reason(message_id: int, body: Reason):
    """Optional free text after a thumbs down: what was wrong with the answer."""
    m = db.row("SELECT meta FROM messages WHERE id=? AND is_agent=1", (message_id,))
    if not m:
        raise HTTPException(404, "No such answer.")
    text = body.reason.strip()[:1000]
    if not text:
        raise HTTPException(400, "Write what was wrong.")
    meta = json.loads(m["meta"]) if m["meta"] else {}
    db.execute(
        "INSERT INTO vote_reasons (message_id, cluster_id, question, reason, created_at) VALUES (?,?,?,?,?)",
        (message_id, meta.get("cluster_id"), meta.get("question"), text, db.now()),
    )
    return {"ok": True}


@app.get("/api/hood")
def hood():
    """Live view of the always-on parts: inbox events with their steps, watchers and cache hits."""
    events = db.rows(
        "SELECT i.id, i.room, i.status, i.error, i.created_at, i.done_at, m.author, m.body, i.followup IS NOT NULL followup "
        "FROM inbox i JOIN messages m ON m.id=i.message_id ORDER BY i.id DESC LIMIT 12"
    )
    for e in events:
        e["body"] = e["body"][:160]
        e["steps"] = db.rows("SELECT kind, text, created_at FROM inbox_steps WHERE inbox_id=? ORDER BY id", (e["id"],))
    hits = db.rows(
        "SELECT a.question asked, a.created_at, c.question, c.ask_count FROM asks a JOIN clusters c ON c.id=a.cluster_id "
        "WHERE a.reused=1 ORDER BY a.id DESC LIMIT 6"
    )
    counts = {r["status"]: r["n"] for r in db.rows("SELECT status, COUNT(*) n FROM inbox GROUP BY status")}
    memory = db.rows(
        "SELECT c.id, c.question, c.topic, c.ask_count, c.stale, "
        "(SELECT COUNT(*) FROM sources s WHERE s.cluster_id=c.id) sources, "
        "(SELECT GROUP_CONCAT(DISTINCT a.room) FROM asks a WHERE a.cluster_id=c.id AND a.room IS NOT NULL) rooms "
        "FROM clusters c ORDER BY c.ask_count DESC, c.updated_at DESC LIMIT 40"
    )
    lat = {r["path"]: {"n": r["n"], "avg": round(r["avg"], 1)}
           for r in db.rows("SELECT path, COUNT(*) n, AVG(seconds) avg FROM timings GROUP BY path")}
    return {"events": events, "watchers": worker.watchers(), "hits": hits, "counts": counts, "memory": memory,
            "latency": lat,
            "digest": worker.digest_state(), "searches": worker.SEARCHES[:5],
            "interval": worker.WATCH_INTERVAL, "model": agent.MODEL, "triage_model": agent.TRIAGE_MODEL}


class Search(BaseModel):
    q: str


@app.post("/api/search")
def search(body: Search):
    """The Ask bar: the cheap path. Haiku looks through saved answers and room messages; no web search."""
    q = body.q.strip()[:500]
    if not q:
        raise HTTPException(400, "Type a question.")
    import time as _t
    t0 = _t.time()
    try:
        found = agent.search_existing(q)
    except Exception as exc:
        raise HTTPException(502, _explain(exc))
    saved = found.pop("saved", [])
    db.timing("askbar", _t.time() - t0)
    worker.record_eval("Ask bar", q, found["answers"][0]["id"] if found["answers"] else 0, saved)
    if found["answers"]:  # an answered question counts as asked
        top = found["answers"][0]
        db.execute("UPDATE clusters SET ask_count=ask_count+1 WHERE id=?", (top["id"],))
        db.log_ask(top["id"], q, reused=True, room="ask-bar")
        top["ask_count"] += 1
    worker.SEARCHES.insert(0, {"q": q, "answers": len(found["answers"]), "messages": len(found["messages"]),
                               "searched": found["searched"], "at": db.now()})
    del worker.SEARCHES[20:]
    return {**found, "q": q, "model": agent.TRIAGE_MODEL, "web_model": agent.MODEL}


@app.post("/api/digest/run")
def digest_run():
    return worker.run_digest()


@app.get("/api/evals")
def evals():
    """Every semantic-match decision, with the judge model's independent verdict and any human rating."""
    items = db.rows("SELECT * FROM match_evals ORDER BY id DESC LIMIT 60")
    judged = [e for e in items if e["judge_id"] is not None]
    rated = [e for e in items if e["human"]]
    scope = db.rows("SELECT * FROM answer_evals ORDER BY id DESC LIMIT 40")
    sj = [s for s in scope if s["in_scope"] is not None]
    downvoted = db.rows("SELECT id, room, meta, up, down FROM messages WHERE is_agent=1 AND down>0 ORDER BY id DESC LIMIT 30")
    for d in downvoted:
        meta = json.loads(d.pop("meta")) if d["meta"] else {}
        d["question"], d["cluster_id"] = meta.get("question"), meta.get("cluster_id")
        d["reasons"] = [r["reason"] for r in db.rows("SELECT reason FROM vote_reasons WHERE message_id=? ORDER BY id", (d["id"],))]
        cl = db.row("SELECT stale, updated_at FROM clusters WHERE id=?", (d["cluster_id"],)) if d["cluster_id"] else None
        d["state"] = "no saved answer" if not cl else "searches again on the next ask" if cl["stale"] else "replaced by a new search"
    return {
        "downvoted": downvoted,
        "reasons": db.rows("SELECT * FROM vote_reasons ORDER BY id DESC LIMIT 40"),
        "scope": scope, "scope_judged": len(sj), "scope_ok": sum(s["in_scope"] for s in sj),
        "items": items,
        "judged": len(judged),
        "agree": sum(1 for e in judged if e["judge_id"] == e["matched_id"]),
        "rated": len(rated),
        "rated_ok": sum(1 for e in rated if e["human"] == "ok"),
        "matcher": agent.TRIAGE_MODEL,
        "judge": agent.MODEL,
    }


@app.post("/api/evals/{eval_id}/rate")
def eval_rate(eval_id: int, ok: bool):
    db.execute("UPDATE match_evals SET human=? WHERE id=?", ("ok" if ok else "wrong", eval_id))
    return {"ok": True}


class Watch(BaseModel):
    topic: str


@app.post("/api/watchers/run")
def watcher_run(body: Watch):
    worker.run_watcher(body.topic)
    return {"watchers": worker.watchers()}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/admin")
@app.get("/evals")
def admin_page():
    """Trending, Under the hood and Evals as one full page. The guard refuses it to anyone who is not on the host machine."""
    return FileResponse(STATIC / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=int(os.getenv("PORT", "8000")))
