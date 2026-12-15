"""First-pass filter: the local model reads each new message and decides what it
is, how much it matters, and pulls out anything with a date or a tracking number.

Cheap regexes run first (tracking numbers are too important to leave to a 4B
model); the model fills in the rest.
"""
import datetime as dt
import json
import os
import re
import time
import zoneinfo

from . import db, llm, notify, rules

TZ = zoneinfo.ZoneInfo(os.environ.get("TZ", "America/Chicago"))
TRIAGE_DAYS = float(os.environ.get("TRIAGE_DAYS", "45"))
MAX_CHARS = int(os.environ.get("TRIAGE_CHARS", "3000"))

CATEGORIES = ["personal", "work", "package", "bill", "appointment", "travel", "account",
              "receipt", "promo", "newsletter", "notification", "other"]
KINDS = ["package", "bill", "appointment", "deadline", "task"]

SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": CATEGORIES},
        "importance": {"type": "integer", "minimum": 0, "maximum": 3},
        "summary": {"type": "string"},
        "needs_reply": {"type": "boolean"},
        "items": {"type": "array", "maxItems": 4, "items": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": KINDS},
                "title": {"type": "string"},
                "due": {"type": "string"},
                "amount": {"type": "string"},
                "carrier": {"type": "string"},
                "tracking": {"type": "string"},
                "delivered": {"type": "boolean"},
            },
            "required": ["kind", "title", "due"],
        }},
    },
    "required": ["category", "importance", "summary", "needs_reply", "items"],
}

SYSTEM = """You sort one person's incoming email and text messages. Reply with JSON only.

category: personal (a real person writing to him), work, package (order/shipping/delivery),
bill (amount owed, statement, autopay, invoice), appointment (booking, reservation, meeting),
travel (flights, hotels), account (security codes, password, account changes), receipt
(already paid, nothing to do), promo (marketing, sales), newsletter, notification (automated FYI), other.

importance: 0 = ignore (marketing, newsletters), 1 = FYI, 2 = worth seeing today,
3 = needs action or reply (a person asking something, money due, deadline, security alert he didn't trigger).

summary: at most 18 words, plain, what he needs to know.

needs_reply: true only if a real person (not a company, not automated) wrote to him personally
and is waiting for an answer or decision from him.

items: only concrete things to track, else []. kind:
- package: something shipped/arriving. title = what it is and from whom. due = expected delivery date.
  Copy the tracking number exactly if present. delivered = true if it says delivered.
- bill: money he still has to pay, with a due date in the future. due = payment due date, amount like "$123.45".
  NOT a bill: receipts, "payment received/thank you for your payment", autopay confirmations,
  credits/refunds, "statement is ready" with nothing owed, balances of $0, miles or points.
- appointment: a scheduled event he attends. due = date and time.
- deadline: something that expires or must be done by a date (renewal, registration, RSVP).
- task: a real person (not a company or automated sender) asked him to do something specific.
due format: YYYY-MM-DD or YYYY-MM-DDTHH:MM in the message's local time, resolved against the
message date; "" if unknown. Never invent dates, amounts or tracking numbers.
Promos, sales and newsletters never have items. Marketing "offer ends" dates are not deadlines.
Never use the date the message was sent as a due date."""

TRACKING = [
    ("UPS", re.compile(r"\b1Z[0-9A-Z]{16}\b")),
    ("USPS", re.compile(r"\b(?:94|93|92|95|94)\d{20}\b|\b9[1-5]\d{18,20}\b|\b[A-Z]{2}\d{9}US\b")),
    ("Amazon", re.compile(r"\bTBA\d{12}\b")),
    ("FedEx", re.compile(r"(?<=\D)\d{12}(?=\D)|(?<=\D)\d{15}(?=\D)")),
]
INTEREST = re.compile(r"order|ship|deliver|tracking|package|due|payment|statement|bill|invoice|autopay|"
                      r"appointment|reservation|booking|confirm|renew|expir|deadline|itinerary|flight|"
                      r"security|password|verify|sign-in|login", re.I)


def find_tracking(text: str) -> list[tuple[str, str]]:
    out, seen = [], set()
    for carrier, rx in TRACKING:
        if carrier == "FedEx" and not re.search(r"fedex", text, re.I):
            continue
        for m in rx.findall(" " + text + " "):
            if m not in seen:
                seen.add(m)
                out.append((carrier, m))
    return out[:4]


def tracking_url(carrier: str | None, number: str | None) -> str | None:
    if not number:
        return None
    c = (carrier or "").lower()
    if number.startswith("1Z") or "ups" in c:
        return f"https://www.ups.com/track?tracknum={number}"
    if "fedex" in c:
        return f"https://www.fedex.com/fedextrack/?trknbr={number}"
    if number.startswith("TBA") or "amazon" in c:
        return "https://www.amazon.com/gp/your-account/order-history"
    if "dhl" in c:
        return f"https://www.dhl.com/us-en/home/tracking.html?tracking-id={number}"
    return f"https://tools.usps.com/go/TrackConfirmAction?tLabels={number}"


def _local(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, TZ).strftime("%A %Y-%m-%d %H:%M")


def _clean_due(s: str | None) -> str | None:
    s = (s or "").strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}))?", s)
    if not m:
        return None
    try:
        dt.date.fromisoformat(m.group(1))
    except ValueError:
        return None
    return m.group(1) + (f"T{m.group(2)}" if m.group(2) else "")


def classify(m: dict, con=None) -> dict:
    """Return {category, importance, summary, items} for one message row."""
    if m["direction"] == "out":
        return {"category": "sent", "importance": 0, "summary": None, "items": []}
    if con is not None and rules.ignored(con, m.get("sender") or ""):
        return {"category": "ignored", "importance": 0, "summary": None, "items": [], "skipped_llm": True}
    text = m.get("body") or ""
    head = f"{m.get('subject') or ''}\n{text[:2000]}"
    if m.get("bulk") and not INTEREST.search(head) and not find_tracking(text):
        return {"category": "promo", "importance": 0, "summary": None, "items": [], "skipped_llm": True}
    kind = "Text message" if m["source"] == "sms" else "Email"
    who = f"{m.get('sender_name') or ''} <{m.get('sender') or ''}>".strip()
    prompt = (f"{kind} received {_local(m['ts'])} (Hawaii time).\nFrom: {who}\n"
              + (f"Subject: {m['subject']}\n" if m.get("subject") else "")
              + f"\n{text[:MAX_CHARS]}")
    hints = rules.examples(con, m.get("sender") or "") if con is not None else ""
    out = llm.chat(SYSTEM, prompt + (f"\n\n{hints}" if hints else ""), schema=SCHEMA)
    out["category"] = out.get("category") if out.get("category") in CATEGORIES else "other"
    try:
        out["importance"] = max(0, min(3, int(out.get("importance", 1))))
    except (TypeError, ValueError):
        out["importance"] = 1
    if m["source"] == "gmail" and self_triggered(m):
        out["importance"] = min(out["importance"], 1)
    items = [i for i in out.get("items") or [] if isinstance(i, dict) and i.get("kind") in KINDS]
    if out["category"] in ("promo", "newsletter"):
        items = []
    # Regex-found tracking numbers win over (and back-fill) the model's.
    found = find_tracking(text)
    real = {n for _, n in found}
    for i in items:
        if i.get("tracking") and i["tracking"].replace(" ", "") not in real and i["tracking"] not in text:
            i["tracking"] = None      # hallucinated
    if found and not any(i["kind"] == "package" for i in items) and out["category"] in ("package", "receipt", "notification", "other"):
        items.append({"kind": "package", "title": m.get("subject") or "Package", "due": "",
                      "carrier": found[0][0], "tracking": found[0][1]})
    for i in items:
        if i["kind"] == "package" and not i.get("tracking") and found:
            i["carrier"], i["tracking"] = found[0]
    pickup = building_pickup(m)
    if pickup:
        items = [i for i in items if i["kind"] != "package"] + [pickup]
        out["category"], out["importance"] = "package", max(out["importance"], 2)
    if m["source"] == "gmail" and out["category"] == "bill" and paid(_head(m)) and not DUE_NOW.search(_head(m)):
        out["category"], out["importance"] = "receipt", min(out["importance"], 1)
        items = [i for i in items if i["kind"] != "bill"]
    out["items"] = items
    return out


# Money actually owed, said plainly near the top: beats a "scheduled"/"autopay" mention elsewhere.
DUE_NOW = re.compile(r"payment (?:is )?due|amount due|minimum (?:payment )?due|past due|overdue|"
                     r"pay (?:now|your bill)|make a payment", re.I)

# The building's front desk (TownSq) logs packages it holds for pickup. No carrier number,
# so the model left them off the list (eval, Dec 2026). A pickup notice is a package item that
# stays open until it is cleared or a week passes.
PICKUP = re.compile(r"you have a new package delivery|package (?:is )?(?:waiting|ready|being held|held) "
                    r"(?:for you|for pick ?-?up|at)|pick ?up your package|package room|parcel locker", re.I)


def building_pickup(m: dict) -> dict | None:
    if m["source"] != "gmail" or not PICKUP.search(_head(m)):
        return None
    if not re.search(r"townsq|associa|front ?desk|concierge|package room", f"{m.get('sender')} {_head(m)}", re.I):
        return None
    ref = re.search(r"Tracking ID:\s*(\w+)", m.get("body") or "")
    loc = re.search(r"Location:\s*([A-Z]{1,4})\b", m.get("body") or "")
    where = {"WT": "West Tower", "ET": "East Tower"}.get(loc.group(1), loc.group(1)) if loc else "front desk"
    title = f"Package to pick up ({where}{', #' + ref.group(1) if ref else ''})"
    return {"kind": "package", "title": title, "due": dt.datetime.fromtimestamp(m["ts"], TZ).date().isoformat(),
            "carrier": "building", "tracking": None, "pickup": True}


# Emails Scott triggers himself (codes, verifications, sign-up steps) and routine digests.
# Eval (Dec 2026): the 4B rated these "needs action" (3) while Claude rated them FYI, so the
# code caps them, the same way regexes override the model for tracking numbers.
SELF_TRIGGERED = re.compile(
    r"\b(?:sign[- ]?in|log[- ]?in|verification|security|one[- ]time|access|confirmation|login) code\b"
    r"|\bis your [\w .'-]{0,30}code\b|\bcode is\b"
    r"|\bverify (?:your|this) (?:new )?(?:device|e-?mail|account|address|identity)\b"
    r"|\bconfirm your (?:e-?mail|account|address)\b|\bfinish (?:your )?(?:setup|setting up|signing up)\b"
    r"|\bwelcome to\b|\bdependabot alerts\b", re.I)
NOT_YOU = re.compile(r"(?:wasn'?t|was not|didn'?t|did not) (?:you|request|recognize)|not you\?|unrecognized|"
                     r"suspicious|unusual (?:activity|sign)|someone (?:else )?(?:tried|signed|logged)", re.I)


def self_triggered(m: dict) -> bool:
    """A code, verification or sign-up email Scott started himself, or a routine digest."""
    head = f"{m.get('subject') or ''}\n{(m.get('body') or '')[:400]}"
    return bool(SELF_TRIGGERED.search(head)) and not NOT_YOU.search(m.get("body") or "")


PAID = re.compile(r"payment (?:of \$?[\d,.]+ )?(?:was |has been |is )?(?:received|posted|processed|confirmed|scheduled)|"
                  r"received your payment|thank you for (?:your |scheduling your )?(?:credit card )?payment|scheduled payment|"
                  r"upcoming payment to|you paid|you sent|transfer (?:has been )?(?:initiated|issued|completed)|issued your transfer|"
                  r"auto-?pay(?:ment)? (?:payment )?(?:is |has been |was )?(?:processed|successful|set|on|enabled|active|scheduled)|"
                  r"(?:enrolled|signed up) (?:in|for) (?:auto-?pay|automatic payments)|automatic payments? (?:is |are )?(?:on|enabled|scheduled)|"
                  r"receipt|refund|credit(?:ed)? to|no payment (?:is )?(?:due|required)|\brenewed\b|pre-?approved|\boffer\b|"
                  r"payment to |invoice hasn'?t been opened|hasn'?t seen your invoice|did you leave a .{0,12}tip|"
                  r"balance(?: is)? \$?0(?:\.00)?\b", re.I)
URL = re.compile(r"\(?https?://\S+\)?|\[\s*\[?[^\]]{0,60}\]?\s*\]")


NEGATED = re.compile(r"(?:\bnot|n['’]t|\bno|\bnever|\bany)\b[\w ]{0,20}$", re.I)


def paid(text: str) -> bool:
    """A paid/scheduled/autopay signal that isn't negated ("You're not enrolled in AutoPay",
    "you don't have any scheduled payments": eval, Dec 2026)."""
    return any(not NEGATED.search(text[max(0, x.start() - 30):x.start()]) for x in PAID.finditer(text))


def _head(m: dict, extra: str = "") -> str:
    """Subject plus the top of the body, links stripped: where 'paid' or 'due' is actually said.
    (Eval, Dec 2026: scanning whole emails let a 'Set up AutoPay' footer kill a real $25 bill.)"""
    body = URL.sub(" ", m.get("body") or "")
    return f"{m.get('subject') or ''}\n{extra}\n{body[:1200]}"


MONEY = re.compile(r"\$\s?([\d,]+(?:\.\d{2})?)")


def _money(s: str | None) -> float | None:
    m = MONEY.search(s or "")
    try:
        return float(m.group(1).replace(",", "")) if m else None
    except ValueError:
        return None


def keep_item(m: dict, i: dict, due: str | None, category: str | None = None) -> bool:
    """Rules the small model gets wrong often enough to enforce in code."""
    kind = i["kind"]
    if kind in ("deadline", "task") and (category or m.get("category")) in ("notification", "promo", "newsletter", "account"):
        return False
    sent = dt.datetime.fromtimestamp(m["ts"], TZ).date()
    if due:
        try:
            d = dt.date.fromisoformat(due[:10])
        except ValueError:
            return False
        if kind != "package" and d < sent - dt.timedelta(days=1):
            return False                          # "due" before the message arrived = misread
        if d < dt.datetime.now(TZ).date() - dt.timedelta(days=1):
            return False                          # already over (imported history)
    text = _head(m, i.get("title") or "")
    if kind == "bill":
        amt = i.get("amount")
        if amt is not None and str(amt).strip() and not str(amt).strip().startswith("$"):
            return False                          # miles, points, other units
        if _money(amt) == 0 or not due or paid(text):
            return False
    if kind == "task" and (m.get("bulk") or m.get("source") == "gmail" and re.search(r"no-?reply|notification", m.get("sender") or "", re.I)):
        return False
    if kind in ("deadline", "task") and m.get("bulk") and not due:
        return False
    if kind == "appointment" and not due:
        return False
    if kind == "package" and not i.get("tracking") and (category or m.get("category")) not in ("package", "receipt", None):
        return False                              # listings, notices, chat about stuff
    return True


def expire(con, tz=None) -> int:
    """Close items that can't matter any more, judged by the message date, not import date."""
    today = dt.datetime.now(tz or TZ).date()
    now = time.time()
    n = 0
    for it in con.execute("SELECT i.id, i.kind, i.due, m.ts FROM items i JOIN messages m ON m.id=i.message_id "
                          "WHERE i.status='open'").fetchall():
        age = (now - it["ts"]) / 86400
        dead = False
        if it["due"]:
            try:
                dead = dt.date.fromisoformat(it["due"][:10]) < today - dt.timedelta(days=1 if it["kind"] != "package" else 7)
            except ValueError:
                dead = True
        elif it["kind"] == "package":
            dead = age > 7
        elif it["kind"] == "task":
            dead = age > 3            # someone asked you something — useful for a few days, not weeks
        else:
            dead = age > 14
        if dead:
            con.execute("UPDATE items SET status='expired' WHERE id=?", (it["id"],))
            n += 1
    con.commit()
    return n


def prune(con) -> int:
    """Re-apply keep_item to every open item (after rules change)."""
    n = 0
    for it in con.execute("SELECT i.*, m.ts, m.subject, m.body, m.bulk, m.sender, m.source, m.category FROM items i "
                          "JOIN messages m ON m.id=i.message_id WHERE i.status='open'").fetchall():
        it = dict(it)
        if not keep_item(it, it, it["due"]):
            con.execute("UPDATE items SET status='dismissed' WHERE id=?", (it["id"],))
            n += 1
    con.commit()
    return n


def save(con, m: dict, res: dict) -> list[int]:
    """Write triage result + items. Returns ids of newly created items."""
    con.execute("UPDATE messages SET category=?, importance=?, summary=?, triaged_at=?, triage_error=NULL, needs_reply=? "
                "WHERE id=?", (res["category"], res["importance"], res.get("summary"), time.time(),
                               int(bool(res.get("needs_reply"))), m["id"]))
    if (res.get("needs_reply") and m.get("source") == "gmail" and m.get("thread") and not m.get("bulk")
            and res["category"] in ("personal", "work", "other")):
        con.execute("INSERT OR IGNORE INTO waiting (source, thread, message_id, who, ask, since, created) "
                    "VALUES ('gmail', ?, ?, ?, ?, ?, ?)",
                    (m["thread"], m["id"], m.get("sender_name") or m.get("sender"),
                     (res.get("summary") or m.get("subject") or "")[:200], m["ts"], time.time()))
    new = []
    for i in res.get("items", []):
        title = (i.get("title") or "").strip()[:200] or (m.get("subject") or "Item")
        due = _clean_due(i.get("due"))
        tracking = (i.get("tracking") or "").replace(" ", "") or None
        delivered = bool(i.get("delivered"))
        if not keep_item(m, i, due, res.get("category")):
            continue
        if i.get("pickup"):
            if con.execute("SELECT 1 FROM items WHERE kind='package' AND title=? AND status='open'", (title,)).fetchone():
                continue
            cur = con.execute("INSERT OR IGNORE INTO items (message_id, kind, title, due, carrier, status, created) "
                              "VALUES (?,?,?,?,?,'open',?)", (m["id"], "package", title, due, "building", time.time()))
            if cur.rowcount:
                new.append(cur.lastrowid)
            continue
        if i["kind"] == "package":
            prev = None
            if tracking:
                prev = con.execute("SELECT id FROM items WHERE tracking=?", (tracking,)).fetchone()
            elif delivered:
                # "Your package was delivered" without a number: close the latest open package from the same sender.
                prev = con.execute(
                    "SELECT i.id FROM items i JOIN messages mm ON mm.id=i.message_id WHERE i.kind='package' "
                    "AND i.status='open' AND mm.sender=? ORDER BY i.created DESC LIMIT 1", (m.get("sender"),)).fetchone()
            if prev:
                con.execute("UPDATE items SET status=CASE WHEN ? THEN 'delivered' ELSE status END, "
                            "due=COALESCE(?, due), carrier=COALESCE(?, carrier) WHERE id=?",
                            (delivered, due, i.get("carrier") or None, prev["id"]))
                continue
        else:
            dup = con.execute("SELECT id FROM items WHERE kind=? AND lower(title)=lower(?) AND "
                              "COALESCE(due,'')=COALESCE(?,'') AND status IN ('open','pending')", (i["kind"], title, due)).fetchone()
            if dup:
                continue
        cur = con.execute(
            "INSERT OR IGNORE INTO items (message_id, kind, title, due, amount, carrier, tracking, status, created) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (m["id"], i["kind"], title, due, (i.get("amount") or None), (i.get("carrier") or None), tracking,
             "delivered" if delivered else ("open" if tracking else "pending"), time.time()))   # see verify.py
        if cur.rowcount:
            new.append(cur.lastrowid)
    con.commit()
    return new


def next_batch(con, n: int = 5) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT * FROM messages WHERE triaged_at IS NULL AND triage_error IS NULL AND ts >= ? "
        "AND source != 'sms' ORDER BY ts DESC LIMIT ?", (time.time() - TRIAGE_DAYS * 86400, n))]   # texts: see convo.py


def is_live(m: dict) -> bool:
    """Only notify for messages that arrived as they happened — not history being
    imported (first Gmail sync, Google Messages backfill, catch-up after downtime)."""
    added = m.get("added")
    if not added:
        return False                      # stored before we tracked this: treat as history
    return added - m["ts"] < 3600 and time.time() - m["ts"] < 2 * 86400


def run_once(con, n: int = 5) -> int:
    batch = next_batch(con, n)
    for m in batch:
        try:
            res = classify(m, con)
        except llm.LLMError as e:
            # Model down: leave untriaged and back off; the loop retries later.
            raise
        except Exception as e:
            con.execute("UPDATE messages SET triage_error=?, triaged_at=? WHERE id=?",
                        (f"{type(e).__name__}: {e}"[:300], time.time(), m["id"]))
            con.commit()
            continue
        new = save(con, m, res)
        if is_live(m) or time.time() - m["ts"] < 3 * 86400:
            from . import resolve
            resolve.check(con, m)          # does this close something already on the list?
        # New items are announced by verify.py once the 8B confirms them.
        opened = [i for i in new if con.execute("SELECT status FROM items WHERE id=?", (i,)).fetchone()[0] == "open"]
        if is_live(m) and (res["importance"] >= 3 or opened):
            notify.message(con, m, res, opened)
    return len(batch)


def retry_errors(con) -> int:
    cur = con.execute("UPDATE messages SET triaged_at=NULL, triage_error=NULL WHERE triage_error IS NOT NULL")
    con.commit()
    return cur.rowcount
