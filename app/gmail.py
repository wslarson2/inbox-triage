"""Gmail over IMAP with app passwords (one per account, no Google Cloud project).

Reads "[Gmail]/All Mail" (inbox + sent + archived; spam/trash excluded) with
BODY.PEEK so nothing gets marked read. First run backfills BACKFILL_DAYS; after
that only UIDs above the last one seen are fetched.
"""
import datetime as dt
import email
import email.policy
import email.utils
import html
import imaplib
import os
import re
import time
from html.parser import HTMLParser

from . import attachments, db, sms

BACKFILL_DAYS = int(os.environ.get("BACKFILL_DAYS", "90"))
BATCH = 40
MAX_BODY = 20000
HOST = "imap.gmail.com"


# --- parsing ------------------------------------------------------------------
class _Text(HTMLParser):
    SKIP = {"script", "style", "head", "title"}
    BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table", "td"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(s: str) -> str:
    p = _Text()
    try:
        p.feed(s)
    except Exception:
        return re.sub(r"<[^>]+>", " ", html.unescape(s))
    return "".join(p.out)


def clean(text: str) -> str:
    text = text.replace("\r", "").replace("‌", "").replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()[:MAX_BODY]


def attachment_text(msg) -> str:
    """Text from PDF / image attachments (not inline logos)."""
    out = []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() != "attachment":
            continue
        ctype = part.get_content_type()
        if ctype != "application/pdf" and not ctype.startswith("image/"):
            continue
        data = part.get_payload(decode=True) or b""
        out.append(attachments.render(part.get_filename(), attachments.extract(part.get_filename(), ctype, data)))
        if len(out) >= 3:
            break
    return "".join(out)


def body_of(msg) -> str:
    return (_body_text(msg) + attachment_text(msg))[:MAX_BODY]


def _body_text(msg) -> str:
    plain, htm = None, None
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", "replace")
        if not isinstance(content, str):
            continue
        if ctype == "text/plain" and plain is None:
            plain = content
        elif ctype == "text/html" and htm is None:
            htm = content
    # Many senders put a useless stub in text/plain; prefer the html if it's much richer.
    if plain and (not htm or len(plain.strip()) > 200):
        return clean(plain)
    return clean(html_to_text(htm or plain or ""))


HDR = re.compile(rb"X-GM-THRID (\d+)|X-GM-MSGID (\d+)|UID (\d+)|X-GM-LABELS \(((?:[^()\"]|\"(?:[^\"\\]|\\.)*\")*)\)")


def parse_fetch_header(hdr: bytes) -> dict:
    out = {"labels": []}
    for thrid, msgid, uid, labels in HDR.findall(hdr):
        if thrid: out["thread"] = thrid.decode()
        if msgid: out["ext_id"] = msgid.decode()
        if uid: out["uid"] = int(uid)
        if labels:
            toks = re.findall(rb'"((?:[^"\\]|\\.)*)"|(\S+)', labels)
            out["labels"] = [(q or b).decode("utf-8", "replace").replace('\\\\', '\\') for q, b in toks]
    return out


def to_message(account: str, raw: bytes, meta: dict) -> dict:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = email.utils.parseaddr(str(msg.get("From", "")))
    try:
        d = email.utils.parsedate_to_datetime(msg["Date"])
        if d.tzinfo is None:            # "-0000" (common from no-reply senders) means UTC;
            d = d.replace(tzinfo=dt.timezone.utc)   # naive .timestamp() would read it as Central
        ts = d.timestamp()
    except Exception:
        ts = time.time()
    rcpts = ", ".join(str(msg.get(h)) for h in ("To", "Cc") if msg.get(h))
    labels = meta.get("labels", [])
    body = body_of(msg)
    s = sms.from_smssync_headers(msg, account, body)
    if s:   # a text backed up into Gmail by SMS Backup+
        out = s["direction"] == "out"
        return {
            "source": "sms", "account": "phone", "ext_id": s["ext_id"], "thread": s["other"],
            "ts": s["ts"] or ts, "direction": s["direction"],
            "sender": "phone" if out else s["other"], "sender_name": None if out else (name or None),
            "recipients": s["other"] if out else "phone", "subject": None,
            "body": body[:5000], "labels": [], "bulk": False,
        }
    outgoing = addr.lower() == account.lower() or "\\Sent" in labels
    bulk = bool(msg.get("List-Unsubscribe")) or bool(re.search(r"no-?reply|notifications?@|mailer", addr, re.I))
    return {
        "source": "gmail", "account": account,
        "ext_id": meta.get("ext_id") or str(msg.get("Message-ID", "")) or f"{account}:{meta.get('uid')}",
        "thread": meta.get("thread"), "ts": ts,
        "direction": "out" if outgoing else "in",
        "sender": addr.lower(), "sender_name": name or None,
        "recipients": rcpts[:1000], "subject": str(msg.get("Subject", "") or "")[:500],
        "body": body, "labels": labels, "bulk": bulk,
    }


# --- IMAP ---------------------------------------------------------------------
def all_mail_folder(imap) -> str:
    typ, data = imap.list()
    for line in data or []:
        if line and b"\\All" in line:
            m = re.search(rb'"([^"]+)"\s*$', line) or re.search(rb"(\S+)\s*$", line)
            if m:
                return m.group(1).decode()
    return "[Gmail]/All Mail"


def login(address: str, password: str):
    imap = imaplib.IMAP4_SSL(HOST, timeout=60)
    imap.login(address, password.replace(" ", ""))
    return imap


def test_login(address: str, password: str) -> str | None:
    """None if the credentials work, else the error text."""
    try:
        imap = login(address, password)
        imap.logout()
        return None
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def _fetch(imap, uids: list[int]):
    typ, data = imap.uid("FETCH", ",".join(map(str, uids)), "(UID X-GM-MSGID X-GM-THRID X-GM-LABELS BODY.PEEK[])")
    if typ != "OK":
        raise RuntimeError(f"FETCH failed: {data}")
    for part in data:
        if isinstance(part, tuple) and len(part) == 2:
            yield parse_fetch_header(part[0]), part[1]


def sync_account(con, acct: dict, on_new=None) -> int:
    """Fetch new mail for one account. Returns number of new messages stored."""
    imap = login(acct["address"], acct["secret"])
    added = 0
    try:
        folder = all_mail_folder(imap)
        typ, data = imap.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            raise RuntimeError(f"cannot open {folder}: {data}")
        uv = int(re.search(rb"\d+", imap.response("UIDVALIDITY")[1][0]).group())
        if acct["uidvalidity"] and acct["uidvalidity"] != uv:
            # Mailbox was rebuilt by Google; start over (duplicates are ignored by X-GM-MSGID).
            con.execute("UPDATE accounts SET last_uid=0, backfill_done=0 WHERE id=?", (acct["id"],))
            acct = dict(acct, last_uid=0, backfill_done=0)

        if not acct["backfill_done"]:
            since = (dt.date.today() - dt.timedelta(days=BACKFILL_DAYS)).strftime("%d-%b-%Y")
            typ, data = imap.uid("SEARCH", None, "SINCE", since)
        else:
            typ, data = imap.uid("SEARCH", None, "UID", f"{acct['last_uid'] + 1}:*")
        uids = sorted((int(u) for u in (data[0] or b"").split() if int(u) > acct["last_uid"]), reverse=True)

        high = acct["last_uid"]
        for i in range(0, len(uids), BATCH):
            chunk = uids[i:i + BATCH]
            for meta, raw in _fetch(imap, chunk):
                try:
                    m = to_message(acct["address"], raw, meta)
                except Exception as e:
                    print(f"[gmail] parse failed uid={meta.get('uid')}: {e}", flush=True)
                    continue
                mid = db.insert_message(con, m)
                if mid:
                    added += 1
                    if on_new:
                        on_new(mid)
            con.commit()
            if acct["backfill_done"]:
                high = max(high, max(chunk))
                con.execute("UPDATE accounts SET last_uid=? WHERE id=?", (high, acct["id"]))
                con.commit()
        if uids:
            high = max(high, uids[0])
        con.execute("UPDATE accounts SET uidvalidity=?, last_uid=?, backfill_done=1, last_sync=?, last_error=NULL "
                    "WHERE id=?", (uv, high, time.time(), acct["id"]))
        con.commit()
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return added


def sync_all(con, on_new=None) -> dict:
    out = {}
    for acct in con.execute("SELECT * FROM accounts WHERE enabled=1 AND kind='gmail'").fetchall():
        acct = dict(acct)
        try:
            out[acct["address"]] = sync_account(con, acct, on_new)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:500]
            con.execute("UPDATE accounts SET last_error=?, last_sync=? WHERE id=?", (err, time.time(), acct["id"]))
            con.commit()
            out[acct["address"]] = err
    return out
