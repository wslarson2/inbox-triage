# inbox-triage (comms)

Scott's texts and Gmail in one searchable place on **ala-wai-server-farm**, with the
local Qwen model doing first-pass triage: what each message is, whether it matters,
and any **package, bill, appointment, deadline or task** inside it.
Deployed at `https://ala-wai-server-farm.<tailnet>.ts.net/comms/` (tailnet only).

Nothing leaves the server except: IMAP to Gmail, and (if you turn it on) one-line
ntfy notifications.

## How messages get in

| Source | How | Setup |
|---|---|---|
| Gmail (any number of accounts) | IMAP, `[Gmail]/All Mail`, read-only, every 3 min. First run pulls the last 90 days. | Setup tab → address + [app password](https://myaccount.google.com/apppasswords) (needs 2-Step Verification on that account). |
| Texts, live | Webhook `POST api/ingest/sms?token=…` | Point SMS Gateway for Android (or Tasker / any JSON POST) at the URL on the Setup tab. |
| Texts, history | SMS Backup+ mails each text into Gmail with `X-smssync-*` headers; the Gmail sync turns those back into texts. | Install SMS Backup+, back up to one of the connected Gmail accounts. |

## What the model does

Every new inbound message from the last 45 days goes to llama.cpp on the host
(`LLM_URL`, default the 4B on :8080). Bulk mail with nothing order/bill/date-like in
it skips the model entirely. Output per message: category, importance 0–3, a
one-line summary, and items. Tracking numbers come from regexes (UPS, USPS, FedEx,
Amazon), never from the model; a later "delivered" mail closes the package.

## Getting things out

| Endpoint | What |
|---|---|
| `GET api/search?q=&source=sms\|gmail&sender=&days=` | Full-text search (SQLite FTS5) |
| `GET api/message/<id>`, `GET api/thread/<id>` | One message / its conversation |
| `GET api/digest?days=3` | Open items + important recent messages |
| `GET api/ask?q=…` | Local model plans a search, reads hits, answers with `[id]` citations |
| `GET api/items?status=open&kind=package` | Tracked items; `POST api/items/<id>` `{"status":"done"}` |
| `GET calendar.ics?token=…` | Dated items as a calendar (subscribe with ICSx⁵), alarm the day before |
| `GET docs`, `GET openapi.json` | API docs — also usable as an Open WebUI tool server |

## Testing

- Local: `pip install -r requirements.txt pytest && pytest`
- On the server, via ala-wai-deploy's **app-exec**: `python -m app.cli llm`,
  `python -m app.cli classify "UPS 1Z999AA10123456784 arrives Friday"`,
  `python -m app.cli status`, `python -m app.cli ask "when is the HECO bill due"`

## Also

- A Claude connector (MCP) lets Claude search messages and items directly; it lives in its own repo.
- Rules and the local model are measured with evals that replay real mail against Claude's answers
  (false alarms, missed bills, importance within one level).
