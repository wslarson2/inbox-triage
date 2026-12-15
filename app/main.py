"""comms: Scott's texts and Gmail in one searchable place on ala-wai-server-farm,
with the local model doing first-pass triage (packages, bills, due dates).

Tailnet-only (public = false). The only token-protected routes are the ones a
phone or calendar app calls without a browser: the SMS webhook and the .ics feed.
"""
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

import httpx

from . import ask as ask_mod
from . import convo, db, resolve, semantic, tracking, verify, gmail, ics, llm, notify, rules, sms, triage, waiting

VERSION = os.environ.get("APP_VERSION", "dev")
SYNC_MINUTES = float(os.environ.get("SYNC_MINUTES", "3"))
WORKERS = os.environ.get("WORKERS", "1") == "1"
STATIC = Path(__file__).parent / "static"

state = {"sync": {"running": False, "last": None, "result": None},
         "triage": {"running": False, "llm_error": None, "done": 0}}
_sync_now = threading.Event()


# --- background workers -------------------------------------------------------
def _sync_loop():
    con = db.connect()
    while True:
        state["sync"]["running"] = True
        try:
            state["sync"]["result"] = gmail.sync_all(con)
        except Exception as e:
            state["sync"]["result"] = f"{type(e).__name__}: {e}"
        state["sync"].update(running=False, last=time.time())
        _sync_now.wait(SYNC_MINUTES * 60)
        _sync_now.clear()


def _verify_loop():
    con = db.connect()
    while True:
        try:
            if not verify.run_once(con):
                time.sleep(20)
        except Exception as e:
            verify.state["error"] = f"{type(e).__name__}: {e}"
            time.sleep(60)


def _triage_loop():
    con = db.connect()
    while True:
        try:
            state["triage"]["running"] = True
            n = triage.run_once(con, 5) + convo.run_once(con)
            if state["triage"]["done"] % 50 < n:
                triage.expire(con)
            state["triage"]["llm_error"] = None
            state["triage"]["done"] += n
            if not n:
                state["triage"]["running"] = False
                time.sleep(20)
        except llm.LLMError as e:
            state["triage"].update(running=False, llm_error=str(e))
            time.sleep(120)
        except Exception as e:
            state["triage"].update(running=False, llm_error=f"{type(e).__name__}: {e}")
            time.sleep(60)


def _reminder_loop():
    con = db.connect()
    try:
        print(f"[cleanup] dismissed {triage.prune(con)}, expired {triage.expire(con)}", flush=True)
    except Exception as e:
        print(f"[cleanup] {e}", flush=True)
    while True:
        try:
            triage.expire(con)
            notify.due_reminders(con, triage.TZ)
        except Exception as e:
            print(f"[reminders] {e}", flush=True)
        time.sleep(1800)


def _migrate_texts_to_conversations():
    """One-time: per-message text items were noisy. Drop the open ones and have the
    conversation sorter re-read the last week's active chats."""
    con = db.connect()
    if db.get_setting(con, "convo_migrated"):
        return
    con.execute("UPDATE items SET status='dismissed' WHERE status='open' AND message_id IN "
                "(SELECT id FROM messages WHERE source='sms')")
    week = time.time() - 7 * 86400
    con.execute("""UPDATE messages SET triaged_at=NULL, triage_error=NULL WHERE id IN (
                     SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY thread ORDER BY ts DESC) AS rn
                                     FROM messages WHERE source='sms' AND ts >= ?) WHERE rn <= 6)""", (week,))
    db.set_setting(con, "convo_migrated", str(time.time()))
    con.commit()


@asynccontextmanager
async def lifespan(_app):
    db.init()
    _migrate_texts_to_conversations()
    if WORKERS:
        for fn in (_sync_loop, _triage_loop, _verify_loop, _reminder_loop, tracking.loop):
            threading.Thread(target=fn, daemon=True, name=fn.__name__).start()
        threading.Thread(target=semantic.loop, args=(db.connect,), daemon=True, name="semantic").start()
    yield


app = FastAPI(title="comms", version=VERSION, lifespan=lifespan,
              # Caddy strips /comms before we see the request; root_path puts it back
              # into generated links (docs, openapi servers) without affecting routing.
              root_path=os.environ.get("ALA_WAI_PREFIX", ""),
              description="Scott's texts and email: search, ask, and tracked items (packages, bills, due dates).")


@app.middleware("http")
async def remember_base_url(request: Request, call_next):
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    prefix = request.headers.get("x-forwarded-prefix", "")
    if prefix and host and request.scope.get("path") in ("/", ""):
        con = db.connect()
        url = f"https://{host}{prefix}/"
        if db.get_setting(con, "base_url") != url:
            db.set_setting(con, "base_url", url)
        con.close()
    return await call_next(request)


def con():
    return db.connect()


def _check_token(request: Request, key: str, token: str | None):
    c = con()
    want = db.get_setting(c, key)
    got = token or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not want or not got or not secrets.compare_digest(want, got):
        raise HTTPException(401, "bad token")
    return c


# --- pages & health -----------------------------------------------------------
@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True, "version": VERSION}


@app.get("/api/status", summary="Counts, sync state, local model status")
def status():
    c = con()
    out = db.status(c)
    out.update(version=VERSION, sync=state["sync"], triage=state["triage"], llm=llm.ping(),
               semantic=semantic.state, tracking=tracking.state, verify=dict(verify.state, enabled=verify.enabled(), pending=c.execute(
                   "SELECT count(*) FROM items WHERE status='pending'").fetchone()[0]),
               base_url=db.get_setting(c, "base_url"),
               ntfy=bool(db.get_setting(c, "ntfy_url")))
    return out


# --- reading ------------------------------------------------------------------
@app.get("/api/search", summary="Full-text search over texts and email")
def search(q: str = "", source: str | None = Query(None, pattern="^(gmail|sms)$"),
           sender: str | None = None, days: float | None = None, category: str | None = None,
           min_importance: int | None = None, limit: int = Query(25, le=200), offset: int = 0,
           smart: bool = False):
    """smart=true also finds messages that match by meaning, not just exact words."""
    return db.search(con(), q=q, source=source, sender=sender, days=days, category=category,
                     min_importance=min_importance, limit=limit, offset=offset, smart=smart)


@app.get("/api/triage/preview/{mid}", summary="Dry run: triage one stored message with today's rules; saves nothing")
def triage_preview(mid: int):
    from . import triage
    c = con()
    m = db.get_message(c, mid)
    if not m:
        raise HTTPException(404, "no such message")
    res = triage.classify(m, c)
    res["items"] = [i for i in res.get("items") or []
                    if triage.keep_item(m, i, triage._clean_due(i.get("due")), res.get("category"))]
    return res


@app.get("/api/message/{mid}", summary="One message in full, with its extracted items")
def message(mid: int):
    m = db.get_message(con(), mid)
    if not m:
        raise HTTPException(404)
    return m


@app.get("/api/thread/{mid}", summary="The conversation a message belongs to")
def thread(mid: int, limit: int = 50):
    return db.thread(con(), mid, limit)


@app.get("/api/digest", summary="What matters: open items, people waiting on a reply, important recent messages")
def digest(days: float = 3):
    c = con()
    return {"waiting": waiting.list_open(c),
            "items": db.list_items(c, "open"),
            "cleared": resolve.recent(c),
            "important": db.search(c, days=days, min_importance=2, limit=50)}


@app.get("/api/waiting", summary="People waiting on a reply from Scott (oldest first)")
def waiting_list(min_hours: float = 0):
    return waiting.list_open(con(), min_hours)


@app.post("/api/waiting/{wid}/dismiss", include_in_schema=False)
def waiting_dismiss(wid: int):
    waiting.dismiss(con(), wid)
    return {"ok": True}


@app.post("/api/items/{iid}/undo", include_in_schema=False)
def item_undo(iid: int):
    """Put an auto-cleared item back on the list."""
    resolve.undo(con(), iid)
    return {"ok": True}


@app.post("/api/items/{iid}/wrong", include_in_schema=False)
def item_wrong(iid: int):
    """Not a real bill/task/etc: dismiss it and remember, so the model learns this sender."""
    it = rules.wrong_item(con(), iid)
    if not it:
        raise HTTPException(404)
    return {"ok": True}


@app.post("/api/rules/ignore", include_in_schema=False)
def rule_ignore(body: dict = Body(...)):
    """Ignore a sender: no items, no alerts, skipped by the model. Body: {message_id} or {sender}."""
    c = con()
    sender, label = body.get("sender"), body.get("label")
    if body.get("message_id"):
        m = db.get_message(c, int(body["message_id"]))
        if not m:
            raise HTTPException(404)
        sender = m["thread"] if m["source"] == "sms" else m["sender"]
        label = m.get("sender_name") or sender
    if not sender:
        raise HTTPException(400, "need message_id or sender")
    n = rules.ignore_sender(c, sender, label)
    return {"ok": True, "sender": sender, "closed_items": n}


@app.get("/api/rules", include_in_schema=False)
def rules_list():
    return rules.list_rules(con())


@app.delete("/api/rules/{rid}", include_in_schema=False)
def rules_delete(rid: int):
    rules.delete_rule(con(), rid)
    return {"ok": True}


@app.get("/api/ask", summary="Ask a question; the local model searches and answers with citations")
def ask(q: str):
    return ask_mod.ask(con(), q)


# --- items --------------------------------------------------------------------
@app.get("/api/items", summary="Tracked packages, bills, appointments, deadlines")
def items(status: str | None = "open", kind: str | None = None):
    rows = db.list_items(con(), status or None, kind)
    for r in rows:
        r["tracking_url"] = triage.tracking_url(r.get("carrier"), r.get("tracking"))
    return rows


@app.post("/api/items/{iid}", summary="Update an item (status, due, title)")
def update_item(iid: int, body: dict = Body(...)):
    c = con()
    sets, args = [], []
    for k in ("status", "due", "title", "amount"):
        if k in body:
            if k == "status" and body[k] not in ("open", "done", "delivered", "dismissed", "expired"):
                raise HTTPException(400, "bad status")
            sets.append(f"{k}=?"); args.append(body[k] or None)
    if not sets:
        raise HTTPException(400, "nothing to update")
    c.execute(f"UPDATE items SET {', '.join(sets)} WHERE id=?", args + [iid])
    c.commit()
    return {"ok": True}


@app.get("/calendar.ics", include_in_schema=False)
def calendar(request: Request, token: str | None = None):
    c = _check_token(request, "feed_token", token)
    rows = db.list_items(c, "open")
    return Response(ics.feed(rows), media_type="text/calendar; charset=utf-8")


# --- texts in -----------------------------------------------------------------
@app.post("/api/ingest/sms", include_in_schema=False)
async def ingest_sms(request: Request, token: str | None = None, device: str = "phone"):
    c = _check_token(request, "ingest_token", token)
    data = await request.json()
    events = data if isinstance(data, list) else [data]
    added = skipped = 0
    for ev in events:
        m = sms.normalise(ev, device)
        if m and db.insert_message(c, m):
            added += 1
        else:
            skipped += 1
    c.commit()
    return {"added": added, "skipped": skipped}


@app.post("/api/contacts", include_in_schema=False)
async def ingest_contacts(request: Request, token: str | None = None):
    """Names for phone numbers (a forwarder can send the participants of each conversation)."""
    c = _check_token(request, "ingest_token", token)
    rows = await request.json()
    return {"learned": db.upsert_contacts(c, rows if isinstance(rows, list) else [])}


@app.post("/api/nickname", include_in_schema=False)
def nickname(body: dict = Body(...)):
    """{message_id or key, nickname}: show this person as `nickname` everywhere ("" clears)."""
    c = con()
    key = body.get("key")
    if body.get("message_id"):
        m = db.get_message(c, int(body["message_id"]))
        if not m:
            raise HTTPException(404)
        key = m["thread"] if m["source"] == "sms" and not m["thread"].startswith("gm:") else m["sender"]
        if m["source"] == "sms" and m["direction"] == "in":
            key = m["sender"]
    if not key:
        raise HTTPException(400, "need message_id or key")
    return {"key": key, "updated": db.set_nickname(c, key, body.get("nickname"))}


@app.get("/api/nicknames", include_in_schema=False)
def nicknames():
    return [dict(r) for r in con().execute("SELECT number AS key, name, nickname FROM contacts WHERE nickname IS NOT NULL")]


# --- setup --------------------------------------------------------------------
@app.get("/api/accounts", summary="Connected Gmail accounts (passwords never returned)")
def accounts():
    return db.status(con())["accounts"]


@app.post("/api/accounts", include_in_schema=False)
def add_account(body: dict = Body(...)):
    addr = (body.get("address") or "").strip().lower()
    pw = (body.get("password") or "").replace(" ", "").strip()
    if "@" not in addr or len(pw) < 12:
        raise HTTPException(400, "Need the Gmail address and its 16-character app password.")
    err = gmail.test_login(addr, pw)
    if err:
        raise HTTPException(400, f"Gmail rejected the login — {err}")
    c = con()
    c.execute("INSERT INTO accounts (kind, address, secret, created) VALUES ('gmail', ?, ?, ?) "
              "ON CONFLICT (address) DO UPDATE SET secret=excluded.secret, enabled=1, last_error=NULL",
              (addr, pw, time.time()))
    c.commit()
    _sync_now.set()
    return {"ok": True}


@app.delete("/api/accounts/{aid}", include_in_schema=False)
def delete_account(aid: int, purge: bool = False):
    c = con()
    row = c.execute("SELECT address FROM accounts WHERE id=?", (aid,)).fetchone()
    if not row:
        raise HTTPException(404)
    if purge:
        c.execute("DELETE FROM messages WHERE source='gmail' AND account=?", (row["address"],))
    c.execute("DELETE FROM accounts WHERE id=?", (aid,))
    c.commit()
    return {"ok": True}


@app.post("/api/sync", summary="Check mail now")
def sync_now():
    _sync_now.set()
    return {"ok": True}


@app.post("/api/triage/retry", include_in_schema=False)
def triage_retry():
    return {"requeued": triage.retry_errors(con())}


@app.get("/api/settings", include_in_schema=False)
def get_settings():
    c = con()
    base = db.get_setting(c, "base_url") or ""
    host = base.split("/")[2] if base.count("/") >= 3 else None
    return {k: db.get_setting(c, k) for k in ("ntfy_url", "ntfy_topic", "ingest_token", "feed_token", "base_url")} | {
        "track17_set": bool(db.get_setting(c, "track17_key")),
        "ntfy_token_set": bool(db.get_setting(c, "ntfy_token")),
        "ntfy_local": bool(notify.NTFY_INTERNAL),
        "ntfy_server": f"https://{host}/ntfy" if host else None,
    }


@app.post("/api/settings", include_in_schema=False)
def save_settings(body: dict = Body(...)):
    c = con()
    for k in ("ntfy_url", "ntfy_token", "track17_key"):
        if k in body:
            db.set_setting(c, k, (body[k] or "").strip() or None)
    for k in ("ingest_token", "feed_token"):
        if body.get("rotate_" + k):
            db.set_setting(c, k, secrets.token_urlsafe(24))
    if body.get("new_ntfy_topic"):
        db.set_setting(c, "ntfy_topic", "comms-" + secrets.token_hex(6))
    if body.get("clear_ntfy_topic"):
        db.set_setting(c, "ntfy_topic", None)
    return get_settings()


@app.post("/api/tracking/check", include_in_schema=False)
def tracking_check():
    try:
        return tracking.check(con())
    except Exception as e:
        raise HTTPException(400, f"{type(e).__name__}: {e}")


@app.post("/api/notify/test", include_in_schema=False)
def notify_test():
    c = con()
    if notify.NTFY_INTERNAL and not db.get_setting(c, "ntfy_topic") and not db.get_setting(c, "ntfy_url"):
        db.set_setting(c, "ntfy_topic", "comms-" + secrets.token_hex(6))
    ok = notify.send(con(), "comms is connected", "Packages, bills and urgent messages will show up here.", tags="white_check_mark")
    if not ok:
        raise HTTPException(400, "Couldn't send — check the ntfy topic URL.")
    return {"ok": True}
