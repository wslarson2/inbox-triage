import datetime as dt
import re
import importlib
import os
import time

import pytest

os.environ["WORKERS"] = "0"
os.environ["ALA_WAI_PREFIX"] = "/comms"

RAW = b"""From: "UPS" <mcinfo@ups.com>
To: scott@example.com
Subject: Your package is on the way
Date: Thu, 05 Nov 2026 08:00:00 -1000
Message-ID: <abc@ups.com>
List-Unsubscribe: <mailto:x@ups.com>
Content-Type: multipart/alternative; boundary="b"

--b
Content-Type: text/plain

Hi
--b
Content-Type: text/html

<html><head><style>p{}</style></head><body><p>Scheduled delivery: Friday 11/06</p><p>Tracking 1Z999AA10123456784</p></body></html>
--b--
"""

SMSBACKUP = b"""From: Mom <+18085551234@unknown.email>
To: scott@gmail.com
Subject: SMS with Mom
Date: Thu, 05 Nov 2026 09:00:00 -1000
X-smssync-address: 8085551234
X-smssync-type: 1
X-smssync-date: 1793905200000
X-smssync-id: 77
Content-Type: text/plain

Can you call me tonight?
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    from app import db
    importlib.reload(db)
    db.DB_PATH = str(tmp_path / "t.db")
    db.init()
    from app import ask, gmail, ics, main, notify, sms, triage
    for mod in (sms, gmail, triage, notify, ics, ask, main):
        importlib.reload(mod)
    return db


def test_gmail_parse(env):
    from app import gmail
    meta = gmail.parse_fetch_header(
        b'5 (X-GM-THRID 111 X-GM-MSGID 222 X-GM-LABELS (\\Inbox "\\\\Important" "My Label") UID 42 BODY[] {100}')
    assert meta == {"thread": "111", "ext_id": "222", "uid": 42, "labels": ["\\Inbox", "\\Important", "My Label"]}
    m = gmail.to_message("scott@example.com", RAW, meta)
    assert m["source"] == "gmail" and m["sender"] == "mcinfo@ups.com" and m["bulk"]
    assert "1Z999AA10123456784" in m["body"] and "p{}" not in m["body"]   # html preferred over stub, styles dropped
    assert m["direction"] == "in"


def test_smsbackup_in_gmail(env):
    from app import gmail
    m = gmail.to_message("scott@gmail.com", SMSBACKUP, {"ext_id": "9", "labels": ["SMS"]})
    assert m["source"] == "sms" and m["thread"] == "+18085551234" and m["sender_name"] == "Mom"
    assert m["body"].startswith("Can you call me")


def test_sms_normalise(env):
    from app import sms
    gw = sms.normalise({"event": "sms:received", "payload": {"messageId": "x1", "message": "Hi",
                         "phoneNumber": "+18085550000", "receivedAt": "2026-11-05T10:00:00.000-10:00"}})
    assert gw["thread"] == "+18085550000" and gw["direction"] == "in" and gw["ext_id"] == "x1"
    out = sms.normalise({"to": "808-555-0000", "body": "on my way", "direction": "out", "ts": 1793905200000})
    assert out["thread"] == "+18085550000" and out["sender"] == "phone" and out["ts"] == 1793905200
    assert sms.normalise({"event": "sms:sent", "payload": {}}) is None


def test_search_and_fts(env):
    db = env
    c = db.connect()
    db.insert_message(c, {"source": "gmail", "account": "a", "ext_id": "1", "ts": time.time(), "sender": "bill@heco.com",
                          "subject": "Your HECO bill is ready", "body": "Amount due $142.10 by Nov 20"})
    assert db.insert_message(c, {"source": "gmail", "account": "a", "ext_id": "1", "ts": 0}) is None   # dedupe
    c.commit()
    assert db.search(c, q="heco bill")[0]["subject"].startswith("Your HECO")
    assert db.search(c, q='"amount due" OR nothing')
    assert db.search(c, q="(weird ** input") == []
    assert db.fts_query('foo "bar baz" OR') == '"foo"* "bar baz"'


def _msg(c, db, **kw):
    m = {"source": "gmail", "account": "a", "ext_id": str(time.time_ns()), "ts": time.time(), "direction": "in",
         "sender": "mcinfo@ups.com", "subject": "Package", "body": "", "bulk": False} | kw
    mid = db.insert_message(c, m); c.commit()
    return dict(c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone())


def test_triage_packages(env, monkeypatch):
    db = env
    from app import llm, triage
    c = db.connect()
    replies = iter([
        {"category": "package", "importance": 1, "summary": "UPS arriving Friday",
         "items": [{"kind": "package", "title": "Boat parts", "due": "2099-11-06", "tracking": "1Z000FAKE"}]},
        {"category": "package", "importance": 1, "summary": "Delivered",
         "items": [{"kind": "package", "title": "Boat parts", "due": "", "delivered": True}]},
    ])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: next(replies))
    m1 = _msg(c, db, body="Arriving Friday. Tracking 1Z999AA10123456784")
    res = triage.classify(m1)
    assert res["items"][0]["tracking"] == "1Z999AA10123456784"    # hallucinated number replaced by the real one
    assert len(triage.save(c, m1, res)) == 1
    m2 = _msg(c, db, body="Your package was delivered. 1Z999AA10123456784")
    triage.save(c, m2, triage.classify(m2))
    items = db.list_items(c, None)
    assert len(items) == 1 and items[0]["status"] == "delivered" and items[0]["due"] == "2099-11-06"


def test_promo_skips_llm(env, monkeypatch):
    db = env
    from app import llm, triage
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("should not call the model"))
    c = db.connect()
    m = _msg(c, db, bulk=True, subject="50% off everything", body="Big sale this weekend only")
    assert triage.classify(m)["category"] == "promo"


def test_bill_and_ics(env, monkeypatch):
    db = env
    from app import ics, llm, triage
    c = db.connect()
    import datetime as dt
    import zoneinfo
    monkeypatch.setattr(triage, "TZ", zoneinfo.ZoneInfo("Pacific/Honolulu"))   # same answer on any machine
    # Dates relative to today: the app drops items already past due, so fixed dates go stale.
    bill_day = dt.date.today() + dt.timedelta(days=20)
    appt_day = dt.date.today() + dt.timedelta(days=30)
    monkeypatch.setattr(llm, "chat", lambda *a, **k: {
        "category": "bill", "importance": 3, "summary": "HECO $142.10 due soon",
        "items": [{"kind": "bill", "title": "HECO electric", "due": bill_day.isoformat(), "amount": "$142.10"},
                  {"kind": "appointment", "title": "Haul-out", "due": f"{appt_day.isoformat()}T09:30"},
                  {"kind": "deadline", "title": "Bad date", "due": "sometime"}]})
    m = _msg(c, db, sender="bill@heco.com", body="Amount due $142.10 by Nov 20")
    triage.save(c, m, triage.classify(m))
    triage.save(c, m, triage.classify(m))            # same items again → no duplicates
    from app import verify
    monkeypatch.setattr(verify, "URL", "")            # verification off → pending items open directly
    while verify.run_once(c):
        pass
    rows = db.list_items(c)
    assert [r["kind"] for r in rows] == ["bill", "appointment", "deadline"]
    feed = ics.feed(rows)
    assert f"DTSTART;VALUE=DATE:{bill_day:%Y%m%d}" in feed and f"DTSTART:{appt_day:%Y%m%d}T193000Z" in feed
    assert feed.count("BEGIN:VEVENT") == 2           # undated item left out


def test_api(env):
    from fastapi.testclient import TestClient
    from app import db, main
    with TestClient(main.app) as cl:
        assert cl.get("/healthz").json()["ok"]
        assert "comms" in cl.get("/").text
        assert cl.get("/openapi.json").json()["servers"][0]["url"] == "/comms"
        tok = cl.get("/api/settings").json()["ingest_token"]
        assert cl.post("/api/ingest/sms?token=nope", json={}).status_code == 401
        r = cl.post(f"/api/ingest/sms?token={tok}", json=[{"from": "8085551111", "body": "dinner at 7?", "name": "Mark"},
                                                          {"event": "sms:received", "payload": {"message": "hi", "phoneNumber": "+18085552222"}}])
        assert r.json() == {"added": 2, "skipped": 0}
        hits = cl.get("/api/search?q=dinner&source=sms").json()
        assert hits[0]["sender_name"] == "Mark"
        assert cl.get(f"/api/thread/{hits[0]['id']}").json()[0]["body"] == "dinner at 7?"
        assert cl.post("/api/accounts", json={"address": "x", "password": "y"}).status_code == 400
        assert cl.get("/calendar.ics").status_code == 401
        ftok = cl.get("/api/settings").json()["feed_token"]
        assert cl.get(f"/calendar.ics?token={ftok}").text.startswith("BEGIN:VCALENDAR")
        assert "accounts" in cl.get("/api/status").json()


class FakeIMAP:
    def __init__(self, msgs):
        self.msgs = msgs   # uid -> raw

    def list(self):
        return "OK", [b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"', b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"']

    def select(self, name, readonly=False):
        assert name == '"[Gmail]/All Mail"' and readonly
        return "OK", [str(len(self.msgs)).encode()]

    def response(self, code):
        return code, [b"777"]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            args = [a for a in args if a is not None]
            if args[0] == "UID":
                lo = int(args[1].split(":")[0])
                hits = [u for u in self.msgs if u >= lo] or [max(self.msgs)]   # n:* always returns the last
            else:
                hits = list(self.msgs)
            return "OK", [" ".join(map(str, hits)).encode()]
        if cmd == "FETCH":
            out = []
            for u in map(int, args[0].split(",")):
                out += [(f"{u} (X-GM-THRID {u} X-GM-MSGID {1000 + u} X-GM-LABELS (\\Inbox) UID {u} BODY[] {{1}}".encode(), self.msgs[u]), b")"]
            return "OK", out

    def logout(self):
        pass


def test_imap_sync(env, monkeypatch):
    db = env
    from app import gmail
    fake = FakeIMAP({1: RAW, 2: SMSBACKUP})
    monkeypatch.setattr(gmail, "login", lambda a, p: fake)
    c = db.connect()
    c.execute("INSERT INTO accounts (address, secret, created) VALUES ('scott@gmail.com', 'x', 0)"); c.commit()
    assert gmail.sync_all(c) == {"scott@gmail.com": 2}
    assert gmail.sync_all(c) == {"scott@gmail.com": 0}           # nothing new; n:* quirk handled
    fake.msgs[3] = RAW.replace(b"abc@ups.com", b"def@ups.com")
    assert gmail.sync_all(c) == {"scott@gmail.com": 1}
    acct = c.execute("SELECT * FROM accounts").fetchone()
    assert acct["last_uid"] == 3 and acct["backfill_done"] == 1 and acct["uidvalidity"] == 777
    assert db.status(c)["sms"] == 1








def test_ntfy_local(env, monkeypatch):
    db = env
    from app import notify
    monkeypatch.setattr(notify, "NTFY_INTERNAL", "http://app-ntfy:80")
    c = db.connect()
    assert notify.target(c) is None
    db.set_setting(c, "ntfy_url", "https://ntfy.sh/x")
    assert notify.target(c) == "https://ntfy.sh/x"
    db.set_setting(c, "ntfy_topic", "comms-abc")
    assert notify.target(c) == "http://app-ntfy:80/comms-abc"      # server's own ntfy wins
    calls = []
    import httpx
    class R:
        def raise_for_status(self): pass
    monkeypatch.setattr(httpx, "post", lambda url, **k: calls.append((url, k["headers"])) or R())
    assert notify.send(c, "Hi", "there")
    assert calls[0][0] == "http://app-ntfy:80/comms-abc" and calls[0][1]["Title"] == b"Hi"


def test_item_rules(env):
    import datetime as dt
    db = env
    from app import triage
    # Mail arrives today, bill due in 20 days (keep_item also drops anything already past due).
    sent = dt.datetime.now(triage.TZ)
    now = sent.timestamp()
    due = (sent.date() + dt.timedelta(days=20)).isoformat()
    before = (sent.date() - dt.timedelta(days=45)).isoformat()
    m = {"ts": now, "subject": "Your statement", "body": "Minimum payment due soon", "bulk": True, "sender": "x@chase.com", "source": "gmail"}
    k = lambda kind, due, **kw: triage.keep_item(dict(m, **kw.pop("m", {})), {"kind": kind, **kw}, due)
    assert k("bill", due, amount="$123.45")
    assert not k("bill", before, amount="$123.45")                        # due before the mail arrived
    assert not k("bill", due, amount="40,679 miles")                       # not money
    assert not k("bill", due, amount="$0.00")
    assert not k("bill", None, amount="$50.88")                            # no due date
    assert not k("bill", due, amount="$6.50", m={"body": "You paid $6.50. Thank you for your payment"})
    assert not k("task", None)                                             # bulk sender
    assert k("task", None, m={"bulk": False, "sender": "+18085551234", "source": "sms"})
    assert not k("appointment", None)
    c = db.connect()
    mid = db.insert_message(c, {"source": "gmail", "ext_id": "old", "ts": now - 30 * 86400, "body": "x"})
    for kind, due in (("bill", "2026-10-01"), ("package", None), ("task", None), ("bill", "2099-01-01")):  # 30 days old
        c.execute("INSERT INTO items (message_id, kind, title, due, created) VALUES (?,?,?,?,0)", (mid, kind, kind, due))
    c.commit()
    assert triage.expire(c) == 3
    assert [r["due"] for r in db.list_items(c)] == ["2099-01-01"]






def test_no_notifications_for_history(env, monkeypatch):
    db = env
    from app import llm, notify, triage
    sent = []
    monkeypatch.setattr(notify, "message", lambda *a: sent.append(a[1]["id"]))
    monkeypatch.setattr(llm, "chat", lambda *a, **k: {"category": "personal", "importance": 3, "summary": "call me", "needs_reply": False, "items": []})
    c = db.connect()
    now = time.time()
    db.insert_message(c, {"source": "gmail", "ext_id": "live", "ts": now - 60, "body": "call me?", "sender": "jo@x.com"})
    db.insert_message(c, {"source": "gmail", "ext_id": "old", "ts": now - 5 * 3600, "body": "call me?", "sender": "jo@x.com"})  # imported late
    c.commit()
    triage.run_once(c, 10)
    live_id = c.execute("SELECT id FROM messages WHERE ext_id='live'").fetchone()[0]
    assert sent == [live_id]


def test_notify_burst_limit(env, monkeypatch):
    db = env
    from app import notify
    import httpx
    posts = []
    class R:
        def raise_for_status(self): pass
    monkeypatch.setattr(httpx, "post", lambda url, **k: posts.append(k["headers"]["Title"]) or R())
    monkeypatch.setattr(notify, "_recent", [])
    monkeypatch.setattr(notify, "_suppressed", 0)
    c = db.connect(); db.set_setting(c, "ntfy_url", "https://ntfy.example/x")
    for i in range(10):
        notify.send(c, f"n{i}", "x")
    assert len(posts) == notify.BURST


def _sms(c, db, ext, ts, body, direction="in", thread="+18085551234", name="Mark", triaged=False):
    mid = db.insert_message(c, {"source": "sms", "ext_id": ext, "ts": ts, "body": body, "direction": direction,
                                "thread": thread, "sender": thread if direction == "in" else "phone",
                                "sender_name": name if direction == "in" else None})
    if triaged:
        c.execute("UPDATE messages SET triaged_at=1 WHERE id=?", (mid,))
    c.commit()
    return mid


def test_convo_waiting_and_answer(env, monkeypatch):
    db = env
    from app import convo, llm, waiting
    importlib.reload(convo)
    c = db.connect()
    now = time.time()
    _sms(c, db, "a", now - 7200, "how was the sail?", direction="out", triaged=True)
    q = _sms(c, db, "b", now - 3600, "Can you move the boat Saturday? Need an answer by tonight")
    seen = {}
    def fake(system, prompt, **k):
        seen["prompt"] = prompt
        return {"summary": "Mark asks you to move the boat Saturday", "importance": 3,
                "items": [{"kind": "task", "title": "Move the boat", "due": ""}], "waiting": True,
                "ask": "Can you move the boat Saturday?", "ask_id": q}
    monkeypatch.setattr(llm, "chat", fake)
    assert convo.next_thread(c) == ("sms", "+18085551234")
    r = convo.judge(c, "sms", "+18085551234")
    assert "*[" in seen["prompt"] and "Scott: how was the sail?" in seen["prompt"]
    assert r["waiting"] and len(r["items"]) == 1
    assert [w["who"] for w in waiting.list_open(c)] == ["Mark"]
    assert convo.next_thread(c) is None                      # all read
    _sms(c, db, "c", now - 60, "yep I can", direction="out")
    assert waiting.list_open(c) == []                        # answered


def test_convo_ignored_sender_and_history(env, monkeypatch):
    db = env
    from app import convo, llm, rules
    importlib.reload(convo)
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("ignored sender must not reach the model"))
    c = db.connect()
    _sms(c, db, "x", time.time() - 3600, "WIN A PRIZE", thread="+18005550000", name="Spam")  # one-way
    rules.ignore_sender(c, "+18005550000", "Spam")
    r = convo.judge(c, "sms", "+18005550000")
    assert r["skipped"] == "ignored sender"
    assert c.execute("SELECT count(*) FROM messages WHERE triaged_at IS NULL").fetchone()[0] == 0


def test_wrong_feedback_reaches_prompt(env, monkeypatch):
    db = env
    from app import llm, rules, triage
    c = db.connect()
    m = _msg(c, db, sender="alerts@bank.com", subject="Statement ready", body="Your statement is ready. Amount due $50 by 2099-01-05")
    c.execute("INSERT INTO items (message_id, kind, title, due, amount, created) VALUES (?, 'bill', 'Statement', '2099-01-05', '$50', 0)", (m["id"],))
    c.commit()
    iid = c.execute("SELECT id FROM items").fetchone()[0]
    rules.wrong_item(c, iid)
    assert db.list_items(c) == []
    seen = {}
    monkeypatch.setattr(llm, "chat", lambda system, prompt, **k: seen.setdefault("p", prompt) and
                        {"category": "notification", "importance": 1, "summary": "s", "needs_reply": False, "items": []})
    triage.classify(dict(m, id=0), c)
    assert 'From this same sender: "Statement ready" is NOT a bill' in seen["p"]


def test_email_needs_reply_waiting(env, monkeypatch):
    db = env
    from app import llm, triage, waiting
    monkeypatch.setattr(llm, "chat", lambda *a, **k: {"category": "personal", "importance": 3, "summary": "Jo asks if you can crew Sunday",
                                                       "needs_reply": True, "items": []})
    c = db.connect()
    m = _msg(c, db, sender="jo@gmail.com", sender_name="Jo", subject="Crew Sunday?", body="Can you crew Sunday?", thread="t1")
    triage.save(c, m, triage.classify(m, c))
    assert [w["who"] for w in waiting.list_open(c)] == ["Jo"]
    db.insert_message(c, {"source": "gmail", "ext_id": "reply", "ts": time.time(), "direction": "out", "thread": "t1", "body": "yes"})
    c.commit()
    assert waiting.list_open(c) == []


def test_api_rules_and_digest(env):
    from fastapi.testclient import TestClient
    from app import db, main
    with TestClient(main.app) as cl:
        tok = cl.get("/api/settings").json()["ingest_token"]
        cl.post(f"/api/ingest/sms?token={tok}", json={"from": "8085559999", "body": "hello", "name": "Al"})
        mid = cl.get("/api/search?q=hello").json()[0]["id"]
        r = cl.post("/api/rules/ignore", json={"message_id": mid}).json()
        assert r["sender"] == "+18085559999"
        rid = cl.get("/api/rules").json()[0]["id"]
        assert cl.delete(f"/api/rules/{rid}").json()["ok"] and cl.get("/api/rules").json() == []
        d = cl.get("/api/digest").json()
        assert set(d) == {"waiting", "items", "cleared", "important"}


def _png_with_text(text: str) -> bytes:
    import io
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (1400, 400), "white")
    d = ImageDraw.Draw(img)
    try:
        f = ImageFont.truetype("DejaVuSans.ttf", 44)
    except OSError:
        f = ImageFont.load_default(size=44)
    d.text((40, 60), text, fill="black", font=f)
    noise = Image.effect_noise((1400, 400), 4).convert("RGB")   # make it big enough to not look like an icon
    img = Image.blend(img, noise, 0.02)
    b = io.BytesIO(); img.save(b, "PNG")
    return b.getvalue()


def _pdf_with_text(text: str) -> bytes:
    # Minimal one-page PDF with a text object.
    stream = f"BT /F1 18 Tf 50 700 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>stream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out)); out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, x)
    return out


def test_attachments():
    from app import attachments
    assert "Amount due" in attachments.extract("bill.pdf", "application/pdf", _pdf_with_text("HECO Amount due 142.10 by Nov 20"))
    ocr = attachments.extract("shot.png", "image/png", _png_with_text("Your rent of 2400 dollars is due Friday"))
    assert "rent" in ocr.lower() and "due" in ocr.lower()
    assert attachments.extract("logo.png", "image/png", b"x" * 100) == ""       # tiny: skipped


def test_gmail_pdf_attachment(env):
    import email.mime.application, email.mime.multipart, email.mime.text
    from app import gmail
    msg = email.mime.multipart.MIMEMultipart()
    msg["From"] = "billing@heco.com"; msg["Subject"] = "Your bill"; msg["Date"] = "Thu, 05 Nov 2026 08:00:00 -1000"
    msg.attach(email.mime.text.MIMEText("See attached."))
    att = email.mime.application.MIMEApplication(_pdf_with_text("Amount due 142.10"), _subtype="pdf")
    att.add_header("Content-Disposition", "attachment", filename="bill.pdf")
    msg.attach(att)
    m = gmail.to_message("scott@gmail.com", msg.as_bytes(), {"ext_id": "p1"})
    assert "See attached." in m["body"] and "[bill.pdf]" in m["body"] and "Amount due 142.10" in m["body"]


def test_mms_and_contacts(env):
    import base64
    db = env
    from app import sms
    m = sms.normalise({"id": "gm:9", "from": "+18085550101", "body": "[IMG_1.png]", "direction": "in",
                       "attachments": [{"name": "IMG_1.png", "mime": "image/png",
                                        "data": base64.b64encode(_png_with_text("Parking ticket due Monday")).decode()}]})
    assert "parking" in m["body"].lower() and "[IMG_1.png]" in m["body"]
    c = db.connect()
    db.insert_message(c, m); c.commit()
    assert db.upsert_contacts(c, [{"number": "808-555-0101", "name": "Jo Kahale"}, {"number": "8085550102", "name": "8085550102"}]) == 1
    assert c.execute("SELECT sender_name FROM messages WHERE ext_id='gm:9'").fetchone()[0] == "Jo Kahale"
    m2 = sms.normalise({"id": "gm:10", "from": "+18085550101", "body": "hi"})
    db.insert_message(c, m2); c.commit()
    assert c.execute("SELECT sender_name FROM messages WHERE ext_id='gm:10'").fetchone()[0] == "Jo Kahale"


def test_semantic_hybrid(env, monkeypatch):
    import numpy as np
    db = env
    from app import semantic
    importlib.reload(semantic)
    # Fake embedder: bag of "concepts" so 'boat' ~ 'sail' ~ 'haul'.
    concepts = [("boat", "sail", "haul", "mooring", "philosophy"), ("bill", "due", "pay"), ("dinner", "food")]
    def vec(t):
        t = t.lower()
        return np.array([sum(w in t for w in c) for c in concepts] + [0.01], dtype=np.float32)
    class Fake:
        def embed(self, docs, batch_size=32): return [vec(d) for d in docs]
        def query_embed(self, qs): return [vec(q) for q in qs]
    monkeypatch.setattr(semantic, "_model", Fake())
    c = db.connect()
    for i, (body, name) in enumerate([("The boat needs a haul out next month", "Mark"), ("Your bill is due", "HECO"),
                                      ("dinner at 7?", "Jo")]):
        db.insert_message(c, {"source": "sms", "ext_id": f"s{i}", "ts": time.time() - i, "body": body,
                              "sender": f"+1808555000{i}", "sender_name": name, "thread": f"+1808555000{i}"})
    c.commit()
    semantic.load(c)
    assert semantic.embed_pending(c) == 3
    semantic.state["ready"] = True
    assert db.search(c, q="sailing stuff") == []                         # no exact words
    hits = db.search(c, q="sailing stuff", smart=True)
    assert hits and hits[0]["sender_name"] == "Mark"
    assert db.search(c, q="sailing stuff", smart=True, source="gmail") == []   # filters still apply


def test_verify_8b(env, monkeypatch):
    db = env
    from app import llm, verify, notify
    monkeypatch.setattr(verify, "URL", "http://8b")
    monkeypatch.setattr(notify, "message", lambda *a: None)
    c = db.connect()
    m = _msg(c, db, sender="jo@x.com", subject="Dinner Friday", body="Dinner at Fete, Friday 2099-01-02 7pm?")
    mk = lambda title, st="pending": c.execute("INSERT INTO items (message_id, kind, title, due, status, created) VALUES (?, 'appointment', ?, '2099-01-02T19:00', ?, ?)",
                                              (m["id"], title, st, time.time())).lastrowid
    first = mk("Dinner", "open"); dup = mk("Dinner at Fete"); bad = mk("Sale ends"); good = mk("Thing")
    c.commit()
    answers = {"Dinner at Fete": {"verdict": "duplicate", "duplicate_of": first},
               "Sale ends": {"verdict": "reject", "duplicate_of": 0},
               "Thing": {"verdict": "keep", "duplicate_of": 0, "title": "Haul-out at Keehi", "due": "2099-01-03T09:00"}}
    def fake(system, prompt, **k):
        assert k["url"] == "http://8b"
        for t, v in answers.items():
            if f'"{t}"' in prompt:
                return {"title": "", "due": "", "amount": "", "reason": "", **v}
    monkeypatch.setattr(llm, "chat", fake)
    while verify.run_once(c):
        pass
    st = dict(c.execute("SELECT id, status FROM items").fetchall())
    assert st[dup] == "merged" and st[bad] == "rejected" and st[good] == "open"
    assert tuple(c.execute("SELECT title, due FROM items WHERE id=?", (good,)).fetchone()) == ("Haul-out at Keehi", "2099-01-03T09:00")
    # 8B down: old pending items fall through after the grace period
    late = mk("Late"); c.execute("UPDATE items SET created=0 WHERE id=?", (late,)); c.commit()
    def down(*a, **k): raise llm.LLMError("down")
    monkeypatch.setattr(llm, "chat", down)
    verify.run_once(c)
    assert c.execute("SELECT status FROM items WHERE id=?", (late,)).fetchone()[0] == "open"


def test_tracking(env, monkeypatch):
    import httpx
    db = env
    from app import tracking
    c = db.connect()
    m = _msg(c, db, body="x")
    c.execute("INSERT INTO items (message_id, kind, title, tracking, carrier, status, created) VALUES (?, 'package', 'Parts', '1Z999AA10123456784', 'UPS', 'open', 0)", (m["id"],))
    c.commit()
    assert tracking.check(c) == {"skipped": "no key"}
    db.set_setting(c, "track17_key", "k")
    calls = []
    class R:
        status_code = 200
        def __init__(self, j): self.j = j
        def raise_for_status(self): pass
        def json(self): return self.j
    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(url.rsplit("/", 1)[1]); assert headers["17token"] == "k"
        if url.endswith("register"):
            return R({"code": 0, "data": {"accepted": [{"number": "1Z999AA10123456784"}], "rejected": []}})
        return R({"code": 0, "data": {"accepted": [{"number": "1Z999AA10123456784", "track_info": {
            "latest_status": {"status": "Delivered"}, "latest_event": {"description": "Delivered, front desk", "location": "HONOLULU, HI"},
            "time_metrics": {"estimated_delivery_date": {"from": "2026-11-07T00:00:00"}}}}]}})
    monkeypatch.setattr(httpx, "post", fake_post)
    assert tracking.check(c) == {"registered": 1, "updated": 1}
    it = dict(c.execute("SELECT * FROM items").fetchone())
    assert it["status"] == "delivered" and it["track_event"] == "Delivered, front desk · HONOLULU, HI" and it["due"] == "2026-11-07"
    assert calls == ["register", "gettrackinfo"]


def test_resolve(env, monkeypatch):
    db = env
    from app import llm, resolve
    c = db.connect()
    bill_msg = _msg(c, db, sender="billing@heco.com", subject="Your bill", body="Amount due $142.10 by 2099-01-20")
    appt_msg = _msg(c, db, sender="appointments@keehi.com", subject="Haul-out", body="Haul-out 2099-02-01 9am")
    other = _msg(c, db, sender="jo@gmail.com", subject="hi", body="x")
    ins = lambda mid, kind, title, amt=None: c.execute("INSERT INTO items (message_id, kind, title, due, amount, status, created) VALUES (?,?,?,'2099-01-20',?, 'open', 0)",
                                                    (mid, kind, title, amt)).lastrowid
    bill = ins(bill_msg["id"], "bill", "HECO electric", "$142.10")
    appt = ins(appt_msg["id"], "appointment", "Haul-out")
    unrelated = ins(other["id"], "task", "Call Jo")
    c.commit()
    seen = {}
    def fake(system, prompt, **k):
        seen["prompt"] = prompt
        ids = [int(x) for x in re.findall(r"^\[(\d+)\]", prompt, re.M)]
        out = []
        if bill in ids: out.append({"id": bill, "how": "paid", "new_due": "", "why": "payment received"})
        if appt in ids: out.append({"id": appt, "how": "rescheduled", "new_due": "2099-02-03T10:00", "why": "moved"})
        out.append({"id": unrelated, "how": "done", "new_due": "", "why": "hallucinated"})   # not a candidate: must be ignored
        return {"resolved": out}
    monkeypatch.setattr(llm, "chat", fake)
    # Paid through a processor (different domain) — matched by the exact amount.
    pay = _msg(c, db, sender="noreply@paymentus.com", subject="Payment confirmation", body="We received your payment of $142.10.")
    r = resolve.check(c, pay)
    assert [x["id"] for x in r] == [bill] and f"[{appt}]" not in seen["prompt"]
    resch = _msg(c, db, sender="appointments@keehi.com", subject="Rescheduled", body="Your haul-out moved to Feb 3 10am")
    resolve.check(c, resch)
    st = {r[0]: (r[1], r[2]) for r in c.execute("SELECT id, status, due FROM items")}
    assert st[bill][0] == "done" and st[appt] == ("open", "2099-02-03T10:00") and st[unrelated][0] == "open"
    assert [x["id"] for x in resolve.recent(c)] == [bill]
    resolve.undo(c, bill)
    assert c.execute("SELECT status FROM items WHERE id=?", (bill,)).fetchone()[0] == "open"
    # No related items → no model call at all
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("no candidates, no call"))
    assert resolve.check(c, _msg(c, db, sender="news@x.com", body="hello")) == []


def test_nicknames(env):
    db = env
    from app import sms
    c = db.connect()
    db.upsert_contacts(c, [{"number": "+18085550123", "name": "Cheddar Sparkles Choy"}])
    db.insert_message(c, sms.normalise({"id": "n1", "from": "+18085550123", "body": "hi", "name": "Cheddar Sparkles Choy"})); c.commit()
    assert db.set_nickname(c, "808-555-0123", "Jeff") == 1
    assert c.execute("SELECT sender_name FROM messages WHERE ext_id='n1'").fetchone()[0] == "Jeff"
    # New texts and later contact syncs keep the nickname
    db.insert_message(c, sms.normalise({"id": "n2", "from": "+18085550123", "body": "yo", "name": "Cheddar Sparkles Choy"})); c.commit()
    db.upsert_contacts(c, [{"number": "+18085550123", "name": "Cheddar Sparkles Choy"}])
    assert [r[0] for r in c.execute("SELECT sender_name FROM messages ORDER BY id")] == ["Jeff", "Jeff"]
    # Email senders too
    db.insert_message(c, {"source": "gmail", "ext_id": "e1", "sender": "jeff@x.com", "sender_name": "J. Choy", "body": "x"}); c.commit()
    db.set_nickname(c, "Jeff@X.com", "Jeff")
    assert c.execute("SELECT sender_name FROM messages WHERE ext_id='e1'").fetchone()[0] == "Jeff"
    db.set_nickname(c, "+18085550123", "")          # clear → back to the phone's name
    assert c.execute("SELECT sender_name FROM messages WHERE ext_id='n1'").fetchone()[0] == "Cheddar Sparkles Choy"


def test_group_news_nudge(env, monkeypatch):
    db = env
    from app import convo, llm, waiting
    importlib.reload(convo)
    c = db.connect()
    now = time.time()
    t = "gm:42"
    _sms(c, db, "g1", now - 3000, "[IMG_2824.jpeg]", thread=t, name="Ann Surfbreak")
    a = _sms(c, db, "g2", now - 2900, "Jade Vera Swanson, born Nov 4", thread=t, name="Ann Surfbreak")
    seen = {}
    def fake(system, prompt, **k):
        seen["p"] = prompt
        return {"summary": "Ann shared that baby Jade was born Nov 4", "importance": 2, "items": [], "waiting": False,
                "reply_worthy": True, "ask": "Ann's baby Jade Vera born Nov 4", "ask_id": a}
    monkeypatch.setattr(llm, "chat", fake)
    convo.judge(c, "sms", t)
    assert "members: Scott, Ann Surfbreak" in seen["p"]
    w = waiting.list_open(c)
    assert len(w) == 1 and w[0]["kind"] == "news"              # group chat, Scott never wrote: still nudged
    _sms(c, db, "g3", now - 60, "Congratulations! She's beautiful!", direction="out", thread=t)
    assert waiting.list_open(c) == []


def test_group_question_answered_by_someone_else(env, monkeypatch):
    db = env
    from app import convo, llm, waiting
    importlib.reload(convo)
    c = db.connect()
    now = time.time()
    t = "gm:77"
    _sms(c, db, "o", now - 9000, "Congrats!", direction="out", thread=t)
    q = _sms(c, db, "q", now - 8000, "Any pictures of Arthur with his sister?", thread=t, name="Cora")
    # Pretend an older version flagged it as waiting on Scott.
    c.execute("INSERT INTO waiting (source, thread, message_id, who, ask, since, created) VALUES ('sms', ?, ?, 'Cora', 'pictures of Arthur?', ?, ?)",
              (t, q, now - 8000, now)); c.commit()
    c.execute("UPDATE messages SET triaged_at=1 WHERE ext_id='q'"); c.commit()
    _sms(c, db, "a", now - 7000, "We are totally going to get those done", thread=t, name="Ann")
    seen = {}
    def fake(system, prompt, **k):
        seen["p"] = prompt
        return {"summary": "Ann says photos of Arthur and Jade coming", "importance": 1, "items": [], "waiting": False,
                "reply_worthy": False, "ask": "", "ask_id": 0, "close": [q]}
    monkeypatch.setattr(llm, "chat", fake)
    assert len(waiting.list_open(c)) == 1
    convo.judge(c, "sms", t)
    assert f"STILL OPEN (waiting on Scott):\n[{q}] Cora" in seen["p"]
    assert waiting.list_open(c) == []


def test_self_triggered_emails_are_fyi(env, monkeypatch):
    """Eval (Dec 2026): codes, verifications and digests were rated 'needs action'; the code caps them."""
    db = env
    from app import llm, triage
    c = db.connect()
    monkeypatch.setattr(llm, "chat", lambda *a, **k: {"category": "account", "importance": 3, "summary": "x", "items": []})
    for subject, body in [("453844 is your Shop sign-in code", "Use this code to sign in."),
                          ("Squarespace Verification Code", "Your verification code is 123456"),
                          ("William, please verify your new device", "Enter the code to verify your new device."),
                          ("[Action required] Add slarson.net again to finish setup", "Finish setup in Google Workspace."),
                          ("[GitHub] Your Dependabot alerts for the week of Dec 2", "3 new alerts")]:
        m = _msg(c, db, bulk=True, sender="no-reply@example.com", subject=subject, body=body)
        assert triage.classify(m)["importance"] <= 1, subject
    # a real warning keeps its importance
    m = _msg(c, db, bulk=True, sender="no-reply@example.com", subject="Your sign-in code",
             body="Someone tried to sign in to your account. If this wasn't you, reset your password.")
    assert triage.classify(m)["importance"] == 3
    # unrelated urgent mail is untouched
    m = _msg(c, db, bulk=True, sender="billing@heco.com", subject="Payment due Dec 20", body="Your bill of $88.20 is due.")
    assert triage.classify(m)["importance"] == 3


def test_bills_vs_receipts(env, monkeypatch):
    """Eval (Dec 2026): a 'Set up AutoPay' footer killed a real bill; 'payment scheduled' and
    transfers were kept as bills; 'we've received your payment' was rated needs-action."""
    db = env
    from app import llm, triage
    c = db.connect()
    soon = (dt.date.today() + dt.timedelta(days=8)).isoformat()
    bill = lambda amt: {"category": "bill", "importance": 3, "summary": "x",
                        "items": [{"kind": "bill", "title": "Card payment", "due": soon, "amount": amt}]}
    monkeypatch.setattr(llm, "chat", lambda *a, **k: bill("$25.00"))
    due = _msg(c, db, bulk=True, sender="capitalone@notification.capitalone.com", subject="Your credit card payment is due",
               body="Make a payment. -- [ [Sign in to your account] ](https://click.example.com/x) Minimum payment $25.00 due "
                    + soon + ". " + "You’re not enrolled in AutoPay. You currently don’t have any scheduled payments on or before your due date. "
                    + "x " * 900 + " Set up AutoPay so you never miss a payment.")
    res = triage.classify(due)
    assert res["category"] == "bill" and res["importance"] == 3
    assert triage.save(c, due, res), "the $25 bill is kept despite the AutoPay footer"
    for subject, body in [("Your payment of $150.00 is scheduled for Oct. 5, 2026", "Please review your payment details."),
                          ("We've received your payment", "View your payment details."),
                          ("Your Venmo Standard transfer has been initiated", "We successfully issued your transfer. $500.00"),
                          ("Your credit card statement is available",
                           "Minimum payment due $113.00. Auto-pay enabled. You're already enrolled in automatic payments.")]:
        monkeypatch.setattr(llm, "chat", lambda *a, **k: bill("$150.00"))
        m = _msg(c, db, bulk=True, sender="alerts@bank.example", subject=subject, body=body)
        res = triage.classify(m)
        assert not triage.save(c, m, res), subject              # no bill item
        if "statement" not in subject:
            assert res["category"] in ("receipt", "promo") and res["importance"] <= 1, subject


def test_building_package_pickup(env, monkeypatch):
    db = env
    from app import llm, triage
    c = db.connect()
    monkeypatch.setattr(llm, "chat", lambda *a, **k: {"category": "package", "importance": 2, "summary": "x", "items": []})
    m = _msg(c, db, bulk=True, sender="noreply@townsq.io", subject="New package delivery: 4417",
             body="Hello, Alex! You have a new package delivery. Date: 11-30-2026 Tracking ID: 4417 Location: WT Notes: kc")
    res = triage.classify(m)
    assert res["items"] == [res["items"][0]] and res["items"][0]["title"] == "Package to pick up (West Tower, #4417)"
    new = triage.save(c, m, res)
    assert len(new) == 1
    row = c.execute("SELECT status, tracking, carrier FROM items WHERE id=?", (new[0],)).fetchone()
    assert tuple(row) == ("open", None, "building")
    assert not triage.save(c, m, triage.classify(m))            # same notice twice: one item
    # a TownSq announcement is not a pickup
    a = _msg(c, db, bulk=True, sender="noreply@townsq.io", subject="New announcement: Gym closure", body="The gym is closed.")
    assert triage.building_pickup(a) is None


def test_email_date_minus_0000_is_utc():
    from app import gmail
    raw = (b"From: no-reply@example.com\r\nTo: me@example.com\r\nSubject: hi\r\n"
           b"Date: Tue, 15 Dec 2026 02:30:00 -0000\r\n\r\nbody\r\n")
    m = gmail.to_message("me@example.com", raw, {})
    assert m["ts"] == 1797301800.0   # 2026-12-15 02:30 UTC = Mon 20:30 Central
