#!/usr/bin/env python3
"""denevane — a personal agent with its own desk.

A zero-dependency, local-first take on the "personal agent with its own
computer" pattern. The agent's computer is a plain folder (the *desk*).
Everything the agent does happens inside that folder and is written to a
journal. Nothing leaves the desk: "sending" means moving an approved draft
from outbox/ to sent/.

Safety is deterministic, not a model's judgement:
  * policy.json classifies every action as auto / ask / blocked.
  * blocked actions cannot run — there is no override flag.
  * ask actions wait in an approval queue until a human approves them.
  * a daily action budget is counted from the journal and enforced.

Jobs are named, concrete and deterministic (no LLM required):
morning-brief, invoice-chase, page-watch, inbox-triage.
Every job run records before/after state hashes and self-checks, so a run
is *verified*, not merely claimed.
"""

import argparse
import hashlib
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.request import urlopen

VERSION = "1.0.0"

DESK_DIRS = ["inbox", "outbox", "sent", "files", "notes",
             "state", "state/runs", "state/snapshots", "state/trash"]

DEFAULT_POLICY = {
    "actions": {
        "read": "auto",
        "draft": "auto",
        "watch": "auto",
        "send": "ask",
        "delete": "ask",
        "pay": "ask",
    },
    "blocked_actions": ["pay"],
    "max_actions_per_day": 50,
    "dry_run": False,
}

DEFAULT_SCHEDULE = [
    {"job": "morning-brief", "every_hours": 24, "last_run": None},
    {"job": "page-watch", "every_hours": 6, "last_run": None},
    {"job": "invoice-chase", "every_hours": 24, "last_run": None},
    {"job": "inbox-triage", "every_hours": 12, "last_run": None},
]

JOBS = ["morning-brief", "invoice-chase", "page-watch", "inbox-triage"]

TRIAGE_KEYWORDS = {
    "urgent": ["urgent", "asap", "segera", "penting", "deadline"],
    "finance": ["invoice", "tagihan", "payment", "pembayaran", "receipt"],
    "schedule": ["meeting", "call", "jadwal", "rapat", "appointment"],
}
REPLY_HINTS = ["please reply", "mohon dibalas", "tolong balas",
               "please respond", "let me know", "?"]


# --------------------------------------------------------------------------
# small helpers

def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return default
    return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")


def now_dt() -> datetime:
    return datetime.now().replace(microsecond=0)


def now_iso() -> str:
    return now_dt().isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# desk context

class Ctx:
    def __init__(self, desk: Path, dry_run: bool = False, date_override=None):
        self.desk = Path(desk)
        self.dry = dry_run
        self.today = date_override or date.today()
        self.planned = []          # dry-run planned writes
        self.actions_done = []     # gated actions executed this invocation

    # -- paths -------------------------------------------------------------
    @property
    def state(self) -> Path:
        return self.desk / "state"

    def p(self, *parts) -> Path:
        return self.desk.joinpath(*parts)

    # -- setup ---------------------------------------------------------------
    def ensure(self) -> None:
        for d in DESK_DIRS:
            self.p(d).mkdir(parents=True, exist_ok=True)
        if not (self.state / "policy.json").exists():
            save_json(self.state / "policy.json", DEFAULT_POLICY)
        if not (self.state / "rules.json").exists():
            save_json(self.state / "rules.json", {"rules": []})
        if not (self.state / "schedule.json").exists():
            save_json(self.state / "schedule.json", DEFAULT_SCHEDULE)
        if not (self.state / "approvals.json").exists():
            save_json(self.state / "approvals.json", [])
        if not (self.state / "watch.json").exists():
            save_json(self.state / "watch.json", [])
        if not (self.state / "journal.jsonl").exists():
            (self.state / "journal.jsonl").touch()

    # -- config ----------------------------------------------------------------
    def policy(self) -> dict:
        pol = load_json(self.state / "policy.json", dict(DEFAULT_POLICY))
        merged = dict(DEFAULT_POLICY)
        merged.update(pol)
        acts = dict(DEFAULT_POLICY["actions"])
        acts.update(pol.get("actions", {}))
        merged["actions"] = acts
        return merged

    def rules(self) -> list:
        return load_json(self.state / "rules.json", {"rules": []}).get("rules", [])

    # -- journal ---------------------------------------------------------------
    def journal(self, event: dict) -> None:
        entry = {"ts": now_iso(), **event}
        if self.dry:
            entry["dry_run"] = True
        # the journal is the one thing even a dry run may append to
        with open(self.state / "journal.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def journal_entries(self) -> list:
        out = []
        path = self.state / "journal.jsonl"
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        return out

    def actions_today(self) -> int:
        # the budget is a real-world daily limit: count by journal date,
        # independent of the --date business-date override used by jobs
        today = date.today().isoformat()
        n = 0
        for e in self.journal_entries():
            if e.get("type") == "action" and not e.get("dry_run"):
                if str(e.get("ts", "")).startswith(today):
                    n += 1
        return n

    # -- dry-run aware writes ----------------------------------------------------
    def write(self, path: Path, text: str) -> None:
        if self.dry:
            self.planned.append(f"write {path.relative_to(self.desk)}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def move(self, src: Path, dst: Path) -> None:
        if self.dry:
            self.planned.append(
                f"move {src.relative_to(self.desk)} -> {dst.relative_to(self.desk)}")
            return
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.replace(dst)


# --------------------------------------------------------------------------
# the deterministic gate

def classify(policy: dict, action: str) -> str:
    """Return auto / ask / blocked. blocked wins over everything."""
    if action in policy.get("blocked_actions", []):
        return "blocked"
    return policy.get("actions", {}).get(action, "ask")


def budget_left(ctx: Ctx, policy: dict) -> int:
    return int(policy.get("max_actions_per_day", 50)) - ctx.actions_today()


def execute_action(ctx: Ctx, action: str, payload: dict) -> str:
    """Perform a gated action inside the desk. Returns a human summary."""
    desk = ctx.desk
    if action == "draft":
        name = payload.get("name", "draft.md")
        text = payload.get("text", "")
        header = ""
        if payload.get("to"):
            header = f"To: {payload['to']}\n\n"
        ctx.write(desk / "outbox" / name, header + text)
        summary = f"draft written: outbox/{name}"
    elif action == "send":
        name = payload.get("file", "")
        src, dst = desk / "outbox" / name, desk / "sent" / name
        if not ctx.dry and not src.exists():
            raise FileNotFoundError(f"draft not found: outbox/{name}")
        ctx.move(src, dst)
        summary = f"sent: outbox/{name} -> sent/{name}"
    elif action == "delete":
        rel = payload.get("path", "")
        src = (desk / rel).resolve()
        if not str(src).startswith(str(desk.resolve())):
            raise ValueError("delete path escapes the desk")
        dst = desk / "state" / "trash" / Path(rel).name
        if not ctx.dry and not src.exists():
            raise FileNotFoundError(f"file not found: {rel}")
        ctx.move(src, dst)
        summary = f"deleted (to trash): {rel}"
    elif action == "pay":
        rec = {"ts": now_iso(), "amount": payload.get("amount"),
               "to": payload.get("to", "")}
        if not ctx.dry:
            with open(desk / "files" / "payments.jsonl", "a",
                      encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
        else:
            ctx.planned.append(f"pay {rec['amount']} -> {rec['to']}")
        summary = f"payment recorded: {rec['amount']} -> {rec['to']}"
    else:
        raise ValueError(f"unknown action: {action}")

    ctx.actions_done.append(action)
    ctx.journal({"type": "action", "action": action,
                 "detail": summary, "payload": payload})
    return summary


def request_action(ctx: Ctx, action: str, payload: dict) -> int:
    """Route an action through the gate. Returns a process exit code."""
    policy = ctx.policy()
    cls = classify(policy, action)
    if cls == "blocked":
        ctx.journal({"type": "blocked", "action": action, "payload": payload})
        print(f"BLOCKED: action '{action}' is blocked by policy. "
              f"No flag can override this.", file=sys.stderr)
        return 2
    if budget_left(ctx, policy) <= 0:
        ctx.journal({"type": "budget_exceeded", "action": action})
        print(f"BUDGET: daily action budget "
              f"({policy.get('max_actions_per_day')}) is exhausted.",
              file=sys.stderr)
        return 2
    if cls == "ask" and not ctx.dry:
        approvals = load_json(ctx.state / "approvals.json", [])
        aid = f"a{len(approvals) + 1}"
        while any(a["id"] == aid for a in approvals):
            aid = f"a{int(aid[1:]) + 1}"
        approvals.append({"id": aid, "ts": now_iso(), "action": action,
                          "payload": payload, "status": "pending"})
        save_json(ctx.state / "approvals.json", approvals)
        ctx.journal({"type": "approval_requested", "id": aid,
                     "action": action, "payload": payload})
        print(f"ASK: action '{action}' needs approval -> queued as {aid}. "
              f"Run: approve {aid}")
        return 0
    # auto (or dry-run simulation of any non-blocked action)
    try:
        summary = execute_action(ctx, action, payload)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    tag = "DRY-RUN " if ctx.dry else ""
    print(f"{tag}OK: {summary}")
    return 0


# --------------------------------------------------------------------------
# rules (say it once, it applies forever)

def route_target(rules: list, *texts: str):
    """First rule whose left side appears in any text wins."""
    hay = " ".join(t.lower() for t in texts if t)
    for r in rules:
        if r.get("match", "").lower() in hay:
            return r.get("target")
    return None


def cmd_rule(ctx: Ctx, args) -> int:
    rules_file = ctx.state / "rules.json"
    data = load_json(rules_file, {"rules": []})
    if args.rule_cmd == "add":
        text = args.text
        if "->" not in text:
            print("ERROR: rule must look like \"invoices -> Anna\"",
                  file=sys.stderr)
            return 2
        left, right = (s.strip() for s in text.split("->", 1))
        rid = f"r{len(data['rules']) + 1}"
        while any(r["id"] == rid for r in data["rules"]):
            rid = f"r{int(rid[1:]) + 1}"
        rule = {"id": rid, "text": text, "match": left, "target": right,
                "created": now_iso()}
        if not ctx.dry:
            data["rules"].append(rule)
            save_json(rules_file, data)
        ctx.journal({"type": "rule_add", "rule": rule})
        print(f"rule {rid} saved: {left} -> {right}")
        return 0
    if args.rule_cmd == "list":
        if not data["rules"]:
            print("(no rules yet — add one: rule add \"invoices -> <handler>\")")
        for r in data["rules"]:
            print(f"{r['id']}: {r['match']} -> {r['target']} "
                  f"(since {r.get('created', '?')})")
        return 0
    if args.rule_cmd == "forget":
        key = args.key
        kept = [r for r in data["rules"]
                if r["id"] != key and r["text"] != key]
        if len(kept) == len(data["rules"]):
            print(f"ERROR: no rule matches '{key}'", file=sys.stderr)
            return 2
        if not ctx.dry:
            data["rules"] = kept
            save_json(rules_file, data)
        ctx.journal({"type": "rule_forget", "key": key})
        print(f"rule forgotten: {key}")
        return 0
    return 2


# --------------------------------------------------------------------------
# approvals

def cmd_approvals(ctx: Ctx, args) -> int:
    approvals = load_json(ctx.state / "approvals.json", [])
    pending = [a for a in approvals if a["status"] == "pending"]
    if args.cmd == "approvals":
        if not pending:
            print("(no pending approvals)")
        for a in pending:
            print(f"{a['id']}: {a['action']} {a['payload']} "
                  f"(queued {a['ts']})")
        return 0
    target = next((a for a in approvals if a["id"] == args.id), None)
    if target is None or target["status"] != "pending":
        print(f"ERROR: no pending approval '{args.id}'", file=sys.stderr)
        return 2
    if args.cmd == "reject":
        target["status"] = "rejected"
        target["decided"] = now_iso()
        if not ctx.dry:
            save_json(ctx.state / "approvals.json", approvals)
        ctx.journal({"type": "approval_decision", "id": args.id,
                     "decision": "rejected"})
        print(f"rejected: {args.id} ({target['action']}) — nothing was sent")
        return 0
    # approve -> execute the queued action (budget still enforced)
    policy = ctx.policy()
    if budget_left(ctx, policy) <= 0:
        print("BUDGET: daily action budget exhausted; cannot approve now.",
              file=sys.stderr)
        return 2
    try:
        summary = execute_action(ctx, target["action"], target["payload"])
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    target["status"] = "approved"
    target["decided"] = now_iso()
    if not ctx.dry:
        save_json(ctx.state / "approvals.json", approvals)
    ctx.journal({"type": "approval_decision", "id": args.id,
                 "decision": "approved"})
    print(f"approved: {args.id} -> {summary}")
    return 0


# --------------------------------------------------------------------------
# desk data accessors

def load_invoices(ctx: Ctx) -> list:
    path = ctx.p("invoices.json")
    if path.exists():
        data = load_json(path, [])
        return data if isinstance(data, list) else data.get("invoices", [])
    csv_path = ctx.p("invoices.csv")
    if csv_path.exists():
        import csv
        with open(csv_path, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    return []


def load_calendar(ctx: Ctx) -> list:
    data = load_json(ctx.p("calendar.json"), [])
    return data if isinstance(data, list) else data.get("events", [])


def overdue_invoices(ctx: Ctx) -> list:
    out = []
    for inv in load_invoices(ctx):
        if str(inv.get("status", "")).lower() == "paid":
            continue
        try:
            due = date.fromisoformat(str(inv.get("due", ""))[:10])
        except ValueError:
            continue
        if due < ctx.today:
            out.append(inv)
    return out


# --------------------------------------------------------------------------
# jobs

def job_morning_brief(ctx: Ctx) -> dict:
    today = ctx.today
    events = [e for e in load_calendar(ctx)
              if str(e.get("date", ""))[:10] == today.isoformat()]
    overdue = overdue_invoices(ctx)
    rules = ctx.rules()
    notes = []
    notes_dir = ctx.p("notes")
    if notes_dir.exists():
        for f in sorted(notes_dir.glob("*.md")):
            first = next((ln.strip() for ln in
                          f.read_text(encoding="utf-8").splitlines()
                          if ln.strip()), "")
            notes.append((f.name, first.lstrip("# ").strip()))

    lines = [f"# Morning Brief — {today.isoformat()} "
             f"({today.strftime('%A')})", ""]
    lines.append("## Today's agenda")
    if events:
        for e in events:
            with_ = f" with {e['with']}" if e.get("with") else ""
            lines.append(f"- {e.get('time', '')} {e.get('title', '')}{with_}")
    else:
        lines.append("- (nothing scheduled)")
    lines.append("")
    lines.append("## Invoices overdue")
    if overdue:
        for inv in overdue:
            handler = route_target(rules, "invoices",
                                   str(inv.get("category", "")),
                                   str(inv.get("client", ""))) \
                or inv.get("handler") or "unassigned"
            due = date.fromisoformat(str(inv["due"])[:10])
            lines.append(f"- {inv.get('id')}: {inv.get('client')} — "
                         f"{inv.get('amount')} due {inv.get('due')} "
                         f"({(today - due).days} days overdue) — "
                         f"handler: {handler}")
    else:
        lines.append("- (none)")
    lines.append("")
    lines.append("## Notes")
    if notes:
        for name, first in notes:
            lines.append(f"- {name}: {first}")
    else:
        lines.append("- (no notes)")
    lines.append("")
    brief = "\n".join(lines)
    ctx.write(ctx.p("files", "brief.md"), brief)

    checks = [{"name": "brief contains today's date",
               "ok": today.isoformat() in brief},
              {"name": "brief lists today's events",
               "ok": all(e.get("title", "") in brief for e in events)},
              {"name": "brief lists overdue invoices",
               "ok": all(str(i.get("id")) in brief for i in overdue)}]
    if not ctx.dry:
        checks.append({"name": "brief file written",
                       "ok": ctx.p("files", "brief.md").exists()})
    return {"actions": [], "checks": checks,
            "notes": [f"{len(events)} events, {len(overdue)} overdue"]}


def job_invoice_chase(ctx: Ctx) -> dict:
    rules = ctx.rules()
    overdue = overdue_invoices(ctx)
    actions, drafted = [], []
    for inv in overdue:
        handler = route_target(rules, "invoices",
                               str(inv.get("category", "")),
                               str(inv.get("client", ""))) \
            or inv.get("handler") or "unassigned"
        name = f"followup-{inv.get('id')}.md"
        body = (f"Subject: Payment follow-up {inv.get('id')}\n\n"
                f"Hello {inv.get('client')},\n\n"
                f"Invoice {inv.get('id')} of {inv.get('amount')} was due "
                f"{inv.get('due')} and is still unpaid. "
                f"Could you please arrange payment?\n\n"
                f"(draft routed to {handler} by denevane rules)")
        rc = request_action(ctx, "draft",
                            {"name": name, "text": body, "to": handler})
        if rc == 0:
            drafted.append(name)
            actions.append(f"draft {name} -> {handler}")
            # sending is an 'ask' action: queue it for a human
            request_action(ctx, "send", {"file": name})
    expected = {f"followup-{i.get('id')}.md" for i in overdue}
    if ctx.dry:
        checks = [{"name": "planned drafts match overdue set",
                   "ok": set(drafted) == expected}]
    else:
        on_disk = {p.name for p in ctx.p("outbox").glob("followup-*.md")}
        pend = [a for a in load_json(ctx.state / "approvals.json", [])
                if a["status"] == "pending" and a["action"] == "send"]
        checks = [{"name": "drafts exist for every overdue invoice",
                   "ok": expected <= on_disk},
                  {"name": "every draft awaits a send approval",
                   "ok": len(pend) >= len(expected)}]
    return {"actions": actions, "checks": checks,
            "notes": [f"{len(overdue)} overdue invoice(s) chased"]}


def fetch_source(source: str, desk: Path) -> bytes:
    if source.startswith(("http://", "https://")):
        with urlopen(source, timeout=10) as resp:  # nosec - user's own target
            return resp.read()
    if source.startswith("file://"):
        return Path(source[7:]).read_bytes()
    path = Path(source)
    if not path.is_absolute():
        path = desk / source
    return path.read_bytes()


def job_page_watch(ctx: Ctx) -> dict:
    targets = load_json(ctx.state / "watch.json", [])
    changed, checks = [], []
    for t in targets:
        name, source = t["name"], t["source"]
        try:
            digest = sha_bytes(fetch_source(source, ctx.desk))
        except OSError as exc:
            checks.append({"name": f"fetch {name}", "ok": False})
            print(f"page-watch: ERROR fetching {name}: {exc}")
            continue
        snap_path = ctx.state / "snapshots" / f"{name}.json"
        prev = load_json(snap_path, None)
        is_change = prev is None or prev.get("hash") != digest
        if is_change:
            changed.append(name)
            if not ctx.dry:
                save_json(snap_path, {"hash": digest, "source": source,
                                      "checked_at": now_iso()})
            else:
                ctx.planned.append(f"snapshot {name}")
        checks.append({"name": f"snapshot current for {name}",
                       "ok": True if ctx.dry else
                       load_json(snap_path, {}).get("hash") == digest})
    if changed:
        for name in changed:
            print(f"page-watch: CHANGED {name}")
    else:
        print("page-watch: no changes")
    return {"actions": [], "checks": checks,
            "notes": [f"{len(changed)} changed, "
                      f"{len(targets) - len(changed)} unchanged"]}


def job_inbox_triage(ctx: Ctx) -> dict:
    rules = ctx.rules()
    inbox = ctx.p("inbox")
    rows, drafted = [], []
    files = sorted(inbox.glob("*.md")) if inbox.exists() else []
    for f in files:
        text = f.read_text(encoding="utf-8")
        low = text.lower()
        tags = [tag for tag, kws in TRIAGE_KEYWORDS.items()
                if any(k in low for k in kws)]
        routed = route_target(rules, text, f.name)
        if routed:
            tags.append(f"rule->{routed}")
        needs_reply = any(h in low for h in REPLY_HINTS)
        draft_name = ""
        if needs_reply:
            draft_name = f"reply-{f.stem}.md"
            first = next((ln.strip() for ln in text.splitlines()
                          if ln.strip()), f.name)
            body = (f"Subject: Re: {first}\n\n"
                    f"Thanks for your message. "
                    f"[draft by denevane — review before sending]\n")
            rc = request_action(ctx, "draft",
                                {"name": draft_name, "text": body,
                                 "to": routed or ""})
            if rc == 0:
                drafted.append(draft_name)
        rows.append({"file": f.name, "tags": tags,
                     "needs_reply": needs_reply, "draft": draft_name})
    lines = [f"# Inbox Triage — {ctx.today.isoformat()}", ""]
    for r in rows:
        lines.append(f"- {r['file']}: tags={','.join(r['tags']) or '-'} "
                     f"needs_reply={r['needs_reply']} "
                     f"draft={r['draft'] or '-'}")
    ctx.write(ctx.p("files", "triage.md"), "\n".join(lines) + "\n")
    expected = {f"reply-{f.stem}.md" for f in files
                if any(h in f.read_text(encoding="utf-8").lower()
                       for h in REPLY_HINTS)}
    if ctx.dry:
        checks = [{"name": "planned reply drafts match needs-reply set",
                   "ok": set(drafted) == expected}]
    else:
        on_disk = {p.name for p in ctx.p("outbox").glob("reply-*.md")}
        checks = [{"name": "reply drafts match needs-reply set",
                   "ok": expected <= on_disk},
                  {"name": "triage summary written",
                   "ok": ctx.p("files", "triage.md").exists()}]
    return {"actions": [f"draft {d}" for d in drafted], "checks": checks,
            "notes": [f"{len(rows)} message(s), {len(drafted)} draft(s)"]}


JOB_FUNCS = {
    "morning-brief": job_morning_brief,
    "invoice-chase": job_invoice_chase,
    "page-watch": job_page_watch,
    "inbox-triage": job_inbox_triage,
}


# --------------------------------------------------------------------------
# run journal (verified, not claimed)

def state_snapshot(ctx: Ctx) -> dict:
    snap = {"counts": {}, "hashes": {}}
    for d in ["inbox", "outbox", "sent"]:
        p = ctx.p(d)
        snap["counts"][d] = len(list(p.glob("*"))) if p.exists() else 0
    for rel in ["calendar.json", "invoices.json", "state/rules.json"]:
        p = ctx.p(rel)
        if p.exists():
            snap["hashes"][rel] = sha_file(p)
    return snap


def run_job(ctx: Ctx, job: str) -> int:
    if job not in JOB_FUNCS:
        print(f"ERROR: unknown job '{job}'. Known: {', '.join(JOBS)}",
              file=sys.stderr)
        return 2
    before = state_snapshot(ctx)
    result = JOB_FUNCS[job](ctx)
    after = state_snapshot(ctx)
    checks = result.get("checks", [])
    if ctx.dry:
        status = "simulated"
    else:
        status = "verified" if all(c["ok"] for c in checks) else "failed"
    ts = now_dt().strftime("%Y%m%dT%H%M%S")
    run_file = ctx.state / "runs" / f"{ts}-{job}.json"
    n = 2
    while run_file.exists():
        run_file = ctx.state / "runs" / f"{ts}-{job}-{n}.json"
        n += 1
    record = {"ts": now_iso(), "job": job, "dry_run": ctx.dry,
              "status": status, "before": before, "after": after,
              "actions": result.get("actions", []),
              "planned": ctx.planned, "checks": checks,
              "notes": result.get("notes", [])}
    save_json(run_file, record)
    ctx.journal({"type": "job_run", "job": job, "status": status,
                 "run_file": run_file.name})
    print(f"job {job}: {status} "
          f"({'; '.join(result.get('notes', []))})")
    return 0 if status != "failed" else 1


def cmd_runs(ctx: Ctx, args) -> int:
    runs_dir = ctx.state / "runs"
    files = sorted(runs_dir.glob("*.json")) if runs_dir.exists() else []
    if not files:
        print("(no runs yet)")
        return 0
    for f in files:
        r = load_json(f, {})
        dry = " dry-run" if r.get("dry_run") else ""
        print(f"{r.get('ts', '?')}  {r.get('job', '?'):14s}  "
              f"{r.get('status', '?')}{dry}")
    return 0


# --------------------------------------------------------------------------
# scheduler (no daemon; run-due, optional bounded loop)

def cmd_run_due(ctx: Ctx, args) -> int:
    import time as _time
    iterations = args.max_iterations if args.loop else 1
    for i in range(iterations):
        schedule = load_json(ctx.state / "schedule.json", DEFAULT_SCHEDULE)
        now = now_dt()
        ran = []
        for entry in schedule:
            last = entry.get("last_run")
            due = True
            if last:
                try:
                    last_dt = datetime.fromisoformat(last)
                    due = now >= last_dt + timedelta(
                        hours=float(entry.get("every_hours", 24)))
                except ValueError:
                    due = True
            if due:
                run_job(ctx, entry["job"])
                entry["last_run"] = now_iso()
                ran.append(entry["job"])
        if not ctx.dry:
            save_json(ctx.state / "schedule.json", schedule)
        if not ran:
            print("run-due: nothing due")
        if args.loop and i < iterations - 1:
            _time.sleep(args.interval)
    return 0


# --------------------------------------------------------------------------
# misc commands

def cmd_init(ctx: Ctx, args) -> int:
    ctx.ensure()
    ctx.journal({"type": "init", "desk": str(ctx.desk)})
    print(f"desk ready at {ctx.desk} "
          f"(inbox/ outbox/ sent/ files/ notes/ state/)")
    print("policy: send/delete/pay = ask, pay also blocked by default; "
          "edit state/policy.json to change — blocked has no override.")
    return 0


def cmd_status(ctx: Ctx, args) -> int:
    ctx.ensure()
    snap = state_snapshot(ctx)
    pend = [a for a in load_json(ctx.state / "approvals.json", [])
            if a["status"] == "pending"]
    pol = ctx.policy()
    print(f"desk: {ctx.desk}")
    print(f"inbox={snap['counts']['inbox']} outbox={snap['counts']['outbox']} "
          f"sent={snap['counts']['sent']}")
    print(f"rules: {len(ctx.rules())} | pending approvals: {len(pend)} | "
          f"actions today: {ctx.actions_today()}/"
          f"{pol.get('max_actions_per_day')}")
    return 0


def cmd_watch(ctx: Ctx, args) -> int:
    watch_file = ctx.state / "watch.json"
    targets = load_json(watch_file, [])
    if args.watch_cmd == "add":
        targets = [t for t in targets if t["name"] != args.name]
        targets.append({"name": args.name, "source": args.source})
        if not ctx.dry:
            save_json(watch_file, targets)
        ctx.journal({"type": "watch_add", "name": args.name,
                     "source": args.source})
        print(f"watching: {args.name} <- {args.source}")
        return 0
    if not targets:
        print("(no watch targets — add: watch add <name> <url-or-file>)")
    for t in targets:
        print(f"{t['name']}: {t['source']}")
    return 0


def cmd_act(ctx: Ctx, args) -> int:
    payload = {}
    if args.action == "draft":
        payload = {"name": args.name or "draft.md",
                   "text": args.text or "", "to": args.to or ""}
    elif args.action == "send":
        payload = {"file": args.file or ""}
    elif args.action == "delete":
        payload = {"path": args.path or ""}
    elif args.action == "pay":
        payload = {"amount": args.amount, "to": args.to or ""}
    return request_action(ctx, args.action, payload)


def cmd_schedule(ctx: Ctx, args) -> int:
    for e in load_json(ctx.state / "schedule.json", DEFAULT_SCHEDULE):
        print(f"{e['job']:14s} every {e.get('every_hours')}h "
              f"last_run={e.get('last_run')}")
    return 0


# --------------------------------------------------------------------------
# CLI

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="denevane",
        description="A personal agent with its own desk — local-first, "
                    "zero dependencies, deterministic approval gate.")
    ap.add_argument("--desk", default="desk",
                    help="desk folder (default: ./desk)")
    ap.add_argument("--dry-run", action="store_true",
                    help="simulate; write nothing but the journal")
    ap.add_argument("--date", default=None,
                    help="override today's date (YYYY-MM-DD)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the desk structure")
    sub.add_parser("status", help="desk overview")

    pr = sub.add_parser("rule", help="say-it-once rules")
    prs = pr.add_subparsers(dest="rule_cmd", required=True)
    pa = prs.add_parser("add")
    pa.add_argument("text", help='e.g. "invoices -> Anna"')
    prs.add_parser("list")
    pf = prs.add_parser("forget")
    pf.add_argument("key", help="rule id or exact text")

    pact = sub.add_parser("act", help="run one gated action")
    pact.add_argument("action", choices=["draft", "send", "delete", "pay"])
    pact.add_argument("--name")
    pact.add_argument("--text")
    pact.add_argument("--file")
    pact.add_argument("--path")
    pact.add_argument("--amount")
    pact.add_argument("--to")

    sub.add_parser("approvals", help="list pending approvals")
    pap = sub.add_parser("approve", help="approve and execute a queued action")
    pap.add_argument("id")
    prj = sub.add_parser("reject", help="reject a queued action")
    prj.add_argument("id")

    pj = sub.add_parser("job", help="run a named job")
    pj.add_argument("name", choices=JOBS)

    pw = sub.add_parser("watch", help="page-watch targets")
    pws = pw.add_subparsers(dest="watch_cmd", required=True)
    pwa = pws.add_parser("add")
    pwa.add_argument("name")
    pwa.add_argument("source")
    pws.add_parser("list")

    sub.add_parser("schedule", help="show the schedule")
    prd = sub.add_parser("run-due", help="run jobs that are due")
    prd.add_argument("--loop", action="store_true",
                     help="repeat run-due (bounded by --max-iterations)")
    prd.add_argument("--interval", type=int, default=60,
                     help="seconds between loop iterations")
    prd.add_argument("--max-iterations", type=int, default=5,
                     help="hard cap on loop iterations")

    sub.add_parser("runs", help="run history with verified status")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    date_override = None
    if args.date:
        try:
            date_override = date.fromisoformat(args.date)
        except ValueError:
            print("ERROR: --date must be YYYY-MM-DD", file=sys.stderr)
            return 2
    desk = Path(args.desk)
    pol_dry = False
    if (desk / "state" / "policy.json").exists():
        pol_dry = bool(load_json(desk / "state" / "policy.json", {})
                       .get("dry_run", False))
    ctx = Ctx(desk, dry_run=args.dry_run or pol_dry,
              date_override=date_override)
    ctx.ensure()

    if args.cmd == "init":
        return cmd_init(ctx, args)
    if args.cmd == "status":
        return cmd_status(ctx, args)
    if args.cmd == "rule":
        return cmd_rule(ctx, args)
    if args.cmd == "act":
        return cmd_act(ctx, args)
    if args.cmd in ("approvals", "approve", "reject"):
        return cmd_approvals(ctx, args)
    if args.cmd == "job":
        return run_job(ctx, args.name)
    if args.cmd == "watch":
        return cmd_watch(ctx, args)
    if args.cmd == "schedule":
        return cmd_schedule(ctx, args)
    if args.cmd == "run-due":
        return cmd_run_due(ctx, args)
    if args.cmd == "runs":
        return cmd_runs(ctx, args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
