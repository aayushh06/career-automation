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

SUBCOMMANDS = {"run", "login", "status", "ui", "install-shortcut"}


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
                email_leads, careers_only = discover_hiring_companies(config, db, remaining, log_fn)
                r = run_email_pipeline(config, db, email_leads, careers_only, email_limit, dry, log_fn)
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
    act = db.get_recent_activity(10)
    print("\nRecent companies:")
    for c in act["companies"]:
        print(f"  [{c['status']}] {c['company_name']} {c['hr_email'] or c['careers_url'] or ''}")
    print("\nRecent LinkedIn:")
    for l in act["linkedin"]:
        print(f"  [{l['status']}] {l['full_name']} {l['profile_url']}")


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
    sub.add_parser("login", help="sign in to LinkedIn once (saves session)")
    sub.add_parser("status", help="show quotas and recent activity")
    u = sub.add_parser("ui", help="open the local control panel")
    u.add_argument("--port", type=int, default=8765)
    sub.add_parser("install-shortcut", help="create a desktop launcher icon")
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
    elif args.cmd == "login":
        from career_auto.linkedin import ensure_linkedin_login
        return 0 if ensure_linkedin_login(config) else 1
    elif args.cmd == "ui":
        from career_auto.linkedin import ensure_linkedin_login
        from career_auto.ui import serve
        serve(config, db,
              lambda opts, log: run_automation(config, db, opts, log),
              lambda log: ensure_linkedin_login(config, log_fn=log),
              port=args.port)
    else:
        summary = run_automation(config, db, dict(
            email_limit=args.email_limit, linkedin_count=args.linkedin_count, dry_run=args.dry_run,
            only_email=args.only_email, only_linkedin=args.only_linkedin, headless=args.headless))
        return 1 if summary["errors"] else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
