"""Import older Gmail history for one or all accounts, beyond the first-sync window.

    python -m app.backfill <address|all> <days>

Read-only on the mailbox (BODY.PEEK). Doesn't touch the account's sync cursor
(last_uid / backfill_done), so it can run alongside the normal poller. Messages
already stored are skipped before their bodies are downloaded. Imported mail is
history: triage's is_live() keeps it from notifying.

Long imports: run it detached and watch the log, e.g.
    setsid nohup python -m app.backfill all 365 > /data/backfill.log 2>&1 &
"""
import datetime as dt
import sys
import time

from . import db, gmail

HDR_BATCH = 500


def known_ids(con, account: str) -> set[str]:
    return {r[0] for r in con.execute(
        "SELECT ext_id FROM messages WHERE source='gmail' AND account=?", (account,))}


def backfill_account(con, acct: dict, days: int, log=print) -> int:
    imap = gmail.login(acct["address"], acct["secret"])
    added = 0
    try:
        folder = gmail.all_mail_folder(imap)
        typ, data = imap.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            raise RuntimeError(f"cannot open {folder}: {data}")
        since = (dt.date.today() - dt.timedelta(days=days)).strftime("%d-%b-%Y")
        typ, data = imap.uid("SEARCH", None, "SINCE", since)
        uids = sorted((int(u) for u in (data[0] or b"").split()), reverse=True)
        log(f"[backfill] {acct['address']}: {len(uids)} messages since {since}")

        # Cheap pass: which of these do we already have?
        have = known_ids(con, acct["address"])
        todo = []
        for i in range(0, len(uids), HDR_BATCH):
            chunk = uids[i:i + HDR_BATCH]
            typ, resp = imap.uid("FETCH", ",".join(map(str, chunk)), "(UID X-GM-MSGID)")
            for part in resp or []:
                hdr = part[0] if isinstance(part, tuple) else part
                if not isinstance(hdr, bytes):
                    continue
                meta = gmail.parse_fetch_header(hdr)
                if meta.get("uid") and meta.get("ext_id") not in have:
                    todo.append(meta["uid"])
        log(f"[backfill] {acct['address']}: {len(todo)} not stored yet")

        for i in range(0, len(todo), gmail.BATCH):
            chunk = todo[i:i + gmail.BATCH]
            for meta, raw in gmail._fetch(imap, chunk):
                try:
                    m = gmail.to_message(acct["address"], raw, meta)
                except Exception as e:
                    log(f"[backfill] parse failed uid={meta.get('uid')}: {e}")
                    continue
                if db.insert_message(con, m):
                    added += 1
            con.commit()
            log(f"[backfill] {acct['address']}: {min(i + gmail.BATCH, len(todo))}/{len(todo)} fetched, {added} added")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return added


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not argv[1].isdigit():
        print(__doc__)
        return 2
    who, days = argv[0], int(argv[1])
    con = db.connect()
    q = "SELECT * FROM accounts WHERE enabled=1 AND kind='gmail'"
    accts = [dict(a) for a in con.execute(q).fetchall()]
    if who != "all":
        accts = [a for a in accts if a["address"].lower() == who.lower()]
    if not accts:
        print(f"no enabled gmail account matches {who!r}")
        return 1
    t0 = time.time()
    for a in accts:
        try:
            n = backfill_account(con, a, days, log=lambda s: print(s, flush=True))
            print(f"[backfill] {a['address']}: done, {n} added", flush=True)
        except Exception as e:
            print(f"[backfill] {a['address']}: FAILED {type(e).__name__}: {e}", flush=True)
    print(f"[backfill] finished in {time.time() - t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
