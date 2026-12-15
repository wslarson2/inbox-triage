"""Smoke tests from the server (via ala-wai-deploy's app-exec workflow):

  python -m app.cli status
  python -m app.cli llm                       # can the container reach llama.cpp?
  python -m app.cli classify "Your UPS package 1Z999AA10123456784 arrives Friday"
  python -m app.cli search "parking ticket"
  python -m app.cli ask "when is my HECO bill due"
  python -m app.cli items
"""
import json
import sys
import time

from . import ask, db, llm, triage


def main(argv):
    if not argv:
        print(__doc__); return 1
    cmd, rest = argv[0], " ".join(argv[1:])
    db.init()
    c = db.connect()
    if cmd == "status":
        out = db.status(c)
    elif cmd == "llm":
        out = llm.ping()
        if out["ok"]:
            t = time.time()
            out["reply"] = llm.chat("Reply with JSON.", 'Say {"ok": true}', schema={"type": "object"}, max_tokens=20)
            out["seconds"] = round(time.time() - t, 2)
    elif cmd == "classify":
        m = {"id": 0, "source": "gmail", "direction": "in", "ts": time.time(), "sender": "test@example.com",
             "sender_name": "Test", "subject": rest[:60], "body": rest, "bulk": False}
        t = time.time()
        out = triage.classify(m); out["seconds"] = round(time.time() - t, 2)
    elif cmd == "search":
        out = db.search(c, q=rest, limit=10)
    elif cmd == "ask":
        out = ask.ask(c, rest)
    elif cmd == "items":
        out = db.list_items(c, "open")
    else:
        print(__doc__); return 1
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
