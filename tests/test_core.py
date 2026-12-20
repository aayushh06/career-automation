import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from career_auto.config import load_config, render_template
from career_auto.db import StateDB
from career_auto.discovery import (CompanyLead, extract_and_rank_emails, is_ats_or_careers_url,
                                   normalize_domain, role_matches, parse_pasted_leads,
                                   is_excluded_domain, crawl_company_for_contacts, ai_leads_from_text,
                                   fetch_ai_web_search_leads)
from career_auto.linkedin import (extract_names, normalize_linkedin_url, _compose_and_send, COLLECT_JS,
                                  extract_company_from_headline, _wait_for_editor_in_frames,
                                  _recipient_matches, _strip_overlay_param, is_target_linkedin_recipient)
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
        readme = cfg.base_dir / "README.md"
        if readme.exists():
            self.assertEqual(cfg.path("/README.md"), readme)
        self.assertEqual(cfg.path("./README.md"), readme)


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
        self.db.close()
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
            cfg.email.use_ai_personalization = False
            db = StateDB(Path(d) / "t.db")
            leads = [CompanyLead("Acme", "Backend Engineer", "custom", "acme.com", None, "careers@acme.com")]
            out = []
            with mock.patch("smtplib.SMTP_SSL") as smtp:
                r = run_email_pipeline(cfg, db, leads, dry_run=True, log_fn=out.append)
                smtp.assert_not_called()
            self.assertEqual(r["sent"], 1)
            self.assertEqual(db.count_emails_sent_today(), 0)
            self.assertTrue(any("DRY-RUN EMAIL" in o for o in out))
            db.close()


class FakeLoc:
    def __init__(self, texts=None, log=None, name=""):
        self.texts, self.log, self.name = texts or [], log if log is not None else [], name

    first = property(lambda self: self)
    last = property(lambda self: self)

    def wait_for(self, **kw): pass
    def count(self): return 1 if self.name in ("editor", "send") else 0
    def is_visible(self): return self.name in ("editor", "send")
    def is_enabled(self): return True
    def all_inner_texts(self): return list(self.texts)
    def click(self, **kw): self.log.append((self.name, "click"))
    def fill(self, t): self.log.append((self.name, "fill"))
    def press(self, k): self.log.append((self.name, "press"))
    def press_sequentially(self, t, delay=0): self.log.append((self.name, "type"))
    def set_input_files(self, p): pass


class FakeTarget:
    def __init__(self, history):
        self.history, self.log = history, []

    def locator(self, sel):
        from career_auto.linkedin import EDITOR_SEL, SEND_SEL, MSG_BODY_SEL
        if sel == EDITOR_SEL:
            return FakeLoc(log=self.log, name="editor")
        if sel == SEND_SEL:
            return FakeLoc(log=self.log, name="send")
        if sel == MSG_BODY_SEL:
            return FakeLoc(self.history, self.log, "history")
        return FakeLoc(log=self.log, name="other")


class FakePage:
    def wait_for_timeout(self, ms): pass


class TestLinkedInSkipAndCursor(unittest.TestCase):
    def test_cursor_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            db = StateDB(Path(d) / "t.db")
            self.assertEqual(db.get_state("li_page_num", "1"), "1")
            db.set_state("li_page_num", "7")
            self.assertEqual(db.get_state("li_page_num", "1"), "7")
            self.assertEqual(db.get_dashboard_stats()["linkedin_page"], 7)
            db.close()

    def test_existing_chat_is_skipped(self):
        t = FakeTarget(["Hey, long time no see"])
        self.assertEqual(_compose_and_send(t, FakePage(), "Hi Jane, hello there"), "existing_chat")
        self.assertFalse([e for e in t.log if e[1] in ("fill", "press")])
        self.assertEqual(_compose_and_send(t, FakePage(), "Hi Jane, hello there",
                                           skip_existing_chats=False), "sent")

    def test_empty_history_sends(self):
        t = FakeTarget([])
        self.assertEqual(_compose_and_send(t, FakePage(), "Hi Jane, hello there"), "sent")
        self.assertIn(("editor", "fill"), t.log)

    def test_collect_js_handles_mutual_links(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception:
            self.skipTest("playwright missing")
        html = '''<main><ul>
        <li><a href="/in/jane-doe"><img></a><a href="/in/jane-doe">Jane Doe<br>Founder at Acme</a>
            <a href="/in/mutual-pal">Mutual Pal</a><button>Message</button></li>
        <li><div><a href="/in/bob-x">Bob X<br>CTO at Beta</a></div><a href="/messaging/compose/?x=1">Message</a></li>
        </ul></main>'''
        try:
            with sync_playwright() as pw:
                b = pw.chromium.launch()
                pg = b.new_page()
                pg.set_content(html)
                cards = pg.evaluate(COLLECT_JS)
                b.close()
        except Exception as e:
            self.skipTest(f"browser unavailable: {e}")
        self.assertEqual([c["slug"] for c in cards], ["jane-doe", "bob-x"])
        self.assertIn("Jane Doe", cards[0]["name"])
        self.assertIn("Acme", cards[0]["headline"])


def _with_page(html, fn):
    """Runs fn(page) on a real Chromium page rendering html (skips if unavailable)."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        raise unittest.SkipTest("playwright missing")
    try:
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            try:
                pg = b.new_page()
                pg.set_content(html)
                return fn(pg)
            finally:
                b.close()
    except unittest.SkipTest:
        raise
    except Exception as e:
        if "Executable doesn't exist" in str(e) or "launch" in str(e).lower():
            raise unittest.SkipTest(f"browser unavailable: {e}")
        raise


class TestLinkedInWrongNameRegressions(unittest.TestCase):
    def test_collect_does_not_climb_into_sibling_card(self):
        html = ('<main><div id="list">'
                '<div><div><a href="/in/alice">Alice A<br>Creator</a></div><div><button>Follow</button></div></div>'
                '<div><div><a href="/in/bob">Bob B<br>CTO at Beta</a></div><div><button>Message</button></div></div>'
                '</div></main>')
        cards = _with_page(html, lambda pg: (pg.evaluate(COLLECT_JS),
                                            pg.locator('[data-ca-msg="bob"]').count(),
                                            pg.locator('[data-ca-msg="alice"]').count()))
        self.assertEqual([c["slug"] for c in cards[0]], ["bob"])
        self.assertIn("Bob B", cards[0][0]["name"])
        self.assertEqual(cards[1], 1)
        self.assertEqual(cards[2], 0)

    def test_collect_alice_without_any_button_is_not_used(self):
        html = ('<main><div id="list">'
                '<div><a href="/in/alice">Alice A<br>Creator</a></div>'
                '<div><a href="/in/bob">Bob B<br>CTO at Beta</a><button>Message</button></div>'
                '</div></main>')
        cards = _with_page(html, lambda pg: pg.evaluate(COLLECT_JS))
        self.assertEqual([c["slug"] for c in cards], ["bob"])

    def test_collect_sdui_full_card_link(self):
        html = ('<main><div><a href="/in/santosh-easale"><p>Santosh Easale</p><p>\u2022 1st</p>'
                '<p>Founder &amp; CEO at OperforceAI</p><p>Pune District, Maharashtra, India</p>'
                '<p>Message</p><p>Prameed Paul is a mutual connection</p><p>See open roles</p></a>'
                '<button>Message</button></div></main>')
        cards = _with_page(html, lambda pg: pg.evaluate(COLLECT_JS))
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["name"], "Santosh Easale")
        self.assertEqual(cards[0]["headline"], "Founder & CEO at OperforceAI")

    def test_collect_rejects_aria_name_mismatch(self):
        bad = '<main><div><a href="/in/jane-doe">Jane Doe</a><button aria-label="Message Wrong Person">Message</button></div></main>'
        good = '<main><div><a href="/in/jane-doe">Jane Doe</a><button aria-label="Message Jane Doe">Message</button></div></main>'
        self.assertEqual(_with_page(bad, lambda pg: pg.evaluate(COLLECT_JS)), [])
        self.assertEqual([c["slug"] for c in _with_page(good, lambda pg: pg.evaluate(COLLECT_JS))], ["jane-doe"])

    def test_names_and_companies(self):
        self.assertEqual(extract_names("S. Ramesh"), ("S. Ramesh", "Ramesh"))
        self.assertEqual(extract_names("View Jane Doe's graphic link\nJane Doe (She/Her)")[1], "Jane")
        for headline, company in [
            ("Senior Technical Recruiter @RBC", "RBC"),
            ("Partner at @IOWEB3 Technologies", "IOWEB3 Technologies"),
            ("Founder & CEO, Vedascope Pvt. Ltd | Gen AI", "Vedascope Pvt. Ltd"),
            ("Ex-SDE at Amazon | Open to roles", "your team"),
            ("Building distributed systems at scale", "your team"),
        ]:
            self.assertEqual(extract_company_from_headline(headline), company, headline)

    def test_target_recipient_filter(self):
        excl = ["tcs.com", "tataconsultancyservices.com"]
        self.assertTrue(is_target_linkedin_recipient("Founder & CEO at OperforceAI", "OperforceAI", excl))
        self.assertTrue(is_target_linkedin_recipient("Talent Acquisition Partner at Acme", "Acme", excl))
        self.assertTrue(is_target_linkedin_recipient("Senior Technical Recruiter @RBC", "RBC", excl))
        self.assertFalse(is_target_linkedin_recipient("Software Engineer at TCS", "TCS", excl))
        self.assertFalse(is_target_linkedin_recipient("HR Manager at Tata Consultancy Services", "Tata Consultancy Services", excl))
        self.assertFalse(is_target_linkedin_recipient("Software Developer at Google", "Google", excl))

    def test_recipient_matching_rules(self):
        info = {"slugs": ["pranjal-krishnad"], "names": ["Pranjal Krishnad"]}
        self.assertTrue(_recipient_matches(info, "pranjal-krishnad", "Pranjal Krishnad", "Pranjal"))
        self.assertFalse(_recipient_matches(info, "santosh-easale", "Santosh Easale", "Santosh"))
        # same first name, different person: must not match
        self.assertFalse(_recipient_matches({"slugs": [], "names": ["Rahul Sharma"]},
                                            "rahul-verma", "Rahul Verma", "Rahul"))
        self.assertTrue(_recipient_matches({"slugs": [], "names": ["Rahul Verma"]},
                                           "rahul-verma", "Rahul Verma", "Rahul"))

    def test_overlay_param_stripped(self):
        self.assertEqual(_strip_overlay_param("https://x/c/?profileUrn=a&interop=msgOverlay"),
                         "https://x/c/?profileUrn=a")
        self.assertEqual(_strip_overlay_param("https://x/c/?interop=msgOverlay&profileUrn=a"),
                         "https://x/c/?profileUrn=a")

    BUBBLES = ('<div class="msg-overlay-conversation-bubble"><header class="msg-overlay-bubble-header">'
               '<h2 class="msg-overlay-bubble-header__title"><a href="/in/pranjal-krishnad/">Pranjal Krishnad</a></h2>'
               '<button aria-label="Close your conversation with Pranjal Krishnad">x</button></header>'
               '<div class="msg-form__contenteditable" contenteditable="true" role="textbox"></div>'
               '<button class="msg-form__send-button">Send</button></div>'
               '<div class="msg-overlay-conversation-bubble"><header class="msg-overlay-bubble-header">'
               '<h2 class="msg-overlay-bubble-header__title"><a href="/in/sarvesh-shinkar-a01a681b1/">Sarvesh Shinkar</a></h2>'
               '<button aria-label="Close your conversation with Sarvesh Shinkar">x</button></header>'
               '<div class="msg-form__contenteditable" contenteditable="true" role="textbox"></div>'
               '<button class="msg-form__send-button">Send</button></div>')

    def test_message_goes_only_to_verified_bubble(self):
        def run(pg):
            exp = ("pranjal-krishnad", "Pranjal Krishnad", "Pranjal")
            target, box = _wait_for_editor_in_frames(pg, 2000, exp)
            status = _compose_and_send(target, pg, "Hi Pranjal, hello", box=box, expected_recipient=exp)
            texts = pg.eval_on_selector_all(".msg-form__contenteditable", "els => els.map(e => e.innerText.trim())")
            return status, texts
        status, texts = _with_page(self.BUBBLES, run)
        self.assertEqual(status, "sent")
        self.assertEqual(texts, ["Hi Pranjal, hello", ""])

    def test_unverified_recipient_types_nothing(self):
        def run(pg):
            try:
                _wait_for_editor_in_frames(pg, 800, ("santosh-easale", "Santosh Easale", "Santosh"))
                raised = False
            except TimeoutError:
                raised = True
            texts = pg.eval_on_selector_all(".msg-form__contenteditable", "els => els.map(e => e.innerText.trim())")
            return raised, texts
        raised, texts = _with_page(self.BUBBLES, run)
        self.assertTrue(raised)
        self.assertEqual(texts, ["", ""])


class TestPasteAndHygiene(unittest.TestCase):
    def test_parse_formats(self):
        text = ("| 1 | Acme Soft | hr@acmesoft.in | Java Developer | Pune |\n"
                "1. **Gamma Labs** - talent@gammalabs.com (Backend Engineer)\n"
                "Epsilon Corp, recruit@epsilon.com, Python Developer\n"
                "bare@zeta-corp.in\n")
        got = {l.hr_email: l for l in parse_pasted_leads(text, "Java Backend Developer", ["tcs.com"])}
        self.assertEqual(set(got), {"hr@acmesoft.in", "talent@gammalabs.com",
                                    "recruit@epsilon.com", "bare@zeta-corp.in"})
        self.assertEqual(got["hr@acmesoft.in"].company_name, "Acme Soft")
        self.assertEqual(got["talent@gammalabs.com"].company_name, "Gamma Labs")
        self.assertEqual(got["recruit@epsilon.com"].role_title, "Python Developer")
        self.assertEqual(got["bare@zeta-corp.in"].company_name, "Zeta Corp")

    def test_rejections(self):
        text = ("careers@tcs.com\ncustomer-rfq@foo.io\neditors@bar.com\nfoo@example.com\n"
                "john@acme.org\nok@realco.io\n")
        got = [l.hr_email for l in parse_pasted_leads(text, "x", ["tcs.com", "tataconsultancyservices.com"])]
        self.assertEqual(got, ["ok@realco.io"])
        self.assertTrue(is_excluded_domain("careers@in.tcs.com", ["tcs.com"]))
        self.assertFalse(is_excluded_domain("hr@notcs.com", ["tcs.com"]))

    def test_crawl_rejects_offdomain_demo_emails(self):
        page = ('<a href="/careers">Careers</a> joe@joespizzaoven.com john@acme.org '
                'jobs@tasig.ai someone@tasig.ai')

        class R:
            status_code = 200
            headers = {"content-type": "text/html"}
            text = page

        class C:
            def get(self, url, **kw): return R()

        with mock.patch("career_auto.discovery.time.sleep"):
            email, _ = crawl_company_for_contacts(C(), "tasig.ai", False)
        self.assertEqual(email, "jobs@tasig.ai")


class TestEmailQueueAndBatchDrip(unittest.TestCase):
    def test_queue_sends_25_and_keeps_rest(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config()
            cfg.smtp_email, cfg.smtp_password = "me@gmail.com", "abcdefghijklmnop"
            cfg.email.min_delay_sec = cfg.email.max_delay_sec = 0
            cfg.email.use_ai_personalization = False
            db = StateDB(Path(d) / "t.db")
            for i in range(40):
                self.assertTrue(db.enqueue_company_lead(f"Co{i}", f"hr@co{i}.com", f"co{i}.com", "Dev", "pasted"))
            self.assertFalse(db.enqueue_company_lead("Co0", "HR@co0.com", "co0.com"))  # duplicate
            self.assertEqual(db.count_queued_emails(), 40)
            leads = []
            for r in db.get_queued_leads(25):
                leads.append(CompanyLead(r["company_name"], r["role_title"], r["source"], r["domain"],
                                         None, r["hr_email"], db_id=r["id"]))
            server = mock.MagicMock()
            with mock.patch("career_auto.mailer._connect", return_value=server):
                r = run_email_pipeline(cfg, db, leads, limit=25, log_fn=lambda *_: None)
            self.assertEqual(r["sent"], 25)
            self.assertEqual(server.send_message.call_count, 25)
            self.assertEqual(db.count_emails_sent_today(), 25)
            self.assertEqual(db.count_queued_emails(), 15)
            total = db._q("SELECT COUNT(*) c FROM company_contacts")[0]["c"]
            self.assertEqual(total, 40)  # rows updated in place, no duplicates
            db.close()

    def test_pasted_100_sends_50_no_scraping_keeps_50_for_tomorrow(self):
        from main import run_automation
        with tempfile.TemporaryDirectory() as d:
            cfg = load_config()
            cfg.smtp_email, cfg.smtp_password = "me@gmail.com", "abcdefghijklmnop"
            cfg.email.min_delay_sec = cfg.email.max_delay_sec = 0
            cfg.email.use_ai_personalization = False
            self.assertEqual(cfg.email.daily_limit, 50)
            self.assertIn("linkedin_posts", cfg.search.sources)
            db = StateDB(Path(d) / "t.db")
            for i in range(100):
                self.assertTrue(db.enqueue_company_lead(f"Co{i}", f"hr@co{i}.com", f"co{i}.com", "Dev", "pasted"))
            server = mock.MagicMock()
            with mock.patch("career_auto.mailer._connect", return_value=server), \
                 mock.patch("career_auto.discovery.discover_hiring_companies") as disc:
                summary = run_automation(cfg, db, {"only_email": True, "dry_run": False}, log_fn=lambda *_: None)
                disc.assert_not_called()
            self.assertEqual(summary["emails"], 50)
            self.assertEqual(db.count_emails_sent_today(), 50)
            self.assertEqual(db.count_queued_emails(), 50)
            db.close()

    def test_connections_bottom_scroll_loads_more(self):
        from career_auto.linkedin import _scroll_connections_to_bottom_and_wait
        html = '''<main style="height:300px;overflow-y:auto">
        <div style="height:900px"><a href="/in/person-1">Person 1</a></div>
        </main>
        <script>
        const m = document.querySelector('main');
        m.addEventListener('scroll', () => {
          if (m.scrollTop + m.clientHeight >= m.scrollHeight - 20 && !window._loaded) {
            window._loaded = true;
            setTimeout(() => {
              const a = document.createElement('a');
              a.href = '/in/person-2';
              a.textContent = 'Person 2';
              m.appendChild(a);
            }, 600);
          }
        });
        </script>'''
        grew = _with_page(html, lambda pg: _scroll_connections_to_bottom_and_wait(pg, wait_ms=3000))
        self.assertTrue(grew)


class TestAISearchMocks(unittest.TestCase):
    GEMINI_TEXT = ('Here you go:\n```json\n[{"company": "Acme Soft", "domain": "acmesoft.in", '
                   '"email": "careers@acmesoft.in", "role": "Java Developer"},'
                   '{"company": "TCS", "domain": "tcs.com", "email": "careers@tcs.com", "role": "x"}]\n```')

    def test_parse_and_exclude(self):
        cfg = load_config()
        leads = ai_leads_from_text(self.GEMINI_TEXT, cfg)
        self.assertEqual([l.hr_email for l in leads], ["careers@acmesoft.in"])
        self.assertEqual(leads[0].company_name, "Acme Soft")

    def test_gemini_and_openai_calls(self):
        cfg = load_config()
        cfg.gemini_api_key, cfg.openai_api_key = "k", ""
        resp = mock.MagicMock(status_code=200)
        resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": self.GEMINI_TEXT}]}}]}
        client = mock.MagicMock()
        client.post.return_value = resp
        with tempfile.TemporaryDirectory() as d:
            db = StateDB(Path(d) / "t.db")
            leads = fetch_ai_web_search_leads(client, cfg, db, 50, log_fn=lambda *_: None)
            db.close()
        self.assertEqual([l.hr_email for l in leads], ["careers@acmesoft.in"])
        body = client.post.call_args.kwargs["json"]
        self.assertEqual(body["tools"], [{"google_search": {}}])
        self.assertNotIn("generationConfig", body)

        cfg.gemini_api_key, cfg.openai_api_key = "", "k"
        resp.json.return_value = {"output": [{"content": [{"text": self.GEMINI_TEXT}]}]}
        with tempfile.TemporaryDirectory() as d:
            db = StateDB(Path(d) / "t.db")
            leads = fetch_ai_web_search_leads(client, cfg, db, 50, log_fn=lambda *_: None)
            db.close()
        self.assertEqual([l.hr_email for l in leads], ["careers@acmesoft.in"])


class TestPersonalizerAndLinkedInQueries(unittest.TestCase):
    def test_linkedin_queries_cover_all_skills_with_clean_roles(self):
        from career_auto.discovery import _build_linkedin_post_queries
        cfg = load_config()
        pairs = _build_linkedin_post_queries(cfg)
        self.assertGreaterEqual(len(pairs), 10)
        joined = " ".join(q.lower() for q, _ in pairs)
        for kw in ("java", "spring boot", "playwright", "selenium", "ai engineer", "llm"):
            self.assertIn(kw, joined)
        for _, role in pairs:
            self.assertNotIn("@", role)
            self.assertNotIn("hiring", role.lower())
            self.assertNotIn("dp-100", role.lower())
            self.assertNotIn("aws developer", role.lower())

    def test_normalize_target_role_rejects_dp100_and_maps_roles(self):
        from career_auto.personalizer import normalize_target_role
        self.assertEqual(normalize_target_role("Azure DP-100 Developer"), "Java Backend, Automation & AI Engineering")
        self.assertEqual(normalize_target_role("AWS Developer"), "Java Backend, Automation & AI Engineering")
        self.assertEqual(normalize_target_role("Hibernate Developer"), "Java Backend, Automation & AI Engineering")
        self.assertEqual(normalize_target_role("Java Spring Boot Developer"), "Java Backend Developer")
        self.assertEqual(normalize_target_role("Python Playwright Automation"), "Automation Specialist")
        self.assertEqual(normalize_target_role("LLM / NLP AI Engineer"), "AI Engineer")

    def test_format_two_paragraphs(self):
        from career_auto.personalizer import format_two_paragraphs
        raw = '"Hi Priya,\n\nI work on Java & Spring Boot — backend services.\n\nAttached my resume."'
        out = format_two_paragraphs(raw)
        paras = out.split("\n\n")
        self.assertEqual(len(paras), 2)
        self.assertNotIn("\u2014", out)
        self.assertTrue(paras[0].startswith("Hi Priya,"))

    def test_generate_linkedin_message_with_mock_llm(self):
        from career_auto.personalizer import generate_linkedin_message
        cfg = load_config()
        cfg.gemini_api_key = "fake-key"
        sample = (
            "Hi Rohan, I'm Alex, a backend developer working mostly with Java, Spring Boot, "
            "and MySQL. Since Razorpay handles high-throughput payment workflows, that backend side "
            "is right in my wheelhouse.\n\n"
            "I've attached my resume in case your team has any relevant backend openings right now. "
            "Would be great to connect."
        )
        with mock.patch("career_auto.personalizer._call_llm", return_value=sample) as m_call:
            msg = generate_linkedin_message(
                cfg, "Rohan", "Rohan Mehta", "Engineering Manager @ Razorpay", "Razorpay"
            )
        m_call.assert_called_once()
        self.assertEqual(len(msg.split("\n\n")), 2)
        self.assertIn("Razorpay", msg)

    def test_generate_cold_email_with_mock_llm(self):
        from career_auto.personalizer import generate_cold_email
        cfg = load_config()
        cfg.profile.sender_name = "Alex Verma"
        cfg.gemini_api_key = "fake-key"
        sample_resp = (
            "Subject: Inquiry Regarding Java Backend & AI Engineering Opportunities at Razorpay - Alex Verma\n\n"
            "Dear Razorpay Hiring Team,\n\n"
            "I am Alex Verma, a Software Developer reaching out regarding Java Backend Developer, "
            "Automation Specialist, and AI Engineer opportunities at Razorpay. My work focuses on Java, "
            "Spring Boot, Spring Security (JWT/RBAC), Hibernate/JPA, MySQL, Python automation, and "
            "Machine Learning, NLP, and LLM workflows.\n\n"
            "I approach engineering problems from first principles, breaking down operational bottlenecks, "
            "and designing systems from scratch before writing code. Here are three systems I conceptualized "
            "and built end to end:\n\n"
            "- Assist (Enterprise Workflow & RBAC Platform): Java/Spring Boot + ReactJS on a 16+ table "
            "MySQL schema with JWT/RBAC and automated document workflows.\n"
            "- Employee Safety Workflow Portal: Digitized after-hours requests with dynamic forms, RBAC, "
            "and automated routing.\n"
            "- Enterprise Browser & Workflow Automation Framework: Python, Playwright, and Selenium "
            "framework cutting execution from ~60 min to ~5 min (92% reduction; 12x faster).\n\n"
            "I have attached my resume and would welcome a brief conversation if there is a relevant opening."
        )
        with mock.patch("career_auto.personalizer._call_llm", return_value=sample_resp) as m_call:
            subj, body = generate_cold_email(cfg, "Razorpay", "Azure DP-100 Developer")
        m_call.assert_called_once()
        self.assertEqual(
            subj,
            "Inquiry Regarding Java Backend & AI Engineering Opportunities at Razorpay - Alex Verma",
        )
        self.assertNotIn("DP-100 Developer", subj)
        self.assertIn("Assist", body)
        self.assertIn("Best regards,", body)
        self.assertIn("Alex Verma", body)

    def test_verify_company_leads_filters_unknown_and_staffing(self):
        from career_auto.discovery import CompanyLead, verify_company_leads
        cfg = load_config()
        cfg.gemini_api_key = "fake-key"
        cfg.search.verify_companies = True
        cfg.search.min_employees = 500
        leads = [
            CompanyLead("Ti", "Automation Specialist", "linkedin_posts", "ti.com", None, "hr@ti.com"),
            CompanyLead("Kloudhire", "Java Backend Developer", "linkedin_posts", "kloudhire.com", None, "hr@kloudhire.com"),
            CompanyLead("UnknownTiny", "AI Engineer", "linkedin_posts", "unknowntiny.io", None, "hr@unknowntiny.io"),
            CompanyLead("Atlassian", "AI Engineer", "linkedin_posts", "atlassian.com", None, "careers@atlassian.com"),
        ]
        ai_verdicts = (
            '[{"domain": "unknowntiny.io", "verified": false, "official_name": "UnknownTiny", '
            '"type": "unknown", "estimated_employees": 25, "reason": "small unknown firm"},'
            '{"domain": "atlassian.com", "verified": true, "official_name": "Atlassian", '
            '"type": "product", "estimated_employees": 11000, "reason": "well-known software product company"}]'
        )
        with mock.patch("career_auto.discovery._ai_call", return_value=ai_verdicts):
            out = verify_company_leads(leads, cfg, log_fn=lambda *_: None)
        self.assertEqual([(l.company_name, l.domain) for l in out], [
            ("Texas Instruments", "ti.com"),
            ("Atlassian", "atlassian.com"),
        ])


if __name__ == "__main__":
    unittest.main()
