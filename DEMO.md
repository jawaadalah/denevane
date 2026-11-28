# Demo — a real run, with real numbers

This demo was executed against a scratch copy of the fixture desk in
[`examples/desk/`](examples/desk/) with `--date 2026-11-28` (the fixtures'
business date), so every step is reproducible:

```bash
cp -r examples/desk /tmp/my-desk
alias denevane="python3 denevane.py --desk /tmp/my-desk --date 2026-11-28"
```

Fixture facts: calendar has **2 events on 2026-11-28** (plus 1 on the 29th);
invoices are INV-001 (PT Sinar, 1,500,000, due 2026-11-20, unpaid),
INV-002 (due 2026-12-05, unpaid), INV-003 (due 2026-11-10, **paid**).

## 1. Say the rule once

```
$ denevane rule add "invoices -> Anna"
rule r1 saved: invoices -> Anna
```

## 2. Morning brief

```
$ denevane job morning-brief
job morning-brief: verified (2 events, 1 overdue)
```

`desk/files/brief.md` then contains the 2 events of the day and exactly one
overdue invoice — routed by the rule:

```
- INV-001: PT Sinar — 1500000 due 2026-11-20 (8 days overdue) — handler: Anna
```

INV-002 is not due yet; INV-003 is paid. Neither appears.

## 3. Invoice chase → approval → sent

```
$ denevane job invoice-chase
OK: draft written: outbox/followup-INV-001.md
ASK: action 'send' needs approval -> queued as a1. Run: approve a1
job invoice-chase: verified (1 overdue invoice(s) chased)

$ denevane approvals
a1: send {'file': 'followup-INV-001.md'} (queued 2026-11-28T04:45:11)

$ denevane approve a1
approved: a1 -> sent: outbox/followup-INV-001.md -> sent/followup-INV-001.md
```

The draft was addressed `To: Anna` — the rule from step 1, applied by the job.
Only **1** draft exists: the overdue set has exactly one member.

## 4. A blocked action stays blocked

```
$ denevane act pay --amount 500 --to Vendor
BLOCKED: action 'pay' is blocked by policy. No flag can override this.
exit=2
```

No payment record is written; the attempt is journaled as `blocked`.

## 5. Page watch: silent when same, loud when changed

```
$ denevane watch add price /tmp/my-desk/watched/page.html
$ denevane job page-watch     # run 1: first snapshot recorded
page-watch: CHANGED price
$ denevane job page-watch     # run 2: nothing changed
page-watch: no changes
$ sed -i 's/Price: 100/Price: 120/' watched/page.html
$ denevane job page-watch     # run 3
page-watch: CHANGED price
```

## 6. Inbox triage

```
$ denevane job inbox-triage
OK: draft written: outbox/reply-client-question.md
job inbox-triage: verified (2 message(s), 1 draft(s))
```

Of the 2 inbox notes, only `client-question.md` needs a reply (it asks a
question and mentions the invoice → tagged `finance`); the newsletter gets
no draft.

## 7. Every run is verified, not claimed

```
$ denevane runs
2026-11-28T04:45:11  invoice-chase   verified
2026-11-28T04:45:11  morning-brief   verified
2026-11-28T04:45:12  inbox-triage    verified
2026-11-28T04:45:12  page-watch      verified
2026-11-28T04:45:12  page-watch      verified
2026-11-28T04:45:12  page-watch      verified

$ denevane status
inbox=2 outbox=1 sent=1
rules: 1 | pending approvals: 0 | actions today: 3/50
```

Each run record (`state/runs/*.json`) holds before/after hashes and counts
plus the checks that were actually evaluated — e.g. the brief contains
today's date and the overdue invoice id, the drafts on disk match the
overdue set exactly.
