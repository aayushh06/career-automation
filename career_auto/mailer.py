"""Email pipeline: renders and sends cold emails via SMTP (Gmail App Password)."""
from __future__ import annotations

import mimetypes
import random
import smtplib
import time
from email.message import EmailMessage

from .config import AppConfig, render_template, tailor_domain_hook
from .db import StateDB
from .discovery import is_excluded_domain
from .personalizer import generate_cold_email


def _build_message(config: AppConfig, lead, log_fn=print) -> EmailMessage:
    p = config.profile
    role = lead.role_title or (config.search.roles[0] if config.search.roles else "an engineering role")
    subject, body = generate_cold_email(
        config,
        company_name=lead.company_name,
        role=role,
        raw_context=getattr(lead, "raw_text", "") or "",
        log_fn=log_fn,
    )
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{p.sender_name} <{config.smtp_email}>" if config.smtp_email else p.sender_name
    msg["To"] = lead.hr_email
    msg.set_content(body)
    resume = config.path(p.resume_path)
    if resume.is_file():
        ctype, _ = mimetypes.guess_type(str(resume))
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(resume.read_bytes(), maintype=maintype, subtype=subtype,
                           filename=resume.name)
    return msg


def _connect(config: AppConfig):
    """Login via the configured port, falling back 465 <-> 587 on connection problems."""
    e = config.email
    attempts = [(e.smtp_host, e.smtp_port),
                (e.smtp_host, 587 if e.smtp_port == 465 else 465)]
    last_exc: Exception | None = None
    for host, port in attempts:
        s = None
        try:
            if port == 465:
                s = smtplib.SMTP_SSL(host, port, timeout=25)
            else:
                s = smtplib.SMTP(host, port, timeout=25)
                s.ehlo()
                s.starttls()
                s.ehlo()
            s.login(config.smtp_email, config.smtp_password)
            return s
        except smtplib.SMTPAuthenticationError:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
            raise
        except (smtplib.SMTPServerDisconnected, OSError) as exc:
            last_exc = exc
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
    raise last_exc  # type: ignore[misc]


def run_email_pipeline(config: AppConfig, db: StateDB, leads: list, careers_only: list | None = None,
                       limit: int | None = None, dry_run: bool = False, log_fn=print) -> dict:
    result = {"sent": 0, "failed": 0, "careers_found": 0, "error": None}
    effective = limit if limit is not None else config.email.daily_limit
    remaining = effective if dry_run else max(0, effective - db.count_emails_sent_today())

    for lead in (careers_only or []):
        if not dry_run:
            db.record_company_contact(lead.company_name, "careers_only", lead.domain,
                                      lead.role_title, lead.source, lead.careers_url)
        result["careers_found"] += 1

    resume = config.path(config.profile.resume_path)
    if resume.is_file():
        log_fn(f"  Resume attached: {resume.name} ({resume.stat().st_size // 1024} KB)")
    elif config.profile.resume_path:
        log_fn(f"  [warn] Resume file not found at {resume} - emails will send without attachment.")

    todo = []
    for l in leads:
        if not l.hr_email:
            continue
        qid = getattr(l, "db_id", None)
        bad = (is_excluded_domain(l.hr_email, config.search.excluded_domains)
               or db.is_email_contacted(l.hr_email)
               or (not qid and l.domain and db.is_domain_contacted(l.domain)))
        if bad:
            if qid and not dry_run:  # queued row can never be sent: retire it so it doesn't clog the queue
                db.update_contact_status(qid, "skipped", "excluded or already contacted")
            continue
        todo.append(l)
    if not todo:
        log_fn("No new emailable companies found this run.")
        return result
    if remaining <= 0:
        log_fn(f"Daily email limit ({effective}) already reached. Skipping.")
        return result
    todo = todo[:remaining]

    if dry_run:
        for l in todo:
            msg = _build_message(config, l, log_fn=log_fn)
            log_fn(f"[DRY-RUN EMAIL] To: {l.hr_email} | Company: {l.company_name} | "
                   f"Subject: {msg['Subject']}\n{msg.get_body().get_content()}\n")
            result["sent"] += 1
        return result

    if (not config.smtp_email or not config.smtp_password
            or config.smtp_email == "your.email@gmail.com"):
        result["error"] = ("SMTP credentials missing. Copy .env.example to .env and set SMTP_EMAIL and "
                           "SMTP_APP_PASSWORD (a Gmail App Password).")
        log_fn(result["error"])
        return result

    try:
        server = _connect(config)
    except Exception as e:
        pw = config.smtp_password
        good_pw = len(pw) == 16 and pw.isalpha()
        if "gmail.com" in config.email.smtp_host.lower() and not good_pw:
            result["error"] = (
                f"SMTP login failed ({e}). Your SMTP_APP_PASSWORD in .env looks like a regular "
                f"password (length {len(pw)}, non-letter chars). Gmail blocks regular passwords for "
                "SMTP - create a 16-letter Google App Password at "
                "https://myaccount.google.com/apppasswords (requires 2-Step Verification) and "
                "paste those 16 letters into .env.")
        else:
            result["error"] = f"SMTP login failed: {e}"
        log_fn(result["error"])
        return result
    try:
        for i, l in enumerate(todo):
            try:
                msg = _build_message(config, l, log_fn=log_fn)
                server.send_message(msg)
                if getattr(l, "db_id", None):
                    db.update_contact_status(l.db_id, "sent")
                else:
                    db.record_company_contact(l.company_name, "sent", l.domain, l.role_title,
                                              l.source, l.careers_url, l.hr_email)
                result["sent"] += 1
                log_fn(f"[EMAIL SENT {result['sent']}/{len(todo)}] {l.company_name} <{l.hr_email}> | Subject: {msg['Subject']}")
            except (smtplib.SMTPException, OSError) as e:
                if getattr(l, "db_id", None):
                    db.update_contact_status(l.db_id, "failed", str(e)[:300])
                else:
                    db.record_company_contact(l.company_name, "failed", l.domain, l.role_title,
                                              l.source, l.careers_url, l.hr_email, error_msg=str(e))
                result["failed"] += 1
                log_fn(f"[EMAIL FAILED] {l.company_name} <{l.hr_email}>: {e}")
            if i < len(todo) - 1:
                time.sleep(random.uniform(config.email.min_delay_sec, config.email.max_delay_sec))
    finally:
        try:
            server.quit()
        except Exception:
            pass
    return result
