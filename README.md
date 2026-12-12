# @tlanta

One shared AI agent for the whole city, living in public group chat rooms. A normal chat with Claude is one to one. Here, residents talk to each other in shared rooms and mention `@tlanta` when they want an answer. Every answer is built from public web search, so it is saved and reused: the next person who asks the same thing, in any room, gets it at once, and the questions themselves show what the city cares about.

Built at Claude x Tavily Build Day Atlanta on Claude and Tavily. The tool loop borrows from the [Tavily hackathon starter](https://github.com/lakshyaag-tavily/tavily-hackathon-starter).

## How it works

- **Rooms.** Town Hall (local government), Main Street (local business), Ready for Anything (weather, outages, help), NeurIPS Atlanta and General. Everyone sees every message and can reply to anyone. Pick a display name; no account needed today.
- **Inbox.** A message that mentions `@tlanta` writes an event to an inbox table. A worker loop claims events and posts the agent's reply back into the room. This is the always-on agent pattern in its smallest form: inbox in, room message out, saved answers as shared memory.
- **Triage.** Claude turns the mention into a standalone question, using recent chat only to resolve references, and checks it against every saved question by meaning, not wording. "Why is my water bill high" and "water bill went up?" are the same question.
- **Reuse or search.** A match reuses the saved answer and bumps its count ("asked 14 times"). Anything new is answered with Tavily search and extract, with sources, and saved for the city.
- **Under the hood.** The right panel has a tab that shows the always-on parts live: inbox events moving from pending to running to done with each step of the run (triage, cache hit or Tavily searches, save), one watcher per top topic on a timer that re-reads the sources behind its answers and marks changed ones stale, and recent cache hits. Open the page with `?hood` to start on that tab. `WATCH_INTERVAL` in `.env` sets the timer in seconds (default 300).
- **Ask bar.** The bar at the top is the cheap path: Haiku searches saved answers and channel messages by meaning and links to what it finds, with no web search. Only if that is not enough does the question go to @tlanta for the expensive path (Sonnet and Tavily).
- **Daily roundup.** A scheduled prompt posts "Today in Atlanta" to #general from the day's top questions and watcher results. It runs on a timer (`DIGEST_INTERVAL` seconds, default one day) and has a Run now button under the hood.
- **Latency.** Every answer is timed by path. Under the hood shows the web search average against the reused average and how many times faster shared memory is.
- **Evals.** Every semantic-match decision is logged. Sonnet, as judge, makes the same call independently, the Evals tab shows the agreement rate, and an admin can mark each decision right or wrong.
- **Follow-ups.** When the first pass cannot find the answer, @tlanta says so, does not save the non-answer, and queues an inbox event for itself. That event runs one deeper pass (more search rounds, official-site searches, full-page reads) and replies in the same thread with what it found.
- **Board.** Each question gets a topic and a track. The side panel shows what the city is asking @tlanta, across all rooms.

## Run it

You need [uv](https://docs.astral.sh/uv/), a Claude API key and a Tavily API key.

```bash
uv sync
cp .env.example .env      # paste both keys into .env
uv run uvicorn app.main:app --port 8000
```

Open http://127.0.0.1:8000. To fill the rooms before a demo, with the server running:

```bash
uv run scripts/seed.py
```

To start over, stop the server and delete `communal.db`.

## Demo script

1. Open two browser windows with different display names. Chat in Town Hall and reply to each other.
2. Mention `@tlanta` with a question. Watch it search, then answer with sources.
3. In another room, ask the same thing in different words. The saved answer comes back at once, with its count.
4. Point at the board: topics and counts built from the questions in every room.

## Layout

- `app/worker.py`: rooms, the inbox and the worker loop
- `app/agent.py`: Claude and Tavily calls (triage, answer loop)
- `app/main.py`: FastAPI routes
- `app/db.py`: SQLite storage (`communal.db`)
- `app/static/index.html`: the page (polls every 1.5 seconds)

Settings in `.env`: `CITY` (default Atlanta), `CLAUDE_MODEL` for answers (default `claude-sonnet-5-5`), `TRIAGE_MODEL` for triage and matching (default `claude-haiku-5-5`), `DB_PATH`.

## Roadmap

- Google sign-in in place of free-text display names
- Scheduled runs: a daily digest per room, and source monitoring that refreshes stale answers (the source-hash check is already in `agent.check_sources`)
- Entities: shared profiles of the agencies, people and businesses that answers mention (extraction is already in `agent.extract_entities`)
- Embeddings for matching once there are thousands of saved questions
- Moderation and rate limits before any public launch
