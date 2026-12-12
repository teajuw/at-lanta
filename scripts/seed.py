"""Warm up the board before a demo: asks a handful of questions, some reworded, against a running server.

    uv run scripts/seed.py            # server must be running on http://127.0.0.1:8000
"""

import json
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
QUESTIONS = [
    "How do I dispute a high water bill in Atlanta?",
    "My water bill is way too high, how do I contest it?",
    "who do I call about a wrong water bill",
    "What MARTA service changes are happening right now?",
    "Is MARTA changing any bus routes?",
    "How do I get a business license in Atlanta?",
    "what do I need to open a small business in the city of Atlanta",
    "steps to get an Atlanta business license",
    "When is the next Atlanta City Council meeting and what is on the agenda?",
    "Where can I find a warming center in Atlanta when it freezes?",
    "How do I appeal my Fulton County property tax assessment?",
    "What is the latest on BeltLine construction?",
    "How do I dispute my Atlanta water bill?",
]

for q in QUESTIONS:
    req = urllib.request.Request(
        BASE + "/api/ask", data=json.dumps({"question": q}).encode(), headers={"Content-Type": "application/json"}
    )
    last = {}
    with urllib.request.urlopen(req, timeout=300) as res:
        for line in res:
            if line.strip():
                last = json.loads(line)
    if last.get("type") == "error":
        print(f"FAILED  {q}\n        {last['text']}")
        break
    print(f"{'reused' if last.get('reused') else 'new   '}  {q}")
