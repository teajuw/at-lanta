# ATLas

Atlanta's communal city agent.

A city agent that gets smarter with every question. A normal chat with Claude is one to one. Here, every answer is built from public web search, so it is saved and shared: the next resident who asks the same thing gets it instantly, and the questions themselves show what the city cares about.

Built at Claude x Tavily Build Day Atlanta on Claude and Tavily. The tool loop borrows from the [Tavily hackathon starter](https://github.com/lakshyaag-tavily/tavily-hackathon-starter).

## What it does

1. **Ask.** Claude first checks the question against every saved question. If one has the same information need, the saved answer is reused and its count goes up. No new search.
2. **Answer and save.** Otherwise Claude answers with Tavily search and extract, and the question, answer and source URLs are saved for everyone.
3. **Trending board.** Each question gets a topic (for example "Water bills and outages") and a track (City Hall, Main Street, Ready). Counts roll up into "What Atlanta is asking about". Nobody picks a track; the topics come from the questions.
4. **Entities.** The people, agencies, businesses and programs in each answer are pulled out and linked. One entity ties together every question that involves it, and has one shared profile built from a Tavily search.
5. **Freshness monitor.** Each saved answer keeps a hash of its source pages (Tavily extract). "Check top answers now" re-reads them, and a changed page flags the answer as stale. The next ask refreshes it from the web.

Questions with private personal details are answered but not saved.

## Run it

You need [uv](https://docs.astral.sh/uv/), a Claude API key and a Tavily API key.

```bash
uv sync
cp .env.example .env      # paste both keys into .env
uv run uvicorn app.main:app --port 8000
```

Open http://127.0.0.1:8000. To fill the board before a demo, with the server running:

```bash
uv run scripts/seed.py
```

## Demo script

1. Ask a new question. Watch the searches, then the saved answer with sources and entities.
2. Ask it again in different words. It comes back at once, marked as reused, and the count goes up.
3. Open the board: topics and counts built from the questions.
4. Click an entity to see its shared profile and every question it links.
5. Click "Simulate a source change (demo)" on an answer, or run the monitor. The answer is flagged stale, and asking again refreshes it.

## Layout

- `app/agent.py`: Claude and Tavily calls (triage, answer loop, entities, source checks)
- `app/main.py`: FastAPI routes
- `app/db.py`: SQLite storage (`communal.db`)
- `app/static/index.html`: the page

Settings in `.env`: `CITY` (default Atlanta), `CLAUDE_MODEL` (default `claude-opus-5-5`), `DB_PATH`.

## Limits

- Matching sends the saved question list to Claude, which is fine for hundreds of questions. Past that it needs embeddings.
- The monitor hashes whole pages, so pages with rotating content can flag as changed when the facts did not.
- No sign-in or rate limiting. Do not put it on the public internet with your keys as is.
