# BookBot User Guide

A plain-English guide for the Forge Promo bookkeeper who reviews flagged transactions and watches BookBot's day-to-day work in QuickBooks Online.

## What BookBot does

BookBot is an automated bookkeeping assistant that reads incoming financial documents — vendor invoices forwarded to a shared Outlook mailbox, receipts dropped into a SharePoint folder, and CSV exports — and decides what each one should look like as a QuickBooks Online entry. For documents it is confident about, BookBot drafts a transaction (a bill, an expense, a journal-line) and either writes it directly to QBO or queues it for your approval. For anything ambiguous, high-value, or unusual, BookBot stops short of writing and sends the item to the exception review workflow so a human can decide.

The intent is not to replace bookkeeper judgment. It is to remove the rote keystrokes for the 70-to-80 percent of documents that are obviously routine (the same vendor, the same GL account, the same expected amount range, week after week) and concentrate your attention on the items that genuinely need a person to look at them. When BookBot is uncertain, it is designed to raise its hand rather than guess.

## Normal cycle behavior — what you should see day-to-day

BookBot wakes up five times a day, Monday through Friday: roughly 9:00, 11:00, 1:00, 3:00, and 5:00 Eastern. Each "cycle" runs for up to ninety minutes, processes whatever new documents have arrived since the last cycle, and then shuts itself off. There is no overnight processing and nothing runs on weekends — if a vendor invoice arrives at 7 p.m. on Friday, BookBot will see it at 9 a.m. Monday.

In QBO, you should expect to see new bills, expenses, or vendor credits appearing in small batches around the cycle times. Each entry that BookBot wrote will carry a memo line that includes the document source (for example, the email subject and sender, or the SharePoint filename) and an internal reference like `bb-cycle-<id>` so you can trace it back. If you sort recent transactions by Created date, the BookBot writes cluster around 9, 11, 1, 3, and 5 — they do not trickle in continuously.

Right now, BookBot is running in **dry-run mode**. That means the cycles still wake up, still pull incoming documents, and still log every decision it would have made — but it is not calling the AI model and it is not writing anything to QBO. This is deliberate: the system is being shaken out before go-live. While dry-run is on, you will not see new BookBot-authored entries in QBO. You will only see entries that you or another team member created manually. Jake will turn dry-run off in a coordinated cutover during go-live week.

## Exception-review workflow

When BookBot decides not to write a transaction itself, it routes the document into the exception queue. There are three reasons this happens, in priority order:

1. **The transaction is a journal entry.** Journal entries are always sent to a human, regardless of how confident BookBot was. The accounting impact of a JE is usually broader than a simple bill or expense, so the rule is intentionally strict.
2. **The amount is over the high-value threshold.** Anything above the configured high-value cutoff (currently five thousand dollars) requires human approval. This protects against a single bad classification creating a large misposting.
3. **BookBot's confidence is below threshold.** If the AI model's self-reported confidence in its own answer is below the configured cutoff (currently 0.85), the item is exceptioned with the model's stated reason attached.

Triaging a flagged item follows a consistent loop. Open the exception app, pick the oldest unresolved item, and read the three things BookBot gives you: the original document (rendered in the right pane), BookBot's draft of what the QBO entry would have looked like, and the reason it stopped (the rule that fired, plus the model's reasoning text). Most of the time you will be able to tell at a glance whether BookBot's draft was right.

If the draft is correct, click Approve. The exception app re-submits the entry into the QBO write queue and BookBot's next cycle will write it. If the draft is wrong, you have two options: Override (edit the proposed fields — vendor, account, amount, date, memo — and then Approve) or Reject (remove it from the queue and post the entry yourself in QBO directly). When you Override and Approve, BookBot stores the corrected version in its memory store, so the same vendor or document pattern is more likely to be handled correctly next time.

Re-submitting an item is not undoable through the exception app — once it goes back into the QBO write queue, it will be written on the next cycle. If you realize after the fact that you approved the wrong thing, void or delete the resulting transaction in QBO directly. BookBot is not currently set up to "un-write" an entry on its own.

## When to escalate to Jake

Most exceptions are routine bookkeeper decisions — pick the right account, fix a vendor name, confirm an amount. A few situations warrant a direct ping to Jake (jhebert@forgepromo.com) instead of working through the exception app on your own:

The first is anything that looks like a duplicate write. If you see two BookBot-authored entries in QBO for what is clearly the same source document, do not delete one yourself; flag it. Duplicate writes usually point to a queue-replay issue that Jake will want to investigate before more accumulate.

The second is the exception queue growing visibly faster than you can drain it — say, more than fifty unresolved items for two days running. That generally means the confidence threshold is mis-tuned for some new document pattern, and Jake will want to look at the model's reasoning logs rather than have you grind through items one by one.

The third is anything that smells like a security or vendor-fraud issue: an unfamiliar vendor with bank details that do not match prior payments, an amount that is suspicious for the vendor, or a document that BookBot accepted as legitimate but that you suspect was a phishing email. Treat these the way you would any other AP fraud signal — escalate, do not click Approve.

The fourth is any time you cannot tell why an item was flagged. If the "reason" field on an exception is empty, generic, or not in plain English, it is probably a code path Jake has not seen yet. Forward the item.

## FAQ

**There is a kill switch, right?**
Yes. There are two layers. The first is a feature flag called `bookbot.enable-auto-write` that controls whether BookBot writes to QBO at all; when this is off, every approved decision is still logged but nothing reaches QBO. The second is the dry-run mode described above, which short-circuits the whole pipeline before the AI model is even called. Jake can flip either of these in minutes from his laptop.

**What does dry-run mode actually look like to me?**
Day-to-day, the only visible effect is that no new BookBot-authored entries appear in QBO. The exception app may still show items because BookBot still routes them through the queue for visibility, but they are flagged as "dry-run" and approving them is a no-op until dry-run is turned off. While we are still in dry-run, treat the QBO ledger as if BookBot did not exist — keep posting routine entries by hand.

**How accurate is BookBot expected to be?**
The system is calibrated so that anything BookBot writes automatically should be correct at least 95 percent of the time, and anything it sends to exception should be correct (after your review) close to 100 percent of the time. The way it gets there is by being deliberately conservative: when in doubt, exception. If you find yourself routinely overriding BookBot's drafts in the same way ("it keeps coding this vendor to the wrong account"), tell Jake — that is exactly the kind of pattern the memory store should be learning, and a steady stream of corrections means something is wired up wrong.

**What happens if BookBot is broken on a given day?**
Cycles that fail mid-flight do not lose the documents — Service Bus holds the unprocessed items and the next scheduled cycle picks them up. If two consecutive cycles fail, Jake gets paged and will let you know whether to expect a backlog. Documents are never lost; they may just be late.

**How do I know which entries in QBO are from BookBot vs. from me?**
Every BookBot-authored entry has a memo line containing `bb-cycle-` followed by the cycle identifier and a reference to the source document. Manually-posted entries from your QBO session will not have that prefix. If you ever need to bulk-filter, search for `bb-cycle-` in the memo field.

## Where the bot's results show up

There are three places to look. The QuickBooks Online register is the source of truth for anything BookBot has actually written. The exception review app (the React UI maintained alongside the rest of the BookBot codebase) is where flagged items live until you triage them. And the cycle summary log line — useful if Jake is asking you "did the 1 p.m. cycle run?" — lives in the Application Insights workspace; you do not need to look at it day-to-day, but Jake can pull a screenshot if a question comes up.

For the technical side of how cycles run, what to do if something is broken, or how to monitor BookBot's health, see [Support Runbook](support-runbook.md) and [Monitoring Guide](monitoring-guide.md). For an overview of how the pieces fit together, see [Architecture](architecture.md).
