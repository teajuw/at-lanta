"""Warm up the rooms before a demo: posts a short conversation in each room, with @tlanta mentions.

    uv run scripts/seed.py            # server must be running on http://127.0.0.1:8000
"""

import json
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
# (room, author, message). Reworded repeats show reuse and push counts up.
SCRIPT = [
    ("town-hall", "Dana", "Did anyone else's water bill double this month?"),
    ("town-hall", "Marcus", "Mine too. @tlanta how do I dispute a high water bill?"),
    ("town-hall", "Priya", "@tlanta when is the next Atlanta City Council meeting and where can I see the agenda?"),
    ("town-hall", "Luis", "@tlanta my water bill is way too high, how do I contest it"),
    ("main-street", "Keisha", "Thinking about opening a coffee cart near the BeltLine."),
    ("main-street", "Keisha", "@tlanta what do I need to get a business license in Atlanta?"),
    ("main-street", "Sam", "@tlanta are there city grants for small businesses right now?"),
    ("main-street", "Joy", "@tlanta steps to get an Atlanta business license?"),
    ("ready", "Andre", "It's supposed to freeze this week."),
    ("ready", "Andre", "@tlanta where are the warming centers when it freezes?"),
    ("ready", "Mei", "@tlanta how do I report a power outage and check when it will be fixed?"),
    ("general", "Tasha", "@tlanta what MARTA service changes are happening right now?"),
    ("general", "Ben", "@tlanta who do I call about a wrong water bill"),
    ("general", "Rosa", "@tlanta is MARTA changing any bus routes?"),
]


def call(path, payload=None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.load(res)


for room, author, body in SCRIPT:
    call(f"/api/rooms/{room}/messages", {"author": author, "body": body})
    print(f"#{room:12} {author}: {body}")
    # wait for the agent to answer before the next message, so reworded repeats find the saved answer
    for _ in range(300):
        if call(f"/api/rooms/{room}/messages")["inbox_pending"] == 0:
            break
        time.sleep(1)
print("Done.")
