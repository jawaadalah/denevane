#!/usr/bin/env python3
"""denevane selftest — exercises the real CLI against throwaway desks.

Run: python3 selftest.py   (exit 0 = all passed)
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLI = HERE / "denevane.py"
DATE = "2026-11-28"  # business date the fixtures are built around

passed = failed = 0
failures = []


def check(name, ok, extra=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        failures.append(name)
        print(f"  FAIL {name} {extra}")


def run(desk, *argv, expect=0):
    cmd = [sys.executable, str(CLI), "--desk", str(desk),
           "--date", DATE, *argv]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if expect is not None and proc.returncode != expect:
        raise AssertionError(
            f"{argv} -> rc={proc.returncode} (want {expect})\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}")
    return proc


def fresh_desk(with_fixtures=True):
    desk = Path(tempfile.mkdtemp(prefix="denevane-test-")) / "desk"
    if with_fixtures:
        shutil.copytree(HERE / "examples" / "desk", desk)
    return desk


def set_policy(desk, **kw):
    p = desk / "state" / "policy.json"
    pol = json.loads(p.read_text())
    pol.update(kw)
    p.write_text(json.dumps(pol, indent=2))


def main():
    # -- init & structure ---------------------------------------------------
    desk = fresh_desk(with_fixtures=False)
    run(desk, "init")
    for d in ["inbox", "outbox", "sent", "files", "notes", "state"]:
        check(f"init creates {d}/", (desk / d).is_dir())
    check("init creates default policy",
          (desk / "state" / "policy.json").exists())

    # -- rules: add / list / forget / applied -------------------------------
    desk = fresh_desk()
    run(desk, "init")
    out = run(desk, "rule", "add", "invoices -> Anna").stdout
    check("rule add echoes routing", "Anna" in out)
    out = run(desk, "rule", "list").stdout
    check("rule list shows rule", "invoices" in out and "Anna" in out)
    run(desk, "job", "invoice-chase")
    draft = desk / "outbox" / "followup-INV-001.md"
    check("invoice-chase drafts for the overdue invoice only",
          draft.exists() and
          not (desk / "outbox" / "followup-INV-002.md").exists() and
          not (desk / "outbox" / "followup-INV-003.md").exists())
    check("rule applied: draft addressed to Anna",
          draft.exists() and "To: Anna" in draft.read_text())
    run(desk, "rule", "forget", "r1")
    out = run(desk, "rule", "list").stdout
    check("rule forget removes it", "Anna" not in out)

    # -- gate: auto / ask / blocked ------------------------------------------
    pend = run(desk, "approvals").stdout
    check("send queued as pending approval", "send" in pend)
    aid = pend.split(":")[0].strip().split()[-1] if ":" in pend else "a1"
    run(desk, "approve", aid)
    check("approve moves draft outbox -> sent",
          (desk / "sent" / "followup-INV-001.md").exists() and
          not (desk / "outbox" / "followup-INV-001.md").exists())
    proc = run(desk, "act", "pay", "--amount", "500", "--to", "Vendor",
               expect=None)
    check("pay is BLOCKED (exit 2, no override)",
          proc.returncode == 2 and "BLOCKED" in proc.stderr)
    check("blocked pay recorded nothing",
          not (desk / "files" / "payments.jsonl").exists())
    run(desk, "act", "draft", "--name", "n.md", "--text", "hello")
    check("draft is auto (no approval needed)",
          (desk / "outbox" / "n.md").exists())
    run(desk, "reject", "a999", expect=None)  # unknown id must fail cleanly

    # -- budget ---------------------------------------------------------------
    desk2 = fresh_desk(with_fixtures=False)
    run(desk2, "init")
    set_policy(desk2, max_actions_per_day=2)
    run(desk2, "act", "draft", "--name", "1.md", "--text", "x")
    run(desk2, "act", "draft", "--name", "2.md", "--text", "x")
    proc = run(desk2, "act", "draft", "--name", "3.md", "--text", "x",
               expect=None)
    check("daily budget stops the 3rd action",
          proc.returncode == 2 and "BUDGET" in proc.stderr and
          not (desk2 / "outbox" / "3.md").exists())

    # -- morning brief ----------------------------------------------------------
    desk3 = fresh_desk()
    run(desk3, "init")
    run(desk3, "rule", "add", "invoices -> Anna")
    run(desk3, "job", "morning-brief")
    brief = (desk3 / "files" / "brief.md").read_text()
    check("brief contains today's date", DATE in brief)
    check("brief contains today's events",
          "Call with PT Sinar" in brief and "Design review" in brief)
    check("brief excludes tomorrow's event",
          "Supplier visit" not in brief)
    check("brief flags overdue INV-001 with handler Anna",
          "INV-001" in brief and "Anna" in brief)
    check("brief ignores paid INV-003", "INV-003" not in brief)

    # -- page-watch: silent when same, reports when changed ---------------------
    desk4 = fresh_desk()
    run(desk4, "init")
    page = desk4 / "watched" / "page.html"
    run(desk4, "watch", "add", "price", str(page))
    out1 = run(desk4, "job", "page-watch").stdout
    check("page-watch first run snapshots", "page-watch" in out1)
    out2 = run(desk4, "job", "page-watch").stdout
    check("page-watch silent when unchanged", "no changes" in out2)
    page.write_text(page.read_text().replace("Price: 100", "Price: 120"))
    out3 = run(desk4, "job", "page-watch").stdout
    check("page-watch reports the change",
          "CHANGED" in out3 and "price" in out3)

    # -- inbox triage --------------------------------------------------------------
    desk5 = fresh_desk()
    run(desk5, "init")
    run(desk5, "job", "inbox-triage")
    check("triage drafts a reply only for the needs-reply note",
          (desk5 / "outbox" / "reply-client-question.md").exists() and
          not (desk5 / "outbox" / "reply-newsletter.md").exists())
    triage = (desk5 / "files" / "triage.md").read_text()
    check("triage summary tags finance on the client question",
          "client-question" in triage and "finance" in triage)

    # -- run journal: verified + before/after diff ----------------------------------
    runs = sorted((desk5 / "state" / "runs").glob("*.json"))
    check("job runs are journaled", len(runs) >= 1)
    rec = json.loads(runs[-1].read_text())
    check("run record has before/after snapshots",
          "before" in rec and "after" in rec and
          rec["before"]["counts"]["outbox"] == 0 and
          rec["after"]["counts"]["outbox"] >= 1)
    check("run status is verified", rec["status"] == "verified")
    out = run(desk5, "runs").stdout
    check("runs command lists verified runs", "verified" in out)

    # -- dry-run writes nothing -------------------------------------------------------
    desk6 = fresh_desk()
    run(desk6, "init")
    proc = subprocess.run(
        [sys.executable, str(CLI), "--desk", str(desk6), "--date", DATE,
         "--dry-run", "job", "invoice-chase"],
        capture_output=True, text=True)
    check("dry-run invoice-chase creates no drafts",
          proc.returncode == 0 and
          not list((desk6 / "outbox").glob("followup-*.md")) and
          json.loads((desk6 / "state" / "approvals.json").read_text()) == [])
    recs = sorted((desk6 / "state" / "runs").glob("*.json"))
    check("dry-run is journaled as simulated",
          recs and json.loads(recs[-1].read_text())["status"] == "simulated")

    # -- scheduler -----------------------------------------------------------------------
    desk7 = fresh_desk()
    run(desk7, "init")
    run(desk7, "run-due")
    sched = json.loads((desk7 / "state" / "schedule.json").read_text())
    check("run-due stamps last_run",
          all(e["last_run"] for e in sched))
    before = len(list((desk7 / "state" / "runs").glob("*.json")))
    run(desk7, "run-due")
    after = len(list((desk7 / "state" / "runs").glob("*.json")))
    check("run-due skips jobs that are not due", before == after)

    print(f"\nselftest: {passed}/{passed + failed} passed")
    if failures:
        print("failed:", ", ".join(failures))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
