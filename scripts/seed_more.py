"""Add a second batch of example conversations to a database that seed_rooms.py already filled.

    uv run scripts/seed_more.py                  # server must be running on http://127.0.0.1:8000
    uv run scripts/seed_more.py http://host:8000

Posts over the normal HTTP endpoint as the same fictional neighbors: new @tlanta questions in every
room, reworded repeats of saved questions in other rooms, and a few neighbor replies. Mentions go one
at a time and the script waits for the inbox to drain, so repeats find the saved answer. A message
whose text is already in its room is skipped, so the script is safe to run twice.
"""

import json
import sys
import time
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
WAIT_SECONDS = 300

# (room, author, text, key to reply to or None, own key or None)
BATCH = [
    ("town-hall", "WestEndWanda", "Our bins got skipped the week of Christmas last year. @tlanta does City of Atlanta trash and recycling pickup change around Christmas and New Year's?", None, "trash"),
    ("town-hall", "GrantParkGlen", "Same thing happened on our street. Setting a reminder this time.", "trash", None),
    ("general", "EastPointTasha", "There's a crater on my street that ate a tire last night. @tlanta how do I get the city to fix a pothole?", None, None),
    ("main-street", "DecaturDoughDana", "@tlanta when is the deadline to renew a City of Atlanta business license for 2027, and what does it cost?", None, "license"),
    ("main-street", "BuHiLupe", "Renew early. The line at City Hall in the last week of the year is no joke.", "license", None),
    ("ready", "ReynoldstownJune", "Lights flickered twice tonight. @tlanta how do I report a power outage to Georgia Power and check the outage map?", None, "power"),
    ("ready", "EastPointTasha", "The outage map on my phone saved us in the last storm. Turn on the text alerts too.", "power", None),
    ("neurips-atlanta", "WorkshopWren", "@tlanta can I tap a credit card or my phone to pay the MARTA fare, and what does one ride cost?", None, "tap"),
    ("neurips-atlanta", "EastPointTasha", "Tap works at every gate now. Use the same card on the way back so the transfer counts.", "tap", None),
    ("general", "PriyaOnPonce", "A neighbor asked me this and I didn't know. @tlanta where can someone go to get warm overnight when it drops below freezing?", None, None),
    ("town-hall", "PriyaOnPonce", "@tlanta how do I find out who my Atlanta City Council member is and how to contact their office?", None, "council"),
    ("town-hall", "WestEndWanda", "Our council office answered my email within a day. Worth trying.", "council", None),
    ("main-street", "KirkwoodKofi", "@tlanta do I need a permit to put a sidewalk sign or cafe tables outside my shop in Atlanta?", None, None),
    ("ready", "CascadeEarl", "@tlanta how do I sign up for emergency alerts from the City of Atlanta or Fulton County?", None, None),
    ("neurips-atlanta", "GTGradGabe", "@tlanta how late does MARTA rail run on Sunday night from the convention center back to the airport?", None, None),
    ("town-hall", "GrantParkGlen", "@tlanta what am I supposed to do during a boil water notice, and how do I know if my house is in it?", None, None),
    ("general", "GrantParkGlen", "Taking the grandkids this week. @tlanta what are the hours for the holiday lights at the Atlanta Botanical Garden, and do I need tickets ahead of time?", None, "lights"),
    ("general", "PriyaOnPonce", "Go on a weeknight if you can. Weekends sell out.", "lights", None),
    ("town-hall", "CascadeEarl", "@tlanta how do I sign up to speak during public comment at an Atlanta City Council meeting?", None, None),
    ("main-street", "MechanicsvilleMarcus", "@tlanta how do I register a business trade name (a DBA) in Fulton County?", None, None),
    ("ready", "WestEndWanda", "@tlanta who do I call about a tree that fell across the street in Atlanta?", None, "tree"),
    ("ready", "CascadeEarl", "If a power line came down with it, stay well back and call it in. Don't try to move anything.", "tree", None),
    ("neurips-atlanta", "GTGradGabe", "Saw one of the new trains parked at the yard. @tlanta when do those new MARTA railcars go into service, and on which lines?", None, None),
    ("neurips-atlanta", "PosterTubePavel", "My poster got crushed in the overhead bin. @tlanta where can I print a research poster near Georgia Tech or downtown Atlanta on a weekend?", None, None),
    ("general", "ReynoldstownJune", "@tlanta any cheap, quick lunch spots you can walk to from the World Congress Center?", None, None),
    ("general", "BuHiLupe", "@tlanta are there any road closures on Peachtree Street or downtown Atlanta this weekend?", None, None),
    ("general", "KirkwoodKofi", "@tlanta are e-scooters and e-bikes allowed on the Atlanta BeltLine Eastside Trail, and is there a speed limit?", None, None),
]


def call(path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.loads(res.read())


def wait_for_agent(room):
    deadline = time.time() + WAIT_SECONDS
    time.sleep(1)
    while time.time() < deadline:
        if not call(f"/api/rooms/{room}/messages").get("inbox_pending"):
            return True
        time.sleep(2)
    return False


posted, tally = {}, {}
for room, author, text, reply_key, key in BATCH:
    existing = call(f"/api/rooms/{room}/messages?limit=400")["messages"]
    found = next((m for m in existing if m["body"] == text), None)
    if found:
        if key:
            posted[key] = found["id"]
        print(f"skip  #{room} {author}: already there")
        continue
    mid = call(f"/api/rooms/{room}/messages", {"author": author, "body": text, "reply_to": posted.get(reply_key)})["id"]
    if key:
        posted[key] = mid
    if "@tlanta" not in text:
        print(f"chat  #{room} {author}")
        continue
    started = time.time()
    done = wait_for_agent(room)
    replies = [m for m in call(f"/api/rooms/{room}/messages?limit=400")["messages"] if m["is_agent"] and m["id"] > mid]
    kinds = [(m.get("meta") or {}).get("kind", "?") for m in replies] or ["timeout" if not done else "?"]
    for k in kinds:
        tally[k] = tally.get(k, 0) + 1
    print(f"{'+'.join(kinds):<16} {time.time() - started:5.1f}s  #{room} {author}: {text[:70]}")

print("\nTotals:", json.dumps(tally))
