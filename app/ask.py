"""Ask a question in plain English; the local model searches, then answers from
what it found, citing message ids like [123]."""
import datetime as dt
import os

from . import db, llm, triage

ASK_URL = os.environ.get("ASK_LLM_URL") or None   # e.g. the 8B on :8081 for better answers

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "queries": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
        "sender": {"type": "string"},
        "source": {"type": "string", "enum": ["any", "gmail", "sms"]},
        "days": {"type": "integer"},
    },
    "required": ["queries", "sender", "source", "days"],
}

PLAN = """Turn a question about someone's own emails and texts into a search plan. JSON only.
queries: 1-4 short keyword searches (2-4 words each, no punctuation) that would match the
messages that answer it — include likely synonyms and company names.
sender: a person or company name if the question is about one, else "".
source: "sms" for texts, "gmail" for email, else "any".
days: how far back to look (7, 30, 90, 365) — 0 if no limit."""

ANSWER = """Answer the question using only the messages below, which are the user's own email and texts.
Be brief and specific (dates, amounts, names). Cite the messages you used as [id].
If they don't contain the answer, say so and mention what you did find."""


def ask(con, question: str, k: int = 8) -> dict:
    today = dt.datetime.now(triage.TZ).strftime("%A %Y-%m-%d")
    try:
        plan = llm.chat(PLAN, f"Today is {today}.\nQuestion: {question}", schema=PLAN_SCHEMA, max_tokens=200, url=ASK_URL)
    except llm.LLMError:
        plan = {"queries": [question], "sender": "", "source": "any", "days": 0}
    src = None if plan.get("source") in (None, "any") else plan["source"]
    days = plan.get("days") or None
    seen, hits = set(), []
    attempts = [(q, plan.get("sender") or None) for q in plan.get("queries") or []]
    attempts += [(question, None), ("", plan.get("sender") or None)]
    for q, sender in attempts:
        if not q and not sender:
            continue
        for r in db.search(con, q=q, sender=sender, source=src, days=days, limit=k, smart=True):
            if r["id"] not in seen:
                seen.add(r["id"]); hits.append(r)
        if len(hits) >= k:
            break
    hits = sorted(hits, key=lambda r: -r["ts"])[:k]
    if not hits:
        return {"answer": "I couldn't find any messages matching that.", "plan": plan, "messages": []}
    blocks = []
    for r in hits:
        full = db.get_message(con, r["id"])
        when = dt.datetime.fromtimestamp(r["ts"], triage.TZ).strftime("%Y-%m-%d %H:%M")
        who = r["sender_name"] or r["sender"]
        blocks.append(f"[{r['id']}] {when} {'text' if r['source']=='sms' else 'email'} "
                      f"{'to' if r['direction']=='out' else 'from'} {who}"
                      + (f" — {r['subject']}" if r.get("subject") else "")
                      + f"\n{(full['body'] or '')[:700]}")
    try:
        answer = llm.chat(ANSWER, f"Today is {today}.\n\n" + "\n\n".join(blocks) + f"\n\nQuestion: {question}",
                          max_tokens=400, temperature=0.2, url=ASK_URL)
    except llm.LLMError as e:
        answer = f"(local model unavailable: {e}) — here are the closest matches."
    return {"answer": answer, "plan": plan, "messages": hits}
