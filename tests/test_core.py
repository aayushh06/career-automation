import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from career_auto.config import load_config, render_template
from career_auto.db import StateDB
from career_auto.discovery import (CompanyLead, extract_and_rank_emails, is_ats_or_careers_url,
                                   normalize_domain, role_matches)
from career_auto.linkedin import extract_names, normalize_linkedin_url
from career_auto.mailer import run_email_pipeline


class TestEmails(unittest.TestCase):
    def test_rank_and_reject(self):
        text = ("jane@acme.com info@acme.com careers@acme.com noreply@acme.com support@acme.com "
                "logo@2x.png abc@sentry.io")
        self.assertEqual(extract_and_rank_emails(text, "acme.com", allow_generic=False),
                         ["careers@acme.com", "jane@acme.com"])
        with_generic = extract_and_rank_emails(text, "acme.com", allow_generic=True)
        self.assertEqual(with_generic, ["careers@acme.com", "jane@acme.com", "info@acme.com"])

    def test_obfuscation(self):
        self.assertEqual(extract_and_rank_emails("write to jobs [at] foo.io", "foo.io"), ["jobs@foo.io"])


class TestFilters(unittest.TestCase):
    def test_non_hiring_inboxes_rejected(self):
        out = extract_and_rank_emails("accommodations@coinbase.com comms@wetheflywheel.com jobs@x.io",
                                      allow_generic=True)
        self.assertEqual(out, ["jobs@x.io"])

    def test_role_matches(self):
        roles = ["Software Engineer", "Full Stack Developer", "Backend Developer", "Python Developer"]
        for ok in ("Senior Software Engineer", "Full-Stack Engineer", "Backend Engineer", "Fullstack Developer"):
            self.assertTrue(role_matches(ok, roles), ok)
        for bad in ("Embedded Firmware Engineer", "Civil Engineer"):
            self.assertFalse(role_matches(bad, roles), bad)

    def test_config_path_fallback(self):
        cfg = load_config()
        pdf = cfg.base_dir / "aayush-sharma.pdf"
        if pdf.exists():
            self.assertEqual(cfg.path("/aayush-sharma.pdf"), pdf)
        self.assertEqual(cfg.path("./aayush-sharma.pdf"), pdf)


class TestDomains(unittest.TestCase):
    def test_domains(self):
        self.assertEqual(normalize_domain("https://www.stripe.com/jobs"), "stripe.com")
        self.assertIsNone(normalize_domain("https://boards.greenhouse.io/acme"))
        self.assertIsNone(normalize_domain("https://www.linkedin.com/company/x"))
        self.assertTrue(is_ats_or_careers_url("https://boards.greenhouse.io/acme"))
        self.assertTrue(is_ats_or_careers_url("https://acme.com/careers"))
        self.assertFalse(is_ats_or_careers_url("https://acme.com/about"))


class TestLinkedInParsing(unittest.TestCase):
    def test_url(self):
        self.assertEqual(normalize_linkedin_url("https://www.linkedin.com/in/Jane-Doe-123/?miniProfileUrn=xyz"),
                         "https://www.linkedin.com/in/jane-doe-123")
        self.assertIsNone(normalize_linkedin_url("https://www.linkedin.com/company/foo"))

    def test_names(self):
        self.assertEqual(extract_names("Jane Doe\nStatus is online"), ("Jane Doe", "Jane"))
        self.assertEqual(extract_names("Member\u2019s name Jane Doe"), ("Jane Doe", "Jane"))
        self.assertEqual(extract_names("Dr. raj Kumar"), ("Dr. raj Kumar", "Raj"))
        self.assertEqual(extract_names("")[1], "there")


class TestDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = StateDB(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_email_dedup_and_quota(self):
        self.assertFalse(self.db.is_email_contacted("a@acme.com"))
        self.db.record_company_contact("Acme", "sent", "acme.com", hr_email="A@acme.com")
        self.assertTrue(self.db.is_email_contacted("a@ACME.com"))
        self.assertTrue(self.db.is_domain_contacted("acme.com"))
        self.assertFalse(self.db.is_domain_contacted("other.com"))
        self.assertEqual(self.db.count_emails_sent_today(), 1)
        self.db.record_company_contact("Beta", "failed", "beta.com", hr_email="b@beta.com")
        self.assertFalse(self.db.is_email_contacted("b@beta.com"))
        self.assertEqual(self.db.count_emails_sent_today(), 1)

    def test_linkedin_dedup_and_quota(self):
        u = "https://www.linkedin.com/in/jane"
        self.assertFalse(self.db.is_profile_messaged(u))
        self.db.record_linkedin_message(u, "sent", "Jane", "Jane")
        self.assertTrue(self.db.is_profile_messaged(u))
        self.assertEqual(self.db.count_linkedin_sent_today(), 1)
        self.db.record_linkedin_message("https://www.linkedin.com/in/bob", "failed")
        self.assertFalse(self.db.is_profile_messaged("https://www.linkedin.com/in/bob"))
        self.assertEqual(self.db.get_dashboard_stats()["linkedin_total"], 1)


class TestTemplatesAndDryRun(unittest.TestCase):
    def test_render_safe(self):
        self.assertEqual(render_template("Hi {first_name}, {unknown}", first_name="Jane"), "Hi Jane, {unknown}")
        self.assertEqual(render_template("a {x} { b", x="1"), "a 1 { b")

    def test_dry_run_mailer(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config()
            db = StateDB(Path(d) / "t.db")
            leads = [CompanyLead("Acme", "Backend Engineer", "custom", "acme.com", None, "careers@acme.com")]
            out = []
            with mock.patch("smtplib.SMTP_SSL") as smtp:
                r = run_email_pipeline(cfg, db, leads, dry_run=True, log_fn=out.append)
                smtp.assert_not_called()
            self.assertEqual(r["sent"], 1)
            self.assertEqual(db.count_emails_sent_today(), 0)
            self.assertTrue(any("DRY-RUN EMAIL" in o for o in out))


if __name__ == "__main__":
    unittest.main()
