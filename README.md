<p align="center">
  <img src="assets/logo.png" alt="denevane logo" width="150">
</p>

<h1 align="center">denevane</h1>

<p align="center">
  <b>A personal agent with its own desk.</b><br>
  It chases invoices, writes your morning brief, watches pages and triages your inbox —
  and it asks before it acts. One Python file. Zero dependencies. No model required.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.9%2B-2f6fd0" alt="python">
  <img src="https://img.shields.io/badge/dependencies-0-2f6fd0" alt="zero dependencies">
  <img src="https://img.shields.io/badge/LLM-not%20required-2f6fd0" alt="no LLM required">
  <img src="https://img.shields.io/badge/license-Apache--2.0-0a2a5e" alt="license">
  <img src="https://img.shields.io/badge/selftest-36%2F36-2f6fd0" alt="selftest">
</p>

---

Personal agents that "have their own computer" are having a moment — and the
flagship takes a Node process, several Docker containers, PostgreSQL and a
paid model subscription to do it. **denevane takes the same pattern and
strips it to the floor**: the agent's computer is a folder on your disk (its
*desk*), its brain for the built-in jobs is plain deterministic code, and its
safety is not a model's judgement call — it is a policy file enforced by
code that cannot be talked out of it.

## Quickstart

```bash
git clone <this repo> && cd denevane

python3 denevane.py init                       # create ./desk
cp -r examples/desk/* desk/                    # optional: sample data
python3 denevane.py --date 2026-11-28 job morning-brief
cat desk/files/brief.md
```

No install step, no `pip`, no Docker, no API key. Python 3.9+ is enough.

## What it does

| Job | What happens |
|---|---|
| `job morning-brief` | Reads today's calendar, notes and invoices → writes a one-page `files/brief.md`: agenda, overdue invoices (with their handler), note highlights. |
| `job invoice-chase` | Finds overdue unpaid invoices → drafts a follow-up for each in `outbox/`, addressed per your rules → queues each *send* for your approval. |
| `job page-watch` | Hashes watched URLs/files → stays silent while nothing changes, reports only what changed. |
| `job inbox-triage` | Classifies `inbox/*.md` by rules + keywords, drafts replies only for messages that actually need one. |

```bash
python3 denevane.py rule add "invoices -> Anna"   # say it once…
python3 denevane.py job invoice-chase             # …it applies forever
python3 denevane.py approvals                     # a1: send followup-INV-001.md
python3 denevane.py approve a1                    # only now it is "sent"
```

![The gate in action](assets/terminal.png)

*Real output from the demo in [DEMO.md](DEMO.md): a draft is auto-written, the
send waits for a human, and a blocked action stays blocked.*

## The desk

```
desk/
├── inbox/        messages to triage
├── outbox/       drafts the agent wrote (not sent)
├── sent/         drafts a human approved — this is what "sent" means here
├── files/        brief.md, triage.md, outputs
├── notes/        your notes, read by the morning brief
├── calendar.json / invoices.json   your data (JSON or CSV invoices)
└── state/        rules.json · policy.json · schedule.json
                  approvals.json · journal.jsonl · runs/ · snapshots/
```

## Rules: say it once

```bash
python3 denevane.py rule add "invoices -> Anna"
python3 denevane.py rule list
python3 denevane.py rule forget r1
```

An `A -> B` rule routes anything matching `A` to `B` — invoice handlers in
briefs and chases, tags in triage. Every rule change is journaled with its
timestamp. There is no chat memory to drift or be prompt-injected away;
the rule is a line in a file you can read.

## The gate: deterministic, not a judgement call

Every action the agent can take is classified in `state/policy.json`:

| Class | Meaning |
|---|---|
| `auto` | runs immediately (read, draft, watch) |
| `ask` | waits in the approval queue until you `approve` it (send, delete) |
| `blocked` | **cannot run. There is no override flag.** (`pay` ships blocked) |

On top of that: a **daily action budget** counted from the journal
(`max_actions_per_day`), and a global `--dry-run` that simulates everything
and writes nothing but the journal. Deleting never destroys — files move to
`state/trash/`.

## Verified, not claimed

Every job run writes `state/runs/<timestamp>-<job>.json` with the desk's
before/after file hashes and counts, the actions taken, and the checks that
were actually evaluated — *the brief contains today's date; the drafts on
disk match the overdue set exactly; the snapshot hash equals the page's
current hash*. `denevane runs` shows each run as `verified`, `failed`, or
`simulated` (dry-run). If a check fails, the run says so.

![A real morning brief produced by the demo](assets/brief.png)

## Scheduling without a daemon

`state/schedule.json` holds `{job, every_hours, last_run}`. Run whatever is
due with `denevane run-due` (from cron, if you like), or loop in-process with
a hard iteration cap:

```bash
python3 denevane.py run-due --loop --interval 300 --max-iterations 12
```

## Architecture

![Architecture](assets/architecture.svg)

One file (`denevane.py`, ~35 KB) contains the CLI, the gate, the four jobs,
the scheduler and the run journal. State is plain JSON/JSONL in the desk —
grep-able, diff-able, back-up-able with `cp`.

## denevane vs. the heavyweight pattern

|  | The flagship pattern (nod by n8n) | denevane |
|---|---|---|
| Footprint | Node process + Docker containers (sandbox, Chromium, PostgreSQL) | 1 Python file, stdlib only |
| Model | Paid subscription / API key required | **Not required** — built-in jobs are deterministic |
| Safety check | A model's judgement (can be wrong, by its own docs) | `policy.json` enforced by code: auto / ask / blocked, budget, no override |
| Memory of your rules | Chat/app memory | `rules.json` — explicit, readable, journaled |
| Proof a job worked | Benchmarks on simulated sites | Per-run before/after hashes + evaluated checks → `verified` |
| "Sending" | Real accounts, real websites | Moves an approved draft to `sent/` (see honesty note) |
| License | Apache-2.0 | Apache-2.0 |

## Honesty note — what denevane is and is not

denevane is the **pattern, made safe and inspectable**: a working skeleton of
a personal agent with its own computer, its own rules and a real approval
gate, running entirely on your machine. It deliberately has **no real
connectors** — it does not log into your Gmail, your bank, or any website on
your behalf, and "sending" means an approved draft landing in `sent/` for
*your* connector (or you) to deliver. `page-watch` is the one job that can
touch the network, and only to fetch pages you explicitly registered with
`watch add`. If you wire real connectors in, the gate, the budget and the
journal are the parts designed to keep that safe — keep `pay` blocked.

## Demo & tests

- [DEMO.md](DEMO.md) — a full run with real numbers: rule → brief → chase →
  approve → blocked pay → page-watch change detection → verified run history.
- `python3 selftest.py` — 36 checks against throwaway desks (gate classes,
  budget stop, rule routing, watch silence/change, dry-run purity, scheduler).

## License

Apache License 2.0 — see [LICENSE](LICENSE).
