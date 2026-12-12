"""Plant the four @tlanta rooms with the fictional neighbors in seed/rooms.json.

    uv run scripts/seed_rooms.py                 # server must be running on http://127.0.0.1:8000
    uv run scripts/seed_rooms.py http://host:8000
    uv run scripts/seed_rooms.py --chat-only     # people only, skip the @tlanta mentions (no API calls)

Messages go in oldest first over the normal HTTP endpoint, so @tlanta mentions are answered
live and the board, counts and saved answers fill in for real. After each mention the script
waits for the room's inbox to drain, so a reworded repeat in another room finds the saved answer.
"""

import json
import re
import sys
import time
import urllib.request
from pathlib import Path

args = [a for a in sys.argv[1:] if not a.startswith("--")]
BASE = (args[0] if args else "http://127.0.0.1:8000").rstrip("/")
CHAT_ONLY = "--chat-only" in sys.argv
SEED = json.loads((Path(__file__).resolve().parent.parent / "seed" / "rooms.json").read_text())
MENTION = re.compile(r"@tlanta", re.I)
WAIT_SECONDS = 300


def call(path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.loads(res.read())


def wait_for_agent(slug):
    deadline = time.time() + WAIT_SECONDS
    while time.time() < deadline:
        if not call(f"/api/rooms/{slug}/messages").get("inbox_pending"):
            return True
        time.sleep(2)
    return False


live = {r["id"] for r in call("/api/rooms")}
for room in SEED["rooms"]:
    if room["slug"] not in live:
        print(f"Skipping {room['slug']}: the server has no room with that id.")

names = {p["id"]: p["display_name"] for p in SEED["personas"]}
queue = [(m["minutes_ago"], i, room["slug"], m) for room in SEED["rooms"] if room["slug"] in live for i, m in enumerate(room["messages"])]
queue.sort(key=lambda q: (-q[0], q[1]))
posted = {}  # seed id -> server message id

for _, _, slug, m in queue:
    mention = bool(MENTION.search(m["text"]))
    if mention and CHAT_ONLY:
        continue
    out = call(
        f"/api/rooms/{slug}/messages",
        {"author": names[m["persona"]], "body": m["text"], "reply_to": posted.get(m["reply_to"])},
    )
    posted[m["id"]] = out["id"]
    print(f"{slug:12} {names[m['persona']]:22} {m['text'][:70]}")
    if mention and not wait_for_agent(slug):
        print(f"             @tlanta did not answer within {WAIT_SECONDS}s, stopping. Check the server log and API keys.")
        sys.exit(1)

print(f"Seeded {len(posted)} messages.")
