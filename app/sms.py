"""Text messages in. Three ways they arrive, all normalised to one message shape:

1. Webhook from "SMS Gateway for Android" (sms-gate.app) — event sms:received.
2. Any app that can POST JSON (Tasker, Automate, a script) — the generic shape:
     {"id": "...", "from": "+1808...", "to": "...", "body": "...",
      "ts": 1730000000 | "2026-11-05T10:00:00Z", "direction": "in"|"out", "name": "Mom"}
3. SMS Backup+ style mail in Gmail (X-smssync-* headers) — handled in gmail.py.
A list of any of these is accepted for bulk import.
"""
import datetime as dt
import hashlib
import re
import time


def norm_phone(p: str | None) -> str | None:
    if not p:
        return None
    p = str(p).strip()
    digits = re.sub(r"\D", "", p)
    if not digits or len(digits) < 7:
        return p                      # short codes / alphanumeric senders stay as-is
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return "+" + digits


def parse_ts(v) -> float:
    if v is None or v == "":
        return time.time()
    if isinstance(v, (int, float)):
        return v / 1000 if v > 1e11 else float(v)
    s = str(v).strip()
    if s.isdigit():
        return parse_ts(int(s))
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()
    except ValueError:
        return time.time()


def with_attachments(ev: dict, body: str) -> str:
    """Texts from a forwarder can carry MMS media: [{name, mime, data(base64)}]. Add their text."""
    import base64
    from . import attachments
    for a in (ev.get("attachments") or [])[:3]:
        try:
            data = base64.b64decode(a.get("data") or "")
        except Exception:
            continue
        text = attachments.extract(a.get("name"), a.get("mime"), data)
        if text:
            tag = f"[{a.get('name')}]"
            body = body.replace(tag, "") if tag in body else body
            body = (body.strip() + attachments.render(a.get("name"), text)).strip()
    return body


def normalise(ev: dict, device: str = "phone") -> dict | None:
    """Return a message dict for db.insert_message, or None if it isn't a text."""
    if not isinstance(ev, dict):
        return None
    if "event" in ev and isinstance(ev.get("payload"), dict):      # SMS Gateway for Android
        if not str(ev["event"]).startswith("sms:received"):
            return None
        p = ev["payload"]
        frm = p.get("phoneNumber") or p.get("sender") or p.get("from")
        body = p.get("message") or p.get("text") or p.get("body") or ""
        ts = parse_ts(p.get("receivedAt") or p.get("ts"))
        ext = p.get("messageId") or p.get("id") or ev.get("id")
        direction, name, to = "in", None, None
    else:                                                          # generic
        direction = "out" if str(ev.get("direction", "in")).lower() in ("out", "sent", "2") else "in"
        frm = ev.get("from") or ev.get("sender") or ev.get("address") or ev.get("phone")
        to = ev.get("to")
        body = ev.get("body") or ev.get("text") or ev.get("message") or ""
        ts = parse_ts(ev.get("ts") or ev.get("date") or ev.get("timestamp"))
        ext = ev.get("id")
        name = ev.get("name") or ev.get("contact")
    other = norm_phone(to if direction == "out" else frm)
    if ev.get("attachments"):
        body = with_attachments(ev, body)
    if not other or not body:
        return None
    chat = ev.get("chat") if "event" not in ev else None          # group name, if a group
    thread = ev.get("thread") if "event" not in ev else None
    if not ext:
        ext = hashlib.sha1(f"{other}|{direction}|{int(ts)}|{body}".encode()).hexdigest()[:20]
    return {
        "source": "sms", "account": device, "ext_id": str(ext), "thread": thread or other, "ts": ts,
        "direction": direction,
        "sender": device if direction == "out" else other,
        "sender_name": None if direction == "out" else name,
        "recipients": chat or ((f"{name} <{other}>" if name else other) if direction == "out" else device),
        "subject": None, "body": str(body)[:5000], "labels": [], "bulk": False,
    }


def from_smssync_headers(msg, account: str, body: str) -> dict | None:
    """SMS Backup+ stores each text as a mail with X-smssync-* headers."""
    addr = msg.get("X-smssync-address")
    if not addr:
        return None
    typ = str(msg.get("X-smssync-type", "1")).strip()
    direction = "out" if typ == "2" else "in"
    other = norm_phone(str(addr))
    ts_ms = msg.get("X-smssync-date")
    ts = parse_ts(int(ts_ms)) if ts_ms and str(ts_ms).isdigit() else None
    return {"direction": direction, "other": other, "ts": ts,
            "ext_id": "smsbackup:" + str(msg.get("X-smssync-id") or msg.get("Message-ID", ""))}
