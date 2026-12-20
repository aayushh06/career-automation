#!/usr/bin/env python3
"""Career Automation CLI.  ./run.sh [run] [--dry-run] [--linkedin-count 20] | login | status | ui | install-shortcut"""
from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path

from career_auto.config import BASE_DIR, load_config
from career_auto.db import StateDB

SUBCOMMANDS = {"run", "fetch", "login", "status", "ui", "install-shortcut", "import"}


def _row_to_lead(row: dict):
    from career_auto.discovery import CompanyLead
    return CompanyLead(row["company_name"], row["role_title"] or "", row["source"] or "queued",
                       row["domain"], row["careers_url"], row["hr_email"], db_id=row["id"])


def run_automation(config, db, opts: dict, log_fn=print) -> dict:
    from career_auto.discovery import discover_hiring_companies
    from career_auto.linkedin import run_linkedin_pipeline
    from career_auto.mailer import run_email_pipeline

    dry = bool(opts.get("dry_run"))
    only_email, only_li = opts.get("only_email"), opts.get("only_linkedin")
    email_limit = opts.get("email_limit") or None
    li_count = opts.get("linkedin_count") or None
    if opts.get("headless"):
        config.linkedin.headless = True
    run_id = db.start_run("dry-run" if dry else "live")
    summary = {"emails": 0, "careers": 0, "linkedin": 0, "errors": []}
    log_fn(f"=== Career Automation run ({'DRY-RUN' if dry else 'LIVE'}) ===")

    if config.email.enabled and not only_li:
        log_fn("\n[1/2] Hiring companies -> emails")
        try:
            effective = email_limit if email_limit is not None else config.email.daily_limit
            remaining = effective if dry else max(0, effective - db.count_emails_sent_today())
            if remaining <= 0:
                log_fn(f"Daily email limit ({effective}) already reached.")
            else:
                queued_rows = db.get_queued_leads(remaining)
                log_fn(f"  Queued verified emails in DB: {db.count_queued_emails()} (target today: {remaining})")
                careers_only = []
                preview_extra = []
                if len(queued_rows) < remaining and config.search.sources:
                    batch_target = max(config.search.ai_batch_size, remaining)
                    email_leads, careers_only = discover_hiring_companies(
                        config, db, batch_target, log_fn)
                    if dry:
                        have = {r["hr_email"].lower() for r in queued_rows}
                        preview_extra = [l for l in email_leads if l.hr_email.lower() not in have]
                    else:
                        added = sum(1 for l in email_leads if db.enqueue_company_lead(
                            l.company_name, l.hr_email, l.domain, l.role_title, l.source,
                            l.careers_url, dedup_domain=(l.source != "custom")))
                        log_fn(f"  Queued {added} new email(s); queue now holds "
                               f"{db.count_queued_emails()}.")
                        queued_rows = db.get_queued_leads(remaining)
                batch = [_row_to_lead(r) for r in queued_rows] + preview_extra
                if not batch and not careers_only and not config.search.sources:
                    log_fn("  Queue is empty — paste hiring emails in './run.sh ui' or via './run.sh import'.")
                else:
                    r = run_email_pipeline(config, db, batch[:remaining], careers_only, email_limit, dry, log_fn)
                    summary["emails"], summary["careers"] = r["sent"], r["careers_found"]
                    if r.get("error"):
                        summary["errors"].append(r["error"])
        except Exception as e:
            summary["errors"].append(f"email pipeline: {e}")
            log_fn(f"[ERROR] email pipeline: {e}")

    if config.linkedin.enabled and not only_email:
        log_fn("\n[2/2] LinkedIn connections -> messages")
        try:
            r = run_linkedin_pipeline(config, db, li_count, dry, log_fn)
            summary["linkedin"] = r["sent"]
            if r.get("error"):
                summary["errors"].append(r["error"])
        except Exception as e:
            summary["errors"].append(f"linkedin pipeline: {e}")
            log_fn(f"[ERROR] linkedin pipeline: {e}")

    verb = "previewed" if dry else "sent"
    text = (f"Emails {verb}: {summary['emails']} | Careers pages found: {summary['careers']} | "
            f"LinkedIn {verb}: {summary['linkedin']}")
    if summary["errors"]:
        text += " | Errors: " + "; ".join(summary["errors"])
    db.finish_run(run_id, summary["emails"], summary["careers"], summary["linkedin"], text)
    log_fn("\n=== SUMMARY ===\n" + text)
    return summary


def cmd_status(config, db) -> None:
    s = db.get_dashboard_stats()
    print(f"Today   : {s['emails_today']}/{config.email.daily_limit} emails, "
          f"{s['linkedin_today']}/{config.linkedin.daily_limit} LinkedIn messages")
    print(f"All time: {s['emails_total']} emails, {s['linkedin_total']} LinkedIn, "
          f"{s['careers_total']} careers pages found")
    print(f"Queued emails: {s['emails_queued']}")
    print(f"LinkedIn skipped (existing chats): {s['linkedin_skipped']}")
    act = db.get_recent_activity(10)
    print("\nRecent companies:")
    for c in act["companies"]:
        print(f"  [{c['status']}] {c['company_name']} {c['hr_email'] or c['careers_url'] or ''}")
    print("\nRecent LinkedIn:")
    for l in act["linkedin"]:
        print(f"  [{l['status']}] {l['full_name']} {l['profile_url']}")


def cmd_fetch(config, db, limit: int | None = None, dry_run: bool = False) -> int:
    """Discover and verify HR email addresses from reliable 500-1000+ employee companies without sending."""
    from career_auto.discovery import discover_hiring_companies

    target = limit if limit is not None else config.search.ai_batch_size
    print(f"=== Fetching & Verifying Hiring Email Addresses (target: {target}, "
          f"min employees: {config.search.min_employees}, "
          f"mode: {'DRY-RUN' if dry_run else 'QUEUE'}) ===")
    email_leads, careers_only = discover_hiring_companies(config, db, target, log_fn=print)
    added = 0
    if not dry_run:
        for l in email_leads:
            if db.enqueue_company_lead(
                l.company_name, l.hr_email, l.domain, l.role_title, l.source,
                l.careers_url, dedup_domain=(l.source != "custom")
            ):
                added += 1
    print(f"\n=== VERIFIED EMAILS FOUND ({len(email_leads)}) ===")
    for i, l in enumerate(email_leads, 1):
        print(f"  {i:2d}. {l.company_name:<28} | {l.hr_email:<38} | {l.role_title} [{l.source}]")
    if not dry_run:
        print(f"\nQueued {added} new verified email(s). Total queued in DB: {db.count_queued_emails()}.")
    else:
        print("\nDry-run mode: nothing added to queue.")
    if careers_only:
        print(f"Careers pages found (no direct email): {len(careers_only)}")
    return 0


def cmd_import(config, db, path: str | None) -> int:
    from career_auto.discovery import import_leads_text
    if path and path != "-":
        text = Path(path).read_text(encoding="utf-8")
    else:
        if sys.stdin.isatty():
            print("Paste the email list (ChatGPT table / CSV / one per line), then press Ctrl+D:")
        text = sys.stdin.read()
    r = import_leads_text(config, db, text, log_fn=print)
    return 0 if r["parsed"] else 1


def cmd_install_shortcut() -> None:
    content = (f"[Desktop Entry]\nType=Application\nName=Career Automation\n"
               f"Comment=One-click hiring emails + LinkedIn messages\n"
               f"Exec={BASE_DIR / 'run.sh'} ui\nPath={BASE_DIR}\nTerminal=true\nCategories=Utility;\n")
    targets = [Path.home() / ".local/share/applications/career-automation.desktop"]
    if (Path.home() / "Desktop").is_dir():
        targets.append(Path.home() / "Desktop/CareerAutomation.desktop")
    for t in targets:
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_text(content)
        t.chmod(t.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
        print(f"Created {t}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="run.sh", description=__doc__)
    sub = p.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="run the daily automation (default)")
    r.add_argument("--linkedin-count", type=int, help="how many connections to message")
    r.add_argument("--email-limit", type=int)
    r.add_argument("--dry-run", action="store_true", help="preview only, send nothing")
    r.add_argument("--only-email", action="store_true")
    r.add_argument("--only-linkedin", action="store_true")
    r.add_argument("--headless", action="store_true")
    f = sub.add_parser("fetch", help="fetch & verify hiring email addresses without sending")
    f.add_argument("--limit", type=int, help="how many verified emails to fetch (default: config ai_batch_size)")
    f.add_argument("--dry-run", action="store_true", help="preview fetched emails without adding to queue")
    sub.add_parser("login", help="sign in to LinkedIn once (saves session)")
    sub.add_parser("status", help="show quotas and recent activity")
    u = sub.add_parser("ui", help="open the local control panel")
    u.add_argument("--port", type=int, default=8765)
    sub.add_parser("install-shortcut", help="create a desktop launcher icon")
    i = sub.add_parser("import", help="add pasted/ChatGPT hiring emails to the send queue")
    i.add_argument("file", nargs="?", help="text file with emails (default: read stdin)")
    return p


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or (argv[0] not in SUBCOMMANDS and argv[0] not in ("-h", "--help")):
        argv.insert(0, "run")
    args = build_parser().parse_args(argv)

    if args.cmd == "install-shortcut":
        cmd_install_shortcut()
        return 0
    config = load_config()
    db = StateDB(config.path("data/automation.db"))

    if args.cmd == "status":
        cmd_status(config, db)
    elif args.cmd == "fetch":
        return cmd_fetch(config, db, limit=args.limit, dry_run=args.dry_run)
    elif args.cmd == "import":
        return cmd_import(config, db, args.file)
    elif args.cmd == "login":
        from career_auto.linkedin import ensure_linkedin_login
        return 0 if ensure_linkedin_login(config) else 1
    elif args.cmd == "ui":
        from career_auto.linkedin import ensure_linkedin_login
        from career_auto.discovery import import_leads_text
        from career_auto.ui import serve
        serve(config, db,
              lambda opts, log: run_automation(config, db, opts, log),
              lambda log: ensure_linkedin_login(config, log_fn=log),
              port=args.port,
              import_fn=lambda text, log: import_leads_text(config, db, text, log_fn=log))
    else:
        summary = run_automation(config, db, dict(
            email_limit=args.email_limit, linkedin_count=args.linkedin_count, dry_run=args.dry_run,
            only_email=args.only_email, only_linkedin=args.only_linkedin, headless=args.headless))
        return 1 if summary["errors"] else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
