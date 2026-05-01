# BookBot Demo — Stakeholder Walk-Through

A self-contained local demo of the BookBot exception review UI.
No Azure subscription, no API keys, no internet connection required.

---

## Starting the server

```bash
cd demo
./run_demo.sh          # Linux / macOS / WSL
# — or —
python server.py       # Windows (run from the demo\ folder)
```

Then open **http://localhost:7072** in your browser.

The server patches the React app at runtime to point at `localhost:7072` instead
of the production Azure Function App — no source files are modified.

---

## Demo narrative (3 PM stakeholder walk-through)

### Opening (1 min)

> "This is BookBot — our AI bookkeeping agent for Forge Promo.
> Every time a vendor invoice or receipt lands in our shared inbox,
> BookBot reads it with Claude, maps it to a QuickBooks vendor and expense
> account, and either posts it automatically or — when it isn't sure —
> routes it here for a 30-second human review."

Point at the **summary bar**:
- **Pending Review**: 6 exceptions waiting
- **Urgent (>2hrs)**: 2 items blinking red
- **Total Value**: ~$9k in pending transactions

---

### Exception 1 — High-value Stouse bill (show approving the easy one)

Click **Stouse LLC** ($4,800).

> "BookBot is 71% confident this is correct — it matched the vendor, found no
> duplicate invoice, and picked the right expense account.  It only flagged it
> because our policy requires a human eye on anything over $2,500."

Point at **BookBot Reasoning** panel:

> "You can see exactly what it checked: vendor match, duplicate scan, account
> mapping.  Full audit trail, no black box."

Click **Approve**.  Watch the row disappear and the queue shrink.

> "That just queued a Bill in QuickBooks.  Normally that would have sat in
> someone's email for a day."

---

### Exception 2 — 4imprint PO mismatch (show the correction flow)

Click **4imprint Inc.** ($2,180).

> "Here BookBot flagged a PO discrepancy — the approved PO was for $1,950
> but the invoice came in at $2,180.  It correctly refused to auto-post."

Type a correction note, e.g.:
> `4imprint confirmed $230 rush charge for client delivery deadline. OK to approve.`

Click **Correct & Submit**.

> "BookBot will post the bill with your note attached as a memo — the QBO
> entry has a full paper trail back to this review."

---

### Exception 3 — Delta Air Lines unknown vendor (show rejection)

Click **Delta Air Lines** ($342).

> "This one has no QBO vendor record at all.  BookBot guessed Travel &
> Entertainment, but it can't confirm the business purpose from the receipt alone."

Click **Reject**.

> "Rejected — it goes back to whoever submitted it for more context.
> BookBot never silently posts something it doesn't understand."

---

### Closing talking points (2 min)

**Cost & scale**

- Event-driven, serverless architecture: the entire pipeline runs on
  Azure Functions + Blob Storage.  **Zero idle cost** — compute only runs
  when a document arrives.
- At Forge Promo's current invoice volume (~200/month), estimated Azure
  compute cost: **< $15/month**.
- Claude API cost per invoice: ~$0.02–0.05 depending on document length.

**Time savings**

- Current manual process: ~8 min per invoice (open email, find vendor in QBO,
  code expense, enter bill).
- BookBot auto-posts roughly 70–80% of invoices without human review in
  < 30 seconds each.
- Human review queue: 20–30% of volume, taking ~45 seconds per exception.
- Estimated monthly time saving: **12–15 hours** of AP work per month.

**What's next**

1. Connect live Azure Blob Storage trigger to the real AP inbox
2. Wire the QBO OAuth token for live posting
3. Add a Slack notification when urgent exceptions arrive
4. Expand vendor training data to push auto-post rate toward 85%+

---

## What happens when you Approve / Correct / Reject

| Action | What BookBot does |
|--------|-------------------|
| **Approve** | Marks the exception resolved; queues the exact QBO payload shown in the detail panel for posting via the QBO API. |
| **Correct & Submit** | Same as Approve, but attaches your correction notes as a QBO memo and logs the human override for audit. |
| **Reject** | Removes the exception from the queue; flags the source document for re-submission with additional context. |

In this demo, all three actions log to the server console and return
`{"ok": true, "qbo_queued": true/false}` — no actual QBO write occurs.

---

## Resetting the demo

Stop the server (`Ctrl+C`) and restart it.  All 6 exceptions reload fresh.

---

## Troubleshooting

| Problem | Fix |
|---------|-----|
| `port already in use` | `lsof -ti:7072 \| xargs kill` then restart |
| Browser shows Azure URL errors | Make sure you opened `http://localhost:7072` (not the index.html file directly) |
| `ModuleNotFoundError: fastapi` | Server auto-falls back to stdlib — no action needed |
| Windows: `./run_demo.sh` not found | Run `python server.py` from the `demo\` folder instead |
